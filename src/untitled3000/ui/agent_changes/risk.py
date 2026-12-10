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
from untitled3000.core.history_policy import looks_binary
from untitled3000.core.review.annotations import facts_of
from untitled3000.core.review.triage import BY_FILE, BY_RISK, GROUPINGS, HunkRef, build, refs_of
from untitled3000.ui.agent_changes import work
from untitled3000.ui.agent_changes.flight import SingleFlight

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
    parallel: int | None = None,
) -> Outcome:
    """The risk of every hunk of ``changes`` (the files of one checkpoint's listing): at
    most ``parallel`` files at a time, their bytes prefetched in chunks; the hunks come in
    the files' order."""
    out = Outcome()
    deadline = time.monotonic() + budget
    take = changes[:MAX_FILES]
    out.skipped += len(changes) - len(take)
    #: per file: the hunks, None = could not be looked at; missing = out of time
    found: dict[int, list[HunkRef] | None] = {}
    sem = asyncio.Semaphore(max(1, work.PARALLEL if parallel is None else parallel))

    async def one(i: int) -> None:
        async with sem:
            if stop.is_set() or time.monotonic() > deadline:
                return
            try:
                found[i] = await _one(store, take[i], root, fallback, provider, stop)
            except Exception:
                log.debug("risk triage: %s skipped", take[i].path, exc_info=True)
                found[i] = None

    for k in range(0, len(take), work.PREFETCH_CHUNK):
        if stop.is_set() or time.monotonic() > deadline:
            break
        chunk = range(k, min(k + work.PREFETCH_CHUNK, len(take)))
        await work.prefetch(store, [take[i] for i in chunk])
        await asyncio.gather(*(one(i) for i in chunk))
    if stop.is_set():
        return out
    for i in range(len(take)):
        done = found.get(i)  # no entry: not reached before the budget ran out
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
    now = await work.end_bytes(store, change)  # a turn: the end the checkpoint recorded
    if now is None and change.target is not None and change.target.exists is not False:
        return None  # the end of a turn is recorded but cannot be read now
    if max(len(before or b""), len(now or b"")) > ar.COUNT_MAX_BYTES:
        return None
    if looks_binary(before or b"") or looks_binary(now or b""):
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


def signature(
    changes: Sequence[Change],
    cp_id: str,
    root: str,
    provider: RiskProvider,
    until_id: str = "",
) -> str:
    """What the by-risk list depends on, cheaply (stats, no reads of the files): the
    checkpoint, each file's recorded and current state, the project's rules and dependency
    files. Runs off the GUI thread."""
    import hashlib

    h = hashlib.blake2b(digest_size=16)
    h.update(repr((cp_id, until_id, provider.context.stamp(Path(root)))).encode())
    h.update(repr(provider.default_critical).encode())
    for c in changes:
        stamp: tuple[int, int] | None = None
        if c.target is None:  # up to now: the file on disk; a turn's end is recorded
            try:
                st = Path(c.path).stat()
                stamp = (st.st_mtime_ns, st.st_size)
            except OSError:
                stamp = None
        end = (c.target_checkpoint_id, c.target.digest if c.target is not None else None)
        h.update(repr((c.path, c.kind, c.checkpoint_id, c.current_digest, end, stamp)).encode())
    return h.hexdigest()


class _Job:
    """A running triage as the flight sees it: cancelling also stops its thread work."""

    def __init__(self, future: Any, stop: threading.Event) -> None:
        self.future, self.stop = future, stop

    def cancel(self) -> None:
        self.stop.set()
        self.future.cancel()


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
        #: the (since, until) checkpoint ids the list on screen was made for
        self._range: tuple[str, str] = ("", "")
        #: counts the lists shown: a click names the one it was made on
        self.list_gen = 0
        #: the one triage job (``flight.py``)
        self._flight = SingleFlight()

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
        """Stop the running triage: its coroutine is cancelled and its thread work told to stop."""
        self._flight.cancel()
        self.busy = False

    # -- the work ------------------------------------------------------------------------------
    def reset(self) -> None:
        """The project or the checkpoint changed: forget the hunks."""
        self._cancel()
        self._signature = ""
        self.list_gen += 1
        self.shown, self.wire, self.note = [], None, ""

    def refresh(self) -> None:
        """List the hunks of the current listing by risk (nothing in the by-file mode). The
        answer is kept while nothing it depends on changed: the files' content (their
        digests and stamps), the checkpoint, the project's rules and dependency files and
        ``review.enabled``."""
        rv = self.review
        if self.mode() != BY_RISK:
            return
        cs, root = rv.changeset, rv.model.root
        if cs is None or root is None or not cs.changes:
            self._cancel()
            self.shown, self.wire, self.note = [], None, ""
            self._signature = ""
            self.list_gen += 1
            return
        provider = self._provider()
        if provider is None:
            self._cancel()
            self.shown, self.wire = [], None
            self._signature = ""
            self.list_gen += 1
            self.note = "Risk triage is off (setting review.enabled)."
            return
        changes = list(cs.changes)
        cp, until = rv.listed_range()
        until_id = until.id if until is not None else ""
        range_ids = (cp.id if cp is not None else "", until_id)
        # one triage at a time: the same question (the listing changed meanwhile) runs once
        # more when this one ended, another range cancels it
        key = (root, range_ids)
        self._flight.ask(
            key,
            lambda token: self._launch(token, key, changes, provider),
        )

    def _launch(
        self, token: int, key: tuple[str, tuple[str, str]], changes: list[Change], provider: Any
    ) -> _Job:
        rv = self.review
        root, range_ids = key
        until_id = range_ids[1]
        stop = threading.Event()
        self.busy = self.wire is None  # a list on screen stays until the new one is there
        previous = self._signature if self.wire is not None else None
        fallback = rv.fallback()

        async def job() -> tuple[str, Outcome | None]:
            sig = await asyncio.to_thread(
                signature, changes, range_ids[0], root, provider, until_id
            )
            if sig == previous:
                return sig, None
            return sig, await triage(rv.store, changes, root, fallback, provider, stop)

        def done(result: tuple[str, Outcome | None]) -> None:
            live, again = self._flight.finish(token)
            if not live or not rv.frame:
                return
            self.busy = False
            now = rv.listed_range()
            if (now[0].id if now[0] else "", now[1].id if now[1] else "") != range_ids:
                self.refresh()  # the list moved to another range meanwhile
                return
            sig, out = result
            if out is not None:
                self._signature = sig
                self._range = range_ids
                self.wire, self.shown = build(out.refs)
                self.list_gen += 1
                self.note = (
                    f"{out.skipped} file{'s' if out.skipped != 1 else ''} not analysed "
                    "(binary, too large, content before the change unknown or out of time)."
                    if out.skipped
                    else ""
                )
            rv.push()
            if again:
                self.refresh()

        def failed(exc: BaseException) -> None:
            live, again = self._flight.finish(token)
            if not live:
                return
            log.warning("agent changes: risk triage failed: %s", exc)
            self.busy = False
            self.note = f"Risk triage failed ({exc})."
            rv.push()
            if again:
                self.refresh()

        fut = run_async(rv.app.runtime, rv.app.dispatcher, job(), on_done=done, on_error=failed)
        return _Job(fut, stop)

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
                "gen": self.list_gen,
                "note": self.note,
                "groups": (self.wire or {}).get("groups", []),
            }

    def open(self, index: int, gen: int = -1) -> None:
        """A click on item ``index`` of list ``gen``: the file's diff at the hunk. A click on
        a list that was replaced meanwhile is ignored (it would open another hunk)."""
        cp, until = self.review.listed_range()
        now = (cp.id if cp is not None else "", until.id if until is not None else "")
        if gen != self.list_gen or now != self._range or not 0 <= index < len(self.shown):
            if self.review.frame:
                self.review.frame.set_status_message("The list changed - click the hunk again")
            return
        ref = self.shown[index]
        self.review.open_diff(ref.path, reveal_line=ref.start, reveal_side=ref.side)
