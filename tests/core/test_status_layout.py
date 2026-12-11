"""core/status_layout.py: room for the status message field."""

from __future__ import annotations

import pytest

from untitled3000.core.status_layout import (
    FIELD_FLOOR,
    MIN_MESSAGE,
    fit_bar,
    fit_widths,
    measure_overhead,
    message_index,
)

# the built-in fields of MainFrame + MicroPython (170) + the review inbox (110)
CROWDED = [-1, 120, 120, 100, 120, 50, 100, 230, 160, 170, 0, 0, 0, 110]


def test_enough_room_keeps_the_widths() -> None:
    assert fit_widths(CROWDED, 2000) == CROWDED


def test_crowded_bar_leaves_room_for_messages() -> None:
    out = fit_widths(CROWDED, 1270, min_message=280)
    assert out[0] == -1
    assert 1270 - sum(out[1:]) >= 280
    assert out[10:13] == [0, 0, 0]  # collapsed fields stay collapsed
    # proportional: the wide git field is still wider than the EOL field
    assert out[8] > out[5] >= 40


def test_too_narrow_gets_the_floors() -> None:
    out = fit_widths(CROWDED, 500, min_message=280, floor=40)
    assert out[1:] == [40, 40, 40, 40, 40, 40, 40, 40, 40, 0, 0, 0, 40]


def test_small_fields_below_the_floor_are_untouched() -> None:
    assert fit_widths([-1, 30, 300], 400, min_message=200, floor=40) == [-1, 30, 170]


def test_edge_cases() -> None:
    assert fit_widths([], 800) == []
    assert fit_widths([-1], 800) == [-1]
    assert fit_widths(CROWDED, 0) == CROWDED  # not laid out yet


def test_the_message_field_may_stand_anywhere() -> None:
    """Another field first (a branch name in front of the messages): the message field is
    the variable one, wherever it is — the fixed fields in front of it are fitted like the
    others, and the overhead is measured from its width."""
    widths = [160, -1, 120, 120, 100]
    assert message_index(widths) == 1 and message_index([-1, 50]) == 0
    assert message_index([50, 60]) == 0 and message_index([]) == 0
    assert fit_widths(widths, 2000) == widths  # room: unchanged
    out = fit_widths(widths, 600)
    assert out[1] == -1 and out[0] < 160 and all(w >= FIELD_FLOOR for w in (out[0], *out[2:]))
    assert sum(w for w in out if w > 0) <= 600 - MIN_MESSAGE
    # the same fields with the message first: the same fixed widths, only moved
    first = fit_widths([-1, 160, 120, 120, 100], 600)
    assert [out[0], *out[2:]] == first[1:]
    # the message field drawn 1000 px wide in a 1560 px bar: only the gaps are overhead
    assert measure_overhead(1560, widths, 1000) == 1560 - 500 - 1000
    assert measure_overhead(1560, [-1, 160, 120, 120, 100], 1000) == 60


def test_fit_bar_with_the_message_field_second() -> None:
    """The report: a wide window, the branch field moved in front of the message field —
    every fixed field was squeezed to the floor, because the first field's width (the
    branch) was read as the message field's."""
    requested = [160, -1, 120, 120, 100, 120, 50, 100, 230]
    gap, available = 6, 1560
    have: list[int] = []

    def message_width() -> int:  # what the native bar draws for field 1
        fixed = sum(w for i, w in enumerate(have) if i != 1 and w > 0)
        return max(0, available - fixed - gap * len(have))

    def apply(widths: list[int]) -> None:
        have[:] = widths

    assert fit_bar(requested, available, message_width, apply, []) == requested
    assert fit_bar(requested, available, message_width, apply, list(have)) == requested


def test_overhead_is_taken_off_the_available_width() -> None:
    out = fit_widths(CROWDED, 1270, overhead=150, min_message=280)
    assert 1270 - 150 - sum(out[1:]) >= 280


def test_measure_overhead() -> None:
    # given 1000 px, fixed fields of 300 + 200 (a collapsed one is 0), message drawn 340 px
    assert measure_overhead(1000, [-1, 300, 0, 200], 340) == 160
    assert measure_overhead(1000, [-1, 300, 800], 0) == 0  # overflowing: never negative


class FakeBar:
    """A native status bar as wx lays it out: the fixed fields get their widths, the message
    field what is left after them, a gap per field and the size grip (never less than 0).
    Where that overhead goes is the bar's business (on Windows the last field reaches under
    the grip): only the message field's drawn width shows it."""

    def __init__(self, client: int, gap: int, grip: int, widths: list[int]) -> None:
        self.client, self.gap, self.grip = client, gap, grip
        self.widths = list(widths)
        self.applied = 0

    def message_width(self) -> int:
        fixed = sum(max(w, 0) for w in self.widths[1:])
        return max(0, self.client - self.grip - self.gap * len(self.widths) - fixed)

    def apply(self, widths: list[int]) -> None:
        self.widths = list(widths)
        self.applied += 1


@pytest.mark.parametrize(
    ("gap", "grip"),
    # Windows 11 (about 160 and 280 px of overhead with 14 fields); macOS: 4 px per field
    [(10, 20), (18, 24), (4, 0)],
)
@pytest.mark.parametrize("current", [CROWDED, []])  # overflowing already / not set yet
def test_fit_bar_leaves_the_message_field_its_room(gap: int, grip: int, current: list[int]) -> None:
    bar = FakeBar(1270, gap, grip, CROWDED)  # starts overflowing: the old behaviour
    have = fit_bar(CROWDED, bar.client, bar.message_width, bar.apply, current)
    assert have == bar.widths
    assert bar.message_width() >= MIN_MESSAGE  # the drawn width
    assert bar.applied <= 3
    # the next size event changes nothing
    applied = bar.applied
    assert fit_bar(CROWDED, bar.client, bar.message_width, bar.apply, have) == have
    assert bar.applied == applied


def test_fit_bar_too_narrow_settles_on_the_floors() -> None:
    bar = FakeBar(600, 10, 20, CROWDED)
    have = fit_bar(CROWDED, bar.client, bar.message_width, bar.apply, CROWDED)
    assert have[1:] == [40, 40, 40, 40, 40, 40, 40, 40, 40, 0, 0, 0, 40]
    assert fit_bar(CROWDED, bar.client, bar.message_width, bar.apply, have) == have


def test_fit_bar_wide_window_keeps_the_widths() -> None:
    bar = FakeBar(2400, 10, 20, CROWDED)
    assert fit_bar(CROWDED, bar.client, bar.message_width, bar.apply, CROWDED) == CROWDED
    assert bar.applied == 0
