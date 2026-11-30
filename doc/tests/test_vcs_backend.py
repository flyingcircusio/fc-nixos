"""Unit and integration tests for ``tools/vcs_backend.py``.

The contract suite drives both TOOLS end-to-end with full dual-VCS
fixtures; these tests pin the seam itself: backend auto-detection at
the repo path, ref resolution per backend (with the exact remediation
hints), the ``git ls-tree`` subtree check, prefix-stripped export on
both backends, and the matched-entry selection order
(``--matched`` > ACTIVE bookmark | ``GITHUB_REF_NAME`` >
checked-out branch > loud failure).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from structlog.testing import capture_logs
from tests.helpers import (
    TOML_NEW_DOCS as TOML,
    git,
    git_env,
    put,
    versions_file,
)
from tools import checkout_versioned_docs as cot
from tools import vcs_backend as vcs
from tools.gen_platform_versions import load_versions

MISSING_BRANCH = "no-such-mirror-branch"


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    """git clone (file:// remote) with every branch as origin/<branch>.

    The stable/sunsetting branches carry their namespaced
    ``doc/src/<ver>/`` trees (the sunset-move shape).
    """
    remote = tmp_path / "git-remote"
    remote.mkdir()
    git(remote, "init", "-q", "-b", "new-docs-master")
    put(remote / "doc" / "src", "index.md")
    git(remote, "add", "-A", "doc")
    git(remote, "commit", "-q", "-m", "integration")
    for branch, ver in (
        ("new-docs-fc-26.05-production", "26.05"),
        ("new-docs-fc-25.11-production", "25.11"),
    ):
        git(remote, "checkout", "-q", "-b", branch)
        put(remote / "doc" / "src" / ver, "index.md")
        git(remote, "add", "-A", "doc")
        git(remote, "commit", "-q", "-m", f"{branch}: namespaced tree")
    clone = tmp_path / "git-clone"
    git(tmp_path, "clone", "-q", f"file://{remote}", str(clone))
    return clone

def test_git_resolve_ref_returns_the_sha(git_repo: Path) -> None:
    """A mirror branch resolves to the commit of refs/remotes/origin/<b>."""
    backend = vcs.GitBackend(repo=git_repo)
    sha = backend.resolve_ref("new-docs-fc-26.05-production")
    expected = git(
        git_repo,
        "rev-parse",
        "refs/remotes/origin/new-docs-fc-26.05-production^{commit}",
    ).strip()
    assert sha == expected

def test_git_has_subtree_answers_directly(git_repo: Path) -> None:
    """git ls-tree says yes for an existing tree, no for a missing one."""
    backend = vcs.GitBackend(repo=git_repo)
    sha = backend.resolve_ref("new-docs-master")
    assert backend.has_subtree(sha, "doc/src")
    assert not backend.has_subtree(sha, "doc/src/26.05")


def test_git_read_file_returns_content_at_ref(
    git_repo: Path, tmp_path: Path
) -> None:
    """git show <ref>:<path>: the committed content at the branch sha."""
    git(git_repo, "checkout", "-q", "new-docs-master")
    put(git_repo / "doc" / "src", "page.md", "# committed\n")
    git(git_repo, "add", "doc")
    git(git_repo, "commit", "-q", "-m", "add page")
    git(git_repo, "push", "-q", "origin", "new-docs-master")
    put(git_repo / "doc" / "src", "page.md", "# dirty working copy\n")
    backend = vcs.GitBackend(repo=git_repo)
    sha = backend.resolve_ref("new-docs-master")
    assert backend.read_file(sha, "doc/src/page.md") == "# committed\n"


def test_git_read_file_missing_file_is_none(git_repo: Path) -> None:
    """A path absent at the ref maps to None (not an error)."""
    backend = vcs.GitBackend(repo=git_repo)
    sha = backend.resolve_ref("new-docs-master")
    assert backend.read_file(sha, "doc/src/never-existed.md") is None


def test_git_read_file_vcs_error_is_loud(git_repo: Path) -> None:
    """An unknown revision raises ReadFileError (a VcsError)."""
    backend = vcs.GitBackend(repo=git_repo)
    with pytest.raises(vcs.ReadFileError) as excinfo:
        backend.read_file("no-such-branch", "doc/src/index.md")
    assert "no-such-branch" in str(excinfo.value)


def test_git_export_strips_the_archive_prefix(
    git_repo: Path, tmp_path: Path
) -> None:
    """git archive | tar --strip-components lands pages at dest top."""
    git(git_repo, "checkout", "-q", "new-docs-fc-26.05-production")
    put(git_repo / "doc" / "src" / "26.05", "components/postgresql.md")
    git(git_repo, "add", "-A", "doc")
    git(git_repo, "commit", "-q", "-m", "namespaced 26.05")
    # The backend resolves REMOTE refs: the commit must reach origin.
    git(git_repo, "push", "-q", "origin", "new-docs-fc-26.05-production")
    git(git_repo, "checkout", "-q", "new-docs-master")
    backend = vcs.GitBackend(repo=git_repo)
    sha = backend.resolve_ref("new-docs-fc-26.05-production")

    dest = tmp_path / "out" / "26.05"
    backend.export_tree(sha, Path("doc/src/26.05"), dest)

    assert (dest / "components" / "postgresql.md").is_file()
    assert not (dest / "doc").exists()
    assert not (dest / "src").exists()
    assert not (dest / "26.05").exists()


def test_git_export_whole_subtree_strips_two_components(
    git_repo: Path, tmp_path: Path
) -> None:
    """doc/src export (prerelease shape) strips doc/ and src/ only."""
    backend = vcs.GitBackend(repo=git_repo)
    sha = backend.resolve_ref("new-docs-master")

    dest = tmp_path / "out" / "master"
    backend.export_tree(sha, Path("doc/src"), dest)

    assert (dest / "index.md").is_file()
    assert not (dest / "doc").exists()



def test_matched_flag_works_on_git_too(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit --matched selects the entry regardless of backend."""
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)
    vset = load_versions(versions_file(tmp_path))
    matched = vcs.matched_entry(vset, git_repo, "new-docs-master")
    assert matched.ref == "new-docs-master"


def test_git_falls_back_to_github_ref_name(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """git mode without --matched: GITHUB_REF_NAME beats the
    checked-out branch (the clone sits on new-docs-master)."""
    git(git_repo, "checkout", "-q", "new-docs-master")
    monkeypatch.setenv("GITHUB_REF_NAME", "new-docs-fc-25.11-production")
    vset = load_versions(versions_file(tmp_path))
    with capture_logs() as logs:
        matched = vcs.matched_entry(vset, git_repo, None)
    assert matched.ref == "new-docs-fc-25.11-production"
    event = next(e for e in logs if e["event"] == "matched-ref")
    assert event["source"] == "GITHUB_REF_NAME"
    assert event["ver"] == "25.11"


def test_git_falls_back_to_the_checked_out_branch(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """git mode, no --matched, no GITHUB_REF_NAME: the clone's
    checked-out branch selects the manual (the hg-bookmark
    semantics, zero knobs)."""
    git(git_repo, "checkout", "-q", "new-docs-master")
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)
    vset = load_versions(versions_file(tmp_path))
    with capture_logs() as logs:
        matched = vcs.matched_entry(vset, git_repo, None)
    assert matched.ref == "new-docs-master"
    event = next(e for e in logs if e["event"] == "matched-ref")
    assert event["source"] == "checked-out-branch"
    assert event["ver"] == "26.11"
    assert event["status"] == "prerelease"


def test_git_feature_branch_fails_loudly_with_known_revs(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checked-out branch unknown to the TOML: error names the
    branch and lists the known revs."""
    git(git_repo, "checkout", "-q", "-b", "feature-x")
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)
    vset = load_versions(versions_file(tmp_path))
    with pytest.raises(vcs.MatchedRefError) as excinfo:
        vcs.matched_entry(vset, git_repo, None)
    msg = str(excinfo.value)
    assert "feature-x" in msg
    for rev in (
        "new-docs-fc-26.05-production",
        "new-docs-master",
        "new-docs-fc-25.11-production",
    ):
        assert rev in msg


def test_git_without_any_matched_ref_fails_loudly(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """git mode, detached HEAD, no --matched, no GITHUB_REF_NAME:
    MatchedRefError lists the known revs and the remediation."""
    git(git_repo, "checkout", "-q", "--detach")
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)
    vset = load_versions(versions_file(tmp_path))
    with pytest.raises(vcs.MatchedRefError) as excinfo:
        vcs.matched_entry(vset, git_repo, None)
    msg = str(excinfo.value)
    assert "--matched" in msg and "GITHUB_REF_NAME" in msg
    assert str(git_repo) in msg
    for rev in (
        "new-docs-fc-26.05-production",
        "new-docs-master",
        "new-docs-fc-25.11-production",
    ):
        assert rev in msg

def test_checkout_tool_places_git_mirror_snapshots(
    git_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI in git mode: --matched selects the manual, mirror branches
    land as snapshots, and the stderr log tells the whole story.
    (main() reconfigures structlog, so capsys -- not capture_logs.)"""
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)
    doc = tmp_path / "git-doc"
    put(doc / "src", "index.md")
    put(doc / "src", "components/postgresql.md")
    versions = versions_file(doc)

    code = cot.main(
        [
            "--versions",
            str(versions),
            "--src",
            str(doc / "src"),
            "--repo",
            str(git_repo),
            "--matched",
            "new-docs-master",
        ]
    )

    assert code == 0
    err = capsys.readouterr().err
    assert "matched-ref" in err
    assert "source=--matched" in err and "ver=26.11" in err
    assert "checkout-placed" in err and "ver=26.05" in err
    assert "ver=25.11" in err
    assert (doc / "src" / "26.05" / "index.md").is_file()
    assert (doc / "src" / "25.11" / "index.md").is_file()
    assert not (doc / "src" / "26.11").exists()
