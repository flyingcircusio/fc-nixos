"""Extend Python-Markdown with a MyST-alike `%` comment mechanism."""

from __future__ import annotations

from typing import TYPE_CHECKING

from markdown import Extension
from markdown.preprocessors import Preprocessor

if TYPE_CHECKING:
    from markdown import Markdown

#: Above every built-in preprocessor except footnotes (50).
PRIORITY = 40


def strip_comment_lines(lines: list[str]) -> list[str]:
    """Strip MyST ``%`` comment lines outside fenced code blocks."""
    result: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in lines:
        stripped = line.strip()
        if fence_char is not None:
            # Inside a fence: only a closing fence (same char, at least
            # the opening length, nothing but whitespace after) ends it.
            if stripped.startswith(fence_char):
                run = len(stripped) - len(stripped.lstrip(fence_char))
                if run >= fence_len and not stripped[run:].strip():
                    fence_char = None
            result.append(line)
            continue
        # Outside a fence: opening fence = 3+ backticks or tildes.
        if stripped.startswith(("```", "~~~")):
            marker = stripped[0]
            run = len(stripped) - len(stripped.lstrip(marker))
            if run >= 3:
                fence_char = marker
                fence_len = run
            result.append(line)
            continue
        if stripped.startswith("%"):
            continue  # MyST comment line — strip silently
        result.append(line)
    return result


class MdCommentsPreprocessor(Preprocessor):
    """Strip MyST ``%`` comment lines outside fenced code blocks."""

    name = "md-comments"

    def run(self, lines: list[str]) -> list[str]:
        return strip_comment_lines(lines)


class MdCommentsExtension(Extension):
    """Register the MyST comment stripper before the macros preprocessor."""

    name = "md_comments"

    def extendMarkdown(self, md: Markdown) -> None:
        md.registerExtension(self)
        md.preprocessors.register(
            MdCommentsPreprocessor(md), MdCommentsPreprocessor.name, PRIORITY
        )


def makeExtension(**kwargs: object) -> MdCommentsExtension:
    """Python-Markdown extension factory."""
    return MdCommentsExtension(**kwargs)
