"""The recorder: the one small door the editor's hooks (and a later agent review) use to put
versions into the local history (wx-free).

* Everything is **fire and forget** and **never raises**: a store problem is logged, a save
  is never slowed down or failed by it. Calls are cheap on any thread — the work (encoding,
  reading a file, the store) runs on the async runtime and the history's writer thread.
* **A save, a git discard and a reload never wait on the store** (not on opening it, a
  query or a lock): where the content *before* the operation is needed, the caller reads
  the file itself (:meth:`prior_disk`, :meth:`snapshot_before_revert`: one bounded file
  read) and hands the bytes over; whether they are new is decided later, on the history's
  writer thread (a snapshot with the same bytes as the file's newest version is skipped).
* :meth:`record` is the generic call (``path``, bytes, ``reason``, optional
  ``checkpoint_id``); the rest are the editor's hook helpers built on it.
* :meth:`prior_disk` is the one **blocking** helper (a file read, bounded by
  ``history.max_file_kb``); it is meant for a worker thread only (the save's write runs in
  one).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import threading
import time
from collections.abc import Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from untitled3000.core import agent_changes as ac
from untitled3000.core import history_ui
from untitled3000.core.textfile import TextFormat, encode_text
from untitled3000.services.local_history.service import LocalHistory

log = logging.getLogger(__name__)

type Submit = Callable[[Coroutine[Any, Any, Any]], Any]


def _read_limited(path: Path, max_bytes: int) -> bytes | None:
    """The bytes of ``path`` (blocking), ``None`` when it is missing, unreadable, empty or
    over ``max_bytes``."""
    try:
        size = path.stat().st_size
        if size <= 0 or size > max_bytes:
            return None
        return path.read_bytes()
    except OSError:
        return None


@dataclass(frozen=True, slots=True)
class CheckpointResult:
    """What :meth:`HistoryRecorder.checkpoint_files` kept: ``saved`` paths are restorable
    from local history (entries of ``checkpoint_id``); ``skipped`` ones have no version to
    keep (missing, empty, binary, over ``history.max_file_kb``, excluded by
    ``history.exclude``); ``enabled`` False: history is off and nothing was kept."""

    checkpoint_id: str
    saved: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    enabled: bool = True


class CheckpointError(Exception):
    """A file that should have been kept could not be written to local history."""


class HistoryRecorder:
    def __init__(self, history: LocalHistory, submit: Submit) -> None:
        """``submit(coro)`` schedules a coroutine on the async runtime (thread-safe)."""
        self.history = history
        self._submit = submit
        self._pending: set[concurrent.futures.Future[Any]] = set()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ plumbing

    def _fire(self, coro: Coroutine[Any, Any, Any]) -> None:
        try:
            fut = self._submit(coro)
        except Exception:  # runtime stopped (exit): history is best effort
            coro.close()
            log.debug("local history: not recorded (runtime stopped)")
            return
        if isinstance(fut, concurrent.futures.Future):
            with self._lock:
                self._pending.add(fut)
            fut.add_done_callback(self._forget)

    def _forget(self, fut: concurrent.futures.Future[Any]) -> None:
        with self._lock:
            self._pending.discard(fut)

    def drain(self, timeout: float) -> bool:
        """Wait at most ``timeout`` seconds for the recordings asked for so far — at exit,
        before the runtime cancels its tasks and the process ends, so the last save (a
        sync save while closing) is kept. True: all done. Never raises."""
        with self._lock:
            pending = list(self._pending)
        if not pending:
            return True
        try:
            _done, late = concurrent.futures.wait(pending, timeout=max(0.0, timeout))
        except Exception:
            log.exception("local history: waiting for recordings failed")
            return False
        if late:
            log.warning("local history: %d recording(s) not finished at exit", len(late))
        return not late

    @property
    def enabled(self) -> bool:
        try:
            return self.history._limits().enabled
        except Exception:
            return False

    @property
    def max_file_bytes(self) -> int:
        """``history.max_file_kb`` in bytes (0 when unknown: nothing is worth copying)."""
        try:
            return self.history._limits().max_file_bytes
        except Exception:
            return 0

    async def _safe(self, work: Callable[[], Coroutine[Any, Any, Any]]) -> None:
        try:
            await work()
        except Exception:
            log.exception("local history: recording failed")

    # ------------------------------------------------------------------ generic

    def record(
        self,
        path: str | os.PathLike[str],
        data: bytes,
        reason: str,
        *,
        checkpoint_id: str | None = None,
        encoding_info: Mapping[str, Any] | None = None,
    ) -> None:
        """Keep ``data`` as a new version of ``path`` (any thread; returns at once)."""
        if not self.enabled and checkpoint_id is None:
            return

        async def work() -> None:
            await self.history.snapshot(
                path, data, reason, checkpoint_id=checkpoint_id, encoding_info=encoding_info
            )

        self._fire(self._safe(work))

    async def snapshot_disk(
        self,
        path: str | os.PathLike[str],
        reason: str,
        *,
        encoding_info: Mapping[str, Any] | None = None,
    ) -> None:
        """Keep what is on disk at ``path`` now (for code already on the runtime: reads the
        file off the loop). Missing / over-size files are skipped. Never raises."""
        try:
            limits = self.history._limits()
            if not limits.enabled:
                return
            data = await asyncio.to_thread(_read_limited, Path(path), limits.max_file_bytes)
            if data is not None:
                await self.history.snapshot(path, data, reason, encoding_info=encoding_info)
        except Exception:
            log.exception("local history: recording the file on disk failed")

    async def snapshot_before_revert(self, path: str | os.PathLike[str]) -> None:
        """The file as it is on disk, about to be thrown away (git discard): ``revert``.
        Waits only for reading the file (bounded by ``history.max_file_kb``); the store
        keeps the bytes afterwards, so a slow or broken store never holds the discard.
        Never raises."""
        try:
            limits = self.history._limits()
            if not limits.enabled:
                return
            data = await asyncio.to_thread(_read_limited, Path(path), limits.max_file_bytes)
        except Exception:
            log.exception("local history: reading the file before a discard failed")
            return
        if data is not None:
            self.record(path, data, history_ui.REVERT)

    async def checkpoint_files(
        self, paths: Iterable[str | os.PathLike[str]], reason: str = history_ui.REVERT
    ) -> CheckpointResult:
        """Keep the content on disk of every file of ``paths`` as one checkpoint (for a
        ``git reset --hard``: the files about to be overwritten) and wait until the store has
        it. Files with nothing to keep are ``skipped``; a file that should be kept but could
        not be written raises :class:`CheckpointError` (the caller must not go on)."""
        cid = ac.new_checkpoint_id(int(time.time() * 1000))
        try:
            limits = self.history._limits()
        except Exception as e:
            raise CheckpointError(f"local history is not available: {e}") from e
        if not limits.enabled:
            return CheckpointResult(cid, enabled=False)
        saved: list[str] = []
        skipped: list[str] = []
        for path in paths:
            name = os.fspath(path)
            data = await asyncio.to_thread(_read_limited, Path(path), limits.max_file_bytes)
            if data is None:
                skipped.append(name)
                continue
            try:
                sid = await self.history.snapshot(path, data, reason, checkpoint_id=cid)
                why = (
                    None
                    if sid is not None
                    else self.history.store_for(path).skip_reason(
                        path, data, limits, self.history._spec_for(limits)
                    )
                )
            except Exception as e:
                log.exception("local history: the checkpoint of %s failed", name)
                raise CheckpointError(f"{name}: {e}") from e
            if sid is not None:
                saved.append(name)
            elif why is not None:
                skipped.append(name)
            else:
                raise CheckpointError(f"{name}: local history could not write it")
        return CheckpointResult(cid, tuple(saved), tuple(skipped))

    def record_disk(
        self,
        path: str | os.PathLike[str],
        reason: str,
        *,
        encoding_info: Mapping[str, Any] | None = None,
    ) -> None:
        """:meth:`snapshot_disk`, fire and forget from any thread."""
        if self.enabled:
            self._fire(self.snapshot_disk(path, reason, encoding_info=encoding_info))

    # ------------------------------------------------------------------ the editor's hooks

    def prior_disk(self, path: Path) -> bytes | None:
        """**Blocking (worker thread only).** The content a save is about to overwrite (one
        file read, ``None`` when history is off or the file is missing, empty or over
        ``history.max_file_kb``). The store is **not** asked: :meth:`record_saved` hands
        the bytes to it, and it keeps them only when they differ from the file's newest
        version (so the first edit of a file, or a change made outside the editor, can be
        undone from the history). Never raises."""
        try:
            limits = self.history._limits()
            if not limits.enabled:
                return None
            return _read_limited(path, limits.max_file_bytes)
        except Exception:
            log.exception("local history: reading the previous content failed")
            return None

    def record_saved(
        self,
        path: Path,
        payload: str | bytes,
        fmt: TextFormat,
        prior: bytes | None = None,
    ) -> None:
        """After a successful write: the saved bytes (``payload`` is what was written: bytes
        as they are, text encoded with ``fmt``), after ``prior`` (the content the save
        replaced, :meth:`prior_disk`; skipped by the store when it is already the file's
        newest version) — in that order. Any thread; returns at once."""
        if not self.enabled:
            return
        info = history_ui.encoding_info_of(fmt)

        async def work() -> None:
            data = (
                payload
                if isinstance(payload, bytes)
                else await asyncio.to_thread(encode_text, payload, fmt)
            )
            if prior is not None:
                await self.history.snapshot(path, prior, history_ui.SAVE, encoding_info=info)
            await self.history.snapshot(path, data, history_ui.SAVE, encoding_info=info)

        self._fire(self._safe(work))

    def record_reload(
        self,
        path: Path,
        buffer_text: str | bytes | None,
        fmt: TextFormat,
        buffer_fmt: TextFormat | None = None,
    ) -> None:
        """An outside change is about to replace the buffer: keep the buffer's content
        (``buffer_text``, dirty or clean; bytes = already encoded; ``buffer_fmt`` its
        format; None = not copied, e.g. too big) — the store skips it when it is already
        the file's newest version, so a clean buffer adds a version only when the history
        did not have its text (a file opened and never saved from the editor) — then the
        new disk content read with ``fmt`` (``reload``), in that order. Any thread; returns
        at once."""
        if not self.enabled:
            return
        info = history_ui.encoding_info_of(fmt)
        bfmt = buffer_fmt or fmt
        binfo = history_ui.encoding_info_of(bfmt)

        async def work() -> None:
            if buffer_text is not None:
                try:
                    data = (
                        buffer_text
                        if isinstance(buffer_text, bytes)
                        else await asyncio.to_thread(encode_text, buffer_text, bfmt)
                    )
                except UnicodeError:
                    data = None  # not representable in the file's encoding: skip
                if data is not None:
                    await self.history.snapshot(path, data, history_ui.RELOAD, encoding_info=binfo)
            await self.snapshot_disk(path, history_ui.RELOAD, encoding_info=info)

        self._fire(self._safe(work))
