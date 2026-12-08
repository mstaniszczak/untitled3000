"""The fallback analysis: a hunk is cosmetic when its lines are equal ignoring whitespace.

For files without an analyzer of their own and for files an analyzer cannot read (a side
that does not parse, a side too big to parse). The rule is the diff view's *Ignore
whitespace* comparison (:func:`~untitled3000.core.diffdoc.ignore_whitespace_key`): a hunk
whose removed lines and added lines have the same keys, in order, would vanish from a diff
computed ignoring whitespace.

One addition makes it safe for languages where indentation is part of the code (Python,
YAML, Makefiles, Markdown …): with ``keep_indent`` a line's leading whitespace stays in its
key, so a re-indented line is not cosmetic there. Blank lines count as lines (a blank line
added or removed is not cosmetic: in some formats it separates blocks).
"""

from __future__ import annotations

from collections.abc import Sequence

from untitled3000.core.diffdoc import ignore_whitespace_key
from untitled3000.core.review.annotations import DiffFacts
from untitled3000.core.semantic_diff.model import (
    BASIS_WHITESPACE,
    COSMETIC,
    CancelCheck,
    Options,
    Verdict,
    check,
)


def line_key(line: str, *, keep_indent: bool) -> str:
    """The comparison key of one line (see the module docstring)."""
    key = ignore_whitespace_key(line)
    if not keep_indent or not key:
        return key
    return line[: len(line) - len(line.lstrip())] + key


def same_ignoring_whitespace(
    removed: Sequence[str], added: Sequence[str], *, keep_indent: bool
) -> bool:
    """``removed`` and ``added`` (one hunk's lines) are equal line by line ignoring
    whitespace (keeping the indentation with ``keep_indent``)."""
    return len(removed) == len(added) and all(
        line_key(a, keep_indent=keep_indent) == line_key(b, keep_indent=keep_indent)
        for a, b in zip(removed, added, strict=True)
    )


class WhitespaceAnalyzer:
    """The fallback analyzer (see the module docstring). Never cosmetic for an added or a
    deleted file (a file that appears or goes is a change of its own)."""

    def __init__(self, *, keep_indent: bool = True) -> None:
        self.keep_indent = keep_indent

    def analyze(
        self,
        facts: DiffFacts,
        options: Options,
        *,
        cancel: CancelCheck | None = None,
    ) -> tuple[Verdict, ...]:
        del options  # the rule has nothing to choose
        return whitespace_verdicts(facts, keep_indent=self.keep_indent, cancel=cancel)


def whitespace_verdicts(
    facts: DiffFacts, *, keep_indent: bool, cancel: CancelCheck | None = None
) -> tuple[Verdict, ...]:
    """The fallback verdicts of ``facts``' hunks."""
    if file_added_or_deleted(facts):
        return ()
    out: list[Verdict] = []
    for h in facts.hunks:
        check(cancel)
        if not h.removed and not h.added:
            continue
        if same_ignoring_whitespace(h.removed, h.added, keep_indent=keep_indent):
            out.append(Verdict(h.index, COSMETIC, BASIS_WHITESPACE))
    return tuple(out)


def file_added_or_deleted(facts: DiffFacts) -> bool:
    """One side of the file does not exist: a side is None and no hunk has lines on it."""
    if facts.old_text is None and not any(h.removed for h in facts.hunks):
        return True
    return facts.new_text is None and not any(h.added for h in facts.hunks)
