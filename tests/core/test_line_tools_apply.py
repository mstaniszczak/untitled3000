"""``line_tools`` commands through ``View.apply_edits``, with a fake view in characters."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence

from untitled3000 import api
from untitled3000.core.multi_edit import plan_edits
from untitled3000.plugins.line_tools import commands
from untitled3000.plugins.line_tools.lines import reverse_lines, sort_lines, unique_lines


class FakeView:
    """The bits of ``api.View`` ``_apply`` uses (ASCII text, so characters = bytes for the
    multi-edit plan)."""

    def __init__(self, text: str, sels: list[tuple[int, int]]) -> None:
        self.text = text
        self.sels = sels
        self.calls = 0

    def selections(self) -> list[api.Region]:
        return [api.Region(a, b) for a, b in self.sels]

    def _lines(self) -> list[tuple[int, int]]:
        out, pos = [], 0
        for line in self.text.split("\n"):
            out.append((pos, pos + len(line.rstrip("\r"))))
            pos += len(line) + 1
        return out

    def line_count(self) -> int:
        return len(self._lines())

    def line_of(self, pos: int) -> int:
        lines = self._lines()
        return max(i for i, (begin, _) in enumerate(lines) if begin <= pos)

    def line_region(self, line: int) -> api.Region:
        return api.Region(*self._lines()[line])

    def substr(self, region: api.Region) -> str:
        return self.text[region.begin : region.end]

    def apply_edits(
        self,
        edits: Iterable[tuple[int, int, str]],
        *,
        selections: Sequence[api.Region | tuple[int, int]] | None = None,
    ) -> None:
        self.calls += 1
        edits = list(edits)
        plan = plan_edits(
            [(a, b, t) for a, b, t in edits],
            [] if selections is not None else self.sels,
        )
        chars = list(self.text)
        for a, b, t in plan.steps:
            chars[a:b] = list(t)
        self.text = "".join(chars)
        if selections is not None:
            self.sels = [(r.a, r.b) if isinstance(r, api.Region) else r for r in selections]
        else:
            self.sels = list(plan.selections)


def run(text: str, sels: list[tuple[int, int]], fn: Callable[[list[str]], list[str]]) -> FakeView:
    v = FakeView(text, sels)
    commands._apply(v, fn)  # type: ignore[arg-type]
    return v


def test_one_caret_sorts_the_whole_file_in_one_call() -> None:
    v = run("c\nb\na", [(0, 0)], sort_lines)
    assert v.text == "a\nb\nc"
    assert v.calls == 1


def test_one_caret_goes_to_the_start_of_the_file_as_before() -> None:
    # the old ``view.replace`` of the whole file left Scintilla's caret at the start
    v = run("c\nb\na", [(2, 2)], sort_lines)
    assert v.sels == [(0, 0)]


def test_one_caret_stays_when_nothing_changes() -> None:
    v = run("a\nb\nc", [(2, 2)], sort_lines)
    assert v.text == "a\nb\nc"
    assert v.sels == [(2, 2)]
    assert v.calls == 0


def test_a_selection_keeps_its_processed_lines_selected() -> None:
    v = run("c\nb\na\nz\ny", [(4, 9)], lambda ls: sort_lines(ls, reverse=True))
    assert v.text == "c\nb\nz\ny\na"
    assert v.sels == [(4, 9)]


def test_several_blocks_shift_each_other() -> None:
    text = "b\na\nx\nd\nc\nq"
    # block 1: lines 0-1; block 2: lines 3-4
    v = run(text, [(0, 3), (6, 9)], sort_lines)
    assert v.text == "a\nb\nx\nc\nd\nq"
    assert v.sels == [(0, 3), (6, 9)]


def test_blocks_that_change_their_length() -> None:
    v = run("a\na\nb\nx\ny\ny", [(0, 5), (8, 11)], unique_lines)
    assert v.text == "a\nb\nx\ny"
    assert v.sels == [(0, 3), (6, 7)]


def test_nothing_changes_still_keeps_the_selection() -> None:
    v = run("a\nb", [(0, 3)], lambda ls: ls)
    assert v.text == "a\nb" and v.sels == [(0, 3)]


def test_crlf_blocks_keep_their_line_ending() -> None:
    eol = "\r\n"
    text = eol.join(["c", "b", "a"])
    v = run(text, [(0, len(text))], reverse_lines)
    assert v.text == eol.join(["a", "b", "c"])
