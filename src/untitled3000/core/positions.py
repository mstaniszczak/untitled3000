"""Column conversions between UTF-8 bytes (Scintilla) and LSP position encodings.

Scintilla addresses text in UTF-8 *bytes*; an LSP server counts ``character`` in the
negotiated ``positionEncoding``: ``"utf-8"`` (bytes), ``"utf-16"`` (code units, the LSP
default) or ``"utf-32"`` (code points). Conversions work on one *line* (a ``str``, normally
without its line terminator; a trailing terminator is tolerated and simply counted).

All functions clamp instead of raising: servers do send past-the-end columns (e.g. a range
ending at ``character = 2**31 - 1``), and a column that falls inside a multi-byte sequence or
a surrogate pair is rounded *down* to the start of that character.

Line terminators follow LSP and Scintilla: ``\\r\\n``, ``\\r`` and ``\\n`` — never
``str.splitlines`` (which also splits on ``\\x0b``, ``\\x0c``, ``\\u2028`` …).
"""

from __future__ import annotations

import bisect
from typing import Literal

from untitled3000.core.lines import LINE_BREAK, split_lines

__all__ = ["LINE_BREAK", "split_lines"]  # re-exports of core.lines

type Encoding = Literal["utf-8", "utf-16", "utf-32"]

ENCODINGS: tuple[Encoding, ...] = ("utf-8", "utf-16", "utf-32")


def length(s: str, encoding: Encoding) -> int:
    """Length of ``s`` in units of ``encoding``."""
    if s.isascii() or encoding == "utf-32":
        return len(s)
    if encoding == "utf-8":
        return len(s.encode("utf-8", "surrogatepass"))
    return len(s.encode("utf-16-le", "surrogatepass")) // 2


def utf8_to_index(line: str, col: int) -> int:
    """UTF-8 byte column → index into ``line`` (code points), clamped, rounded down."""
    if col <= 0:
        return 0
    if line.isascii():
        return min(col, len(line))
    data = line.encode("utf-8", "surrogatepass")
    if col >= len(data):
        return len(line)
    return len(data[:col].decode("utf-8", "ignore"))


def index_to_units(line: str, index: int, encoding: Encoding) -> int:
    """Code point index into ``line`` → column in ``encoding`` units (clamped)."""
    index = max(0, min(index, len(line)))
    return length(line[:index], encoding)


def units_to_index(line: str, units: int, encoding: Encoding) -> int:
    """Column in ``encoding`` units → code point index into ``line`` (clamped, rounded down)."""
    if units <= 0:
        return 0
    if encoding == "utf-32" or line.isascii():
        return min(units, len(line))
    if encoding == "utf-8":
        return utf8_to_index(line, units)
    data = line.encode("utf-16-le", "surrogatepass")
    if units * 2 >= len(data):
        return len(line)
    cut = data[: units * 2]
    # A cut between the two halves of a surrogate pair: drop the lone high surrogate.
    last = int.from_bytes(cut[-2:], "little")
    if 0xD800 <= last <= 0xDBFF:
        cut = cut[:-2]
    return len(cut.decode("utf-16-le", "surrogatepass"))


def convert(line: str, col: int, src: Encoding, dst: Encoding) -> int:
    """Column in ``src`` units → column in ``dst`` units (clamped, rounded down)."""
    if line.isascii():
        return max(0, min(col, len(line)))
    return index_to_units(line, units_to_index(line, col, src), dst)


def from_utf8(line: str, col: int, encoding: Encoding) -> int:
    """UTF-8 byte column in ``line`` → column in ``encoding`` units."""
    return convert(line, col, "utf-8", encoding)


def to_utf8(line: str, units: int, encoding: Encoding) -> int:
    """Column in ``encoding`` units in ``line`` → UTF-8 byte column."""
    return convert(line, units, encoding, "utf-8")


def advance(line: int, col: int, text: str, encoding: Encoding = "utf-8") -> tuple[int, int]:
    """Position after ``text`` when it starts at ``(line, col)``; ``col`` in ``encoding`` units.

    Handles ``\\n``, ``\\r\\n`` and ``\\r`` line breaks.
    """
    breaks = len(LINE_BREAK.findall(text))
    if not breaks:
        return line, col + length(text, encoding)
    tail = max(text.rfind("\n"), text.rfind("\r")) + 1
    return line + breaks, length(text[tail:], encoding)


def split_lines_keepends(text: str) -> list[str]:
    """Lines *with* terminators; the last element is the text after the last break
    (possibly empty), so ``"a\\n"`` → ``["a\\n", ""]`` and ``""`` → ``[""]``."""
    return split_lines(text, keepends=True)


def strip_eol(line: str) -> str:
    """``line`` without a trailing ``\\r\\n`` / ``\\r`` / ``\\n``."""
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith(("\n", "\r")):
        return line[:-1]
    return line


class LineColumns:
    """Column conversions for one line, prepared once: O(len) to build, then O(log len)
    per :meth:`convert` — for many positions on one long line (a minified file with a
    thousand diagnostics), where :func:`convert` re-encodes the line every time.
    Same results as :func:`convert` (clamped, rounded down)."""

    __slots__ = ("_len", "_offsets")

    def __init__(self, line: str) -> None:
        self._len = len(line)
        self._offsets: dict[Encoding, list[int]] | None = None
        if line.isascii():
            return
        u8 = [0] * (len(line) + 1)
        u16 = [0] * (len(line) + 1)
        a = b = 0
        for i, ch in enumerate(line, 1):
            o = ord(ch)
            if o < 0x80:
                a += 1
                b += 1
            elif o < 0x800:
                a += 2
                b += 1
            elif o < 0x10000:
                a += 3
                b += 1
            else:
                a += 4
                b += 2
            u8[i] = a
            u16[i] = b
        self._offsets = {"utf-8": u8, "utf-16": u16}

    def _index(self, col: int, src: Encoding) -> int:
        if col <= 0:
            return 0
        offs = self._offsets
        if offs is None or src == "utf-32":
            return min(col, self._len)
        return bisect.bisect_right(offs[src], col) - 1

    def convert(self, col: int, src: Encoding, dst: Encoding) -> int:
        """Column in ``src`` units → column in ``dst`` units."""
        index = self._index(col, src)
        offs = self._offsets
        if offs is None or dst == "utf-32":
            return index
        return offs[dst][index]
