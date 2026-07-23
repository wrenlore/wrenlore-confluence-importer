from __future__ import annotations

import json
import mimetypes
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .bundle import validate_bundle, write_json
from .errors import InputError, PushError


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


class WrenLoreClient:
    def __init__(
        self, base_url: str, auth_token: str | None, cookie: str | None, timeout: int
    ):
        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise InputError("--wrenlore-url must be an absolute http:// or https:// URL")
        if parsed.username or parsed.password:
            raise InputError("credentials must not be embedded in --wrenlore-url")
        if auth_token and cookie:
            raise InputError("choose one authentication mode: --auth-token or --cookie")
        if not auth_token and not cookie:
            raise InputError(
                "direct import requires --auth-token/WRENLORE_AUTH_TOKEN or --cookie"
            )
        for value, label in ((auth_token, "auth token"), (cookie, "cookie")):
            if value and ("\r" in value or "\n" in value):
                raise InputError(f"invalid newline in {label}")
        root = base_url.rstrip("/")
        self.api_url = root if root.endswith("/api") else root + "/api"
        self.timeout = timeout
        self.headers = {
            "Accept": "application/json",
            "User-Agent": "confluence-wrenlore-importer/0.1",
        }
        if auth_token:
            self.headers["Authorization"] = f"Bearer {auth_token}"
        if cookie:
            self.headers["Cookie"] = cookie
        self.opener = urllib.request.build_opener(_NoRedirect())

    def post_json(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {**self.headers, "Content-Type": "application/json"}
        response = self._request(endpoint, data, headers)
        return _unwrap_response(response)

    def upload(
        self,
        page_id: str,
        file_path: Path,
        attachment_id: str | None = None,
    ) -> dict[str, Any]:
        boundary = "----wrenlore-import-" + secrets.token_hex(16)
        fields = [("pageId", page_id)]
        if attachment_id:
            fields.append(("attachmentId", attachment_id))
        body = bytearray()
        for name, value in fields:
            body.extend(f"--{boundary}\r\n".encode())
            body.extend(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
            )
        safe_name = file_path.name.replace('"', "_").replace("\r", "_").replace("\n", "_")
        mime_type = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(
            (
                f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
                f"Content-Type: {mime_type}\r\n\r\n"
            ).encode()
        )
        body.extend(file_path.read_bytes())
        body.extend(f"\r\n--{boundary}--\r\n".encode())
        headers = {
            **self.headers,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }
        return _unwrap_response(self._request("/files/upload", bytes(body), headers))

    def _request(
        self, endpoint: str, data: bytes, headers: dict[str, str]
    ) -> Any:
        request = urllib.request.Request(
            self.api_url + endpoint, data=data, headers=headers, method="POST"
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read(4096).decode("utf-8", "replace")
            raise PushError(
                f"WrenLore API {endpoint} returned HTTP {exc.code}: {_safe_error(detail)}"
            ) from exc
        except urllib.error.URLError as exc:
            raise PushError(f"WrenLore API {endpoint} failed: {exc.reason}") from exc
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PushError(f"WrenLore API {endpoint} returned invalid JSON") from exc

    def resolve_space(
        self, space_id: str | None, space_name: str | None
    ) -> dict[str, Any]:
        if space_id:
            space = self.post_json("/spaces/info", {"spaceId": space_id})
            if str(space.get("id")) != space_id:
                raise PushError("WrenLore returned a different target space ID")
            return space
        if not space_name:
            raise InputError("bundle has neither target spaceId nor target space name")
        matches: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(100):
            payload: dict[str, Any] = {"limit": 100}
            if cursor:
                payload["cursor"] = cursor
            response = self.post_json("/spaces/", payload)
            items = _extract_items(response)
            matches.extend(item for item in items if item.get("name") == space_name)
            meta = response.get("meta", {}) if isinstance(response, dict) else {}
            cursor = meta.get("nextCursor")
            if not cursor:
                break
        if not matches:
            raise PushError(f"no WrenLore space exactly matches name {space_name!r}")
        if len(matches) > 1:
            raise PushError(
                f"multiple WrenLore spaces match name {space_name!r}; rebuild with --target-space-id"
            )
        return matches[0]


def push_bundle(
    bundle_path: Path,
    wrenlore_url: str,
    auth_token: str | None,
    cookie: str | None,
    mapping_file: Path | None,
    on_duplicate: str,
    force: bool,
    confirm_space_id: str | None,
    confirm_space_name: str | None,
    timeout: int,
) -> dict[str, Any]:
    manifest = validate_bundle(bundle_path)
    target = manifest.get("target", {})
    client = WrenLoreClient(wrenlore_url, auth_token, cookie, timeout)
    space = client.resolve_space(target.get("spaceId"), target.get("space"))
    resolved_space_id = str(space.get("id", ""))
    resolved_space_name = str(space.get("name", ""))
    if not resolved_space_id:
        raise PushError("resolved WrenLore target space has no ID")
    if target.get("spaceId"):
        if confirm_space_id != resolved_space_id:
            raise InputError(
                "direct import requires --confirm-target-space-id matching the resolved target"
            )
    elif confirm_space_name != resolved_space_name:
        raise InputError(
            "name-based direct import requires --confirm-target-space matching the resolved target"
        )
    if target.get("space") and target["space"] != resolved_space_name:
        raise InputError(
            f"resolved target name {resolved_space_name!r} differs from bundle target {target['space']!r}"
        )

    state_path = mapping_file or bundle_path / "import-state.json"
    state = _load_state(state_path)
    api_identity = client.api_url
    if state:
        if state.get("importRun") != manifest.get("importRun"):
            raise InputError("mapping file importRun does not match the bundle")
        if state.get("targetSpaceId") != resolved_space_id:
            raise InputError("mapping file target space does not match the resolved target")
        if state.get("wrenloreApi") != api_identity:
            raise InputError("mapping file WrenLore API URL does not match this import")
    else:
        state = {
            "schemaVersion": 1,
            "importRun": manifest.get("importRun"),
            "wrenloreApi": api_identity,
            "targetSpaceId": resolved_space_id,
            "targetSpaceName": resolved_space_name,
            "nodes": {},
            "attachments": {},
        }

    existing_attachment_ids = set(state["attachments"])
    existing_node_keys = set(state["nodes"])
    if (existing_node_keys or existing_attachment_ids) and on_duplicate == "refuse":
        raise InputError(
            "mapping file already contains imported objects; choose --on-duplicate skip or "
            "--on-duplicate update --force"
        )
    if on_duplicate == "update" and not force:
        raise InputError("--on-duplicate update requires --force")

    nodes = [*manifest.get("containers", []), *manifest.get("pages", [])]
    for node in nodes:
        node_key = node.get("nodeKey") or f"page:{node['sourceId']}"
        parent_key = node.get("parentNodeKey")
        parent_id = state["nodes"].get(parent_key, {}).get("pageId") if parent_key else None
        existing = state["nodes"].get(node_key)
        title = node.get("title") or node.get("sourceTitle")
        if existing:
            if on_duplicate == "update":
                response = client.post_json(
                    "/pages/update",
                    {
                        "pageId": existing["pageId"],
                        "spaceId": resolved_space_id,
                        "title": title,
                        **({"parentPageId": parent_id} if parent_id else {}),
                    },
                )
                _merge_page_mapping(existing, response, title)
                _save_state(state_path, state)
            continue
        payload: dict[str, Any] = {
            "spaceId": resolved_space_id,
            "title": title,
        }
        if parent_id:
            payload["parentPageId"] = parent_id
        response = client.post_json("/pages/create", payload)
        mapping: dict[str, Any] = {}
        _merge_page_mapping(mapping, response, title)
        state["nodes"][node_key] = mapping
        _save_state(state_path, state)

    for attachment in manifest.get("attachments", []):
        source_id = attachment["sourceId"]
        page_mapping = state["nodes"].get(f"page:{attachment['pageSourceId']}")
        if not page_mapping:
            raise PushError(
                f"cannot upload attachment {source_id}: target page mapping is missing"
            )
        existing = state["attachments"].get(source_id)
        if existing and on_duplicate == "skip":
            continue
        file_path = _bundle_member(bundle_path, attachment["outputPath"])
        response = client.upload(
            page_mapping["pageId"],
            file_path,
            existing.get("attachmentId") if existing and on_duplicate == "update" else None,
        )
        attachment_id = response.get("id")
        file_name = response.get("fileName")
        if not attachment_id or not file_name:
            raise PushError(
                f"WrenLore upload response for attachment {source_id} lacks id/fileName"
            )
        state["attachments"][source_id] = {
            "attachmentId": attachment_id,
            "fileName": file_name,
            "pageSourceId": attachment["pageSourceId"],
        }
        _save_state(state_path, state)

    links = json.loads((bundle_path / "link-map.json").read_text(encoding="utf-8")).get(
        "links", []
    )
    links_by_page: dict[str, list[dict[str, Any]]] = {}
    for link in links:
        links_by_page.setdefault(str(link.get("sourcePageId")), []).append(link)

    for page in manifest.get("pages", []):
        node_key = f"page:{page['sourceId']}"
        mapping = state["nodes"][node_key]
        if (
            node_key in existing_node_keys
            and on_duplicate == "skip"
            and mapping.get("contentApplied") is True
        ):
            continue
        markdown = _bundle_member(bundle_path, page["outputPath"]).read_text(
            encoding="utf-8"
        )
        markdown = rewrite_markdown_for_wrenlore(
            markdown,
            links_by_page.get(page["sourceId"], []),
            state["nodes"],
            state["attachments"],
        )
        client.post_json(
            "/pages/update",
            {
                "pageId": mapping["pageId"],
                "spaceId": resolved_space_id,
                "content": markdown,
                "format": "markdown",
                "operation": "replace",
            },
        )
        mapping["contentApplied"] = True
        _save_state(state_path, state)

    state["status"] = "complete"
    state["pageCount"] = len(manifest.get("pages", []))
    state["attachmentCount"] = len(manifest.get("attachments", []))
    _save_state(state_path, state)
    return {
        "targetSpaceId": resolved_space_id,
        "targetSpaceName": resolved_space_name,
        "pageCount": len(manifest.get("pages", [])),
        "containerCount": len(manifest.get("containers", [])),
        "attachmentCount": len(manifest.get("attachments", [])),
        "mappingFile": str(state_path),
    }


def rewrite_markdown_for_wrenlore(
    markdown: str,
    links: list[dict[str, Any]],
    node_mappings: dict[str, dict[str, Any]],
    attachment_mappings: dict[str, dict[str, Any]],
) -> str:
    result = markdown
    for link in links:
        if link.get("status") != "resolved":
            continue
        old = str(link.get("resolved", ""))
        replacement: str | None = None
        if link.get("kind") == "page" and link.get("targetSourceId"):
            mapping = node_mappings.get(f"page:{link['targetSourceId']}")
            if mapping:
                slug_id = urllib.parse.quote(str(mapping["slugId"]), safe="")
                replacement = f"/p/imported-{slug_id}"
        elif link.get("kind") == "attachment" and link.get("targetAttachmentId"):
            mapping = attachment_mappings.get(str(link["targetAttachmentId"]))
            if mapping:
                attachment_id = urllib.parse.quote(
                    str(mapping["attachmentId"]), safe=""
                )
                file_name = urllib.parse.quote(str(mapping["fileName"]), safe="")
                replacement = f"/api/files/{attachment_id}/{file_name}"
        if old and replacement:
            result = result.replace(f"({old})", f"({replacement})")
    return result


def _merge_page_mapping(
    mapping: dict[str, Any], response: dict[str, Any], title: str
) -> None:
    page_id = response.get("id")
    slug_id = response.get("slugId")
    if not page_id or not slug_id:
        raise PushError("WrenLore page response lacks id/slugId")
    mapping.update({"pageId": page_id, "slugId": slug_id, "title": title})


def _load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise InputError(f"invalid import mapping file {path}: {exc}") from exc
    if value.get("schemaVersion") != 1:
        raise InputError(f"unsupported mapping file schemaVersion: {value.get('schemaVersion')}")
    return value


def _save_state(path: Path, state: dict[str, Any]) -> None:
    write_json(path, state)


def _bundle_member(root: Path, relative: str) -> Path:
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise InputError(f"bundle path escapes bundle root: {relative!r}") from exc
    if not candidate.is_file():
        raise InputError(f"bundle file is missing: {relative}")
    return candidate


def _unwrap_response(value: Any) -> dict[str, Any]:
    while isinstance(value, dict) and "data" in value:
        keys = set(value)
        is_data_only = keys == {"data"}
        is_standard_envelope = keys <= {
            "data",
            "success",
            "status",
            "message",
            "timestamp",
        }
        if not is_data_only and not is_standard_envelope:
            break
        value = value["data"]
    if not isinstance(value, dict):
        raise PushError("WrenLore API returned an unexpected response shape")
    return value


def _extract_items(response: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("items", "data", "results"):
        value = response.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            nested = _extract_items(value)
            if nested:
                return nested
    return []


def _safe_error(value: str) -> str:
    value = re.sub(r"(?i)(authToken|authorization|token)[\"'=:\\s]+[^\\s,\"}]+", r"\1=[redacted]", value)
    return " ".join(value.split())[:1000]
