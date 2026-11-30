"""The smallest edits that turn one text into another (save participants, ``View.set_text``).

A formatter returns the *whole* new text of a file; replacing the buffer with it would move
every caret to the start, drop folds and scroll and make one huge undo step. Instead
:func:`minimal_edits` diffs the two texts **by lines** (the patience diff of
:func:`untitled3000.core.line_changes.diff_blocks`; line terminators are part of a line,
so a changed line end is a change) and then trims each changed hunk to the characters that
really differ (common prefix / suffix), never splitting a ``\\r\\n`` pair. Applied from the
last edit to the first, the edits leave everything outside them untouched: carets,
selections, folds and the scroll position stay where they were.

* :func:`minimal_edits` — ``[Edit(start, end, text)]`` in ascending order, non-overlapping,
  offsets in code points of the *old* text (``old[start:end]`` is replaced by ``text``).
* :func:`to_utf8` — the same edits with UTF-8 byte offsets (what Scintilla uses), computed
  in one pass over the old text.
* :func:`apply_edits` — apply edits to a ``str`` (tests, and to check a result).
* :func:`match_line_endings` — convert a tool's output to the line endings of the text it
  got, when that text uses only one kind (a formatter that writes ``\\r\\n`` on Windows for
  an ``\\n`` file must not turn every line into a change).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from untitled3000.core.line_changes import diff_blocks

_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")
_EOL = re.compile(r"\r\n|\r|\n")


@dataclass(frozen=True, slots=True)
class Edit:
    """Replace ``old[start:end]`` with ``text`` (code point offsets into the old text)."""

    start: int
    end: int
    text: str


def split_lines_keepends(text: str) -> list[str]:
    """Lines *with* their terminators (``\\r\\n``, ``\\r`` or ``\\n``, as Scintilla splits
    them); ``"".join(result) == text``."""
    return _LINE.findall(text)


def _common_prefix(a: str, b: str) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    # never end between "\r" and "\n": the pair is one line break
    if i > 0 and a[i - 1] == "\r" and (a[i : i + 1] == "\n" or b[i : i + 1] == "\n"):
        i -= 1
    return i


def _common_suffix(a: str, b: str, limit: int) -> int:
    n = min(len(a), len(b)) - limit
    i = 0
    while i < n and a[-1 - i] == b[-1 - i]:
        i += 1
    if i > 0:
        # the kept tail starts with "\n": it must not be the second half of "\r\n"
        ka, kb = len(a) - i, len(b) - i
        if a[ka] == "\n" and ((ka > 0 and a[ka - 1] == "\r") or (kb > 0 and b[kb - 1] == "\r")):
            i -= 1
    return i


def minimal_edits(old: str, new: str) -> list[Edit]:
    """The edits turning ``old`` into ``new``: changed line hunks, trimmed to the characters
    that differ; ascending, non-overlapping. ``[]`` when the texts are equal."""
    if old == new:
        return []
    a = split_lines_keepends(old)
    b = split_lines_keepends(new)
    a_off = _offsets(a)
    b_off = _offsets(b)
    out: list[Edit] = []
    for i1, i2, j1, j2 in diff_blocks(a, b):
        s, e = a_off[i1], a_off[i2]
        ns, ne = b_off[j1], b_off[j2]
        old_chunk, new_chunk = old[s:e], new[ns:ne]
        p = _common_prefix(old_chunk, new_chunk)
        q = _common_suffix(old_chunk, new_chunk, p)
        out.append(Edit(s + p, e - q, new_chunk[p : len(new_chunk) - q]))
    return out


def _offsets(lines: Sequence[str]) -> list[int]:
    off = [0]
    for line in lines:
        off.append(off[-1] + len(line))
    return off


def to_utf8(old: str, edits: Iterable[Edit]) -> list[tuple[int, int, str]]:
    """``(start_byte, end_byte, text)`` for ascending ``edits`` of ``old`` (one pass)."""
    out: list[tuple[int, int, str]] = []
    char = byte = 0
    for e in edits:
        if e.start < char or e.end < e.start:
            raise ValueError("edits must be ascending and non-overlapping")
        byte += len(old[char : e.start].encode("utf-8"))
        start_b = byte
        byte += len(old[e.start : e.end].encode("utf-8"))
        char = e.end
        out.append((start_b, byte, e.text))
    return out


def apply_edits(old: str, edits: Iterable[Edit]) -> str:
    """Apply ascending, non-overlapping ``edits`` to ``old``."""
    parts: list[str] = []
    pos = 0
    for e in edits:
        if e.start < pos or e.end < e.start:
            raise ValueError("edits must be ascending and non-overlapping")
        parts.append(old[pos : e.start])
        parts.append(e.text)
        pos = e.end
    parts.append(old[pos:])
    return "".join(parts)


def line_ending_of(text: str) -> str | None:
    """The one line ending ``text`` uses (``"\\n"``, ``"\\r\\n"`` or ``"\\r"``); None when it
    has none or mixes them."""
    found = set(_EOL.findall(text))
    return found.pop() if len(found) == 1 else None


def match_line_endings(original: str, new: str) -> str:
    """``new`` with the line endings of ``original`` when ``original`` uses only one kind;
    otherwise (mixed, or a single line) ``new`` unchanged."""
    eol = line_ending_of(original)
    if eol is None or not _EOL.search(new) or line_ending_of(new) == eol:
        return new
    return _EOL.sub(eol, new)
