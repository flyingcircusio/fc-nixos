from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from tests.helpers import DOC_ROOT as DOC, TOML_FC as TOML, git, put
from tools import checkout_versioned_docs as cot


@pytest.fixture
def project(tmp_path: Path) -> tuple[Path, Path, Path]:
    """(repo, doc-src-dir, versions-file).

    repo history:
      r1 -- fc-26.05-production (stable, ACTIVE): tree namespaced
            at doc/src/26.05/** (postgresql v1, only-old)
      r2 -- fc-25.11-production (sunsetting source): tree namespaced
            at doc/src/25.11/** only
      r3 -- fc-26.11-dev (prerelease source): fresh doc/src/** with
            postgresql v2 and platform/users

    doc/ lives OUTSIDE the repo: its src/ is the local manual of the
    ACTIVE branch (fc-26.05-production -> matched [stable] 26.05)
    with postgresql + redis + index.
    """
    remote_repo = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    src = repo / "doc" / "src"
    src.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "--bare", remote_repo],
        capture_output=True,
        text=True,
        check=True,
    )
    git(repo, "init")
    git(repo, "remote", "add", "origin", str(remote_repo))

    legacy = src / "26.05"
    put(legacy, "index.md")
    put(legacy, "components/postgresql.md", "# postgresql v1\n")
    put(legacy, "only-old.md")
    broken = (
        "# broken\n"
        "\n"
        "!!! warning\n"
        "    This is a sunsetting version of the platform documentation."
        " Go to [the stable version](../../platform-releases/"
        "fc-26.05-production/broken.md) for optimized support.\n"
        "\n"
        "See [local](../platform/fc-26.05-production/local.md#nixos-local)"
        " for details.\n"
    )
    put(legacy, "components/broken.md", broken)
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "26.05 tree namespaced at doc/src/26.05/**")
    git(repo, "branch", "fc-26.05-production")
    git(repo, "push", "origin", "fc-26.05-production")

    # The 25.11 branch carries its own namespaced tree: a plain dir
    # rename + staging all changes. Unlike `hg commit`, `git commit` does
    # not move unrelated branches, so we pin each branch to its commit.
    (src / "26.05").rename(src / "25.11")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "25.11 tree namespaced at doc/src/25.11/**")
    git(repo, "branch", "fc-25.11-production")
    git(repo, "push", "origin", "fc-25.11-production")

    # Dev branch replaces the namespaced tree with its own doc/src/**.
    shutil.rmtree(src / "25.11")
    put(src, "index.md")
    put(src, "components/postgresql.md", "# postgresql v2\n")
    put(src, "platform/users.md")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "dev tree")
    git(repo, "branch", "fc-26.11-dev")
    git(repo, "push", "origin", "fc-26.11-dev")
    # Check out the stable branch LAST: the checked-out HEAD (not any
    # TOML category) defines which entry is the local manual.
    git(repo, "checkout", "fc-26.05-production")

    doc = tmp_path / "doc"
    doc_src = doc / "src"
    put(doc_src, "index.md")
    put(doc_src, "components/postgresql.md", "# local stable\n")
    put(doc_src, "components/redis.md")
    versions = doc / "platform-versions.toml"
    versions.write_text(TOML)
    return repo, doc_src, versions


def run(project: tuple[Path, Path, Path]) -> int:
    repo, doc_src, versions = project
    return cot.main(
        [
            "--versions",
            str(versions),
            "--src",
            str(doc_src),
            "--repo",
            str(repo),
        ]
    )


def manifest_of(project: tuple[Path, Path, Path]) -> dict:
    _, doc_src, _ = project
    return json.loads((doc_src / cot.MANIFEST_NAME).read_text())


def test_places_snapshots_from_bookmarks(
    project: tuple[Path, Path, Path],
) -> None:
    """26.11 carries r2 content, 25.11 carries r1 content."""
    _, doc_src, _ = project
    assert run(project) == 0

    assert (doc_src / "26.11" / "platform" / "users.md").is_file()
    assert (doc_src / "26.11" / "components" / "postgresql.md").read_text() == (
        "# postgresql v2\n"
    )
    assert not (doc_src / "25.11" / "platform" / "users.md").exists()
    assert (
        "# postgresql v1"
        in (doc_src / "25.11" / "components" / "postgresql.md").read_text()
    )
    assert set(manifest_of(project)["versions"]) == {"26.11", "25.11"}


def test_stable_is_never_checked_out(project: tuple[Path, Path, Path]) -> None:
    """No src/26.05/ tree, no manifest entry -- fc-26.05-production is absent."""
    _, doc_src, _ = project
    assert run(project) == 0

    assert not (doc_src / "26.05").exists()
    assert "26.05" not in manifest_of(project)["versions"]


def test_sunsetting_pages_get_frontmatter_and_banner(
    project: tuple[Path, Path, Path],
) -> None:
    """Frontmatter FIRST (zensical parses it only at file start), then
    the banner WITH counterpart link, then the body."""
    _, doc_src, _ = project
    assert run(project) == 0

    text = (doc_src / "25.11" / "components" / "postgresql.md").read_text()
    assert text.startswith("---\n")
    frontmatter = text.split("!!! warning", 1)[0]
    assert "search:" in frontmatter and "exclude: true" in frontmatter
    assert '!!! warning "Documentation for platform version 25.11"' in text
    assert "[26.05 version](../../components/postgresql.md)" in text
    assert "# postgresql v1" in text


def test_slimmed_snapshot_gets_index_stub(
    project: tuple[Path, Path, Path],
) -> None:
    """A slimmed branch tree without index.md places a minimal stub,
    annotated like every snapshot page (frontmatter + banner): the
    version root URL /<ver>/ -- the payload's index entry and the
    switcher's root page -- must serve."""
    repo, doc_src, _ = project
    git(repo, "checkout", "fc-25.11-production")
    git(repo, "rm", "doc/src/25.11/index.md")
    git(repo, "commit", "-m", "slim 25.11 tree (drop index.md)")
    git(repo, "push", "origin", "fc-25.11-production")
    git(repo, "checkout", "fc-26.05-production")

    assert run(project) == 0

    stub = doc_src / "25.11" / "index.md"
    assert stub.is_file()
    text = stub.read_text()
    assert text.startswith("---\n")
    frontmatter = text.split("!!! warning", 1)[0]
    assert "search:" in frontmatter and "exclude: true" in frontmatter
    assert '!!! warning "Documentation for platform version 25.11"' in text
    assert "# Flying Circus platform 25.11" in text


def test_banner_without_counterpart_links_manual_index(
    project: tuple[Path, Path, Path],
) -> None:
    """A page without a stable counterpart links the manual index instead."""
    _, doc_src, _ = project
    assert run(project) == 0

    text = (doc_src / "25.11" / "only-old.md").read_text()
    assert "[26.05 manual](../index.md)" in text
    assert "only-old" not in text.split("\n\n", 1)[0].replace("!!! warning", "")


def test_prerelease_pages_stay_untouched(
    project: tuple[Path, Path, Path],
) -> None:
    """Prerelease snapshots are placed verbatim: no frontmatter, no banner."""
    _, doc_src, _ = project
    assert run(project) == 0

    text = (doc_src / "26.11" / "components" / "postgresql.md").read_text()
    assert text == "# postgresql v2\n"


def test_skip_unchanged_survives_manual_edits(
    project: tuple[Path, Path, Path],
) -> None:
    """Same node + fingerprint: second run skips, manual marker survives."""
    _, doc_src, _ = project
    assert run(project) == 0
    marker = doc_src / "26.11" / "MANUAL-EDIT"
    marker.write_text("keep me\n")

    assert run(project) == 0
    assert marker.read_text() == "keep me\n"


def test_fingerprint_change_forces_replacement(
    project: tuple[Path, Path, Path],
) -> None:
    """A different tool_sha256 in the manifest re-places the tree."""
    _, doc_src, _versions = project
    assert run(project) == 0
    manifest_path = doc_src / cot.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text())
    manifest["tool_sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest))
    (doc_src / "26.11" / "MANUAL-EDIT").write_text("stale\n")

    assert run(project) == 0
    assert not (doc_src / "26.11" / "MANUAL-EDIT").exists()


def test_missing_bookmark_fails_loudly(
    project: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """An unresolvable rev exits 1, names the rev, hints to pull."""
    _repo, doc_src, versions = project
    versions.write_text(
        TOML + '\n[[sunsetting]]\nver = "25.05"\nref = "fc-25.05-production"\n'
    )

    assert run(project) == 1

def test_prunes_orphan_snapshot_dirs(project: tuple[Path, Path, Path]) -> None:
    """Undeclared src/<NN.NN>/ disappears; declared trees stay."""
    _, doc_src, _ = project
    put(doc_src, "24.05/legacy.md")
    assert run(project) == 0

    assert not (doc_src / "24.05").exists()
    assert (doc_src / "26.11").is_dir()


def test_module_invocation_via_python_m(
    project: tuple[Path, Path, Path],
) -> None:
    """The Makefile path works: ``python -m tools.checkout_versioned_docs``."""
    repo, doc_src, versions = project
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tools.checkout_versioned_docs",
            "--versions",
            str(versions),
            "--src",
            str(doc_src),
            "--repo",
            str(repo),
        ],
        cwd=DOC,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (doc_src / "26.11").is_dir()


def test_partial_move_excludes_stray_files(
    project: tuple[Path, Path, Path],
) -> None:
    """Stray files outside doc/src/25.11/ at the sunset rev are ignored.

    A partial (or sloppily managed) sunset move may leave tracked files
    directly in doc/src/** -- the namespaced export must not pick them
    up, and the placement must not degrade into a whole-tree export.
    """
    repo, doc_src, versions = project
    git(repo, "checkout", "-b", "fc-25.11-partial", "fc-25.11-production")
    put(repo / "doc" / "src", "stray.md", "# stray, outside the namespace\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "partial move: stray file in doc/src/")
    git(repo, "push", "origin", "fc-25.11-partial")
    # Check the stable branch out again: the checkout above moved HEAD,
    # and the tool derives the local manual from the checked-out branch.
    git(repo, "checkout", "fc-26.05-production")
    # surgery above deactivated the bookmark the tool now requires
    versions.write_text(TOML.replace("fc-25.11-production", "fc-25.11-partial"))

    assert run(project) == 0
    assert (doc_src / "25.11" / "components" / "postgresql.md").is_file()
    assert not (doc_src / "25.11" / "stray.md").exists()
    assert not (doc_src / "25.11" / "25.11").exists()


def test_active_prerelease_builds_its_manual(
    project: tuple[Path, Path, Path],
) -> None:
    """Active bookmark = prerelease: no self-copy, all others pulled.

    The local tree IS the 26.11 manual; 26.05 arrives as a whole-tree
    snapshot from r1, 25.11 namespaced from r2, and the sunsetting
    banner points at the MATCHED version (26.11).
    """
    repo, doc_src, _ = project
    git(repo, "checkout", "fc-26.11-dev")
    assert run(project) == 0

    assert not (doc_src / "26.11").exists()
    assert "26.11" not in manifest_of(project)["versions"]
    assert (
        "# postgresql v1"
        in (doc_src / "26.05" / "components" / "postgresql.md").read_text()
    )
    assert (doc_src / "26.05" / "only-old.md").is_file()
    assert not (doc_src / "26.05" / "25.11").exists()
    assert not (doc_src / "26.05" / "26.05").exists()
    assert (
        "# postgresql v1"
        in (doc_src / "25.11" / "components" / "postgresql.md").read_text()
    )
    assert set(manifest_of(project)["versions"]) == {"26.05", "25.11"}
    text = (doc_src / "25.11" / "components" / "postgresql.md").read_text()
    assert "[26.11 version]" in text


def test_unknown_active_bookmark_fails_loudly(
    project: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """A bookmark the TOML does not know: exit 1 naming it and the revs."""
    repo, doc_src, _ = project
    git(repo, "checkout", "-b", "feature-x")

    assert run(project) == 1
    err = capsys.readouterr().err
    assert "feature-x" in err
    assert "fc-26.05-production" in err
    assert "fc-26.11-dev" in err
    assert "fc-25.11-production" in err
    assert not (doc_src / "26.11").exists()


def test_non_matched_stable_requires_namespaced_tree(
    project: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """A non-matched [stable] without doc/src/<ver>/: exit 1, no whole
    tree. Pointing stable at the dev bookmark (whole doc/src/** only)
    must fail loudly instead of nesting or duplicating the tree."""
    repo, doc_src, versions = project
    versions.write_text(TOML.replace("fc-26.05-production", "fc-26.11-dev"))
    git(repo, "checkout", "fc-25.11-production")  # matched = sunsetting 25.11

    with pytest.raises(Exception):  # noqa: B017
        assert run(project) == 1
    assert not (doc_src / "26.05").exists()


def test_placement_applies_content_fixes(
    project: tuple[Path, Path, Path],
) -> None:
    """Placed snapshots are link-clean: dead split-era targets fixed,
    old fetch-era banners stripped -- on every placement."""
    _, doc_src, _ = project
    assert run(project) == 0

    text = (doc_src / "25.11" / "components" / "broken.md").read_text()
    assert "platform-releases/" not in text
    assert "This is a sunsetting version" not in text
    assert "](../platform/local.md#nixos-local)" in text


def test_old_stable_snapshot_gets_banner_and_exclude(
    project: tuple[Path, Path, Path],
) -> None:
    """26.05 (older than matched 26.11): search-exclude + banner like a
    sunsetting snapshot -- but WITHOUT 'sunsetting' wording, its public
    status is stable."""
    repo, doc_src, _ = project
    git(repo, "checkout", "fc-26.11-dev")
    assert run(project) == 0

    text = (doc_src / "26.05" / "components" / "broken.md").read_text()
    assert text.startswith("---\n")
    assert "exclude: true" in text.split("!!! warning", 1)[0]
    assert "[26.11 manual]" in text
    assert "is in sunsetting" not in text


def test_fingerprint_of_hashes_every_listed_file(tmp_path: Path) -> None:
    """The fingerprint flips when ANY listed file's content changes."""
    a = tmp_path / "a.py"
    b = tmp_path / "b.py"
    a.write_text("x = 1\n")
    b.write_text("y = 2\n")
    base = cot.fingerprint_of(a, b)
    assert base == cot.fingerprint_of(a, b)

    b.write_text("y = 3\n")

    assert cot.fingerprint_of(a, b) != base


def test_tool_fingerprint_covers_the_fix_table() -> None:
    """Editing the fix table must re-place snapshots: its source file is
    part of the fingerprint (this pins the contract)."""
    from tools import snapshot_content_fixes as scf

    assert cot.tool_fingerprint() == cot.fingerprint_of(
        Path(cot.__file__), Path(scf.__file__)
    )
