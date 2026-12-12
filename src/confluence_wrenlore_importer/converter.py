from __future__ import annotations

import posixpath
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Callable, Iterable
from urllib.parse import parse_qs, quote, unquote, unquote_plus, urlparse

from .model import Attachment, ConversionResult, ExportModel, Page, WarningItem
from .tree import id_key


@dataclass
class Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list["Node | str"] = field(default_factory=list)


class StorageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("root")
        self.stack = [self.root]

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        node = Node(tag.lower(), {key.lower(): value or "" for key, value in attrs})
        self.stack[-1].children.append(node)
        self.stack.append(node)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        self.stack[-1].children.append(
            Node(tag.lower(), {key.lower(): value or "" for key, value in attrs})
        )

    def handle_endtag(self, tag: str) -> None:
        wanted = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == wanted:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(data)

    def unknown_decl(self, data: str) -> None:
        # HTMLParser passes the CDATA[ prefix but removes the entire ]]> delimiter.
        # A final bracket can be part of the code, e.g. values[0].
        if data.startswith("CDATA["):
            self.handle_data(data.removeprefix("CDATA["))

    def handle_comment(self, data: str) -> None:
        return


def _nodes(value: Node) -> Iterable[Node]:
    for child in value.children:
        if isinstance(child, Node):
            yield child
            yield from _nodes(child)


def _text(value: Node | str) -> str:
    if isinstance(value, str):
        return value
    return "".join(_text(child) for child in value.children)


def _clean_inline(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _escape_label(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _code_block(value: str, language: str = "") -> str:
    longest = max((len(match) for match in re.findall(r"`+", value)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"\n\n{fence}{language}\n{value}\n{fence}\n\n"


class PageRenderer:
    def __init__(
        self,
        page: Page,
        page_by_id: dict[str, Page],
        page_by_space_title: dict[tuple[str, str], Page],
        space_key_by_id: dict[str, str],
        attachments_by_page_name: dict[tuple[str, str], Attachment],
    ):
        self.page = page
        self.page_by_id = page_by_id
        self.page_by_space_title = page_by_space_title
        self.space_key_by_id = space_key_by_id
        self.attachments_by_page_name = attachments_by_page_name
        self.warnings: list[WarningItem] = []
        self.link_map: list[dict[str, object]] = []
        self.unsupported_macros: Counter[str] = Counter()
        self.list_depth = 0

    def render(self, body: str) -> str:
        parser = StorageParser()
        try:
            parser.feed(body)
            parser.close()
        except Exception as exc:
            self._warn("storage-parse-recovery", f"Tolerant parser recovered after: {exc}")
        rendered = self._render_children(parser.root)
        rendered = re.sub(r"[ \t]+\n", "\n", rendered)
        rendered = re.sub(r"\n{3,}", "\n\n", rendered).strip()
        title = _escape_label(self.page.title.replace("\n", " ").strip())
        return f"# {title}\n\n{rendered}\n" if rendered else f"# {title}\n"

    def _render_children(self, node: Node) -> str:
        return "".join(self._render(child) for child in node.children)

    def _render(self, value: Node | str) -> str:
        if isinstance(value, str):
            return value.replace("<", "&lt;").replace(">", "&gt;")
        tag = value.tag
        if tag in {"script", "style"}:
            self._warn("unsafe-html-removed", f"Removed <{tag}> content")
            return ""
        if tag in {"iframe", "object", "embed"}:
            self._warn("embedded-content-removed", f"Replaced unsafe <{tag}> content")
            return f"\n\n> [Embedded {tag} content omitted]\n\n"
        if tag == "pre":
            code = _text(value).replace("<", "&lt;").replace(">", "&gt;").strip()
            return _code_block(code)
        if tag in {"ul", "ol"}:
            return self._render_list(value)
        if tag == "table":
            return self._render_table(value)
        if tag == "ac:structured-macro":
            return self._render_macro(value)
        if tag == "ac:task":
            return self._render_task(value)
        if tag == "ac:link":
            return self._render_ac_link(value)
        if tag == "ac:image":
            return self._render_ac_image(value)
        if tag == "ri:page":
            return self._render_ri_page(value, "")
        if tag == "ri:attachment":
            return self._render_ri_attachment(value, image=False)
        if tag == "ri:url":
            return self._resolve_href(value.attrs.get("ri:value", ""))
        if tag == "img":
            source = self._resolve_href(value.attrs.get("src", ""), image=True)
            alt = _escape_label(value.attrs.get("alt") or value.attrs.get("title") or "image")
            return f"![{alt}]({source})" if source else f"[Image: {alt}]"
        if tag == "br":
            return "  \n"
        if tag == "hr":
            return "\n\n---\n\n"

        inner = self._render_children(value)
        if tag in {"root", "html", "body", "section", "article", "main", "div"}:
            return inner
        if tag in {"p", "ac:rich-text-body"}:
            return f"\n\n{inner.strip()}\n\n" if inner.strip() else "\n\n"
        if re.fullmatch(r"h[1-6]", tag):
            level = int(tag[1])
            return f"\n\n{'#' * level} {_clean_inline(inner)}\n\n"
        if tag in {"strong", "b"}:
            return f"**{inner.strip()}**"
        if tag in {"em", "i"}:
            return f"*{inner.strip()}*"
        if tag in {"del", "s", "strike"}:
            return f"~~{inner.strip()}~~"
        if tag == "code":
            code_text = inner.strip().replace("`", "\\`")
            return f"`{code_text}`"
        if tag == "blockquote":
            lines = inner.strip().splitlines()
            return "\n\n" + "\n".join(f"> {line}" for line in lines) + "\n\n"
        if tag == "li":
            return inner
        if tag == "a":
            label = _clean_inline(inner) or value.attrs.get("title") or value.attrs.get("href", "")
            target = self._resolve_href(value.attrs.get("href", ""))
            return f"[{_escape_label(label)}]({target})" if target else label
        if tag in {"thead", "tbody", "tfoot", "tr", "th", "td", "caption"}:
            return inner
        if tag in {"ac:layout", "ac:layout-section", "ac:layout-cell"}:
            return inner
        if tag == "ac:task-list":
            return f"\n\n{inner.strip()}\n\n"
        if tag in {"ac:task-id", "ac:task-status", "ac:task-body"}:
            return inner
        if tag in {
            "ac:plain-text-body",
            "ac:plain-text-link-body",
            "ac:link-body",
            "ac:parameter",
            "span",
            "small",
            "sub",
            "sup",
            "u",
        }:
            return inner
        if tag.startswith("ac:"):
            self._warn("unsupported-confluence-element", f"Preserved content of <{tag}>")
        return inner

    def _render_list(self, node: Node) -> str:
        self.list_depth += 1
        items = [
            child
            for child in node.children
            if isinstance(child, Node) and child.tag == "li"
        ]
        lines: list[str] = []
        for index, item in enumerate(items, 1):
            marker = f"{index}." if node.tag == "ol" else "-"
            item_text = self._render_children(item).strip()
            item_lines = item_text.splitlines() or [""]
            indent = "  " * max(0, self.list_depth - 1)
            lines.append(f"{indent}{marker} {item_lines[0]}")
            lines.extend(f"{indent}  {line}" for line in item_lines[1:])
        self.list_depth -= 1
        return "\n" + "\n".join(lines) + "\n"

    def _render_task(self, node: Node) -> str:
        status_node = next(
            (item for item in _nodes(node) if item.tag == "ac:task-status"), None
        )
        body_node = next(
            (item for item in _nodes(node) if item.tag == "ac:task-body"), None
        )
        status = _clean_inline(_text(status_node)).casefold() if status_node else ""
        marker = "x" if status in {"complete", "completed", "done"} else " "
        body = self._render_children(body_node).strip() if body_node else ""
        return f"- [{marker}] {body}\n"

    def _render_table(self, table: Node) -> str:
        rows: list[list[str]] = []
        header_flags: list[list[bool]] = []
        for node in _nodes(table):
            if node.tag != "tr":
                continue
            cells: list[str] = []
            flags: list[bool] = []
            for child in node.children:
                if isinstance(child, Node) and child.tag in {"td", "th"}:
                    cell = _clean_inline(self._render_children(child)).replace("|", "\\|")
                    cells.append(cell)
                    flags.append(child.tag == "th")
            if cells:
                rows.append(cells)
                header_flags.append(flags)
        if not rows:
            return "\n\n" + _clean_inline(self._render_children(table)) + "\n\n"
        width = max(len(row) for row in rows)
        normalized = [row + [""] * (width - len(row)) for row in rows]
        if not any(header_flags[0]):
            normalized.insert(0, [f"Column {index}" for index in range(1, width + 1)])
        lines = [
            "| " + " | ".join(normalized[0]) + " |",
            "| " + " | ".join("---" for _ in range(width)) + " |",
        ]
        lines.extend("| " + " | ".join(row) + " |" for row in normalized[1:])
        return "\n\n" + "\n".join(lines) + "\n\n"

    def _render_macro(self, node: Node) -> str:
        name = node.attrs.get("ac:name", "unknown").strip().lower() or "unknown"
        parameters = {
            child.attrs.get("ac:name", ""): _clean_inline(_text(child))
            for child in node.children
            if isinstance(child, Node) and child.tag == "ac:parameter"
        }
        body_nodes = [
            child
            for child in node.children
            if isinstance(child, Node)
            and child.tag in {"ac:rich-text-body", "ac:plain-text-body"}
        ]
        body = "\n".join(self._render_children(child).strip() for child in body_nodes).strip()
        if name == "code":
            language = re.sub(r"[^a-zA-Z0-9_+.-]", "", parameters.get("language", ""))
            code = "\n".join(_text(child) for child in body_nodes).strip("\n")
            return _code_block(code, language)
        if name in {"info", "tip", "note", "warning", "panel"}:
            title = parameters.get("title") or name.replace("-", " ").title()
            lines = (body or "(empty)").splitlines()
            return "\n\n" + "\n".join(
                [f"> **{title}**", *[f"> {line}" for line in lines]]
            ) + "\n\n"
        if name == "status":
            return f"**[{parameters.get('title', 'Status')}]**"
        if name == "view-file":
            attachment = next((item for item in _nodes(node) if item.tag == "ri:attachment"), None)
            if attachment:
                return self._render_ri_attachment(attachment, image=False)
        if name == "details":
            return f"\n\n{body}\n\n"
        if name == "unmigrated-wiki-markup":
            self._warn_macro(name)
            return _code_block(_text(node).strip(), "text")
        if name in {
            "toc",
            "children",
            "recently-updated",
            "contributors",
            "livesearch",
            "spaces",
            "contentbylabel",
            "listlabels",
            "recently-updated-dashboard",
            "popular-labels",
        }:
            self._warn_macro(name)
            label = name.replace("-", " ").title()
            return f"\n\n> [Confluence dynamic macro: {label}]\n\n"
        self._warn_macro(name)
        preserved = body or _clean_inline(_text(node))
        suffix = f"\n\n{preserved}" if preserved else ""
        return f"\n\n> [Unsupported Confluence macro: {name}]{suffix}\n\n"

    def _render_ac_link(self, node: Node) -> str:
        label_node = next(
            (
                item
                for item in node.children
                if isinstance(item, Node)
                and item.tag in {"ac:plain-text-link-body", "ac:link-body"}
            ),
            None,
        )
        label = _clean_inline(_text(label_node)) if label_node else ""
        page_node = next((item for item in _nodes(node) if item.tag == "ri:page"), None)
        if page_node:
            return self._render_ri_page(page_node, label)
        attachment_node = next(
            (item for item in _nodes(node) if item.tag == "ri:attachment"), None
        )
        if attachment_node:
            return self._render_ri_attachment(attachment_node, image=False, label=label)
        url_node = next((item for item in _nodes(node) if item.tag == "ri:url"), None)
        if url_node:
            url = url_node.attrs.get("ri:value", "")
            target = self._resolve_href(url)
            return f"[{_escape_label(label or url)}]({target})" if target else label
        self._warn("unresolved-link", "Confluence link has no recognized destination")
        original = "confluence://link/unresolved"
        self.link_map.append(
            {
                "sourcePageId": self.page.source_id,
                "kind": "page",
                "original": original,
                "status": "unresolved",
                "resolved": original,
            }
        )
        return label or "[Unresolved Confluence link]"

    def _render_ac_image(self, node: Node) -> str:
        attachment_node = next(
            (item for item in _nodes(node) if item.tag == "ri:attachment"), None
        )
        alt = node.attrs.get("ac:alt") or node.attrs.get("ac:title") or "image"
        if attachment_node:
            return self._render_ri_attachment(attachment_node, image=True, label=alt)
        url_node = next((item for item in _nodes(node) if item.tag == "ri:url"), None)
        if url_node:
            url = url_node.attrs.get("ri:value", "")
            target = self._resolve_href(url)
            return f"![{_escape_label(alt)}]({target})" if target else f"[Image: {_escape_label(alt)}]"
        self._warn("unresolved-image", "Confluence image has no recognized source")
        original = "confluence://image/unresolved"
        self.link_map.append(
            {
                "sourcePageId": self.page.source_id,
                "kind": "image",
                "original": original,
                "status": "unresolved",
                "resolved": original,
            }
        )
        return f"[Unresolved image: {alt}]"

    def _render_ri_page(self, node: Node, label: str) -> str:
        title = node.attrs.get("ri:content-title", "")
        space_key = node.attrs.get("ri:space-key") or self.space_key_by_id[self.page.space_id]
        target = self.page_by_space_title.get((space_key.casefold(), title.casefold()))
        original = f"confluence://page/{quote(space_key)}/{quote(title)}"
        return self._page_link(target, label or title or "Confluence page", original)

    def _render_ri_attachment(
        self, node: Node, image: bool, label: str = ""
    ) -> str:
        file_name = node.attrs.get("ri:filename", "")
        target = self.attachments_by_page_name.get(
            (self.page.source_id, file_name.casefold())
        )
        original = f"confluence://attachment/{quote(self.page.source_id)}/{quote(file_name)}"
        if target:
            resolved = self._relative(target.output_path)
            self.link_map.append(
                {
                    "sourcePageId": self.page.source_id,
                    "kind": "attachment",
                    "original": original,
                    "status": "resolved",
                    "targetAttachmentId": target.source_id,
                    "resolved": resolved,
                }
            )
            display = label or file_name
            return (
                f"![{_escape_label(display)}]({resolved})"
                if image
                else f"[{_escape_label(display)}]({resolved})"
            )
        self._warn(
            "unresolved-attachment",
            f"Attachment reference could not be resolved: {file_name or '(missing filename)'}",
        )
        self.link_map.append(
            {
                "sourcePageId": self.page.source_id,
                "kind": "attachment",
                "original": original,
                "status": "unresolved",
                "resolved": original,
            }
        )
        display = label or file_name or "attachment"
        return (
            f"![{_escape_label(display)}]({original})"
            if image
            else f"[{_escape_label(display)}]({original})"
        )

    def _resolve_href(self, href: str, image: bool = False) -> str:
        href = href.strip()
        if not href:
            return ""
        parsed = urlparse(href)
        lowered_path = parsed.path.lower()
        query = parse_qs(parsed.query)
        page_id = (query.get("pageId") or query.get("pageid") or [""])[0]
        if page_id and page_id in self.page_by_id:
            return self._page_link_target(self.page_by_id[page_id], href)
        match = re.search(r"/spaces/([^/]+)/pages/(\d+)", parsed.path, re.I)
        if match and match.group(2) in self.page_by_id:
            return self._page_link_target(self.page_by_id[match.group(2)], href)
        match = re.search(r"/display/([^/]+)/([^?#]+)", parsed.path, re.I)
        if match:
            space_key = unquote(match.group(1))
            title = unquote_plus(match.group(2))
            target = self.page_by_space_title.get((space_key.casefold(), title.casefold()))
            if target:
                return self._page_link_target(target, href)
        attachment_match = re.search(
            r"/download/(?:attachments|thumbnails)/(\d+)/([^?#]+)", parsed.path, re.I
        )
        if attachment_match:
            page_id_value = attachment_match.group(1)
            file_name = unquote(attachment_match.group(2))
            target = self.attachments_by_page_name.get(
                (page_id_value, file_name.casefold())
            )
            if target:
                resolved = self._relative(target.output_path)
                self.link_map.append(
                    {
                        "sourcePageId": self.page.source_id,
                        "kind": "attachment",
                        "original": href,
                        "status": "resolved",
                        "targetAttachmentId": target.source_id,
                        "resolved": resolved,
                    }
                )
                return resolved
        if parsed.scheme.lower() in {"javascript", "vbscript", "data", "file"}:
            self._warn("unsafe-url-removed", f"Removed unsafe URL scheme: {parsed.scheme}")
            return ""
        if parsed.scheme and parsed.scheme.lower() not in {"http", "https", "mailto", "tel"}:
            self._warn("unsupported-url-scheme", f"Preserved unsupported URL scheme: {parsed.scheme}")
        if (
            not parsed.scheme
            and href.startswith("/")
            and ("page" in lowered_path or "display" in lowered_path)
        ):
            self._warn("unresolved-link", f"Internal Confluence URL could not be resolved: {href}")
            self.link_map.append(
                {
                    "sourcePageId": self.page.source_id,
                    "kind": "page",
                    "original": href,
                    "status": "unresolved",
                    "resolved": href,
                }
            )
        return quote(href, safe="/:#?&=%+@,;~._-")

    def _safe_url(self, url: str) -> bool:
        parsed = urlparse(url.strip())
        if parsed.scheme.lower() in {"javascript", "vbscript", "data", "file"}:
            self._warn("unsafe-url-removed", f"Removed unsafe URL scheme: {parsed.scheme}")
            return False
        return bool(url.strip())

    def _page_link(self, target: Page | None, label: str, original: str) -> str:
        if target:
            resolved = self._relative(target.output_path)
            self.link_map.append(
                {
                    "sourcePageId": self.page.source_id,
                    "kind": "page",
                    "original": original,
                    "status": "resolved",
                    "targetSourceId": target.source_id,
                    "resolved": resolved,
                }
            )
            return f"[{_escape_label(label)}]({resolved})"
        self._warn("unresolved-link", f"Internal Confluence page could not be resolved: {label}")
        self.link_map.append(
            {
                "sourcePageId": self.page.source_id,
                "kind": "page",
                "original": original,
                "status": "unresolved",
                "resolved": original,
            }
        )
        return f"[{_escape_label(label)}]({original})"

    def _page_link_target(self, target: Page, original: str) -> str:
        resolved = self._relative(target.output_path)
        self.link_map.append(
            {
                "sourcePageId": self.page.source_id,
                "kind": "page",
                "original": original,
                "status": "resolved",
                "targetSourceId": target.source_id,
                "resolved": resolved,
            }
        )
        return resolved

    def _relative(self, target: str) -> str:
        start = str(PurePosixPath(self.page.output_path).parent)
        relative = posixpath.relpath(target, start=start)
        return quote(relative, safe="/.#~_-")

    def _warn(self, code: str, message: str) -> None:
        self.warnings.append(WarningItem(code, message, "page", self.page.source_id))

    def _warn_macro(self, name: str) -> None:
        self.unsupported_macros[name] += 1
        self._warn(
            "unsupported-macro",
            f"Confluence macro '{name}' was converted to a readable placeholder",
        )


def convert_export(model: ExportModel, page_order: list[str]) -> ConversionResult:
    page_by_space_title: dict[tuple[str, str], Page] = {}
    space_key_by_id = {space.source_id: space.key for space in model.spaces.values()}
    duplicate_titles: defaultdict[tuple[str, str], list[str]] = defaultdict(list)
    for page in model.pages.values():
        key = (space_key_by_id[page.space_id].casefold(), page.title.casefold())
        duplicate_titles[key].append(page.source_id)
    conversion_warnings: list[WarningItem] = []
    for key, source_ids in sorted(duplicate_titles.items()):
        selected = sorted(source_ids, key=id_key)[0]
        page_by_space_title[key] = model.pages[selected]
        if len(source_ids) > 1:
            for source_id in sorted(source_ids, key=id_key):
                conversion_warnings.append(
                    WarningItem(
                        "duplicate-page-title",
                        f"Space contains duplicate page title; title-only links resolve to source page {selected}",
                        "page",
                        source_id,
                    )
                )

    attachments_by_page_name: dict[tuple[str, str], Attachment] = {}
    for attachment in model.attachments:
        key = (attachment.page_source_id, attachment.file_name.casefold())
        existing = attachments_by_page_name.get(key)
        if existing is None or attachment.version > existing.version:
            attachments_by_page_name[key] = attachment

    markdown_by_page: dict[str, str] = {}
    links: list[dict[str, object]] = []
    macros: Counter[str] = Counter()
    for source_id in page_order:
        page = model.pages[source_id]
        renderer = PageRenderer(
            page,
            model.pages,
            page_by_space_title,
            space_key_by_id,
            attachments_by_page_name,
        )
        markdown_by_page[source_id] = renderer.render(page.body)
        page.warnings.extend(renderer.warnings)
        conversion_warnings.extend(renderer.warnings)
        links.extend(renderer.link_map)
        macros.update(renderer.unsupported_macros)

    links.sort(
        key=lambda item: (
            id_key(str(item.get("sourcePageId", ""))),
            str(item.get("kind", "")),
            str(item.get("original", "")),
            str(item.get("resolved", "")),
        )
    )
    conversion_warnings.sort(
        key=lambda item: (
            item.code,
            id_key(item.source_id or ""),
            item.message,
        )
    )
    return ConversionResult(
        markdown_by_page=markdown_by_page,
        link_map=links,
        warnings=conversion_warnings,
        unsupported_macros=dict(sorted(macros.items())),
    )
