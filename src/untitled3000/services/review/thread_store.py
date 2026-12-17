"""The review threads of a project: memory, files, the awaiting-reply state (no wx).

One :class:`ThreadStore` per application (``App.review_threads``). Threads are kept in memory
per project and written one file per thread (``core.review.threads.to_file``, version 1):

* ``<project>/.untitled/local/review-threads/<id>.json`` for an eligible project, else
  ``<data>/review-threads/<project-id>/<id>.json`` (the rules of the agent changes store:
  ``LocalState.store_dir``); both places are read, the copy with the larger ``rev`` wins.
* Saves go through one worker thread (never the GUI thread); a save reads the file again and
  merges what another process added (messages by id, ``resolved`` by ``resolved_t``).

:meth:`ensure_loaded` reads a project's files (blocking: call it off the GUI thread); every
other method works on memory and may be called from any thread (one lock). A reply of the
agent (:meth:`reply`) needs the thread to be *awaiting* it: the editor sent a prompt for it
from this window to that terminal (:meth:`arm`), at most :data:`~..threads.MAX_REPLIES` replies
per prompt, within :data:`MAX_AGE_S`. Nothing about awaiting is written to disk.
"""

from __future__ import annotations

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
from untitled3000.core.paths import path_key
from untitled3000.core.review import threads as T

log = logging.getLogger(__name__)

SUBDIR = "review-threads"
MAX_THREADS = 300
MAX_FILE_BYTES = 256 * 1024
MAX_DEPTH = 12
#: seconds a prompt can be replied to (12 hours)
MAX_AGE_S = 12 * 3600
#: a resolved thread without a checkpoint is dropped this long after it was resolved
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

    # -- places --------------------------------------------------------------------------------
    def _write_dir(self, root: str) -> Path | None:
        if self._local is not None:
            try:
                d = self._local.store_dir(Path(root), SUBDIR, writing=True)  # type: ignore[attr-defined]
            except Exception:
                log.exception("review threads: choosing the store location failed")
                d = None
            if d is not None:
                return Path(d)
        return self._base / hp.project_id(root) if self._base is not None else None

    def _read_dirs(self, root: str) -> list[Path]:
        out: list[Path] = []
        if self._local is not None:
            try:
                d = self._local.store_dir(Path(root), SUBDIR, writing=False)  # type: ignore[attr-defined]
            except Exception:
                d = None
            if d is not None:
                out.append(Path(d))
        if self._base is not None:
            out.append(self._base / hp.project_id(root))
        return out

    # -- loading -------------------------------------------------------------------------------
    def ensure_loaded(
        self, root: str | Path, live_checkpoints: Collection[str] | None = None
    ) -> None:
        """Read ``root``'s files once (blocking). ``live_checkpoints``: the checkpoint ids the
        agent changes store still has (None: unknown, nothing is reconciled): a resolved
        thread of a missing one is deleted, an open one is detached."""
        key = path_key(str(root))
        with self._lock:
            if key in self._loaded:
                return
            self._roots[key] = str(root)
        found: dict[str, T.Thread] = {}
        for d in self._read_dirs(str(root)):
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
        doomed: list[T.Thread] = []
        for th in list(found.values()):
            if (
                th.resolved
                and th.scope.kind == "file"
                and th.resolved_t is not None
                and now - th.resolved_t > RESOLVED_FILE_DAYS * 86400
            ):
                doomed.append(th)
                del found[th.id]
                continue
            cps = {c for c in (th.scope.checkpoint, th.scope.until) if c}
            if (
                live_checkpoints is not None
                and th.scope.kind == "agent"
                and cps
                and not cps <= set(live_checkpoints)
            ):
                if th.resolved:
                    doomed.append(th)
                    del found[th.id]
                else:
                    self._detach(th)
                    self._save(str(root), th)
        ordered = sorted(found.values(), key=lambda t: (t.created, t.id))
        with self._lock:
            mine = self._by_root.setdefault(key, OrderedDict())
            for th in ordered:
                mine.setdefault(th.id, th)
            self._loaded.add(key)
        for th in doomed:
            self._delete_files(str(root), th.id)

    @staticmethod
    def _detach(th: T.Thread) -> None:
        was = th.scope.checkpoint or th.scope.was
        th.scope = T.Scope("file", was=was)
        th.rev += 1

    # -- reading -------------------------------------------------------------------------------
    def new_id(self) -> str:
        with self._lock:
            taken = {i for ts in self._by_root.values() for i in ts}
        return T.new_thread_id(taken.__contains__, secrets.token_hex)

    def get(self, thread_id: str) -> T.Thread | None:
        with self._lock:
            for ts in self._by_root.values():
                th = ts.get(thread_id)
                if th is not None:
                    return _copy(th)
        return None

    def new_question_id(self) -> str:
        """``q`` + 6 hex digits no thread has (the id of a question of "ask the agent")."""
        with self._lock:
            taken = {i for ts in self._by_root.values() for i in ts}
        while True:
            qid = "q" + secrets.token_hex(3)
            if qid not in taken:
                return qid

    def for_file(self, path: Path) -> tuple[str, list[T.Thread]]:
        """``(project-relative path, copies of the threads that belong to the file or whose
        answers name it)`` for the file ``path`` on disk, oldest first; ``("", [])``: it is in
        no project that has threads."""
        with self._lock:
            for key, ts in self._by_root.items():
                root = self._roots.get(key)
                if root is None:
                    continue
                try:
                    rel = path.resolve().relative_to(Path(root).resolve()).as_posix()
                except ValueError, OSError:
                    continue
                found = [
                    _copy(t)
                    for t in ts.values()
                    if t.path == rel or any(m.about and m.about[0] == rel for m in t.messages)
                ]
                return rel, found
        return "", []

    def has(self, thread_id: str) -> bool:
        with self._lock:
            return self._find(thread_id) is not None

    def threads(self, root: str | Path, path: str | None = None) -> list[T.Thread]:
        """Copies of the project's threads (``path``: of that file only), oldest first."""
        key = path_key(str(root))
        with self._lock:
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
    def create(self, root: str | Path, thread: T.Thread) -> None:
        """Keep a new thread (raises :class:`ThreadRefused` over the bound of open ones)."""
        key = path_key(str(root))
        dropped: list[str] = []
        with self._lock:
            self._roots[key] = str(root)
            ts = self._by_root.setdefault(key, OrderedDict())
            if len(ts) >= MAX_THREADS:
                resolved = sorted((t for t in ts.values() if t.resolved), key=lambda t: t.updated)
                while len(ts) >= MAX_THREADS and resolved:
                    gone = resolved.pop(0)
                    del ts[gone.id]
                    self._awaiting.pop(gone.id, None)
                    dropped.append(gone.id)
                if len(ts) >= MAX_THREADS:
                    raise ThreadRefused(
                        f"Too many open review threads ({MAX_THREADS}): resolve some first"
                    )
            ts[thread.id] = thread
        for i in dropped:
            self._delete_files(str(root), i)
        self._save(str(root), thread)

    def _find(self, thread_id: str) -> tuple[str, T.Thread] | None:
        for key, ts in self._by_root.items():
            th = ts.get(thread_id)
            if th is not None:
                return key, th
        return None

    def add_message(self, thread_id: str, author: str, text: str, *, about=None) -> T.Thread:
        """Append a message (``ThreadRefused``: unknown thread or 100 messages)."""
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
            th.messages.append(T.Message(mid, author, now, text, about))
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
        True when something was removed."""
        with self._lock:
            found = self._find(thread_id)
            self._awaiting.pop(thread_id, None)
            if found is None:
                return False
            key, th = found
            root = self._roots.get(key, "")
            for i in range(len(th.messages) - 1, -1, -1):
                if th.messages[i].author == "user":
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
            self._delete_files(root, thread_id)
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
            a = self._awaiting.get(thread_id)
            return a is not None and self._mono() - a.since <= MAX_AGE_S

    def drop_terminal(
        self, terminal: str, root: object | None = None, *, scope: str | None = None
    ) -> bool:
        """Clear the awaiting states of ``terminal`` (it closed; ``root`` / ``scope`` narrow
        it). The threads stay. True when any was cleared."""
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
    def checkpoints_pruned(self, root: str | Path, ids: Collection[str]) -> None:
        """Checkpoints ``ids`` were dropped: resolved threads anchored to them go, open ones
        are detached (placed by their lines' content from now on)."""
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
            self._delete_files(str(root), i)
        for th in saves:
            self._save(str(root), th)

    # -- files ---------------------------------------------------------------------------------
    def _save(self, root: str, thread: T.Thread) -> None:
        d = self._write_dir(root)
        if d is None:
            return
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(1, thread_name_prefix="review-threads")
            fut = self._pool.submit(self._write, root, d, thread)
            self._pending = [f for f in self._pending if not f.done()] + [fut]

    def _write(self, root: str, d: Path, mine: T.Thread) -> None:
        path = d / f"{mine.id}.json"
        try:
            on_disk = T.from_file(load_json(path, max_bytes=MAX_FILE_BYTES, max_depth=MAX_DEPTH))
            out = mine
            known = {m.id for m in mine.messages}
            if on_disk is not None and (
                on_disk.rev > mine.rev or any(m.id not in known for m in on_disk.messages)
            ):
                out = _merge(mine, on_disk)
                with self._lock:
                    live = self._find(mine.id)
                    if live is not None:
                        live[1].messages = out.messages
                        live[1].resolved, live[1].resolved_t = out.resolved, out.resolved_t
                        live[1].rev = out.rev
            atomic_write_json(path, T.to_file(out))
        except OSError as e:
            log.warning("review threads: cannot write %s: %s", path, e)
            fail = getattr(self._local, "failed", None)
            if fail is not None:
                fail(Path(root), e)

    def _delete_files(self, root: str, thread_id: str) -> None:
        dirs = [*self._read_dirs(root)]
        w = self._write_dir(root)
        if w is not None and w not in dirs:
            dirs.append(w)
        for d in dirs:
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


def _merge(mine: T.Thread, other: T.Thread) -> T.Thread:
    """``mine`` plus what ``other`` (a newer file) holds: messages by id, resolved state of
    the later change, ``rev`` above both."""
    seen = {m.id for m in mine.messages}
    msgs = [*mine.messages, *(m for m in other.messages if m.id not in seen)]
    msgs.sort(key=lambda m: m.t)
    out = _copy(mine)
    out.messages = msgs[: T.MAX_MESSAGES]
    if (other.resolved_t or 0) > (mine.resolved_t or 0) or (
        other.resolved != mine.resolved and other.updated > mine.updated
    ):
        out.resolved, out.resolved_t = other.resolved, other.resolved_t
    out.updated = max(mine.updated, other.updated)
    out.rev = max(mine.rev, other.rev) + 1
    return out
