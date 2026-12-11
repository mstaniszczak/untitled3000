"""Status bar field widths that always leave room for the message field. Pure, no wx.

The message field (status messages: "-- Waiting for second key", errors, plugin notices) is
variable (``-1``) and gets what the fixed fields leave; it is the first field of the built-in
layout, but nothing here depends on its place (:func:`message_index`). With every built-in
and contributed field shown, the fixed fields add up to about the width of a 1280 px window,
so the message field shrank to nothing and messages were invisible. :func:`fit_widths`
shrinks the fixed fields (proportionally, not below ``floor``) until the message field has
``min_message`` pixels; a window too narrow even for that gets the floors.

The native status bar spends space that is not in the widths: a gap / border around every
field and the size grip (about 270 px with 14 fields on Windows 11, less on macOS), and
how it is spread differs per platform (on Windows the last field reaches under the grip,
so the fields' rectangles do not show it). :func:`measure_overhead` reads it from the
message field alone: what the bar was given minus what the message field is drawn with;
:func:`fit_widths` takes it as ``overhead``.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

MIN_MESSAGE = 280  # px kept for the message field while the fixed fields can give way
FIELD_FLOOR = 40  # px a fixed field never shrinks below (collapsed fields stay 0)


def message_index(widths: Sequence[int]) -> int:
    """The index of the message field: the first variable (negative) width; 0 when there
    is none."""
    return next((i for i, w in enumerate(widths) if w < 0), 0)


def fit_widths(
    widths: Sequence[int],
    available: int,
    *,
    overhead: int = 0,
    min_message: int = MIN_MESSAGE,
    floor: int = FIELD_FLOOR,
) -> list[int]:
    """``widths``: the message field (``-1``, anywhere: :func:`message_index`) and fixed
    pixel widths (0 = collapsed).
    ``overhead``: what the bar spends besides the widths (field gaps, size grip).
    Returns widths for ``SetStatusWidths``: unchanged when the message field already has
    ``min_message`` pixels of ``available``, else the fixed fields scaled down."""
    out = list(widths)
    if not out or available <= 0:
        return out
    message = message_index(out)
    fixed = [i for i, w in enumerate(out) if i != message and w > 0]
    total = sum(out[i] for i in fixed)
    budget = available - max(overhead, 0) - min_message
    if total <= budget or not fixed:
        return out
    floors = sum(min(out[i], floor) for i in fixed)
    if budget <= floors:
        for i in fixed:
            out[i] = min(out[i], floor)
        return out
    # shrink only the part above each field's floor, by the same factor
    above = total - floors
    factor = (budget - floors) / above
    for i in fixed:
        base = min(out[i], floor)
        out[i] = base + int((out[i] - base) * factor)
    return out


def measure_overhead(available: int, widths: Sequence[int], message_width: int) -> int:
    """What a laid-out status bar spends besides its fields' widths: ``available`` minus
    the fixed ``widths`` it has (``SetStatusWidths``) minus the message field's drawn width
    (``GetFieldRect(message_index(widths)).width``). Never negative. Exact while the message
    field has room;
    while the fixed fields overflow the bar the message field is clipped, so it comes out
    too small — fit again with a new measurement (:func:`fit_bar` does)."""
    message = message_index(widths)
    fixed = sum(w for i, w in enumerate(widths) if i != message and w > 0)
    return max(0, available - fixed - message_width)


def fit_bar(
    requested: Sequence[int],
    available: int,
    message_width: Callable[[], int],
    apply: Callable[[list[int]], None],
    current: Sequence[int],
) -> list[int]:
    """Fit ``requested`` into a bar ``available`` px wide and ``apply`` the result when it
    differs from ``current`` (what the bar has now; empty: not set yet). ``message_width()``
    reads the message field's drawn width for :func:`measure_overhead`. A measurement taken
    while the fields overflowed is too small, so a changed result is measured and fitted
    once more (two passes converge; the third is a safety net). Returns what the bar has."""
    have = list(current)
    for _ in range(3):
        overhead = measure_overhead(available, have, message_width()) if have else 0
        fitted = fit_widths(requested, available, overhead=overhead)
        if fitted == have:
            break
        apply(fitted)
        have = fitted
    return have
