"""UTF-8 ``(line, byte column)`` positions and ranges shared by the LSP models.

The LSP layer hands the UI positions whose ``character`` is already a **UTF-8 byte column**
(0-based lines). That is what Scintilla uses, so every model in ``core`` (diagnostics,
symbols, text edits, completion) stores :class:`Pos` / :class:`Span` in those units.

* :class:`Pos` / :class:`Span` — immutable, ordered named tuples (``Pos(1, 4) < Pos(2, 0)``).
* :func:`pos_from_lsp` / :func:`span_from_lsp` — from LSP ``Position`` / ``Range`` dicts.
* :class:`LineIndex` — line starts of a text (``\\n``, ``\\r\\n`` and ``\\r`` break lines, as in
  LSP and Scintilla); converts positions ↔ absolute byte offsets with LSP clamping rules.
* :class:`LineLookup` — the protocol :class:`LineIndex` implements; the editor adapter can
  implement it over Scintilla (``GetLineCount``, ``PositionFromLine``, ``GetLineEndPosition``)
  and pass it to :func:`untitled3000.core.text_edits.to_replacements`.
* :func:`advance` — the position after inserting a text at a position.

Not to be confused with ``core/positions.py`` (the LSP manager's encoding conversion).
"""

from __future__ import annotations

import bisect
from collections.abc import Mapping
from typing import Any, NamedTuple, Protocol

from untitled3000.core.lines import LINE_BREAK_BYTES, split_lines


class Pos(NamedTuple):
    """0-based line and UTF-8 byte column."""

    line: int
    col: int


class Span(NamedTuple):
    """Half-open range ``[start, end)`` of :class:`Pos`."""

    start: Pos
    end: Pos

    @property
    def empty(self) -> bool:
        return self.start == self.end

    def contains(self, pos: Pos, *, inclusive_end: bool = True) -> bool:
        if inclusive_end:
            return self.start <= pos <= self.end
        return self.start <= pos < self.end

    def contains_span(self, other: Span) -> bool:
        return self.start <= other.start and other.end <= self.end


ZERO = Pos(0, 0)
EMPTY_SPAN = Span(ZERO, ZERO)


def pos_from_lsp(p: Mapping[str, Any] | None) -> Pos:
    """LSP ``Position`` (character already a UTF-8 byte column) → :class:`Pos`."""
    if not p:
        return ZERO
    return Pos(max(int(p.get("line", 0)), 0), max(int(p.get("character", 0)), 0))


def span_from_lsp(r: Mapping[str, Any] | None) -> Span:
    """LSP ``Range`` → :class:`Span` (a reversed range is normalised)."""
    if not r:
        return EMPTY_SPAN
    a, b = pos_from_lsp(r.get("start")), pos_from_lsp(r.get("end"))
    return Span(a, b) if a <= b else Span(b, a)


def pos_to_lsp(p: Pos) -> dict[str, int]:
    return {"line": p.line, "character": p.col}


def span_to_lsp(s: Span) -> dict[str, dict[str, int]]:
    return {"start": pos_to_lsp(s.start), "end": pos_to_lsp(s.end)}


def advance(pos: Pos, text: str) -> Pos:
    """Position right after ``text`` inserted at ``pos`` (UTF-8 columns)."""
    parts = split_lines(text)
    if len(parts) == 1:
        return Pos(pos.line, pos.col + len(text.encode("utf-8")))
    return Pos(pos.line + len(parts) - 1, len(parts[-1].encode("utf-8")))


class LineLookup(Protocol):
    """Minimal line geometry in absolute UTF-8 byte offsets (Scintilla-compatible)."""

    @property
    def line_count(self) -> int: ...

    def line_start(self, line: int) -> int: ...

    def line_end(self, line: int) -> int:
        """Offset of the end of ``line``'s content (before its line break)."""
        ...


def to_offset(lines: LineLookup, pos: Pos) -> int:
    """Absolute byte offset of ``pos`` with LSP clamping: a line past the end means the end of
    the document, a column past the line's end means the line end (before the line break)."""
    n = lines.line_count
    if pos.line >= n:
        return lines.line_end(n - 1)
    end = lines.line_end(pos.line)
    return min(lines.line_start(pos.line) + pos.col, end)


def char_offset(lines: LineLookup, pos: Pos) -> int:
    """:func:`to_offset`, moved back to the first byte of a multi-byte character the column
    falls inside — when ``lines`` can tell (a ``char_start(offset)`` method: :class:`LineIndex`,
    the editor view). A server's column must never split a character."""
    off = to_offset(lines, pos)
    snap = getattr(lines, "char_start", None)
    return snap(off) if snap is not None else off


class LineIndex:
    """Line starts of a text in UTF-8 bytes; implements :class:`LineLookup`.

    A text always has at least one line; a trailing line break starts a last, empty line
    (``"a\\n"`` has 2 lines), like Scintilla and LSP.
    """

    __slots__ = ("_data", "_ends", "_starts")

    def __init__(self, text: str | bytes) -> None:
        data = text.encode("utf-8") if isinstance(text, str) else text
        self._data = data
        starts = [0]
        ends: list[int] = []
        for m in LINE_BREAK_BYTES.finditer(data):
            ends.append(m.start())
            starts.append(m.end())
        ends.append(len(data))
        self._starts = starts
        self._ends = ends

    @property
    def data(self) -> bytes:
        return self._data

    @property
    def line_count(self) -> int:
        return len(self._starts)

    def line_start(self, line: int) -> int:
        return self._starts[line]

    def line_end(self, line: int) -> int:
        return self._ends[line]

    def line_bytes(self, line: int) -> bytes:
        return self._data[self._starts[line] : self._ends[line]]

    def line_text(self, line: int) -> str:
        return self.line_bytes(line).decode("utf-8", errors="replace")

    def offset(self, pos: Pos) -> int:
        """Like :func:`to_offset`, and a column inside a multi-byte character is moved back to
        that character's first byte."""
        return self.char_start(to_offset(self, pos))

    def char_start(self, offset: int) -> int:
        """``offset``, moved back to the first byte of the character it falls inside."""
        data = self._data
        while 0 < offset < len(data) and (data[offset] & 0xC0) == 0x80:
            offset -= 1
        return offset

    def position(self, offset: int) -> Pos:
        """Inverse of :meth:`offset` (offsets are clamped into the text)."""
        offset = max(0, min(offset, len(self._data)))
        line = bisect.bisect_right(self._starts, offset) - 1
        return Pos(line, min(offset, self._ends[line]) - self._starts[line])
