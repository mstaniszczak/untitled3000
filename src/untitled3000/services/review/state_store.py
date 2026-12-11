"""The reviewed state on disk: ``<user data>/review/<project-id>.json`` (no wx).

* :class:`ReviewStore` — the files: load (a corrupt / oversized / foreign file is moved to
  ``.bak`` and the project starts empty; marks older than ``MAX_AGE_DAYS`` and beyond
  ``MAX_MARKS`` are dropped) and save (atomic). Blocking: callers use a worker thread.
* :class:`ReviewService` — what the review assist uses: the open project roots → project id
  and the file's path relative to the root (:meth:`locate`), the states loaded once per
  project (:meth:`state`, off the GUI thread), mark / unmark (:meth:`set_reviewed`, any
  thread, in memory at once) and the saves, queued on one worker thread (never on the GUI
  thread; a burst of marks is one write per project).

One state per project, whatever diff shows the hunk: the keys are content keys
(:func:`~untitled3000.core.review.state.hunk_key`). The project id is the one the local
history uses (``core.history_policy.project_id``). Format and keys: ``docs/dev/review-assist.md``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import Callable, Collection, Iterable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from pathlib import Path

from untitled3000.core import history_policy as hp
from untitled3000.core.jsonstore import atomic_write_json, load_json, quarantine
from untitled3000.core.paths import rel_under
from untitled3000.core.review.state import (
    MAX_MARKS,
    ReviewState,
    hunk_key,
    norm_path,
)

log = logging.getLogger(__name__)

#: a state file bigger than this is not read (it is moved to ``.bak``)
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_DEPTH = 6
READ_TRIES = 4  # a read that fails with an OS error (a sharing violation) is retried
READ_PAUSE_S = 0.15
FLUSH_WAIT_S = 10.0  # the longest shutdown waits for the last saves


class StoreUnreadable(OSError):
    """The project's state file exists but cannot be read now (not "missing", not "bad")."""


class ReviewStore:
    """``<base>/<project-id>.json`` files."""

    def __init__(self, base_dir: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.base_dir = base_dir
        self.clock = clock

    def path(self, project: str) -> Path:
        return self.base_dir / f"{project}.json"

    def load(self, project: str) -> ReviewState:
        """The state of ``project``; empty when there is none or the file is bad (then it
        is kept as ``.bak``). Old marks and marks beyond the cap are dropped (not saved
        until the next change)."""
        self._probe(project)
        data = load_json(self.path(project), max_bytes=MAX_FILE_BYTES, max_depth=MAX_DEPTH)
        state = ReviewState.from_json(data) if data is not None else None
        if state is None:
            if data is not None:  # valid JSON, not a state of ours: keep it
                quarantine(self.path(project), "not a review state")
            return ReviewState()
        state.prune_age(self.clock())
        state.cap(MAX_MARKS)
        return state

    def _probe(self, project: str) -> None:
        """Raise :class:`StoreUnreadable` when the file exists but cannot be opened after a
        few tries — an empty state must not stand in for it (the next save would wipe the
        real marks)."""
        path = self.path(project)
        error: OSError | None = None
        for i in range(READ_TRIES):
            try:
                with path.open("rb") as f:
                    f.read(1)
                return
            except FileNotFoundError:
                return
            except OSError as e:
                error = e
                if i + 1 < READ_TRIES:
                    time.sleep(READ_PAUSE_S)
        raise StoreUnreadable(f"{path}: {error}")

    def read(self, project: str) -> ReviewState | None:
        """The state on disk as it is now, for merging before a save: None when there is
        none or it cannot be used (nothing is moved aside)."""
        try:
            self._probe(project)
        except StoreUnreadable:
            return None
        data = load_json(
            self.path(project),
            max_bytes=MAX_FILE_BYTES,
            max_depth=MAX_DEPTH,
            on_bad=lambda _p, _why: None,
        )
        return ReviewState.from_json(data) if data is not None else None

    def save(self, project: str, state: ReviewState) -> None:
        atomic_write_json(self.path(project), state.to_json(), fsync=False)


class ReviewService:
    """The review state of every project, for the providers and the commands."""

    def __init__(
        self,
        store: ReviewStore,
        roots: Callable[[], Iterable[str | os.PathLike[str]]],
        *,
        changed: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self._roots = roots
        #: called (any thread) after marks changed in memory — the owner posts
        #: ``registry.changed("reviewed")`` to the GUI thread
        self.changed = changed
        self._lock = threading.RLock()
        self._states: dict[str, ReviewState] = {}
        self._pending: set[str] = set()
        self._removed: dict[str, set[str]] = {}  # unmarked since the last save (tombstones)
        self._readonly: set[str] = set()  # unreadable file: never saved this session
        self._repo_roots: dict[Path, Path | None] = {}
        self._pool: ThreadPoolExecutor | None = None
        self._load_lock = threading.Lock()

    @property
    def clock(self) -> Callable[[], float]:
        return self.store.clock

    # -- where a file belongs ----------
    def locate(self, worktree: Path | None, fallback: str) -> tuple[str, str]:
        """``(review project id, path relative to the project root)`` of a diff's file.
        The root is the git repository containing the file (so opening a sub-folder as
        another project does not change any key), else the deepest open project root; the
        file's on-disk spelling is used (Windows case), so every source names it alike.
        Without a root: the id of "no project" and the source's own ``fallback`` path. The id
        is :func:`~untitled3000.core.history_policy.project_id` of that root (the history's
        own ids are not touched)."""
        if worktree is not None:
            try:
                real = _real(worktree)
                root = self.repo_root(real.parent)
                if root is None:
                    open_root = hp.project_for(real, [_real(r) for r in self._roots()])
                    root = Path(open_root) if open_root is not None else None
                if root is not None:
                    rel = rel_under(str(real), str(root))
                    if rel:
                        return hp.project_id(root), norm_path(rel)
            except Exception:
                log.exception("review state: locating %s failed", worktree)
        return hp.NOPROJECT_ID, norm_path(fallback)

    def open_root(self, worktree: Path | None) -> Path | None:
        """The deepest open project root containing ``worktree`` (None: none) — where its
        ``.untitled/project.json`` lives; unlike :meth:`locate` never a git repository."""
        if worktree is None:
            return None
        try:
            found = hp.project_for(_real(worktree), [_real(r) for r in self._roots()])
        except Exception:
            log.exception("review state: finding the project of %s failed", worktree)
            return None
        return Path(found) if found is not None else None

    def repo_root(self, directory: Path) -> Path | None:
        """The nearest folder at or above ``directory`` holding ``.git`` (a folder or a
        worktree / submodule file); remembered per folder."""
        if directory in self._repo_roots:
            return self._repo_roots[directory]
        found: Path | None = None
        for d in (directory, *directory.parents):
            if d in self._repo_roots:
                found = self._repo_roots[d]
                break
            try:
                if (d / ".git").exists():
                    found = d
                    break
            except OSError:
                break
        self._repo_roots[directory] = found
        return found

    def key_of(self, path: str, removed: Iterable[str], added: Iterable[str]) -> str:
        return hunk_key(path, tuple(removed), tuple(added))

    # -- states ----------
    async def state(self, project: str) -> ReviewState:
        """The state of ``project``, loaded once (on a worker thread)."""
        with self._lock:
            st = self._states.get(project)
        if st is not None:
            return st
        return await asyncio.to_thread(self.load, project)

    def load(self, project: str) -> ReviewState:
        """Blocking :meth:`state`: never on the GUI thread."""
        with self._load_lock:
            with self._lock:
                st = self._states.get(project)
            if st is None:
                try:
                    st = self.store.load(project)
                except StoreUnreadable as e:
                    log.warning(
                        "review state: %s cannot be read; marks of this project are not "
                        "saved in this session (%s)",
                        project,
                        e,
                    )
                    st = ReviewState()
                    with self._lock:
                        self._readonly.add(project)
                with self._lock:
                    st = self._states.setdefault(project, st)
            return st

    def loaded(self, project: str) -> ReviewState | None:
        with self._lock:
            return self._states.get(project)

    def marked(self, project: str, keys: Collection[str], now: float | None = None) -> list[bool]:
        """Which of ``keys`` are marked (the state must be loaded). Marks seen again are
        kept alive (:meth:`ReviewState.seen`)."""
        with self._lock:
            st = self._states.get(project)
            if st is None:
                return [False] * len(keys)
            out = [k in st for k in keys]
            if st.seen((k for k, m in zip(keys, out, strict=True) if m), now or self.clock()):
                self._schedule(project)
            return out

    def counts(self, project: str, keys: Collection[str]) -> tuple[int, int]:
        """``(reviewed, total)`` of ``keys`` (the state must be loaded)."""
        with self._lock:
            st = self._states.get(project)
            return (st.count(keys) if st is not None else 0, len(keys))

    def set_reviewed(self, project: str, path: str, keys: Collection[str], value: bool) -> int:
        """Mark (``value``) or unmark ``keys`` of file ``path``: the number that changed.
        Done in memory at once, saved on the worker thread. Any thread; the state must
        have been loaded (a diff shows hunks only after :meth:`state`)."""
        with self._lock:
            st = self._states.get(project)
            if st is None:
                raise ValueError("The reviewed state is not loaded yet")
            dead = self._removed.setdefault(project, set())
            if value:
                n = st.mark_all(keys, path, self.clock())
                dead.difference_update(keys)
            else:
                n = st.unmark_all(keys)
                dead.update(keys)
            if n or st.dirty:
                self._schedule(project)
        if n and self.changed is not None:
            self.changed()
        return n

    def prune(self, project: str, live: Collection[str]) -> int:
        """Drop the marks of ``project`` whose key is not in ``live`` — only for a caller
        that knows the keys of *every* current diff (nothing calls it on its own)."""
        with self._lock:
            st = self._states.get(project)
            gone = [k for k in st if k not in live] if st is not None else []
            n = st.prune(live) if st is not None else 0
            self._removed.setdefault(project, set()).update(gone)
            if n:
                self._schedule(project)
            return n

    # -- saving ----------
    def _schedule(self, project: str) -> None:
        with self._lock:
            if project in self._pending:
                return
            self._pending.add(project)
            if self._pool is None:
                self._pool = ThreadPoolExecutor(1, thread_name_prefix="review-state")
            pool = self._pool
        try:
            pool.submit(self._save, project)
        except RuntimeError:  # shut down
            with self._lock:
                self._pending.discard(project)

    def _save(self, project: str) -> None:
        """Worker thread. Merges with the file on disk first (another editor process may
        have saved marks): the union, the newer time wins, what this process unmarked since
        its last save stays removed. Marks the other process added are not read into this
        process's memory (they show next session); one this process loaded and the other
        unmarked comes back when this one saves — documented limitation."""
        with self._lock:
            self._pending.discard(project)
            st = self._states.get(project)
            if st is None or not st.dirty or project in self._readonly:
                return
            st.dirty = False
            mine = st.items()
            dead = set(self._removed.get(project, ()))
        try:
            merged = self.store.read(project) or ReviewState()
            for k in dead:
                merged.unmark(k)
            for k, m in mine:
                merged.adopt(k, m)
            merged.prune_age(self.clock())
            merged.cap(MAX_MARKS)
            self.store.save(project, merged)
        except Exception:
            log.exception("review state: saving %s failed", project)
            with self._lock:
                st.dirty = True
            return
        with self._lock:  # saved: those tombstones are done
            self._removed.setdefault(project, set()).difference_update(dead)

    def flush(self, timeout: float = FLUSH_WAIT_S) -> bool:
        """Save what is pending, through the worker (never two saves of a project at once),
        waiting at most ``timeout`` s. False (logged) when it did not finish."""
        with self._lock:
            projects = [p for p, st in self._states.items() if st.dirty]
            if projects and self._pool is None:
                self._pool = ThreadPoolExecutor(1, thread_name_prefix="review-state")
            pool = self._pool
        if pool is None:
            return True
        try:
            futures = [pool.submit(self._save, p) for p in projects]
            futures.append(pool.submit(lambda: None))  # behind every queued save
        except RuntimeError:
            return True
        _done, not_done = wait_futures(futures, timeout=timeout)
        if not_done:
            log.warning("review state: the last saves did not finish within %.0f s", timeout)
            return False
        return True

    def shutdown(self) -> None:
        self.flush()
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)


def _real(path: str | os.PathLike[str]) -> Path:
    """``path`` as spelt on disk (symlinks resolved); a missing file keeps its name under
    its resolved folder."""
    p = Path(path)
    try:
        if p.exists():
            return Path(os.path.realpath(p))
        return Path(os.path.realpath(p.parent)) / p.name
    except OSError:
        return p
