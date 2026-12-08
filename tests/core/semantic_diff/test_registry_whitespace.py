"""The semantic diff's registry (language → analyzer) and the whitespace fallback."""

from __future__ import annotations

import pytest
from tests.core.semantic_diff.helpers import facts, kinds

from untitled3000.core.review.annotations import DiffFacts
from untitled3000.core.semantic_diff import (
    BASIS_WHITESPACE,
    COSMETIC,
    Options,
    Verdict,
    analyze,
    analyzer_for,
    language_of,
    register,
)
from untitled3000.core.semantic_diff.python import PythonAnalyzer
from untitled3000.core.semantic_diff.whitespace import line_key, same_ignoring_whitespace


def test_languages() -> None:
    assert isinstance(analyzer_for("python"), PythonAnalyzer)
    assert language_of("a/b.py") == "python"
    assert language_of("a/b.tmpl", {"*.tmpl": "python"}) == "python"
    assert language_of("a/b.unknown") == "plain"


def test_line_key() -> None:
    assert line_key("  a  =  1 ", keep_indent=False) == "a = 1"
    assert line_key("  a  =  1 ", keep_indent=True) == "  a = 1"
    assert line_key("    ", keep_indent=True) == ""
    assert line_key('{ "a" : [1, 2] }', keep_indent=False, tight=True) == '{"a":[1,2]}'
    # inside a string, on a line with a comment marker or an open string: kept
    assert line_key('"a , b"', keep_indent=False, tight=True) == '"a , b"'
    assert line_key('"x": 1, // c', keep_indent=False, tight=True) == '"x": 1, // c'
    assert line_key('"a , \\"b , c', keep_indent=False, tight=True) == '"a , \\"b , c'
    assert same_ignoring_whitespace(["a = 1"], ["a  =  1  "], keep_indent=True)
    assert not same_ignoring_whitespace(["a = 1"], ["a=1"], keep_indent=True)
    assert not same_ignoring_whitespace(["a = 1"], ["a = 1", ""], keep_indent=True)


# reviewer cases: whitespace inside a line separates words; never cosmetic
WORD_SPLITS = [
    ("rm -rf /tmp /foo\n", "rm -rf /tmp/foo\n", "clean.sh"),
    ("name: John Smith\n", "name: JohnSmith\n", "people.yaml"),
    ('{"greeting": "hello world"}\n', '{"greeting": "helloworld"}\n', "data.json"),
    ('const s = "hello world";\n', 'const s = "helloworld";\n', "app.js"),
    ("all:\n\techo a b\n", "all:\n\techo ab\n", "Makefile"),
    ("print 'a b'\nx = 1\n", "print 'ab'\nx = 1\n", "legacy.py"),
]


@pytest.mark.parametrize(("old", "new", "path"), WORD_SPLITS, ids=[w[2] for w in WORD_SPLITS])
def test_whitespace_between_words_is_not_cosmetic(old: str, new: str, path: str) -> None:
    assert kinds(old, new, path=path) == [None]


def test_layout_only_is_cosmetic() -> None:
    assert kinds("rm  -rf /tmp   \n", "rm -rf /tmp\n", path="clean.sh") == [COSMETIC]
    assert kinds('{"a": [1, 2]}\n', '{ "a" : [1,2] }\n', path="data.json") == [COSMETIC]
    assert kinds("f(a, b);\n", "f(a,b);\n", path="app.js") == [None]  # not certain: kept
    assert kinds("print 'a  b'\n", "print  'a  b'\n", path="legacy.py") == [COSMETIC]


def test_indentation_free_languages() -> None:
    assert kinds('{\n"a": 1\n}\n', '{\n    "a": 1\n}\n', path="x.json") == [COSMETIC]
    assert kinds("a { color: red }\n", "a {\n color: red }\n", path="x.css") == [None]


def test_indentation_counts_elsewhere() -> None:
    assert kinds("a:\n  b: 1\n", "a:\nb: 1\n", path="x.yaml") == [None]
    assert kinds("all:\n\tcc x\n", "all:\n    cc x\n", path="Makefile") == [None]
    assert kinds("- a\n  - b\n", "- a\n- b\n", path="x.md") == [None]
    assert kinds("key: value  \n", "key: value\n", path="x.yaml") == [COSMETIC]


def test_blank_lines_and_real_changes_are_not_cosmetic() -> None:
    assert kinds("a\nb\n", "a\n\nb\n", path="x.txt") == [None]
    assert kinds("a = 1\n", "a = 2\n", path="x.js") == [None]


def test_added_or_deleted_files() -> None:
    assert kinds(None, "a\n", path="x.txt") == [None]
    assert kinds("a\n", None, path="x.txt") == [None]


def test_register_another_analyzer() -> None:
    class Everything:
        def analyze(
            self, facts: DiffFacts, options: Options, *, cancel: object = None
        ) -> tuple[Verdict, ...]:
            return tuple(Verdict(h.index, COSMETIC, BASIS_WHITESPACE) for h in facts.hunks)

    f = facts("a\n", "b\n", path="x.toml")
    assert analyze(f, Options()) == ()
    handle = register("toml", Everything())  # pyright: ignore[reportArgumentType]
    try:
        assert [v.kind for v in analyze(f, Options())] == [COSMETIC]
    finally:
        handle.dispose()
    assert analyze(f, Options()) == ()
