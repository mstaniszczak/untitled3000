"""``apply_replacements`` (LSP edits) on the shared multi-edit helper, with a fake view."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from untitled3000.core.multi_edit import OverlapError
from untitled3000.ui.lsp.edits import apply_replacements


class FakeView:
    def __init__(self, text: str) -> None:
        self.data = text.encode()
        self.target = (0, 0)
        self.groups = 0
        self.batches = 0

    @contextmanager
    def undo_group(self) -> Iterator[None]:
        self.groups += 1
        yield

    @contextmanager
    def batched_text_changes(self) -> Iterator[None]:
        self.batches += 1
        yield

    def SetTargetRange(self, a: int, b: int) -> None:
        self.target = (a, b)

    def ReplaceTarget(self, text: str) -> None:
        a, b = self.target
        self.data = self.data[:a] + text.encode() + self.data[b:]

    def GetTextRangeRaw(self, a: int, b: int) -> bytes:
        return self.data[a:b]


def test_several_replacements_are_one_group_and_one_batch() -> None:
    v = FakeView("abcdef")
    apply_replacements(v, [(4, 5, "E"), (2, 3, "CC"), (0, 1, "A")])  # type: ignore[arg-type]
    assert v.data == b"AbCCdEf"
    assert (v.groups, v.batches) == (1, 1)


def test_insertions_at_one_position_keep_to_replacements_order() -> None:
    # to_replacements hands same-position insertions over reversed: applying them in turn
    # yields the listed order ("1" before "2")
    v = FakeView("ab")
    apply_replacements(v, [(1, 1, "2"), (1, 1, "1")])  # type: ignore[arg-type]
    assert v.data == b"a12b"


def test_a_single_replacement_is_trimmed_to_what_changes() -> None:
    v = FakeView("hello world")
    apply_replacements(v, [(0, 11, "hello there")])  # type: ignore[arg-type]
    assert v.data == b"hello there"


def test_overlap_changes_nothing() -> None:
    v = FakeView("abcdef")
    with pytest.raises(OverlapError):
        apply_replacements(v, [(3, 5, "x"), (0, 4, "y")])  # type: ignore[arg-type]
    assert v.data == b"abcdef"


def test_nothing_to_do() -> None:
    v = FakeView("abc")
    apply_replacements(v, [])  # type: ignore[arg-type]
    assert (v.groups, v.data) == (0, b"abc")
