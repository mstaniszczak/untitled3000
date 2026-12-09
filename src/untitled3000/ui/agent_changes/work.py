"""The runtime side of the "Agent changes" pane (no wx): listing, accepting and reverting
whole files, and the scan of a project whose tree is not watched. Coroutines for the
``AsyncRuntime``; the GUI part is ``review.py``.

**Scan** (``docs/dev/agent-changes.md``, "Projects without file events"):
:func:`scan_and_note` looks for files modified since the project's newest checkpoint and
notes them (``note_changed``: queued on the store's FIFO writer, so a listing or a new
checkpoint asked after it sees them); :func:`checkpoint_after_scan` does that first and
then takes the checkpoint, both in the project's checkpoint order (a checkpoint asked for
meanwhile — the next prompt — comes after it).

**Revert** follows the store's one call order (``docs/dev/agent-changes.md``, "Accept and
revert"): :func:`plan_reverts` reads, right before planning, the bytes about to be
overwritten — an open tab's text encoded with its format, else the file (None: absent) —
and asks ``revert_plan``; the caller acts on ``plan.action`` only. A file that is open in
a tab is changed through its buffer on the GUI thread (one undo step, not saved) — a tab
with unsaved edits too: its text is what the revert replaces, so the file is listed again
with that text as its content (:func:`_plan_for_tab`); any other
file through :func:`apply_on_disk`, which checks the file is still what was planned with,
hands the content it replaces to the local history (reason ``revert``) and writes /
deletes it.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from untitled3000.core import agent_review as ar
from untitled3000.core import agent_turns as at
from untitled3000.core import history_ui
from untitled3000.core.agent_changes import (
    REASON_RANGE,
    REASON_STALE,
    UNHASHED,
    Change,
    Checkpoint,
    Origin,
    RevertPlan,
)
from untitled3000.core.diffdoc import from_texts
from untitled3000.core.paths import path_key
from untitled3000.core.textfile import TextFormat, write_bytes_file

if TYPE_CHECKING:
    from untitled3000.core.agent_changes import ChangeSet
    from untitled3000.services.agent_changes import AgentChanges
    from untitled3000.services.agent_changes.scan import ScanResult

#: a scan of an unwatched project: the files modified after a time (ms, the editor's clock)
type Scan = Callable[[int], Awaitable[ScanResult]]

log = logging.getLogger(__name__)

#: files whose +/- lines are counted per listing (the rest show no counts)
COUNT_FILES = 200
#: seconds the scan before a checkpoint is awaited at most (``checkpoint_after_scan``): the
#: project's next checkpoint — a prompt sent right after ``Stop`` — waits for it. The scan's
#: own bounds (``services/agent_changes/scan.py``) are a few seconds normally; only a
#: ``find`` and the ignore filter that both run to their limits, or a wait for another scan
#: of the project, come near this.
SCAN_CAP_S = 20.0


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError, NotADirectoryError:
        return None


async def read(path: Path) -> bytes | None:
    return await asyncio.to_thread(_read, path)


# -- listing ---------------------------------------------------------------------------------
def read_failed(store: Any, change: Change) -> bool:
    """``store.read_failed(change)`` (``AgentChanges``): the last read of the pre-image
    failed rather than finding it gone; False for a store without it."""
    fn = getattr(store, "read_failed", None)
    try:
        return bool(fn(change)) if callable(fn) else False
    except Exception:
        return False


async def end_bytes(store: AgentChanges, change: Change) -> bytes | None:
    """The file's content at the end of the change's range: what a checkpoint recorded for
    a turn (``target_bytes``), else the disk now (None: absent, or unreadable for a range)."""
    if change.target_checkpoint_id is not None:
        return await store.target_bytes(change)
    return await read(Path(change.path))


async def _counts(
    store: AgentChanges, change: Change, fallback: str
) -> tuple[tuple[int, int] | None, str]:
    """``(+/- line counts or None, ar.before_missing)`` of one listed change."""
    before = await store.pre_image_bytes(change)
    missing = ar.before_missing(change, before, read_failed=read_failed(store, change))
    if missing:
        return None, missing  # nothing to count against
    now = await end_bytes(store, change)
    if now is None and change.target is not None and change.target.exists is not False:
        return None, ""  # the end of a range is recorded but cannot be read now: no counts
    if max(len(before or b""), len(now or b"")) > ar.COUNT_MAX_BYTES:
        return None, ""

    def count() -> tuple[int, int]:
        fmt = ar.text_format(now, before, fallback)
        old = None if before is None else ar.decode(before, fmt)
        new = None if now is None else ar.decode(now, fmt)
        return ar.line_counts(from_texts(old, new))

    return await asyncio.to_thread(count), ""


async def list_rows(
    store: AgentChanges, root: Path, chosen: str | None, fallback: str, turn: str | None = None
) -> tuple[list[Checkpoint], ChangeSet | None, list[ar.FileRow]]:
    """The project's checkpoints (newest first), the changes since ``chosen`` (else
    ``ar.default_checkpoint``: the first prompt of the newest agent session) and the pane's
    rows. ``turn`` (``"last"`` or a turn's start id, ``core.agent_turns``): the changes of
    that turn instead — between its two checkpoints; a turn that is gone lists since
    ``chosen`` / the default. The
    first :data:`COUNT_FILES` rows get +/- counts and say when the content before the
    change cannot be read (``ar.before_missing``: no revert)."""
    cps = await store.checkpoints(root)
    picked = at.pick(at.pair_turns(cps), turn) if turn else None
    cp = picked.start if picked is not None else None
    cp = cp or next((c for c in cps if c.id == chosen), ar.default_checkpoint(cps))
    if cp is None:
        return cps, None, []
    cs = (
        await store.changes(cp, until=picked.end) if picked is not None else await store.changes(cp)
    )
    rows: list[ar.FileRow] = []
    for i, change in enumerate(cs.changes):
        counts, missing = None, ""
        if i < COUNT_FILES:
            try:
                counts, missing = await _counts(store, change, fallback)
            except Exception:
                log.debug("agent changes: no line counts for %s", change.path, exc_info=True)
        rows.append(ar.row_for(change, str(root), counts, missing))
    return cps, cs, rows


async def turn_stats(
    store: AgentChanges, root: Path, which: str | None, fallback: str
) -> tuple[at.Turn | None, at.TurnStats | None]:
    """What a turn changed (``which``: ``"last"`` or a turn's start id): its files and the
    +/- lines of the first :data:`COUNT_FILES` of them. ``(None, None)``: no such turn."""
    turn = at.pick(at.pair_turns(await store.checkpoints(root)), which or "last")
    if turn is None:
        return None, None
    cs = await store.changes(turn.start, until=turn.end)
    added = removed = uncounted = 0
    for i, change in enumerate(cs.changes):
        counts: tuple[int, int] | None = None
        if i < COUNT_FILES:
            try:
                counts, _missing = await _counts(store, change, fallback)
            except Exception:
                log.debug("agent changes: no line counts for %s", change.path, exc_info=True)
        if counts is None:
            uncounted += 1
        else:
            added, removed = added + counts[0], removed + counts[1]
    return turn, at.TurnStats(len(cs.changes), added, removed, uncounted, cs.truncated)


# -- the scan of an unwatched project ---------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ScanOutcome:
    """A scan since checkpoint ``checkpoint_id`` (the newest then; None: the project has no
    checkpoint, nothing was scanned): ``complete`` False = a bound was hit, ``noted`` files."""

    checkpoint_id: str | None
    complete: bool = True
    noted: int = 0


async def scan_and_note(store: AgentChanges, root: Path, scan: Scan) -> ScanOutcome:
    """Scan for the files modified since the project's newest checkpoint and note them
    against that checkpoint — also when another one (a prompt) was taken during the scan:
    what changed after that one is found by the next scan, since it."""
    cps = await store.checkpoints(root)
    if not cps:
        return ScanOutcome(None)
    newest = cps[0]
    started = time.monotonic()
    result = await scan(newest.time_ms)
    log.info(
        "agent changes: scan of %s since %s (%s): %d modified files%s, %.1f s",
        root,
        newest.id,
        getattr(result, "how", "") or "nothing ran",
        len(result.paths),
        "" if result.complete else f", INCOMPLETE ({getattr(result, 'detail', '')})",
        time.monotonic() - started,
    )
    if result.paths:
        store.note_changed(root, *result.paths, checkpoint_id=newest.id)
    return ScanOutcome(newest.id, result.complete, len(result.paths))


async def checkpoint_after_scan(
    store: AgentChanges,
    root: Path,
    scan: Scan,
    *,
    label: str = "",
    origin: Origin = "turn_end",
    session: str = "",
) -> tuple[Checkpoint, ScanOutcome]:
    """:func:`scan_and_note`, then a new checkpoint — one unit in the project's checkpoint
    order (``new_checkpoint(before=…)``): its place is fixed when this is called, so a
    checkpoint asked for during the scan (the next prompt, sent right after ``Stop``) waits
    for it and comes after it. The newest checkpoint stays the newest during the scan, the
    notes are queued first, so they belong to the range ending at the new checkpoint (the
    store applies them in order). The scan is awaited at most :data:`SCAN_CAP_S`; a scan
    that fails or is cut still gives the checkpoint (the outcome says it is incomplete).

    A ``prompt`` asked for while another checkpoint of the project is still being taken
    (the prompt Claude Code sends right after ``Stop``: the turn end scans and captures)
    does not scan: that one is published right before it, so the scan would only cover the
    moment between the two — and the prompt's answer, which Claude Code waits for, would
    wait for a second scan."""
    outcome = ScanOutcome(None)
    follows = origin == "prompt" and store.checkpoint_pending(root)

    async def scan_first() -> None:
        nonlocal outcome
        if follows:
            log.info(
                "agent changes: no scan before the prompt checkpoint: it follows one that"
                " was being taken"
            )
            return
        cap = asyncio.timeout(SCAN_CAP_S)
        try:
            async with cap:
                outcome = await scan_and_note(store, root, scan)
        except Exception:
            if cap.expired():
                log.warning(
                    "agent changes: the scan before a %s checkpoint took over %g s: cut",
                    origin,
                    SCAN_CAP_S,
                )
            else:
                log.exception("agent changes: the scan before a checkpoint failed")
            outcome = await _cut(store, root)

    cp = await store.new_checkpoint(
        root, label=label, origin=origin, session=session, before=scan_first
    )
    return cp, outcome


async def _cut(store: AgentChanges, root: Path) -> ScanOutcome:
    """The outcome of a scan that did not end: incomplete, for the newest checkpoint."""
    try:
        cps = await store.checkpoints(root)
    except Exception:
        cps = []
    return ScanOutcome(cps[0].id if cps else None, complete=False)


# -- accept ----------------------------------------------------------------------------------
async def accept_files(
    store: AgentChanges, cp: Checkpoint, changes: Sequence[Change]
) -> list[tuple[str, str]]:
    """Accept whole files: the file's bytes now become its baseline, but only when they are
    what was listed (``current_digest``) — a change that arrived since stays in the review.
    Returns the failures ``(path, why)``."""
    failed: list[tuple[str, str]] = []
    for c in changes:
        if c.ranged:  # a range is read-only: its baseline is not the file's to accept into
            failed.append((c.path, REASON_RANGE))
            continue
        now = await read(Path(c.path))
        digest = None if now is None else hashlib.sha256(now).hexdigest()
        if c.current_digest != UNHASHED and digest != c.current_digest:
            failed.append((c.path, REASON_STALE))
            continue
        if not await store.accept(cp, c.path, now):
            failed.append((c.path, "not accepted (the checkpoint is gone?)"))
    return failed


# -- revert ----------------------------------------------------------------------------------
@dataclass(slots=True)
class Target:
    """One file to revert; ``buffer``: the text and format of its open tab (None: not
    open, or the file is missing on disk — then the disk is what is replaced); ``dirty``:
    that tab has unsaved edits."""

    change: Change
    buffer: tuple[str, TextFormat] | None = None
    dirty: bool = False


@dataclass(slots=True)
class Planned:
    target: Target
    plan: RevertPlan
    current: bytes | None  # what the plan was made with


async def plan_reverts(
    store: AgentChanges, targets: Sequence[Target], checkpoint: Checkpoint | None = None
) -> list[Planned]:
    """Step 2 of the call order for every target (see the module docstring).
    ``checkpoint``: the one the targets' changes were listed since (None: a tab with
    unsaved edits is not planned again, its plan stays ``none``)."""
    out: list[Planned] = []
    for t in targets:
        current: bytes | None
        if t.buffer is not None:
            text, fmt = t.buffer
            try:
                current = await asyncio.to_thread(ar.encode, text, fmt)
            except UnicodeError:
                current = await read(Path(t.change.path))
        else:
            current = await read(Path(t.change.path))
        plan = await store.revert_plan(t.change, current)
        if (
            plan.action == "none"
            and plan.reason == REASON_STALE
            and t.buffer is not None
            and t.dirty
            and checkpoint is not None
            and checkpoint.id == t.change.checkpoint_id
        ):
            t, plan = await _plan_for_tab(store, checkpoint, t, current)
        out.append(Planned(t, plan, current))
    return out


async def _plan_for_tab(
    store: AgentChanges, checkpoint: Checkpoint, target: Target, current: bytes | None
) -> tuple[Target, RevertPlan]:
    """The plan for a tab with unsaved edits (a hunk reverted there, the user's typing).
    The change was listed with the file's bytes on disk, the tab holds ``current`` — and
    the tab is what a revert replaces (one undo step, nothing is lost). So the file is
    listed again with ``current`` as its content, as its diff tab does: no change left =
    the tab already has the checkpoint's text (only saving it is missing)."""
    cs = await store.changes(checkpoint, current={Path(target.change.path): current})
    key = path_key(target.change.path)
    fresh = next((c for c in cs.changes if path_key(c.path) == key), None)
    if fresh is None:
        return target, RevertPlan("none", reason=ar.TAB_AT_CHECKPOINT)
    target = Target(fresh, target.buffer, target.dirty)
    return target, await store.revert_plan(fresh, current)


#: ``apply_on_disk``: no copy of the bytes it would replace / delete could be kept
NO_BACKUP = "no backup possible"


def _trash(path: Path) -> bool:
    """Move ``path`` to the recycle bin; False when there is none or it failed."""
    from untitled3000.core.fileops import has_recycle_bin, move_to_trash

    if not has_recycle_bin(path):
        return False
    try:
        move_to_trash(path)
    except Exception:
        log.warning("agent changes: %s not moved to the recycle bin", path, exc_info=True)
        return False
    return True


class Backup(Protocol):
    """The local history as far as a revert needs it (``LocalHistory``)."""

    async def snapshot(self, path: Path, data: bytes, reason: str) -> Any: ...
    async def timeline(self, path: Path) -> list[Any]: ...
    async def read(self, snapshot_id: str) -> bytes | None: ...


async def keep_backup(history: Backup, path: Path, data: bytes) -> bool:
    """Keep ``data`` (what a revert replaces) in the local history as ``revert``, awaited;
    True when a copy is kept — a new version, or the newest one already holds these bytes.
    False: history is off, the file is too big / binary for it, or it failed."""
    try:
        if await history.snapshot(path, data, history_ui.REVERT) is not None:
            return True
        entries = await history.timeline(path)
        return bool(entries) and await history.read(entries[0].id) == data
    except Exception:
        log.warning("agent changes: no backup of %s", path, exc_info=True)
        return False


async def apply_on_disk(p: Planned, history: Backup, *, without_backup: bool = False) -> str | None:
    """Write / delete a file that is not open in a tab (``plan.action`` write / delete).

    The file must still be the bytes it was planned with. The bytes it replaces are kept
    in the local history first (awaited); when no copy can be kept, nothing is written and
    :data:`NO_BACKUP` is returned — unless ``without_backup`` (the user agreed). A delete
    goes to the recycle bin; a permanent delete (no recycle bin, or it failed) also needs
    ``without_backup``. Returns why it failed (None: done)."""
    path = Path(p.target.change.path)
    action, data = p.plan.action, p.plan.data
    if action not in ("write", "delete") or (action == "write" and data is None):
        return p.plan.reason or ar.REVERT_NOTHING
    try:
        now = await read(path)
        if now != p.current:
            return REASON_STALE
        if now is not None and not await keep_backup(history, path, now) and not without_backup:
            return NO_BACKUP
        if action == "delete":
            if now is None or await asyncio.to_thread(_trash, path):
                return None
            if not without_backup:
                return NO_BACKUP
            await asyncio.to_thread(path.unlink)
            return None
        assert data is not None

        def write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_file(path, data, atomic=True)

        await asyncio.to_thread(write)
        return None
    except OSError as e:
        return str(e) or type(e).__name__


async def apply_all(
    todo: Sequence[Planned], history: Backup, *, without_backup: bool = False
) -> list[tuple[Planned, str | None]]:
    """:func:`apply_on_disk` for each file on its own: an error of one file is that file's
    failure and never loses the results of the others (already written)."""
    out: list[tuple[Planned, str | None]] = []
    for p in todo:
        try:
            why = await apply_on_disk(p, history, without_backup=without_backup)
        except Exception as e:
            log.exception("agent changes: reverting %s failed", p.target.change.path)
            why = str(e) or type(e).__name__
        out.append((p, why))
    return out
