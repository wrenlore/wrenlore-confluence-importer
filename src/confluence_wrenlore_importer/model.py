from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class WarningItem:
    code: str
    message: str
    source_type: str | None = None
    source_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.source_type is not None:
            result["sourceType"] = self.source_type
        if self.source_id is not None:
            result["sourceId"] = self.source_id
        return result


@dataclass
class Space:
    source_id: str
    key: str
    name: str
    home_page_id: str | None
    status: str
    space_type: str


@dataclass
class Page:
    source_id: str
    title: str
    space_id: str
    parent_source_id: str | None
    position: int | None
    version: int
    created_at: str | None
    updated_at: str | None
    creator: str | None
    updater: str | None
    body: str
    labels: list[str] = field(default_factory=list)
    output_path: str = ""
    target_slug: str = ""
    target_path: list[str] = field(default_factory=list)
    parent_node_key: str = ""
    warnings: list[WarningItem] = field(default_factory=list)


@dataclass
class Attachment:
    source_id: str
    page_source_id: str
    file_name: str
    version: int
    created_at: str | None
    updated_at: str | None
    creator: str | None
    updater: str | None
    zip_entry: str
    size: int
    crc32: str
    output_path: str
    mime_type: str


@dataclass
class SkippedItem:
    source_type: str
    source_id: str
    reason: str

    def as_dict(self) -> dict[str, str]:
        return {
            "sourceType": self.source_type,
            "sourceId": self.source_id,
            "reason": self.reason,
        }


@dataclass
class ExportModel:
    descriptor: dict[str, str]
    spaces: dict[str, Space]
    pages: dict[str, Page]
    attachments: list[Attachment]
    skipped: list[SkippedItem]
    warnings: list[WarningItem]
    source_counts: dict[str, int]


@dataclass
class ConversionResult:
    markdown_by_page: dict[str, str]
    link_map: list[dict[str, Any]]
    warnings: list[WarningItem]
    unsupported_macros: dict[str, int]
