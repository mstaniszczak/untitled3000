"""The Agent changes pane's "by risk" mode (``docs/dev/review-assist.md``, "The Agent changes
pane"): the listed files' hunks under the risk classes instead of one row per file.

The work is :func:`triage`, a coroutine for the ``AsyncRuntime`` (no wx): for every listed
file it reads the checkpoint and current texts like the listing's counts do, makes the
file's :class:`~untitled3000.core.review.annotations.DiffFacts` and asks the **same**
``RiskProvider.risks`` the DIFF tabs' badges come from — so the two never disagree and the
page protocol is not touched. It is bounded (files, bytes, time) and stops when its
generation is replaced. :class:`RiskView` is the GUI-thread part: the mode (setting
``review.default_grouping``, commands ``review.group_by_risk`` / ``review.group_by_file``),
the state it adds to the page's and the click that opens a hunk's diff.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core import agent_review as ar
from untitled3000.core.async_bridge import run_async
from untitled3000.core.diffdoc import from_texts
from untitled3000.core.review.annotations import facts_of
from untitled3000.core.review.triage import BY_FILE, BY_RISK, GROUPINGS, HunkRef, build, refs_of
from untitled3000.ui.agent_changes import work

if TYPE_CHECKING:
    from untitled3000.core.agent_changes import Change
    from untitled3000.services.agent_changes import AgentChanges
    from untitled3000.services.review.risk import RiskProvider
    from untitled3000.ui.agent_changes.review import AgentReview

log = logging.getLogger(__name__)

SETTING = "review.default_grouping"
#: files looked at, and seconds spent, per listing
MAX_FILES = 200
BUDGET_S = 25.0


class Outcome:
    """What :func:`triage` found: the hunks, and how many files it could not look at."""

    def __init__(self) -> None:
        self.refs: list[HunkRef] = []
        self.files = 0
        self.skipped = 0


async def triage(
    store: AgentChanges,
    changes: Sequence[Change],
    root: str,
    fallback: str,
    provider: RiskProvider,
    stop: threading.Event,
    *,
    budget: float = BUDGET_S,
) -> Outcome:
    """The risk of every hunk of ``changes`` (the files of one checkpoint's listing)."""
    out = Outcome()
    deadline = time.monotonic() + budget
    for i, change in enumerate(changes):
        if stop.is_set():
            break
        if i >= MAX_FILES or time.monotonic() > deadline:
            out.skipped += len(changes) - i
            break
        try:
            done = await _one(store, change, root, fallback, provider, stop)
        except Exception:
            log.debug("risk triage: %s skipped", change.path, exc_info=True)
            done = None
        if done is None:
            out.skipped += 1
        else:
            out.refs.extend(done)
            out.files += 1
    return out


async def _one(
    store: AgentChanges,
    change: Change,
    root: str,
    fallback: str,
    provider: RiskProvider,
    stop: threading.Event,
) -> list[HunkRef] | None:
    from untitled3000.services.review.risk import risks_or_none

    before = await store.pre_image_bytes(change)
    if ar.before_missing(change, before, read_failed=work.read_failed(store, change)):
        return None  # nothing to compare against
    now = await work.read(Path(change.path))
    if max(len(before or b""), len(now or b"")) > ar.COUNT_MAX_BYTES:
        return None
    rel = ar.rel_path(change.path, root)

    def run() -> list[HunkRef] | None:
        fmt = ar.text_format(now, before, fallback)
        old = None if before is None else ar.decode(before, fmt)
        new = None if now is None else ar.decode(now, fmt)
        doc = from_texts(old, new)
        facts = facts_of(
            doc, path=rel, kind="agent", worktree=Path(change.path), old_text=old, new_text=new
        )
        risks = risks_or_none(provider, facts, stop)
        return None if risks is None else refs_of(change.path, rel, facts, risks)

    return await asyncio.to_thread(run)


class RiskView:
    """GUI-thread state of the grouping, one per :class:`AgentReview`."""

    def __init__(self, review: AgentReview) -> None:
        self.review = review
        #: the user's choice in this window (None: the setting)
        self.choice: str | None = None
        self.shown: list[HunkRef] = []
        self.wire: dict[str, Any] | None = None
        self.note = ""
        self.busy = False
        self._signature = ""
        self._gen = 0
        self._stop = threading.Event()

    # -- the mode ------------------------------------------------------------------------------
    def mode(self) -> str:
        if self.choice in GROUPINGS:
            return str(self.choice)
        value = self.review.app.settings.get(SETTING, BY_FILE)
        return value if value in GROUPINGS else BY_FILE

    def set_mode(self, mode: str) -> None:
        """``review.group_by_risk`` / ``review.group_by_file`` and the page's switch."""
        if mode not in GROUPINGS:
            return
        self.choice = mode
        if mode == BY_RISK:
            self.refresh()
        else:
            self._cancel()
        self.review.push()

    def _cancel(self) -> None:
        self._gen += 1
        self._stop.set()
        self.busy = False

    # -- the work ------------------------------------------------------------------------------
    def reset(self) -> None:
        """The project or the checkpoint changed: forget the hunks."""
        self._cancel()
        self._signature = ""
        self.shown, self.wire, self.note = [], None, ""

    def refresh(self, *, force: bool = False) -> None:
        """List the hunks of the current listing by risk (nothing in the by-file mode); a
        listing that shows the same files with the same counts as the last one is not
        analysed again."""
        rv = self.review
        if self.mode() != BY_RISK:
            return
        cp = rv.model.checkpoint
        sig = repr(
            (cp.id if cp else None, [(r.path, r.added, r.removed, r.why) for r in rv.model.rows])
        )
        if not force and sig == self._signature and (self.wire is not None or self.busy):
            return
        self._signature = sig
        self._cancel()
        cs, root = rv.changeset, rv.model.root
        if cs is None or root is None or not cs.changes:
            self.shown, self.wire, self.note = [], None, ""
            return
        provider = self._provider()
        if provider is None:
            self.shown, self.wire = [], None
            self.note = "Risk triage is off (setting review.enabled)."
            return
        self._stop = stop = threading.Event()
        gen = self._gen
        self.busy = True
        changes = list(cs.changes)

        def done(out: Outcome) -> None:
            if gen != self._gen or not rv.frame:
                return
            self.busy = False
            self.wire, self.shown = build(out.refs)
            self.note = (
                f"{out.skipped} file{'s' if out.skipped != 1 else ''} not analysed "
                "(binary, too large, content before the change unknown or out of time)."
                if out.skipped
                else ""
            )
            rv.push()

        def failed(exc: BaseException) -> None:
            if gen != self._gen:
                return
            log.warning("agent changes: risk triage failed: %s", exc)
            self.busy = False
            self.note = f"Risk triage failed ({exc})."
            rv.push()

        run_async(
            rv.app.runtime,
            rv.app.dispatcher,
            triage(rv.store, changes, root, rv.fallback(), provider, stop),
            on_done=done,
            on_error=failed,
        )

    def _provider(self) -> RiskProvider | None:
        from untitled3000.services.review.risk import RiskProvider

        app = self.review.app
        if not bool(app.settings.get("review.enabled", True)):
            return None
        got = app.review_providers.get("risk")
        return got if isinstance(got, RiskProvider) else None

    # -- the page ------------------------------------------------------------------------------
    def decorate(self, state: dict[str, Any]) -> None:
        """Add the grouping to the page's state (``push``)."""
        mode = self.mode()
        state["grouping"] = mode
        if mode == BY_RISK:
            state["risk"] = {
                "busy": self.busy,
                "note": self.note,
                "groups": (self.wire or {}).get("groups", []),
            }

    def open(self, index: int) -> None:
        """A click on item ``index``: the file's diff at the hunk."""
        if not 0 <= index < len(self.shown):
            return
        ref = self.shown[index]
        self.review.open_diff(ref.path, reveal_line=ref.start, reveal_side=ref.side)
