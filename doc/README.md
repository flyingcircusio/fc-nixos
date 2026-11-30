# Flying Circus Platform Documentation

This directory builds the public manual of the Flying Circus NixOS
platform, infrastructure, components, Directory API, and changelog.
The documentation lives inside the `fc-nixos` repo, so `doc/src/`
always matches the code of the current platform branch.

Where the result is served:

- Production: <https://docs.flyingcircus.io> (built from the default branch)
- Staging: <https://doc.fcdocstag.fcio.net>

## Tech

- [Zensical](https://github.com/flyingcircusio/zensical) (Rust core,
  Python CLI), classic theme variant; local template overrides in
  `theme/` (the logo anchors link the manual index)
- Python-Markdown with pymdownx extensions; MyST `%` comment lines are
  stripped before parsing (the `md_comments` markdown extension)
- Self-hosted assets: fonts and the glightbox runtime are vendored
  under `src/_static/vendor/` -- no page loads anything from a CDN;
  content images get click-to-zoom via glightbox
- `use_directory_urls = false`: pages serve at `/<path>.html` URLs.
  Internal links must therefore target `.md` pages -- only those are
  rewritten to `.html` and link-validated by the build (this is why
  the snapshot banners emit `.md` links; see below)
- Build tooling via [appenv](https://github.com/flyingcircusio/appenv):
  a single-file Python tool that pins the environment from
  `pyproject.toml` / `uv.lock`.

## Development

No install step: `appenv` builds the venv on first use, every later
run reuses it. `./zensical` is a symlink to appenv.

### Live preview

```bash
make serve
```

This places the version snapshots and generates the switcher payload first,
then starts a live-reload server at `http://localhost:8000`.

On a fresh clone, `uv run zensical serve` doesn't provide a working version switcher.

### Full build

```bash
make    # checkout-versioned-docs -> gen-platform-versions -> html -> feeds
```

| Target | Effect |
| --- | --- |
| `make` | Full pipeline: place snapshots, generate switcher data, build HTML into `_build/`, generate the release-notes RSS feed |
| `make serve` | Placement + switcher data, then the live preview server |
| `make checkout-versioned-docs` | Places version snapshots under `src/<ver>/` from the revisions in `platform-versions.toml` |
| `make gen-platform-versions` | Regenerates `src/_static/platform-versions.js` (switcher payload) from `platform-versions.toml` and the page inventory |
| `make html` | Builds the static HTML into `_build/` |
| `make feeds` | Generates `_build/feed_rss.xml` (release-notes RSS, see [Release notes](#release-notes)) |
| `make test` | Runs the test suite in `tests/` (see [Tests](#tests)) |
| `make lint` / `make typecheck` | Dev-only quality gates: ruff (lint) and ty (type check) over `tools/` and `tests/` |
| `make check` | Full quality gate: `lint` + `typecheck` + `test` |
| `make clean` | Removes `_build/`, the placed `src/<ver>/` trees, and the placement manifest |

CI enforces `make check` -- the full gate of lint, type check, and
tests -- on every push touching `doc/**`.

Both tool targets accept `MATCHED=<rev>` to override the matched rev
(see [Versioned documentation](#versioned-documentation)).

### Running tools directly

```bash
uv run zensical build
uv run zensical serve
uv run zensical-feeds
uv run --module tools.checkout_versioned_docs
uv run --module tools.gen_platform_versions
uv run --module tools.manage_component_page ... # see "Adding a component page"
uv run --module tools.release_notes ...         # see "Release notes"
```

## Versioned documentation

The manual is versioned like the platform: the documentation lives in
`doc/src/` of the fc-nixos repo.
`platform-versions.toml` names the versions to publish.

The build places the currently checked out as the manual at `/` and
every other as a read-only snapshot under `/<ver>/`.

Other versions do not appear in the search.

### URL layout

| URL | Serves |
| --- | --- |
| `/` | manual index (the matched version) |
| `/components/ferretdb.html` | manual page |
| `/25.11/` | snapshot index |
| `/25.11/components/ferretdb.html` | the same page, 25.11 snapshot |
| `/de/security/data-protection.html` | German tree (unversioned) |

The version switcher appears only on pages that at least one other version also has.

### Configuration

The `src/_static/platform-versions.js` payload is **generated** by `make gen-platform-versions`.

Releases and sunsets are configured exclusively in `platform-versions.toml`

Versions are driven by `platform-versions.toml`

- a `[stable]` entry
- `[[prerelease]]` entries
- `[[sunsetting]]` entries

All have the git branches associated with them and a version number.

## Writing documentation

### Tree layout

| Path | State | Content |
| --- | --- | --- |
| `src/` | committed | English manual pages |
| `src/de/` | committed | German pages, served at `/de/<path>/`, each cross-links its English twin |
| `src/changes/` | committed | release-note pages `<year>/r<NNN>.md` + generated `index.md` |
| `src/components/` | committed | component pages `<name>.md` + generated overview `index.md` |
| `snippets/` | committed | shared text fragments (see [Snippets](#snippets)) |
| `theme/`, `src/_static/` | committed | theme overrides, CSS/JS, vendored fonts and lightbox |
| `zensical.toml` | committed | build config + hand-maintained nav |
| `src/<MM.YY>/` | generated, ignored | placed version snapshots |
| `src/_static/platform-versions.js` | generated, ignored | switcher payload |
| `src/.checkout-manifest.json` | generated, ignored | placement fingerprints (skip/redo bookkeeping) |

### Adding a component page

There is tooling to add a component page:

```bash
uv run --module tools.manage_component_page <name> --group "Databases"   # + optional --title
```

This creates `src/components/<name>.md` with some conventions.

Then manually add your component alphabetically in `src/components/index.md`.

To remove a component page, use:

```bash
uv run --module tools.manage_component_page <name> --remove
```

This replaces the page with a tombstone and renames the nav label to `<Label> (removed)`.
The page file stays on purpose: the switcher payload scan is file-existence based, so the version switcher keeps offering the snapshots' real documentation for
the removed component.

Then mark your component as `<Label> (removed)` in `src/components/index.md`.
The file and the entry in `src/components/index.md` can be fully removed once no sunset version has the component anymore.

### Snippets

Text that is identical on two or more pages belongs in the snippet library `snippets/`.
One file per notice, named after its topic and written as the complete admonition including a title:

    !!! warning "Title of the notice"
        The shared text, complete and self-contained. ...

Pages include a snippet right below their h1 via
`--8<-- "<name>.md"`.

### Release notes

Each release gets a page `src/changes/<year>/r<NNN>.md`:

1. **Generate** -- `./appenv python -m tools.release_notes
   platform-versions.toml 2026_034` renders the page from the VCS
   history (production branches), or -- while the release is being
   prepared -- a skeleton from the working-tree `changelog.d/`
   fragments; `--publish-date YYYY-MM-DD` overrides the date default.
   An existing page is never overwritten; the tool never commits.
2. **Complete manually** -- the release manager refines Impact notes
   and the channel URL (the metadata API may be unreachable) and
   commits the page.
3. **Refresh the index** -- `./appenv python -m tools.gen_changes_index`
   regenerates `src/changes/index.md`; move the nav "Changelog" entry
   in `zensical.toml` to the new page (manual -- the tools do not
   touch the nav).

Every release page carries its release date as `date:` frontmatter --
the one key both `tools.gen_changes_index` (archive tables) and the
RSS feed read. The feed: `make feeds` (or `./zensical-feeds`) runs the
[zensical-feeds](https://pypi.org/project/zensical-feeds/) companion
CLI after `make html` and writes `_build/feed_rss.xml` -- all release
pages back to 2021, newest first, deterministic (rebuilds are
byte-identical; CI ships the feed with the HTML artifact). Snapshot
copies under `src/<ver>/` can never match the anchored feed patterns,
index pages and marker pages (cancelled / never rolled out) stay out.
Browsers find the feed through the autodiscovery `<link>` in
`theme/main.html`; the feed config lives in the `[feeds]` table of
`zensical.toml`. There is no ICS calendar feed -- release notes are
not events.

## Continuous integration

`.github/workflows/docs.yml` builds the manual on every push touching
`doc/**` (and on `workflow_dispatch`) and uploads the HTML as a
workflow artifact; publishing happens elsewhere. The workflow's
action refs are pinned by `tests/test_docs_workflow.py`.

## Tests

```bash
make test
```
