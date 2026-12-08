"""The reviewed-state provider (order 10 of ``docs/dev/review-assist.md``): every hunk of a
diff gets its content key, whether the user marked it reviewed, and the action *Mark
reviewed* / *Mark unreviewed*. The marks live in :class:`~.state_store.ReviewService`.

No wx. ``annotate`` / ``on_action`` run on the async loop; the commands call
:func:`set_hunks` (what ``on_action`` calls too) on the GUI thread.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path

from untitled3000.core.gitdiff import FileDiff
from untitled3000.core.review.annotations import DiffFacts, HunkAction, HunkAnnotation, HunkFacts
from untitled3000.services.review.state_store import ReviewService

PROVIDER_ID = "reviewed"
MARK = "mark"
UNMARK = "unmark"
MARK_ACTION = HunkAction(MARK, "Mark reviewed", "Mark this hunk as reviewed")
UNMARK_ACTION = HunkAction(UNMARK, "Mark unreviewed", "Mark this hunk as not reviewed again")


def hunk_keys(service: ReviewService, facts: DiffFacts) -> tuple[str, list[str | None]]:
    """``(project id, one content key per hunk)`` of ``facts``; ``None`` for a hunk that
    changes no line (nothing to review)."""
    project, rel = service.locate(facts.worktree, facts.path)
    keys: list[str | None] = [
        service.key_of(rel, h.removed, h.added) if h.removed or h.added else None
        for h in facts.hunks
    ]
    return project, keys


def set_hunks(
    service: ReviewService, facts: DiffFacts, hunks: Sequence[HunkFacts], value: bool
) -> int:
    """Mark / unmark ``hunks`` of the diff ``facts`` (the state must be loaded): how many
    changed. The one function behind the page's action buttons and the ``review.*``
    commands."""
    _project, rel = service.locate(facts.worktree, facts.path)
    keys = [service.key_of(rel, h.removed, h.added) for h in hunks if h.removed or h.added]
    return set_keys(service, facts, keys, value)


def set_keys(service: ReviewService, facts: DiffFacts, keys: Sequence[str], value: bool) -> int:
    """Mark / unmark hunks of the diff ``facts`` by their content ``keys`` (what the
    provider returned): how many changed. No hashing — cheap on the GUI thread."""
    project, rel = service.locate(facts.worktree, facts.path)
    return service.set_reviewed(project, rel, keys, value)


class ReviewedProvider:
    """``AnnotationProvider`` + ``ActionProvider`` of the reviewed state."""

    def __init__(self, service: ReviewService) -> None:
        self.service = service

    @property
    def id(self) -> str:
        return PROVIDER_ID

    async def annotate(self, facts: DiffFacts) -> Sequence[HunkAnnotation]:
        if not facts.hunks:
            return []
        project, keys = hunk_keys(self.service, facts)
        await self.service.state(project)
        real = [k for k in keys if k is not None]
        marked = dict(zip(real, self.service.marked(project, real), strict=True))
        out: list[HunkAnnotation] = []
        for h, key in zip(facts.hunks, keys, strict=True):
            if key is None:
                continue
            done = marked[key]
            out.append(
                HunkAnnotation(
                    h.index,
                    key=key,
                    reviewed=done,
                    actions=(UNMARK_ACTION if done else MARK_ACTION,),
                )
            )
        return out

    async def on_action(
        self, action: str, hunk: HunkFacts, key: str | None, facts: DiffFacts
    ) -> str | None:
        if action not in (MARK, UNMARK):
            raise ValueError("Unknown action")
        project, _keys = hunk_keys(self.service, facts)
        await self.service.state(project)
        value = action == MARK
        set_hunks(self.service, facts, [hunk], value)
        return "Hunk marked reviewed" if value else "Hunk marked unreviewed"


async def unreviewed_staged(
    service: ReviewService, diffs: Sequence[FileDiff], repo_root: Path
) -> tuple[int, int]:
    """``(unreviewed, total)`` hunks of the staged diff ``diffs`` (``git diff --cached`` of
    the repository at ``repo_root``), for the commit warning. The keys are the ones the diff
    tab gives the same hunks (same ``-U3`` hunks, same texts, same project-relative path);
    hashing runs on a worker thread and a project's state is loaded off the GUI thread."""

    def keys_of() -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for fd in diffs:
            if fd.binary:
                continue
            project, rel = service.locate(repo_root.joinpath(*fd.path.split("/")), fd.path)
            for h in fd.hunks:
                removed = [ln.text for ln in h.lines if ln.kind == "-"]
                added = [ln.text for ln in h.lines if ln.kind == "+"]
                if removed or added:
                    out.setdefault(project, []).append(service.key_of(rel, removed, added))
        return out

    by_project = await asyncio.to_thread(keys_of)
    unreviewed = total = 0
    for project, keys in by_project.items():
        await service.state(project)
        done, count = service.counts(project, keys)
        unreviewed += count - done
        total += count
    return unreviewed, total
