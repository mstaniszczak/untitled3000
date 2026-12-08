"""The semantic diff against mutated real code: the editor's own modules, changed one line
at a time in ways that change the program (an operator, a constant, a statement order, an
indentation) or only its layout (a comment, a blank line).

The property that matters: **a mutation that changes the syntax tree never yields a
cosmetic hunk** (the dangerous direction); one that leaves the tree alone is cosmetic."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.core.semantic_diff.helpers import verdicts

from untitled3000.core.lines import split_lines
from untitled3000.core.semantic_diff import COSMETIC

SRC = Path(__file__).resolve().parents[3] / "src" / "untitled3000" / "core"
FILES = sorted(p for p in SRC.glob("*.py") if 2_000 < p.stat().st_size < 40_000)[:24]
SWAPS = (
    ("==", "!="),
    (" + ", " - "),
    (" < ", " <= "),
    (" and ", " or "),
    ("True", "False"),
    ("[0]", "[1]"),
    ("return ", "return not "),
    (" is None", " is not None"),
    ("(self, ", "(self, *, "),
)


def _tree(text: str) -> str | None:
    try:
        return ast.dump(ast.parse(text))
    except SyntaxError, ValueError:
        return None


def _import_lines(text: str) -> set[int]:
    """0-based indices of the lines of import statements (their names may be reordered)."""
    out: set[int] = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            out.update(range(node.lineno - 1, (node.end_lineno or node.lineno)))
    return out


def _semantic(lines: list[str], imports: set[int]) -> Iterator[list[str]]:
    """Mutations that may change the program (checked against the tree by the caller); two
    lines of imports are not swapped (the names of one from-import may be reordered)."""
    step = max(len(lines) // 12, 1)
    for i in range(0, len(lines), step):
        line = lines[i]
        for a, b in SWAPS:
            if a in line:
                yield [*lines[:i], line.replace(a, b, 1), *lines[i + 1 :]]
                break
        if line.startswith("        ") and line.strip():
            yield [*lines[:i], line[4:], *lines[i + 1 :]]
        pair = i + 1 < len(lines) and bool(lines[i].strip()) and bool(lines[i + 1].strip())
        if pair and not (i in imports and i + 1 in imports):
            yield [*lines[:i], lines[i + 1], lines[i], *lines[i + 2 :]]


def _layout(lines: list[str]) -> Iterator[list[str]]:
    """Mutations that should change only the layout."""
    step = max(len(lines) // 6, 1)
    for i in range(1, len(lines), step):
        yield [*lines[:i], lines[i] + "  # note", *lines[i + 1 :]]
        yield [*lines[:i], "", *lines[i:]]


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_a_changed_tree_is_never_cosmetic(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    base = _tree(text)
    assert base is not None
    lines = split_lines(text)
    checked = 0
    for mutated in _semantic(lines, _import_lines(text)):
        new = "\n".join(mutated)
        tree = _tree(new)
        if tree is None or tree == base:
            continue
        checked += 1
        f, vs = verdicts(text, new, path=f"core/{path.name}")
        assert f.hunks
        assert not [v for v in vs.values() if v.kind == COSMETIC], (path.name, f.hunks)
    assert checked > 0


@pytest.mark.parametrize("path", FILES[:8], ids=lambda p: p.name)
def test_a_layout_change_is_cosmetic(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    base = _tree(text)
    lines = split_lines(text)
    checked = 0
    for mutated in _layout(lines):
        new = "\n".join(mutated)
        if _tree(new) != base:
            continue  # the change landed inside a string or broke a line continuation
        checked += 1
        f, vs = verdicts(text, new, path=f"core/{path.name}")
        assert [vs.get(h.index) and vs[h.index].kind for h in f.hunks] == [COSMETIC] * len(f.hunks)
    assert checked > 0
