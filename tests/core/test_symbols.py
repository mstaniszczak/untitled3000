from __future__ import annotations

import textwrap
import time
from typing import Any

import pytest

from untitled3000.core.symbols import (
    FlatSymbol,
    Symbol,
    SymbolKind,
    SymbolMatcher,
    WorkspaceSymbolRow,
    flatten,
    from_document_symbols,
    from_workspace_symbols,
    kind_label,
    python_outline,
    symbol_at,
    symbol_path_at,
)
from untitled3000.core.textpos import Pos, Span


def r(l1: int, c1: int, l2: int, c2: int) -> dict[str, Any]:
    return {"start": {"line": l1, "character": c1}, "end": {"line": l2, "character": c2}}


def S(l1: int, c1: int, l2: int, c2: int) -> Span:
    return Span(Pos(l1, c1), Pos(l2, c2))


DOC_SYMBOLS = [
    {
        "name": "Zażółć",
        "kind": 5,
        "detail": "class",
        "range": r(0, 0, 10, 0),
        "selectionRange": r(0, 6, 0, 18),
        "children": [
            {
                "name": "later",
                "kind": 6,
                "range": r(6, 4, 9, 0),
                "selectionRange": r(6, 8, 6, 13),
                "tags": [1],
            },
            {
                "name": "__init__",
                "kind": 6,
                "range": r(1, 4, 5, 0),
                "selectionRange": r(1, 8, 1, 16),
                "children": [
                    {
                        "name": "x",
                        "kind": 13,
                        "range": r(2, 8, 2, 13),
                        "selectionRange": r(2, 8, 2, 9),
                    }
                ],
            },
        ],
    },
    {"name": "main", "kind": 12, "range": r(12, 0, 14, 0), "selectionRange": r(12, 4, 12, 8)},
]


def test_document_symbols_tree() -> None:
    syms = from_document_symbols(DOC_SYMBOLS)
    cls = syms[0]
    assert cls.name == "Zażółć" and cls.kind == SymbolKind.CLASS and cls.detail == "class"
    assert cls.selection_range == S(0, 6, 0, 18)
    assert [c.name for c in cls.children] == ["__init__", "later"]  # sorted by position
    assert cls.children[1].deprecated
    x = cls.children[0].children[0]
    assert x.container == "Zażółć.__init__" and x.qualified == "Zażółć.__init__.x"
    assert from_document_symbols(None) == [] and from_document_symbols([]) == []


def test_flatten_and_symbol_at() -> None:
    syms = from_document_symbols(DOC_SYMBOLS)
    flat = flatten(syms)
    assert [(f.qualified, f.depth) for f in flat] == [
        ("Zażółć", 0),
        ("Zażółć.__init__", 1),
        ("Zażółć.__init__.x", 2),
        ("Zażółć.later", 1),
        ("main", 0),
    ]
    assert [s.name for s in symbol_path_at(syms, Pos(2, 9))] == ["Zażółć", "__init__", "x"]
    hit = symbol_at(syms, Pos(5, 2))
    assert hit is not None and hit.name == "Zażółć"
    assert symbol_at(syms, Pos(11, 0)) is None
    end = symbol_at(syms, Pos(14, 0))  # end inclusive
    assert end is not None and end.name == "main"


def test_symbol_at_touching_siblings_prefers_later() -> None:
    a = Symbol("a", 12, S(0, 0, 2, 0), S(0, 4, 0, 5))
    b = Symbol("b", 12, S(2, 0, 4, 0), S(2, 4, 2, 5))
    hit = symbol_at([a, b], Pos(2, 0))
    assert hit is not None and hit.name == "b"


def test_symbol_information_rebuilds_tree() -> None:
    u = "file:///C:/p/a.py"
    infos = [
        {
            "name": "m",
            "kind": 6,
            "location": {"uri": u, "range": r(1, 4, 2, 0)},
            "containerName": "K",
        },
        {"name": "K", "kind": 5, "location": {"uri": u, "range": r(0, 0, 3, 0)}},
        {"name": "f", "kind": 12, "location": {"uri": u, "range": r(5, 0, 6, 0)}, "tags": [1]},
        {
            "name": "loose",
            "kind": 13,
            "location": {"uri": u, "range": r(8, 0, 8, 3)},
            "containerName": "elsewhere",
        },
    ]
    syms = from_document_symbols(infos)
    assert [s.name for s in syms] == ["K", "f", "loose"]
    assert syms[0].children[0].qualified == "K.m"
    assert syms[1].deprecated
    assert syms[2].qualified == "elsewhere.loose"  # not contained: keeps containerName
    assert syms[0].selection_range == syms[0].range


def test_workspace_symbols() -> None:
    rows = from_workspace_symbols(
        [
            {
                "name": "Foo",
                "kind": 5,
                "location": {"uri": "file:///a.py", "range": r(1, 0, 4, 0)},
                "containerName": "pkg.mod",
            },
            {"name": "bar", "kind": 12, "location": {"uri": "file:///b.py"}, "data": 7},
        ]
    )
    assert rows[0].range == S(1, 0, 4, 0) and rows[0].qualified == "pkg.mod.Foo"
    assert rows[1].range is None and rows[1].raw["data"] == 7
    assert rows[1].kind_label == "function"
    assert from_workspace_symbols(None) == []


def test_kind_labels() -> None:
    assert kind_label(5) == "class"
    assert kind_label(22) == "enum_member"
    assert kind_label(26) == "type_parameter"
    assert kind_label(999) == "symbol"


# -- python outline ----------------------------------------------------------------------

PY = textwrap.dedent(
    '''\
    """Doc."""
    import os
    from x import y

    MAX_ŻÓŁW = 10
    zmienna: int = 1
    a, (b, *c) = 1, (2, 3)
    type Alias = list[int]

    if TYPE_CHECKING:
        T = int

    try:
        import fast
    except ImportError:
        def fast_impl(): ...


    @decorator
    @other(1)
    class Łódź(Base):
        """Boat."""

        LIMIT = 3
        name = "x"

        def __init__(self, a, /, b, *, c=1, **kw):
            self.a = a
            local = 1

            def helper():
                pass

        @property
        def size(self) -> int:
            return 1

        @size.setter
        def size(self, v):
            pass

        async def płyń(self, *args):
            await x

        class Inner:
            pass


    async def main():
        match x:
            case 1:
                def in_case(): ...
    '''
)


def outline_rows(text: str) -> list[tuple[str, str, int]]:
    return [(f.qualified, f.symbol.kind_label, f.depth) for f in flatten(python_outline(text))]


def test_python_outline_structure() -> None:
    assert outline_rows(PY) == [
        ("MAX_ŻÓŁW", "constant", 0),
        ("zmienna", "variable", 0),
        ("a", "variable", 0),
        ("Alias", "variable", 0),
        ("T", "constant", 0),
        ("fast_impl", "function", 0),
        ("Łódź", "class", 0),
        ("Łódź.LIMIT", "constant", 1),
        ("Łódź.name", "variable", 1),
        ("Łódź.__init__", "method", 1),
        ("Łódź.__init__.helper", "function", 2),
        ("Łódź.size", "property", 1),
        ("Łódź.size", "property", 1),
        ("Łódź.płyń", "method", 1),
        ("Łódź.Inner", "class", 1),
        ("main", "function", 0),
        ("main.in_case", "function", 1),
    ]


def test_python_outline_positions_are_utf8() -> None:
    syms = python_outline(PY)
    lines = PY.split("\n")
    by_name = {f.qualified: f.symbol for f in flatten(syms)}

    def text_of(span: Span) -> str:
        assert span.start.line == span.end.line
        b = lines[span.start.line].encode()
        return b[span.start.col : span.end.col].decode()

    boat = by_name["Łódź"]
    assert text_of(boat.selection_range) == "Łódź"
    assert lines[boat.range.start.line] == "@decorator"  # range starts at the first decorator
    assert boat.range.end.line == lines.index("        pass", lines.index("    class Inner:"))
    swim = by_name["Łódź.płyń"]
    assert text_of(swim.selection_range) == "płyń"
    assert swim.detail == "(self, *args)"
    assert by_name["Łódź.__init__"].detail == "(self, a, /, b, *, c, **kw)"
    assert text_of(by_name["MAX_ŻÓŁW"].selection_range) == "MAX_ŻÓŁW"
    # symbol_at follows the caret into the method body
    hit = symbol_at(syms, Pos(lines.index("        await x"), 8))
    assert hit is not None and hit.qualified == "Łódź.płyń"


def test_python_outline_crlf_and_cr() -> None:
    src = "class A:\n    def m(self): ...\n\ndef f(): ...\n"
    for eol in ("\r\n", "\r"):
        rows = outline_rows(src.replace("\n", eol))
        assert rows == [("A", "class", 0), ("A.m", "method", 1), ("f", "function", 0)]
        syms = python_outline(src.replace("\n", eol))
        assert syms[1].selection_range == S(3, 4, 3, 5)


def test_python_outline_regex_fallback_on_syntax_error() -> None:
    src = textwrap.dedent(
        """\
        class Ćma:
            def a(self):
                x = (
            # comment at column 4

            async def b(self):
                pass
        def żuk(:
            pass
        x = 1
        def last(): pass
        """
    )
    rows = outline_rows(src)
    assert rows == [
        ("Ćma", "class", 0),
        ("Ćma.a", "method", 1),
        ("Ćma.b", "method", 1),
        ("żuk", "function", 0),
        ("last", "function", 0),
    ]
    syms = python_outline(src)
    assert syms[0].range == Span(Pos(0, 0), Pos(6, 12))
    assert syms[0].selection_range == S(0, 6, 0, 10)  # "Ćma" is 4 bytes
    assert syms[1].range.end == Pos(8, 8)
    assert python_outline("") == []
    assert python_outline("\x00") == []


def _big_python(n_lines: int) -> str:
    out: list[str] = []
    i = 0
    while len(out) < n_lines:
        out += [
            f"class Klasa{i}(Base):",
            f'    """Docstring for class {i} — zażółć."""',
            f"    LIMIT_{i} = {i}",
            "",
            f"    def method_{i}(self, a: int, b: str = 'x') -> dict[str, int]:",
            "        result = {k: v for k, v in zip(a, b) if v}",
            "        for item in range(10):",
            "            if item % 2:",
            "                result[str(item)] = item * 2",
            "        return result",
            "",
            "    @property",
            f"    def value_{i}(self):",
            f"        return self._value_{i}",
            "",
            "",
            f"def function_{i}(x, *args, **kwargs):",
            "    try:",
            "        return call(x, *args, **kwargs)",
            "    except ValueError as exc:",
            "        raise RuntimeError(str(exc)) from exc",
            "",
            "",
        ]
        i += 1
    return "\n".join(out[:n_lines]) + "\n"


def test_python_outline_speed_5000_lines() -> None:
    text = _big_python(5000)
    python_outline(text)
    best = min(_timed(lambda: python_outline(text)) for _ in range(3))
    assert len(flatten(python_outline(text))) > 1000
    assert best < 0.15, f"python_outline took {best * 1000:.1f} ms"  # budget 50 ms, CI slack


def _timed(fn: Any) -> float:
    t = time.perf_counter()
    fn()
    return time.perf_counter() - t


# -- matcher -----------------------------------------------------------------------------


def flat(*qualified: str) -> list[FlatSymbol]:
    out = []
    for q in qualified:
        container, _, name = q.rpartition(".")
        s = Symbol(name, 12, S(0, 0, 0, 0), S(0, 0, 0, 0), container=container)
        out.append(FlatSymbol(s, s.qualified, q.count(".")))
    return out


def test_matcher_empty_query_document_order() -> None:
    items = flat("Zebra", "alpha", "Beta.gamma")
    m = SymbolMatcher(items)
    assert [x.item.name for x in m.match("")] == ["Zebra", "alpha", "gamma"]
    assert len(m.match("", limit=2)) == 2
    assert len(SymbolMatcher(items, limit=1).match("")) == 1
    assert len(SymbolMatcher(items, limit=0).match("")) == 3
    assert len(m) == 3


def test_matcher_ranks_names_over_container() -> None:
    items = flat("Parser.parse", "Parser.reset", "parse_args", "compare", "Pas.rse")
    m = SymbolMatcher(items)
    res = m.match("parse")
    names = [x.item.qualified for x in res]
    assert names[:2] == ["Parser.parse", "parse_args"] or names[:2] == [
        "parse_args",
        "Parser.parse",
    ]
    reset = next(x for x in res if x.item.qualified == "Parser.reset")
    assert reset.positions == () and reset.qualified_positions == (0, 1, 2, 3, 4)
    assert res.index(reset) > names.index("Parser.parse")
    top = res[0]
    assert "".join(top.item.name[i] for i in top.positions).lower() == "parse"


def test_matcher_dotted_query_and_narrowing() -> None:
    items = flat("Łódź.płyń", "Łódź.stop", "płytka")
    m = SymbolMatcher(items)
    assert [x.item.qualified for x in m.match("łódź.pł")] == ["Łódź.płyń"]
    assert next(x.item.qualified for x in m.match("pł")) in ("Łódź.płyń", "płytka")
    assert [x.item.qualified for x in m.match("płyt")] == ["płytka"]  # narrowed
    assert m.match("xyz") == []
    m.set_items(flat("other"))
    assert [x.item.name for x in m.match("o")] == ["other"]


def test_matcher_workspace_rows() -> None:
    rows = [
        WorkspaceSymbolRow("Foo", 5, "file:///a.py", None, "pkg"),
        WorkspaceSymbolRow("foo_bar", 12, "file:///b.py", None),
    ]
    m = SymbolMatcher(rows)
    assert {x.item.name for x in m.match("foo")} == {"Foo", "foo_bar"}


@pytest.fixture(scope="module")
def five_k_symbols() -> list[FlatSymbol]:
    syms = flatten(python_outline(_big_python(23 * 1001)))[:5000]  # 5 symbols per 23 lines
    assert len(syms) == 5000
    return syms


@pytest.mark.parametrize("query", ["m", "me", "met", "method_1", "k.v", "Klasa999"])
def test_matcher_speed_5k_symbols(query: str, five_k_symbols: list[FlatSymbol]) -> None:
    syms = five_k_symbols
    m = SymbolMatcher(syms)
    m.match(query)  # warm prepared cache like repeated keystrokes would
    best = min(_timed(lambda: SymbolMatcher(syms).match(query)) for _ in range(3))
    assert best < 0.05, f"{query!r}: {best * 1000:.1f} ms"  # budget 10 ms, CI slack


def test_outline_shape_ignores_positions_only() -> None:
    from untitled3000.core.symbols import outline_shape, python_outline

    a = python_outline("class A:\n    def f(self): pass\n\ndef g(): pass\n")
    b = python_outline("\n\nclass A:\n\n    def f(self): pass\n\n\ndef g(): pass\n")
    assert a != b and outline_shape(a) == outline_shape(b)
    c = python_outline("class A:\n    def f2(self): pass\n\ndef g(): pass\n")
    assert outline_shape(c) != outline_shape(a)


def test_outline_of_too_deeply_nested_source_falls_back_to_the_scan() -> None:
    from untitled3000.core.symbols import python_outline

    text = "def f():\n    x = " + "(" * 5000 + ")" * 5000 + "\n"
    names = [s.name for s in python_outline(text)]
    assert names == ["f"]


def test_outline_label_shows_signatures_types_and_values() -> None:
    from untitled3000.core.symbols import Symbol, outline_label
    from untitled3000.core.textpos import Pos, Span

    sp = Span(Pos(0, 0), Pos(0, 1))
    assert outline_label(Symbol("f", 12, sp, sp, "(a, b): int")) == "f(a, b): int"
    assert outline_label(Symbol("p", 7, sp, sp, ": ?Foo")) == "p: ?Foo"
    assert outline_label(Symbol("C", 14, sp, sp, " = 1")) == "C = 1"
    assert outline_label(Symbol("x", 13, sp, sp, "some server text")) == "x"


def test_outline_shape_includes_visibility() -> None:
    from untitled3000.core.symbols import Symbol, outline_shape
    from untitled3000.core.textpos import Pos, Span

    sp = Span(Pos(0, 0), Pos(0, 1))
    pub = Symbol("m", 6, sp, sp, visibility="public")
    priv = Symbol("m", 6, sp, sp, visibility="private")
    assert outline_shape([pub]) != outline_shape([priv])
