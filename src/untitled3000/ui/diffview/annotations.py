"""The review assist's channel of one diff tab (no wx): providers → annotations → the page.

:class:`AnnotationChannel` hangs on a :class:`~.controller.DiffController` (the tab attaches
it; tests attach it with a fake registry and the real ``AsyncRuntime``). For every document
the controller is about to show it starts a :class:`Run`: the document's
:class:`~untitled3000.core.review.annotations.DiffFacts` are made off the GUI thread, then
each registered provider (``services.review``) runs on its own (a slow one does not hold
the others back); each result is cleaned off the GUI thread and merged with the others on
it (``core.review.annotations.combine``, cheap).

The page gets the merged annotations

* in the ``init`` (field ``annotations``) when every provider answered before the init
  went out — the controller waits for them like for the syntax colours, at most
  ``controller.STYLE_WAIT``;
* otherwise, and whenever a provider's answer changes later, in an ``annotations``
  message ``{"op": "annotations", "version", "hunks"}`` with the whole merged list of that
  document version (the page drops one for another version, or one that comes before its
  init: when the page loads after the providers answered, the init it gets on ``ready`` is
  made again with the annotations as they are then — :meth:`AnnotationChannel.resend`).

A run ends (its jobs cancelled) when the tab closes, when a newer document replaces it,
or when ``review.enabled`` is off (no run at all). ``registry.changed(pid)`` runs that
provider again for every live run. The page's ``hunkAction`` (an action button on a hunk
header) is routed to the provider that offered it (``on_action``), then that provider runs
again. Protocol: ``docs/dev/review-assist.md``.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from untitled3000.core.diffview import hunk_at_row
from untitled3000.core.review.annotations import (
    MAX_STATUS,
    DiffFacts,
    HunkAnnotation,
    HunkFacts,
    MergedHunk,
    clean,
    clean_text,
    combine,
    facts_of,
    wire,
)
from untitled3000.services.review.providers import (
    AnnotationProvider,
    ProviderRegistry,
    run_action,
    run_provider,
)

if TYPE_CHECKING:
    from untitled3000.ui.diffview.controller import Built, DiffController

log = logging.getLogger(__name__)


class Job(Protocol):
    """A submitted job (``run_async``'s future): ``cancel()`` = no callback runs."""

    def cancel(self) -> Any: ...


#: ``submit(coro, on_done, on_error) -> Job``: run ``coro`` on the async loop, the callbacks
#: on the GUI thread (``core.async_bridge.run_async``)
type Submit = Callable[
    [Coroutine[Any, Any, Any], Callable[[Any], None], Callable[[BaseException], None]],
    Job,
]

FACTS = "(facts)"  # the job key of the facts (not a valid provider id)


@dataclass(eq=False, slots=True)
class Run:
    """The annotations of one document: its facts, each provider's cleaned result, the
    merge. ``version``: the document's version once the page shows it (None before)."""

    built: Built
    ready: Callable[[], None]
    facts: DiffFacts | None = None
    results: dict[str, tuple[MergedHunk, ...]] = field(default_factory=dict)
    jobs: dict[str, tuple[int, Job]] = field(default_factory=dict)
    merged: tuple[MergedHunk, ...] = ()
    counts: tuple[int, int] = (0, 0)  # (reviewed, with a reviewed state) of ``merged``
    by_hunk: dict[int, MergedHunk] = field(default_factory=dict)  # ``merged`` by hunk index
    version: int | None = None
    sent: list[dict[str, Any]] | None = None  # the hunks the page has (None: none yet)
    cancelled: bool = False

    @property
    def complete(self) -> bool:
        """Every provider started for this document has answered (or failed)."""
        return self.facts is not None and not self.jobs

    def cancel(self) -> None:
        self.cancelled = True
        jobs, self.jobs = self.jobs, {}
        for _n, job in jobs.values():
            job.cancel()


class AnnotationChannel:
    def __init__(
        self,
        controller: DiffController,
        registry: ProviderRegistry,
        submit: Submit,
        *,
        enabled: Callable[[], bool],
    ) -> None:
        self.ctl = controller
        self.registry = registry
        self.submit = submit
        self.enabled = enabled
        self.current: Run | None = None  # the run of the shown document
        self.runs: list[Run] = []  # live runs: the shown one and one waiting for its init
        self.actions = 0  # actions routed to providers (tests)
        #: called (GUI thread) when :attr:`counts` changed — the status bar field follows
        self.on_counts: Callable[[], None] | None = None
        #: ``review.mark_file`` opened the folded hunks and waits for a second press
        self.folds_shown = False
        self._seq = itertools.count(1)
        self._busy: set[tuple[str, int, str]] = set()
        self._sub = registry.subscribe(self._on_changed)
        controller.annotations = self
        controller.ops["hunkAction"] = self._on_action

    # -- the controller's side ----------
    def start(self, built: Built, ready: Callable[[], None]) -> Run | None:
        """Annotate the document of ``built`` (about to be shown); ``ready()`` once every
        provider answered while it waits for its init. None: nothing runs (the review assist
        is off, no provider)."""
        if self.ctl.closed or not self.enabled() or not self.registry.providers():
            return None
        run = Run(built, ready)
        self.runs.append(run)
        src = self.ctl.source
        doc, loaded = built.doc, built.loaded
        args: dict[str, Any] = {
            "path": src.path,
            "kind": src.kind,
            "worktree": src.worktree_path(),
            "old_text": loaded.old_text,
            "new_text": loaded.new_text,
            "ignore_whitespace": self.ctl.ignore_whitespace,
            "others": loaded.others,
            "encoding": loaded.encoding,
            "checkpoint": getattr(src, "checkpoint_id", None),
            "agent_range": getattr(src, "agent_range", None),
        }

        later = loaded.others_later

        async def make() -> DiffFacts:
            if later is not None and not args["others"]:
                # the other files of the change (code moved across files): only the
                # annotations need them, so they are read now, not before the diff is shown
                try:
                    args["others"] = await later()
                except Exception:
                    log.debug("review annotations: the other files not read", exc_info=True)
            return await asyncio.to_thread(lambda: facts_of(doc, **args))

        self._job(run, FACTS, make(), lambda facts: self._facts_ready(run, facts))
        return run

    def shown(self, run: Run | None, version: int) -> list[dict[str, Any]]:
        """The init of ``run``'s document goes out as ``version``: it becomes the current
        run (the previous one ends); returns the ``annotations`` field of the init."""
        old = self.current
        self.folds_shown = False
        if old is not None and old is not run:
            self._end(old)
        self.current = run
        if run is None:
            if old is not None:
                self._notify_counts_cleared()
            return []
        run.version = version
        run.sent = wire(run.merged)
        self._notify_counts(run)
        return run.sent

    def resend(self) -> list[dict[str, Any]]:
        """The annotations of the shown document as they are now, for an init sent again
        (the page reloaded); what the page gets counts as sent."""
        run = self.current
        if run is None:
            return []
        run.sent = wire(run.merged)
        return run.sent

    def _notify_counts_cleared(self) -> None:
        if self.on_counts is not None and not self.ctl.closed:
            self.on_counts()

    def drop(self, run: Run | None) -> None:
        """``run``'s document will never be shown (a newer one replaced it)."""
        if run is not None and run is not self.current:
            self._end(run)

    def close(self) -> None:
        for run in list(self.runs):
            self._end(run)
        self.current = None
        self.on_counts = None
        self._sub.dispose()

    # -- the reviewed state of the shown document (``review.*`` commands, status field)
    @property
    def counts(self) -> tuple[int, int] | None:
        """``(reviewed, total)`` hunks of the shown document that have a reviewed state;
        None: nothing shown / no provider gives one."""
        run = self.current
        if run is None or run.counts[1] == 0:
            return None
        return run.counts

    def facts(self) -> DiffFacts | None:
        """The facts of the shown document (None: not annotated yet)."""
        run = self.current
        return run.facts if run is not None and not run.cancelled else None

    def hunk_at_cursor(self) -> HunkFacts | None:
        """The hunk at the diff tab's cursor row (None: outside every hunk)."""
        facts, doc, row = self.facts(), self.ctl.doc, self.ctl.cursor
        if facts is None or doc is None or row is None:
            return None
        index = hunk_at_row(doc, row)
        return facts.hunk(index) if index is not None else None

    def merged_hunk(self, index: int) -> MergedHunk | None:
        run = self.current
        return run.by_hunk.get(index) if run is not None else None

    def collapsed_count(self) -> int:
        """How many hunks of the shown document a provider collapsed (the user may have
        opened some since: the page knows)."""
        run = self.current
        return sum(1 for m in run.merged if m.collapsed is not None) if run is not None else 0

    def open_folds(self) -> None:
        """Ask the page to open every folded hunk (``review.mark_file`` shows them first)."""
        self.ctl.send({"op": "openFolds"})

    def keys(self) -> list[str]:
        """The content keys of the shown document's hunks that have a reviewed state."""
        run = self.current
        if run is None:
            return []
        return [m.key for m in run.merged if m.key is not None and m.reviewed is not None]

    def unreviewed(self) -> list[HunkFacts]:
        """The hunks of the shown document with a reviewed state that is "not reviewed", in
        document order."""
        run, facts = self.current, self.facts()
        if run is None or facts is None:
            return []
        return [h for m in run.merged if m.reviewed is False if (h := facts.hunk(m.hunk))]

    def _notify_counts(self, run: Run) -> None:
        if run is self.current and self.on_counts is not None and not self.ctl.closed:
            self.on_counts()

    # -- jobs ----------
    def _job(
        self,
        run: Run,
        key: str,
        coro: Coroutine[Any, Any, Any],
        done: Callable[[Any], None],
    ) -> None:
        """Run ``coro`` for ``run`` as job ``key`` (replacing one of that key): ``done`` on the
        GUI thread unless the run ended or the job was replaced meanwhile."""
        old = run.jobs.pop(key, None)
        if old is not None:
            old[1].cancel()
        n = next(self._seq)

        def finish(value: Any) -> None:
            job = run.jobs.get(key)
            if run.cancelled or job is None or job[0] != n:
                return
            del run.jobs[key]
            done(value)

        def failed(exc: BaseException) -> None:
            log.warning("review annotations: %s of %s failed: %s", key, self.ctl.source.path, exc)
            finish(None)

        # the job is in ``run.jobs`` before ``submit``: its callbacks may come at once
        run.jobs[key] = (n, _Pending())
        handle = self.submit(coro, finish, failed)
        if key in run.jobs and run.jobs[key][0] == n:
            run.jobs[key] = (n, handle)

    def _facts_ready(self, run: Run, facts: DiffFacts | None) -> None:
        if facts is None:  # could not be made: nothing to annotate
            run.facts = DiffFacts(self.ctl.source.path, self.ctl.source.kind, None, None, None, ())
            self._progress(run)
            return
        run.facts = facts
        for provider in self.registry.providers():
            self._annotate(run, provider)
        self._progress(run)

    def _annotate(self, run: Run, provider: AnnotationProvider) -> None:
        facts = run.facts
        assert facts is not None
        pid = provider.id
        count = len(facts.hunks)

        async def job() -> tuple[MergedHunk, ...] | None:
            anns: tuple[HunkAnnotation, ...] | None = await run_provider(provider, facts)
            if anns is None:  # failed: keep what it said before
                return None
            return clean(pid, anns, count, facts.hunks) if anns else ()

        self._job(run, pid, job(), lambda part: self._provider_done(run, pid, part))

    def _provider_done(self, run: Run, pid: str, part: tuple[MergedHunk, ...] | None) -> None:
        if self.registry.get(pid) is None:
            run.results.pop(pid, None)
        elif part is not None:
            run.results[pid] = part
        # failed (None): a rerun keeps the provider's earlier answer for this document
        self._merge(run)
        self._progress(run)

    def _merge(self, run: Run) -> None:
        order = [p.id for p in self.registry.providers()]
        run.merged = combine(run.results[pid] for pid in order if pid in run.results)
        run.by_hunk = {m.hunk: m for m in run.merged}
        states = [m.reviewed for m in run.merged if m.reviewed is not None]
        counts = (sum(states), len(states))
        if counts != run.counts:
            run.counts = counts
            self._notify_counts(run)

    def _progress(self, run: Run) -> None:
        """A part of ``run`` arrived: the page gets it (shown document) or the controller
        hears that its init can go (every provider answered)."""
        if run.cancelled:
            return
        if run.version is None:
            if run.complete:
                run.ready()
            return
        hunks = wire(run.merged)
        if run is self.current and hunks != run.sent:
            run.sent = hunks
            self.ctl.send({"op": "annotations", "version": run.version, "hunks": hunks})

    def _end(self, run: Run) -> None:
        run.cancel()
        if run in self.runs:
            self.runs.remove(run)

    # -- providers changed ----------
    def _on_changed(self, pid: str | None) -> None:
        """``registry.changed(pid)`` (GUI thread): run ``pid`` (None: every provider) again
        on the live documents; a provider that is gone takes its annotations along."""
        if self.ctl.closed:
            return
        for run in list(self.runs):
            if run.cancelled or run.facts is None:  # facts pending: providers start with them
                continue
            providers = self.registry.providers()
            ids = {p.id for p in providers}
            gone = [k for k in (*run.results, *run.jobs) if k != FACTS and k not in ids]
            for k in gone:
                run.results.pop(k, None)
                job = run.jobs.pop(k, None)
                if job is not None:
                    job[1].cancel()
            for provider in providers:
                if pid is None or provider.id == pid:
                    self._annotate(run, provider)
            if gone:
                self._merge(run)
            self._progress(run)

    # -- page → provider ----------
    def _on_action(self, msg: dict[str, Any]) -> None:
        """``{"op": "hunkAction", "req", "version", "hunk", "provider", "action"}``: only an
        action a provider offered on that hunk of the shown document gets through."""
        req = msg.get("req")
        run = self.current
        hunk, pid, action = msg.get("hunk"), msg.get("provider"), msg.get("action")
        if run is None or run.facts is None or run.cancelled:
            self._fail(req, "The diff is not annotated yet")
            return
        merged = None
        if isinstance(hunk, int) and not isinstance(hunk, bool):
            merged = next((m for m in run.merged if m.hunk == hunk), None)
        if (
            merged is None
            or not isinstance(pid, str)
            or not isinstance(action, str)
            or not merged.offers(pid, action)
        ):
            self._fail(req, "This action is not offered on that hunk")
            return
        provider = self.registry.get(pid)
        facts = run.facts
        hunk_facts = facts.hunk(merged.hunk)
        if provider is None or hunk_facts is None:
            self._fail(req, "This action is not available any more")
            return
        busy = (pid, merged.hunk, action)
        if busy in self._busy:
            self._fail(req, "Still busy with that action")
            return
        self._busy.add(busy)
        self.actions += 1

        def done(message: str | None) -> None:
            self._busy.discard(busy)
            self._result(req, True)
            text = clean_text(message, MAX_STATUS)
            if text:
                self.ctl.host.status(text)
            again = self.registry.get(pid)
            if again is not None and not run.cancelled and run.facts is not None:
                self._annotate(run, again)

        def failed(exc: BaseException) -> None:
            self._busy.discard(busy)
            if not isinstance(exc, ValueError):
                log.warning("review annotations: %s of %s failed: %s", action, pid, exc)
            # the provider's text is untrusted like its annotations
            first = (str(exc).strip() or type(exc).__name__).splitlines()[0]
            self._fail(req, clean_text(first, MAX_STATUS) or "The action failed")

        self.submit(run_action(provider, action, hunk_facts, merged.key, facts), done, failed)

    def _result(self, req: Any, ok: bool, error: str | None = None) -> None:
        self.ctl._result(req, ok, error)  # pyright: ignore[reportPrivateUsage]

    def _fail(self, req: Any, text: str) -> None:
        self.ctl._fail(req, text)  # pyright: ignore[reportPrivateUsage]


class _Pending:
    """A job's handle until ``submit`` returned the real one."""

    def cancel(self) -> None:
        pass
