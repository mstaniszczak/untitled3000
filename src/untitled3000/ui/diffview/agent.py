"""The diff source of the agent changes review (``docs/dev/agent-changes.md``): a file's
content at a checkpoint (left, read-only) against its current text (right: the live buffer
of the tab that has it open, else the file on disk). Nothing here imports wx.

The tab is titled like the other sources: ``DIFF: main.py (agent 14:02)``. Per hunk / per
selected lines (row operations, ``docs/dev/diffview.md``):

* ``keep`` (*Accept hunk / lines*): the new baseline is the old text with the chosen rows
  taken from the current text (``core.agent_review.accepted_baseline``) →
  ``AgentChanges.accept``; nothing in the file changes (``BufferEdit.text`` None);
* ``undo`` (*Revert hunk / lines*): ``revert_plan`` with the bytes about to be overwritten
  must say ``write``; the current text with the chosen rows put back from ``plan.data``
  (``core.hunk_restore.restore_rows``) goes where *Revert File* puts a whole file: a file
  **open in a tab** changes in its buffer — one undo step, not saved; a file that is
  **not open** is written on disk at once (the bytes it replaces kept in the local history
  first; no copy possible → one question), so the agent, git and the list see the revert
  without a tab being opened and saved (``BufferEdit.text`` None: nothing for the host
  to put into a buffer).

**A turn** (``until`` given: the checkpoint where the agent stopped, ``core.agent_turns``): the
tab shows the file at the turn's start against the file at its end (``target_bytes``; the
disk when nothing recorded a later content). It is a range, never "now": the open buffer is
ignored, the tab does not follow later edits, and *Accept* / *Revert* of hunks and lines are
refused — an accept would change the baseline at the turn's start, a revert would put the
start's content over everything that came after the turn.

Both sides are decoded with one format (``core.agent_review.text_format``: the open tab's,
else detected from the bytes like the editor opens a file) and a baseline is encoded with
it. ``buffer_text`` / ``buffer_fmt`` are set on the GUI thread (``sync_buffer``) before
every refresh — a source never touches a widget.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core import agent_review as ar
from untitled3000.core import history_ui
from untitled3000.core.diffdoc import DiffDocument, from_texts
from untitled3000.core.gitdiff import FileDiff
from untitled3000.core.hunk_restore import STALE, restore_rows, unified_text
from untitled3000.core.paths import path_key
from untitled3000.core.review.annotations import FileTexts
from untitled3000.core.textfile import TextFormat, write_bytes_file
from untitled3000.ui.agent_changes import work
from untitled3000.ui.diffview.sources import BufferEdit, Loaded, _read, caps

if TYPE_CHECKING:
    from untitled3000.core.agent_changes import Change, Checkpoint
    from untitled3000.services.agent_changes import AgentChanges

log = logging.getLogger(__name__)

STATUS = {"added": "A", "modified": "M", "deleted": "D"}
CHANGED = "The diff changed - try again"
TURN_READ_ONLY = (
    'A turn is a range between two checkpoints: choose "since" a checkpoint in the Agent '
    "changes list to accept or revert"
)
NOT_EXACT = "This file's content cannot be shown as text exactly: accept the whole file"
NOT_EXACT_REVERT = "This file's content cannot be shown as text exactly: revert the whole file"
#: the other changed files a Python file's load reads for the review assist (code moved
#: across files): at most this many Python files, this many bytes (both sides) in total
OTHER_FILES = 20
OTHER_BYTES = 1_000_000
PYTHON = (".py", ".pyi", ".pyw")


def _round_trips(data: bytes | None, text: str | None, fmt: TextFormat) -> bool:
    if data is None or text is None:
        return True
    try:
        return ar.encode(text, fmt) == data
    except UnicodeError:
        return False


class AgentDiff:
    """One file of the agent changes review: its content at ``checkpoint`` ↔ now."""

    kind = "agent"
    live = True

    def __init__(
        self,
        store: AgentChanges,
        change: Change,
        checkpoint: Checkpoint,
        until: Checkpoint | None = None,
    ) -> None:
        self.store = store
        self.change: Change | None = change
        self.checkpoint = checkpoint
        self.until = until  # a turn's end: the tab shows the range, read-only
        self.live = until is None  # a turn is over: nothing in it changes with the file
        self.file = Path(change.path)
        self.path = self.file.name
        self.buffer_text: str | None = None
        self.buffer_fmt: TextFormat | None = None
        #: ``() -> (text, fmt)`` of the file's open tab (None: not open); GUI thread only
        self.buffer_provider: Callable[[], tuple[str, TextFormat] | None] | None = None
        #: asks the user (GUI) from the runtime; None: the question is answered "no"
        self.confirm: Callable[[str], Awaitable[bool]] | None = None
        #: the local history: keeps what a revert written on disk replaces (None: no copy)
        self.history: work.Backup | None = None
        #: called (from the runtime) after an accept / revert changed the review's state
        self.on_changed: Callable[[], None] | None = None
        self.fallback = "system"
        self.note = ""  # why the left side is unknown (shown in the detail line)
        self.exact = True  # the last load's bytes decode / encode back exactly
        #: the changes of the range the Agent changes list shows (the pane's own listing,
        #: ``AgentReview.sync_listed``; empty: none known): where :meth:`_others` takes the
        #: other files from — this source asks the store for its own file only
        self.listed: tuple[Change, ...] = ()

    def sync_buffer(self) -> None:
        """Take the buffer's current text and format (GUI thread, before a refresh)."""
        if self.buffer_provider is not None:
            got = self.buffer_provider()
            self.buffer_text, self.buffer_fmt = got if got is not None else (None, None)

    @property
    def key(self) -> tuple[str, ...]:
        key = (self.kind, path_key(self.file), self.checkpoint.id)
        return (*key, self.until.id) if self.until is not None else key

    def suffix(self) -> str:
        if self.until is not None:
            return "turn " + history_ui.short_time(self.checkpoint.time_ms)
        return "agent " + history_ui.short_time(self.checkpoint.time_ms)

    def label(self) -> str:
        if self.until is not None:
            end = history_ui.short_time(self.until.time_ms)
            text = f"Agent changes: this turn, {ar.checkpoint_text(self.checkpoint)} → {end}"
            return f"{text} ({self.note})" if self.note else text
        text = f"Agent changes: {ar.checkpoint_text(self.checkpoint)} → current text"
        return f"{text} ({self.note})" if self.note else text

    def worktree_path(self) -> Path | None:
        return self.file

    @property
    def checkpoint_id(self) -> str | None:
        """The checkpoint this diff starts at; None for a turn (``until``): its new side is
        not "now" (``DiffFacts.checkpoint``)."""
        return self.checkpoint.id if self.until is None else None

    @property
    def agent_range(self) -> tuple[str, str | None]:
        """``(checkpoint the diff starts at, turn end or None)``: what a review thread made
        here is anchored to."""
        return self.checkpoint.id, self.until.id if self.until is not None else None

    # -- texts ------------------------------------------------------------------------------
    async def _current(self) -> tuple[bytes | None, str | None]:
        """``(bytes now, buffer text)``: the open tab's text encoded, else the disk."""
        text, fmt = self.buffer_text, self.buffer_fmt
        if text is not None and fmt is not None:
            try:
                return await asyncio.to_thread(ar.encode, text, fmt), text
            except UnicodeError:  # not representable: the disk is what would be replaced
                return await _read(self.file), text
        return await _read(self.file), None

    async def _fresh(self, now: bytes | None) -> Change | None:
        """The file's change listed again with ``now`` as its current content (None: no
        change any more — accepted, reverted, changed back)."""
        cs = await self.store.changes(self.checkpoint, current={self.file: now}, paths=[self.file])
        key = path_key(self.file)
        self.change = next((c for c in cs.changes if path_key(c.path) == key), None)
        return self.change

    async def _range_texts(self) -> tuple[str | None, str | None, TextFormat, Change | None]:
        """A turn: the file at its start and at its end — no buffer, no "now"."""
        assert self.until is not None
        cs = await self.store.changes(self.checkpoint, until=self.until, paths=[self.file])
        key = path_key(self.file)
        change = self.change = next((c for c in cs.changes if path_key(c.path) == key), None)
        self.note, self.exact = "", False  # nothing is accepted or reverted from a turn
        if change is None:  # the turn did not change it (any more)
            now = await _read(self.file)
            fmt = ar.text_format(now, None, self.fallback, None)
            text = None if now is None else ar.decode(now, fmt)
            return text, text, fmt, None
        before = await self.store.pre_image_bytes(change)
        after = await work.end_bytes(self.store, change)
        fmt = ar.text_format(after, before, self.fallback, None)
        old = None if before is None else ar.decode(before, fmt)
        new = None if after is None else ar.decode(after, fmt)
        if after is None and change.target is not None and change.target.exists is not False:
            old, new = None, None  # recorded, but cannot be read now: show why, not a deletion
            self.note = "the file's content at the end of the turn is no longer available"
        elif before is None:
            self.note = ar.before_missing(
                change, before, read_failed=work.read_failed(self.store, change)
            )
            old = None
        if old is not None and new is not None:
            old = history_ui.text_for_buffer(old, new)
        return old, new, fmt, change

    async def _texts(self) -> tuple[str | None, str | None, TextFormat, Change | None]:
        if self.until is not None:
            return await self._range_texts()
        now, buffer_text = await self._current()
        change = await self._fresh(now)
        before = await self.store.pre_image_bytes(change) if change is not None else None
        fmt = ar.text_format(now, before, self.fallback, self.buffer_fmt)
        new = (
            buffer_text
            if buffer_text is not None
            else (None if now is None else ar.decode(now, fmt))
        )
        self.note = ""
        if change is None:
            old = new  # nothing left to review
        elif before is not None:
            old = ar.decode(before, fmt)
        else:
            old = None
            # unknown / gone: not "did not exist" (load shows no rows, only the reason)
            self.note = ar.before_missing(
                change, before, read_failed=work.read_failed(self.store, change)
            )
        # both sides decode and encode back to the same bytes: a per-hunk accept can build
        # an exact baseline (a lossy or unrepresentable text cannot)
        self.exact = _round_trips(before, old, fmt) and (
            buffer_text is not None or _round_trips(now, new, fmt)
        )
        if old is not None and new is not None:
            old = history_ui.text_for_buffer(old, new)
        return old, new, fmt, change

    async def load(self, *, encoding: str | None, fallback: str) -> Loaded:
        old, new, fmt, change = await self._texts()
        exact = change is not None and (change.pre_image.exists is False or old is not None)
        status = STATUS.get(change.kind, "M") if change is not None else "M"
        facts: dict[str, Any] = {
            "path": self.path,
            "oldPath": None,
            "status": status,
            "binary": False,
        }
        if self.note:
            # the left side is missing: no rows (never the whole file as added), the reason
            # in the page's head (``build``, diff.js ``renderHead``)
            facts["unavailable"] = f"Not compared: {self.note}."
        # the other files are for the semantic annotations only: they are read after the
        # diff is shown (``Loaded.others_later``, awaited by the annotation channel)
        later = self._others if self.file.suffix.lower() in PYTHON else None
        return Loaded(
            old,
            new,
            None,
            fmt.encoding,
            facts,
            caps(
                openInEditor=new is not None,
                keep=exact and self.until is None,
                undo=exact and self.until is None and change is not None and change.revertible,
            ),
            computed=True,
            detail=self.label(),
            others_later=later,
        )

    async def _others(self) -> tuple[FileTexts, ...]:
        """The other Python files of the listed changes (:attr:`listed`) with their checkpoint and
        current texts (disk), within :data:`OTHER_FILES` / :data:`OTHER_BYTES`; a file whose
        checkpoint content is unknown or that cannot be read is left out."""
        out: list[FileTexts] = []
        budget = OTHER_BYTES
        key = path_key(self.file)
        candidates = [
            c
            for c in self.listed
            if path_key(c.path) != key and Path(c.path).suffix.lower() in PYTHON
        ]
        await work.prefetch(self.store, candidates[:OTHER_FILES])
        for c in candidates:
            if len(out) >= OTHER_FILES or budget <= 0:
                break
            path = Path(c.path)
            try:
                before = await self.store.pre_image_bytes(c)
                if before is None and c.pre_image.exists is not False:
                    continue  # unknown or gone: not "did not exist"
                now = await (work.end_bytes(self.store, c) if self.until else _read(path))
                size = len(before or b"") + len(now or b"")
                if size > budget:
                    continue
                fmt = ar.text_format(now, before, self.fallback, None)
                old = None if before is None else ar.decode(before, fmt)
                new = None if now is None else ar.decode(now, fmt)
            except OSError, UnicodeError, ValueError:
                continue
            budget -= size
            out.append(FileTexts(str(path), old, new))
        return tuple(out)

    async def patch_text(self) -> str:
        old, new, _fmt, _change = await self._texts()
        if self.note:  # the left side is missing: never the whole file as added
            return f"Not compared: {self.note}.\n"
        when = history_ui.short_time(self.checkpoint.time_ms)
        right = "end of the turn" if self.until is not None else "current"
        return await asyncio.to_thread(
            lambda: unified_text(
                from_texts(old, new), f"{self.path} (checkpoint {when})", f"{self.path} ({right})"
            )
        )

    async def apply(
        self, op: str, selection: dict[int, Collection[int] | None] | None, fd: FileDiff | None
    ) -> str:
        raise ValueError("An agent change has nothing to stage: use Accept or Revert")

    # -- row operations ---------------------------------------------------------------------
    async def apply_rows(
        self, op: str, doc: DiffDocument, loaded: Loaded, rows: Sequence[int]
    ) -> BufferEdit:
        if self.until is not None:
            raise ValueError(TURN_READ_ONLY)
        if op == "keep":
            return await self._accept_rows(doc, loaded, rows)
        if op == "undo":
            return await self._revert_rows(doc, loaded, rows)
        raise ValueError(f"Cannot {op} an agent change")

    def _changed(self) -> None:
        if self.on_changed is not None:
            self.on_changed()

    async def _tab_is_saved(self) -> bool:
        """The open tab's text is what is on disk (encoded with its format)."""
        text, fmt = self.buffer_text, self.buffer_fmt
        if text is None or fmt is None:
            return True
        disk = await _read(self.file)
        try:
            return await asyncio.to_thread(ar.encode, text, fmt) == disk
        except UnicodeError:
            return False

    async def _accept_rows(
        self, doc: DiffDocument, loaded: Loaded, rows: Sequence[int]
    ) -> BufferEdit:
        old, new, fmt, change = await self._texts()
        if change is None:
            raise ValueError("Nothing left to accept in this file")
        if old != loaded.old_text or new != loaded.new_text:
            raise ValueError(CHANGED)
        if not self.exact:
            raise ValueError(NOT_EXACT)
        if self.buffer_text is not None and not await self._tab_is_saved():
            # the right side is the tab's text: a baseline of it would accept edits that are
            # not on disk (Accept File takes the disk's bytes instead)
            raise ValueError(ar.DIRTY_TAB)
        try:
            baseline = await asyncio.to_thread(ar.accepted_baseline, old, new, doc, rows)
            data = None if baseline is None else await asyncio.to_thread(ar.encode, baseline, fmt)
        except UnicodeError as e:
            raise ValueError(NOT_EXACT) from e
        except ValueError as e:
            raise ValueError(CHANGED if str(e) == STALE else str(e)) from e
        ok = await self.store.accept(
            self.checkpoint, change.path, data, encoding_info=ar.encoding_info(fmt)
        )
        if not ok:
            raise ValueError("The change was not accepted (the checkpoint is gone?)")
        self._changed()
        n = len(rows)
        return BufferEdit(
            self.file, None, None, f"Accepted {n} line{'s' if n != 1 else ''} of {self.path}"
        )

    async def _revert_rows(
        self, doc: DiffDocument, loaded: Loaded, rows: Sequence[int]
    ) -> BufferEdit:
        asked = False
        while True:
            # right before writing: the bytes about to be overwritten, then the plan
            now, _buffer = await self._current()
            change = await self._fresh(now)
            if change is None:
                raise ValueError("Nothing left to revert in this file")
            plan = await self.store.revert_plan(change, now)
            if plan.action == "delete":
                raise ValueError(
                    f"{self.path} did not exist at the checkpoint: revert the whole file "
                    "(Agent: Revert File) to delete it"
                )
            if plan.action != "write" or plan.data is None:
                raise ValueError(plan.reason or "Nothing to revert")
            if not plan.stale_risk or asked:
                break
            ok = self.confirm is not None and await self.confirm(ar.STALE_QUESTION)
            if not ok:
                raise ValueError("Not reverted")
            asked = True  # plan again: the file may have changed while the question was open
        fmt = ar.text_format(now, plan.data, self.fallback, self.buffer_fmt)
        new = loaded.new_text
        old = ar.decode(plan.data, fmt)
        if new is not None:
            old = history_ui.text_for_buffer(old, new)
        if old != loaded.old_text:
            raise ValueError(CHANGED)
        try:
            text = await asyncio.to_thread(restore_rows, loaded.old_text, new, doc, rows)
        except ValueError as e:
            raise ValueError(CHANGED if str(e) == STALE else str(e)) from e
        n = len(rows)
        if self.buffer_text is None:  # not open in a tab: the file itself, like Revert File
            return await self._write_reverted(text, now, fmt, n)
        log.info("agent changes: %d lines of %s reverted in its open tab (not saved)", n, self.file)
        self._changed()
        return BufferEdit(
            self.file,
            text,
            "" if new is None else new,
            f"Reverted {n} line{'s' if n != 1 else ''} of {self.path} to the checkpoint "
            "(Undo reverts it; Save writes it)",
        )

    async def _write_reverted(
        self, text: str, now: bytes | None, fmt: TextFormat, n: int
    ) -> BufferEdit:
        """Write ``text`` — the file with the chosen rows reverted — over the file, which is
        not open in a tab and holds ``now``. The bytes it replaces are kept in the local
        history first; when no copy can be kept the user is asked once."""
        if not self.exact:  # encoding the text back would change bytes the user never saw
            raise ValueError(NOT_EXACT_REVERT)
        try:
            data = await asyncio.to_thread(ar.encode, text, fmt)
        except UnicodeError as e:
            raise ValueError(NOT_EXACT_REVERT) from e
        if await _read(self.file) != now:
            raise ValueError(CHANGED)
        kept = now is None or (
            self.history is not None and await work.keep_backup(self.history, self.file, now)
        )
        if not kept:
            ok = self.confirm is not None and await self.confirm(ar.no_backup_question(1))
            if not ok:
                raise ValueError("Not reverted")
            if await _read(self.file) != now:  # changed while the question was open
                raise ValueError(CHANGED)

        def write() -> None:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_file(self.file, data, atomic=True)

        try:
            await asyncio.to_thread(write)
        except OSError as e:
            log.warning("agent changes: reverted lines of %s not written: %s", self.file, e)
            raise ValueError(f"{self.path} was not written: {e}") from e
        log.info(
            "agent changes: %d lines of %s reverted on disk (%s)",
            n,
            self.file,
            "the replaced content is in the local history" if kept else "no backup",
        )
        self._changed()
        where = "the text it replaced is in the local history" if kept else "no backup was kept"
        return BufferEdit(
            self.file,
            None,
            None,
            f"Reverted {n} line{'s' if n != 1 else ''} of {self.path} to the checkpoint "
            f"(file written; {where})",
        )
