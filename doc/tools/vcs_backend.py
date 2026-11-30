from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from tools.gen_platform_versions import VersionEntry, VersionSet

log = structlog.get_logger()


class VcsError(RuntimeError):
    """A VCS seam operation failed -- loud, with remediation."""


class MatchedRefError(VcsError):
    """The matched ref (``--matched``/``GITHUB_REF_NAME``/checked-out
    branch) is missing or unknown to the TOML."""

class RefResolutionError(VcsError):
    """A rev/mirror branch cannot be resolved locally."""

class ExportError(VcsError):
    """A revision's docs tree could not be exported."""


class ReadFileError(VcsError):
    """A file could not be read at a revision (other than being absent)."""


def run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)


@dataclass(frozen=True, slots=True)
class GitBackend:
    repo: Path
    def resolve_ref(self, ref: str) -> str:
        qualified = f"refs/remotes/origin/{ref}"
        proc = run(
            [
                "git",
                "rev-parse",
                "--verify",
                "--quiet",
                f"{qualified}^{{commit}}",
            ],
            self.repo,
        )
        if proc.returncode != 0:
            raise RefResolutionError(f"Cannot resolve mirror branch {ref} as {qualified} in {self.repo}.")
        return proc.stdout.strip()

    def has_subtree(self, ref: str, path: str) -> bool:
        """Whether git ref carries the ``path`` tree."""
        proc = run(["git", "ls-tree", ref, "--", f"{path}/"], self.repo)
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def read_file(self, ref: str, path: str) -> str | None:
        """Content of ``path`` at ``ref``, or ``None`` when absent at ``ref```."""
        proc = run(["git", "--no-pager", "show", f"{ref}:{path}"], self.repo)
        if proc.returncode == 0:
            return proc.stdout
        stderr = proc.stderr.strip()
        if "does not exist in" in stderr:
            return None
        msg = f"git show failed for {path} at {ref[:12]} ({stderr})"
        raise ReadFileError(msg)

    def export_tree(self, ref: str, subtree: Path, dest: Path) -> None:
        """Export ``subtree`` at ``ref`` so its files land directly in ``dest``."""
        path = subtree.as_posix()
        with tempfile.TemporaryDirectory() as tmp:
            extract_dir = Path(tmp) / "out"
            extract_dir.mkdir()
            archive = subprocess.Popen(
                ["git", "archive", "--format=tar", ref, path],
                cwd=self.repo,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            stdout = archive.stdout
            if stdout is None:  # Popen(stdout=PIPE) always pipes
                msg = "git archive produced no stdout pipe"
                raise ExportError(msg)
            extract = subprocess.run(
                [
                    "tar",
                    "-x",
                    "--strip-components",
                    str(len(subtree.parts)),
                    "-C",
                    str(extract_dir),
                ],
                stdin=stdout,
                capture_output=True,
                text=True,
                check=False,
            )
            stdout.close()
            archive_error = ""
            if archive.stderr is not None:
                archive_error = archive.stderr.read().strip()
                archive.stderr.close()
            if archive.wait() != 0:
                msg = f"git archive failed for {ref[:12]} ({path}): {archive_error}"
                raise ExportError(msg)
            if extract.returncode != 0:
                msg = (
                    f"tar extraction failed for {ref[:12]} ({path}): "
                    f"{extract.stderr.strip()}"
                )
                raise ExportError(msg)
            if not any(extract_dir.iterdir()):
                msg = f"revision {ref[:12]} has no {path} tree -- nothing to place"
                raise ExportError(msg)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(extract_dir), str(dest))


def active_branch(repo: Path) -> str:
    """The clone's checked-out branch name (empty string when detached)."""
    proc = run(["git", "branch", "--show-current"], repo)
    if proc.returncode != 0:
        msg = (
            f"cannot read the checked-out branch of {repo} "
            f"({proc.stderr.strip()}) -- is it a git clone?"
        )
        raise MatchedRefError(msg)
    return proc.stdout.strip()


def matched_entry(
    versions: VersionSet, repo: Path, matched: str | None
) -> VersionEntry:
    """Get the version entry whose manual will be built at ``/``.

    ``matched`` (``--matched`` CLI arg) takes precedence, falling back to
    ``GITHUB_REF_NAME`` or the checked-out git branch; if neither
    matches a declared rev, raise :class:`MatchedRefError`.
    """
    source = "--matched"
    if matched is not None:
        entry = _entry_by_ref(versions, matched, source)
    else:
        ref = os.environ.get("GITHUB_REF_NAME", "").strip()
        if ref:
            source = "GITHUB_REF_NAME"
        else:
            source = "checked-out-branch"
            ref = active_branch(repo)
        if not ref:
            known = ", ".join(e.ref for e in versions.entries())
            msg = (
                f"no matched rev for {repo}; known refs: ({known}); "
                "use --matched <ref> / MATCHED=<ref> or GITHUB_REF_NAME"
            )
            raise MatchedRefError(msg)
        entry = _entry_by_ref(versions, ref, source)
    log.info(
        "matched-ref",
        source=source,
        ver=entry.ver,
        ref=entry.ref,
        status=entry.status,
    )
    return entry


def _entry_by_ref(
    versions: VersionSet,
    ref: str,
    source: str,
) -> VersionEntry:
    """The declared entry whose rev equals ``ref``` -- if not found MatchedRefError."""
    for entry in versions.entries():
        if entry.ref == ref:
            return entry
    known = ", ".join(entry.ref for entry in versions.entries())
    msg = f"unmatched {source} rev {ref!r}; known: ({known})"
    raise MatchedRefError(msg)
