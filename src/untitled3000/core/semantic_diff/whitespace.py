"""The fallback analysis: a hunk is cosmetic when its lines differ only in layout.

For files without an analyzer of their own and for files an analyzer cannot read (a side
that does not parse, a side too big to parse). A line's comparison key (:func:`line_key`):

* its **leading whitespace** kept as it is (``keep_indent``, every language where the
  indentation may mean something: Python, YAML, Makefiles, Markdown, plain text …) or
  dropped (the indentation-free languages of ``registry.INDENT_FREE``);
* **trailing whitespace** ignored;
* every **inner whitespace run** collapsed to one space — never removed, since a run can
  separate two words (``rm -rf /tmp /foo``, ``name: John Smith``, ``"hello world"``);
* only with ``tight`` (JSON): a run next to ``{ } [ ] , :`` outside strings removed, and
  only on a line without a comment marker and with balanced quotes; when in doubt the line
  keeps its runs (a false "not cosmetic" is harmless, a false "cosmetic" is not).

A hunk is cosmetic when its removed and added lines have equal keys, in order. Blank lines
count as lines (a blank line added or removed is not cosmetic: in some formats it separates
blocks). Never for an added or deleted file.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from untitled3000.core.review.annotations import DiffFacts
from untitled3000.core.semantic_diff.model import (
    BASIS_WHITESPACE,
    COSMETIC,
    CancelCheck,
    Options,
    Verdict,
    check,
)

_RUN = re.compile(r"\s+")
_TIGHT = frozenset("{}[],:")


def _tighten(body: str) -> str:
    """JSON: drop the single spaces next to structural punctuation outside strings (the
    line as it is when that is not certain)."""
    if "//" in body or "/*" in body or "*/" in body:
        return body
    out: list[str] = []
    in_string = False
    escaped = False
    for c in body:
        if in_string:
            out.append(c)
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_string = False
            continue
        if c == '"':
            in_string = True
        elif c == " " and out and out[-1] in _TIGHT:
            continue
        elif c in _TIGHT and out and out[-1] == " ":
            out.pop()
        out.append(c)
    if in_string:  # an unbalanced quote: a string spans lines, nothing is certain
        return body
    return "".join(out)


def line_key(line: str, *, keep_indent: bool, tight: bool = False) -> str:
    """The comparison key of one line (see the module docstring)."""
    stripped = line.rstrip()
    body = stripped.lstrip()
    if not body:
        return ""
    indent = stripped[: len(stripped) - len(body)] if keep_indent else ""
    body = _RUN.sub(" ", body)
    if tight:
        body = _tighten(body)
    return indent + body


def same_ignoring_whitespace(
    removed: Sequence[str], added: Sequence[str], *, keep_indent: bool, tight: bool = False
) -> bool:
    """``removed`` and ``added`` (one hunk's lines) are equal line by line by
    :func:`line_key`."""
    return len(removed) == len(added) and all(
        line_key(a, keep_indent=keep_indent, tight=tight)
        == line_key(b, keep_indent=keep_indent, tight=tight)
        for a, b in zip(removed, added, strict=True)
    )


class WhitespaceAnalyzer:
    """The fallback analyzer (see the module docstring). Never cosmetic for an added or a
    deleted file (a file that appears or goes is a change of its own)."""

    def __init__(self, *, keep_indent: bool = True, tight: bool = False) -> None:
        self.keep_indent = keep_indent
        self.tight = tight

    def analyze(
        self,
        facts: DiffFacts,
        options: Options,
        *,
        cancel: CancelCheck | None = None,
    ) -> tuple[Verdict, ...]:
        del options  # the rule has nothing to choose
        return whitespace_verdicts(
            facts, keep_indent=self.keep_indent, tight=self.tight, cancel=cancel
        )


def whitespace_verdicts(
    facts: DiffFacts,
    *,
    keep_indent: bool,
    tight: bool = False,
    cancel: CancelCheck | None = None,
) -> tuple[Verdict, ...]:
    """The fallback verdicts of ``facts``' hunks."""
    if file_added_or_deleted(facts):
        return ()
    out: list[Verdict] = []
    for h in facts.hunks:
        check(cancel)
        if not h.removed and not h.added:
            continue
        if same_ignoring_whitespace(h.removed, h.added, keep_indent=keep_indent, tight=tight):
            out.append(Verdict(h.index, COSMETIC, BASIS_WHITESPACE))
    return tuple(out)


def file_added_or_deleted(facts: DiffFacts) -> bool:
    """One side of the file does not exist: a side is None and no hunk has lines on it."""
    if facts.old_text is None and not any(h.removed for h in facts.hunks):
        return True
    return facts.new_text is None and not any(h.added for h in facts.hunks)
