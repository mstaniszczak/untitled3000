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
        data = load_json(self.path(project), max_bytes=MAX_FILE_BYTES, max_depth=MAX_DEPTH)
        state = ReviewState.from_json(data) if data is not None else None
        if state is None:
            if data is not None:  # valid JSON, not a state of ours: keep it
                quarantine(self.path(project), "not a review state")
            return ReviewState()
        state.prune_age(self.clock())
        state.cap(MAX_MARKS)
        return state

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
        self._pool: ThreadPoolExecutor | None = None
        self._load_lock = threading.Lock()

    @property
    def clock(self) -> Callable[[], float]:
        return self.store.clock

    # -- where a file belongs ----------
    def locate(self, worktree: Path | None, fallback: str) -> tuple[str, str]:
        """``(project id, path relative to the project root)`` of a diff's file: the file
        on disk under the deepest open project root; without one the id of "no project" and
        the source's own ``fallback`` path."""
        if worktree is not None:
            try:
                roots = list(self._roots())
                root = hp.project_for(worktree, roots)
                if root is not None:
                    rel = rel_under(str(worktree), root)
                    if rel:
                        return hp.project_id(root), norm_path(rel)
            except Exception:
                log.exception("review state: locating %s failed", worktree)
        return hp.NOPROJECT_ID, norm_path(fallback)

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
                st = self.store.load(project)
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
            n = st.mark_all(keys, path, self.clock()) if value else st.unmark_all(keys)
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
            n = st.prune(live) if st is not None else 0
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
        with self._lock:
            self._pending.discard(project)
            st = self._states.get(project)
            if st is None or not st.dirty:
                return
            st.dirty = False
            snapshot = ReviewState.from_json(st.to_json())
        if snapshot is None:
            return
        try:
            self.store.save(project, snapshot)
        except Exception:
            log.exception("review state: saving %s failed", project)
            with self._lock:
                st.dirty = True

    def flush(self) -> None:
        """Save what is pending now (blocking: tests, shutdown)."""
        with self._lock:
            pool = self._pool
            projects = [p for p, st in self._states.items() if st.dirty]
        if pool is not None:
            pool.submit(lambda: None).result(timeout=30)  # the queue drained
        for p in projects:
            self._save(p)

    def shutdown(self) -> None:
        self.flush()
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=True)
