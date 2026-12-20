"""The pure part of the agent changes review UI (``docs/dev/agent-changes.md``, "The UI").

No wx, no I/O: the decisions of the Claude Code hooks (which watcher events become notes, a
checkpoint's label), the maths of per-hunk accept (:func:`accepted_baseline`; per-hunk
revert is ``core.hunk_restore.restore_rows``), how a file's bytes are decoded / encoded
(:func:`text_format`, :func:`decode`, :func:`encode`) and the model of the "Agent changes"
pane (:class:`PaneModel`: rows, notes, which actions are enabled, the page's messages).
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from untitled3000.core import agent_turns as at
from untitled3000.core import history_ui
from untitled3000.core.agent_changes import (
    MAX_FILES,
    REASON_GONE,
    REASON_READ_FAILED,
    REASON_UNKNOWN,
    Change,
    Checkpoint,
)
from untitled3000.core.diffdoc import DiffDocument
from untitled3000.core.hunk_restore import change_rows_in, restore_rows
from untitled3000.core.paths import path_key
from untitled3000.core.textfile import TextFormat, decode_detect, encode_text
from untitled3000.core.watch import Changed, Created, Deleted, Moved, Rescan, TreeEvent

#: characters of a prompt kept as its checkpoint's label
PROMPT_LABEL_CHARS = 60
#: a file bigger than this (either side) gets no +/- line counts in the pane
COUNT_MAX_BYTES = 2 * 1024 * 1024

ORIGIN_LABELS = {"prompt": "before a prompt", "manual": "manual", "turn_end": "end of a turn"}

NO_CHECKPOINT = (
    "No checkpoint yet: one is taken before every prompt Claude Code gets in the editor's "
    "terminal (typed there or sent with Claude: Ask Claude…), or run Agent: New Checkpoint."
)
#: the key and the label of the list's view in a Claude Code terminal's tab (the Terminal
#: pane's bottom tabs: *Console* | *Agent changes*)
TAB_VIEW = "agent_changes"
TAB_TITLE = "Agent changes"
#: seconds after a file tool's ``PreToolUse`` was answered without its ``PostToolUse``:
#: Claude Code probably asks the user for permission
TOOL_WAIT_S = 2.5


def console_marked(why: str, covered: bool) -> bool:
    """Whether a Claude Code terminal's *Console* tab carries the dot after an event of its
    hooks: ``why`` — what Claude Code wants from the user (``"done"``: its turn ended,
    ``"waiting"``: it seems to ask for permission), empty: it works again; ``covered``: the
    terminal's tab shows the list, not the console. Nothing to say while the console is in
    view."""
    return bool(why) and covered


def tab_title(files: int) -> str:
    """The label of the Agent changes tab of a Claude Code terminal: with the number of
    listed files, so a growing list shows while the console is looked at."""
    return f"{TAB_TITLE} ({files})" if files > 0 else TAB_TITLE


#: added to the chooser entry the list starts from by default when it is not simply the
#: newest prompt
SESSION_START = "start of this Claude Code session"
#: labels of prompts nobody typed (Claude Code reports them as submitted prompts too):
#: the text's beginning → the label
INJECTED_PROMPTS = (
    ("<agent-message", "(a subagent reported back)"),
    ("<task-notification", "(a background task finished)"),
)
HISTORY_OFF = "Local history is off: revert is limited (the content before a change is kept "
HISTORY_OFF += "in memory only, until the editor closes)."
REVERT_NOTHING = "nothing to revert"
DISABLED = "The agent changes review is off (setting agent_changes.enabled)."
SCAN_INCOMPLETE = (
    "This folder sends no file events (WSL, a network share): changed files are looked for "
    "when the list refreshes and when Claude Code finishes a turn, and that search stopped "
    "early (time limit or too many files). The list may be incomplete."
)

#: the pane's actions (page buttons / context menu); each is also a command
ACTIONS = ("accept_file", "revert_file", "accept_all", "revert_all", "new_checkpoint", "refresh")

_SPACE = re.compile(r"\s+")


# -- hooks ---------------------------------------------------------------------------------------
def prompt_label(text: str) -> str:
    """A checkpoint's label from the prompt it precedes: the text on one line, cut. A
    prompt Claude Code started itself (:data:`INJECTED_PROMPTS`) is named, not quoted."""
    flat = _SPACE.sub(" ", text).strip()
    for start, label in INJECTED_PROMPTS:
        if flat.startswith(start):
            return label
    if len(flat) <= PROMPT_LABEL_CHARS:
        return flat
    return flat[: PROMPT_LABEL_CHARS - 1].rstrip() + "…"


_CONTROLS = re.compile("[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f-\x9f]")


def prompt_key(text: str) -> str:
    """What a prompt is compared by — the text the editor's gate types against the
    ``prompt`` Claude Code's ``UserPromptSubmit`` hook reports for it: control characters
    dropped (the paste drops them), every run of whitespace — CR LF / LF / tabs, the
    indentation and trailing newlines a paste may gain or lose — one space, stripped.
    Anything else (e.g. Claude Code reporting a ``[Pasted text …]`` placeholder) does not
    match: the prompt then gets its own checkpoint (a doubled one is harmless, a lost one
    is not)."""
    return _SPACE.sub(" ", _CONTROLS.sub("", text)).strip()


def should_note(*, enabled: bool, connected: bool, has_checkpoint: bool) -> bool:
    """Watcher events become notes only while the review is on, a Claude Code session of
    this project is connected and the project has a checkpoint."""
    return enabled and connected and has_checkpoint


def tree_note_paths(
    events: Iterable[TreeEvent], is_ignored: Callable[[Path, bool], bool]
) -> tuple[list[Path], bool]:
    """The file paths a burst of tree events changed (``Moved`` = the old path deleted and
    the new one created; folders and ignored paths left out, each path once) and whether a
    ``Rescan`` came (the pane refreshes; nothing is noted for it)."""
    out: list[Path] = []
    seen: set[str] = set()
    rescan = False
    for ev in events:
        if isinstance(ev, Rescan):
            rescan = True
            continue
        if isinstance(ev, Moved):
            cands = [(ev.path, ev.is_dir), (ev.dest, ev.is_dir)]
        elif isinstance(ev, Created | Deleted):
            cands = [(ev.path, ev.is_dir)]
        elif isinstance(ev, Changed):
            cands = [(ev.path, False)]
        else:
            continue
        for path, is_dir in cands:
            if is_dir or is_ignored(path, False):
                continue
            key = path_key(path)
            if key not in seen:
                seen.add(key)
                out.append(path)
    return out, rescan


# -- texts ---------------------------------------------------------------------------------------
def text_format(
    now: bytes | None,
    before: bytes | None,
    fallback: str,
    buffer_fmt: TextFormat | None = None,
) -> TextFormat:
    """How both sides of a file are decoded and a new baseline / revert encoded: the open
    tab's format, else detected from the current bytes (else the pre-image) like the editor
    opens a file (BOM → UTF-8 → ``fallback``)."""
    if buffer_fmt is not None:
        return buffer_fmt
    sample = now if now is not None else before
    if sample is None:
        return TextFormat()
    d = decode_detect(sample, fallback)
    return TextFormat(d.encoding, d.bom)


def encoding_info(fmt: TextFormat) -> dict[str, Any]:
    return history_ui.encoding_info_of(fmt)


def decode(data: bytes, fmt: TextFormat) -> str:
    """Bytes → text the way a local history version is shown (``decode_version``)."""
    return history_ui.decode_version(data, encoding_info(fmt))


def encode(text: str, fmt: TextFormat) -> bytes:
    """Text → the file's bytes (``UnicodeEncodeError`` when it cannot be represented)."""
    return encode_text(text, fmt)


def accepted_baseline(
    old: str | None, new: str | None, doc: DiffDocument, rows: Iterable[int]
) -> str | None:
    """The new baseline of a per-hunk accept: ``old`` with the change rows among ``rows``
    taken over from ``new`` — that is ``new`` with every *other* change row reverted.
    ``None`` = the file does not exist (every row of a deleted file accepted). Raises
    ``ValueError`` (``hunk_restore.STALE``) when ``doc`` does not describe the texts."""
    chosen = set(change_rows_in(doc, rows))
    rest = [r for r in change_rows_in(doc, range(len(doc.rows))) if r not in chosen]
    if new is None and not rest:
        return None
    if old is None and not chosen:
        return None
    return restore_rows(old, new, doc, rest)


def line_counts(doc: DiffDocument) -> tuple[int, int]:
    """``(added, removed)`` lines of a computed document."""
    added = sum(1 for r in doc.rows if r.kind == "+")
    removed = sum(1 for r in doc.rows if r.kind == "-")
    return added, removed


# -- the pane ------------------------------------------------------------------------------------
def rel_path(path: str, root: str | None) -> str:
    """``path`` relative to ``root`` with ``/`` (the path itself when outside)."""
    if root:
        try:
            rel = os.path.relpath(path, root)
        except ValueError:
            return path
        if not rel.startswith(".."):
            return rel.replace(os.sep, "/")
    return path


def checkpoint_text(cp: Checkpoint, *, now_ms: int | None = None) -> str:
    """``14:02:31 · before a prompt · fix the parser`` (a date when not today)."""
    now = time.time() if now_ms is None else now_ms / 1000
    t = time.localtime(cp.time_ms / 1000)
    same_day = time.localtime(now)[:3] == t[:3]
    when = time.strftime("%H:%M:%S" if same_day else "%Y-%m-%d %H:%M", t)
    parts = [when, ORIGIN_LABELS.get(cp.origin, cp.origin)]
    if cp.label:
        parts.append(cp.label)
    return " · ".join(parts)


#: a row's state: its open tab has the checkpoint's text, not saved (the row's Save button)
IN_TAB = "reverted in the open tab, not saved"


@dataclass(frozen=True, slots=True)
class FileRow:
    path: str
    rel: str
    kind: str  # added | modified | deleted
    added: int | None = None  # None: not counted (too big / not readable)
    removed: int | None = None
    revertible: bool = True
    why: str = ""  # why a revert is unavailable (``PreImage.reason``)
    #: the counts and whether the content before the change can be read are still being
    #: looked up (``added`` / ``removed`` / ``revertible`` are not final): the row offers no
    #: revert until they are
    pending: bool = False

    def wire(self, failure: str = "", *, in_tab: bool = False) -> dict[str, Any]:
        """The page's row. ``in_tab``: a revert put the checkpoint's text into the open tab
        and it is not saved yet (not shown with a failure: that is what it is)."""
        in_tab = in_tab and not failure
        state = failure or (
            IN_TAB if in_tab else ("" if self.revertible else f"no revert: {self.why or 'unknown'}")
        )
        return {
            "path": self.path,
            "rel": self.rel,
            "kind": self.kind,
            "added": self.added,
            "removed": self.removed,
            "revertible": self.revertible,
            "pending": self.pending,
            "state": state,
            "failed": bool(failure),
            "in_tab": in_tab,
        }


def before_missing(change: Change, before: bytes | None, *, read_failed: bool = False) -> str:
    """Why the content of ``change``'s file before the change cannot be shown — "" when it
    can: its bytes were read (``before``, from ``AgentChanges.pre_image_bytes``) or the file
    did not exist (an added file: the empty left side is the truth). Otherwise the left side
    is *missing*: unknown (no source), or recorded but unreadable now — a pruned local
    history version, memory lost at a restart, a snapshot id that no longer resolves (old
    checkpoints of 0.8.0 carry ``_noproject:…`` ids), a git object that is gone. The diff then
    shows this reason instead of the whole file as added, and nothing is revertible.
    ``read_failed`` (``AgentChanges.read_failed``): the read failed (git error / time-out),
    the bytes may well be there — said so, not "no longer available"."""
    pre = change.pre_image
    if before is not None or pre.exists is False:
        return ""
    if read_failed:
        return REASON_READ_FAILED
    if pre.reason:
        return pre.reason
    return REASON_UNKNOWN if pre.kind == "unknown" else REASON_GONE


def row_for(
    change: Change,
    root: str | None,
    counts: tuple[int, int] | None,
    missing: str = "",
    *,
    pending: bool = False,
) -> FileRow:
    """The pane's row of ``change``; ``missing``: :func:`before_missing` when known (the
    row then offers no revert and says why); ``pending``: neither is known yet."""
    pre = change.pre_image
    return FileRow(
        change.path,
        rel_path(change.path, root),
        change.kind,
        counts[0] if counts else None,
        counts[1] if counts else None,
        change.revertible and not missing,
        missing or pre.reason,
        pending,
    )


def notes(
    *,
    enabled: bool,
    has_checkpoint: bool,
    truncated: bool,
    history_enabled: bool,
    max_files: int = MAX_FILES,
    scan_incomplete: bool = False,
) -> list[str]:
    out: list[str] = []
    if not enabled:
        out.append(DISABLED)
    if not has_checkpoint:
        out.append(NO_CHECKPOINT)
        return out
    if truncated:
        out.append(f"More than {max_files} files changed: only the first {max_files} are listed.")
    if scan_incomplete:
        out.append(SCAN_INCOMPLETE)
    if not history_enabled:
        out.append(HISTORY_OFF)
    return out


def scan_incomplete(
    checkpoints: Sequence[Checkpoint], chosen: str, cut: Iterable[str], until: str | None = None
) -> bool:
    """The list since checkpoint ``chosen`` may miss files: a scan of an unwatched project
    stopped early for it or for a newer one (``checkpoints`` newest first; their ranges
    together make the list). ``until``: a turn's end — the ranges after it are not part of
    the list."""
    cut_ids = set(cut)
    started = until is None
    for cp in checkpoints:
        if not started:
            started = cp.id == until  # the end's own range starts after it: not counted
            continue
        if cp.id in cut_ids:
            return True
        if cp.id == chosen:
            break
    return False


def delete_question(n: int) -> str:
    files = "1 file" if n == 1 else f"{n} files"
    return (
        f"{files} created by the agent will be deleted (moved to the recycle bin where "
        "there is one). Continue?"
    )


def no_backup_question(n: int) -> str:
    files = "1 file" if n == 1 else f"{n} files"
    return (
        f"{files} cannot be backed up before the revert (local history is off, the file is "
        "too large for it, or there is no recycle bin): the revert would overwrite or delete "
        "them for good. Revert anyway?"
    )


READ_ONLY = "the open tab is read-only: make it editable (or close it) and revert again"
CHANGED_WHILE_PLANNED = "the file changed while the revert was planned: refresh and try again"


def buffer_refusal(*, read_only: bool, planned_text: str, text_now: str) -> str | None:
    """Why a revert must not go into an open tab (None: it may). Scintilla silently ignores
    edits of a read-only document, so a revert there would be counted as done."""
    if read_only:
        return READ_ONLY
    if text_now != planned_text:
        return CHANGED_WHILE_PLANNED
    return None


TURN_READ_ONLY = (
    'Agent changes: a turn is read-only - choose "since" a checkpoint in the list to accept '
    "or revert"
)
TAB_OTHER_RANGE = (
    "Agent changes: this diff tab belongs to another range than the list shows - select the "
    "file in the list (or choose its range again)"
)
LIST_OUTDATED = "the list is being refreshed for another checkpoint: try again in a moment"


def accept_target(
    listed: Checkpoint | None, shown: Checkpoint | None, changes: Sequence[Change]
) -> tuple[Checkpoint | None, str]:
    """The checkpoint an accept stores its baselines in: the one the changes were listed
    against — only while it is still the one the pane shows and every change belongs to it
    (after the chooser changed or a hook took a checkpoint the list is outdated until the
    next listing). ``(None, why)`` refuses."""
    if listed is None or not changes:
        return None, "nothing to accept"
    if shown is None or shown.id != listed.id:
        return None, LIST_OUTDATED
    if any(c.checkpoint_id != listed.id for c in changes):
        return None, LIST_OUTDATED
    return listed, ""


STALE_QUESTION = (
    "The content to restore comes from the local history and may be older than the "
    "checkpoint (edits made outside the editor are not in it). Revert anyway?"
)
WORKING_QUESTION = (
    "Claude Code is still working on the last prompt: a revert now can be undone by its "
    "next edit. Revert anyway?"
)


DIRTY_TAB = "the open tab has unsaved edits: save or discard them first"
#: a revert of a file whose tab (with unsaved edits) already shows the checkpoint's text
#: (a revert saves that tab)
TAB_AT_CHECKPOINT = (
    "its open tab already has the checkpoint's text, not saved: save the tab to write it"
)


def none_reason(reason: str, *, dirty_tab: bool) -> str:
    """The pane's text for a ``none`` plan: a stale file whose open tab has unsaved edits is
    stale *because* of them (the revert compares the tab's text) — refreshing won't help."""
    from untitled3000.core.agent_changes import REASON_STALE

    if reason == REASON_STALE and dirty_tab:
        return DIRTY_TAB
    return reason or REVERT_NOTHING


def revert_summary(
    written: int, deleted: int, skipped: int, failed: int, *, in_tabs: int = 0, saved: int = 0
) -> str:
    parts = []
    if written:
        if in_tabs:
            tabs = "1 in an open tab" if in_tabs == 1 else f"{in_tabs} in open tabs"
            parts.append(f"{written} reverted ({tabs}: changed in the editor, not saved)")
        else:
            parts.append(f"{written} reverted")
    if saved:
        parts.append(f"{saved} saved from {'an open tab' if saved == 1 else 'open tabs'}")
    if deleted:
        parts.append(f"{deleted} deleted")
    if skipped:
        parts.append(f"{skipped} not reverted")
    if failed:
        parts.append(f"{failed} failed (see the Agent changes pane)")
    return "Agent changes: " + (", ".join(parts) if parts else "nothing to revert")


def revert_status(
    written: int,
    deleted: int,
    skipped: int,
    failures: Mapping[str, str],
    *,
    in_tabs: int = 0,
    saved: int = 0,
) -> str:
    """The status bar's text after a revert: :func:`revert_summary`, or — when one file is
    all there was and it was not reverted — that file's reason itself (it is otherwise only
    in its row of the list, and the revert looks as if it had done nothing)."""
    if len(failures) == 1 and not (written or deleted or skipped or saved):
        ((path, why),) = failures.items()
        name = path.replace("\\", "/").rsplit("/", 1)[-1]
        return f"Agent changes: {name} not reverted: {why}"
    return revert_summary(written, deleted, skipped, len(failures), in_tabs=in_tabs, saved=saved)


def default_checkpoint(checkpoints: Sequence[Checkpoint]) -> Checkpoint | None:
    """The checkpoint the pane lists since when none is chosen (``checkpoints`` newest
    first): **the first prompt of the newest agent session** — the oldest ``prompt``
    checkpoint carrying the session tag of the newest one (``Checkpoint.session``: one tag
    per ``claude`` process of a terminal) — so the list holds everything changed since that
    conversation began, however many prompts followed: a later prompt that changes nothing
    (a "thanks", a subagent reporting back — Claude Code reports that as a prompt too)
    never empties it. A ``manual`` checkpoint is a start the user set: the newest one
    counts when nothing newer starts an exchange, and one taken in the middle of that
    session replaces the session's first prompt. A prompt without a tag (an older build's)
    is its own start. Only ``turn_end`` checkpoints: the newest."""
    start: Checkpoint | None = None
    manual: Checkpoint | None = None  # the newest manual one older than the newest prompt
    for cp in checkpoints:
        if cp.origin == "turn_end":
            continue
        if cp.origin == "manual":
            if start is None:
                return cp
            manual = manual or cp
        elif start is None:
            start = cp
            if not cp.session:
                return cp
        elif cp.session == start.session:
            if manual is not None:
                return manual  # taken inside this session
            start = cp
    return start if start is not None else (checkpoints[0] if checkpoints else None)


def chooser(checkpoints: Sequence[Checkpoint], chosen: Checkpoint | None) -> list[Checkpoint]:
    """The checkpoints the "since" box offers (newest first): the prompts and the manual
    ones. A ``turn_end`` checkpoint marks where a turn stopped — the list since one holds
    only what changed after the agent finished — so it is offered only when there is
    nothing else, or when it is the one chosen."""
    starts = [cp for cp in checkpoints if cp.origin != "turn_end"]
    if not starts:
        return list(checkpoints)
    if chosen is not None and chosen.origin == "turn_end":
        return [cp for cp in checkpoints if cp.origin != "turn_end" or cp.id == chosen.id]
    return starts


@dataclass
class PaneModel:
    """The state the "Agent changes" pane shows (one project)."""

    root: str | None = None
    enabled: bool = True
    checkpoints: list[Checkpoint] = field(default_factory=lambda: [])
    selected_cp: str | None = None  # None: default_checkpoint (the session's first prompt)
    rows: list[FileRow] = field(default_factory=lambda: [])
    truncated: bool = False
    scan_incomplete: bool = False  # an unwatched project's scan stopped early
    history_enabled: bool = True
    loaded: bool = False  # the first listing arrived
    busy: str = ""  # what runs now ("" = nothing)
    selected: str | None = None  # path_key of the selected row
    failures: dict[str, str] = field(default_factory=lambda: {})  # path_key -> why
    #: path_keys of rows whose open tab has the checkpoint's text, not saved (set by the pane)
    in_tab: set[str] = field(default_factory=lambda: set())
    #: the agent's review guide for the page (``core.review.guide.tour_wire``), None: none
    tour: dict[str, Any] | None = None
    #: open review threads per project-relative path (``ThreadStore.open_counts``)
    threads: dict[str, int] = field(default_factory=lambda: {})
    # -- review per turn (``core.agent_turns``) ------------------------------------------------
    #: the complete turns of ``checkpoints``, newest first
    turns: list[at.Turn] = field(default_factory=lambda: [])
    #: the chosen turn: ``"last"`` (the newest complete one, follows) or a turn's start id;
    #: None: the list is "since a checkpoint". A turn wins over ``selected_cp``.
    selected_turn: str | None = None
    #: what the counted turn changed (:meth:`set_turn_stats`), for the turn ``stats_for``
    turn_stats: at.TurnStats | None = None
    stats_for: tuple[str, str] | None = None  # (start id, end id) of the counted turn
    warn_lines: int = 0  # review.turn_warn_lines (0 = off)
    warn_files: int = 0  # review.turn_warn_files (0 = off)

    @property
    def turn(self) -> at.Turn | None:
        """The chosen turn (None: none chosen, or it is gone — the list is then "since")."""
        return at.pick(self.turns, self.selected_turn) if self.selected_turn else None

    @property
    def until(self) -> Checkpoint | None:
        """The end of the range the list shows (a chosen turn's end; None: up to now)."""
        turn = self.turn
        return turn.end if turn is not None else None

    @property
    def counted_turn(self) -> at.Turn | None:
        """The turn the counter is about: the chosen one, else the last complete one."""
        return self.turn or at.pick(self.turns, "last")

    @property
    def checkpoint(self) -> Checkpoint | None:
        """The checkpoint the list is "since" (a chosen turn's start, else the chosen one,
        else :func:`default_checkpoint`)."""
        turn = self.turn
        if turn is not None:
            return turn.start
        for cp in self.checkpoints:
            if cp.id == self.selected_cp:
                return cp
        return default_checkpoint(self.checkpoints)

    def choose(self, value: str) -> None:
        """The chooser's value: a checkpoint id, or a turn (``turn:last`` / ``turn:<id>``,
        :mod:`core.agent_turns`). A turn that is not known is ignored."""
        if value.startswith(at.PREFIX):
            if at.pick(self.turns, value) is None:
                return
            self.selected_turn = "last" if value == at.LAST else value.removeprefix(at.PREFIX)
            self.selected_cp = None
        else:
            self.selected_cp, self.selected_turn = value, None

    def set_checkpoints(self, cps: Sequence[Checkpoint], *, follow_newest: bool = False) -> None:
        """Newest first. The choice stays while it exists; ``follow_newest``: back to the
        newest (a checkpoint was just taken)."""
        self.checkpoints = list(cps)
        self.turns = at.pair_turns(self.checkpoints)
        if follow_newest or all(cp.id != self.selected_cp for cp in cps):
            self.selected_cp = None
        if self.selected_turn is not None and at.pick(self.turns, self.selected_turn) is None:
            self.selected_turn = None  # pruned (or never complete): back to the default list

    def set_turn_stats(self, turn: at.Turn | None, stats: at.TurnStats | None) -> None:
        self.stats_for = (turn.start.id, turn.end.id) if turn is not None else None
        self.turn_stats = stats if turn is not None else None

    def stats_current(self) -> bool:
        """The counter has the numbers of the turn it is about."""
        turn = self.counted_turn
        return turn is not None and self.stats_for == (turn.start.id, turn.end.id)

    def counter(self, *, now_ms: int | None = None) -> dict[str, str] | None:
        """The pane's turn counter: ``{"text", "warning"}`` (None: no complete turn, or not
        counted yet)."""
        turn = self.counted_turn
        if turn is None or not self.stats_current() or self.turn_stats is None:
            return None
        if self.selected_turn:
            label = "This turn"
        else:
            when = time.strftime("%H:%M", time.localtime(turn.start.time_ms / 1000))
            label = f"The last turn ({when})"
        return {
            "text": at.counter_text(self.turn_stats, label=label),
            "warning": at.warning_text(self.turn_stats, self.warn_lines, self.warn_files),
        }

    def set_rows(self, rows: Sequence[FileRow], *, truncated: bool, history_enabled: bool) -> None:
        self.rows = sorted(rows, key=lambda r: r.rel.lower())
        self.truncated = truncated
        self.history_enabled = history_enabled
        self.loaded = True
        keys = {path_key(r.path) for r in self.rows}
        self.failures = {k: v for k, v in self.failures.items() if k in keys}
        if self.selected is not None and self.selected not in keys:
            self.selected = None

    def update_rows(self, rows: Mapping[str, FileRow]) -> bool:
        """Replace listed rows by their path_key (counts that arrived later): the order, the
        selection and the failures stay as they are. True: something changed."""
        new = [rows.get(path_key(r.path), r) for r in self.rows]
        if new == self.rows:
            return False
        self.rows = new
        return True

    def row(self, path: str | None) -> FileRow | None:
        key = path_key(path) if path else self.selected
        return next((r for r in self.rows if path_key(r.path) == key), None)

    def enabled_actions(self, path: str | None = None) -> dict[str, bool]:
        row = self.row(path)
        # a turn is a range between two checkpoints: read-only (an accept would change the
        # baseline at its start, a revert would write what the file was before the turn over
        # whatever came after it)
        idle = not self.busy and self.checkpoint is not None and self.turn is None
        return {
            "accept_file": idle and row is not None,
            # a row whose pre-image is not looked at yet may turn out unrevertible: no revert
            # (file or all) until every row it concerns is known
            "revert_file": idle and row is not None and row.revertible and not row.pending,
            "accept_all": idle and bool(self.rows),
            "revert_all": idle
            and not any(r.pending for r in self.rows)
            and any(r.revertible for r in self.rows),
            "new_checkpoint": not self.busy and self.root is not None and self.enabled,
            "refresh": not self.busy and self.root is not None,
        }

    def wire(self, *, now_ms: int | None = None) -> dict[str, Any]:
        cp = self.checkpoint
        start = default_checkpoint(self.checkpoints)
        newest = next((c for c in self.checkpoints if c.origin != "turn_end"), None)

        def text(c: Checkpoint) -> str:
            s = checkpoint_text(c, now_ms=now_ms)
            if start is not None and c.id == start.id and newest is not None and c.id != newest.id:
                s += f" · {SESSION_START}"
            return s

        turn = self.turn
        return {
            "type": "state",
            "checkpoints": [{"id": c.id, "text": text(c)} for c in chooser(self.checkpoints, cp)],
            "checkpoint": cp.id if cp is not None else None,
            "turns": self.turn_choices(now_ms=now_ms),
            "choice": self.choice(),
            "counter": self.counter(now_ms=now_ms),
            "rows": [
                {
                    **r.wire(
                        self.failures.get(path_key(r.path), ""),
                        in_tab=path_key(r.path) in self.in_tab,
                    ),
                    "threads": self.threads.get(r.rel.replace("\\", "/"), 0),
                }
                for r in self.rows
            ],
            "selected": next(
                (r.path for r in self.rows if path_key(r.path) == self.selected), None
            ),
            "notes": notes(
                enabled=self.enabled,
                has_checkpoint=cp is not None,
                truncated=self.truncated,
                history_enabled=self.history_enabled,
                scan_incomplete=self.scan_incomplete,
            ),
            "busy": self.busy,
            "loaded": self.loaded,
            "enabled": self.enabled_actions(),
            "tour": self.tour,
            "empty": (
                "No files changed in this turn."
                if turn is not None
                else "No files changed since this checkpoint."
            )
            if cp is not None and self.loaded and not self.rows
            else "",
        }

    def choice(self) -> str | None:
        """The chooser's current value: ``turn:last`` / ``turn:<id>`` / a checkpoint id."""
        if self.selected_turn:
            return at.LAST if self.selected_turn == "last" else at.PREFIX + self.selected_turn
        cp = self.checkpoint
        return cp.id if cp is not None else None

    def turn_choices(self, *, now_ms: int | None = None) -> list[dict[str, str]]:
        """The chooser's turns: "this turn" (the last complete one, following), then the
        turns newest first (at most :data:`core.agent_turns.MAX_TURNS`)."""
        if not self.turns:
            return []
        last = self.turns[0]
        out = [{"id": at.LAST, "text": "This turn · " + at.turn_text(last, now_ms=now_ms)}]
        chosen = self.turn
        shown = self.turns[: at.MAX_TURNS]
        if chosen is not None and all(t.id != chosen.id for t in shown):
            shown = [*shown, chosen]  # an old turn that is chosen stays in the box
        out += [{"id": at.PREFIX + t.id, "text": at.turn_text(t, now_ms=now_ms)} for t in shown]
        return out


@dataclass(frozen=True, slots=True)
class PageCommand:
    type: str  # select | open | checkpoint | action | menu | tour | group | risk | save
    path: str | None = None
    value: str | None = None  # checkpoint id / action name
    x: int = 0
    y: int = 0
    index: int = -1  # a tour step / a listed hunk
    gen: int = -1  # the by-risk list a click was made on


def parse_command(data: Any, known_paths: Mapping[str, str] | None = None) -> PageCommand | None:
    """A message from the page, validated (None: refused). ``known_paths``: path_key → path
    of the listed rows; a path the list does not have is refused."""
    if not isinstance(data, dict):
        return None
    kind = data.get("type")
    path = data.get("path")
    if path is not None:
        if not isinstance(path, str) or known_paths is None or path_key(path) not in known_paths:
            return None
        path = known_paths[path_key(path)]
    if kind in ("select", "open"):
        return PageCommand(kind, path) if path is not None or kind == "select" else None
    if kind == "save":  # a row's Save button: the row's open tab has the checkpoint's text
        return PageCommand(kind, path) if path is not None else None
    if kind == "group":
        value = data.get("value")
        return PageCommand(kind, value=value) if value in ("file", "risk") else None
    if kind in ("tour", "risk"):
        i = data.get("index")
        ok = isinstance(i, int) and not isinstance(i, bool) and 0 <= i < 1000
        if not ok:
            return None
        if kind == "tour":
            return PageCommand(kind, index=i)  # type: ignore[arg-type]
        gen = data.get("gen")
        if not isinstance(gen, int) or isinstance(gen, bool) or gen < 0:
            return None
        return PageCommand(kind, index=i, gen=gen)  # type: ignore[arg-type]
    if kind == "checkpoint":
        value = data.get("id")
        return PageCommand(kind, None, value) if isinstance(value, str) and value else None
    if kind == "action":
        name = data.get("name")
        return PageCommand(kind, path, name) if name in ACTIONS else None
    if kind == "menu":
        x, y = data.get("x"), data.get("y")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (x, y)):
            return None
        return PageCommand(kind, path, None, int(x), int(y))  # type: ignore[arg-type]
    return None
