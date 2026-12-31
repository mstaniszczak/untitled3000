"""Find passwords written into MicroPython source (``micropython`` warnings in Problems).

Conservative on purpose: only an **assignment** or a **keyword argument** whose name contains
one of :data:`WORDS` (case-insensitive) and whose value is a **non-empty string literal**
is reported. f-strings, concatenation, calls and variables are not (the value is not a
literal there); ``ssid`` is not a secret. A line with ``# mpy: allow-secret`` is skipped.
Pure; a file that does not parse gives no hits.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass

WORDS = ("password", "passwd", "secret", "token", "psk", "api_key")
IGNORE_RE = re.compile(r"#\s*mpy:\s*allow-secret\b")


@dataclass(frozen=True, slots=True)
class SecretHit:
    line: int  # 1-based
    col: int  # 0-based, character offset on that line
    end_col: int
    name: str

    @property
    def message(self) -> str:
        return (
            f"{self.name} looks like it holds a password; use MicroPython: Edit Secrets "
            "(or add '# mpy: allow-secret' to this line)"
        )


def _chars(line: str, byte_offset: int) -> int:
    """The character offset of an ``ast`` UTF-8 byte offset on ``line``."""
    return len(line.encode("utf-8")[:byte_offset].decode("utf-8", "ignore"))


def _is_secret_name(name: str) -> bool:
    low = name.lower()
    return any(w in low for w in WORDS)


def _literal(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and bool(node.value)


def _target_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Attribute):
        return [target.attr]
    if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant):
        return [target.slice.value] if isinstance(target.slice.value, str) else []
    return []  # tuple unpacking etc.: the value is not a single literal


def scan_text(text: str) -> list[SecretHit]:
    """The hits of one source text, in line order."""
    return scan_checked(text)[0]


_LINES = re.compile(r"\r\n|\r|\n")  # the line breaks ``ast`` counts (not str.splitlines)


def scan_checked(text: str) -> tuple[list[SecretHit], bool]:
    """``(hits, parsed)``: ``parsed`` False when the text is not valid Python (no hits)."""
    try:
        tree = ast.parse(text)
    except SyntaxError, ValueError, RecursionError:
        return [], False
    lines = _LINES.split(text)

    def ignored(first: int, last: int) -> bool:
        return any(IGNORE_RE.search(lines[n - 1]) for n in range(first, min(last, len(lines)) + 1))

    hits: dict[tuple[int, int], SecretHit] = {}

    def add(name: str, value: ast.expr, node: ast.AST) -> None:
        first = getattr(node, "lineno", value.lineno)
        last = getattr(node, "end_lineno", None) or value.end_lineno or first
        if ignored(first, last):
            return
        src = lines[value.lineno - 1] if value.lineno <= len(lines) else ""
        col = _chars(src, value.col_offset)
        end_off = value.end_col_offset
        one_line = value.end_lineno == value.lineno and end_off is not None
        end = _chars(src, end_off) if one_line and end_off is not None else col + 1
        hit = SecretHit(value.lineno, col, end, name)
        hits[(hit.line, hit.col)] = hit

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _literal(node.value):
            for t in node.targets:
                for n in _target_names(t):
                    if _is_secret_name(n):
                        add(n, node.value, node)
        elif isinstance(node, ast.AnnAssign) and _literal(node.value):
            assert node.value is not None
            for n in _target_names(node.target):
                if _is_secret_name(n):
                    add(n, node.value, node)
        elif isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg and _is_secret_name(kw.arg) and _literal(kw.value):
                    add(kw.arg, kw.value, kw.value)
    return [hits[k] for k in sorted(hits)], True
