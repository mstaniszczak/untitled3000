"""The diff source of a local history version (``docs/dev/local-history.md``): the stored
version (left, read-only) against the file's current text (right: the live buffer text of
the tab that has it open, else the file on disk). Nothing here imports wx.

The tab shows it like a git diff (``DiffSource`` of ``sources.py``): ``DIFF: main.py
(history 12:41)``. ``buffer_text`` is set by the UI on the GUI thread (``ui/history/``)
before every refresh — a source never touches a widget — and ``None`` means "the file is
not open: read the disk". Hunks and selected lines are restored one by one through the row
operation ``restore`` (:meth:`HistoryVersion.apply_rows`, ``history.restore_hunk``); the
whole version by ``history.restore_version``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from untitled3000.core import history_ui
from untitled3000.core.diffdoc import DiffDocument, from_texts
from untitled3000.core.gitdiff import FileDiff
from untitled3000.core.hunk_restore import STALE, restore_rows, unified_text
from untitled3000.core.paths import path_key
from untitled3000.core.textfile import decode_bytes
from untitled3000.ui.diffview.sources import BufferEdit, Loaded, _read, caps

if TYPE_CHECKING:
    from untitled3000.services.local_history import Entry, LocalHistory


class HistoryVersion:
    """One stored version of one file ↔ the file's current text."""

    kind = "history"
    live = True

    def __init__(
        self,
        history: LocalHistory,
        path: Path,
        entry: Entry,
        buffer_text: str | None = None,
    ) -> None:
        self.history = history
        self.file = path
        self.entry = entry
        self.path = path.name  # the title / page show the name (the file need not be in a repo)
        #: the live text of the file's open tab, kept up to date by the UI (GUI thread)
        self.buffer_text = buffer_text
        #: returns the live text of the file's open tab (None: not open); GUI thread only
        self.buffer_provider: Callable[[], str | None] | None = None
        self.fallback = "system"

    def sync_buffer(self) -> None:
        """Take the buffer's current text (call on the GUI thread, before a refresh)."""
        if self.buffer_provider is not None:
            self.buffer_text = self.buffer_provider()

    @property
    def key(self) -> tuple[str, ...]:
        return (self.kind, path_key(self.file), self.entry.id)

    def suffix(self) -> str:
        return history_ui.history_title_suffix(self.entry.time_ms)

    def label(self) -> str:
        e = self.entry
        return (
            f"Local history: {history_ui.format_time(e.time_ms)} "
            f"({history_ui.reason_label(e.reason)}) → current text"
        )

    def worktree_path(self) -> Path | None:
        return self.file

    async def _texts(self, fallback: str) -> tuple[str, str | None]:
        data = await self.history.read(self.entry.id)
        if data is None:
            raise RuntimeError("The stored version is not available any more")
        info = self.entry.encoding_info
        if info and info.get("encoding"):
            old = history_ui.decode_version(data, info)
        else:  # a snapshot without encoding info: detect like the editor does
            old = decode_bytes(data, fallback)[0].lstrip("\ufeff")
        new = self.buffer_text
        if new is None:
            disk = await _read(self.file)
            new = history_ui.decode_version(disk, info) if disk is not None else None
        if new is not None:
            old = history_ui.text_for_buffer(old, new)
        return old, new

    async def load(self, *, encoding: str | None, fallback: str) -> Loaded:
        old, new = await self._texts(fallback)
        facts = {"path": self.path, "oldPath": None, "status": "M", "binary": False}
        info = self.entry.encoding_info
        return Loaded(
            old,
            new,
            None,
            str((info or {}).get("encoding") or "utf-8"),  # as ``decode_version``
            facts,
            caps(openInEditor=new is not None, restore=True),
            computed=True,
            detail=self.label(),
        )

    async def patch_text(self) -> str:
        """The diff as unified text: the text fallback's tab (no web view). Its hunks are the
        diff view's hunks (``unified_text`` of the same document), so a caret in hunk ``k``
        of that tab is hunk ``k`` for :meth:`apply_rows`."""
        old, new = await self._texts(self.fallback)
        when = history_ui.format_time(self.entry.time_ms)
        return await asyncio.to_thread(
            lambda: unified_text(
                from_texts(old, new), f"{self.path} (history {when})", f"{self.path} (current)"
            )
        )

    async def apply(
        self, op: str, selection: dict[int, Collection[int] | None] | None, fd: FileDiff | None
    ) -> str:
        raise ValueError(
            "A history version has nothing to stage: use Restore (hunk / lines) or "
            "Local History: Restore This Version"
        )

    async def apply_rows(
        self, op: str, doc: DiffDocument, loaded: Loaded, rows: Sequence[int]
    ) -> BufferEdit:
        """``restore``: the buffer's text with the changed rows among ``rows`` put back the
        way the stored version had them (``core.hunk_restore.restore_rows``)."""
        if op != "restore":
            raise ValueError(f"Cannot {op} a history version")
        try:
            text = await asyncio.to_thread(
                restore_rows, loaded.old_text, loaded.new_text, doc, rows
            )
        except ValueError as e:
            if str(e) == STALE:
                raise ValueError("The diff changed - try again") from e
            raise
        n = len(rows)
        when = history_ui.short_time(self.entry.time_ms)
        return BufferEdit(
            self.file,
            text,
            # a missing file is the empty text: a file or tab that appears before the edit
            # is applied is refused, not overwritten
            "" if loaded.new_text is None else loaded.new_text,
            f"Restored {n} line{'s' if n != 1 else ''} of {self.path} from {when} "
            "(Undo reverts it; Save writes it)",
        )
