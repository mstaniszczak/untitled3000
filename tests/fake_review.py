"""A test-only review assist annotation provider (``services.review``): whatever a test needs
to see on the hunks of a diff tab — badges, a collapsed hunk, notes (hostile text too), the
reviewed state and an action — plus a gate to hold its answer back and a log of its calls.

Not in the package (guard: ``tests/test_no_test_doubles.py``)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Sequence

from untitled3000.core.review.annotations import (
    Badge,
    DiffFacts,
    HunkAction,
    HunkAnnotation,
    HunkFacts,
    Note,
)

HOSTILE = '<img src=x onerror="alert(1)"> & </div><script>alert(2)</script> \u202eevil'


class FakeProvider:
    """``annotate`` returns ``make(facts)`` (default: :func:`demo_annotations`). ``gate``
    (a ``threading.Event``) holds the answer until it is set; ``fail`` raises instead.
    ``on_action`` records ``(action, hunk index, key)`` and flips the hunk's reviewed state
    (``reviewed``), like the reviewed-state stream will."""

    def __init__(
        self,
        pid: str = "fake",
        make: Callable[[DiffFacts], Sequence[HunkAnnotation]] | None = None,
        *,
        gate: threading.Event | None = None,
        fail: bool = False,
    ) -> None:
        self._id = pid
        self.make = make or demo_annotations
        self.gate = gate
        self.fail = fail
        self.calls: list[DiffFacts] = []
        self.cancelled = 0
        self.actions: list[tuple[str, int, str | None]] = []
        self.reviewed: set[int] = set()
        self.action_error: str | None = None

    @property
    def id(self) -> str:
        return self._id

    async def annotate(self, facts: DiffFacts) -> Sequence[HunkAnnotation]:
        self.calls.append(facts)
        try:
            if self.gate is not None:
                while not self.gate.is_set():
                    await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if self.fail:
            raise RuntimeError("the fake provider fails")
        anns = list(self.make(facts))
        return [
            HunkAnnotation(
                a.hunk,
                a.key,
                a.badges,
                a.collapsed,
                a.notes,
                (a.hunk in self.reviewed) if a.reviewed is not None else None,
                a.actions,
            )
            for a in anns
        ]

    async def on_action(
        self, action: str, hunk: HunkFacts, key: str | None, facts: DiffFacts
    ) -> str | None:
        self.actions.append((action, hunk.index, key))
        if self.action_error:
            raise ValueError(self.action_error)
        if action == "mark":
            self.reviewed ^= {hunk.index}
            return f"Hunk {hunk.index + 1} marked"
        return None


def demo_annotations(facts: DiffFacts) -> list[HunkAnnotation]:
    """Hunk 0: a badge, a reviewed state with a *Mark* action and a note; hunk 1 (if any):
    collapsed with hostile text in its badge, summary and note."""
    out: list[HunkAnnotation] = []
    if facts.hunks:
        out.append(
            HunkAnnotation(
                0,
                key="k0",
                badges=(Badge("logic", "logic", "a change of behaviour"),),
                notes=(Note("Check the loop bound.\nIt was 10."),),
                reviewed=False,
                actions=(HunkAction("mark", "Mark reviewed", "Mark this hunk reviewed"),),
            )
        )
    if len(facts.hunks) > 1:
        h = facts.hunks[1]
        out.append(
            HunkAnnotation(
                1,
                badges=(Badge("cosmetic", HOSTILE, HOSTILE),),
                collapsed=f"cosmetic: {len(h.removed) + len(h.added)} lines {HOSTILE}",
                notes=(Note(HOSTILE, outdated=True),),
            )
        )
    return out
