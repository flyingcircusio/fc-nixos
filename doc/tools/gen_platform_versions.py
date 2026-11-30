"""Generate the version-switcher payload ``src/_static/platform-versions.js``"""

from __future__ import annotations

import argparse
import json
import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import structlog

from tools._cli import DOC_ROOT, REPO_ROOT, configure_cli_logging
from tools.vcs_backend import VcsError, matched_entry

log = structlog.get_logger()

# Version format: two digits, dot, two digits (``26.05``).
VERSION_RE = re.compile(r"\d{2}\.\d{2}")


def is_version_dir(name: str) -> bool:
    """True for top-level src/ children that hold a version snapshot."""
    return bool(VERSION_RE.fullmatch(name))


@dataclass(frozen=True, slots=True)
class VersionEntry:
    """One declared version: where it comes from and how it is served.

    ``rev`` is the hg bookmark or git mirror branch
    ``checkout_versioned_docs`` resolves -- purely informational here,
    this tool never touches the repository.
    """

    ver: str
    ref: str
    status: str  # "stable" | "prerelease" | "sunsetting"

    @property
    def label(self) -> str:
        return f"{self.ver} ({self.status})"


@dataclass(frozen=True, slots=True)
class VersionSet:
    """The declared versions in canonical order: stable, then the rest."""

    stable: VersionEntry
    prereleases: tuple[VersionEntry, ...] = ()
    sunsettings: tuple[VersionEntry, ...] = ()

    def entries(self) -> list[VersionEntry]:
        return [self.stable, *self.prereleases, *self.sunsettings]


def _entry(section: str, raw: object, path: Path) -> VersionEntry:
    """Validate one TOML section into a :class:`VersionEntry`."""
    if not isinstance(raw, dict):
        msg = f"[{section}] must be a table, got {type(raw).__name__}"
        raise ValueError(msg)  # noqa: TRY004
    ver = raw.get("ver")
    ref = raw.get("ref")
    if not isinstance(ver, str) or not VERSION_RE.fullmatch(ver):
        msg = f"[{section}] ver must match NN.NN, got {ver!r}"
        raise ValueError(msg)
    if not isinstance(ref, str) or not ref:
        msg = f"[{section}] rev must be a non-empty string, got {ref!r}"
        raise ValueError(msg)
    return VersionEntry(
        ver=ver, ref=ref, status="stable" if section == "stable" else section
    )


def load_versions(path: Path) -> VersionSet:
    """Parse and validate ``platform-versions.toml``"""
    with path.open("rb") as fh:
        data = tomllib.load(fh)

    if "stable" not in data:
        msg = f"missing [stable] section in {path.name}"
        raise ValueError(msg)

    entries = [_entry("stable", data["stable"], path)]
    for section in ("prerelease", "sunsetting"):
        for raw in data.get(section, []):
            entries.append(_entry(section, raw, path))

    seen: set[str] = set()
    for entry in entries:
        if entry.ver in seen:
            msg = f"duplicate ver {entry.ver!r} in {path.name}"
            raise ValueError(msg)
        seen.add(entry.ver)

    return VersionSet(
        stable=entries[0],
        prereleases=tuple(e for e in entries[1:] if e.status == "prerelease"),
        sunsettings=tuple(e for e in entries[1:] if e.status == "sunsetting"),
    )


def page_id(rel: Path) -> str:
    """URL-shaped page-id for a tree-relative ``*.md`` path.

    ``.md`` is stripped and a trailing ``index`` component is folded
    away: ``getting-started/index.md`` is page-id ``getting-started``
    because zensical serves it at ``/getting-started/``. IDs must
    match the URLs the switcher concatenates (``<prefix><page-id>/``,
    also in version-switcher-fallback.js).
    """
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "index":
        parts.pop()
    return "/".join(parts)


def scan_page_ids(tree: Path, *, exclude_snapshots: bool = False) -> set[str]:
    """All page-ids below *tree* (URL-shaped, see :func:`page_id`).

    With ``exclude_snapshots`` top-level snapshot dirs (``tree/26.05/``)
    are skipped.
    """
    ids: set[str] = set()
    for page in tree.rglob("*.md"):
        rel = page.relative_to(tree)
        if exclude_snapshots and is_version_dir(rel.parts[0]):
            continue
        ids.add(page_id(rel))
    return ids


def build_payload(versions: VersionSet, matched: VersionEntry, src_root: Path) -> dict:
    """Build the switcher payload.

    ``matched`` is the primary manual as served from '/'
    Every other declared entry is a snapshot at ``/<ver>/`` whose
    inventory is scanned from ``src/<ver>/``.

    Shape:

        {"master": matched.ver,
         "versions": {ver: {"label", "status", "index"}},
         "pages": {page_id: [carrier vers without the master]}}

    Missing snapshots of declared versions and orphan snapshot dirs
    of undeclared versions are warned about.
    Snapshot pages without an equivalent in the primary branch, trigger the
    ``snapshot-extra-pages`` warning and appear nowhere in the
    payload.
    """
    entries = versions.entries()
    carrier_order = [entry.ver for entry in entries]

    master_inventory = scan_page_ids(src_root, exclude_snapshots=True)
    inventories: dict[str, set[str] | None] = {matched.ver: master_inventory}
    for entry in entries:
        if entry.ver == matched.ver:
            continue
        snapshot = src_root / entry.ver
        if snapshot.is_dir():
            inventory = scan_page_ids(snapshot)
            inventories[entry.ver] = inventory
            extras = sorted(inventory - master_inventory)
            if extras:
                log.warning(
                    "snapshot-extra-pages",
                    ver=entry.ver,
                    pages=extras,
                    count=len(extras),
                    hint=(
                        "page(s) have no master equivalent -- excluded "
                        "from the switcher payload; sync or remove them "
                        "in the snapshot source"
                    ),
                )
        else:
            inventories[entry.ver] = None
            log.warning(
                "snapshot-missing",
                ver=entry.ver,
                expected=str(snapshot),
                hint="run make checkout-versioned-docs",
            )

    declared = {entry.ver for entry in entries}
    if src_root.is_dir():
        for child in sorted(src_root.iterdir()):
            if (
                child.is_dir()
                and is_version_dir(child.name)
                and child.name not in declared
            ):
                log.warning(
                    "orphan-snapshot-dir",
                    ver=child.name,
                    path=str(child),
                    hint="not declared in platform-versions.toml; checkout-versioned-docs prunes it",
                )

    # Keys only for master pages with >= 1 snapshot carrier; carrier
    # lists in canonical entry order (stable, prereleases,
    # sunsettings) without the master. Insertion in sorted page-id
    # order keeps the dict key order deterministic.
    pages: dict[str, list[str]] = {}
    for page_id in sorted(master_inventory):
        carriers: list[str] = []
        for ver in carrier_order:
            if ver == matched.ver:
                continue
            inventory = inventories[ver]
            if inventory and page_id in inventory:
                carriers.append(ver)
        if carriers:
            pages[page_id] = carriers

    payload_versions = {
        entry.ver: {
            "label": entry.label,
            "status": entry.status,
            "index": "/" if entry.ver == matched.ver else f"/{entry.ver}/",
        }
        for entry in sorted(entries, key=lambda entry: entry.ver)
    }
    return {
        "master": matched.ver,
        "versions": payload_versions,
        "pages": pages,
    }


GENERATED_HEADER = (
    "/* Generated by tools/gen_platform_versions.py -- do not edit.\n"
    " * Source: platform-versions.toml + src/ file trees (make gen-platform-versions). */"
)


def render_js(payload: dict) -> str:
    """Render the payload as ``platform-versions.js``."""
    body = json.dumps(payload, indent=2, ensure_ascii=False)
    return f"{GENERATED_HEADER}\nwindow.PLATFORM_VERSIONS = {body};\n"


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry: ``python -m tools.gen_platform_versions``.

    Exit codes:
      - ``0`` (payload written, or already up to date)
      - ``1`` (unreadable src/, or an unresolved matched ref)
      - ``2`` (invalid platform-versions.toml).
    """
    configure_cli_logging()
    parser = argparse.ArgumentParser(
        prog="gen_platform_versions",
        description="Generate src/_static/platform-versions.js from platform-versions.toml and the src/ file trees.",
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
        help="Rev whose entry should be located at '/'. Will otherwise be auto-matched.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DOC_ROOT / "src" / "_static" / "platform-versions.js",
    )
    args = parser.parse_args(argv)

    try:
        versions = load_versions(args.versions)
    except ValueError as exc:
        log.exception("versions-invalid", path=str(args.versions), error=str(exc))
        return 2

    if not args.src.is_dir():
        log.error("src-missing", src=str(args.src))
        return 1

    try:
        matched = matched_entry(versions, args.repo, args.matched)
    except VcsError as exc:
        log.exception(
            "matched-ref-unresolved",
            repo=str(args.repo),
            error=str(exc),
        )
        return 1

    payload = build_payload(versions, matched, args.src)
    rendered = render_js(payload)
    if args.out.exists() and args.out.read_text() == rendered:
        log.info(
            "gen-platform-versions-unchanged",
            out=str(args.out),
            master=payload["master"],
            versions=len(payload["versions"]),
            versioned_pages=len(payload["pages"]),
        )
        return 0

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(rendered)
    log.info(
        "gen-platform-versions-done",
        out=str(args.out),
        master=payload["master"],
        versions=len(payload["versions"]),
        versioned_pages=len(payload["pages"]),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
