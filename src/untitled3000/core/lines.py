r"""The one line splitter for **document text**.

A document's lines are numbered the way Scintilla and LSP number them: ``\n``, ``\r\n`` and
``\r`` break lines — and nothing else. ``str.splitlines()`` also breaks on ``\x0b``,
``\x0c``, ``\x1c``-``\x1e``, ``\x85``, U+2028 and U+2029, so its line numbers drift from the
editor's; never use it on text whose line numbers matter (positions, diffs, review comments,
outlines). ``splitlines()`` stays fine for process output, config text and logs.

Two conventions, because the callers need both:

* :func:`split_lines` — the **editor rule**: ``n`` breaks give ``n + 1`` lines, so a trailing
  break is followed by one empty line (``"a\n"`` → ``["a", ""]``) and ``""`` → ``[""]``.
  Line ``i`` is Scintilla's line ``i``; there is always at least one line.
* :func:`content_lines` — the **content rule**: no phantom line after a final break
  (``"a\n"`` → ``["a"]``) and ``""`` → ``[]``; like ``str.splitlines`` but with the three
  breaks only. Use it to compare or rewrite whole lines.

With ``keepends=True`` both keep each line's terminator, so ``"".join(result) == text``.
"""

from __future__ import annotations

import re

LINE_BREAK = re.compile(r"\r\n|\r|\n")
LINE_BREAK_BYTES = re.compile(rb"\r\n|\r|\n")  # for UTF-8 data (byte offsets)

_CONTENT_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")


def split_lines(text: str, keepends: bool = False) -> list[str]:
    """Lines of ``text`` by the editor rule (see the module doc); at least one line."""
    if not keepends:
        return LINE_BREAK.split(text)
    out: list[str] = []
    start = 0
    for m in LINE_BREAK.finditer(text):
        out.append(text[start : m.end()])
        start = m.end()
    out.append(text[start:])
    return out


def content_lines(text: str, keepends: bool = False) -> list[str]:
    """Lines of ``text`` by the content rule (see the module doc); ``""`` → ``[]``."""
    if keepends:
        return _CONTENT_LINE.findall(text)
    lines = LINE_BREAK.split(text)
    if lines[-1] == "":
        lines.pop()
    return lines
