"""Turns of an agent session, from the checkpoints (``docs/dev/agent-changes.md``,
"Review per turn"). Pure: no wx, no I/O.

A **turn** is what the agent did for one prompt: the ``prompt`` checkpoint taken before it
and the ``turn_end`` checkpoint taken when it stopped, both carrying the same session tag
(``Checkpoint.session``: one per ``claude`` process of a terminal). The review lists the
range between the two (``AgentChanges.changes(start, until=end)``) — what changed during the
turn, never what the user did before the prompt or after the end.

:func:`pair_turns` is the one rule; the cases without a pair are decided there:

* the **end** of a turn is the *last* ``turn_end`` of its session before the session's next
  prompt: the heuristic end of a turn that paused (then the real ``Stop``) leaves two, and
  what the agent did between them belongs to the turn;
* a prompt with **no end** before the session's next prompt (an interrupted turn whose end
  was never seen, two prompts in a row) has no turn: where it stopped is unknown, and a
  range to the next prompt would hold the user's own edits; the newest prompt with no end
  yet is a turn that is still running;
* a **late end** does not stretch a turn over the user's edits: once a ``manual``
  checkpoint (or another session's prompt) was taken after the turn's end, a later
  ``turn_end`` of the session is not taken as its end;
* a ``turn_end`` with **no prompt** before it (the prompt was pruned, an older build) is
  skipped;
* a checkpoint **without a session tag** (a manual one, an older build's) neither starts
  nor ends a turn, and one taken in the middle of a turn does not matter: the range spans
  it;
* two terminals working at once: when another session's work (its prompt up to its end,
  or until now when it still runs) overlaps a turn's span, its changes may be in the
  range (``Turn.shared``), which the pane says;
* checkpoints taken in the same millisecond order as prompt, manual, turn end.
"""

from __future__ import annotations

import math
import time
from collections.abc import Sequence
from dataclasses import dataclass

from untitled3000.core.agent_changes import Checkpoint
from untitled3000.core.review.annotations import clean_text

#: turns the chooser lists at most (newest first)
MAX_TURNS = 30
#: characters of a prompt's first line shown in the chooser
LABEL_CHARS = 60
#: the chooser's value of "this turn" (the last complete one); a turn is ``turn:<start id>``
LAST = "turn:last"
PREFIX = "turn:"

NO_TURN = "Agent changes: no complete turn yet (a turn ends when the agent stops)"
SHARED_NOTE = "another terminal worked meanwhile"


@dataclass(frozen=True, slots=True)
class Turn:
    """One complete turn: ``start`` (the ``prompt`` checkpoint) → ``end`` (the last
    ``turn_end`` before the session's next prompt). ``shared``: another session's prompt /
    turn-end checkpoint lies between them (its changes may be in the range)."""

    start: Checkpoint
    end: Checkpoint
    shared: bool = False

    @property
    def id(self) -> str:
        return self.start.id

    @property
    def session(self) -> str:
        return self.start.session

    @property
    def terminal(self) -> str:
        """The terminal the session ran in (``t3`` of ``t3-0a1b2c3d``)."""
        return self.session.rsplit("-", 1)[0] if "-" in self.session else self.session


#: the order of checkpoints taken in the same millisecond (the ids' random part must not
#: decide it): a prompt before the turn end it belongs to
_TIE = {"prompt": 0, "manual": 1, "turn_end": 2}
#: ``review.turn_warn_*`` above this is an absurd value: read as this
LIMIT_MAX = 10**9


@dataclass(slots=True)
class _Seg:
    """One prompt of a session and what is known of its end (:func:`pair_turns`)."""

    start: int
    end: int | None = None  # the last turn end taken as this turn's
    cut: bool = False  # a manual / another session's prompt came after ``end``: no later end
    stop: int | None = None  # the session's next prompt


def pair_turns(checkpoints: Sequence[Checkpoint]) -> list[Turn]:
    """The complete turns of ``checkpoints`` (newest first, as ``AgentChanges.checkpoints``
    gives them), newest first — by the rules in the module's doc."""
    # oldest first; the same millisecond: prompt, manual, turn end (never the random id)
    items = sorted(
        enumerate(reversed(checkpoints)), key=lambda ic: (ic[1].time_ms, _TIE[ic[1].origin], ic[0])
    )
    oldest = [c for _i, c in items]
    open_: dict[str, _Seg] = {}
    segs: dict[str, list[_Seg]] = {}
    for i, cp in enumerate(oldest):
        if cp.origin == "manual":
            # a user's checkpoint closes the door on a late end of every open turn
            for seg in open_.values():
                if seg.end is not None:
                    seg.cut = True
            continue
        if not cp.session:
            continue
        cur = open_.get(cp.session)
        if cp.origin == "prompt":
            if cur is not None:
                cur.stop = i
            for sid, seg in open_.items():
                if sid != cp.session and seg.end is not None:
                    seg.cut = True  # another terminal's prompt: its edits follow
            seg = open_[cp.session] = _Seg(i)
            segs.setdefault(cp.session, []).append(seg)
        elif cur is not None and not cur.cut:  # turn_end
            cur.end = i
    spans = [
        (
            sid,
            seg.start,
            seg.end if seg.end is not None else (seg.stop if seg.stop is not None else len(oldest)),
        )
        for sid, group in segs.items()
        for seg in group
    ]
    found: list[tuple[int, Turn]] = []
    for sid, group in segs.items():
        for seg in group:
            if seg.end is None:
                continue
            lo, hi = seg.start, seg.end
            # the other terminals' work (a prompt up to its end, or still running) overlaps
            shared = any(o != sid and a < hi and z > lo for o, a, z in spans)
            found.append((lo, Turn(oldest[lo], oldest[hi], shared)))
    return [t for _lo, t in sorted(found, key=lambda lt: lt[0], reverse=True)]


def pick(turns: Sequence[Turn], which: str | None) -> Turn | None:
    """The turn a chooser value names: ``"last"`` / :data:`LAST` = the newest complete turn,
    else a turn's start id (with or without the ``turn:`` prefix); None: none such."""
    if not turns or not which:
        return None
    key = which.removeprefix(PREFIX)
    if key == "last":
        return turns[0]
    return next((t for t in turns if t.start.id == key), None)


def prompt_line(cp: Checkpoint) -> str:
    """The first line of the prompt a turn started with (the label the checkpoint was
    taken with), cleaned like other text of an agent's session: it comes from a file that
    may not be ours and from the prompt, which a paste or an agent can fill with anything."""
    return clean_text(cp.label, LABEL_CHARS)


def turn_text(turn: Turn, *, now_ms: int | None = None) -> str:
    """``14:02:31 · t3 · fix the parser`` (a date when not today); the time is the start's."""
    now = time.time() if now_ms is None else now_ms / 1000
    t = time.localtime(turn.start.time_ms / 1000)
    same_day = time.localtime(now)[:3] == t[:3]
    parts = [time.strftime("%H:%M:%S" if same_day else "%Y-%m-%d %H:%M", t)]
    if turn.terminal:
        parts.append(clean_text(turn.terminal, 32))
    line = prompt_line(turn.start)
    if line:
        parts.append(line)
    if turn.shared:
        parts.append(f"({SHARED_NOTE})")
    return " · ".join(parts)


# -- the counter -------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class TurnStats:
    """What a turn changed: ``files`` listed, ``added`` / ``removed`` lines of the files
    that were counted; ``uncounted`` files had no counts (too big, not readable, or past the
    counting limit) — the lines are then *at least* that many."""

    files: int = 0
    added: int = 0
    removed: int = 0
    uncounted: int = 0
    truncated: bool = False  # more files than the review lists

    @property
    def lines(self) -> int:
        return self.added + self.removed


def _n(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def counter_text(stats: TurnStats, *, label: str = "This turn") -> str:
    """``This turn changed 120 lines in 4 files.`` (``at least`` when some files were not
    counted)."""
    if not stats.files:
        return f"{label} changed no files."
    lines = _n(stats.lines, "line")
    if stats.uncounted or stats.truncated:
        lines = "at least " + lines
    return f"{label} changed {lines} in {_n(stats.files, 'file')}."


def parse_limit(value: object) -> int:
    """A ``review.turn_warn_*`` setting: a whole number up to :data:`LIMIT_MAX`; ``0`` (off)
    for anything else (not a number, negative, ``NaN``, infinite)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    return min(LIMIT_MAX, max(0, int(value)))


def over_limits(stats: TurnStats, warn_lines: int, warn_files: int) -> list[str]:
    """Which limits ``stats`` goes over (``0`` = that limit is off): ``"5000 lines (limit
    1000)"``. Uncounted files make the lines a lower bound, so a verdict from lines only
    ever errs towards quiet."""
    out: list[str] = []
    if warn_lines > 0 and stats.lines > warn_lines:
        out.append(f"{_n(stats.lines, 'line')} (limit {warn_lines})")
    if warn_files > 0 and stats.files > warn_files:
        out.append(f"{_n(stats.files, 'file')} (limit {warn_files})")
    return out


TOO_BIG = "the task was probably too big for one review"


def warning_text(stats: TurnStats, warn_lines: int, warn_files: int) -> str:
    """The quiet warning of the pane ("" = none): the limits gone over, neutrally worded."""
    over = over_limits(stats, warn_lines, warn_files)
    if not over:
        return ""
    return f"Over the limit: {' and '.join(over)} - {TOO_BIG}."
