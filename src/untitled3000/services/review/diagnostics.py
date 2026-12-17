"""The diagnostics provider (order 80; no wx): the errors and warnings on the changed lines
of a diff (``docs/dev/review-assist.md``, "Diagnostics").

The diagnostics live in stores that belong to the GUI thread. The provider never touches
them: ``take(path, checkpoint)`` — made by ``ui/review_diagnostics.py`` — gets an immutable
:class:`~untitled3000.core.review.diagnostics.Snapshot` of the file from the GUI thread
(the dispatcher; an ``await`` here, never a block). The line numbers are only right when the
diff's new side *is* the text the diagnostics were made for: the open tab's buffer (taken
with the snapshot) or, for a file that is not open, what is on disk
(:mod:`untitled3000.services.review.current`); otherwise the provider says nothing.
Nothing here ever opens a file in a language server.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

from untitled3000.core.review.annotations import DiffFacts, HunkAnnotation
from untitled3000.core.review.diagnostics import (
    PROVIDER_ID,
    Snapshot,
    annotations_for,
    findings_of,
)
from untitled3000.services.review.current import new_side_is_file, new_side_is_text

#: where it sits in the merge (``ui/review_assist.py``): after the coverage marks
ORDER = 80

type Take = Callable[[Path, str | None], Awaitable[Snapshot | None]]


class DiagnosticsProvider:
    """The ``diagnostics`` annotation provider. ``take``: the GUI-thread snapshot (None: the
    editor is closing); ``enabled``: ``() -> bool`` over a setting snapshot."""

    def __init__(self, take: Take, enabled: Callable[[], bool] = lambda: True) -> None:
        self.take = take
        self.enabled = enabled

    @property
    def id(self) -> str:
        return PROVIDER_ID

    async def annotate(self, facts: DiffFacts) -> Sequence[HunkAnnotation]:
        if not self.enabled() or not facts.hunks or not facts.complete:
            return []
        path = facts.worktree
        if path is None or not facts.new_text:
            return []
        snap = await self.take(path, facts.checkpoint)
        if snap is None:
            return []
        if not snap.diagnostics and not (snap.wanted and not snap.checked):
            return []  # nothing to show, nothing to say
        if snap.stamp is not None and snap.text is None:
            return []  # open in a tab, but its text was not taken (too big): not sure
        if snap.text is not None:
            text = snap.text
            same = await asyncio.to_thread(new_side_is_text, facts, text)
        else:
            same = await new_side_is_file(facts)
        if not same:
            return []
        return await asyncio.to_thread(self.compute, facts, snap)

    @staticmethod
    def compute(facts: DiffFacts, snap: Snapshot) -> list[HunkAnnotation]:
        """Blocking, any thread but the GUI's."""
        before = None if snap.before is None else findings_of(snap.before)
        return annotations_for(
            facts.hunks,
            findings_of(snap.diagnostics),
            before,
            checked=snap.checked,
            wanted=snap.wanted,
        )
