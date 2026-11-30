"""core/minimal_edit.py — the smallest edits between two texts (vectors: tests/vectors/
minimal_edit/*). These tests add the properties: the edits always rebuild the new text,
are ascending and non-overlapping, never split a CRLF, and the UTF-8 offsets match."""

from __future__ import annotations

import itertools
import random

import pytest

from untitled3000.core.minimal_edit import (
    Edit,
    apply_edits,
    line_ending_of,
    match_line_endings,
    minimal_edits,
    split_lines_keepends,
    to_utf8,
)

LS = chr(0x2028)  # LINE SEPARATOR: not a line break for Scintilla
ALPHABET = ["a", "b", " ", "\n", "\r\n", "\r", "ż", "😀", "x = 1\n", "import os\n"]


def _random_text(rng: random.Random, n: int) -> str:
    return "".join(rng.choice(ALPHABET) for _ in range(n))


def _mutate(rng: random.Random, text: str) -> str:
    chars = list(text)
    for _ in range(rng.randint(0, 6)):
        op = rng.randint(0, 2)
        pos = rng.randint(0, len(chars))
        if op == 0:
            chars[pos:pos] = list(rng.choice(ALPHABET))
        elif op == 1 and chars:
            del chars[pos : pos + rng.randint(1, 4)]
        elif chars:
            chars[min(pos, len(chars) - 1)] = rng.choice("abc\n")
    return "".join(chars)


def _no_crlf_split(old: str, edits: list[Edit]) -> bool:
    for e in edits:
        for p in (e.start, e.end):
            if 0 < p < len(old) and old[p - 1] == "\r" and old[p] == "\n":
                return False
    return True


@pytest.mark.parametrize("seed", range(300))
def test_random_edits_rebuild_the_new_text(seed: int) -> None:
    rng = random.Random(seed)
    old = _random_text(rng, rng.randint(0, 30))
    new = _mutate(rng, old) if seed % 3 else _random_text(rng, rng.randint(0, 30))
    edits = minimal_edits(old, new)
    assert apply_edits(old, edits) == new
    assert all(a.end <= b.start for a, b in itertools.pairwise(edits))
    assert _no_crlf_split(old, edits)
    old_b = old.encode("utf-8")
    for e, (sb, eb, text) in zip(edits, to_utf8(old, edits), strict=True):
        assert old_b[sb:eb].decode("utf-8") == old[e.start : e.end]
        assert text == e.text


def test_edits_stay_small_in_a_big_file() -> None:
    lines = [f"line {i} = {i}\n" for i in range(5000)]
    old = "".join(lines)
    lines[2500] = "line 2500 =  2500\n"
    edits = minimal_edits(old, "".join(lines))
    assert len(edits) == 1 and edits[0].end - edits[0].start <= 2


def test_split_lines_keepends_like_scintilla() -> None:
    assert split_lines_keepends("a\r\nb\rc\nd") == ["a\r\n", "b\r", "c\n", "d"]
    assert split_lines_keepends("") == []
    assert split_lines_keepends(f"x{LS}y\n") == [f"x{LS}y\n"]


def test_line_ending_of() -> None:
    assert line_ending_of("a\r\nb\r\n") == "\r\n"
    assert line_ending_of("a\nb") == "\n"
    assert line_ending_of("a\rb") == "\r"
    assert line_ending_of("a\r\nb\n") is None
    assert line_ending_of("abc") is None


def test_match_line_endings_then_no_edits_for_eol_only_output() -> None:
    original = "a = 1\nb = 2\n"
    tool_output = "a = 1\r\nb = 2\r\n"  # e.g. black echoing in text mode on Windows
    assert minimal_edits(original, match_line_endings(original, tool_output)) == []


def test_bad_edits_are_refused() -> None:
    with pytest.raises(ValueError):
        apply_edits("abc", [Edit(2, 3, ""), Edit(0, 1, "")])
    with pytest.raises(ValueError):
        to_utf8("abc", [Edit(2, 1, "")])
