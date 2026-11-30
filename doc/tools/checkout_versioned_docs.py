"""Export non-matched ``platform-versions.toml`` revisions from local git into ``src/<ver>/``.

Missing revs or trees fail loudly.
Prereleases export ``doc/src/**`` verbatim.
Other versions export ``doc/src/<ver>/**``, apply content fixes, add ``search: exclude`` and a banner, and ensure ``index.md``.
Manifest caching skips unchanged entries and prunes stale dirs.
Run via ``make checkout-versioned-docs``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path

import structlog

from tools import snapshot_content_fixes
from tools._cli import DOC_ROOT, REPO_ROOT, configure_cli_logging
from tools.gen_platform_versions import (
    VersionEntry,
    load_versions,
)
from tools.snapshot_content_fixes import fix_tree
from tools.vcs_backend import (
    GitBackend,
    VcsError,
    matched_entry,
)


class NamespacedTreeError(Exception):
    """A non-prerelease revision lacks its ``doc/src/<ver>/`` tree."""
    
log = structlog.get_logger()

# Only doc/src of a revision becomes a snapshot: the whole tree for a
# prerelease, just the namespaced subtree for every other status.
MASTER_SUBTREE = Path("doc") / "src"


def namespaced_subtree(ver: str) -> Path:
    """Repo-relative subtree of a non-prerelease version's branch."""
    return MASTER_SUBTREE / ver


def namespaced_include(ver: str) -> str:
    """Archive include pattern for a non-prerelease version's subtree."""
    return f"{namespaced_subtree(ver).as_posix()}/**"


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
    return fingerprint_of(Path(__file__), Path(snapshot_content_fixes.__file__))


def load_manifest(path: Path) -> dict:
    if not path.is_file():
        return {}
    return json.loads(path.read_text())


def write_manifest(path: Path, manifest: dict) -> None:
    path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


def ensure_namespaced_tree(
    backend: GitBackend, entry: VersionEntry, ref: str
) -> None:
    """Fail loudly if *ref* lacks ``doc/src/<ver>/``.

    Non-prerelease revisions must have the namespaced subtree.
    Falling back to ``doc/src/`` is forbidden.
    """
    if backend.has_subtree(ref, namespaced_subtree(entry.ver).as_posix()):
        return
    msg = (
        f"{entry.status} ref {ref[:12]} for {entry.ver} lacks "
        f"doc/src/{entry.ver}/; point at the sunset move commit."
    )
    raise NamespacedTreeError(msg)


def checkout_version(
    backend: GitBackend,
    src_root: Path,
    entry: VersionEntry,
    ref: str,
) -> Path:
    """Export ``ref``'s docs as ``src_root/<ver>/``, replacing any prior tree

    Prereleases export ``doc/src/**``.
    Other statuses export ``doc/src/<ver>/**`` after checking the subtree.
    Exported pages land directly under ``src_root/<ver>/``.
    """
    if entry.status == "prerelease":
        subtree = MASTER_SUBTREE
    else:
        ensure_namespaced_tree(backend, entry, ref)
        subtree = namespaced_subtree(entry.ver)
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp) / "out"
        backend.export_tree(ref, subtree, staging)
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
        if (
            child.is_dir()
            and re.fullmatch(r"\d{2}\.\d{2}", child.name)
            and child.name not in keep
        ):
            shutil.rmtree(child)
            pruned.append(child.name)
            log.info("orphan-pruned", ver=child.name, path=str(child))
    return pruned


def run_checkout(
    versions_path: Path,
    src_root: Path,
    repo: Path,
    matched_ref: str | None = None,
) -> tuple[int, int, list[str]]:
    """Run version checkouts and return ``(checked_out, skipped, pruned)`` counts.

    The matched entry stays the local manual and is never checked out.
    Other entries export as snapshots, including non-matched ``[stable]`` from its namespaced tree.
    All snapshots get content fixes; non-prerelease ones also get search exclusion and a banner.
    """
    versions = load_versions(versions_path)
    backend = GitBackend(repo)
    manual = matched_entry(versions, repo, matched_ref)
    entries = [e for e in versions.entries() if e.ver != manual.ver]

    manifest_path = src_root / MANIFEST_NAME
    manifest = load_manifest(manifest_path)
    fingerprint = tool_fingerprint()
    recorded: dict = manifest.get("versions", {})
    same_tool = manifest.get("tool_sha256") == fingerprint

    result = {"tool_sha256": fingerprint, "versions": {}}
    checked = skipped = 0

    for entry in entries:
        ref = backend.resolve_ref(entry.ref)
        if same_tool and recorded.get(entry.ver, {}).get("ref") == ref:
            log.info("checkout-skipped", ver=entry.ver, ref=ref[:12])
            skipped += 1
            result["versions"][entry.ver] = {"ref": ref}
            continue
        tree = checkout_version(backend, src_root, entry, ref)
        log.info("checkout-placed", ver=entry.ver, ref=ref[:12], path=str(tree))
        fixed = fix_tree(tree)
        log.info("content-fixes-applied", ver=entry.ver, pages=fixed)
        if entry.status != "prerelease":
            ensure_version_index(tree, entry.ver)
            process_snapshot(tree, entry.ver, entry.status, manual.ver, src_root)
        result["versions"][entry.ver] = {"ref": ref}
        checked += 1

    pruned = prune_orphans(src_root, set(result["versions"]))
    write_manifest(manifest_path, result)
    return checked, skipped, pruned


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry: ``python -m tools.checkout_versioned_docs``.

    Exit codes: ``0`` (placed/skipped/pruned), ``1`` (rev resolution,
    export, or matched-ref failure), ``2`` (invalid
    platform-versions.toml).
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
    parser.add_argument(
        "--matched",
        metavar="REV",
        default=None,
        help="Rev whose entry IS the manual at '/' (default: the ACTIVE "
        "bookmark of an hg repo; in git mode GITHUB_REF_NAME, then "
        "the clone's checked-out branch)",
    )
    args = parser.parse_args(argv)

    try:
        checked, skipped, pruned = run_checkout(
            args.versions, args.src, args.repo, args.matched
        )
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
