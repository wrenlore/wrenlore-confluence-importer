# Convert Confluence XML to Markdown or import into WrenLore

A standalone, open-source Confluence migration tool for converting an Atlassian
Confluence Server or Data Center 8.5.1 XML export into portable Markdown and
JSON, or importing it into [WrenLore](https://github.com/wrenlore/wrenlore).
It preserves page hierarchy, attachments, internal links, labels, provenance,
and readable Confluence macro content.

Use it to:

- migrate an on-premises Confluence knowledge base to WrenLore;
- convert a Confluence XML backup/export ZIP to Markdown and a JSON manifest;
- inventory pages, attachments, macros, and unresolved links before migration;
- create a deterministic, reviewable import bundle without contacting a server;
- import through WrenLore's authenticated HTTP API when explicitly requested.

The migration pipeline is:

```text
Confluence 8.5.1 XML export
    → safe archive validation
    → pages, hierarchy, attachments, links, and macros
    → Markdown + JSON import bundle
    → optional WrenLore import
```

It is standalone:

- It has no WrenLore source-code dependency.
- It does not read or write the WrenLore database.
- Its only optional WrenLore integration is the public authenticated HTTP API.
- Direct writes require an explicit `--import` command against an already
  reviewed bundle.

The parser was built and verified against a real Confluence 8.5.1 site export.
That private export is not part of the tool or synthetic fixture.

## Requirements and setup

- Python 3.10 or newer
- No third-party runtime dependencies

```bash
git clone https://github.com/wrenlore/wrenlore-confluence-importer.git
cd wrenlore-confluence-importer
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
confluence-wrenlore-import --help
```

For a checkout-only run without installation:

```bash
PYTHONPATH=src python -m confluence_wrenlore_importer --help
```

Put private local exports under `./local-input/` if convenient. Both
`local-input/` and `out/` are ignored.

## Try a sample export offline

From the repository root with Python 3.10 or newer, run the following in a POSIX shell. This builds a synthetic ZIP from the test fixture, then converts it locally. You do not need a Confluence account, a WrenLore server or an API token.

```bash
mkdir -p out
PYTHONPATH=src python3 -c 'from pathlib import Path; from tests.test_importer import build_fixture_zip; build_fixture_zip(Path("out/mini.zip"))'
PYTHONPATH=src python3 -m confluence_wrenlore_importer \
  --export out/mini.zip --target-workspace Test --target-space Imported \
  --bundle-out out/mini --import-run example
```

Expect one space, three pages, one attachment, four warnings, one unresolved link and five skipped items. Open `out/mini/pages/doc/home-100.md` and follow the relative link to the child page. Compare the output with `tests/fixtures/confluence-851-mini/entities.xml`. The link should read `Open child`, and the child page should contain `print("safe")` inside a Python code block. If an earlier conversion left code blocks empty, regenerate the bundle from the original ZIP in a fresh directory and compare it before importing.

Read `out/mini/warnings.json` for the missing attachment, unresolved reference, removed script and unsupported macro. A successful conversion alone does not establish that the space is ready to migrate.

[Compare WrenLore with Confluence](https://wrenlore.com/confluence-alternative/) if you are choosing a destination. The Markdown bundle is usable independently.

## Supported input

The first implementation intentionally supports the observed format:

- Confluence Server/Data Center 8.5.1;
- XML `site` or `space` export ZIP;
- `entities.xml`;
- `exportDescriptor.properties`;
- attachment binaries in `attachments/...`, with the Confluence attachment
  entity ID in each ZIP entry comment.

The tool rejects a different Confluence version, an HTML export, a missing
descriptor/entities file, malformed XML, unsafe archive paths, encrypted
entries, symlinks, DTD/entity declarations, duplicate normalized entries, and
oversized archives with an operator-facing non-zero exit.

Only logical current pages and attachments are imported. Historical revisions,
drafts, deleted content, and attachments whose container page is not imported
are listed in `skippedItems`.

## Dry run

Dry-run parses the archive, builds and validates the hierarchy, discovers
attachments, converts every selected body, resolves links, analyzes macros, and
writes no external service.

```bash
confluence-wrenlore-import \
  --export ./local-input/confluence-8.5.1-export.zip \
  --target-workspace "Test" \
  --target-space "Imported" \
  --target-root "Confluence Import" \
  --dry-run \
  --plan-out ./out/import-plan.json \
  --import-run confluence-851-test
```

`--target-space-id <uuid>` is preferred when the destination already exists.
Otherwise `--target-space "Exact Name"` is recorded as a selector and can be
resolved through the WrenLore API during direct import.

The default tree is:

```text
selected WrenLore space
└── Confluence Import                 wrapper
    ├── First Confluence space        source-space container
    │   └── source page hierarchy
    └── Second Confluence space
        └── source page hierarchy
```

For `--root-mode space-root`, the wrapper is omitted, but a source-space
container is still created for every source space. This prevents root/title
collisions in full-site exports.

The deterministic plan includes:

- source archive name, version, build, export type, and SHA-256;
- configured target workspace, space/space ID, root, and root mode;
- source object counts and selected page/attachment counts;
- complete ordered page hierarchy;
- every source page ID, title, parent ID, source position/version, provenance,
  labels, target path/slug, output path, and attachment IDs;
- attachment provenance, ZIP source entry, output path, size, type, and CRC;
- warning counts and details;
- unsupported macro counts;
- unresolved links;
- skipped items and reasons.

No generation timestamp is included, so identical inputs and arguments produce
identical JSON.

## Generate a bundle

```bash
confluence-wrenlore-import \
  --export ./local-input/confluence-8.5.1-export.zip \
  --target-workspace "Test" \
  --target-space "Imported" \
  --target-root "Confluence Import" \
  --bundle-out ./out/import-bundle \
  --import-run confluence-851-test
```

Existing non-empty output is refused. Use `--force` only when replacing that
exact bundle directory is intended.

```text
out/import-bundle/
├── manifest.json
├── link-map.json
├── warnings.json
├── pages/
│   └── <space-key>/<title-slug>-<source-page-id>.md
└── attachments/
    └── <source-page-id>/<source-attachment-id>/<original-file-name>
```

`manifest.json` adds a SHA-256 for every bundled attachment. `link-map.json`
records the original reference, resolution status, source page, target source
ID, and rewritten bundle-relative URL. `warnings.json` is a compact operator
view of warnings and unsupported macros.

Validate a bundle without contacting WrenLore:

```bash
PYTHONPATH=src python - <<'PY'
from pathlib import Path
from confluence_wrenlore_importer.bundle import validate_bundle

manifest = validate_bundle(Path("./out/import-bundle").resolve())
print(manifest["summary"])
PY
```

## Optional direct WrenLore import

Direct import is implemented using only these authenticated external routes:

- `POST /api/spaces/` and `POST /api/spaces/info` to resolve/verify the target;
- `POST /api/pages/create`;
- `POST /api/pages/update` with `format: "markdown"`;
- `POST /api/files/upload`.

It creates containers and parent pages first, uploads attachments, then replaces
page content after actual WrenLore page/attachment IDs are known. Bundle-relative
links are rewritten to WrenLore page and file URLs in that final pass.

Build with an explicit destination ID when possible:

```bash
confluence-wrenlore-import \
  --export ./local-input/confluence-8.5.1-export.zip \
  --target-workspace "Test" \
  --target-space "Imported" \
  --target-space-id "00000000-0000-4000-8000-000000000000" \
  --target-root "Confluence Import" \
  --bundle-out ./out/import-bundle \
  --import-run confluence-851-test
```

Then use a normal WrenLore access JWT:

```bash
export WRENLORE_AUTH_TOKEN='copied-normal-access-jwt'

confluence-wrenlore-import \
  --bundle ./out/import-bundle \
  --wrenlore-url http://localhost:3050 \
  --import \
  --confirm-target-space-id "00000000-0000-4000-8000-000000000000"
```

Or use a copied browser/session cookie for local disposable testing:

```bash
confluence-wrenlore-import \
  --bundle ./out/import-bundle \
  --wrenlore-url http://localhost:3050 \
  --cookie "authToken=$WRENLORE_AUTH_TOKEN" \
  --import \
  --confirm-target-space-id "00000000-0000-4000-8000-000000000000"
```

If the bundle has only a space-name selector, direct import resolves an exact,
unique name through the API and requires the matching name confirmation:

```bash
confluence-wrenlore-import \
  --bundle ./out/import-bundle \
  --wrenlore-url http://localhost:3050 \
  --auth-token "$WRENLORE_AUTH_TOKEN" \
  --import \
  --confirm-target-space "Imported"
```

API-key JWTs are deliberately unsupported because WrenLore currently rejects
them. The importer follows neither HTTP redirects nor embedded URL credentials,
reducing the chance of forwarding a session token to another host.

### Retry and duplicate behavior

Direct import writes `import-state.json` inside the bundle by default. Override
that with `--mapping-file`. The state records:

- `importRun`;
- exact WrenLore API and resolved target space;
- wrapper/source-space/page mappings;
- source attachment → WrenLore attachment mappings;
- completion and counts.

The state is written atomically after each successful remote creation/upload.

- Default `--on-duplicate refuse`: stop when mappings already exist.
- `--on-duplicate skip`: reuse mapped pages/attachments and continue missing
  objects. This is the normal crash/retry mode.
- `--on-duplicate update --force`: update mapped pages and replace mapped
  attachments. Update is never enabled by `--force` alone.

Do not delete the mapping file to bypass duplicate protection: the WrenLore API
does not expose a migration-source-ID lookup, so recreating without state can
make duplicates.

## Conversion behavior

Converted portable Markdown covers:

- headings and paragraphs;
- bold, italic, strikethrough, inline code, and fenced code blocks;
- bullet, numbered, and task lists;
- links and images;
- tables;
- blockquotes;
- Confluence layouts;
- attachment references;
- Confluence storage-format page links;
- common HTTP Confluence page-ID/display URLs.

Handled macros include code, info/tip/note/warning/panel, status, view-file,
details, and task/layout structures. Dynamic macros such as TOC, children,
recently updated, contributors, livesearch, spaces, and content-by-label become
readable placeholders with warnings because their results require a live
Confluence query. Unknown macros preserve visible body text and emit a warning.
Macro content is never silently discarded.

The converter ignores event attributes and raw styling, removes script/style and
embedded object content, rejects executable/data/file URL schemes, and escapes
text that could become raw HTML in Markdown. It never opens or executes an
attachment.

## Tests

The committed fixture is:

```text
tests/fixtures/confluence-851-mini/
```

It is entirely synthetic and is packaged into a temporary ZIP by the test suite.

```bash
PYTHONPATH=src python -m unittest discover -v
```

Determinism check:

```bash
confluence-wrenlore-import --export ./local-input/confluence-8.5.1-export.zip \
  --target-workspace Test --target-space Imported \
  --target-root "Confluence Import" \
  --bundle-out ./out/run-a --import-run confluence-851-test

confluence-wrenlore-import --export ./local-input/confluence-8.5.1-export.zip \
  --target-workspace Test --target-space Imported \
  --target-root "Confluence Import" \
  --bundle-out ./out/run-b --import-run confluence-851-test

diff -ru ./out/run-a ./out/run-b
```

## Known limitations

- Only the observed Confluence 8.5.1 XML format is supported. HTML exports and
  other Confluence versions are rejected rather than guessed.
- Historical versions, drafts, deleted pages/attachments, comments, page
  restrictions, user accounts, watchers, reactions, and permissions are not
  migrated.
- User keys and timestamps are retained as provenance in the manifest; they are
  not applied to WrenLore ownership/audit timestamps.
- Dynamic and third-party macros cannot retain live behavior. Visible bodies are
  retained where available, with warnings.
- Title-only internal links are ambiguous when a source space has duplicate page
  titles. The lowest deterministic source ID is selected and every affected page
  is warned.
- An attachment reference with no current binary or no matching current-page
  attachment remains a `confluence://attachment/...` URL and is warned.
- Direct import relies on WrenLore's current Markdown parser and existing
  authenticated page/file endpoints. It does not preserve source slugs or
  Confluence editor JSON.
- Direct import has unit coverage for API sequencing/payloads, target-link
  rewriting, mapping state, and duplicate refusal. It was also smoke-tested
  successfully against a disposable WrenLore instance, including page and
  attachment read-back through the API. A separate disposable rehearsal is
  still recommended before using it on an important target.

## Troubleshooting

`unsupported Confluence export version`
: Confirm the export was created by 8.5.1. This first parser intentionally does
  not assume adjacent versions have identical entities.

`incomplete Confluence XML export`
: Re-export with attachments enabled and ensure `entities.xml` and
  `exportDescriptor.properties` are at the ZIP root.

`missing-attachment-file`
: The XML contains current metadata but the archive has no binary with that
  entity-ID ZIP comment. Re-export with attachments enabled or accept the
  reported skipped item.

`unresolved-link` / `unresolved-attachment`
: Review `link-map.json` and `warnings.json`. The original destination is
  preserved when safe so it can be repaired manually.

`mapping file already contains imported objects`
: Use `--on-duplicate skip` to resume. Use update only with `--force` after
  reviewing the existing mapping and destination.

HTTP 401 during direct import
: Use a normal unexpired WrenLore access JWT or browser `authToken` cookie for
  the same workspace as the target space. API-key JWT authentication is not
  implemented by WrenLore.
