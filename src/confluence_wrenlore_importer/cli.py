from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

from . import __version__
from .bundle import create_plan, write_bundle, write_plan
from .errors import ImporterError, InputError
from .wrenlore import push_bundle


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="confluence-wrenlore-import",
        description=(
            "Safely parse a Confluence 8.5.1 XML export, create a deterministic "
            "Markdown/JSON bundle, or explicitly push a bundle through WrenLore's HTTP API."
        ),
    )
    parser.add_argument("--version", action="version", version=__version__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--export", type=Path, help="Confluence 8.5.1 XML export ZIP")
    source.add_argument("--bundle", type=Path, help="Existing generated bundle (for --import)")

    parser.add_argument("--target-workspace", help="Reviewable target workspace selector")
    parser.add_argument("--target-space", help="Exact WrenLore target space name")
    parser.add_argument("--target-space-id", help="Explicit WrenLore target space UUID")
    parser.add_argument(
        "--target-root", default="Imported Confluence", help="Wrapper page title"
    )
    parser.add_argument(
        "--root-mode",
        choices=("wrapper", "space-root"),
        default="wrapper",
        help="Create a wrapper page (default) or place source-space containers at space root",
    )
    parser.add_argument("--import-run", help="Stable import run identifier")

    output = parser.add_argument_group("plan and bundle output")
    output.add_argument("--dry-run", action="store_true", help="Parse/convert without external writes")
    output.add_argument("--plan-out", type=Path, help="Write deterministic dry-run plan JSON")
    output.add_argument("--bundle-out", type=Path, help="Write portable import bundle")
    output.add_argument(
        "--force",
        action="store_true",
        help="Replace bundle output or allow explicit duplicate updates",
    )

    direct = parser.add_argument_group("explicit direct WrenLore import")
    direct.add_argument("--import", dest="do_import", action="store_true")
    direct.add_argument("--wrenlore-url", help="WrenLore base URL, e.g. http://localhost:3050")
    direct.add_argument(
        "--auth-token",
        help="Normal WrenLore access JWT (or WRENLORE_AUTH_TOKEN); never an API-key JWT",
    )
    direct.add_argument("--cookie", help='Copied session cookie, e.g. "authToken=..."')
    direct.add_argument("--confirm-target-space-id")
    direct.add_argument("--confirm-target-space")
    direct.add_argument("--mapping-file", type=Path)
    direct.add_argument(
        "--on-duplicate",
        choices=("refuse", "skip", "update"),
        default="refuse",
    )
    direct.add_argument("--timeout", type=int, default=60)
    return parser


def run(args: argparse.Namespace) -> int:
    if args.bundle:
        if not args.do_import:
            raise InputError("--bundle is only valid with explicit --import")
        if any((args.bundle_out, args.plan_out, args.dry_run)):
            raise InputError("--bundle cannot be combined with dry-run or bundle-generation output")
        if not args.wrenlore_url:
            raise InputError("--import requires --wrenlore-url")
        auth_token = args.auth_token or os.environ.get("WRENLORE_AUTH_TOKEN")
        result = push_bundle(
            args.bundle.resolve(),
            args.wrenlore_url,
            auth_token,
            args.cookie,
            args.mapping_file.resolve() if args.mapping_file else None,
            args.on_duplicate,
            args.force,
            args.confirm_target_space_id,
            args.confirm_target_space,
            args.timeout,
        )
        print(
            "Import complete: "
            f"{result['pageCount']} pages, {result['attachmentCount']} attachments, "
            f"target={result['targetSpaceName']} ({result['targetSpaceId']})"
        )
        print(f"Mapping file: {result['mappingFile']}")
        return 0

    if args.do_import:
        raise InputError(
            "direct import consumes a reviewed bundle; first generate it, then run with --bundle --import"
        )
    if not args.target_space and not args.target_space_id:
        raise InputError("provide --target-space or --target-space-id")
    if args.target_space_id and not _looks_like_uuid(args.target_space_id):
        raise InputError("--target-space-id must be a UUID")
    if not args.dry_run and not args.bundle_out and not args.plan_out:
        raise InputError("choose --dry-run, --plan-out, or --bundle-out")
    import_run = args.import_run or _default_import_run(args.export)
    plan, model, conversion, page_order = create_plan(
        args.export.resolve(),
        import_run,
        args.target_workspace,
        args.target_space,
        args.target_space_id,
        args.target_root,
        args.root_mode,
    )
    if args.plan_out:
        write_plan(args.plan_out.resolve(), plan)
    if args.bundle_out:
        write_bundle(
            args.export.resolve(),
            args.bundle_out,
            plan,
            model,
            conversion,
            page_order,
            args.force,
        )
    target = plan["target"]
    target_label = target.get("spaceId") or target.get("space")
    summary = plan["summary"]
    print(
        f"Target: workspace={target.get('workspace') or '(token workspace)'} "
        f"space={target_label} rootMode={target['rootMode']} "
        f"root={target.get('rootPage') or '(space root)'}"
    )
    print(
        f"Plan complete: {summary['spaceCount']} spaces, {summary['pageCount']} pages, "
        f"{summary['attachmentCount']} attachments, {summary['warningCount']} warnings, "
        f"{summary['unresolvedLinkCount']} unresolved links, "
        f"{summary['skippedItemCount']} skipped items"
    )
    if args.plan_out:
        print(f"Plan: {args.plan_out.resolve()}")
    if args.bundle_out:
        print(f"Bundle: {args.bundle_out.resolve()}")
    if args.dry_run and not args.plan_out:
        print("Dry-run did not write a plan file; add --plan-out to retain it.")
    return 0


def _default_import_run(export_path: Path) -> str:
    stem = re.sub(r"[^a-zA-Z0-9._-]+", "-", export_path.stem).strip("-")
    return (stem or "confluence-import")[:100]


def _looks_like_uuid(value: str) -> bool:
    return bool(
        re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-"
            r"[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}",
            value,
        )
    )


def main() -> None:
    parser = build_parser()
    try:
        code = run(parser.parse_args())
    except ImporterError as exc:
        print(f"error: {exc}", file=sys.stderr)
        code = 2
    except KeyboardInterrupt:
        print("error: interrupted", file=sys.stderr)
        code = 130
    raise SystemExit(code)


if __name__ == "__main__":
    main()
