"""Unit and integration tests for ``tools/checkout_versioned_docs.py``.

The contract suite (``test_checkout_versioned_docs.py``) drives the
tool end-to-end; these tests pin the pure helpers (frontmatter
manipulation, banner rendering, manifest round-trip), the
status-aware snapshot annotation with its log events, and the
placement pipeline's content-fix wiring on a minimal hg fixture.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from tests.helpers import git
from tools.checkout_versioned_docs import (
    MANIFEST_NAME,
    STATUS_CLAUSE,
    banner,
    collect_versioned_pages,
    filter_versioned_pages,
    frontmatter_with_search_exclude,
    is_versioned_page,
    load_manifest,
    process_snapshot,
    rewrite_unversioned_links,
    run_checkout,
    split_frontmatter,
    write_manifest,
)


def test_split_frontmatter_none() -> None:
    """Body without a leading ---: no frontmatter, text unchanged."""
    assert split_frontmatter("# page\n") == ("", "# page\n")


def test_split_frontmatter_with_block() -> None:
    """Leading --- ... --- block splits off with its delimiters."""
    text = "---\ntitle: T\n---\n\n# page\n"
    frontmatter, body = split_frontmatter(text)
    assert frontmatter == "---\ntitle: T\n---\n"
    assert body == "\n# page\n"


def test_split_frontmatter_at_eof() -> None:
    """Frontmatter running to EOF: empty body, no crash."""
    frontmatter, body = split_frontmatter("---\ntitle: T\n---")
    assert frontmatter == "---\ntitle: T\n---"
    assert body == ""


def test_split_frontmatter_unclosed_is_body() -> None:
    """A leading --- without a closing --- line is NOT frontmatter
    (e.g. a stray horizontal rule) -- everything stays in the body."""
    text = "---\nstray rule\n"
    assert split_frontmatter(text) == ("", text)


def test_search_exclude_inserted_after_delimiter() -> None:
    """No search: key yet: the block lands right after the opening ---."""
    assert frontmatter_with_search_exclude("---\ntitle: T\n---\n") == (
        "---\nsearch:\n  exclude: true\ntitle: T\n---\n"
    )


def test_search_exclude_left_alone_when_present() -> None:
    """A pre-existing search: key is not duplicated or rewritten
    (sunsetting trees come from backports that carry our conventions)."""
    text = "---\nsearch:\n  exclude: false\n---\n"
    assert frontmatter_with_search_exclude(text) == text


def test_is_versioned_page_defaults_false() -> None:
    """Missing frontmatter, missing key, false, or non-bool values all default to False."""
    assert not is_versioned_page("# page\n")
    assert not is_versioned_page("---\ntitle: T\n---\n# page\n")
    assert not is_versioned_page("---\nversioned: false\n---\n# page\n")
    assert not is_versioned_page('---\nversioned: "true"\n---\n# page\n')
    assert not is_versioned_page("---\n---\n# page\n")


def test_is_versioned_page_true() -> None:
    """Explicit ``versioned: true`` in YAML frontmatter returns True."""
    assert is_versioned_page("---\nversioned: true\n---\n# page\n")
    assert is_versioned_page("---\ntitle: T\nversioned: true\n---")


def test_collect_versioned_pages_skips_snapshots(tmp_path: Path) -> None:
    """Only ``*.md`` with ``versioned: true`` outside ``<NN.NN>/`` are collected."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "unversioned.md").write_text("# nope\n")
    (src / "explicit-false.md").write_text("---\nversioned: false\n---\n# nope\n")
    (src / "components").mkdir()
    (src / "components" / "pg.md").write_text("---\nversioned: true\n---\n# pg\n")
    # Snapshot dir must be ignored even if a page inside has versioned: true
    (src / "25.11").mkdir()
    (src / "25.11" / "old.md").write_text("---\nversioned: true\n---\n# old\n")

    assert collect_versioned_pages(src) == {"components/pg.md"}


def test_filter_versioned_pages_keeps_assets_and_prunes_empty_dirs(
    tmp_path: Path,
) -> None:
    """Unversioned markdown is deleted, empty dirs pruned, non-md assets kept."""
    tree = tmp_path / "tree"
    (tree / "components").mkdir(parents=True)
    (tree / "components" / "pg.md").write_text("# pg\n")
    (tree / "components" / "redis.md").write_text("# redis\n")
    (tree / "platform").mkdir()
    (tree / "platform" / "users.md").write_text("# users\n")
    (tree / "images").mkdir()
    (tree / "images" / "logo.png").write_bytes(b"PNG")

    filter_versioned_pages(tree, {"components/pg.md"})

    assert (tree / "components" / "pg.md").is_file()
    assert not (tree / "components" / "redis.md").exists()
    assert not (tree / "platform").exists()
    assert (tree / "images" / "logo.png").is_file()


def test_rewrite_unversioned_links() -> None:
    """Relative .md links to non-versioned pages are shifted out of <ver>/."""
    versioned = {"components/postgresql.md", "components/mariadb.md"}
    text = (
        "---\n"
        "title: PostgreSQL\n"
        "---\n"
        "See [connecting](../infrastructure/connecting.md#foo),\n"
        "[redis](redis.md),\n"
        '[mariadb](mariadb.md#bar "MariaDB"),\n'
        "[external](https://example.com/a.md#b),\n"
        "[anchor](#local),\n"
        "![diagram](../images/pg.png),\n"
        "`[inline](../infrastructure/connecting.md#foo)`,\n"
        "and:\n"
        "```markdown\n"
        "[fenced](../infrastructure/connecting.md#foo)\n"
        "```\n"
    )
    rewritten = rewrite_unversioned_links(
        text, Path("components/postgresql.md"), "25.11", versioned
    )
    assert "[connecting](../../infrastructure/connecting.md#foo)" in rewritten
    assert "[redis](../../components/redis.md)" in rewritten
    assert '[mariadb](mariadb.md#bar "MariaDB")' in rewritten
    assert "[external](https://example.com/a.md#b)" in rewritten
    assert "[anchor](#local)" in rewritten
    assert "![diagram](../images/pg.png)" in rewritten
    assert "`[inline](../infrastructure/connecting.md#foo)`" in rewritten
    assert "[fenced](../infrastructure/connecting.md#foo)" in rewritten


def test_rewrite_unversioned_links_from_root() -> None:
    """Root-level versioned pages prefix non-versioned links with ../."""
    rewritten = rewrite_unversioned_links(
        "See [support](support.md#hours).\n",
        Path("index.md"),
        "25.11",
        {"index.md"},
    )
    assert rewritten == "See [support](../support.md#hours).\n"


def test_manifest_round_trip(tmp_path: Path) -> None:
    """Missing manifest loads as {}; written manifest reads back equal."""
    path = tmp_path / MANIFEST_NAME
    assert load_manifest(path) == {}
    write_manifest(path, {"tool_sha256": "0" * 64, "versions": {}})
    assert load_manifest(path) == {
        "tool_sha256": "0" * 64,
        "versions": {},
    }


def test_banner_links_counterpart() -> None:
    """Counterpart exists in the manual: deep relative link to that page."""
    assert banner(
        "components/x", "25.11", "26.05", True, STATUS_CLAUSE["sunsetting"]
    ) == (
        '!!! warning "Documentation for platform version 25.11"\n'
        "    Platform version 25.11 is in sunsetting -- this page is kept"
        " for reference.\n"
        "    The stable documentation for this topic is the"
        " [26.05 version](../../components/x.md).\n\n"
    )


def test_banner_links_manual_without_counterpart() -> None:
    """No counterpart: the banner falls back to the manual index."""
    assert banner(
        "only-old", "25.11", "26.05", False, STATUS_CLAUSE["sunsetting"]
    ) == (
        '!!! warning "Documentation for platform version 25.11"\n'
        "    Platform version 25.11 is in sunsetting -- this page is kept"
        " for reference.\n"
        "    The stable documentation for this topic is the"
        " [26.05 manual](../index.md).\n\n"
    )


def test_process_snapshot_annotates_sunsetting(tmp_path: Path) -> None:
    """Frontmatter FIRST, banner second, body untouched; sunsetting wording
    and a snapshot-annotated log event carrying status and page count."""
    tree = tmp_path / "25.11"
    page = tree / "components" / "x.md"
    page.parent.mkdir(parents=True)
    page.write_text("# body\n")
    src = tmp_path / "src"
    src.mkdir()

    with capture_logs() as logs:
        count = process_snapshot(tree, "25.11", "sunsetting", "26.05", src)

    text = page.read_text()
    assert text.startswith("---\n")
    assert "exclude: true" in text.split("!!! warning", 1)[0]
    assert "is in sunsetting" in text
    assert "[26.05 manual](../../index.md)" in text
    assert text.endswith("\n# body\n")
    assert count == 1
    assert any(
        event["event"] == "snapshot-annotated"
        and event["ver"] == "25.11"
        and event["status"] == "sunsetting"
        and event["pages"] == 1
        for event in logs
    )


def test_process_snapshot_old_stable_wording(tmp_path: Path) -> None:
    """A non-matched stable snapshot: same treatment, but the wording
    never says 'sunsetting' -- its public status is stable."""
    tree = tmp_path / "26.05"
    page = tree / "y.md"
    tree.mkdir(parents=True)
    page.write_text("# body\n")
    src = tmp_path / "src"
    src.mkdir()

    count = process_snapshot(tree, "26.05", "stable", "26.11", src)

    text = page.read_text()
    assert "is an older version" in text
    assert "is in sunsetting" not in text
    assert "[26.11 manual](../index.md)" in text
    assert count == 1


def test_status_clause_covers_snapshot_statuses() -> None:
    """Every non-prerelease status has wording; none of the stable
    wording may say 'sunsetting'."""
    assert set(STATUS_CLAUSE) == {"stable", "sunsetting"}
    assert "sunsetting" not in STATUS_CLAUSE["stable"]


OLD_BANNER_PAGE = (
    "# old\n"
    "\n"
    "!!! warning\n"
    " Go to [the current version](legacy.md) for optimized support.\n"
    "\n"
    "See [local](../platform/local.md#nixos-local)"
    " for details.\n"
)


@pytest.fixture
def wired(tmp_path: Path) -> tuple[Path, Path, Path]:
    """(repo, src_root, versions): current 26.05 ACTIVE, sunsetting 25.11.

    Both branches sit on the same commit, whose ``doc/src/`` tree
    carries ``legacy.md``. The checked-out ``src_root`` marks
    ``legacy.md`` as ``versioned: true``.
    """
    repo = tmp_path / "repo"
    branch_src = repo / "doc" / "src"
    branch_src.mkdir(parents=True)
    remote_repo = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", remote_repo],
        capture_output=True,
        text=True,
        check=True,
    )
    git(repo, "init")
    git(repo, "remote", "add", "origin", str(remote_repo))
    (branch_src / "legacy.md").write_text(OLD_BANNER_PAGE)
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "25.11 doc/src tree")
    git(repo, "branch", "fc-25.11-production")
    git(repo, "branch", "fc-26.05-production")
    git(repo, "checkout", "fc-26.05-production")
    git(repo, "push", "origin", "fc-25.11-production")
    git(repo, "push", "origin", "fc-26.05-production")

    src = tmp_path / "doc" / "src"
    src.mkdir(parents=True)
    (src / "legacy.md").write_text("---\nversioned: true\n---\n# current\n")
    (repo / ".version").write_text("26.05")
    versions = tmp_path / "doc" / "platform-versions.toml"
    versions.write_text(
        '[stable]\nver = "26.05"\nref = "fc-26.05-production"\n'
        '\n[[sunsetting]]\nver = "25.11"\nref = "fc-25.11-production"\n'
    )
    return repo, src, versions


def test_run_checkout_fixes_then_annotates(
    wired: tuple[Path, Path, Path],
) -> None:
    """Placement pipeline on a dirty branch page: link-clean fixes run
    first (old banner stripped, dead target repaired), then the index
    stub (the fixture tree carries no index.md), then the
    search-exclude frontmatter and the new banner land -- each step
    logged with the version it touched."""
    repo, src, versions = wired

    with capture_logs() as logs:
        checked, skipped, pruned = run_checkout(versions, src, repo)

    assert (checked, skipped, pruned) == (1, 0, [])
    text = (src / "25.11" / "legacy.md").read_text()
    assert text.startswith("---\n")
    assert "](../platform/local.md#nixos-local)" in text
    assert '!!! warning "Documentation for platform version 25.11"' in text
    assert "# old" in text
    stub = (src / "25.11" / "index.md").read_text()
    assert "# Flying Circus platform 25.11" in stub
    assert stub.startswith("---\n")
    events = {event["event"]: event for event in logs}
    assert events["checkout-placed"]["ver"] == "25.11"
    assert events["version-index-stubbed"]["ver"] == "25.11"
    assert events["snapshot-annotated"]["ver"] == "25.11"
    assert events["snapshot-annotated"]["status"] == "sunsetting"
    assert events["snapshot-annotated"]["pages"] == 2
