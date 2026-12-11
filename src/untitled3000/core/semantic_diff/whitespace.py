"""The fallback analysis: a hunk is cosmetic when its lines differ only in layout.

For files without an analyzer of their own and for files an analyzer cannot read (a side
that does not parse, a side too big to parse). "Cosmetic" folds a hunk away, so the rule
is strict: only whitespace that cannot change what the file means. A line's comparison key
(:func:`line_key`):

* its **leading whitespace** kept as it is (``keep_indent``, every language where the
  indentation may mean something: Python, YAML, Makefiles, Markdown, plain text, and any
  Python that does not parse) or dropped (the indentation-free languages of
  ``registry.INDENT_FREE`` — but not in a file that may hold a multi-line string, where the
  indentation of a line is data: see :func:`may_hold_multiline_literal`);
* **trailing whitespace** ignored — except after a line-continuation ``\\`` (``rm a \\ ``
  is not ``rm a \\``), in Markdown where two trailing spaces are a hard line break, and
  where it may be data (a Python file with triple quotes, a YAML block scalar, a shell
  here-document);
* **inner whitespace untouched**: a run can be inside a string, a regex, a template, a
  ``content:`` value or separate two words, and the rule cannot tell, so any change of it
  is not cosmetic;
* only with ``tight`` (JSON, whose strings cannot span lines): whitespace outside strings
  is layout — a run is collapsed and the spaces next to ``{ } [ ] , :`` removed, only on a
  line without a comment marker and with balanced quotes; when in doubt the line keeps
  its runs (a false "not cosmetic" is harmless, a false "cosmetic" is not).

A hunk is cosmetic when its removed and added lines have equal keys, in order. Blank lines
count as lines (a blank line added or removed is not cosmetic: in some formats it separates
blocks). Line endings (CRLF / LF) are not part of a line. Never for an added or deleted
file.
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

_RUN = re.compile(r"[ \t]+")
_ESCAPE = re.compile(r"\\.")
_TIGHT = frozenset("{}[],:")


def _tighten(body: str) -> str:
    """JSON: outside strings collapse a whitespace run to one space and drop the spaces
    next to structural punctuation (the line as it is when that is not certain)."""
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
        elif c in " \t":
            if out and out[-1] in (" ", *_TIGHT):
                continue
            out.append(" ")
            continue
        elif c in _TIGHT and out and out[-1] == " ":
            out.pop()
        out.append(c)
    if in_string:  # an unbalanced quote: a string spans lines, nothing is certain
        return body
    return "".join(out)


def line_key(
    line: str,
    *,
    keep_indent: bool,
    tight: bool = False,
    keep_trailing: bool = False,
    hard_break: bool = False,
) -> str:
    """The comparison key of one line (see the module docstring)."""
    text = line.rstrip("\r\n")
    stripped = text.rstrip()
    body = stripped.lstrip()
    if not body:
        return ""
    indent = stripped[: len(stripped) - len(body)] if keep_indent else ""
    trailing = ""
    if keep_trailing or stripped.endswith("\\"):
        trailing = text[len(stripped) :]
    elif hard_break and text.endswith("  "):
        trailing = "  "  # Markdown: two spaces at the end are a line break
    if tight:
        body = _tighten(body)
    return indent + body + trailing


def same_ignoring_whitespace(
    removed: Sequence[str],
    added: Sequence[str],
    *,
    keep_indent: bool,
    tight: bool = False,
    keep_trailing: bool = False,
    hard_break: bool = False,
) -> bool:
    """``removed`` and ``added`` (one hunk's lines) are equal line by line by
    :func:`line_key`."""
    return len(removed) == len(added) and all(
        line_key(
            a,
            keep_indent=keep_indent,
            tight=tight,
            keep_trailing=keep_trailing,
            hard_break=hard_break,
        )
        == line_key(
            b,
            keep_indent=keep_indent,
            tight=tight,
            keep_trailing=keep_trailing,
            hard_break=hard_break,
        )
        for a, b in zip(removed, added, strict=True)
    )


def _texts(facts: DiffFacts) -> tuple[str, ...]:
    return tuple(t for t in (facts.old_text, facts.new_text) if t)


def may_hold_multiline_literal(facts: DiffFacts) -> bool:
    """A side may hold a string that spans lines (a backtick template, a C++ raw string, a
    line with an odd number of quotes: a string continued by ``\\`` or, in SQL, over a line
    break), where the leading whitespace of a line is data. Conservative: an apostrophe in
    a comment counts too."""
    for text in _texts(facts):
        if "`" in text or 'R"' in text:
            return True
        for line in text.split("\n"):
            if len(line) > 10_000:
                return True
            if '"' in line or "'" in line:
                bare = _ESCAPE.sub("", line)
                if bare.count('"') % 2 or bare.count("'") % 2:
                    return True
    return False


def trailing_may_be_data(facts: DiffFacts, language: str) -> bool:
    """Trailing whitespace may be part of a value: Python with a triple-quoted string, a YAML
    block scalar (``|`` / ``>``), a shell here-document."""
    for text in _texts(facts):
        if language == "python" and ('"""' in text or "'''" in text):
            return True
        if language == "shell" and "<<" in text:
            return True
        if language == "yaml":
            for line in text.split("\n"):
                tail = line.rstrip()
                if tail.endswith(("|", ">", "|-", "|+", ">-", ">+")):
                    return True
    return False


class WhitespaceAnalyzer:
    """The fallback analyzer (see the module docstring). Never cosmetic for an added or a
    deleted file (a file that appears or goes is a change of its own)."""

    def __init__(
        self, *, keep_indent: bool = True, tight: bool = False, language: str = ""
    ) -> None:
        self.keep_indent = keep_indent
        self.tight = tight
        self.language = language

    def analyze(
        self,
        facts: DiffFacts,
        options: Options,
        *,
        cancel: CancelCheck | None = None,
    ) -> tuple[Verdict, ...]:
        del options  # the rule has nothing to choose
        return whitespace_verdicts(
            facts,
            keep_indent=self.keep_indent,
            tight=self.tight,
            language=self.language,
            cancel=cancel,
        )


def whitespace_verdicts(
    facts: DiffFacts,
    *,
    keep_indent: bool,
    tight: bool = False,
    language: str = "",
    cancel: CancelCheck | None = None,
) -> tuple[Verdict, ...]:
    """The fallback verdicts of ``facts``' hunks (``language``: the syntax id, for the
    languages where trailing whitespace may matter)."""
    if file_added_or_deleted(facts):
        return ()
    if not keep_indent and not tight and may_hold_multiline_literal(facts):
        keep_indent = True
    keep_trailing = trailing_may_be_data(facts, language)
    hard_break = language == "markdown"
    out: list[Verdict] = []
    for h in facts.hunks:
        check(cancel)
        if not h.removed and not h.added:
            continue
        if same_ignoring_whitespace(
            h.removed,
            h.added,
            keep_indent=keep_indent,
            tight=tight,
            keep_trailing=keep_trailing,
            hard_break=hard_break,
        ):
            out.append(Verdict(h.index, COSMETIC, BASIS_WHITESPACE))
    return tuple(out)


def file_added_or_deleted(facts: DiffFacts) -> bool:
    """One side of the file does not exist: a side is None and no hunk has lines on it."""
    if facts.old_text is None and not any(h.removed for h in facts.hunks):
        return True
    return facts.new_text is None and not any(h.added for h in facts.hunks)
