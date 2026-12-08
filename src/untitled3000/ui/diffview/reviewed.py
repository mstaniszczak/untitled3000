"""The reviewed state of the active diff tab: what the ``review.*`` commands, the context keys
and the status field do (``docs/dev/review-assist.md``, "Reviewed state"). No wx: functions
of a tab-like object (``controller``, ``app``) so tests drive them without a window.

Everything works on what the tab's :class:`~.annotations.AnnotationChannel` already has —
the hunk keys and states the ``reviewed`` provider returned — so a command never hashes
a hunk or scans a diff on the GUI thread; marks are kept in memory at once and saved on the
store's worker thread.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from untitled3000.core.review.annotations import DiffFacts, HunkFacts
from untitled3000.services.review.reviewed import set_keys

if TYPE_CHECKING:
    from untitled3000.ui.diffview.annotations import AnnotationChannel

STATUS_FIELD = "review_state"


class TabLike(Protocol):
    app: Any
    controller: Any  # DiffController


def channel_of(tab: TabLike | None) -> AnnotationChannel | None:
    return None if tab is None else getattr(tab.controller, "annotations", None)


def status_text(tab: TabLike | None) -> str:
    """``"3/12 reviewed"`` for the field; ``""`` (hidden) without a diff tab, with the review
    assist off or when no hunk has a reviewed state."""
    ch = channel_of(tab)
    if ch is None or tab is None or not tab.app.settings.get("review.enabled", True):
        return ""
    counts = ch.counts
    return f"{counts[0]}/{counts[1]} reviewed" if counts else ""


def context_keys(tab: TabLike | None) -> dict[str, bool]:
    """``review_hunk``: the cursor is on a hunk with a reviewed state; ``review_unreviewed``:
    the active diff has hunks not reviewed yet. O(1)."""
    ch = channel_of(tab)
    if ch is None:
        return {"review_hunk": False, "review_unreviewed": False}
    h = ch.hunk_at_cursor()
    m = ch.merged_hunk(h.index) if h is not None else None
    counts = ch.counts
    return {
        "review_hunk": m is not None and m.reviewed is not None,
        "review_unreviewed": counts is not None and counts[0] < counts[1],
    }


def _say(tab: TabLike, text: str) -> None:
    tab.controller.host.status(text)


def _set(tab: TabLike, facts: DiffFacts, keys: list[str], value: bool) -> int:
    try:
        return set_keys(tab.app.review_state, facts, keys, value)
    except ValueError as e:  # the state is not loaded (the diff was not annotated)
        _say(tab, str(e))
        return -1


def mark_hunk(tab: TabLike | None, value: bool) -> None:
    """Mark / unmark the hunk at the cursor (``review.mark_hunk`` / ``review.unmark_hunk``)."""
    ch = channel_of(tab)
    if tab is None or ch is None:
        return
    facts = ch.facts()
    if facts is None:
        _say(tab, "The diff is not annotated yet")
        return
    h = ch.hunk_at_cursor()
    if h is None:
        _say(tab, "No hunk at the cursor")
        return
    m = ch.merged_hunk(h.index)
    if m is None or m.reviewed is None or m.key is None:
        _say(tab, "Nothing to review in this hunk")
        return
    if m.reviewed == value:
        _say(tab, "Hunk is already reviewed" if value else "Hunk is not marked reviewed")
        return
    n = _set(tab, facts, [m.key], value)
    if n > 0:
        _say(tab, ("Hunk marked reviewed" if value else "Hunk marked unreviewed"))
    elif n == 0:
        _say(tab, "Hunk is already reviewed" if value else "Hunk is not marked reviewed")


def mark_file(tab: TabLike | None, value: bool) -> None:
    """Mark every hunk of the diff reviewed (``review.mark_file``) or unmark them all
    (``review.clear_file``)."""
    ch = channel_of(tab)
    if tab is None or ch is None:
        return
    facts = ch.facts()
    if facts is None:
        _say(tab, "The diff is not annotated yet")
        return
    keys = ch.keys()
    if not keys:
        _say(tab, "Nothing to review in this diff")
        return
    folded = ch.collapsed_count() if value else 0
    if folded and not ch.folds_shown:
        # nothing is marked reviewed unseen: show the folded hunks, act on the second press
        ch.folds_shown = True
        ch.open_folds()
        _say(
            tab,
            f"{'A folded hunk' if folded == 1 else f'{folded} folded hunks'} shown: "
            "check them, then press again to mark the file reviewed",
        )
        return
    ch.folds_shown = False
    n = _set(tab, facts, keys, value)
    if n >= 0:
        what = "marked reviewed" if value else "marked unreviewed"
        _say(tab, f"{n} hunk{'s' if n != 1 else ''} {what}")


def goto_unreviewed(tab: TabLike | None, direction: int) -> None:
    """Move the diff's cursor to the next (``direction`` > 0) or previous unreviewed hunk,
    wrapping round (``review.next_unreviewed`` / ``review.prev_unreviewed``)."""
    ch = channel_of(tab)
    if tab is None or ch is None:
        return
    hunks = ch.unreviewed()
    if not hunks:
        _say(tab, "No unreviewed hunks" if ch.counts else "Nothing to review in this diff")
        return
    row = tab.controller.cursor
    target = pick(hunks, row if row is not None else -1, direction)
    wrapped = target is None
    if target is None:
        target = hunks[0] if direction >= 0 else hunks[-1]
    side, line = anchor(target)
    if line is not None:
        tab.controller.reveal(side, line)
    pos = hunks.index(target) + 1
    _say(tab, f"Unreviewed hunk {pos} of {len(hunks)}" + (" (wrapped)" if wrapped else ""))


def pick(hunks: list[HunkFacts], row: int, direction: int) -> HunkFacts | None:
    """The first of ``hunks`` (document order) after ``row`` (``direction`` > 0) or the
    last before it; a hunk that starts at / contains ``row`` is not "after" or "before"."""
    if direction >= 0:
        return next((h for h in hunks if h.first_row > row), None)
    return next((h for h in reversed(hunks) if h.first_row < row), None)


def anchor(h: HunkFacts) -> tuple[str, int | None]:
    """Where the cursor goes for hunk ``h``: its first added line, else its first removed."""
    if h.added_at:
        return "new", h.added_at[0]
    if h.removed_at:
        return "old", h.removed_at[0]
    return "new", None


__all__ = [
    "STATUS_FIELD",
    "anchor",
    "channel_of",
    "context_keys",
    "goto_unreviewed",
    "mark_file",
    "mark_hunk",
    "pick",
    "status_text",
]
