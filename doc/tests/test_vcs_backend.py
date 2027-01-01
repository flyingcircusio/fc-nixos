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
    remote = tmp_path / "git-remote"
    remote.mkdir()
    git(remote, "init", "-q", "-b", "new-docs-master")
    put(remote / "doc" / "src", "index.md")
    put(remote, ".version", "26.11")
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
