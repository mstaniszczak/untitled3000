"""Tolerant JSON reader: ``//`` and ``/* */`` comments and trailing commas.

The grammar of every JSONC reader of the editor (this module, the span parser of
:mod:`jsonc_edit`, the Sublime importers) is the same: JSON, plus those comments and trailing
commas, plus raw control characters (tabs) inside strings, a leading byte-order mark ignored;
``NaN`` / ``Infinity`` are not accepted (they are not JSON and break writing the value back).

Comments are replaced by spaces (newlines kept) and trailing commas by a space, so error
positions reported by :mod:`json` still match the original text. A trailing comma is one
that follows an element (``[1,]``, ``{"a": 1,}``); a comma with no element before it
(``[,]``, ``{,}``, the second one of ``[1,,]``) is kept and is an error, as in JSON.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


class JsoncError(ValueError):
    def __init__(self, msg: str, line: int, col: int, source: str | None = None) -> None:
        where = f"{source}:" if source else ""
        super().__init__(f"{where}{line}:{col}: {msg}")
        self.msg = msg
        self.line = line
        self.col = col
        self.source = source


def strip_jsonc(text: str) -> str:
    """Return JSON text with comments and trailing commas blanked out (same length)."""
    out = list(text)
    n = len(text)
    i = 0
    in_str = False
    last_comma: int | None = None  # index of a comma that may turn out to be trailing
    after_element = False  # the last token was a value (not "[", "{", "," or ":")
    while i < n:
        c = text[i]
        if in_str:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            last_comma = None
            after_element = True
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            j = text.find("\n", i)
            j = n if j == -1 else j
            for k in range(i, j):
                out[k] = " "
            i = j
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            if j == -1:
                raise _error("unterminated block comment", text, i)
            for k in range(i, j + 2):
                if out[k] != "\n":
                    out[k] = " "
            i = j + 2
            continue
        if c == ",":
            # only a comma right after an element may be trailing; a lone one stays (an error)
            last_comma = i if after_element else None
            after_element = False
        elif c in "}]":
            if last_comma is not None:
                out[last_comma] = " "
            last_comma = None
            after_element = True
        elif not c.isspace():
            last_comma = None
            after_element = c not in "[{:"
        i += 1
    return "".join(out)


def _error(msg: str, text: str, pos: int, source: str | None = None) -> JsoncError:
    line = text.count("\n", 0, pos) + 1
    col = pos - (text.rfind("\n", 0, pos) + 1) + 1
    return JsoncError(msg, line, col, source)


class _BadConstant(ValueError):
    pass


def _reject_constant(name: str) -> Any:
    raise _BadConstant(name)


_STRING_OR_CONSTANT = re.compile(r'"(?:[^"\\]|\\.)*"|-?(?:NaN|Infinity)', re.DOTALL)


def loads(text: str, *, source: str | None = None) -> Any:
    """Parse JSONC text (the grammar in the module doc); ``None`` for an empty text.
    :class:`JsoncError` for anything wrong, whatever the cause."""
    if text.startswith("\ufeff"):
        text = text[1:]
    try:
        cleaned = strip_jsonc(text)
    except JsoncError as e:
        e.source = source
        raise
    if not cleaned.strip():
        return None
    try:
        return json.loads(cleaned, strict=False, parse_constant=_reject_constant)
    except _BadConstant as e:
        pos = next(
            (m.start() for m in _STRING_OR_CONSTANT.finditer(cleaned) if m.group()[0] != '"'), 0
        )
        raise _error(f"{e.args[0]} is not valid JSON", cleaned, pos, source) from None
    except json.JSONDecodeError as e:
        raise JsoncError(e.msg, e.lineno, e.colno, source) from None
    except ValueError as e:  # an integer literal beyond Python's digit limit
        raise JsoncError(str(e)[:200], 1, 1, source) from None
    except RecursionError:
        raise JsoncError("nested too deeply", 1, 1, source) from None


def loads_json_first(text: str, *, source: str | None = None) -> Any:
    """:func:`loads`, but plain JSON is parsed directly first (``json.loads`` is ~50 times
    faster than stripping comments): only a text with comments, trailing commas or another
    error goes through :func:`loads`, which gives the same result or the same error."""
    if text.startswith("\ufeff"):
        text = text[1:]
    try:
        return json.loads(text, strict=False, parse_constant=_reject_constant)
    except ValueError, RecursionError:  # JSONDecodeError, _BadConstant
        return loads(text, source=source)


def load(path: Path, *, json_first: bool = False) -> Any:
    """Read and parse ``path`` (UTF-8, BOM allowed). ``json_first``: try plain JSON first
    (:func:`loads_json_first`) — for large files that are usually plain JSON."""
    text = path.read_text(encoding="utf-8-sig")
    if json_first:
        return loads_json_first(text, source=str(path))
    return loads(text, source=str(path))


def quote(value: Any) -> str:
    """``value`` as it is written in JSON, on one line (``"text"``, ``true``, ``null``, ``3``):
    how messages show the values they are about."""
    return json.dumps(value, ensure_ascii=False, default=str)


def dumps(value: Any) -> str:
    """Write plain JSON (comments are not preserved) — only for app-owned files."""
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"
