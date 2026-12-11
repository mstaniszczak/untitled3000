"""Cyclomatic complexity per function and its change (``core/review/complexity.py``)."""

from __future__ import annotations

import pytest
from tests.core.semantic_diff.helpers import facts

from untitled3000.core.review.complexity import (
    changes,
    first_hunks,
    functions_of,
    hunk_annotations,
)
from untitled3000.core.semantic_diff.model import Cancelled


def cx(src: str) -> dict[str, int]:
    found = functions_of(src)
    assert found is not None
    return {f.name: f.complexity for f in found}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("pass", 1),
        ("if a:\n        pass", 2),
        ("if a:\n        pass\n    elif b:\n        pass\n    else:\n        pass", 3),
        ("for i in a:\n        pass\n    else:\n        pass", 2),
        ("while a:\n        pass", 2),
        (
            "try:\n        pass\n    except A:\n        pass\n    except (B, C):\n        pass\n"
            "    finally:\n        pass",
            3,
        ),
        ("x = a and b and c", 3),
        ("x = a or b and c", 3),
        ("x = 1 if a else 2", 2),
        ("x = [i for i in a if i if i > 1]", 4),
        ("x = [j for i in a for j in i]", 3),
        ("x = {i: 1 for i in a}", 2),
        ("x = (i for i in a)", 2),
        ("match a:\n        case 1:\n            pass\n        case _:\n            pass", 3),
        ("with a:\n        assert b\n        return c", 1),
        ("x = lambda: a if b else c", 2),
    ],
)
def test_counting(body: str, expected: int) -> None:
    assert cx(f"def f(a, b=None, c=None):\n    {body}\n") == {"f": expected}


def test_async_forms() -> None:
    src = (
        "async def f(a):\n    async for i in a:\n        await i\n    return [x async for x in a]\n"
    )
    assert cx(src) == {"f": 3}


def test_nested_function_counts_on_its_own() -> None:
    src = (
        "def outer(a):\n    if a:\n        pass\n"
        "    def inner(b):\n        if b:\n            pass\n        if a:\n            pass\n"
        "    return inner\n"
    )
    assert cx(src) == {"outer": 2, "outer.inner": 3}


def test_decorators_and_defaults_belong_to_the_enclosing_function() -> None:
    src = (
        "def outer(a):\n"
        "    @deco(1 if a else 2)\n"
        "    def inner(x=(3 if a else 4)):\n        pass\n"
        "    return inner\n"
    )
    assert cx(src) == {"outer": 3, "outer.inner": 1}


def test_methods_have_their_class_in_the_name_and_the_class_body_counts_for_none() -> None:
    src = (
        "class A:\n    x = 1 if y else 2\n"
        "    def m(self, a):\n        if a:\n            pass\n"
        "    class B:\n        def n(self):\n            pass\n"
    )
    assert cx(src) == {"A.m": 2, "A.B.n": 1}


def test_a_class_inside_a_function() -> None:
    src = "def f():\n    class C:\n        def m(self):\n            if 1:\n                pass\n"
    assert cx(src) == {"f": 1, "f.C.m": 2}


def test_duplicate_names_keep_one_entry_each_in_source_order() -> None:
    src = (
        "from typing import overload\n\n"
        "@overload\ndef f(a: int) -> int: ...\n"
        "@overload\ndef f(a: str) -> str: ...\n"
        "def f(a):\n    if a:\n        pass\n    return a\n"
    )
    found = functions_of(src)
    assert found is not None and [(f.name, f.complexity) for f in found] == [
        ("f", 1),
        ("f", 1),
        ("f", 2),
    ]


def test_span_includes_decorators() -> None:
    found = functions_of("@a\n@b\ndef f():\n    pass\n")
    assert found is not None and (found[0].first, found[0].last) == (1, 4)


def test_text_that_cannot_be_measured() -> None:
    assert functions_of("def f(:\n") is None
    assert functions_of("x = 1\n" * 30_000) is None  # over MAX_AST_CHARS
    assert functions_of(None) == ()
    assert functions_of("\ufeffdef f():\r\n    if 1:\r\n        pass\r\n") is not None


def test_a_deep_statement_tree_is_walked_without_recursion() -> None:
    depth = 90  # ast.parse allows about 100 nested blocks; the walk must not use the stack
    src = "def f(a):\n"
    for i in range(depth):
        src += "    " * (i + 1) + "if a:\n"
    src += "    " * (depth + 1) + "pass\n"
    import sys

    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(60)  # a recursive walk of 90 levels would fail at once
    try:
        found = functions_of(src)
    finally:
        sys.setrecursionlimit(limit)
    assert found is not None and found[0].complexity == depth + 1


def test_cancel() -> None:
    with pytest.raises(Cancelled):
        functions_of("def f():\n    pass\n", cancel=lambda: True)


# -- pairing -----------------------------------------------------------------------------


def pair(old: str, new: str, *, inc: int = 3, warn: int = 10) -> list[str]:
    o, n = functions_of(old), functions_of(new)
    assert o is not None and n is not None
    return [c.text() for c in changes(o, n, min_increase=inc, warn=warn)]


BRANCHY = "def f(a):\n" + "".join(f"    if a == {i}:\n        pass\n" for i in range(5)) + "\n"


def test_a_rise_by_the_minimum_is_shown_less_is_not() -> None:
    assert pair("def f(a):\n    pass\n", BRANCHY) == ["f: 1 → 6"]
    assert pair("def f(a):\n    pass\n", BRANCHY, inc=5) == ["f: 1 → 6"]
    assert pair("def f(a):\n    pass\n", BRANCHY, inc=6) == []
    two = "def f(a):\n    if a:\n        pass\n    if a > 1:\n        pass\n"
    assert pair("def f(a):\n    pass\n", two) == []  # +2 < 3


def test_a_fall_and_no_change_are_never_shown() -> None:
    assert pair(BRANCHY, "def f(a):\n    pass\n") == []
    assert pair(BRANCHY, BRANCHY) == []


def test_zero_switches_it_off() -> None:
    assert pair("def f(a):\n    pass\n", BRANCHY, inc=0) == []
    assert pair("", BRANCHY, inc=0, warn=1) == []


def test_a_new_function_is_shown_from_warn() -> None:
    assert pair("", BRANCHY, warn=6) == ["f: new → 6"]
    assert pair("", BRANCHY, warn=7) == []
    assert pair("", BRANCHY, warn=0) == []  # 0: never for new functions


def test_added_overload_is_skipped_not_a_false_jump() -> None:
    two = "def f(a):\n    pass\ndef f(a, b):\n    pass\n"
    three = two + BRANCHY
    assert pair(two, three) == []
    assert pair(three, two) == []


def test_getter_and_setter_are_paired_in_order() -> None:
    old = "class A:\n    @property\n    def x(self):\n        return 1\n" + (
        "    @x.setter\n    def x(self, v):\n        pass\n"
    )
    new = old.replace(
        "        pass\n", "".join("        if v:\n            pass\n" for _ in range(4))
    )
    assert pair(old, new) == ["A.x: 1 → 5"]


def test_all_new_overloads_report_the_worst_as_new() -> None:
    src = "def g(a):\n    pass\n" + BRANCHY
    assert pair("", src + "def f(a, b):\n    pass\n", warn=6) == ["f: new → 6"]
    assert pair("def f(a):\n    pass\n", BRANCHY + "def f(a, b):\n    pass\n") == []


def test_a_rename_is_a_new_function() -> None:
    assert pair(BRANCHY, BRANCHY.replace("def f", "def g"), warn=6) == ["g: new → 6"]


def test_methods_are_paired_by_their_path() -> None:
    old = "class A:\n    def m(self):\n        pass\nclass B:\n    def m(self):\n        pass\n"
    new = old.replace(
        "class B:\n    def m(self):\n        pass",
        "class B:\n    def m(self):\n"
        + "".join("        if self:\n            pass\n" for _ in range(4)),
    )
    assert pair(old, new) == ["B.m: 1 → 5"]


# -- hunks -------------------------------------------------------------------------------


def annotate(old: str, new: str, **kw: int) -> list[tuple[int, str, str]]:
    f = facts(old, new)
    o, n = functions_of(old), functions_of(new)
    assert o is not None and n is not None
    found = changes(o, n, min_increase=kw.get("inc", 3), warn=kw.get("warn", 10))
    return [
        (a.hunk, a.badges[0].text, a.badges[0].tooltip)
        for a in hunk_annotations(found, f.hunks, o, n)
    ]


FILLER = "".join(f"x{i} = {i}\n" for i in range(20))


def test_the_badge_sits_on_the_first_hunk_that_touches_the_function() -> None:
    old = "def f(a):\n    x = 1\n    y = 2\n    return a\n" + FILLER + "z = 1\n"
    new = (
        "def f(a):\n    x = 1 if a else 2\n    y = 2 if a else 3\n"
        "    if a and a > 1 and a > 2:\n        return 5\n    return a\n" + FILLER + "z = 2\n"
    )
    out = annotate(old, new)
    assert len(out) == 1 and out[0][0] == 0
    assert out[0][1] == "f: 1 → 6"


def test_several_functions_in_one_hunk_worst_is_the_text_all_are_in_the_tooltip() -> None:
    old = "def f(a):\n    pass\n\n\ndef g(a):\n    pass\n"
    new = (
        "def f(a):\n"
        + "    if a:\n        pass\n" * 3
        + "\n\ndef g(a):\n"
        + "    if a:\n        pass\n" * 6
    )
    ((hunk, text, tip),) = annotate(old, new)
    assert hunk == 0 and text == "g: 1 → 7 (+1)"
    assert "f: 1 → 4" in tip and "g: 1 → 7" in tip and "heuristic" in tip


def test_a_function_untouched_by_every_hunk_is_dropped() -> None:
    old = "def f(a):\n    pass\n" + FILLER
    f = facts(old, old + "w = 1\n")
    o = functions_of(old)
    assert o is not None
    from untitled3000.core.review.complexity import Change

    ch = Change("f", 1, 9, (1, 2), (1, 2))
    assert first_hunks([ch], f.hunks, o, o) == {}


def test_a_name_that_imitates_the_reviewed_mark_gets_a_plain_text() -> None:
    new = BRANCHY.replace("def f", "def mark_reviewed")
    ((_, text, _),) = annotate("def mark_reviewed(a):\n    pass\n", new)
    assert text == "complexity: 1 → 6"


def test_a_long_name_is_cut() -> None:
    name = "a_very_long_function_name_indeed_longer_than_limit"
    ((_, text, _),) = annotate(
        f"def {name}(a):\n    pass\n", BRANCHY.replace("def f", f"def {name}")
    )
    assert text.startswith("…") and text.endswith(": 1 → 6") and len(text) <= 48


# -- the lines a hunk really changed -----------------------------------------------------


def hunk_of(old: str, new: str) -> list[tuple[int, str]]:
    return [(h, t) for h, t, _ in annotate(old, new)]


def test_context_lines_do_not_touch_the_next_function() -> None:
    old = "def f(a):\n    x = 1\n    return x\n\n\ndef g(a):\n    pass\n"
    new = "def f(a):\n    x = 1\n    return x\n\n\ndef g(a):\n" + "    if a:\n        pass\n" * 5
    # the hunk starts at g's def line (context) but only g's lines changed
    assert hunk_of(old, new) == [(0, "g: 1 → 6")]
    old2 = "def f(a):\n    x = 1\n    return x\n\n\ndef g(a):\n    pass\n"
    new2 = old2.replace("return x", "return x if a else 0 if a > 1 else 3 if a > 2 else 4")
    assert hunk_of(old2, new2) == [(0, "f: 1 → 4")]  # g sits within 3 context lines: no badge


def test_a_change_inside_a_nested_function_does_not_touch_the_outer_one() -> None:
    old = (
        "def outer(a):\n    if a:\n        pass\n"
        "    def inner(b):\n        return b\n    return inner\n"
    )
    new = old.replace(
        "        return b\n", "".join("        if b:\n            pass\n" for _ in range(4))
    )
    assert hunk_of(old, new) == [(0, "outer.inner: 1 → 5")]


def test_without_an_owning_line_the_changed_lines_in_the_span_decide() -> None:
    from untitled3000.core.review.complexity import Change

    f = facts("a = 1\nb = 2\nc = 3\nd = 4\n", "a = 1\nb = 2\nc = 33\nd = 4\n")
    ch = Change("f", 1, 9, None, (2, 4))  # no function on either side owns line 3
    assert list(first_hunks([ch], f.hunks, [], [])) == [0]
    far = Change("g", 1, 9, None, (50, 60))
    assert first_hunks([far], f.hunks, [], []) == {}


def test_a_pure_deletion_hunk_elsewhere_gives_no_badge_and_in_the_span_it_counts() -> None:
    body = "".join(f"    if a == {i}:\n        pass\n" for i in range(4))
    old = "def f(a):\n    pass\n\n\ndef g(a):\n" + body + "    return a\n"
    # f gets a rise by a rewrite, g only loses a line far from it
    new = (
        "def f(a):\n"
        + body
        + "\n\ndef g(a):\n"
        + body.replace("    if a == 3:\n        pass\n", "")
        + "    return a\n"
    )
    out = hunk_of(old, new)
    assert [t for _, t in out] == ["f: 1 → 5"]


def test_crlf_text_keeps_the_lines() -> None:
    old = "def f(a):\r\n    pass\r\n\r\n\r\ndef g(a):\r\n    pass\r\n"
    new = old.replace(
        "def f(a):\r\n    pass\r\n", "def f(a):\r\n" + "    if a:\r\n        pass\r\n" * 4
    )
    assert hunk_of(old, new) == [(0, "f: 1 → 5")]


def test_the_tooltip_keeps_its_closing_sentence_and_fits() -> None:
    from untitled3000.core.review.annotations import MAX_TOOLTIP, utf16_len

    old = "".join(f"def {'x' * 60}{i}(a):\n    pass\n" for i in range(10))
    new = "".join(f"def {'x' * 60}{i}(a):\n" + "    if a:\n        pass\n" * 5 for i in range(10))
    ((_, text, tip),) = annotate(old, new)
    assert utf16_len(tip) <= MAX_TOOLTIP and tip.endswith("counts as new.")
    assert "more" in tip and "#" not in tip and text.endswith("(+9)")
