from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from confluence_wrenlore_importer.archive import ConfluenceArchive
from confluence_wrenlore_importer.bundle import (
    create_plan,
    validate_bundle,
    write_bundle,
)
from confluence_wrenlore_importer.converter import StorageParser
from confluence_wrenlore_importer.errors import InputError
from confluence_wrenlore_importer.wrenlore import (
    _unwrap_response,
    push_bundle,
    rewrite_markdown_for_wrenlore,
)

FIXTURE = Path(__file__).parent / "fixtures" / "confluence-851-mini"


def build_fixture_zip(destination: Path) -> Path:
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(FIXTURE / "entities.xml", "entities.xml")
        archive.write(
            FIXTURE / "exportDescriptor.properties", "exportDescriptor.properties"
        )
        attachment = zipfile.ZipInfo("attachments/101/200/2")
        attachment.comment = b"200"
        attachment.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(attachment, b"\x89PNG\r\nsynthetic")
    return destination


class ImporterEndToEndTests(unittest.TestCase):
    def test_cdata_keeps_literal_text_and_final_brackets(self) -> None:
        parser = StorageParser()
        parser.feed("<![CDATA[if x < 3 and y > 0:]]><![CDATA[ values[0]]]>")
        parser.close()
        self.assertEqual(parser.root.children, ["if x < 3 and y > 0:", " values[0]"])

    def test_plan_bundle_conversion_and_determinism(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            export = build_fixture_zip(root / "fixture.zip")
            plan, model, conversion, order = create_plan(
                export,
                "fixture-run",
                "Test",
                "Imported",
                None,
                "Confluence Import",
                "wrapper",
            )
            self.assertEqual(plan["summary"]["spaceCount"], 1)
            self.assertEqual(plan["summary"]["pageCount"], 3)
            self.assertEqual(plan["summary"]["attachmentCount"], 1)
            self.assertEqual(order, ["100", "101", "102"])
            self.assertEqual(plan["unsupportedMacros"], {"third-party-widget": 1})
            self.assertGreaterEqual(plan["summary"]["unresolvedLinkCount"], 1)
            self.assertIn("[Open child](child-page-101.md)", conversion.markdown_by_page["100"])
            self.assertIn('```python\nprint("safe")\n```', conversion.markdown_by_page["101"])
            self.assertIn(
                "../../attachments/101/200/diagram%20one.png",
                conversion.markdown_by_page["101"],
            )
            self.assertIn("Visible fallback.", conversion.markdown_by_page["102"])
            self.assertNotIn('alert("never execute")', conversion.markdown_by_page["102"])
            self.assertIn("&lt;img src=x onerror=alert(1)&gt;", conversion.markdown_by_page["102"])
            child = next(page for page in plan["pages"] if page["sourceId"] == "101")
            self.assertEqual(child["labels"], ["guide"])
            self.assertEqual(
                child["targetPath"],
                ["Confluence Import", "Documentation", "Home", "Child Page"],
            )

            bundle_a = root / "a"
            bundle_b = root / "b"
            write_bundle(export, bundle_a, plan, model, conversion, order, False)
            write_bundle(export, bundle_b, plan, model, conversion, order, False)
            validate_bundle(bundle_a)
            validate_bundle(bundle_b)
            files_a = sorted(
                item.relative_to(bundle_a) for item in bundle_a.rglob("*") if item.is_file()
            )
            files_b = sorted(
                item.relative_to(bundle_b) for item in bundle_b.rglob("*") if item.is_file()
            )
            self.assertEqual(files_a, files_b)
            for relative in files_a:
                self.assertEqual(
                    (bundle_a / relative).read_bytes(),
                    (bundle_b / relative).read_bytes(),
                    str(relative),
                )

    def test_wrenlore_rewrite_uses_real_target_ids(self) -> None:
        markdown = "[Child](child-page-101.md) ![Diagram](../../attachments/x.png)"
        links = [
            {
                "kind": "page",
                "status": "resolved",
                "resolved": "child-page-101.md",
                "targetSourceId": "101",
            },
            {
                "kind": "attachment",
                "status": "resolved",
                "resolved": "../../attachments/x.png",
                "targetAttachmentId": "200",
            },
        ]
        result = rewrite_markdown_for_wrenlore(
            markdown,
            links,
            {"page:101": {"slugId": "abc123", "pageId": "uuid"}},
            {"200": {"attachmentId": "att-uuid", "fileName": "diagram one.png"}},
        )
        self.assertIn("/p/imported-abc123", result)
        self.assertIn("/api/files/att-uuid/diagram%20one.png", result)

    def test_wrenlore_standard_response_envelope(self) -> None:
        self.assertEqual(
            _unwrap_response(
                {
                    "data": {"id": "page-id", "slugId": "slug"},
                    "success": True,
                    "status": 200,
                }
            ),
            {"id": "page-id", "slugId": "slug"},
        )

    def test_direct_import_protocol_and_retry_state(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            export = build_fixture_zip(root / "fixture.zip")
            space_id = "00000000-0000-4000-8000-000000000001"
            plan, model, conversion, order = create_plan(
                export,
                "direct-run",
                "Test",
                "Imported",
                space_id,
                "Confluence Import",
                "wrapper",
            )
            bundle = root / "bundle"
            write_bundle(export, bundle, plan, model, conversion, order, False)

            events: list[tuple[str, object]] = []
            page_counter = 0

            class FakeClient:
                api_url = "http://wrenlore.test/api"

                def __init__(
                    self,
                    base_url: str,
                    auth_token: str | None,
                    cookie: str | None,
                    timeout: int,
                ):
                    self.assertEqual(base_url, "http://wrenlore.test")
                    self.assertEqual(auth_token, "test-token")
                    self.assertEqual(cookie, None)
                    self.assertEqual(timeout, 5)

                def resolve_space(
                    self, requested_id: str | None, name: str | None
                ) -> dict[str, str]:
                    self.assertEqual(requested_id, space_id)
                    return {"id": space_id, "name": "Imported"}

                def post_json(
                    self, endpoint: str, payload: dict[str, object]
                ) -> dict[str, str]:
                    nonlocal page_counter
                    if endpoint == "/pages/create":
                        page_counter += 1
                        response = {
                            "id": f"page-{page_counter}",
                            "slugId": f"slug{page_counter}",
                            "title": str(payload["title"]),
                        }
                        events.append(("create", payload))
                    elif endpoint == "/pages/update":
                        response = {
                            "id": str(payload["pageId"]),
                            "slugId": f"slug{str(payload['pageId']).split('-')[-1]}",
                            "title": str(payload.get("title", "updated")),
                        }
                        events.append(("update", payload))
                    else:
                        raise AssertionError(endpoint)
                    return response

                def upload(
                    self,
                    page_id: str,
                    file_path: Path,
                    attachment_id: str | None = None,
                ) -> dict[str, str]:
                    self.assertTrue(file_path.is_file())
                    self.assertEqual(attachment_id, None)
                    events.append(("upload", page_id))
                    return {"id": "attachment-1", "fileName": "diagram one.png"}

                def assertEqual(self, left: object, right: object) -> None:
                    if left != right:
                        raise AssertionError(f"{left!r} != {right!r}")

                def assertTrue(self, value: object) -> None:
                    if not value:
                        raise AssertionError(f"{value!r} is not true")

            with patch(
                "confluence_wrenlore_importer.wrenlore.WrenLoreClient", FakeClient
            ):
                result = push_bundle(
                    bundle,
                    "http://wrenlore.test",
                    "test-token",
                    None,
                    None,
                    "refuse",
                    False,
                    space_id,
                    None,
                    5,
                )
                self.assertEqual(result["pageCount"], 3)
                self.assertEqual(result["attachmentCount"], 1)
                self.assertEqual(
                    len([event for event in events if event[0] == "create"]), 5
                )
                content_updates = [
                    event[1]
                    for event in events
                    if event[0] == "update"
                    and isinstance(event[1], dict)
                    and "content" in event[1]
                ]
                self.assertEqual(len(content_updates), 3)
                all_content = "\n".join(
                    str(payload["content"]) for payload in content_updates
                )
                self.assertIn("/p/imported-slug", all_content)
                self.assertIn(
                    "/api/files/attachment-1/diagram%20one.png", all_content
                )
                state = json.loads((bundle / "import-state.json").read_text())
                self.assertEqual(state["status"], "complete")
                self.assertTrue(state["nodes"]["page:101"]["contentApplied"])
                with self.assertRaisesRegex(InputError, "already contains"):
                    push_bundle(
                        bundle,
                        "http://wrenlore.test",
                        "test-token",
                        None,
                        None,
                        "refuse",
                        False,
                        space_id,
                        None,
                        5,
                    )


class ArchiveValidationTests(unittest.TestCase):
    def test_missing_file(self) -> None:
        with self.assertRaisesRegex(InputError, "does not exist"):
            with ConfluenceArchive(Path("/definitely/missing/export.zip")):
                pass

    def test_invalid_zip(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "invalid.zip"
            path.write_bytes(b"not a zip")
            with self.assertRaisesRegex(InputError, "invalid ZIP"):
                with ConfluenceArchive(path):
                    pass

    def test_incomplete_zip(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "incomplete.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("entities.xml", "<hibernate-generic/>")
            with self.assertRaisesRegex(InputError, "incomplete"):
                with ConfluenceArchive(path):
                    pass

    def test_unsupported_version(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "old.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("entities.xml", "<hibernate-generic/>")
                archive.writestr(
                    "exportDescriptor.properties",
                    "createdByVersionNumber=7.0.0\nexportType=site\n",
                )
            with self.assertRaisesRegex(InputError, "unsupported Confluence"):
                with ConfluenceArchive(path):
                    pass

    def test_zip_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "unsafe.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("entities.xml", "<hibernate-generic/>")
                archive.writestr(
                    "exportDescriptor.properties",
                    "createdByVersionNumber=8.5.1\nexportType=site\n",
                )
                archive.writestr("../escape", "bad")
            with self.assertRaisesRegex(InputError, "unsafe ZIP entry"):
                with ConfluenceArchive(path):
                    pass

    def test_dtd_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "dtd.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(
                    "entities.xml",
                    '<!DOCTYPE x [<!ENTITY e "bad">]><hibernate-generic>&e;</hibernate-generic>',
                )
                archive.writestr(
                    "exportDescriptor.properties",
                    "createdByVersionNumber=8.5.1\nexportType=site\n",
                )
            with ConfluenceArchive(path) as source:
                with self.assertRaisesRegex(InputError, "forbidden DTD"):
                    from confluence_wrenlore_importer.parser import parse_export

                    parse_export(source)


if __name__ == "__main__":
    unittest.main()
