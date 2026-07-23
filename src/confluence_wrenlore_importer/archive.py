from __future__ import annotations

import io
import os
import stat
import zipfile
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from .errors import InputError

MAX_ENTRIES = 100_000
MAX_TOTAL_UNCOMPRESSED = 50 * 1024 * 1024 * 1024
MAX_SINGLE_FILE = 10 * 1024 * 1024 * 1024


class GuardedXmlStream(io.RawIOBase):
    """Reject DTD/entity declarations while retaining streaming XML parsing."""

    def __init__(self, source: BinaryIO):
        self.source = source
        self.tail = b""

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        chunk = self.source.read(size)
        probe = (self.tail + chunk).upper()
        if b"<!DOCTYPE" in probe or b"<!ENTITY" in probe:
            raise InputError("entities.xml contains a forbidden DTD/entity declaration")
        self.tail = probe[-16:]
        return chunk

    def close(self) -> None:
        try:
            self.source.close()
        finally:
            super().close()


def parse_java_properties(data: bytes) -> dict[str, str]:
    text = data.decode("latin-1")
    result: dict[str, str] = {}
    pending = ""
    for raw_line in text.splitlines():
        line = pending + raw_line
        if line.endswith("\\") and not line.endswith("\\\\"):
            pending = line[:-1]
            continue
        pending = ""
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "!")):
            continue
        separator = next((i for i, char in enumerate(line) if char in "=:"), -1)
        if separator < 0:
            key, value = stripped, ""
        else:
            key, value = line[:separator].strip(), line[separator + 1 :].strip()
        result[key] = value
    return result


class ConfluenceArchive:
    def __init__(self, path: Path):
        self.path = path
        self.zip: zipfile.ZipFile | None = None
        self.infos: dict[str, zipfile.ZipInfo] = {}
        self.attachment_by_entity_id: dict[str, zipfile.ZipInfo] = {}
        self.descriptor: dict[str, str] = {}

    def __enter__(self) -> "ConfluenceArchive":
        if not self.path.exists():
            raise InputError(f"export file does not exist: {self.path}")
        if not self.path.is_file():
            raise InputError(f"export path is not a file: {self.path}")
        try:
            self.zip = zipfile.ZipFile(self.path)
            self._validate()
        except zipfile.BadZipFile as exc:
            raise InputError(f"invalid ZIP archive: {self.path}") from exc
        except Exception:
            if self.zip is not None:
                self.zip.close()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        if self.zip is not None:
            self.zip.close()

    def _validate(self) -> None:
        assert self.zip is not None
        entries = self.zip.infolist()
        if len(entries) > MAX_ENTRIES:
            raise InputError(f"archive has too many entries ({len(entries)} > {MAX_ENTRIES})")
        total = 0
        normalized: set[str] = set()
        for info in entries:
            name = info.filename.replace("\\", "/")
            path = PurePosixPath(name)
            if "\x00" in name or path.is_absolute() or ".." in path.parts:
                raise InputError(f"unsafe ZIP entry path: {info.filename!r}")
            if name.startswith(("/", "\\")) or (len(name) >= 2 and name[1] == ":"):
                raise InputError(f"unsafe ZIP entry path: {info.filename!r}")
            normalized_name = str(path)
            if normalized_name in normalized:
                raise InputError(f"duplicate normalized ZIP entry: {normalized_name!r}")
            normalized.add(normalized_name)
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise InputError(f"symbolic links are not allowed in ZIP archives: {name!r}")
            if info.flag_bits & 0x1:
                raise InputError(f"encrypted ZIP entries are not supported: {name!r}")
            if info.file_size > MAX_SINGLE_FILE:
                raise InputError(f"ZIP entry is too large: {name!r}")
            total += info.file_size
            if total > MAX_TOTAL_UNCOMPRESSED:
                raise InputError("archive exceeds the uncompressed size safety limit")
            self.infos[normalized_name] = info

        required = {"entities.xml", "exportDescriptor.properties"}
        missing = sorted(required - self.infos.keys())
        if missing:
            raise InputError(
                "incomplete Confluence XML export; missing: " + ", ".join(missing)
            )
        descriptor_bytes = self.read_member("exportDescriptor.properties", 1024 * 1024)
        self.descriptor = parse_java_properties(descriptor_bytes)
        version = self.descriptor.get("createdByVersionNumber")
        if version != "8.5.1":
            raise InputError(
                f"unsupported Confluence export version {version or '(missing)'}; expected 8.5.1"
            )
        export_type = self.descriptor.get("exportType")
        if export_type not in {"site", "space"}:
            raise InputError(
                f"unsupported or missing Confluence exportType: {export_type or '(missing)'}"
            )

        for info in entries:
            name = info.filename.replace("\\", "/")
            if not name.startswith("attachments/") or info.is_dir():
                continue
            try:
                entity_id = info.comment.decode("ascii").strip()
            except UnicodeDecodeError:
                entity_id = ""
            if entity_id:
                if not entity_id.isdigit():
                    raise InputError(f"invalid attachment entity ZIP comment on {name!r}")
                if entity_id in self.attachment_by_entity_id:
                    raise InputError(f"duplicate attachment entity mapping for ID {entity_id}")
                self.attachment_by_entity_id[entity_id] = info

    def read_member(self, name: str, limit: int) -> bytes:
        assert self.zip is not None
        info = self.infos.get(name)
        if info is None:
            raise InputError(f"missing ZIP entry: {name}")
        if info.file_size > limit:
            raise InputError(f"ZIP entry exceeds allowed size: {name}")
        try:
            with self.zip.open(info) as source:
                data = source.read(limit + 1)
        except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
            raise InputError(f"could not read ZIP entry {name!r}: {exc}") from exc
        if len(data) > limit:
            raise InputError(f"ZIP entry exceeds allowed size: {name}")
        return data

    def open_entities(self) -> GuardedXmlStream:
        assert self.zip is not None
        try:
            source = self.zip.open(self.infos["entities.xml"])
        except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
            raise InputError(f"could not open entities.xml: {exc}") from exc
        return GuardedXmlStream(source)

    def verify_member(self, name: str) -> None:
        """Stream a member to EOF so ZIP decompression and CRC are validated."""
        assert self.zip is not None
        info = self.infos.get(name)
        if info is None:
            raise InputError(f"missing ZIP entry: {name}")
        try:
            with self.zip.open(info) as source:
                while source.read(1024 * 1024):
                    pass
        except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
            raise InputError(f"corrupt ZIP entry {name!r}: {exc}") from exc

    def copy_member(self, name: str, destination: Path) -> None:
        assert self.zip is not None
        info = self.infos.get(name)
        if info is None:
            raise InputError(f"missing ZIP entry while writing bundle: {name}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + ".tmp")
        try:
            with self.zip.open(info) as source, temporary.open("wb") as target:
                while chunk := source.read(1024 * 1024):
                    target.write(chunk)
            os.replace(temporary, destination)
        except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
            temporary.unlink(missing_ok=True)
            raise InputError(f"could not extract attachment {name!r}: {exc}") from exc
