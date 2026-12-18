"""Export non-matched ``platform-versions.toml`` revisions from local git into ``src/<ver>/``.

Missing revs or trees fail loudly.
Only ``*.md`` pages marked ``versioned: true`` in the frontmatter of the
currently checked-out ``src/`` tree are picked from other branches
(defaulting to unversioned when omitted).
Prereleases export those versioned pages verbatim.
Other versions apply content fixes, add ``search: exclude`` and a banner,
and ensure ``index.md``.
Manifest caching skips unchanged entries and prunes stale dirs.
Run via ``make checkout-versioned-docs``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import posixpath
import re
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path

import structlog
from ruamel.yaml import YAML

from tools._cli import DOC_ROOT, REPO_ROOT, configure_cli_logging
from tools.gen_platform_versions import (
    VersionEntry,
    is_version_dir,
    load_versions,
)
from tools.vcs_backend import (
    GitBackend,
    VcsError,
)

log = structlog.get_logger()

_YAML = YAML(typ="safe")

# Manifest lives (hidden) at the src/ root, beside the snapshot dirs.
MANIFEST_NAME = ".checkout-manifest.json"

# `search:` key in frontmatter (nested form: `search:\n  exclude: true`)
SEARCH_KEY_RE = re.compile(r"(?m)^search:")

SEARCH_EXCLUDE_BLOCK = "search:\n  exclude: true\n"

# Warning-banner sentence body per non-prerelease snapshot status. A
# non-matched [stable] gets the sunsetting treatment (search
# exclusion + banner) but its public status is stable: the wording
# must never say "sunsetting".
STATUS_CLAUSE = {
    "stable": "is an older version",
    "sunsetting": "is in sunsetting",
}


def fingerprint_of(*files: Path) -> str:
    """sha256 over the concatenated bytes of *files* (stable order)."""
    digest = hashlib.sha256()
    for file in files:
        digest.update(file.read_bytes())
    return digest.hexdigest()


def tool_fingerprint() -> str:
    """sha256 of this module AND the fix table -- editing either re-places."""
    return fingerprint_of(Path(__file__))


def load_manifest(path: Path) -> dict:
    if not path.is_file():
        return {}
    return json.loads(path.read_text())


def write_manifest(path: Path, manifest: dict) -> None:
    path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


def is_versioned_page(text: str) -> bool:
    """Return True if text has YAML frontmatter with ``versioned: true``."""
    frontmatter, _ = split_frontmatter(text)
    if not frontmatter:
        return False
    inner = frontmatter.removeprefix("---\n").rsplit("---", 1)[0]
    data = _YAML.load(inner)
    return isinstance(data, dict) and data.get("versioned") is True


def collect_versioned_pages(src_root: Path) -> set[str]:
    """Return ``src_root``-relative POSIX paths of ``*.md`` pages marked ``versioned: true``.

    Top-level snapshot directories (``<NN.NN>/``) are skipped.
    """
    if not src_root.is_dir():
        return set()
    pages: set[str] = set()
    for page in sorted(src_root.rglob("*.md")):
        rel = page.relative_to(src_root)
        if is_version_dir(rel.parts[0]):
            continue
        if is_versioned_page(page.read_text(encoding="utf-8")):
            pages.add(rel.as_posix())
    return pages


def filter_versioned_pages(tree: Path, versioned_pages: set[str]) -> None:
    """Keep only ``*.md`` files in *tree* whose relative path is in *versioned_pages*.

    Removes unversioned markdown files and any directories left empty.
    Non-markdown assets (images, etc.) are preserved.
    """
    for page in list(tree.rglob("*.md")):
        if page.relative_to(tree).as_posix() not in versioned_pages:
            page.unlink()
    for directory in sorted(
        (p for p in tree.rglob("*") if p.is_dir()),
        key=lambda p: len(p.parts),
        reverse=True,
    ):
        if not any(directory.iterdir()):
            directory.rmdir()


# Matches fenced code blocks, inline code spans, or non-image markdown links
# so link rewriting skips code examples and image references.
_LINK_OR_CODE_RE = re.compile(
    r"(?m)^[ \t]*(?:`{3,}|~{3,})[^\n]*\n[\s\S]*?^[ \t]*(?:`{3,}|~{3,})[ \t]*$"
    r"|`+[^`\n]+`+"
    r"|(?<!!)\[(?P<label>[^\]]*)\]\((?P<dest>[^)\n]+)\)"
)

_URI_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _rewrite_link_target(
    dest: str, page_dir: str, ver: str, versioned_pages: set[str]
) -> str:
    """Rewrite a markdown link destination if it targets a non-versioned ``.md`` page."""
    stripped = dest.strip()
    if not stripped:
        return dest

    # Preserve optional title: `path.md#frag "title"`
    parts = stripped.split(None, 1)
    url = parts[0]
    title_suffix = f" {parts[1]}" if len(parts) > 1 else ""

    if url.startswith(("#", "/")) or _URI_SCHEME_RE.match(url):
        return dest

    # Split query/fragment from the file path
    path_part = url
    suffix = ""
    for sep in ("?", "#"):
        if sep in path_part:
            idx = path_part.index(sep)
            suffix = path_part[idx:] + suffix
            path_part = path_part[:idx]

    if not path_part.endswith(".md"):
        return dest

    resolved = posixpath.normpath(
        posixpath.join(page_dir, path_part) if page_dir != "." else path_part
    )
    if resolved == ".." or resolved.startswith("../"):
        return dest
    if resolved in versioned_pages:
        return dest

    start = posixpath.join(ver, page_dir) if page_dir != "." else ver
    new_path = posixpath.relpath(resolved, start=start)
    return f"{new_path}{suffix}{title_suffix}"


def rewrite_unversioned_links(
    text: str, page_rel: Path, ver: str, versioned_pages: set[str]
) -> str:
    """Rewrite relative ``.md`` links to non-versioned pages out of ``<ver>/``."""
    frontmatter, body = split_frontmatter(text)
    page_dir = page_rel.parent.as_posix()

    def _replace(match: re.Match[str]) -> str:
        dest = match.group("dest")
        if dest is None:
            return match.group(0)
        new_dest = _rewrite_link_target(dest, page_dir, ver, versioned_pages)
        if new_dest == dest:
            return match.group(0)
        return f"[{match.group('label')}]({new_dest})"

    return frontmatter + _LINK_OR_CODE_RE.sub(_replace, body)


def fix_snapshot_links(tree: Path, ver: str, versioned_pages: set[str]) -> int:
    """Rewrite relative links to non-versioned pages across *tree*."""
    fixed = 0
    for page in sorted(tree.rglob("*.md")):
        page_rel = page.relative_to(tree)
        original = page.read_text(encoding="utf-8")
        updated = rewrite_unversioned_links(original, page_rel, ver, versioned_pages)
        if updated != original:
            page.write_text(updated, encoding="utf-8")
            fixed += 1
    if fixed:
        log.info("snapshot-links-fixed", ver=ver, pages=fixed)
    return fixed


def checkout_version(
    backend: GitBackend,
    src_root: Path,
    entry: VersionEntry,
    ref: str,
    versioned_pages: set[str],
) -> Path:
    """Export ref's ``doc/src/**`` into ``src_root/<ver>/``, keeping only *versioned_pages*.

    Rewrites relative links to non-versioned pages so they resolve against
    ``src_root/`` instead of ``src_root/<ver>/``.
    Replaces any prior ``src_root/<ver>/`` tree.
    """
    subtree = Path("doc") / "src"
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp) / "out"
        backend.export_tree(ref, subtree, staging)
        filter_versioned_pages(staging, versioned_pages)
        fix_snapshot_links(staging, entry.ver, versioned_pages)
        target = src_root / entry.ver
        if target.exists():
            shutil.rmtree(target)
        shutil.move(str(staging), str(target))
    return target


def split_frontmatter(text: str) -> tuple[str, str]:
    """Split into (frontmatter-with-delimiters, body); ("", text) if none."""
    if not text.startswith("---\n"):
        return "", text
    end = text.find("\n---", 4)
    if end == -1:
        return "", text
    close_end = text.find("\n", end + 1)
    if close_end == -1:
        return text, ""
    return text[: close_end + 1], text[close_end + 1 :]


def frontmatter_with_search_exclude(frontmatter: str) -> str:
    """A frontmatter block (with delimiters) carrying the search key.

    The key is inserted right after the opening delimiter -- unless a
    ``search:`` key is already there (left alone; sunsetting trees come
    from backports that carry our conventions).
    """
    if SEARCH_KEY_RE.search(frontmatter):
        return frontmatter
    return frontmatter.replace("---\n", f"---\n{SEARCH_EXCLUDE_BLOCK}", 1)


def process_snapshot(
    tree: Path, ver: str, status: str, stable_ver: str, src_root: Path
) -> int:
    """Frontmatter + banner on every page of a non-prerelease snapshot."""
    clause = STATUS_CLAUSE[status]
    count = 0
    for page in sorted(tree.rglob("*.md")):
        page_id = page.relative_to(tree).with_suffix("").as_posix()
        counterpart = (src_root / f"{page_id}.md").is_file()
        frontmatter, body = split_frontmatter(page.read_text())
        if frontmatter:
            frontmatter = frontmatter_with_search_exclude(frontmatter)
        else:
            frontmatter = f"---\n{SEARCH_EXCLUDE_BLOCK}---\n"
        page.write_text(
            frontmatter
            + "\n"
            + banner(page_id, ver, stable_ver, counterpart, clause)
            + body.lstrip("\n")
        )
        count += 1
    log.info("snapshot-annotated", ver=ver, status=status, pages=count)
    return count


def banner(
    page_id: str, ver: str, stable_ver: str, counterpart: bool, clause: str
) -> str:
    """Warning banner; links the stable counterpart if it exists."""
    # .md targets: zensical rewrites (and link-validates) only .md page
    # refs -- extensionless links pass through raw and 404 on static
    # hosting that does not negotiate .html.
    up = "../" * (page_id.count("/") + 1)
    if counterpart:
        target = f"{up}{page_id}.md"
        where = f"the [{stable_ver} version]({target})"
    else:
        where = f"the [{stable_ver} manual]({up}index.md)"
    return (
        f'!!! warning "Documentation for platform version {ver}"\n'
        f"    Platform version {ver} {clause} -- this page is kept for reference.\n"
        f"    The stable documentation for this topic is {where}.\n\n"
    )


# Minimal version-root page for slimmed snapshot trees (see
# :func:`ensure_version_index`): the banner and frontmatter are added
# by :func:`process_snapshot` like on every snapshot page.
VERSION_INDEX_STUB = (
    "# Flying Circus platform {ver}\n"
    "\n"
    "This is the archived documentation of platform version {ver};"
    " unversioned pages live in the current manual.\n"
)


def ensure_version_index(tree: Path, ver: str) -> bool:
    """Write a minimal ``index.md`` stub if *tree* lacks one.

    Missing index pages would 404 at ``/<ver>/``.
    Write before snapshot processing so the stub gets normal page transforms.
    Return True if written; leave existing files untouched.
    """
    index = tree / "index.md"
    if index.exists():
        return False
    index.write_text(VERSION_INDEX_STUB.format(ver=ver), encoding="utf-8")
    log.info("version-index-stubbed", ver=ver)
    return True


def prune_orphans(src_root: Path, keep: set[str]) -> list[str]:
    """Remove undeclared ``src/<NN.NN>/`` snapshot dirs; return their names."""
    pruned = []
    if not src_root.is_dir():
        return pruned
    for child in sorted(src_root.iterdir()):
        if child.is_dir() and is_version_dir(child.name) and child.name not in keep:
            shutil.rmtree(child)
            pruned.append(child.name)
            log.info("orphan-pruned", ver=child.name, path=str(child))
    return pruned


def run_checkout(
    versions_path: Path,
    src_root: Path,
    repo: Path,
) -> tuple[int, int, list[str]]:
    """Run version checkouts and return ``(checked_out, skipped, pruned)`` counts.

    The currently check out branch stays the local manual.
    Other entries are exported as snapshots, filtered to pages marked
    ``versioned: true`` in ``src_root``.
    Non-prerelease snapshots also get search exclusion and a banner.
    """
    versions = load_versions(versions_path)
    backend = GitBackend(repo)
    current_version = (repo / ".version").read_text().strip()
    entries = [e for e in versions.entries() if e.ver != current_version]

    versioned_pages = collect_versioned_pages(src_root)
    sorted_versioned = sorted(versioned_pages)

    manifest_path = src_root / MANIFEST_NAME
    manifest = load_manifest(manifest_path)
    fingerprint = tool_fingerprint()
    recorded: dict = manifest.get("versions", {})
    same_tool = manifest.get("tool_sha256") == fingerprint
    same_pages = manifest.get("versioned_pages") == sorted_versioned

    result = {
        "tool_sha256": fingerprint,
        "versioned_pages": sorted_versioned,
        "versions": {},
    }
    checked = skipped = 0

    for entry in entries:
        assert entry.ref
        ref = backend.resolve_ref(entry.ref)
        if same_tool and same_pages and recorded.get(entry.ver, {}).get("ref") == ref:
            log.info("checkout-skipped", ver=entry.ver, ref=ref[:12])
            skipped += 1
            result["versions"][entry.ver] = {"ref": ref}
            continue
        tree = checkout_version(backend, src_root, entry, ref, versioned_pages)
        log.info("checkout-placed", ver=entry.ver, ref=ref[:12], path=str(tree))
        if entry.status != "prerelease":
            ensure_version_index(tree, entry.ver)
            process_snapshot(tree, entry.ver, entry.status, current_version, src_root)
        result["versions"][entry.ver] = {"ref": ref}
        checked += 1

    pruned = prune_orphans(src_root, set(result["versions"]))
    write_manifest(manifest_path, result)
    return checked, skipped, pruned


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry: ``python -m tools.checkout_versioned_docs``.

    Exit codes: ``0`` (placed/skipped/pruned), ``1`` (rev resolution,
    export failure), ``2`` (invalid platform-versions.toml).
    """
    configure_cli_logging()
    parser = argparse.ArgumentParser(
        prog="checkout_versioned_docs",
        description="Place src/<ver>/ snapshots from local revisions (hg working copy or git mirror clone).",
    )
    parser.add_argument(
        "--versions", type=Path, default=DOC_ROOT / "platform-versions.toml"
    )
    parser.add_argument("--src", type=Path, default=DOC_ROOT / "src")
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)

    try:
        checked, skipped, pruned = run_checkout(args.versions, args.src, args.repo)
    except ValueError as exc:
        log.exception("versions-invalid", path=str(args.versions), error=str(exc))
        return 2
    except VcsError as exc:
        log.exception("checkout-failed", error=str(exc))
        return 1

    log.info("checkout-done", checked=checked, skipped=skipped, pruned=pruned)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
