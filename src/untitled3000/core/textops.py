"""Pure text transformations used by editor commands (tested without wx)."""

from __future__ import annotations

import re


def _indent_of(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def toggle_line_comments(lines: list[str], token: str) -> list[str]:
    """Line comment toggle.

    If every non-blank line is commented → uncomment (remove ``token`` and one following
    space). Otherwise comment every non-blank line, inserting ``token + ' '`` at the
    smallest indentation of the block so comments line up. Blank lines are left alone.
    """
    content = [ln for ln in lines if ln.strip()]
    if not content:
        return list(lines)
    if all(ln.lstrip(" \t").startswith(token) for ln in content):
        out = []
        for ln in lines:
            if not ln.strip():
                out.append(ln)
                continue
            ind = _indent_of(ln)
            rest = ln[len(ind) + len(token) :]
            if rest.startswith(" "):
                rest = rest[1:]
            out.append(ind + rest)
        return out
    min_ind = min((_indent_of(ln) for ln in content), key=len)
    out = []
    for ln in lines:
        if not ln.strip():
            out.append(ln)
        else:
            out.append(min_ind + token + " " + ln[len(min_ind) :])
    return out


def toggle_block_comment(text: str, start: str, end: str) -> str:
    """Wrap ``text`` in ``start``/``end`` or unwrap it if already wrapped (ignoring outer ws)."""
    stripped = text.strip()
    if (
        stripped.startswith(start)
        and stripped.endswith(end)
        and len(stripped) >= len(start) + len(end)
    ):
        lead = text[: len(text) - len(text.lstrip())]
        trail = text[len(text.rstrip()) :]
        inner = stripped[len(start) : len(stripped) - len(end)]
        if inner.startswith(" ") and inner.endswith(" ") and len(inner) >= 2:
            inner = inner[1:-1]
        return lead + inner + trail
    return f"{start} {text} {end}"


_TRAILING_WS = re.compile(rb"(?<![ \t])[ \t]++(?=\r\n|\n|\r|\Z)")


def trailing_whitespace_ranges(data: bytes) -> list[tuple[int, int]]:
    """Byte ranges of spaces/tabs at line ends (before ``\\r\\n``, ``\\n``, ``\\r`` or EOF).

    One regex pass in C (the byte-by-byte Python loop took 41 ms per MB on the GUI thread)."""
    return [m.span() for m in _TRAILING_WS.finditer(data)]


def join_lines(first: str, second: str) -> str:
    """Join two lines (Ctrl+J): one space between, leading ws of ``second`` dropped."""
    a = first.rstrip(" \t")
    b = second.lstrip(" \t")
    if not a or not b:
        return a + b
    return f"{a} {b}"


def take_chunks(chunks: list[str], limit: int) -> tuple[str, list[str]]:
    """``(text, rest)``: the first ``limit`` characters of the queued ``chunks`` joined, and
    what is left (never splitting a surrogate pair). Only the chunks taken are joined —
    joining a whole backlog to send a slice of it copied it again on every flush (a
    terminal flooded by ``yes``: quadratic, review W-22)."""
    n = size = 0
    while n < len(chunks) and size < limit:
        size += len(chunks[n])
        n += 1
    text = "".join(chunks[:n])
    rest = chunks[n:]
    if len(text) > limit:
        cut = limit
        if "\ud800" <= text[cut - 1] <= "\udbff":
            cut -= 1  # never split a surrogate pair
        rest.insert(0, text[cut:])
        text = text[:cut]
    return text, rest
