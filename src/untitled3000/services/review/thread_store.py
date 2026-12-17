"""The review threads of a project: memory, files, the awaiting-reply state (no wx).

One :class:`ThreadStore` per application (``App.review_threads``). Threads are kept in memory
per project and written one file per thread (``core.review.threads.to_file``, version 1):

* ``<project>/.untitled/local/review-threads/<id>.json`` for an eligible project, else
  ``<data>/review-threads/<project-id>/<id>.json`` (the rules of the agent changes store:
  ``LocalState.store_dir``); both places are read, the copy with the larger ``rev`` wins.
* Saves go through one worker thread (never the GUI thread); a save reads the file again and
  merges what another process added (messages by id, minus the ones this process retracted;
  the resolved state of the side with the higher ``rev``). A delete goes through the same
  queue, so a queued save never brings a deleted thread back.

:meth:`ensure_loaded` reads a project's files (blocking: call it off the GUI thread); every
other method works on memory and may be called from any thread (one lock). A reply of the
agent (:meth:`reply`) needs the thread to be *awaiting* it: the editor sent a prompt for it
from this window to that terminal (:meth:`arm`), at most :data:`~..threads.MAX_REPLIES` replies
per prompt, within :data:`MAX_AGE_S`. Nothing about awaiting is written to disk.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Collection
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from dataclasses import dataclass, replace
from pathlib import Path

from untitled3000.core import history_policy as hp
from untitled3000.core.jsonstore import atomic_write_json, load_json
from untitled3000.core.paths import path_key, rel_under
from untitled3000.core.review import threads as T

log = logging.getLogger(__name__)

SUBDIR = "review-threads"
MAX_THREADS = 300
MAX_FILE_BYTES = 256 * 1024
MAX_DEPTH = 12
#: seconds a prompt can be replied to (12 hours)
MAX_AGE_S = 12 * 3600
#: a resolved thread is dropped this long after it was resolved
RESOLVED_FILE_DAYS = 30


class ThreadRefused(ValueError):
    """The call cannot be kept; the text is for the model (or the status bar)."""


@dataclass(slots=True)
class Awaiting:
    scope: str
    terminal: str
    since: float
    replies: int = 0


class ThreadStore:
    def __init__(
        self,
        local: object | None = None,
        base_dir: Path | None = None,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """``local``: the :class:`~untitled3000.core.project_state.LocalState` choosing the
        project's folder (None: always ``base_dir``); ``base_dir``: the user data folder
        (None: nothing is written)."""
        self._lock = threading.RLock()
        self._local = local
        self._base = base_dir
        self._clock = clock
        self._mono = monotonic
        self._by_root: dict[str, OrderedDict[str, T.Thread]] = {}
        self._roots: dict[str, str] = {}
        self._loaded: set[str] = set()
        self._awaiting: dict[str, Awaiting] = {}
        self._retracted: dict[str, set[str]] = {}  # thread id -> message ids taken back
        self._deleted: set[str] = set()  # thread ids whose files are gone: never written again
        self._dirs: dict[str, tuple[Path | None, list[Path]]] = {}  # worker / loader threads
        self._pool: ThreadPoolExecutor | None = None
        self._pending: list[Future[None]] = []
        self._listeners: list[Callable[[], None]] = []

    # -- change notices --------------------------------------------------------------------------
    def subscribe(self, fn: Callable[[], None]) -> Callable[[], None]:
        """Call ``fn()`` (GUI thread, by the callers of :meth:`notify`) when threads changed;
        returns the function that unsubscribes."""
        with self._lock:
            self._listeners.append(fn)

        def off() -> None:
            with self._lock:
                if fn in self._listeners:
                    self._listeners.remove(fn)

        return off

    def notify(self) -> None:
        with self._lock:
            fns = list(self._listeners)
        for fn in fns:
            try:
                fn()
            except Exception:
                log.exception("review threads: a listener failed")

    # -- places (blocking: the loader and the save worker only; cached per project) -------------
    def _places(self, root: str) -> tuple[Path | None, list[Path]]:
        """``(where to write, where to read)`` for ``root``: chosen once (a few ``lstat``),
        again after a failed write."""
        with self._lock:
            got = self._dirs.get(root)
        if got is not None:
            return got
        write: Path | None = None
        read: list[Path] = []
        if self._local is not None:
            try:
                w = self._local.store_dir(Path(root), SUBDIR, writing=True)  # type: ignore[attr-defined]
                r = self._local.store_dir(Path(root), SUBDIR, writing=False)  # type: ignore[attr-defined]
            except Exception:
                log.exception("review threads: choosing the store location failed")
                w = r = None
            write = Path(w) if w is not None else None
            if r is not None:
                read.append(Path(r))
        if self._base is not None:
            data = self._base / hp.project_id(root)
            read.append(data)
            if write is None:
                write = data
        if write is not None and write not in read:
            read.append(write)
        got = (write, read)
        with self._lock:
            self._dirs[root] = got
        return got

    # -- loading -------------------------------------------------------------------------------
    def is_loaded(self, root: str | Path) -> bool:
        with self._lock:
            return path_key(str(root)) in self._loaded

    def ensure_loaded(
        self, root: str | Path, live_checkpoints: Collection[str] | None = None
    ) -> None:
        """Read ``root``'s files once (blocking: off the GUI thread). ``live_checkpoints``: the
        checkpoint ids the agent changes store still has (None or empty: unknown, nothing is
        reconciled): a resolved thread of a missing one is deleted, an open one is detached.
        Resolved threads older than :data:`RESOLVED_FILE_DAYS` and questions nobody can answer
        any more (no prompt of this run is waiting for them) are deleted."""
        key = path_key(str(root))
        with self._lock:
            if key in self._loaded:
                return
            self._roots[key] = str(root)
        live = set(live_checkpoints) if live_checkpoints else None
        found: dict[str, T.Thread] = {}
        for d in self._places(str(root))[1]:
            try:
                names = sorted(p for p in d.iterdir() if p.suffix == ".json")
            except OSError:
                continue
            for p in names[: MAX_THREADS * 2]:
                th = T.from_file(load_json(p, max_bytes=MAX_FILE_BYTES, max_depth=MAX_DEPTH))
                if th is None or th.id != p.stem:
                    continue
                old = found.get(th.id)
                if old is None or th.rev > old.rev:
                    found[th.id] = th
        now = self._clock()
        doomed: list[str] = []
        saves: list[T.Thread] = []
        with self._lock:
            held = set(self._by_root.get(key, ())) | set(self._awaiting)
        for th in list(found.values()):
            old_resolved = (
                th.resolved
                and th.resolved_t is not None
                and now - th.resolved_t > RESOLVED_FILE_DAYS * 86400
            )
            cps = {c for c in (th.scope.checkpoint, th.scope.until) if c}
            lost = live is not None and th.scope.kind == "agent" and bool(cps) and not cps <= live
            if (
                old_resolved
                or (lost and th.resolved)
                or (_unanswered_ask(th) and th.id not in held)
            ):
                doomed.append(th.id)
                del found[th.id]
            elif lost:
                self._detach(th)
                saves.append(th)
        ordered = sorted(found.values(), key=lambda t: (t.updated, t.id), reverse=True)
        for th in ordered[
            MAX_THREADS:
        ]:  # more than the bound: the least recently active stay on disk
            found.pop(th.id, None)
        keep = sorted(found.values(), key=lambda t: (t.created, t.id))
        with self._lock:
            mine = self._by_root.setdefault(key, OrderedDict())
            for th in keep:
                if th.id not in self._deleted:
                    mine.setdefault(th.id, th)
            self._loaded.add(key)
        for i in doomed:
            self._delete(str(root), i)
        for th in saves:
            self._save(str(root), th)

    @staticmethod
    def _detach(th: T.Thread) -> None:
        was = th.scope.checkpoint or th.scope.was
        th.scope = T.Scope("file", was=was)
        th.rev += 1

    # -- reading -------------------------------------------------------------------------------
    def _taken(self) -> set[str]:
        return {i for ts in self._by_root.values() for i in ts} | self._deleted

    def new_id(self) -> str:
        with self._lock:
            taken = self._taken()
        return T.new_thread_id(taken.__contains__, secrets.token_hex)

    def new_question_id(self) -> str:
        """``q`` + 6 hex digits no thread has (the id of a question of "ask the agent")."""
        with self._lock:
            taken = self._taken()
        while True:
            qid = "q" + secrets.token_hex(3)
            if qid not in taken:
                return qid

    def get(self, thread_id: str) -> T.Thread | None:
        with self._lock:
            found = self._find(thread_id)
            return _copy(found[1]) if found is not None else None

    def has(self, thread_id: str) -> bool:
        with self._lock:
            return self._find(thread_id) is not None

    def _awaiting_now(self, thread_id: str) -> bool:
        a = self._awaiting.get(thread_id)
        return a is not None and self._mono() - a.since <= MAX_AGE_S

    def _sweep_locked(self, key: str) -> None:
        """Delete the questions of ``key`` nobody can answer any more: asked, never answered,
        and no prompt of this run waits for an answer (it expired, or its terminal closed)."""
        ts = self._by_root.get(key)
        if not ts:
            return
        root = self._roots.get(key, "")
        for th in [t for t in ts.values() if _unanswered_ask(t) and not self._awaiting_now(t.id)]:
            del ts[th.id]
            self._awaiting.pop(th.id, None)
            self._delete(root, th.id)

    def for_file(self, path: Path) -> tuple[str, list[T.Thread]]:
        """``(project-relative path, copies of the threads that belong to the file or whose
        answers name it)`` for the file ``path`` on disk, oldest first; ``("", [])``: it is in
        no project that has threads. Purely lexical (no file system access)."""
        with self._lock:
            for key, root in self._roots.items():
                rel = rel_under(str(path), root)
                if not rel:
                    continue
                self._sweep_locked(key)
                ts = self._by_root.get(key, {})
                found = [
                    _copy(t)
                    for t in ts.values()
                    if t.path == rel or any(m.about and m.about[0] == rel for m in t.messages)
                ]
                return rel, found
        return "", []

    def threads(self, root: str | Path, path: str | None = None) -> list[T.Thread]:
        """Copies of the project's threads (``path``: of that file only), oldest first."""
        key = path_key(str(root))
        with self._lock:
            self._sweep_locked(key)
            ts = self._by_root.get(key, {})
            return [_copy(t) for t in ts.values() if path is None or t.path == path]

    def open_counts(self, root: str | Path) -> dict[str, int]:
        """Open threads per project-relative path (for the Agent changes list)."""
        out: dict[str, int] = {}
        with self._lock:
            for t in self._by_root.get(path_key(str(root)), {}).values():
                if not t.resolved:
                    out[t.path] = out.get(t.path, 0) + 1
        return out

    # -- changing ------------------------------------------------------------------------------
    def create(
        self, root: str | Path, thread: T.Thread, *, arm: tuple[str, str] | None = None
    ) -> None:
        """Keep a new thread; ``arm``: ``(terminal, window scope)`` of the prompt that was
        sent for it, set in the same step. Over :data:`MAX_THREADS` the oldest resolved
        threads and answered questions go first; ``ThreadRefused`` when none is left, or when
        the first message would not fit a file."""
        key = path_key(str(root))
        if _file_size(thread) > MAX_FILE_BYTES:
            raise ThreadRefused("The thread is too large to keep")
        dropped: list[str] = []
        with self._lock:
            self._roots[key] = str(root)
            ts = self._by_root.setdefault(key, OrderedDict())
            if len(ts) >= MAX_THREADS:
                spare = sorted(
                    (t for t in ts.values() if t.resolved or _answered_ask(t)),
                    key=lambda t: t.updated,
                )
                if len(ts) - len(spare) >= MAX_THREADS:  # refuse before anything is evicted
                    raise ThreadRefused(
                        f"Too many open review threads ({MAX_THREADS}): resolve some first"
                    )
                while len(ts) >= MAX_THREADS and spare:
                    gone = spare.pop(0)
                    del ts[gone.id]
                    self._awaiting.pop(gone.id, None)
                    dropped.append(gone.id)
            ts[thread.id] = _copy(thread)
            self._deleted.discard(thread.id)
            if arm is not None:
                self._awaiting[thread.id] = Awaiting(arm[1], arm[0], self._mono())
            snap = _copy(thread)
        for i in dropped:
            self._delete(str(root), i)
        self._save(str(root), snap)

    def _find(self, thread_id: str) -> tuple[str, T.Thread] | None:
        for key, ts in self._by_root.items():
            th = ts.get(thread_id)
            if th is not None:
                return key, th
        return None

    def add_message(self, thread_id: str, author: str, text: str, *, about=None) -> T.Thread:
        """Append a message (``ThreadRefused``: unknown thread, 100 messages, or a file that
        would be over :data:`MAX_FILE_BYTES`)."""
        with self._lock:
            found = self._find(thread_id)
            if found is None:
                raise ThreadRefused(f"Unknown thread {thread_id!r}.")
            key, th = found
            if len(th.messages) >= T.MAX_MESSAGES:
                raise ThreadRefused(f"Thread {thread_id} has {T.MAX_MESSAGES} messages already.")
            now = int(self._clock())
            used = {m.id for m in th.messages}
            mid = secrets.token_hex(3)
            while mid in used:
                mid = secrets.token_hex(3)
            msg = T.Message(mid, author, now, text, about)
            th.messages.append(msg)
            if _file_size(th) > MAX_FILE_BYTES:
                th.messages.pop()
                raise ThreadRefused(
                    f"Thread {thread_id} is too long to keep another message: "
                    "start a new thread (or resolve this one)."
                )
            th.updated = now
            th.rev += 1
            snap = _copy(th)
            root = self._roots.get(key, "")
        self._save(root, snap)
        return snap

    def set_resolved(self, thread_id: str, value: bool) -> T.Thread | None:
        with self._lock:
            found = self._find(thread_id)
            if found is None:
                return None
            key, th = found
            if th.resolved == value:
                return _copy(th)
            now = int(self._clock())
            th.resolved, th.resolved_t = value, (now if value else None)
            th.updated = now
            th.rev += 1
            if value:
                self._awaiting.pop(thread_id, None)
            snap = _copy(th)
            root = self._roots.get(key, "")
        self._save(root, snap)
        return snap

    def retract_last_user(self, thread_id: str) -> bool:
        """The prompt of the newest user message never reached the agent (a waiting prompt was
        replaced or cancelled): remove that message, and the thread when it was its only one.
        The message id is remembered, so no merge with a file brings it back. True when
        something was removed."""
        with self._lock:
            found = self._find(thread_id)
            self._awaiting.pop(thread_id, None)
            if found is None:
                return False
            key, th = found
            root = self._roots.get(key, "")
            for i in range(len(th.messages) - 1, -1, -1):
                if th.messages[i].author == "user":
                    self._retracted.setdefault(thread_id, set()).add(th.messages[i].id)
                    del th.messages[i]
                    break
            else:
                return False
            gone = not th.messages
            if gone:
                del self._by_root[key][thread_id]
            else:
                th.rev += 1
            snap = _copy(th)
        if gone:
            self._delete(root, thread_id)
        else:
            self._save(root, snap)
        return True

    # -- awaiting a reply ----------------------------------------------------------------------
    def arm(self, thread_id: str, terminal: str, scope: str = "") -> None:
        """The editor sent a prompt for ``thread_id`` to ``terminal`` of window ``scope``."""
        with self._lock:
            self._awaiting[thread_id] = Awaiting(scope, terminal, self._mono())

    def disarm(self, thread_id: str) -> None:
        with self._lock:
            self._awaiting.pop(thread_id, None)

    def is_awaiting(self, thread_id: str) -> bool:
        with self._lock:
            return self._awaiting_now(thread_id)

    def drop_terminal(
        self, terminal: str, root: object | None = None, *, scope: str | None = None
    ) -> bool:
        """Clear the awaiting states of ``terminal`` (it closed; ``root`` / ``scope`` narrow
        it). The threads stay, except the questions it was asked and never answered. True when
        any state was cleared."""
        rk = None if root is None else path_key(str(root))
        with self._lock:
            gone = [
                i
                for i, a in self._awaiting.items()
                if a.terminal == terminal
                and (scope is None or a.scope == scope)
                and (rk is None or (self._find(i) or ("",))[0] == rk)
            ]
            for i in gone:
                del self._awaiting[i]
            for key in {k for i in gone if (k := (self._find(i) or ("",))[0])}:
                self._sweep_locked(key)
            return bool(gone)

    def reply(self, root: object, terminal: str, reply: T.Reply, *, scope: str = "") -> T.Thread:
        """Keep the agent's ``reply`` (``ThreadRefused``: unknown / foreign / expired /
        resolved / already replied :data:`~..threads.MAX_REPLIES` times)."""
        key = path_key(str(root))
        with self._lock:
            found = self._find(reply.thread_id)
            th = found[1] if found is not None and found[0] == key else None
            a = self._awaiting.get(reply.thread_id)
            if th is not None and th.resolved:
                raise ThreadRefused(
                    f"Thread {th.id} was resolved by the user. Nothing was kept: reply in the "
                    "terminal instead."
                )
            if (
                th is None
                or a is None
                or a.terminal != terminal
                or a.scope != scope
                or self._mono() - a.since > MAX_AGE_S
            ):
                raise ThreadRefused(
                    f"Unknown or expired thread id {reply.thread_id!r} (a thread can only be "
                    "replied to by the terminal its prompt was sent to, within 12 hours). "
                    "Nothing was kept: reply in the terminal instead."
                )
            a.replies += 1
            used = a.replies
            if used >= T.MAX_REPLIES:
                del self._awaiting[th.id]
            try:
                return self.add_message(th.id, "agent", reply.text, about=reply.about)
            except ThreadRefused:
                a.replies -= 1
                if used >= T.MAX_REPLIES:
                    self._awaiting[th.id] = a
                raise

    # -- pruning -------------------------------------------------------------------------------
    def checkpoints_pruned(self, root: str | Path, ids: Collection[str]) -> bool:
        """Checkpoints ``ids`` were dropped: resolved threads anchored to them go, open ones
        are detached (placed by their lines' content from now on). True when anything
        changed."""
        key = path_key(str(root))
        ids = set(ids)
        doomed: list[str] = []
        saves: list[T.Thread] = []
        with self._lock:
            ts = self._by_root.get(key, {})
            for th in list(ts.values()):
                if th.scope.kind != "agent":
                    continue
                if {th.scope.checkpoint, th.scope.until} & ids:
                    if th.resolved:
                        del ts[th.id]
                        self._awaiting.pop(th.id, None)
                        doomed.append(th.id)
                    else:
                        self._detach(th)
                        saves.append(_copy(th))
        for i in doomed:
            self._delete(str(root), i)
        for th in saves:
            self._save(str(root), th)
        return bool(doomed or saves)

    # -- files (everything below runs on the save worker, in order) ------------------------------
    def _submit(self, fn: Callable[[], None]) -> None:
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(1, thread_name_prefix="review-threads")
            fut = self._pool.submit(fn)
            self._pending = [f for f in self._pending if not f.done()] + [fut]

    def _save(self, root: str, thread: T.Thread) -> None:
        """Queue a write of a copy of ``thread`` (never the live object)."""
        snap = _copy(thread)
        with self._lock:
            dead = frozenset(self._retracted.get(thread.id, ()))
        self._submit(lambda: self._write(root, snap, dead))

    def _delete(self, root: str, thread_id: str) -> None:
        """Forget ``thread_id``: no later write may recreate its file, and the file goes."""
        with self._lock:
            self._deleted.add(thread_id)
            self._retracted.pop(thread_id, None)
        self._submit(lambda: self._remove(root, thread_id))

    def _write(self, root: str, mine: T.Thread, dead: frozenset[str]) -> None:
        with self._lock:
            if mine.id in self._deleted:
                return
        try:
            write, _read = self._places(root)
            if write is None:
                return
            path = write / f"{mine.id}.json"
            on_disk = T.from_file(load_json(path, max_bytes=MAX_FILE_BYTES, max_depth=MAX_DEPTH))
            out = mine
            known = {m.id for m in mine.messages}
            if on_disk is not None and (
                on_disk.rev > mine.rev
                or (on_disk.rev == mine.rev and on_disk.resolved != mine.resolved)
                or any(m.id not in known and m.id not in dead for m in on_disk.messages)
            ):
                out = _fit(_merge(mine, on_disk, dead), mine)
                with self._lock:
                    live = self._find(mine.id)
                    if live is not None and live[1].rev <= mine.rev:
                        live[1].messages = [replace(m) for m in out.messages]
                        live[1].resolved, live[1].resolved_t = out.resolved, out.resolved_t
                        live[1].rev = out.rev
            with self._lock:
                if mine.id in self._deleted:
                    return
            atomic_write_json(path, T.to_file(out))
        except OSError as e:
            log.warning("review threads: cannot write %s: %s", mine.id, e)
            fail = getattr(self._local, "failed", None)
            if fail is not None:
                fail(Path(root), e)
            with self._lock:
                self._dirs.pop(root, None)  # the next write chooses the place again

    def _remove(self, root: str, thread_id: str) -> None:
        for d in self._places(root)[1]:
            try:
                (d / f"{thread_id}.json").unlink(missing_ok=True)
            except OSError as e:
                log.warning("review threads: cannot delete %s: %s", d, e)

    def flush(self, timeout: float = 10.0) -> None:
        """Wait for the queued saves (at exit, tests)."""
        with self._lock:
            pending = list(self._pending)
        wait_futures(pending, timeout=timeout)

    def close(self) -> None:
        self.flush()
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=True)


def _copy(th: T.Thread) -> T.Thread:
    return replace(th, messages=[replace(m) for m in th.messages], lines=list(th.lines))


def _file_size(th: T.Thread) -> int:
    return len(json.dumps(T.to_file(th), ensure_ascii=False).encode("utf-8", "surrogatepass"))


def _unanswered_ask(th: T.Thread) -> bool:
    return th.origin == "ask" and not any(m.author == "agent" for m in th.messages)


def _answered_ask(th: T.Thread) -> bool:
    return th.origin == "ask" and any(m.author == "agent" for m in th.messages)


def _fit(out: T.Thread, mine: T.Thread) -> T.Thread:
    """``out`` (a merge) without the oldest foreign messages until a file holds it; ``mine``
    when its own messages alone are too much: the loader would refuse a bigger file."""
    own = {m.id for m in mine.messages}
    while _file_size(out) > MAX_FILE_BYTES:
        foreign = [m for m in out.messages if m.id not in own]
        if not foreign:
            return mine
        out.messages = [m for m in out.messages if m is not foreign[0]]
    return out


def _merge(mine: T.Thread, other: T.Thread, dead: frozenset[str] = frozenset()) -> T.Thread:
    """``mine`` plus what ``other`` (a newer file) holds: its messages by id (not the ones
    this process retracted), the resolved state of the side with the higher ``rev`` (ties:
    ``mine``), ``rev`` above both."""
    seen = {m.id for m in mine.messages}
    msgs = [*mine.messages, *(m for m in other.messages if m.id not in seen and m.id not in dead)]
    msgs.sort(key=lambda m: m.t)
    out = _copy(mine)
    out.messages = msgs[: T.MAX_MESSAGES]
    if other.rev > mine.rev:
        out.resolved, out.resolved_t = other.resolved, other.resolved_t
    out.updated = max(mine.updated, other.updated)
    out.rev = max(mine.rev, other.rev) + 1
    return out
