r"""core.lines: the one splitter for document text (\n, \r\n, \r only)."""

from __future__ import annotations

import pytest

from untitled3000.core.lines import LINE_BREAK_BYTES, content_lines, split_lines

# Characters str.splitlines() breaks on but the editor (Scintilla / LSP) does not.
FOREIGN = "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"


def test_split_lines_editor_rule() -> None:
    assert split_lines("") == [""]
    assert split_lines("a") == ["a"]
    assert split_lines("a\nb") == ["a", "b"]
    assert split_lines("a\r\nb") == ["a", "b"]
    assert split_lines("a\rb") == ["a", "b"]
    assert split_lines("a\n") == ["a", ""]  # n breaks -> n + 1 lines
    assert split_lines("\n\n") == ["", "", ""]
    assert split_lines("a\r\nb\rc\nd\r\n") == ["a", "b", "c", "d", ""]


def test_split_lines_keepends() -> None:
    assert split_lines("", keepends=True) == [""]
    assert split_lines("a\r\nb\rc\n", keepends=True) == ["a\r\n", "b\r", "c\n", ""]
    assert split_lines("a\nb", keepends=True) == ["a\n", "b"]


def test_cr_lf_pair_is_one_break() -> None:
    assert split_lines("a\r\n\r\nb") == ["a", "", "b"]
    assert split_lines("a\n\rb") == ["a", "", "b"]  # LF then CR are two breaks


def test_content_lines_has_no_phantom_line() -> None:
    assert content_lines("") == []
    assert content_lines("a") == ["a"]
    assert content_lines("a\n") == ["a"]
    assert content_lines("a\r\nb\rc\n") == ["a", "b", "c"]
    assert content_lines("\n\n") == ["", ""]
    assert content_lines("a\n\nb") == ["a", "", "b"]


def test_content_lines_keepends() -> None:
    assert content_lines("", keepends=True) == []
    assert content_lines("a\r\nb\rc\nd", keepends=True) == ["a\r\n", "b\r", "c\n", "d"]
    assert content_lines("a\n", keepends=True) == ["a\n"]


@pytest.mark.parametrize("keepends", [False, True])
def test_foreign_separators_stay_inside_a_line(keepends: bool) -> None:
    text = f"a{FOREIGN}b\nc"
    expected = [f"a{FOREIGN}b\n", "c"] if keepends else [f"a{FOREIGN}b", "c"]
    assert split_lines(text, keepends=keepends) == expected
    assert content_lines(text, keepends=keepends) == expected
    assert len(text.splitlines()) > 2  # what the helper protects against


@pytest.mark.parametrize("text", ["", "a", "a\n", "a\r\nb\rc\n\n", f"x{FOREIGN}\r"])
def test_keepends_round_trip(text: str) -> None:
    assert "".join(split_lines(text, keepends=True)) == text
    assert "".join(content_lines(text, keepends=True)) == text


def test_bytes_pattern_matches_the_same_breaks() -> None:
    data = "a\r\nb\rc\nd\u2028e".encode()
    assert [m.group() for m in LINE_BREAK_BYTES.finditer(data)] == [b"\r\n", b"\r", b"\n"]
