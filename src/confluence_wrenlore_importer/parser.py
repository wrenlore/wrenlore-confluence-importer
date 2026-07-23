from __future__ import annotations

import mimetypes
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import PurePosixPath

from .archive import ConfluenceArchive
from .errors import InputError
from .model import Attachment, ExportModel, Page, SkippedItem, Space, WarningItem


def _object_values(element: ET.Element) -> dict[str, str]:
    values: dict[str, str] = {}
    for child in element:
        name = child.attrib.get("name")
        if not name:
            continue
        references = [node.text or "" for node in child if node.tag == "id"]
        values[name] = references[0] if references else (child.text or "")
    return values


def _integer(value: str | None, default: int = 0) -> int:
    try:
        return int(value or default)
    except ValueError:
        return default


def _safe_file_name(value: str, source_id: str) -> str:
    name = PurePosixPath(value.replace("\\", "/")).name.strip()
    name = re.sub(r"[\x00-\x1f\x7f]", "_", name)
    if name in {"", ".", ".."}:
        name = f"attachment-{source_id}"
    encoded = name.encode("utf-8")
    if len(encoded) > 180:
        suffix = PurePosixPath(name).suffix[:30]
        stem_bytes = PurePosixPath(name).stem.encode("utf-8")[: 170 - len(suffix)]
        name = stem_bytes.decode("utf-8", "ignore") + suffix
    return name


def parse_export(archive: ConfluenceArchive) -> ExportModel:
    spaces_raw: list[dict[str, str]] = []
    pages_raw: list[dict[str, str]] = []
    attachments_raw: list[dict[str, str]] = []
    bodies: dict[str, str] = {}
    labels: dict[str, str] = {}
    labellings: list[dict[str, str]] = []
    counts: Counter[str] = Counter()

    try:
        with archive.open_entities() as stream:
            for _, element in ET.iterparse(stream, events=("end",)):
                if element.tag != "object":
                    continue
                class_name = element.attrib.get("class", "")
                counts[class_name] += 1
                values = _object_values(element)
                if class_name == "Space":
                    spaces_raw.append(values)
                elif class_name == "Page":
                    pages_raw.append(values)
                elif class_name == "Attachment":
                    attachments_raw.append(values)
                elif class_name == "BodyContent":
                    content_id = values.get("content")
                    if content_id:
                        bodies[content_id] = values.get("body", "")
                elif class_name == "Label":
                    if values.get("id"):
                        labels[values["id"]] = values.get("name", "")
                elif class_name == "Labelling":
                    labellings.append(values)
                element.clear()
    except ET.ParseError as exc:
        raise InputError(f"entities.xml is not valid XML: {exc}") from exc

    if not spaces_raw:
        raise InputError("incomplete Confluence export: no Space entities found")
    if not pages_raw:
        raise InputError("incomplete Confluence export: no Page entities found")

    warnings: list[WarningItem] = []
    skipped: list[SkippedItem] = []
    spaces: dict[str, Space] = {}
    for raw in spaces_raw:
        source_id = raw.get("id", "")
        key = raw.get("key", "")
        name = raw.get("name", "")
        if not source_id or not key or not name:
            raise InputError("incomplete Space entity: id, key, and name are required")
        if source_id in spaces:
            raise InputError(f"duplicate Space entity ID: {source_id}")
        spaces[source_id] = Space(
            source_id=source_id,
            key=key,
            name=name,
            home_page_id=raw.get("homePage") or None,
            status=raw.get("spaceStatus", ""),
            space_type=raw.get("spaceType", ""),
        )

    selected_page_raw: dict[str, dict[str, str]] = {}
    for raw in pages_raw:
        source_id = raw.get("id", "")
        if not source_id:
            raise InputError("Page entity without an ID")
        if raw.get("originalVersion"):
            skipped.append(SkippedItem("page", source_id, "historical-version"))
            continue
        status = raw.get("contentStatus", "")
        if status != "current":
            skipped.append(SkippedItem("page", source_id, status or "non-current"))
            continue
        if not raw.get("title"):
            skipped.append(SkippedItem("page", source_id, "missing-title"))
            continue
        if not raw.get("space") or raw["space"] not in spaces:
            skipped.append(SkippedItem("page", source_id, "missing-space"))
            continue
        if source_id in selected_page_raw:
            raise InputError(f"duplicate current Page entity ID: {source_id}")
        selected_page_raw[source_id] = raw

    pages: dict[str, Page] = {}
    for source_id, raw in selected_page_raw.items():
        parent = raw.get("parent") or None
        if parent and parent not in selected_page_raw:
            warnings.append(
                WarningItem(
                    "missing-parent",
                    f"Parent page {parent} is not part of the current-page set; page becomes a root",
                    "page",
                    source_id,
                )
            )
            parent = None
        body = bodies.get(source_id, "")
        page_warnings: list[WarningItem] = []
        if source_id not in bodies:
            warning = WarningItem(
                "missing-body",
                "No BodyContent entity was found; an empty page will be emitted",
                "page",
                source_id,
            )
            warnings.append(warning)
            page_warnings.append(warning)
        pages[source_id] = Page(
            source_id=source_id,
            title=raw["title"],
            space_id=raw["space"],
            parent_source_id=parent,
            position=_integer(raw.get("position")) if raw.get("position") else None,
            version=_integer(raw.get("version"), 1),
            created_at=raw.get("creationDate") or None,
            updated_at=raw.get("lastModificationDate") or None,
            creator=raw.get("creator") or None,
            updater=raw.get("lastModifier") or None,
            body=body,
            warnings=page_warnings,
        )

    _validate_page_graph(pages)

    labels_by_page: defaultdict[str, set[str]] = defaultdict(set)
    for raw in labellings:
        content_id = raw.get("content") or raw.get("labelableId")
        label = labels.get(raw.get("label", ""))
        if content_id in pages and label:
            labels_by_page[content_id].add(label)
    for source_id, names in labels_by_page.items():
        pages[source_id].labels = sorted(names, key=str.casefold)

    attachments: list[Attachment] = []
    for raw in attachments_raw:
        source_id = raw.get("id", "")
        if not source_id:
            raise InputError("Attachment entity without an ID")
        if raw.get("originalVersion"):
            skipped.append(SkippedItem("attachment", source_id, "historical-version"))
            continue
        status = raw.get("contentStatus", "")
        if status != "current":
            skipped.append(
                SkippedItem("attachment", source_id, status or "non-current")
            )
            continue
        page_source_id = raw.get("containerContent", "")
        if page_source_id not in pages:
            skipped.append(
                SkippedItem("attachment", source_id, "container-page-not-imported")
            )
            continue
        info = archive.attachment_by_entity_id.get(source_id)
        if info is None:
            warnings.append(
                WarningItem(
                    "missing-attachment-file",
                    "Attachment metadata exists but its binary is missing from the ZIP",
                    "attachment",
                    source_id,
                )
            )
            skipped.append(SkippedItem("attachment", source_id, "missing-binary"))
            continue
        archive.verify_member(info.filename.replace("\\", "/"))
        file_name = _safe_file_name(raw.get("title", ""), source_id)
        output_path = (
            f"attachments/{page_source_id}/{source_id}/{file_name}"
        )
        mime_type = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
        attachments.append(
            Attachment(
                source_id=source_id,
                page_source_id=page_source_id,
                file_name=file_name,
                version=_integer(raw.get("version"), 1),
                created_at=raw.get("creationDate") or None,
                updated_at=raw.get("lastModificationDate") or None,
                creator=raw.get("creator") or None,
                updater=raw.get("lastModifier") or None,
                zip_entry=info.filename.replace("\\", "/"),
                size=info.file_size,
                crc32=f"{info.CRC:08x}",
                output_path=output_path,
                mime_type=mime_type,
            )
        )

    return ExportModel(
        descriptor=dict(sorted(archive.descriptor.items())),
        spaces=spaces,
        pages=pages,
        attachments=sorted(
            attachments, key=lambda item: (_id_key(item.page_source_id), _id_key(item.source_id))
        ),
        skipped=sorted(
            skipped, key=lambda item: (item.source_type, item.reason, _id_key(item.source_id))
        ),
        warnings=sorted(warnings, key=_warning_key),
        source_counts=dict(sorted(counts.items())),
    )


def _validate_page_graph(pages: dict[str, Page]) -> None:
    for start_id in sorted(pages, key=_id_key):
        visited: set[str] = set()
        current: str | None = start_id
        while current:
            if current in visited:
                raise InputError(f"cycle detected in page hierarchy at source page {current}")
            visited.add(current)
            page = pages.get(current)
            current = page.parent_source_id if page else None


def _id_key(value: str) -> tuple[int, int | str]:
    return (0, int(value)) if value.isdigit() else (1, value)


def _warning_key(item: WarningItem) -> tuple[str, tuple[int, int | str], str]:
    return (item.code, _id_key(item.source_id or ""), item.message)
