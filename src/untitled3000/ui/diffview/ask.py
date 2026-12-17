"""Ask the agent about a hunk of a diff tab (``docs/dev/review-assist.md``, "Ask the agent").

The hunk's *Ask the agent* button (provider ``ask``) and the command ``review.ask_agent`` end
here: the prompt box of the window opens prefilled with a question id, the file and the lines
of the hunk (``ClaudeActions.ask_review``); the reviewer types the question and sends it to
the project's Claude Code like any prompt of the Claude actions. No wx: functions of a window
and a tab-like object, so tests drive them without a window.
"""

from __future__ import annotations

from typing import Any

from untitled3000.core.paths import is_inside
from untitled3000.core.review.annotations import DiffFacts, HunkFacts
from untitled3000.core.review.ask import HunkSpan, hunk_span

ACTIONS_SERVICE = "claude_actions"


def _say(frame: Any, text: str) -> None:
    frame.set_status_message(text)


def ask_cursor_hunk(frame: Any, tab: Any) -> None:
    """``review.ask_agent``: ask about the hunk at the cursor of the diff tab ``tab``."""
    from untitled3000.ui.diffview.reviewed import channel_of

    ch = channel_of(tab)
    if ch is None:
        return
    facts = ch.facts()
    if facts is None:
        _say(frame, "The diff is not annotated yet")
        return
    hunk = ch.hunk_at_cursor()
    if hunk is None:
        _say(frame, "No hunk at the cursor")
        return
    ask_hunk(frame, facts, hunk, tab)


def ask_hunk(frame: Any, facts: DiffFacts, hunk: HunkFacts, focus: Any = None) -> None:
    """Open the prompt box about ``hunk`` of ``facts`` in ``frame``. ``focus``: where the
    focus returns when the box closes."""
    from untitled3000.ui.review_assist import agent_guide_wanted

    app = frame.app
    if not agent_guide_wanted(app.settings):
        _say(frame, "Asking the agent is off (settings review.enabled, review.agent_guide)")
        return
    span = hunk_span(hunk)
    if span is None:
        _say(frame, "This hunk changes no line")
        return
    path, root = facts.worktree, frame.project_root
    if path is None or root is None or not is_inside(path, root):
        _say(frame, "Only a hunk of a file inside the project can be asked about")
        return
    from untitled3000.ui.bridge.presence import claude_shown

    ext = frame.ext
    actions = ext.get(ACTIONS_SERVICE) if ext.has(ACTIONS_SERVICE) else None
    if actions is None or not claude_shown(frame):
        _say(frame, "Claude Code is not available in this window")
        return
    from untitled3000.core.review.threads import MAX_ANCHOR_LINES, side_lines

    text = side_lines(facts.new_text if span.side == "new" else facts.old_text)
    lines = (text or [])[span.start - 1 : span.end][:MAX_ANCHOR_LINES]
    if not lines:
        _say(frame, "The lines of this hunk are not available")
        return
    span = HunkSpan(span.side, span.start, span.start + len(lines) - 1)
    actions.ask_review(path, span, lines, facts.agent_range, focus)
