"""Apply rows of a computed diff to the new side's text (no wx, no I/O).

A diff tab shows ``old_text`` ↔ ``new_text`` as a :class:`~untitled3000.core.diffdoc.
DiffDocument`. Some sources can *take rows over into the new side* instead of staging a git
patch: the local history restores what an old version had (:func:`restore_rows`); the agent
review will accept / revert hunks the same way (``docs/dev/diffview.md``, "Row operations").
``restore_rows(old_text, new_text, doc, rows)`` returns the new side's text after the change
rows among ``rows`` are *reverted*: a selected ``-`` row comes back (with its own line
ending), a selected ``+`` row disappears; every other row stays as the new side has it.

* Lines keep their own line endings (``\\r\\n`` / ``\\n`` / ``\\r``), so a CRLF file stays CRLF.
* A line without a terminator can only be the last one of a text. When such a line ends up
  in the middle (an old last line restored above lines that stay) it gets the line ending of
  its neighbour; the last line of the result keeps whatever it has.
* ``rows`` are document row indexes; :func:`hunk_rows` gives the range of a hunk.

The document must be the one built from exactly these two texts (it is checked: a row
that does not fit raises :class:`ValueError`, the caller reports "the diff changed").
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from untitled3000.core.diffdoc import DiffDocument, Row
from untitled3000.core.lines import content_lines

_EOL = re.compile(r"(\r\n|\r|\n)")

STALE = "The text no longer matches the diff"


def split_keep(text: str) -> list[tuple[str, str]]:
    """``[(line, terminator)]``; the terminator of an unterminated last line is ``""``.
    ``""`` → ``[]``; ``"a\\n"`` → ``[("a", "\\n")]`` (no extra empty line)."""
    parts = _EOL.split(text)
    lines = parts[0::2]
    eols = [*parts[1::2], ""]
    if lines[-1] == "":
        lines.pop()
        eols.pop()
    return list(zip(lines, eols, strict=True))


def editor_lines(text: str) -> list[str]:
    """The lines of ``text`` the way the editor numbers them (``\\r\\n``, ``\\r``, ``\\n``
    only — not ``str.splitlines()``, which also splits on ``\\x0c``, ``\\x85``, U+2028 ...).
    Line ``i`` here is Scintilla's line ``i``."""
    return content_lines(text)


def hunk_rows(doc: DiffDocument, hunk: int) -> range:
    """Every row of document hunk ``hunk`` (context rows inside it included); empty for an
    unknown hunk."""
    if not 0 <= hunk < len(doc.hunks):
        return range(0)
    h = doc.hunks[hunk]
    return range(h.first, h.last + 1)


def change_rows_in(doc: DiffDocument, rows: Iterable[int]) -> list[int]:
    """The ``+`` / ``-`` rows among ``rows`` (valid indexes only), ascending, unique."""
    n = len(doc.rows)
    return sorted({r for r in rows if 0 <= r < n and doc.rows[r].kind in ("+", "-")})


def restore_rows(
    old_text: str | None, new_text: str | None, doc: DiffDocument, rows: Iterable[int]
) -> str:
    """``new_text`` with the change rows among ``rows`` reverted (see the module doc).
    Raises ``ValueError`` when ``doc`` does not describe these two texts."""
    chosen = set(change_rows_in(doc, rows))
    old = split_keep(old_text or "")
    new = split_keep(new_text or "")
    out: list[tuple[str, str]] = []
    n = 0  # next line of the new side

    def take_new(row: Row) -> tuple[str, str]:
        if n >= len(new) or row.new != n + 1 or new[n][0] != row.text:
            raise ValueError(STALE)
        return new[n]

    for i, row in enumerate(doc.rows):
        if row.kind == "gap":
            if n + row.gap_new > len(new):
                raise ValueError(STALE)
            out.extend(new[n : n + row.gap_new])
            n += row.gap_new
        elif row.kind == " ":
            out.append(take_new(row))
            n += 1
        elif row.kind == "+":
            line = take_new(row)
            n += 1
            if i not in chosen:
                out.append(line)
        else:  # "-"
            if row.old is None or not 0 < row.old <= len(old) or old[row.old - 1][0] != row.text:
                raise ValueError(STALE)
            if i in chosen:
                out.append(old[row.old - 1])
    if n != len(new) and doc.complete is False:
        out.extend(new[n:])  # hunks only: what follows the last row is unchanged
    elif n != len(new):
        raise ValueError(STALE)
    return _join(out, _default_eol(old, new))


def _default_eol(old: list[tuple[str, str]], new: list[tuple[str, str]]) -> str:
    for lines in (new, old):
        for _, eol in lines:
            if eol:
                return eol
    return "\n"


def _join(lines: list[tuple[str, str]], default: str) -> str:
    parts: list[str] = []
    last = len(lines) - 1
    for k, (text, eol) in enumerate(lines):
        if not eol and k < last:  # an unterminated line can only be the last one
            eol = next((e for _, e in reversed(lines[:k]) if e), "") or default
        parts.append(text + eol)
    return "".join(parts)


def hunk_header_index(lines: list[str], line: int) -> int | None:
    """In a unified diff text (``lines`` without terminators): the index (counting ``@@``
    lines) of the hunk that contains 0-based ``line``; None above the first ``@@``."""
    found: int | None = None
    count = -1
    for i, text in enumerate(lines):
        if i > line:
            break
        if text.startswith("@@ "):
            count += 1
            found = count
    return found


def unified_text(doc: DiffDocument, from_name: str, to_name: str) -> str:
    """The document as a unified diff text: ``---`` / ``+++``, then each hunk's header and
    rows (the hunk headers are the document's own, so hunk ``k`` of the text is hunk ``k``
    of ``doc``). Empty when the document has no hunks."""
    if not doc.hunks:
        return ""
    out = [f"--- {from_name}\n", f"+++ {to_name}\n"]
    for h in doc.hunks:
        out.append(h.header + "\n")
        for row in doc.rows[h.first : h.last + 1]:  # the hunk's rows include its context
            mark = row.kind if row.kind in ("+", "-") else " "
            out.append(f"{mark}{row.text}\n")
            if row.no_eol:
                out.append("\\ No newline at end of file\n")
    return "".join(out)
