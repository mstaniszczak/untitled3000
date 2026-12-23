"""The value types of the terminal manager: one terminal, the prompt that waits for it,
and a tab view (docs/dev/terminal.md). No behaviour of their own beyond a few properties.

GUI thread only.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.core.async_bridge import Cancellable
from untitled3000.core.claude_target import ClaudeTarget, InputMode, WaitingPrompt

if TYPE_CHECKING:
    from untitled3000.core.terminal_profiles import ComposeLaunch, LaunchPlan, Profile
    from untitled3000.services.terminal.prompt import IdleTracker, ModeTracker, TurnWatch
    from untitled3000.services.terminal.session import TerminalProcess


def _mode_tracker() -> ModeTracker:
    # imported with the first terminal, not at startup
    from untitled3000.services.terminal.prompt import ModeTracker

    return ModeTracker()


@dataclass(frozen=True, slots=True)
class Waiting:
    prompt: WaitingPrompt
    if_input: InputMode
    #: Claude Code's input when the prompt was queued (``None`` = not known): ``replace``
    #: only replaces that text — what the user typed while it waited is never wiped out
    draft: str | None = None


@dataclass(eq=False)
class Terminal:
    """One terminal tab (``state``: resolving → waiting → running → exited / failed)."""

    id: str
    root: Path | None
    folder: Path
    want_claude: bool = False
    profile: Profile | None = None
    program: str | None = None
    target: ClaudeTarget | None = None
    plan: LaunchPlan | None = None
    process: TerminalProcess | None = None
    state: str = "resolving"
    exit_code: int | None = None
    error: str | None = None
    size: tuple[int, int] | None = None
    shell_title: str = ""
    seq: int = 0  # output deliveries (the page reports the last one it has written)
    idle: IdleTracker | None = None
    modes: ModeTracker = field(default_factory=_mode_tracker)
    waiting: Waiting | None = None  # the one prompt waiting for a busy Claude Code
    gating: bool = False  # a prompt waits for the before-prompt gate (a checkpoint)
    gate_id: int = 0  # the current gate (a late proceed() of an older one does nothing)
    turn: TurnWatch | None = None  # the editor's last prompt: its turn has not ended yet
    echo_at: float = 0.0  # time.monotonic() of the last output (submit after a paste)
    hooks_pending: int = 0
    hook_timer: Cancellable | None = None
    title: str = ""  # the tab's label instead of the profile's
    close_on_exit: str | None = None  # instead of the setting terminal.close_on_exit
    options: dict[str, Any] = field(default_factory=dict)  # for a profile resolver
    command: tuple[str, ...] = ()  # a program to run (with its arguments) instead of a shell
    compose: ComposeLaunch | None = None  # a resolved compose profile

    @property
    def alive(self) -> bool:
        return self.state in ("resolving", "waiting", "running")

    @property
    def is_claude(self) -> bool:
        return self.profile.kind == "claude" if self.profile is not None else self.want_claude

    @property
    def label(self) -> str:
        if self.title:
            return self.title
        if self.profile is not None:
            return self.profile.label
        return "Claude Code" if self.want_claude else "Terminal"

    @property
    def pid(self) -> int | None:
        return self.process.pid if self.process is not None else None


@dataclass
class TabView:
    """Something a terminal's tab can show in place of its console (the Agent changes list
    of a Claude Code terminal): a tab at the bottom of the Terminal pane next to *Console*.

    ``window`` is a child of the Terminal pane; ``title()`` is the tab's label now;
    ``applies(terminal)`` says which terminals have the view; ``shown()`` is called after
    a refresh while the view's tab is on screen — the view itself or only its label
    (:meth:`TerminalManager.tab_view_visible` tells them apart) — like a pane's
    ``on_shown``; ``focus()``
    gives it the keyboard; ``console_mark(terminal_id)`` true puts a dot on that terminal's
    *Console* tab while this view covers it (its console wants the user); ``left(terminal_id)``
    is called when the user goes back to that terminal's console."""

    key: str
    title: Callable[[], str]
    window: wx.Window
    applies: Callable[[Terminal], bool]
    shown: Callable[[], None] | None = None
    focus: Callable[[], None] | None = None
    console_mark: Callable[[str], bool] | None = None
    left: Callable[[str], None] | None = None
