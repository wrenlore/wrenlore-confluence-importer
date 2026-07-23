from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from .archive import ConfluenceArchive
from .converter import convert_export
from .errors import InputError
from .model import Attachment, ConversionResult, ExportModel, WarningItem
from .parser import parse_export
from .tree import hierarchy_for_manifest, id_key, prepare_tree

SCHEMA_VERSION = 1


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def create_plan(
    export_path: Path,
    import_run: str,
    target_workspace: str | None,
    target_space: str | None,
    target_space_id: str | None,
    target_root: str,
    root_mode: str,
) -> tuple[dict[str, Any], ExportModel, ConversionResult, list[str]]:
    with ConfluenceArchive(export_path) as archive:
        model = parse_export(archive)
    page_order = prepare_tree(model, target_root, root_mode)
    conversion = convert_export(model, page_order)
    warnings = sorted(
        [*model.warnings, *conversion.warnings],
        key=lambda item: (item.code, id_key(item.source_id or ""), item.message),
    )
    warning_counts = Counter(item.code for item in warnings)
    unresolved_links = [
        item for item in conversion.link_map if item.get("status") == "unresolved"
    ]
    attachments_by_page: defaultdict[str, list[str]] = defaultdict(list)
    for attachment in model.attachments:
        attachments_by_page[attachment.page_source_id].append(attachment.source_id)

    containers: list[dict[str, Any]] = []
    if root_mode == "wrapper":
        containers.append(
            {
                "nodeKey": "wrapper",
                "type": "wrapper",
                "title": target_root,
                "parentNodeKey": None,
            }
        )
    for space in sorted(
        model.spaces.values(), key=lambda item: (item.key.casefold(), id_key(item.source_id))
    ):
        containers.append(
            {
                "nodeKey": f"space:{space.source_id}",
                "type": "source-space",
                "sourceSpaceId": space.source_id,
                "sourceSpaceKey": space.key,
                "title": space.name,
                "parentNodeKey": "wrapper" if root_mode == "wrapper" else None,
            }
        )

    pages = []
    for source_id in page_order:
        page = model.pages[source_id]
        pages.append(
            {
                "sourceId": source_id,
                "sourceTitle": page.title,
                "sourceSpaceId": page.space_id,
                "sourceSpaceKey": model.spaces[page.space_id].key,
                "sourceVersion": page.version,
                "sourcePosition": page.position,
                "parentSourceId": page.parent_source_id,
                "parentNodeKey": page.parent_node_key,
                "targetPath": page.target_path,
                "targetSlug": page.target_slug,
                "outputPath": page.output_path,
                "labels": page.labels,
                "createdAt": page.created_at,
                "updatedAt": page.updated_at,
                "creator": page.creator,
                "updater": page.updater,
                "attachments": sorted(
                    attachments_by_page[source_id], key=id_key
                ),
                "warnings": [
                    item.as_dict()
                    for item in sorted(
                        page.warnings,
                        key=lambda warning: (warning.code, warning.message),
                    )
                ],
            }
        )

    attachment_items = [
        _attachment_manifest_item(item) for item in model.attachments
    ]
    plan: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "importRun": import_run,
        "source": {
            "type": "confluence",
            "version": model.descriptor.get("createdByVersionNumber"),
            "buildNumber": model.descriptor.get("buildNumber"),
            "exportType": model.descriptor.get("exportType"),
            "exportFile": export_path.name,
            "sha256": sha256_file(export_path),
        },
        "target": {
            "workspace": target_workspace,
            "space": target_space,
            "spaceId": target_space_id,
            "rootPage": target_root if root_mode == "wrapper" else None,
            "rootMode": root_mode,
            "resolution": (
                "explicit-space-id" if target_space_id else "space-name-selector"
            ),
        },
        "summary": {
            "sourceObjectCounts": model.source_counts,
            "spaceCount": len(model.spaces),
            "pageCount": len(model.pages),
            "attachmentCount": len(model.attachments),
            "warningCount": len(warnings),
            "unresolvedLinkCount": len(unresolved_links),
            "skippedItemCount": len(model.skipped),
        },
        "warningCounts": dict(sorted(warning_counts.items())),
        "unsupportedMacros": conversion.unsupported_macros,
        "spaces": [
            {
                "sourceId": space.source_id,
                "key": space.key,
                "name": space.name,
                "homePageId": space.home_page_id,
                "status": space.status,
                "type": space.space_type,
            }
            for space in sorted(
                model.spaces.values(),
                key=lambda item: (item.key.casefold(), id_key(item.source_id)),
            )
        ],
        "containers": containers,
        "pageHierarchy": hierarchy_for_manifest(
            model, page_order, target_root, root_mode
        ),
        "pages": pages,
        "attachments": attachment_items,
        "skippedItems": [item.as_dict() for item in model.skipped],
        "warnings": [item.as_dict() for item in warnings],
        "unresolvedLinks": unresolved_links,
    }
    return plan, model, conversion, page_order


def _attachment_manifest_item(item: Attachment) -> dict[str, Any]:
    return {
        "sourceId": item.source_id,
        "pageSourceId": item.page_source_id,
        "fileName": item.file_name,
        "sourceVersion": item.version,
        "sourceZipEntry": item.zip_entry,
        "outputPath": item.output_path,
        "size": item.size,
        "crc32": item.crc32,
        "mimeType": item.mime_type,
        "createdAt": item.created_at,
        "updatedAt": item.updated_at,
        "creator": item.creator,
        "updater": item.updater,
    }


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as target:
        json.dump(value, target, ensure_ascii=False, indent=2, sort_keys=True)
        target.write("\n")
    os.replace(temporary, path)


def write_plan(path: Path, plan: dict[str, Any]) -> None:
    write_json(path, plan)


def write_bundle(
    export_path: Path,
    destination: Path,
    plan: dict[str, Any],
    model: ExportModel,
    conversion: ConversionResult,
    page_order: list[str],
    force: bool,
) -> None:
    if destination.is_symlink():
        raise InputError(f"bundle output must not be a symbolic link: {destination}")
    destination = destination.resolve()
    protected = {
        Path(destination.anchor).resolve(),
        Path.home().resolve(),
        Path.cwd().resolve(),
    }
    if destination in protected or (destination / ".git").exists():
        raise InputError(f"refusing unsafe bundle output directory: {destination}")
    if destination.exists() and not destination.is_dir():
        raise InputError(f"bundle output exists and is not a directory: {destination}")
    if destination.exists() and any(destination.iterdir()):
        if not force:
            raise InputError(
                f"bundle output already exists and is not empty: {destination}; use --force to replace it"
            )
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}.", dir=destination.parent)
    )
    try:
        for source_id in page_order:
            output = temporary / model.pages[source_id].output_path
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                conversion.markdown_by_page[source_id],
                encoding="utf-8",
                newline="\n",
            )

        attachment_sha: dict[str, str] = {}
        with ConfluenceArchive(export_path) as archive:
            for attachment in model.attachments:
                output = temporary / attachment.output_path
                archive.copy_member(attachment.zip_entry, output)
                attachment_sha[attachment.source_id] = sha256_file(output)

        manifest = json.loads(json.dumps(plan))
        manifest["bundle"] = {
            "format": "markdown-json",
            "attachmentIntegrity": "sha256",
        }
        for attachment in manifest["attachments"]:
            attachment["sha256"] = attachment_sha[attachment["sourceId"]]
        write_json(temporary / "manifest.json", manifest)
        write_json(
            temporary / "link-map.json",
            {
                "schemaVersion": SCHEMA_VERSION,
                "importRun": plan["importRun"],
                "links": conversion.link_map,
            },
        )
        write_json(
            temporary / "warnings.json",
            {
                "schemaVersion": SCHEMA_VERSION,
                "importRun": plan["importRun"],
                "counts": plan["warningCounts"],
                "unsupportedMacros": conversion.unsupported_macros,
                "warnings": plan["warnings"],
            },
        )

        if destination.exists():
            shutil.rmtree(destination)
        os.replace(temporary, destination)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def validate_bundle(path: Path) -> dict[str, Any]:
    if not path.exists() or not path.is_dir():
        raise InputError(f"bundle directory does not exist: {path}")
    manifest_path = path / "manifest.json"
    link_map_path = path / "link-map.json"
    warnings_path = path / "warnings.json"
    missing = [
        str(item.relative_to(path))
        for item in (manifest_path, link_map_path, warnings_path)
        if not item.is_file()
    ]
    if missing:
        raise InputError("incomplete import bundle; missing: " + ", ".join(missing))
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise InputError(f"invalid bundle manifest: {exc}") from exc
    if manifest.get("schemaVersion") != SCHEMA_VERSION:
        raise InputError(
            f"unsupported bundle schemaVersion: {manifest.get('schemaVersion')!r}"
        )
    for page in manifest.get("pages", []):
        output = _contained_path(path, page.get("outputPath", ""))
        if not output.is_file():
            raise InputError(f"bundle page file is missing: {page.get('outputPath')}")
    for attachment in manifest.get("attachments", []):
        output = _contained_path(path, attachment.get("outputPath", ""))
        if not output.is_file():
            raise InputError(
                f"bundle attachment file is missing: {attachment.get('outputPath')}"
            )
        expected = attachment.get("sha256")
        if expected and sha256_file(output) != expected:
            raise InputError(
                f"bundle attachment checksum mismatch: {attachment.get('outputPath')}"
            )
    return manifest


def _contained_path(root: Path, relative: str) -> Path:
    if not relative or Path(relative).is_absolute():
        raise InputError(f"invalid bundle-relative path: {relative!r}")
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise InputError(f"bundle path escapes bundle root: {relative!r}") from exc
    return candidate
