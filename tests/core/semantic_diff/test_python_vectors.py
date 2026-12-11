"""Semantic diff vectors for Python (``core/semantic_diff/python.py``): real diff documents
(``diffdoc.from_texts``) of two texts and what each hunk is.

The rule under test is strict equality of normalised syntax trees. The *negative* vectors
look cosmetic at a glance but change the program: each must stay unlabelled (or at least
never ``cosmetic``)."""

from __future__ import annotations

import pytest
from tests.core.semantic_diff.helpers import facts, kinds, verdicts

from untitled3000.core.review.annotations import FileTexts
from untitled3000.core.semantic_diff import (
    BASIS_AST,
    BASIS_WHITESPACE,
    COSMETIC,
    IMPORTS,
    MOVED,
    RENAME,
    Cancelled,
    Options,
    analyze,
)
from untitled3000.core.semantic_diff import python as py

BASE = '''\
"""A demo module."""

import os
import sys
from collections import OrderedDict


def total(items, start=0):
    """Sum the items."""
    result = start
    for item in items:
        result = result + item
    return result


class Shop:
    tax = 0.2

    def __init__(self, name):
        self.name = name

    def price(self, net):
        return net * (1 + self.tax)
'''


def cosmetic(old: str, new: str, options: Options | None = None) -> bool:
    """Every hunk is cosmetic."""
    return all(k == COSMETIC for k in kinds(old, new, options))


def none_cosmetic(old: str, new: str, options: Options | None = None) -> bool:
    return all(k != COSMETIC for k in kinds(old, new, options))


# -- cosmetic ------------------------------------------------------------------------------------
def test_formatting_only() -> None:
    new = (
        BASE.replace("result = result + item", "result = (result +\n                  item)")
        .replace("return net * (1 + self.tax)", "return net*(1+self.tax)")
        .replace("def __init__(self, name):", "def __init__(\n        self,\n        name,\n    ):")
        .replace("tax = 0.2", "tax = .2")
    )
    _f, vs = verdicts(BASE, new)
    assert vs and all(v.kind == COSMETIC and v.basis == BASIS_AST for v in vs.values())
    assert cosmetic(BASE, new)


def test_quotes_and_number_spelling_are_formatting() -> None:
    old = "A = 'x'\nB = 0x10\nC = 1_000\n"
    assert cosmetic(old, 'A = "x"\nB = 16\nC = 1000\n')


def test_import_reorder() -> None:
    new = BASE.replace(
        "import os\nimport sys\nfrom collections import OrderedDict\n",
        "from collections import OrderedDict\nimport sys\nimport os\n",
    )
    # reordered import statements: their own label, not cosmetic (modules run in order)
    assert kinds(BASE, new) == [IMPORTS]


def test_plain_imports_swapped_are_reordered_not_cosmetic() -> None:
    assert kinds("import a\nimport b\n", "import b\nimport a\n") == [IMPORTS]
    assert kinds("import os, sys\n\nx = 1\n", "import sys\nimport os\n\nx = 1\n") == [IMPORTS]
    assert kinds("import os, sys\n", "import sys, os\n") == [IMPORTS]  # in one statement too
    old = "from a import x, y\n\nz = 1\n"
    assert kinds(old, "from a import y\nfrom a import x\n\nz = 1\n") == [IMPORTS]


def test_names_inside_one_from_import_are_cosmetic() -> None:
    old = "from shop import (\n    price,\n    cart,\n)\n"
    assert kinds(old, "from shop import cart, price\n") == [COSMETIC]
    # the same name bound twice: order counts
    old = "from shop import a as x, b as x\n"
    assert kinds(old, "from shop import b as x, a as x\n") == [None]


def test_future_imports_are_never_a_reorder() -> None:
    old = "from __future__ import annotations\nfrom __future__ import division\nimport os\n"
    new = "from __future__ import division\nfrom __future__ import annotations\nimport os\n"
    assert kinds(old, new) == [None]


def test_reordered_imports_with_a_real_change_are_neither() -> None:
    assert kinds("import a\nimport b\n", "import b\nimport c\n") == [None]


def test_comment_only() -> None:
    new = BASE.replace("    tax = 0.2\n", "    # the default rate\n    tax = 0.2  # 20 %\n")
    assert cosmetic(BASE, new)
    # comments count as code when the setting says so
    assert none_cosmetic(BASE, new, Options(comments=False))


DIRECTIVES = [
    "# type: ignore",
    "# type: int",
    "# noqa",
    "# noqa: E501",
    "# pragma: no cover",
    "# pylint: disable=all",
    "# fmt: off",
    "# isort: skip",
    "# mypy: ignore-errors",
    "# pyright: ignore",
    "# ruff: noqa",
    "# NOQA",
    "# see below  # type: ignore[attr-defined]",
]


@pytest.mark.parametrize("directive", DIRECTIVES)
def test_directive_comments_are_never_cosmetic(directive: str) -> None:
    old = "x = f()\n"
    added = f"x = f()  {directive}\n"
    assert kinds(old, added) == [None]  # added
    assert kinds(added, old) == [None]  # removed
    changed = added.replace(directive, directive + "x")
    assert kinds(added, changed) == [None]  # changed
    # an unchanged directive on a reformatted line is fine
    assert kinds(added, f"x = f( )  {directive}\n") == [COSMETIC]


def test_a_comment_mentioning_types_is_not_a_directive() -> None:
    assert kinds("x = 1\n", "x = 1  # the typed value\n") == [COSMETIC]


def test_same_comments_reformatted_when_comments_count() -> None:
    old = "x = 1  # one\n"
    assert cosmetic(old, "x=1  # one\n", Options(comments=False))
    assert none_cosmetic(old, "x=1  # uno\n", Options(comments=False))


def test_blank_lines() -> None:
    new = BASE.replace("    result = start\n", "    result = start\n\n")
    assert cosmetic(BASE, new)
    new = BASE.replace("\n\nclass Shop:", "\n\n\n\nclass Shop:")
    assert cosmetic(BASE, new)


def test_crlf_against_lf() -> None:
    crlf = BASE.replace("\n", "\r\n")
    f, vs = verdicts(BASE, crlf)
    assert f.hunks and all(vs[h.index].kind == COSMETIC for h in f.hunks)


def test_decorator_reformatted() -> None:
    old = "import functools\n\n\n@functools.lru_cache(maxsize=10)\ndef f(x):\n    return x\n"
    new = old.replace("lru_cache(maxsize=10)", "lru_cache(\n    maxsize = 10\n)")
    assert cosmetic(old, new)


def test_nested_classes() -> None:
    old = (
        "class Outer:\n"
        "    class Inner:\n"
        "        def m(self):\n"
        "            return [1,2]\n"
        "\n"
        "    def n(self):\n"
        "        return 3\n"
    )
    assert cosmetic(old, old.replace("[1,2]", "[1, 2]"))
    assert none_cosmetic(old, old.replace("[1,2]", "[1, 3]"))


def test_async_defs() -> None:
    old = "async def fetch(url):\n    async with open(url) as f:\n        return await f.read( )\n"
    assert cosmetic(old, old.replace("f.read( )", "f.read()"))
    # async → sync is a change
    sync = "def fetch(url):\n    async with open(url) as f:\n        return await f.read( )\n"
    assert none_cosmetic(old, sync)


def test_cosmetic_hunk_next_to_a_real_change_in_the_same_function() -> None:
    old = "def f(a):\n" + "".join(f"    x{i} = a+{i}\n" for i in range(20)) + "    return a\n"
    new = old.replace("x0 = a+0", "x0 = a + 0").replace("x19 = a+19", "x19 = a+190")
    f = facts(old, new)
    assert len(f.hunks) == 2
    assert kinds(old, new) == [COSMETIC, None]


def test_a_new_function_elsewhere_does_not_spoil_a_cosmetic_hunk() -> None:
    old = BASE + "".join(f"\n\nVALUE_{i} = {i}\n" for i in range(5))
    new = (
        old.replace("result = result + item", "result = result+item")
        + "\n\ndef added():\n    pass\n"
    )
    assert kinds(old, new) == [COSMETIC, None]


def test_docstring_change_is_not_cosmetic_unless_the_setting_says() -> None:
    new = BASE.replace('"""Sum the items."""', '"""Sum all the items."""')
    assert none_cosmetic(BASE, new)
    assert cosmetic(BASE, new, Options(docstrings=True))
    # a docstring added
    new = BASE.replace(
        "    def price(self, net):\n", '    def price(self, net):\n        """Gross."""\n'
    )
    assert none_cosmetic(BASE, new)
    assert cosmetic(BASE, new, Options(docstrings=True))


def test_string_literal_change_is_never_cosmetic() -> None:
    old = 'NAME = "shop"\n'
    assert none_cosmetic(old, 'NAME = "Shop"\n')
    assert none_cosmetic(old, 'NAME = "Shop"\n', Options(docstrings=True))
    # the second string of a body is not a docstring
    old = 'def f():\n    """Doc."""\n    "not a docstring"\n    return 1\n'
    new = old.replace("not a docstring", "changed")
    assert none_cosmetic(old, new, Options(docstrings=True))


# -- negative: looks cosmetic, is not ---------------------------------------------------------
@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(
            "def f(a, b=1):\n    return a\n", "def f(a, b=2):\n    return a\n", id="default"
        ),
        pytest.param(
            "def f(a, b=1):\n    return a\n", "def f(a, b=1.0):\n    return a\n", id="int-float"
        ),
        pytest.param("X = 1\n", "X = True\n", id="int-bool"),
        pytest.param("X = a + b\n", "X = a - b\n", id="operator"),
        pytest.param("X = a < b\n", "X = a <= b\n", id="comparison"),
        pytest.param("X = a is b\n", "X = a == b\n", id="is-vs-eq"),
        pytest.param("X = a is not b\n", "X = not a is b\n", id="is-not"),
        pytest.param('X = f"{a}"\n', 'X = f"{b}"\n', id="fstring-name"),
        pytest.param('X = f"x{a}"\n', 'X = f"y{a}"\n', id="fstring-text"),
        pytest.param('X = f"{a!r}"\n', 'X = f"{a!s}"\n', id="fstring-conversion"),
        pytest.param('X = f"{a:>3}"\n', 'X = f"{a:>4}"\n', id="fstring-format"),
        pytest.param("X = b'a'\n", "X = 'a'\n", id="bytes-str"),
        pytest.param(
            "@cache\ndef f():\n    pass\n", "@lru_cache\ndef f():\n    pass\n", id="decorator"
        ),
        pytest.param(
            "@a\n@b\ndef f():\n    pass\n", "@b\n@a\ndef f():\n    pass\n", id="decorator-order"
        ),
        pytest.param(
            "def f():\n    a()\n    b()\n", "def f():\n    b()\n    a()\n", id="statement-order"
        ),
        pytest.param(
            "def f(x):\n    if x:\n        a()\n        b()\n",
            "def f(x):\n    if x:\n        a()\n    b()\n",
            id="dedent",
        ),
        pytest.param(
            "from a import x\nfrom b import x\n\nprint(x)\n",
            "from b import x\nfrom a import x\n\nprint(x)\n",
            id="import-shadowing",
        ),
        pytest.param(
            "import a as m\nfrom b import m\n",
            "from b import m\nimport a as m\n",
            id="import-same-name",
        ),
        pytest.param(
            "from a import *\nfrom b import *\n",
            "from b import *\nfrom a import *\n",
            id="star-imports",
        ),
        pytest.param(
            "import os\nx = 1\nimport sys\n",
            "import os\nimport sys\nx = 1\n",
            id="import-past-code",
        ),
        pytest.param("x = [1, 2]\n", "x = (1, 2)\n", id="list-tuple"),
        pytest.param("x = (1)\n", "x = (1,)\n", id="tuple-comma"),
        pytest.param("x = 'a' 'b'\n", "x = 'a', 'b'\n", id="implicit-concat"),
        pytest.param("x = -1 ** 2\n", "x = (-1) ** 2\n", id="precedence"),
        pytest.param(
            "class A(B): x = 1\n", "class A(C): x = 1\n", id="class-header-on-the-body-line"
        ),
        pytest.param("def f(): pass\n", "async def f(): pass\n", id="async-on-one-line"),
        pytest.param(
            "def f():\n    s = '''\n# a\n'''\n",
            "def f():\n    s = '''\n# b\n'''\n",
            id="hash-in-a-string",
        ),
        pytest.param("x = 1\n", "x = 1\ny = 2\n", id="statement-added"),
        pytest.param("x = 1\ny = 2\n", "x = 1\n", id="statement-removed"),
        pytest.param(
            "def f():\n    pass\n\n\ndef g():\n    pass\n",
            "def g():\n    pass\n\n\ndef f():\n    pass\n",
            id="definition-order",
        ),
        pytest.param(
            "class A:\n    def m(self):\n        pass\n\n    def m(self):\n        return 1\n",
            "class A:\n    def m(self):\n        return 1\n\n    def m(self):\n        pass\n",
            id="redefinition-order",
        ),
        pytest.param("x = 1\n", "x: int = 1\n", id="annotation"),
        pytest.param("global_ = f(a, b)\n", "global_ = f(b, a)\n", id="argument-order"),
        pytest.param("f(a=1, b=2)\n", "f(b=2, a=1)\n", id="keyword-order"),
        pytest.param("x = {'a': 1, 'b': 2}\n", "x = {'b': 2, 'a': 1}\n", id="dict-order"),
    ],
)
def test_negative_vectors_are_not_cosmetic(old: str, new: str) -> None:
    assert none_cosmetic(old, new), kinds(old, new)
    # both sides are analysed as code (not a fallback): a comment line added is cosmetic
    for side in (old, new):
        _f, vs = verdicts(side, side + "# end\n")
        assert [(v.kind, v.basis) for v in vs.values()] == [(COSMETIC, BASIS_AST)]


def test_shebang_and_encoding_lines_are_not_cosmetic() -> None:
    old = "#!/usr/bin/env python3\nx = 1\n"
    assert none_cosmetic(old, "#!/usr/bin/env python2\nx = 1\n")
    old = "# -*- coding: utf-8 -*-\nx = 1\n"
    assert none_cosmetic(old, "# -*- coding: latin-1 -*-\nx = 1\n")
    # a plain comment on line 1 is
    assert cosmetic("# hello\nx = 1\n", "# hi\nx = 1\n")


def test_added_and_deleted_files_are_never_cosmetic() -> None:
    assert none_cosmetic(None, "# just a comment\n")  # type: ignore[arg-type]
    assert none_cosmetic("# just a comment\n", None)  # type: ignore[arg-type]
    assert kinds(None, "x = 1\n") == [None]  # pyright: ignore[reportArgumentType]


# -- rename --------------------------------------------------------------------------------------
def test_rename_of_a_local_variable() -> None:
    new = BASE.replace("result", "acc")
    _f, vs = verdicts(BASE, new)
    assert vs and all(v.kind == RENAME and v.rename == ("result", "acc") for v in vs.values())
    assert {v.places for v in vs.values()} == {len(vs)}


def test_rename_of_a_function_and_its_callers() -> None:
    old = "def helper(x):\n    return x * 2\n" + "".join(
        f"\n\ndef use{i}(v):\n    w = {i}\n    w = w + 1\n    w = w + 2\n"
        "    w = w + 3\n    return helper(v)\n"
        for i in range(3)
    )
    new = old.replace("helper", "double")
    f, vs = verdicts(old, new)
    assert len(f.hunks) == 4
    assert [vs[i].kind for i in range(4)] == [RENAME] * 4
    assert vs[0].rename == ("helper", "double") and vs[0].places == 4


def test_rename_with_a_formatting_change() -> None:
    old = "def f(a):\n    value = a+1\n    return value\n"
    new = "def f(a):\n    total = a + 1\n    return total\n"
    assert kinds(old, new) == [RENAME]


def test_not_a_rename_when_the_new_name_existed() -> None:
    # "return x" → "return y" where y is another variable: a real change
    old = "def f(x, y):\n    return x\n"
    new = "def f(x, y):\n    return y\n"
    assert kinds(old, new) == [None]


def test_not_a_rename_when_only_some_places_changed() -> None:
    old = "def f(x):\n    a = x\n    b = x\n" + "    pass\n" * 8 + "    return x\n"
    new = old.replace("a = x", "a = z")
    assert kinds(old, new) == [None]


def test_not_a_rename_when_the_module_still_uses_the_old_name() -> None:
    old = "def helper():\n    pass\n\n\nhelper()\n" + "\n" * 8 + "X = helper\n"
    new = "def run():\n    pass\n\n\nrun()\n" + "\n" * 8 + "X = helper\n"
    assert RENAME not in kinds(old, new)


def test_not_a_rename_when_a_nested_function_still_uses_the_old_name() -> None:
    old = "def f(x):\n    def g():\n        return x\n\n    y = x\n    return g\n"
    new = "def f(x):\n    def g():\n        return x\n\n    y = z\n    return g\n"
    assert kinds(old, new) == [None]
    # the closure renamed too: a rename
    new = old.replace("x", "z")
    assert set(kinds(old, new)) == {RENAME}


def test_not_a_rename_when_another_function_still_calls_the_old_name() -> None:
    old = "def helper():\n    pass\n\n\ndef use():\n" + "    pass\n" * 8 + "    return helper()\n"
    new = old.replace("def helper", "def run")
    assert kinds(old, new) == [None]


# reviewer cases: a different object, not a rename (never labelled one)
NOT_RENAMES = [
    pytest.param("x = 1\ny = 2\n\n\ndef f():\n    return x\n", "return x", "return y", id="global"),
    pytest.param("def f(o):\n    return o.get(1)\n", "o.get", "o.pop", id="attribute"),
    pytest.param(
        "def f(g):\n    return g(1, timeout=2)\n", "timeout=", "retries=", id="keyword-name"
    ),
    pytest.param("from deco import a\n\n\n@a\ndef f():\n    pass\n", "@a", "@b", id="decorator"),
    pytest.param("def f(o: int):\n    return o\n", "o: int", "o: str", id="annotation"),
    pytest.param("def f():\n    return len([])\n", "len(", "max(", id="builtin"),
    pytest.param(
        "def f(p):\n    match p:\n        case Point(x=0):\n            return 1\n",
        "Point(x=0)",
        "Point(y=0)",
        id="match-keyword",
    ),
    pytest.param(
        "def f(p):\n    match p:\n        case Color.RED:\n            return 1\n",
        "Color.RED",
        "Color.BLUE",
        id="match-value",
    ),
    pytest.param(
        "import json\n\n\ndef f(s):\n    return json.loads(s)\n",
        "json",
        "ujson",
        id="imported-module",
    ),
]


@pytest.mark.parametrize(("old", "a", "b"), NOT_RENAMES)
def test_not_a_rename(old: str, a: str, b: str) -> None:
    new = old.replace(a, b)
    assert RENAME not in kinds(old, new), kinds(old, new)


def test_match_captures_renamed_consistently_are_a_rename() -> None:
    old = "def f(p):\n    match p:\n        case [first, *rest]:\n            return first\n"
    assert set(kinds(old, old.replace("first", "head"))) == {RENAME}


def test_a_global_defined_in_the_file_renamed_everywhere_is_a_rename() -> None:
    old = "LIMIT = 3\n\n\ndef f():\n    return LIMIT\n"
    assert set(kinds(old, old.replace("LIMIT", "MAX_ITEMS"))) == {RENAME}


def test_a_rename_with_another_change_is_not_a_rename() -> None:
    old = "def f(a):\n    value = a + 1\n    return value\n"
    new = "def f(a):\n    total = a + 2\n    return total\n"
    assert kinds(old, new) == [None]


# -- moved ---------------------------------------------------------------------------------------
MOVABLE = "def moved(a, b):\n    # adds\n    return a + b\n"


def test_move_within_a_file() -> None:
    filler = "".join(f"\n\ndef keep{i}():\n    return {i}\n" for i in range(4))
    old = MOVABLE + filler
    new = filler.lstrip("\n") + "\n\n" + MOVABLE
    _f, vs = verdicts(old, new)
    moved = [v for v in vs.values() if v.kind == MOVED]
    assert len(moved) == 2
    out = next(v for v in moved if v.moves[0].outgoing)
    came = next(v for v in moved if not v.moves[0].outgoing)
    assert out.moves[0].name == "moved" and out.moves[0].hunk == came.hunk
    assert came.moves[0].line == 1 and came.moves[0].path is None
    assert out.moves[0].line == new.split("\n").index("def moved(a, b):") + 1
    assert all(m.context_kept for v in moved for m in v.moves)


def moves_of(old: str, new: str) -> list[bool]:
    """``context_kept`` of every move found."""
    _f, vs = verdicts(old, new)
    return [m.context_kept for v in vs.values() if v.kind == MOVED for m in v.moves]


# reviewer cases: the definition is equal, its context is not — never "moved unchanged"
def test_same_name_definitions_swapped_are_not_moved_unchanged() -> None:
    filler = "".join(f"\n\nX{i} = {i}\n" for i in range(4))
    a, b = "def f():\n    return 1\n", "def f():\n    return 2\n"
    old = a + filler + "\n\n" + b
    new = b + filler + "\n\n" + a
    assert True not in moves_of(old, new)


def test_moved_below_its_first_use_is_not_moved_unchanged() -> None:
    filler = "".join(f"\n\nX{i} = {i}\n" for i in range(4))
    old = "def f():\n    return 1\n" + filler + "\n\nx = f()\n"
    new = filler.lstrip("\n") + "\n\nx = f()\n\n\ndef f():\n    return 1\n"
    found = moves_of(old, new)
    assert found and True not in found


def test_nested_function_moved_out_of_its_closure_is_not_moved_unchanged() -> None:
    inner = "    def inner():\n        return v\n"
    old = "def outer(v):\n" + inner + "\n" + "    w = 1\n" * 8 + "    return inner\n"
    new = (
        "def outer(v):\n" + "    w = 1\n" * 8 + "    return inner\n\n\ndef inner():\n    return v\n"
    )
    found = moves_of(old, new)
    assert found and True not in found


def test_move_across_a_use_inside_a_function_body_keeps_the_context() -> None:
    filler = "".join(f"\n\ndef keep{i}():\n    return f()\n" for i in range(4))
    old = "def f():\n    return 1\n" + filler
    new = filler.lstrip("\n") + "\n\ndef f():\n    return 1\n"
    assert moves_of(old, new) == [True, True]


def test_move_of_a_method_into_another_class() -> None:
    old = (
        "class A:\n    def m(self):\n        return 1\n\n    x = 1\n"
        + "\n" * 6
        + "class B:\n    y = 2\n"
    )
    new = (
        "class A:\n    x = 1\n"
        + "\n" * 6
        + "class B:\n    y = 2\n\n    def m(self):\n        return 1\n"
    )
    _f, vs = verdicts(old, new)
    assert [v.kind for v in vs.values()] == [MOVED, MOVED]


def test_a_moved_and_changed_definition_is_not_moved() -> None:
    filler = "".join(f"\n\ndef keep{i}():\n    return {i}\n" for i in range(4))
    old = MOVABLE + filler
    new = filler.lstrip("\n") + "\n\n" + MOVABLE.replace("a + b", "a - b")
    assert MOVED not in kinds(old, new)


def test_a_moved_definition_with_other_changes_in_the_hunk_is_not_moved() -> None:
    filler = "".join(f"\n\ndef keep{i}():\n    return {i}\n" for i in range(4))
    old = "X = 1\n\n\n" + MOVABLE + filler
    new = "X = 2\n" + filler + "\n\n" + MOVABLE
    _f, vs = verdicts(old, new)
    assert vs.get(0) is None or vs[0].kind != MOVED


def test_moved_comments_must_match_when_comments_count() -> None:
    filler = "".join(f"\n\ndef keep{i}():\n    return {i}\n" for i in range(4))
    old = MOVABLE + filler
    new = filler.lstrip("\n") + "\n\n" + MOVABLE.replace("# adds", "# sums")
    assert kinds(old, new).count(MOVED) == 2
    assert MOVED not in kinds(old, new, Options(comments=False))


def test_move_across_files() -> None:
    old = "X = 1\n\n\n" + MOVABLE
    new = "X = 1\n"
    other = FileTexts("pkg/other.py", "Y = 2\n", "Y = 2\n\n\n" + MOVABLE)
    _f, vs = verdicts(old, new, others=(other,))
    assert len(vs) == 1
    (v,) = vs.values()
    assert v.kind == MOVED
    assert v.moves[0].outgoing and v.moves[0].path == "pkg/other.py" and v.moves[0].line == 4
    assert not v.moves[0].context_kept  # another module: other globals
    # the other direction: the definition arrives here
    other = FileTexts("pkg/other.py", "Y = 2\n\n\n" + MOVABLE, "Y = 2\n")
    _f, vs = verdicts(new, old, others=(other,))
    (v,) = vs.values()
    assert v.kind == MOVED and not v.moves[0].outgoing and v.moves[0].path == "pkg/other.py"
    # into an added file
    _f, vs = verdicts(None, MOVABLE, others=(FileTexts("pkg/old.py", MOVABLE, ""),))
    assert [v.kind for v in vs.values()] == [MOVED]


def test_no_move_across_files_without_the_other_files() -> None:
    old = "X = 1\n\n\n" + MOVABLE
    assert kinds(old, "X = 1\n") == [None]


# -- fallback ------------------------------------------------------------------------------------
def test_syntax_error_on_one_side_falls_back_to_whitespace() -> None:
    old = "def f(:\n    return 1  \n"
    new = "def f(:\n    return 1\n"
    _f, vs = verdicts(old, new)
    assert [v.basis for v in vs.values()] == [BASIS_WHITESPACE]
    # the indentation of Python lines is kept
    assert kinds(old, "def f(:\n  return 1\n") == [None]
    # whitespace inside a line is not cosmetic here (it may sit in a string)
    assert kinds(old, "def f(:\n    return  1\n") == [None]
    # a real change stays
    assert kinds(old, "def f(:\n    return 2\n") == [None]


def test_python2_falls_back() -> None:
    old = 'print "hello"\nx = 1\n'
    _f, vs = verdicts(old, 'print "hello"  \nx = 1\n')
    assert [v.basis for v in vs.values()] == [BASIS_WHITESPACE]


def test_a_side_over_the_cap_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(py, "MAX_AST_CHARS", 10)
    _f, vs = verdicts("x = 1  \ny = 2\n", "x = 1\ny = 2\n")
    assert [v.basis for v in vs.values()] == [BASIS_WHITESPACE]


def test_hunks_that_do_not_match_the_texts_fall_back() -> None:
    f = facts("a = 1\n", "a = 1  \n")
    import dataclasses

    wrong = dataclasses.replace(f, old_text="zzz\n")
    assert [v.basis for v in analyze(wrong, Options())] == [BASIS_WHITESPACE]


def test_deep_expressions_do_not_hit_the_recursion_limit() -> None:
    old = "x = " + "+".join(["a"] * 5000) + "\n"
    assert cosmetic(old, old.replace("+", " + "))


@pytest.mark.filterwarnings("ignore::SyntaxWarning")
def test_code_with_parser_warnings_is_analysed() -> None:
    old = "x = '\\d'\n"
    assert cosmetic(old, "x  = '\\d'\n")
    assert none_cosmetic(old, "x  = '\\e'\n")


def test_cancel() -> None:
    f = facts(BASE, BASE.replace("a+b", "a + b").replace("tax = 0.2", "tax = 0.3"))
    with pytest.raises(Cancelled):
        analyze(f, Options(), cancel=lambda: True)


def test_ignore_whitespace_documents() -> None:
    old = BASE
    new = BASE.replace("return net * (1 + self.tax)", "return net * (1 + self.tax)  # gross")
    _f, vs = verdicts(old, new, ignore_whitespace=True)
    assert [v.kind for v in vs.values()] == [COSMETIC]
