"""A plugin's outline (API 1.9.0) → symbols: ``core/plugin_outline.py``."""

from __future__ import annotations

import time
from typing import Any

import pytest

from untitled3000 import api
from untitled3000.core.plugin_outline import (
    MAX_OUTLINE_DEPTH,
    OUTLINE_KIND_MAP,
    outline_symbols,
)
from untitled3000.core.symbols import SymbolKind, flatten, outline_label, outline_shape
from untitled3000.core.textpos import Pos


def item(
    name: str, start: int, end: int, ns: int, ne: int, kind: str = "function", **kw: Any
) -> api.OutlineItem:
    return api.OutlineItem(name, kind, start, end, ns, ne, **kw)


def test_the_kinds_of_the_api_and_the_core_agree() -> None:
    assert set(api.OUTLINE_KINDS) == set(OUTLINE_KIND_MAP)
    assert len(set(api.OUTLINE_KINDS)) == len(api.OUTLINE_KINDS)


def test_the_visibilities_of_the_api_and_the_core_agree() -> None:
    from untitled3000.core.plugin_outline import VISIBILITIES

    assert set(api.OUTLINE_VISIBILITIES) == set(VISIBILITIES)


def test_a_huge_children_list_is_cut_before_it_is_queued() -> None:
    kid = item("k", 0, 1, 0, 1)
    parent = item("p", 0, 1, 0, 1, children=[kid] * 500_000)
    t0 = time.perf_counter()
    got = outline_symbols("abc", [parent], max_items=10)
    assert time.perf_counter() - t0 < 2
    assert len(got.symbols[0].children) == 9 and "more than 10" in got.capped


def test_unknown_kind_or_visibility_is_a_value_error() -> None:
    with pytest.raises(ValueError):
        api.OutlineItem("x", "widget", 0, 1, 0, 1)
    with pytest.raises(ValueError):
        api.OutlineItem("x", "class", 0, 1, 0, 1, visibility="friend")


def test_a_tree_becomes_symbols_with_byte_columns() -> None:
    text = "class Zażółć {\n  function f() {}\n}\n"
    cls = item(
        "Zażółć",
        0,
        len(text) - 1,
        6,
        12,
        "class",
        children=(item("f", 17, 33, 26, 27, "method", detail="(): void", visibility="public"),),
    )
    (sym,) = outline_symbols(text, [cls]).symbols
    assert sym.kind == SymbolKind.CLASS and sym.name == "Zażółć"
    assert sym.selection_range.start == Pos(0, 6)
    assert sym.selection_range.end == Pos(0, 6 + len("Zażółć".encode()))  # bytes, not chars
    assert sym.range.start == Pos(0, 0) and sym.range.end == Pos(2, 1)
    (m,) = sym.children
    assert m.container == "Zażółć" and m.qualified == "Zażółć.f"
    assert m.visibility == "public" and outline_label(m) == "f(): void"
    assert m.range.start == Pos(1, 2)


def test_crlf_cr_and_lf_end_lines() -> None:
    text = "a\r\nbb\rccc\nd"
    items = [
        item("a", 0, 1, 0, 1),
        item("bb", 3, 5, 3, 5),
        item("ccc", 6, 9, 6, 9),
        item("d", 10, 11, 10, 11),
    ]
    got = [s.range.start for s in outline_symbols(text, items).symbols]
    assert got == [Pos(0, 0), Pos(1, 0), Pos(2, 0), Pos(3, 0)]
    # an offset between \r and \n stays on its line, at its end
    (mid,) = outline_symbols(text, [item("x", 1, 2, 1, 2)]).symbols
    assert mid.range.start == Pos(0, 1) and mid.range.end == Pos(0, 1)


def test_non_bmp_characters_count_four_bytes() -> None:
    text = "\U0001f600 name\n"  # one character, 4 bytes
    (s,) = outline_symbols(text, [item("name", 2, 6, 2, 6)]).symbols
    assert s.selection_range.start == Pos(0, 5) and s.selection_range.end == Pos(0, 9)


def test_out_of_range_offsets_are_clamped() -> None:
    text = "abc\ndef"
    (s,) = outline_symbols(text, [item("x", -5, 999, -1, 1000)]).symbols
    assert s.range.start == Pos(0, 0) and s.range.end == Pos(1, 3)
    assert s.selection_range.start == Pos(0, 0) and s.selection_range.end == Pos(1, 3)
    # an end before the start collapses onto the start
    (t,) = outline_symbols(text, [item("y", 5, 2, 5, 1)]).symbols
    assert t.range.start == t.range.end == Pos(1, 1)


def test_siblings_are_sorted_by_position() -> None:
    text = "ab\ncd\nef\n"
    syms = outline_symbols(text, [item("late", 6, 8, 6, 8), item("early", 0, 2, 0, 2)]).symbols
    assert [s.name for s in syms] == ["early", "late"]


def test_wrong_types_are_a_type_error() -> None:
    for bad in (
        item("x", 0, 1, 0, True),  # type: ignore[arg-type]
        item("x", 0, 1.5, 0, 1),  # type: ignore[arg-type]
        item(3, 0, 1, 0, 1),  # type: ignore[arg-type]
        item("x", 0, 1, 0, 1, children="no"),  # type: ignore[arg-type]
    ):
        with pytest.raises(TypeError):
            outline_symbols("abc", [bad])
    with pytest.raises(TypeError):
        outline_symbols("abc", [object()])


def test_deep_nesting_is_cut_without_recursion() -> None:
    node: api.OutlineItem | None = None
    for i in range(5000):  # far deeper than the recursion limit
        node = item(f"n{i}", 0, 1, 0, 1, children=(node,) if node else ())
    assert node is not None
    got = outline_symbols("a", [node])
    assert got.capped and "nesting" in got.capped
    assert len(flatten(got.symbols)) == MAX_OUTLINE_DEPTH
    outline_shape(got.symbols)  # the consumers recurse too: still fine


def test_the_item_count_is_capped() -> None:
    items = [item(f"f{i}", i, i + 1, i, i + 1) for i in range(50)]
    got = outline_symbols("x" * 60, items, max_items=10)
    assert len(got.symbols) == 10 and "more than 10" in got.capped


def test_one_linear_pass_for_many_items_on_a_long_line() -> None:
    # 30000 items on a single 600 kB line: a scan per item would take minutes
    text = "ab " * 200_000
    items = [item("x", i * 3, i * 3 + 2, i * 3, i * 3 + 2) for i in range(20_000)]
    t0 = time.perf_counter()
    got = outline_symbols(text, items)
    assert time.perf_counter() - t0 < 5
    assert len(got.symbols) == 20_000
    assert got.symbols[-1].range.start == Pos(0, 19_999 * 3)


def test_visibility_is_part_of_the_outline_shape() -> None:
    a = outline_symbols("abc", [item("m", 0, 1, 0, 1, visibility="public")]).symbols
    b = outline_symbols("abc", [item("m", 0, 1, 0, 1, visibility="private")]).symbols
    assert outline_shape(a) != outline_shape(b)


def test_outline_label() -> None:
    def label(detail: str) -> str:
        (s,) = outline_symbols("abc", [item("n", 0, 1, 0, 1, detail=detail)]).symbols
        return outline_label(s)

    assert label("(a, b): int") == "n(a, b): int"
    assert label(": ?Foo") == "n: ?Foo"
    assert label(" = 1") == "n = 1"
    assert label("some server text") == "n"
    assert label("") == "n"
