"""The semantic diff's registry (language → analyzer) and the whitespace fallback."""

from __future__ import annotations

from collections.abc import Iterator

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


@pytest.fixture(autouse=True)
def cpp_pack() -> Iterator[None]:
    """C / C++ is a language pack (0.10.0): the cases below for ``a.cpp`` register its
    language as the ``cpp`` pack declares it (``diff_ignores_indentation``)."""
    from untitled3000.core.plugin_manifest import parse_manifest
    from untitled3000.core.syntax import REGISTRY

    manifest = parse_manifest({
        "name": "cpp", "version": "0.1.0", "min_editor_version": "0.10.0",
        "contributes": {"languages": [{
            "id": "cpp", "name": "C++", "extensions": ["c", "cpp", "h"],
            "line_comment": "//", "block_comment": ["/*", "*/"],
            "diff_ignores_indentation": True,
        }]},
    })  # fmt: skip
    regs = [REGISTRY.register(d, "cpp", (0, "cpp")) for d in manifest.pack.languages]
    yield
    for r in regs:
        r.dispose()


def test_languages() -> None:
    assert isinstance(analyzer_for("python"), PythonAnalyzer)
    assert language_of("a/b.py") == "python"
    assert language_of("a/b.tmpl", {"*.tmpl": "python"}) == "python"
    assert language_of("a/b.unknown") == "plain"


def test_line_key() -> None:
    assert line_key("  a  =  1 ", keep_indent=False) == "a  =  1"
    assert line_key("  a  =  1 ", keep_indent=True) == "  a  =  1"
    assert line_key("a = 1\r\n", keep_indent=True) == "a = 1"
    assert line_key("    ", keep_indent=True) == ""
    assert line_key('{ "a" : [1, 2] }', keep_indent=False, tight=True) == '{"a":[1,2]}'
    # inside a string, on a line with a comment marker or an open string: kept
    assert line_key('"a , b"', keep_indent=False, tight=True) == '"a , b"'
    assert line_key('"x": 1, // c', keep_indent=False, tight=True) == '"x": 1, // c'
    assert line_key('"a , \\"b , c', keep_indent=False, tight=True) == '"a , \\"b , c'
    assert same_ignoring_whitespace(["a = 1"], ["a = 1  "], keep_indent=True)
    assert not same_ignoring_whitespace(["a = 1"], ["a  =  1"], keep_indent=True)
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
    assert kinds("rm -rf /tmp   \n", "rm -rf /tmp\n", path="clean.sh") == [COSMETIC]
    assert kinds('{"a": [1, 2]}\n', '{ "a" : [1,2] }\n', path="data.json") == [COSMETIC]
    assert kinds("f(a, b);\n", "f(a,b);\n", path="app.js") == [None]  # not certain: kept
    assert kinds("print 'a  b'\n", "print 'a  b'  \n", path="legacy.py") == [COSMETIC]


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


# the fallback never calls a change of inner whitespace cosmetic (review finding)
INNER = [
    ('{"a": "x y"}\n', '{"a": "x  y"}\n', "a.json"),
    ('{"a": "x y"}\n', '{"a": "x\ty"}\n', "a.json"),
    ("x = `a\n  b`;\n", "x = `a\n      b`;\n", "a.js"),
    ("x = 'a b';\n", "x = 'a   b';\n", "a.js"),
    ("x = /a b/;\n", "x = /a  b/;\n", "a.js"),
    ("select * from t where n = 'a b';\n", "select * from t where n = 'a  b';\n", "a.sql"),
    ('k: "a b"\n', 'k: "a  b"\n', "a.yaml"),
    ('echo "a b"\n', 'echo "a  b"\n', "a.sh"),
    ("x = 'a b'\nprint 'x'\n", "x = 'a   b'\nprint 'x'\n", "a.py"),
    ("a::after{content:'a b'}\n", "a::after{content:'a  b'}\n", "a.css"),
    ('puts("a b");\n', 'puts("a  b");\n', "a.cpp"),
    ('k = "a b"\n', 'k = "a  b"\n', "a.toml"),
    # a line continuation: the space after the backslash changes the line
    ("echo a \\\nb\n", "echo a \\ \nb\n", "a.sh"),
    ("#define X 1 \\\n  + 2\n", "#define X 1 \\  \n  + 2\n", "a.cpp"),
    # Markdown: two trailing spaces are a hard break
    ("line one  \nline two\n", "line one\nline two\n", "a.md"),
    # multi-line literals: the leading whitespace is data
    ('s = "a\\\n  b";\n', 's = "a\\\n      b";\n', "a.js"),
    ('puts(R"(a\n  b)");\n', 'puts(R"(a\n     b)");\n', "a.cpp"),
    ("select 'a\n  b';\n", "select 'a\n     b';\n", "a.sql"),
    # indentation that means something: kept
    ("a:\n  b: 1\n", "a:\n    b: 1\n", "a.yaml"),
    ("def f():\n  return 1\nx = (\n", "def f():\n    return 1\nx = (\n", "a.py"),
    # trailing whitespace that may be data
    ("k: |\n  a\n", "k: |\n  a  \n", "a.yaml"),
    ("cat <<EOF\na\nEOF\n", "cat <<EOF\na  \nEOF\n", "a.sh"),
    ("x = '''a\nb'''\nprint 1\n", "x = '''a  \nb'''\nprint 1\n", "a.py"),
]


@pytest.mark.parametrize(
    ("old", "new", "path"), INNER, ids=[f"{i}-{w[2]}" for i, w in enumerate(INNER)]
)
def test_unsafe_whitespace_changes_are_not_cosmetic(old: str, new: str, path: str) -> None:
    assert kinds(old, new, path=path) == [None]


STILL_COSMETIC = [
    ('{\n"a": "x  y"\n}\n', '{\n    "a": "x  y"\n}\n', "a.json"),
    ('{"a":1}\n', '{"a" : 1}\n', "a.json"),
    ("f();\nif (a) {\n g();\n}\n", "f();\nif (a) {\n        g();\n}\n", "a.js"),
    ("int f() {\nreturn 1;\n}\n", "int f() {\n    return 1;\n}\n", "a.cpp"),
    ("a { color: red }\n", "    a { color: red }  \n", "a.css"),
    ("x = 1;\n", "x = 1;   \n", "a.js"),
    ("x = 1;\n", "x = 1;\t\n", "a.js"),
    ("a b\nc\n", "a b\r\nc\r\n", "a.txt"),
    ("a = 1;\nb = 2;\n", "a = 1;\r\nb = 2;\r\n", "a.js"),
    ("echo a\\\nb\n", "echo a\\\r\nb\n", "a.sh"),
    ("a  \nb\n", "a  \r\nb\n", "a.md"),
    ("k: v\n", "k: v   \n", "a.yaml"),
]


@pytest.mark.parametrize(
    ("old", "new", "path"),
    STILL_COSMETIC,
    ids=[f"{i}-{w[2]}" for i, w in enumerate(STILL_COSMETIC)],
)
def test_layout_changes_stay_cosmetic(old: str, new: str, path: str) -> None:
    assert kinds(old, new, path=path) == [COSMETIC]


@pytest.mark.parametrize("path", ["a.js", "a.json", "a.yaml", "a.md", "a.sh", "a.py"])
def test_hostile_lines_stay_fast(path: str) -> None:
    import time

    line = '"' * 50_000 + "\\" * 50_000 + " " * 50_000
    f = facts("x\n", line + "\n", path=path)
    t0 = time.perf_counter()
    analyze(f, Options())
    assert time.perf_counter() - t0 < 0.5
