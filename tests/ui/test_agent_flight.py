# pyright: reportArgumentType=false
"""The Agent changes list's background work (no wx): rows at once and counts later, one
listing at a time, cancelling on another question, the count cache and the bounded
parallelism. The store is a fake whose calls are held and released by the test (events in the
runtime's loop, no sleeps as synchronisation); the controller is the real ``AgentReview``
without a window (its widgets are never touched)."""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.core import agent_review as ar
from untitled3000.core import agent_turns as at
from untitled3000.core.agent_changes import UNHASHED, Change, ChangeSet, Checkpoint, PreImage
from untitled3000.core.async_bridge import AsyncRuntime, ManualDispatcher
from untitled3000.ui.agent_changes import risk as pane_risk
from untitled3000.ui.agent_changes import work
from untitled3000.ui.agent_changes.flight import SingleFlight
from untitled3000.ui.agent_changes.review import AgentReview

SESSION = "t1-0a1b2c3d"


def cp(n: int, origin: str = "prompt") -> Checkpoint:
    t = 1_764_800_000_000 + n * 1000
    return Checkpoint(f"cp-{t}-{n:012x}", t, "/p", f"c{n}", origin, SESSION)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(scope="module")
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime("agent-flight-tests").start()
    yield rt
    rt.shutdown()


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("U3K_HOME", str(tmp_path / "u3k-home"))


class Gate:
    """A hold in the runtime's loop: the call waits in :meth:`wait` until the test calls
    :meth:`release`; ``reached`` says it got there."""

    def __init__(self, rt: AsyncRuntime) -> None:
        self.rt = rt
        self.event = asyncio.Event()
        self.reached = threading.Event()

    async def wait(self) -> None:
        self.reached.set()
        await self.event.wait()

    def release(self) -> None:
        self.rt.call_soon(self.event.set)

    def wait_reached(self, timeout: float = 15) -> None:
        assert self.reached.wait(timeout), "the call never got there"


class Store:
    """Files ``name -> (checkpoint bytes, bytes now)`` under ``root`` (real files, so the
    end of a change is read from the disk)."""

    history_enabled = True

    def __init__(self, rt: AsyncRuntime, root: Path, cps: list[Checkpoint]) -> None:
        self.rt, self.root, self.cps = rt, root, cps
        self.files: dict[str, tuple[bytes, bytes]] = {}
        self.change_gates: list[Gate] = []  # one per call of ``changes``, in order
        self.pre_gate: Gate | None = None
        self.changes_calls: list[tuple[str, str | None]] = []
        self.cancelled: list[str] = []
        self.pre_reads: list[str] = []
        self.prefetched: list[list[str]] = []
        self.noted: list[Any] = []
        self.running = 0
        self.max_running = 0
        self.on_changes: Callable[[], None] | None = None

    def add(self, name: str, pre: bytes, now: bytes) -> Path:
        path = self.root / name
        path.write_bytes(now)
        self.files[name] = (pre, now)
        return path

    def change(self, name: str) -> Change:
        pre, now = self.files[name]
        image = PreImage("disk", True, sha(pre), len(pre), "memory")
        return Change(str(self.root / name), "modified", image, "cp", sha(now))

    async def checkpoints(self, root: Any) -> list[Checkpoint]:
        return self.cps

    async def changes(self, cp: Checkpoint, *, until: Any = None, **_kw: Any) -> ChangeSet:
        self.changes_calls.append((cp.id, until.id if until is not None else None))
        if self.on_changes is not None:
            self.on_changes()
        gate = self.change_gates.pop(0) if self.change_gates else None
        try:
            if gate is not None:
                await gate.wait()
        except asyncio.CancelledError:
            self.cancelled.append(cp.id)
            raise
        return ChangeSet(cp, until, tuple(self.change(n) for n in self.files))

    async def prefetch(self, changes: Any) -> None:
        self.prefetched.append([Path(c.path).name for c in changes])

    async def pre_image_bytes(self, change: Change) -> bytes | None:
        name = Path(change.path).name
        self.pre_reads.append(name)
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        try:
            if self.pre_gate is not None:
                await self.pre_gate.wait()
            else:
                await asyncio.sleep(0)  # let the others of the batch start
        finally:
            self.running -= 1
        return self.files[name][0]

    async def target_bytes(self, change: Change) -> bytes | None:
        return None

    def note_changed(self, root: Any, *paths: Any, checkpoint_id: str) -> None:
        self.noted.append((paths, checkpoint_id))


def run(rt: AsyncRuntime, coro: Any) -> Any:
    return rt.submit(coro).result(15)


# -- SingleFlight ----------------------------------------------------------------------------
class Handle:
    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


def test_one_job_at_a_time_and_one_more_for_what_was_asked_meanwhile() -> None:
    flight = SingleFlight()
    handles: list[Handle] = []

    def launch(_token: int) -> Handle:
        handles.append(Handle())
        return handles[-1]

    assert flight.ask("q", launch) is True
    assert [flight.ask("q", launch) for _ in range(3)] == [False, False, False]
    assert len(handles) == 1 and flight.again
    token = flight.token
    assert flight.finish(token) == (True, True)  # it ended: ask once more
    assert not flight.running
    assert flight.ask("q", launch) is True and len(handles) == 2
    assert flight.finish(flight.token) == (True, False)  # nothing asked meanwhile


def test_another_question_cancels_the_running_job() -> None:
    flight = SingleFlight()
    handles: list[Handle] = []

    def launch(_token: int) -> Handle:
        handles.append(Handle())
        return handles[-1]

    flight.ask("a", launch)
    first = flight.token
    flight.ask("a", launch)  # remembered
    assert flight.ask("b", launch) is True
    assert handles[0].cancelled and not handles[1].cancelled
    assert not flight.again  # the old question's repeat is gone with it
    assert not flight.live(first) and flight.finish(first) == (False, False)
    assert flight.live(flight.token)
    flight.cancel()
    assert handles[1].cancelled and not flight.running


# -- the count cache -------------------------------------------------------------------------
def _change(
    pre: str | None = "a" * 64,
    now: str | None = "b" * 64,
    *,
    kind: str = "modified",
    existed: bool = True,
) -> Change:
    image = PreImage("disk", existed, pre if existed else None)
    return Change("/p/f.txt", kind, image, "cp", now)


def test_the_cache_is_keyed_by_both_digests_and_the_fallback() -> None:
    cache = work.CountCache(size=2)
    c = _change()
    assert cache.get(c, "utf-8") is None
    cache.put(c, "utf-8", (3, 1))
    assert cache.get(c, "utf-8") == (3, 1)
    assert cache.get(c, "cp1250") is None  # another fallback decodes differently
    assert cache.get(_change(now="c" * 64), "utf-8") is None  # the file changed
    assert cache.get(_change(pre="d" * 64), "utf-8") is None
    # a file that did not exist before has a key; so has a deleted one
    added = _change(existed=False, kind="added")
    gone = _change(now=None, kind="deleted")
    for item in (added, gone):
        assert work.CountCache.key(item, "x") is not None
    # bounded: the least recently used goes
    cache.put(added, "utf-8", (1, 0))
    cache.get(c, "utf-8")
    cache.put(gone, "utf-8", (0, 1))
    assert len(cache) == 2 and cache.get(added, "utf-8") is None and cache.get(c, "utf-8")


def test_no_key_without_a_digest_or_with_an_unhashed_file() -> None:
    cache = work.CountCache()
    for c in (
        _change(now=UNHASHED),  # too big / unreadable now
        _change(now=None),  # not a deletion: unknown
        _change(pre=None),  # the content before is not known
    ):
        assert work.CountCache.key(c, "x") is None
        cache.put(c, "x", (1, 1))
        assert cache.get(c, "x") is None and len(cache) == 0


# -- counting --------------------------------------------------------------------------------
def test_count_changes_reads_only_what_the_cache_lacks(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    store = Store(runtime, tmp_path, [cp(1)])
    store.add("a.txt", b"1\n2\n", b"1\n2\n3\n")
    store.add("b.txt", b"x\n", b"y\n")
    cache = work.CountCache()
    changes = [store.change("a.txt"), store.change("b.txt")]
    first = run(runtime, work.count_changes(store, changes, "utf-8", cache))
    assert first == [((1, 0), ""), ((1, 1), "")]
    assert sorted(store.pre_reads) == ["a.txt", "b.txt"]
    # b.txt changed, a.txt did not: one read
    store.pre_reads.clear()
    store.add("b.txt", b"x\n", b"y\nz\n")
    changes = [store.change("a.txt"), store.change("b.txt")]
    second = run(runtime, work.count_changes(store, changes, "utf-8", cache))
    assert second == [((1, 0), ""), ((2, 1), "")] and store.pre_reads == ["b.txt"]


def test_a_file_that_changed_since_it_was_listed_is_not_cached(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    store = Store(runtime, tmp_path, [cp(1)])
    path = store.add("a.txt", b"1\n", b"1\n2\n")
    listed = store.change("a.txt")
    path.write_bytes(b"1\n2\n3\n4\n")  # written after the listing
    cache = work.CountCache()
    got = run(runtime, work.count_changes(store, [listed], "utf-8", cache))
    assert got == [((3, 0), "")] and len(cache) == 0


def test_counts_come_in_batches_in_bounded_parallel(runtime: AsyncRuntime, tmp_path: Path) -> None:
    store = Store(runtime, tmp_path, [cp(1)])
    for i in range(12):
        store.add(f"f{i:02}.txt", b"a\n", b"b\n")
    changes = [store.change(n) for n in store.files]
    batches: list[int] = []
    now = [0.0]

    def clock() -> float:  # one tick per call: a batch every ``interval`` calls
        now[0] += 1.0
        return now[0]

    out = run(
        runtime,
        work.count_changes(
            store,
            changes,
            "utf-8",
            on_batch=lambda done: batches.append(len(done)),
            parallel=4,
            interval=1000.0,
            clock=clock,
        ),
    )
    assert len(out) == 12 and all(c == ((1, 1), "") for c in out)
    assert store.max_running == 4  # never more than asked, and really in parallel
    assert batches == [12]  # not one update per file: the interval never passed
    # an interval that always passed: one update per file
    batches.clear()
    run(
        runtime,
        work.count_changes(
            store,
            changes,
            "utf-8",
            on_batch=lambda done: batches.append(len(done)),
            interval=0.0,
        ),
    )
    assert batches == [1] * 12
    # the bytes were prefetched through the store, in chunks
    assert store.prefetched[0] == [Path(c.path).name for c in changes]


def test_prefetch_is_chunked_and_optional(runtime: AsyncRuntime, tmp_path: Path) -> None:
    store = Store(runtime, tmp_path, [cp(1)])
    for i in range(work.PREFETCH_CHUNK + 5):
        store.add(f"f{i:03}.txt", b"a\n", b"b\n")
    changes = [store.change(n) for n in store.files]
    run(runtime, work.prefetch(store, changes))
    assert [len(c) for c in store.prefetched] == [work.PREFETCH_CHUNK, 5]
    run(runtime, work.prefetch(object(), changes))  # a store without it: nothing to do

    class Failing:
        async def prefetch(self, _changes: Any) -> None:
            raise RuntimeError("boom")

    run(runtime, work.prefetch(Failing(), changes))  # never raises


def test_the_listing_has_rows_at_once_and_the_counts_follow(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    store = Store(runtime, tmp_path, [cp(1)])
    store.add("a.txt", b"1\n", b"1\n2\n")
    store.add("b.txt", b"x\n", b"y\n")
    cache = work.CountCache()
    store.pre_gate = Gate(runtime)  # reading any pre-image is held
    _cps, cs, rows = run(
        runtime, work.list_changes(store, tmp_path, None, fallback="utf-8", cache=cache)
    )
    assert cs is not None and [r.pending for r in rows] == [True, True]
    assert [(r.added, r.removed) for r in rows] == [(None, None)] * 2
    assert not store.pre_reads  # nothing was read for the rows
    store.pre_gate = None
    _cps, cs, rows = run(runtime, work.list_rows(store, tmp_path, None, "utf-8", None, cache))
    assert [(r.added, r.removed, r.pending) for r in rows] == [(1, 0, False), (1, 1, False)]
    # the cache fills the rows of the next listing at once
    _cps, _cs, again = run(
        runtime, work.list_changes(store, tmp_path, None, fallback="utf-8", cache=cache)
    )
    assert [(r.added, r.removed, r.pending) for r in again] == [(1, 0, False), (1, 1, False)]


def test_turn_stats_share_the_cache_with_the_listing(runtime: AsyncRuntime, tmp_path: Path) -> None:
    cps = [cp(4, "turn_end"), cp(3), cp(2, "turn_end"), cp(1)]
    store = Store(runtime, tmp_path, cps)
    store.add("a.txt", b"1\n", b"1\n2\n")
    store.add("b.txt", b"x\n", b"y\n")
    cache = work.CountCache()
    run(runtime, work.list_rows(store, tmp_path, None, "utf-8", None, cache))
    reads = len(store.pre_reads)
    turn, stats = run(runtime, work.turn_stats(store, tmp_path, "last", "utf-8", cache))
    assert turn is not None and stats == at.TurnStats(2, 2, 1, 0, False)
    assert len(store.pre_reads) == reads  # the counts of the listing were reused


# -- the controller --------------------------------------------------------------------------
class Env:
    """An ``AgentReview`` without a window: ``frame``, ``app`` and ``hooks`` are small fakes,
    ``push`` records what the page would be told."""

    def __init__(self, rt: AsyncRuntime, tmp_path: Path, cps: list[Checkpoint]) -> None:
        self.rt, self.root = rt, tmp_path
        self.store = Store(rt, tmp_path, cps)
        self.dispatcher = ManualDispatcher()
        self.statuses: list[str] = []
        self.scanned: list[work.ScanOutcome] = []
        self.pushes: list[list[ar.FileRow]] = []
        self.scan: Any = None
        frame = SimpleNamespace(
            project_root=tmp_path, set_status_message=lambda text, *_a: self.statuses.append(text)
        )
        settings = SimpleNamespace(get=lambda _key, default=None: default)
        app = SimpleNamespace(
            runtime=rt, dispatcher=self.dispatcher, settings=settings, agent_changes=self.store
        )
        hooks = SimpleNamespace(
            enabled=lambda: True,
            unwatched_scan=lambda _root: self.scan,
            scanned=self.scanned.append,
            known={},
            scan_cut=set(),
        )
        rv = object.__new__(AgentReview)
        rv.frame, rv.app, rv.hooks = frame, app, hooks  # type: ignore[assignment]
        rv.model = ar.PaneModel()
        rv._listing = SingleFlight()
        rv._counting = SingleFlight()
        rv.count_cache = work.CountCache()
        rv._counted_fallback = ""
        rv._timer = None
        rv._unscanned = False
        rv._dirty = False
        rv._want_turn = False
        rv._warned = set()
        rv.terminals = None
        rv.changeset, rv.by_key = None, {}
        rv.risk = SimpleNamespace(refresh=lambda: None, reset=lambda: None)  # type: ignore[assignment]
        rv.is_shown = lambda: True  # type: ignore[method-assign]
        rv.push = lambda: self.pushes.append(list(rv.model.rows))  # type: ignore[method-assign]
        self.rv = rv

    def pump(self, pred: Callable[[], bool], timeout: float = 15) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.dispatcher.run_pending()
            if pred():
                return
            time.sleep(0.005)
        raise AssertionError("timed out")

    def idle(self) -> bool:
        return not self.rv._listing.running and not self.rv._counting.running


@pytest.fixture(autouse=True)
def _quick_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(work, "BATCH_S", 0.0)


def test_the_rows_are_shown_before_the_counts_and_offer_no_revert_until_known(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    env = Env(runtime, tmp_path, [cp(1)])
    env.store.add("a.txt", b"1\n", b"1\n2\n")
    env.store.add("b.txt", b"x\n", b"y\n")
    env.store.pre_gate = gate = Gate(runtime)
    env.rv.refresh_now()
    env.pump(lambda: bool(env.rv.model.rows))
    gate.wait_reached()
    rows = env.rv.model.rows
    assert [r.rel for r in rows] == ["a.txt", "b.txt"]
    assert all(r.pending and r.added is None for r in rows)
    on = env.rv.model.enabled_actions(str(tmp_path / "a.txt"))
    assert on["accept_all"] and on["accept_file"]
    assert not on["revert_file"] and not on["revert_all"]  # not known to be possible yet
    assert all(r["pending"] for r in env.rv.model.wire()["rows"])
    env.rv.model.selected = path_key_of(rows[1])
    gate.release()
    env.pump(lambda: env.idle() and not any(r.pending for r in env.rv.model.rows))
    assert [(r.added, r.removed) for r in env.rv.model.rows] == [(1, 0), (1, 1)]
    assert env.rv.model.selected == path_key_of(rows[1])  # the selection did not move
    assert env.rv.model.enabled_actions(str(tmp_path / "a.txt"))["revert_all"]


def path_key_of(row: ar.FileRow) -> str:
    from untitled3000.core.paths import path_key

    return path_key(row.path)


def test_one_listing_at_a_time_and_a_finished_one_is_shown(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    env = Env(runtime, tmp_path, [cp(1)])
    env.store.add("a.txt", b"1\n", b"2\n")
    env.store.change_gates = [first := Gate(runtime)]
    seen: list[bool] = []
    env.store.on_changes = lambda: seen.append(env.rv.changeset is not None)
    env.rv.refresh_now()
    first.wait_reached()
    for _ in range(5):  # notes while it runs
        env.rv.refresh_now()
    assert len(env.store.changes_calls) == 1  # nothing started next to it
    assert env.rv._listing.again
    first.release()
    env.pump(lambda: len(env.store.changes_calls) == 2 and env.idle())
    # the first answer was shown before the one asked meanwhile started: not starved
    assert seen == [False, True]
    assert len(env.store.changes_calls) == 2  # five requests made one more listing
    assert env.rv.model.loaded and [r.rel for r in env.rv.model.rows] == ["a.txt"]


def test_another_question_cancels_the_running_listing(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    cps = [cp(2), cp(1)]
    env = Env(runtime, tmp_path, cps)
    env.store.add("a.txt", b"1\n", b"2\n")
    env.store.change_gates = [first := Gate(runtime), second := Gate(runtime)]
    env.rv.model.selected_cp = cps[1].id
    env.rv.refresh_now()
    first.wait_reached()
    env.rv.model.selected_cp = cps[0].id  # the user chose another checkpoint
    env.rv.refresh_now()
    second.wait_reached()  # started at once, not after the first
    env.pump(lambda: env.store.cancelled == [cps[1].id])  # the coroutine really stopped
    first.release()  # too late: nobody listens
    second.release()
    env.pump(env.idle)
    assert env.rv.changeset is not None and env.rv.changeset.checkpoint == cps[0]
    assert env.rv.model.checkpoint == cps[0]


def test_a_listing_for_a_question_that_moved_is_not_shown(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    cps = [cp(2), cp(1)]
    env = Env(runtime, tmp_path, cps)
    env.store.add("a.txt", b"1\n", b"2\n")
    env.store.change_gates = [first := Gate(runtime)]
    env.rv.model.selected_cp = cps[1].id
    env.rv.refresh_now()
    first.wait_reached()
    env.rv.model.selected_cp = cps[0].id  # changed without a refresh (a new checkpoint)
    first.release()
    env.pump(lambda: env.rv._timer is not None)  # not shown: the list asks again, for the new one
    assert env.rv.changeset is None
    env.dispatcher.advance(0)
    env.pump(lambda: len(env.store.changes_calls) == 2 and env.idle())
    assert env.rv.changeset is not None and env.rv.changeset.checkpoint == cps[0]


def test_the_scan_outcome_is_kept_when_the_listing_is_cancelled(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    cps = [cp(2), cp(1)]
    env = Env(runtime, tmp_path, cps)
    env.store.add("a.txt", b"1\n", b"2\n")

    async def scan(since_ms: int) -> Any:
        return SimpleNamespace(paths=[], complete=False, how="find", detail="cut")

    env.scan = scan
    env.store.change_gates = [first := Gate(runtime)]
    env.rv.model.selected_cp = cps[1].id
    env.rv.refresh_now()
    first.wait_reached()  # the scan is over, the listing waits
    env.pump(lambda: len(env.scanned) == 1)
    env.rv.model.selected_cp = cps[0].id
    env.rv.refresh_now()  # cancels it
    env.pump(lambda: env.store.cancelled == [cps[1].id])
    env.pump(env.idle)
    # the cut scan of the newest checkpoint is known once per scan, whatever happened to the listing
    assert [o.checkpoint_id for o in env.scanned] == [cps[0].id, cps[0].id]
    assert not any(o.complete for o in env.scanned)


def test_a_listing_after_a_note_counts_only_the_files_that_changed(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    env = Env(runtime, tmp_path, [cp(1)])
    env.store.add("a.txt", b"1\n", b"2\n")
    env.store.add("b.txt", b"x\n", b"y\n")
    env.rv.refresh_now()
    env.pump(lambda: env.idle() and bool(env.rv.model.rows) and not env.rv.model.rows[0].pending)
    assert sorted(env.store.pre_reads) == ["a.txt", "b.txt"]
    env.store.pre_reads.clear()
    env.store.add("b.txt", b"x\n", b"y\nz\n")  # the agent wrote b.txt again
    env.pushes.clear()
    env.rv.refresh_now()
    env.pump(env.idle)
    assert env.store.pre_reads == ["b.txt"]
    first_rows = env.pushes[0]  # what the new listing showed first
    assert [(r.rel, r.pending) for r in first_rows] == [("a.txt", False), ("b.txt", True)]
    assert (first_rows[0].added, first_rows[0].removed) == (1, 1)  # a.txt kept its numbers


def test_the_turn_is_counted_once_at_a_time(runtime: AsyncRuntime, tmp_path: Path) -> None:
    cps = [cp(6, "turn_end"), cp(5), cp(4, "turn_end"), cp(3), cp(2, "turn_end"), cp(1)]
    env = Env(runtime, tmp_path, cps)
    env.store.add("a.txt", b"1\n", b"2\n")
    env.rv.model.set_checkpoints(cps)
    env.store.change_gates = [first := Gate(runtime), second := Gate(runtime)]
    env.rv.count_turn()
    first.wait_reached()
    for _ in range(4):
        env.rv.count_turn()
    assert len(env.store.changes_calls) == 1 and env.rv._counting.again
    # another turn is asked: the running count is cancelled, the new one starts at once
    older = at.pair_turns(cps)[1]
    env.rv.model.selected_turn = older.id
    env.rv.count_turn()
    second.wait_reached()
    env.pump(lambda: env.store.cancelled == [cps[1].id])
    second.release()
    env.pump(lambda: env.idle() and env.rv.model.stats_current())
    assert env.rv.model.stats_for == (older.start.id, older.end.id)
    assert len(env.store.changes_calls) == 2


# -- the by-risk triage ----------------------------------------------------------------------
def test_triage_works_in_parallel_and_keeps_the_order(
    runtime: AsyncRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(runtime, tmp_path, [cp(1)])
    for i in range(10):
        store.add(f"f{i}.txt", b"a\n", b"b\n")
    changes = [store.change(n) for n in store.files]
    order: list[str] = []
    running = [0, 0]  # now, most

    async def one(
        _store: Any, change: Change, _root: str, _fb: str, _provider: Any, _stop: Any
    ) -> list[Any]:
        running[0] += 1
        running[1] = max(running)
        await asyncio.sleep(0)
        running[0] -= 1
        order.append(change.path)
        return [change.path]

    monkeypatch.setattr(pane_risk, "_one", one)
    out = run(
        runtime,
        pane_risk.triage(
            store, changes, str(tmp_path), "utf-8", None, threading.Event(), parallel=3
        ),
    )
    assert out.refs == [c.path for c in changes] and out.files == 10  # type: ignore[comparison-overlap]
    assert running[1] == 3 and store.prefetched == [[Path(c.path).name for c in changes]]


def test_the_triage_is_single_flight(
    runtime: AsyncRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gates = [Gate(runtime), Gate(runtime)]
    calls: list[threading.Event] = []
    cancelled: list[int] = []

    async def fake_triage(*_a: Any, **_kw: Any) -> pane_risk.Outcome:
        calls.append(_a[5])  # the stop event
        gate = gates[len(calls) - 1]
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled.append(len(calls))
            raise
        return pane_risk.Outcome()

    monkeypatch.setattr(pane_risk, "triage", fake_triage)
    monkeypatch.setattr(pane_risk, "signature", lambda *_a: f"sig-{len(calls)}")
    store = Store(runtime, tmp_path, [cp(1)])
    store.add("a.txt", b"1\n", b"2\n")
    dispatcher = ManualDispatcher()
    state: dict[str, Any] = {
        "range": (cp(1), None),
        "changes": ChangeSet(cp(1), None, (store.change("a.txt"),)),
    }
    pushes: list[bool] = []
    review = SimpleNamespace(
        app=SimpleNamespace(
            runtime=runtime,
            dispatcher=dispatcher,
            settings=SimpleNamespace(get=lambda _k, default=None: default),
        ),
        store=store,
        frame=object(),
        model=SimpleNamespace(root=str(tmp_path)),
        fallback=lambda: "utf-8",
        listed_range=lambda: state["range"],
        push=lambda: pushes.append(True),
    )
    review.changeset = state["changes"]  # type: ignore[attr-defined]
    view = pane_risk.RiskView(review)
    view.choice = "risk"
    monkeypatch.setattr(view, "_provider", lambda: object())

    def pump(pred: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            dispatcher.run_pending()
            if pred():
                return
            time.sleep(0.005)
        raise AssertionError("timed out")

    view.refresh()
    gates[0].wait_reached()
    for _ in range(4):  # the listing is shown again and again meanwhile
        view.refresh()
    assert len(calls) == 1
    # another range cancels it: its thread work is told to stop, its coroutine really ends
    state["range"] = (cp(2), None)
    view.refresh()
    gates[1].wait_reached()
    pump(lambda: cancelled == [1])
    assert calls[0].is_set() and not calls[1].is_set()
    gates[1].release()
    pump(lambda: not view.busy and bool(pushes) and not view._flight.running)
    assert len(calls) == 2
