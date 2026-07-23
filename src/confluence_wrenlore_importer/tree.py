from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from typing import Iterable

from .errors import InputError
from .model import ExportModel, Page


def slugify(value: str, fallback: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_value).strip("-")
    return (slug or fallback)[:80].rstrip("-")


def id_key(value: str) -> tuple[int, int | str]:
    return (0, int(value)) if value.isdigit() else (1, value)


def page_sort_key(page: Page) -> tuple[int, int, str, tuple[int, int | str]]:
    return (
        0 if page.position is not None else 1,
        page.position if page.position is not None else 0,
        page.title.casefold(),
        id_key(page.source_id),
    )


def prepare_tree(model: ExportModel, target_root: str, root_mode: str) -> list[str]:
    if root_mode not in {"wrapper", "space-root"}:
        raise InputError(f"unsupported root mode: {root_mode}")
    children: defaultdict[str | None, list[Page]] = defaultdict(list)
    for page in model.pages.values():
        children[page.parent_source_id].append(page)
    for value in children.values():
        value.sort(key=page_sort_key)

    order: list[str] = []
    for space in sorted(model.spaces.values(), key=lambda item: (item.key.casefold(), id_key(item.source_id))):
        space_slug = slugify(space.key, f"space-{space.source_id}")
        roots = [
            page
            for page in children[None]
            if page.space_id == space.source_id
        ]
        roots.sort(key=page_sort_key)
        for root in roots:
            _assign_page(
                root,
                model,
                children,
                target_root,
                root_mode,
                space.name,
                space_slug,
                [],
                order,
            )
    if len(order) != len(model.pages):
        missing = sorted(set(model.pages) - set(order), key=id_key)
        raise InputError(
            "page hierarchy contains unreachable pages: " + ", ".join(missing[:20])
        )
    return order


def _assign_page(
    page: Page,
    model: ExportModel,
    children: dict[str | None, list[Page]],
    target_root: str,
    root_mode: str,
    space_name: str,
    space_slug: str,
    ancestor_titles: list[str],
    order: list[str],
) -> None:
    page_slug = slugify(page.title, "page")
    page.target_slug = f"{page_slug}-{page.source_id}"
    page.output_path = f"pages/{space_slug}/{page.target_slug}.md"
    prefix = [target_root] if root_mode == "wrapper" else []
    page.target_path = prefix + [space_name] + ancestor_titles + [page.title]
    page.parent_node_key = (
        f"page:{page.parent_source_id}"
        if page.parent_source_id
        else f"space:{page.space_id}"
    )
    order.append(page.source_id)
    for child in children.get(page.source_id, []):
        _assign_page(
            child,
            model,
            children,
            target_root,
            root_mode,
            space_name,
            space_slug,
            ancestor_titles + [page.title],
            order,
        )


def hierarchy_for_manifest(
    model: ExportModel, order: Iterable[str], target_root: str, root_mode: str
) -> list[dict[str, object]]:
    children: defaultdict[str | None, list[str]] = defaultdict(list)
    for source_id in order:
        children[model.pages[source_id].parent_source_id].append(source_id)

    result: list[dict[str, object]] = []
    if root_mode == "wrapper":
        root_node: dict[str, object] = {
            "nodeKey": "wrapper",
            "type": "wrapper",
            "title": target_root,
            "children": [],
        }
        result.append(root_node)
        space_parent = root_node["children"]
    else:
        space_parent = result

    assert isinstance(space_parent, list)
    for space in sorted(model.spaces.values(), key=lambda item: (item.key.casefold(), id_key(item.source_id))):
        node: dict[str, object] = {
            "nodeKey": f"space:{space.source_id}",
            "type": "source-space",
            "sourceSpaceId": space.source_id,
            "sourceSpaceKey": space.key,
            "title": space.name,
            "children": [
                _page_hierarchy_node(source_id, model, children)
                for source_id in children[None]
                if model.pages[source_id].space_id == space.source_id
            ],
        }
        space_parent.append(node)
    return result


def _page_hierarchy_node(
    source_id: str,
    model: ExportModel,
    children: dict[str | None, list[str]],
) -> dict[str, object]:
    page = model.pages[source_id]
    return {
        "nodeKey": f"page:{source_id}",
        "type": "page",
        "sourceId": source_id,
        "title": page.title,
        "sourcePosition": page.position,
        "targetSlug": page.target_slug,
        "children": [
            _page_hierarchy_node(child_id, model, children)
            for child_id in children.get(source_id, [])
        ],
    }
