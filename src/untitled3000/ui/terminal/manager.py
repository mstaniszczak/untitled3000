"""The terminals of one window (``frame.ext.get("terminal")``) — docs/dev/terminal.md.

:class:`TerminalManager` owns every terminal of the window, of every project:

* **creating** one (:meth:`~TerminalManager.new_terminal`): the profile is resolved off the
  GUI thread (``.untitled/project.json`` overrides, the program looked up on ``PATH``,
  ``core/terminal_profiles``), the xterm.js instance is created, and the process starts
  once the page reported its size — so the program starts at the right size;
* **Claude Code terminals** get a :class:`~untitled3000.core.claude_target.ClaudeTarget`
  in the window's shared :class:`~untitled3000.core.claude_target.TargetRegistry`
  (``frame.ext.get("claude_targets")``) *before* the process is spawned; launch hooks
  (:meth:`~TerminalManager.add_launch_hook`, the IDE bridge) may complete the target first
  (``with_bridge``) — the environment of the bridge then goes into the launch
  (``claude_target.launch_spec``); the pid follows with ``with_pid``; the target is removed
  when the process ends;
* **pinned alive** (ARCHITECTURE §7): a project with a live terminal is never freed by
  ``projects.keep_warm`` (workspace hook ``keep_alive``); switching projects only hides its
  terminals (their xterm.js instances keep receiving output); closing the window asks first
  while Claude Code runs (``close_warnings``) and then kills every process tree;
* **typing a prompt into Claude Code** — :meth:`~TerminalManager.send_when_idle` implements
  the :class:`~untitled3000.core.claude_target.PromptSink` (heuristic:
  ``services/terminal/prompt.py``): sent at once when Claude Code is idle at its prompt
  with an empty input; while it is busy at most **one** prompt per terminal waits (a new
  one replaces it; it expires after ``terminal.claude.queue_timeout_s``; listeners of
  :meth:`~TerminalManager.on_prompt_event` see what happens to it, the Claude actions show
  it in the status bar); text in Claude Code's input is never mixed with ours unless the
  caller says so (``if_input``);
* **the active Claude Code** of a project follows the focus: focusing or selecting a Claude
  Code terminal makes it the registry's active target (``TargetRegistry.set_active``);
* **links** — ``path:line[:col]``, ``file:`` URLs and Python tracebacks in the output
  become Ctrl+click links (``services/terminal/links.py``): the page asks for the links of
  a line, the paths are mapped like the terminal sees them (WSL / container paths) and
  checked off the GUI thread (cached), a click opens the file at the line.

GUI thread only.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx

from untitled3000 import platform
from untitled3000.core.async_bridge import Cancellable, run_async
from untitled3000.core.claude_target import (
    ClaudeTarget,
    InputMode,
    PromptEvent,
    PromptEventKind,
    SendResult,
    TargetRegistry,
    WaitingPrompt,
)
from untitled3000.core.disposable import Disposable
from untitled3000.core.paths import display_name, path_key
from untitled3000.core.terminal_views import CONSOLE, shown_key, tab_labels

if TYPE_CHECKING:
    from untitled3000.core.terminal_profiles import ComposeLaunch, LaunchPlan, Profile
    from untitled3000.core.theme import Theme
    from untitled3000.services.terminal.prompt import IdleTracker, ModeTracker, TurnWatch
    from untitled3000.services.terminal.session import TerminalProcess
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.terminal.pane import TerminalPane
    from untitled3000.ui.terminal.view import TerminalView

log = logging.getLogger(__name__)

PANE = "terminal"
TARGETS_SERVICE = "claude_targets"
DEFAULT_SIZE = (100, 30)
PUMP_INTERVAL = 0.25  # s between checks while prompts are queued
LINK_CACHE_S = 10.0  # s a "this file exists" answer for terminal links is reused

#: ``launch hook(target, proceed)``: called before a Claude Code process is spawned; call
#: ``proceed()`` once (synchronously or later) when the target is complete.
type LaunchHook = Callable[[ClaudeTarget, Callable[[], None]], None]
#: ``await resolver(profile, root, folder, options)`` -> the :class:`ComposeLaunch` of a
#: profile whose command is only known after asking another tool (kind ``compose``: the
#: Docker support); runs on the AsyncRuntime loop, may raise (the terminal then fails with
#: the message).
type ProfileResolver = Callable[
    [Profile, Path | None, Path, dict[str, Any]], Coroutine[Any, Any, ComposeLaunch]
]

_CURRENT: Any = object()  # new_terminal(root=…) default: the window's current project


def _mode_tracker() -> ModeTracker:
    # imported with the first terminal, not at startup
    from untitled3000.services.terminal.prompt import ModeTracker

    return ModeTracker()


@dataclass(frozen=True, slots=True)
class _Waiting:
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
    waiting: _Waiting | None = None  # the one prompt waiting for a busy Claude Code
    gating: bool = False  # a prompt waits for the before-prompt gate (a checkpoint)
    gate_id: int = 0  # the current gate (a late proceed() of an older one does nothing)
    turn: TurnWatch | None = None  # the editor's last prompt: its turn has not ended yet
    echo_at: float = 0.0  # time.monotonic() of the last output (submit after a paste)
    hooks_pending: int = 0
    hook_timer: Cancellable | None = None
    title: str = ""  # the tab's label instead of the profile's
    close_on_exit: str | None = None  # instead of the setting terminal.close_on_exit
    options: dict[str, Any] = field(default_factory=dict)  # for a profile resolver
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


class TerminalManager:
    def __init__(self, frame: MainFrame, pane: TerminalPane) -> None:
        self.frame = frame
        self.app = frame.app
        self.dispatcher = frame.app.dispatcher
        self.pane = pane
        self.view: TerminalView | None = None
        self.terminals: dict[str, Terminal] = {}
        self.active: dict[str, str] = {}  # project key → terminal id shown for it
        #: the views a tab can show in place of its console, by key (:meth:`add_tab_view`)
        self.tab_views: dict[str, TabView] = {}
        #: terminal id → the key of the view its tab shows (absent: its console)
        self.tab_view_of: dict[str, str] = {}
        self.closed = False
        self.clock: Callable[[], float] = time.monotonic
        self._n = 0
        self._hooks: list[LaunchHook] = []
        self._resolvers: dict[str, ProfileResolver] = {}
        self._pump_timer: Cancellable | None = None
        self._last_report_request: dict[str, float] = {}
        self._auto_started: set[str] = set()
        self._prompt_listeners: list[Callable[[PromptEvent], None]] = []
        #: ``gate(terminal_id, root, text, proceed)`` runs before a prompt is typed; the prompt
        #: is typed when it calls ``proceed()`` (once). The agent changes review takes its
        #: checkpoint there. None: typed at once.
        self.before_prompt: Callable[[str, Path | None, str, Callable[[], None]], None] | None = (
            None
        )
        self._turn_listeners: list[Callable[[str, Path | None], None]] = []
        self._turn_timer: Cancellable | None = None
        self._link_cache: dict[str, tuple[bool, float]] = {}  # path → (is a file, when)
        # font / colours / key settings apply to open terminals at once
        self._settings_sub = self.app.settings.subscribe(self._settings_changed)
        ext = frame.ext
        if ext.has(TARGETS_SERVICE):
            self.targets: TargetRegistry = ext.get(TARGETS_SERVICE)
        else:
            self.targets = TargetRegistry()
            ext.provide(TARGETS_SERVICE, self.targets)

    # == settings ==========================================================================
    def setting(self, key: str, default: Any) -> Any:
        v = self.app.settings.get(f"terminal.{key}", default)
        return default if v is None else v

    def profiles(self) -> dict[str, Profile]:
        from untitled3000.core.terminal_profiles import parse_profiles

        raw = self.app.settings.get("terminal.profiles", {})  # one key, not a full merge
        profiles, errors = parse_profiles(raw)
        for e in errors:
            log.warning("settings: %s", e)
        return profiles

    def available_profiles(self) -> list[Profile]:
        from untitled3000.core.terminal_profiles import available

        return available(self.profiles())

    def picker_profiles(self) -> list[Profile]:
        """The profiles the pickers offer (*New Terminal…*, the pane's + menu): without the
        Claude Code profiles while the window hides the Claude integration
        (``ui/bridge/presence.py``)."""
        from untitled3000.ui.bridge.presence import claude_shown

        profiles = self.available_profiles()
        if claude_shown(self.frame):
            return profiles
        claude = str(self.setting("claude_profile", "claude") or "claude")
        return [p for p in profiles if p.kind != "claude" and p.id != claude]

    def _settings_changed(self, keys: set[str]) -> None:
        if self.closed or self.view is None or self.view.web is None:
            return
        if any(k.startswith(("terminal.", "editor.font")) for k in keys):
            self._configure_view()
            self.apply_theme(self.app.theme)

    # == queries ===========================================================================
    def _key(self, root: Path | None) -> str:
        return path_key(root) if root is not None else ""

    def of_project(self, root: Path | None) -> list[Terminal]:
        key = self._key(root)
        return [t for t in self.terminals.values() if self._key(t.root) == key]

    def current(self) -> Terminal | None:
        """The terminal shown for the current project."""
        root = self.frame.project_root
        tid = self.active.get(self._key(root))
        t = self.terminals.get(tid) if tid else None
        if t is None:
            mine = self.of_project(root)
            t = mine[-1] if mine else None
        return t

    def has_live_process(self, root: Path | None) -> bool:
        return any(t.alive for t in self.of_project(root))

    def claude_running(self, root: Path | None) -> bool:
        """A Claude Code terminal of this project is starting or running."""
        return any(t.is_claude and t.alive for t in self.of_project(root))

    def running_claude(self) -> list[str]:
        """Close warnings: one line per project where Claude Code runs."""
        names: list[str] = []
        for t in self.terminals.values():
            if t.is_claude and t.alive:
                name = display_name(t.root) if t.root is not None else "the scratch window"
                line = f"Claude Code is running in {name}"
                if line not in names:
                    names.append(line)
        return names

    def project_badge(self, root: Path | None) -> str:
        """A short marker for the project switcher: running terminals / Claude Code."""
        live = [t for t in self.of_project(root) if t.alive]
        if not live:
            return ""
        if any(t.is_claude for t in live):
            return "● Claude Code running"
        return f"● {len(live)} terminal{'s' if len(live) > 1 else ''} running"

    def claude_targets(self, root: Path | None = _CURRENT) -> list[ClaudeTarget]:
        """Live Claude Code targets of a project (default: the current one), oldest first."""
        if root is _CURRENT:
            root = self.frame.project_root
        return self.targets.for_project(root) if root is not None else []

    def terminal_for_target(self, target: ClaudeTarget) -> Terminal | None:
        return self.terminals.get(target.terminal_id)

    # == pane / view =======================================================================
    def pane_shown(self) -> bool:
        return self.frame.panes.is_shown(PANE)

    def show_pane(self, show: bool = True) -> None:
        if self.pane_shown() != show:
            self.frame.panes.show(PANE, show)
            self.frame.after_layout_change()

    def on_pane_shown(self) -> None:
        """The pane became visible (layout change): refresh; with ``terminal.start_on_show``
        start the project's default terminal when it has none (once per project)."""
        self.refresh()
        root = self.frame.project_root
        key = self._key(root)
        if self.of_project(root) or key in self._auto_started:
            return
        if not bool(self.setting("start_on_show", True)):
            return
        self._auto_started.add(key)
        # after the layout settled (and after the first paint at startup)
        self.dispatcher.call_later(0.2, lambda: self._auto_start(root))

    def _auto_start(self, root: Path | None) -> None:
        if self.closed or self.frame.project_root != root or self.of_project(root):
            return
        if self.pane_shown():
            self.new_terminal(focus=False)

    def ensure_view(self) -> TerminalView | None:
        if self.view is not None:
            return self.view if self.view.web is not None else None
        from untitled3000.ui.terminal.view import TerminalView

        view = TerminalView(self.pane, self, self.dispatcher)
        self.view = view
        self.pane.attach_view(view)
        dev = bool(self.setting("dev_tools", False))
        if not view.ensure_built(dev_tools=dev):
            return None
        self._configure_view()
        self.apply_theme(self.app.theme)
        return view

    def _configure_view(self) -> None:
        view = self.view
        if view is None:
            return
        from untitled3000.services.terminal.keys import editor_keys

        firsts = [b.keys[0] for b in self.app.keymap.bindings() if b.keys]
        extra = [str(k) for k in self.setting("editor_keys", []) if isinstance(k, str)]
        view.call(
            "configure",
            {
                "editorKeys": editor_keys(firsts, always=extra),
                "forwardKeys": wx.Platform == "__WXMSW__",
                "quietMs": int(float(self.setting("claude.quiet_ms", 700))),
                "emptyText": "No terminal in this project — press + to start one",
            },
        )

    def apply_theme(self, theme: Theme) -> None:
        self.pane.apply_theme(theme)
        view = self.view
        if view is None or view.web is None:
            return
        from untitled3000.services.terminal.theme import xterm_theme

        face = str(self.setting("font_face", "") or "") or str(
            self.app.settings.get("editor.font_face", "Consolas")
        )
        size = float(self.setting("font_size", 0) or 0) or float(
            self.app.settings.get("editor.font_size", 11)
        )
        family = f'"{face}", Consolas, "Cascadia Mono", "DejaVu Sans Mono", monospace'
        view.call(
            "setTheme",
            {
                "theme": xterm_theme(theme),
                "fontFamily": family,
                "fontSize": round(size * 4 / 3, 1),  # points → CSS pixels
                "cursorBlink": bool(self.setting("cursor_blink", True)),
                "cursorStyle": str(self.setting("cursor_style", "block")),
                "scrollback": int(self.setting("scrollback", 10000)),
                "lineHeight": float(self.setting("line_height", 1.0) or 1.0),
            },
        )

    def refresh(self) -> None:
        """Show the current project's terminals in the strip and its active one."""
        if self.closed:
            return
        from untitled3000.ui.terminal.pane import TabItem

        root = self.frame.project_root
        mine = self.of_project(root)
        cur = self.current()
        items = [TabItem(t.id, t.label, t.alive, t.is_claude, self.tooltip(t)) for t in mine]
        self.pane.strip.set_items(items, cur.id if cur else None)
        view = self.view
        if view is not None and view.web is not None:
            view.call("show", cur.id if cur else None, False)
        self.refresh_tab_views()

    # == the views of a tab (Console | …) ==================================================
    def add_tab_view(self, view: TabView) -> Disposable:
        """Offer ``view`` in the tabs of the terminals it applies to (see :class:`TabView`)."""
        self.tab_views[view.key] = view
        self.pane.add_extra(view.key, view.window)
        self.refresh_tab_views()

        def remove() -> None:
            if self.tab_views.get(view.key) is view:
                del self.tab_views[view.key]
                self.pane.remove_extra(view.key)
                self.refresh_tab_views()

        return Disposable(remove)

    def views_of(self, t: Terminal | None) -> list[TabView]:
        return [v for v in self.tab_views.values() if t is not None and v.applies(t)]

    def view_key(self, t: Terminal | None) -> str:
        """What ``t``'s tab shows: the key of one of its views, else the console."""
        if t is None:
            return CONSOLE
        return shown_key(self.tab_view_of.get(t.id), (v.key for v in self.views_of(t)))

    def tab_view_visible(self, key: str) -> bool:
        """The view ``key`` is on screen: the pane is shown and the current terminal's tab
        shows it."""
        return self.pane_shown() and self.view_key(self.current()) == key

    def refresh_tab_views(self) -> None:
        """Bring the pane's bottom tabs and its body in line with the current terminal (its
        views, the one shown, their labels); tell the views whose tab is on screen."""
        if self.closed or not self.pane:
            return
        cur = self.current()
        views = self.views_of(cur)
        key = self.view_key(cur)
        attention = cur is not None and any(
            v.console_mark is not None and v.console_mark(cur.id) for v in views
        )
        self.pane.show_views(tab_labels([(v.key, v.title()) for v in views], key, attention), key)
        if views and self.pane_shown():
            for view in views:
                if view.shown is not None:
                    view.shown()

    def show_tab_view(self, terminal_id: str, key: str, *, focus: bool = True) -> None:
        """Show the view ``key`` (or the console) in ``terminal_id``'s tab."""
        t = self.terminals.get(terminal_id)
        if t is None:
            return
        before = self.view_key(t)
        if key == CONSOLE:
            self.tab_view_of.pop(t.id, None)
        else:
            self.tab_view_of[t.id] = key
        after = self.view_key(t)
        if before != CONSOLE and after == CONSOLE:
            left = self.tab_views.get(before)
            if left is not None and left.left is not None:
                left.left(t.id)
        self.refresh_tab_views()
        if focus and t is self.current():
            self.focus()

    def tooltip(self, t: Terminal) -> str:
        """The tab's tool tip: for Claude Code its configuration folder."""
        if not t.is_claude or t.target is None:
            return ""
        from untitled3000.core.claude_target import config_dir_label

        return f"Claude Code · {config_dir_label(t.target)}"

    def select(self, tid: str, *, focus: bool = True) -> None:
        t = self.terminals.get(tid)
        if t is None:
            return
        self.active[self._key(t.root)] = tid
        if t.is_claude:
            self.targets.set_active(tid)
        self.refresh()
        if focus and self.view is not None:
            self.view.call("show", tid, True)
            self._focus_web()

    def focus(self) -> None:
        """Give the keyboard to the current tab: its console, or the view it shows."""
        t = self.current()
        if t is None:
            return
        if self.view is not None and self.view_key(t) == CONSOLE:
            self.view.call("focus", t.id)
        self._focus_web()

    def _focus_web(self) -> None:
        """Give the keyboard to what the current tab shows: its console, or its view."""
        shown = self.tab_views.get(self.view_key(self.current()))
        if shown is not None:
            if shown.focus is not None and self.pane_shown():
                shown.focus()
            return
        view = self.view
        if view is not None and view.web is not None and self.pane_shown():
            view.web.SetFocus()

    def reveal(self, terminal_id: str, *, focus: bool = False) -> bool:
        """Show the pane with this terminal (its project must be the current one)."""
        t = self.terminals.get(terminal_id)
        if t is None or self._key(t.root) != self._key(self.frame.project_root):
            return False
        self.show_pane(True)
        self.select(terminal_id, focus=focus)
        return True

    # == creating ==========================================================================
    def new_terminal(
        self,
        profile_id: str | None = None,
        *,
        root: Path | None = _CURRENT,
        folder: Path | None = None,
        focus: bool = True,
        claude: bool = False,
        title: str = "",
        close_on_exit: str | None = None,
        options: dict[str, Any] | None = None,
        profile: Profile | None = None,
    ) -> Terminal | None:
        """Start a terminal with ``profile_id`` (default: the project's default profile, or
        its Claude Code profile with ``claude``) in ``folder`` (default: the project).
        ``profile`` is a profile made for this one terminal (a command to run: it is not in
        ``terminal.profiles`` and wins over ``profile_id``).

        ``title`` replaces the profile's name on the tab, ``close_on_exit`` the setting
        ``terminal.close_on_exit`` (``"never"`` keeps a command's output), ``options`` go
        to the profile resolver of the profile's kind (:meth:`add_profile_resolver`)."""
        if self.closed:
            return None
        if root is _CURRENT:
            root = self.frame.project_root
        here = self._key(root) == self._key(self.frame.project_root)
        self._n += 1
        tid = f"t{self._n}"
        t = Terminal(
            tid,
            root,
            folder or root or Path.home(),
            want_claude=claude,
            title=title,
            close_on_exit=close_on_exit,
            options=dict(options or {}),
        )
        if profile is not None:
            profile_id = profile.id
            t.profile = profile
        elif profile_id is not None:
            prof = self.profiles().get(profile_id)
            if prof is not None:
                t.profile = prof
        self.terminals[tid] = t
        if here:
            self.active[self._key(root)] = tid
            self.show_pane(True)
        view = self.ensure_view()
        if view is None:
            self._fail(t, "no web view engine is available for the terminal")
            return t
        if here:
            view.call("create", tid, {})
            view.call("show", tid, focus)
            if focus:
                self._focus_web()
        else:
            cols, rows = self._size_hint()
            view.call("create", tid, {"cols": cols, "rows": rows})
        self.refresh()
        self._resolve(t, profile_id, profile)
        return t

    def start_claude(self, root: Path | None = _CURRENT, *, focus: bool = True) -> Terminal | None:
        """A new Claude Code terminal (the project's Claude Code profile)."""
        return self.new_terminal(None, root=root, focus=focus, claude=True)

    def add_profile_resolver(self, kind: str, resolver: ProfileResolver) -> Disposable:
        """Resolve profiles of ``kind`` (``compose``) before they start (the type
        :data:`ProfileResolver`); one resolver per kind."""
        if kind in self._resolvers:
            raise ValueError(f"a resolver for {kind!r} profiles exists already")
        self._resolvers[kind] = resolver

        def remove() -> None:
            self._resolvers.pop(kind, None)

        return Disposable(remove)

    def _size_hint(self) -> tuple[int, int]:
        for t in self.terminals.values():
            if t.size is not None:
                return t.size
        return DEFAULT_SIZE

    def _resolve(self, t: Terminal, profile_id: str | None, one_off: Profile | None = None) -> None:
        profiles = self.profiles()
        if one_off is not None:
            profiles = {**profiles, one_off.id: one_off}
        user_default = str(self.setting("default_profile", "") or "")
        user_claude = str(self.setting("claude_profile", "claude") or "claude")
        env = dict(os.environ)
        root, folder = t.root, t.folder
        # an untrusted folder's project.json does not choose Claude Code's configuration
        # folder (its hooks run programs): core.settings_scope.MACHINE_PROJECT_KEYS
        trusted = self.app.trust.is_trusted(root)

        def work() -> tuple[Profile, ClaudeTarget, str | None]:
            from untitled3000.core.project import load_project_config
            from untitled3000.core.terminal_profiles import (
                claude_config_dir,
                claude_profile_id,
                default_profile_id,
                plan_target,
                program_candidates,
            )
            from untitled3000.services.terminal.pty import find_program

            project: dict[str, Any] = {}
            if root is not None:
                cfg, _err = load_project_config(root / ".untitled" / "project.json")
                project = (
                    cfg.raw if trusted else {k: v for k, v in cfg.raw.items() if k != "claude"}
                )
            if profile_id is not None:
                pid: str | None = profile_id
            elif t.want_claude:
                pid = claude_profile_id(profiles, project=project, user_default=user_claude)
            else:
                pid = default_profile_id(
                    profiles, project_root=root, project=project, user_default=user_default
                )
            if pid is None or pid not in profiles:
                raise ValueError(f"no terminal profile {pid or ''!r}".replace(" ''", ""))
            profile = profiles[pid]
            target = plan_target(profile, terminal_id=t.id, project_root=root, folder=folder)
            if profile.kind == "claude":
                config_dir[0] = claude_config_dir(
                    profile, project=project, user_setting=user_config_dir
                )
            program = None
            if target.kind != "wsl" and profile.kind not in resolvers:
                for cand in program_candidates(profile, env):
                    program = find_program(cand, env)
                    if program is not None:
                        break
            return profile, target, program

        resolvers = dict(self._resolvers)
        user_config_dir = str(self.app.settings.get("claude.config_dir", "") or "")
        config_dir = [""]  # the profile's CLAUDE_CONFIG_DIR, unexpanded

        async def job() -> tuple[Profile, ClaudeTarget, str | None, ComposeLaunch | None]:
            from untitled3000.core.terminal_profiles import (
                expand_home,
                needs_home,
                with_config_dir,
            )
            from untitled3000.services.terminal.pty import find_program

            profile, target, program = await asyncio.to_thread(work)
            wanted = config_dir[0]
            if wanted and needs_home(wanted):
                if target.kind == "wsl":  # "~" is the Linux home of that distribution
                    from untitled3000.services.wsl_env import ENVIRONMENT

                    assert target.distro is not None
                    net = await ENVIRONMENT.detect(target.distro, boot=True)
                    if not net.home:
                        raise ValueError(
                            f"claude.config_dir {wanted!r}: the home folder in "
                            f"{target.distro} is unknown — use an absolute Linux path"
                        )
                    wanted = expand_home(wanted, net.home, posix=True)
                else:
                    home = str(Path.home())
                    wanted = expand_home(wanted, home, posix=target.kind == "posix")
            profile = with_config_dir(profile, wanted)
            resolver = resolvers.get(profile.kind)
            if profile.kind == "compose" and resolver is None:
                raise ValueError("compose profiles need the Docker support")
            if resolver is None:
                return profile, target, program, None
            launch = await resolver(profile, root, folder, t.options)
            if target.kind != "wsl":
                program = await asyncio.to_thread(find_program, launch.program, env)
            return profile, target, program, launch

        run_async(
            self.app.runtime,
            self.dispatcher,
            job(),
            on_done=lambda r: self._resolved(t, *r, config_dir=config_dir[0]),
            on_error=lambda e: self._fail(t, str(e) or type(e).__name__),
        )

    def _resolved(
        self,
        t: Terminal,
        profile: Profile,
        target: ClaudeTarget,
        program: str | None,
        compose: ComposeLaunch | None = None,
        *,
        config_dir: str = "",
    ) -> None:
        if self.closed or t.id not in self.terminals or t.state != "resolving":
            return
        if profile.kind == "claude":  # for the tab's tool tip and the bridge status
            from dataclasses import replace

            from untitled3000.core.terminal_profiles import CONFIG_DIR_ENV

            inherited = "" if target.kind == "wsl" else os.environ.get(CONFIG_DIR_ENV, "")
            shown = config_dir or inherited
            target = replace(
                target, config_dir=shown, config_inherited=bool(shown) and not config_dir
            )
        t.profile, t.target, t.program, t.compose = profile, target, program, compose
        if compose is not None and not t.title:
            t.title = compose.title
        if target.kind != "wsl" and program is None and profile.kind != "wsl":
            names = compose.program if compose else ", ".join(profile.command) or profile.name
            hint = ""
            if profile.kind == "claude":
                from untitled3000.core.claude_presence import host_install_hint

                hint = host_install_hint(profile.id)
            elif compose is not None:
                hint = " — install Docker (Docker Desktop) or set docker.docker_path"
            self._fail(t, f"{names}: not found on PATH{hint}")
            return
        t.state = "waiting"
        if profile.kind == "claude":
            from untitled3000.services.terminal.prompt import (
                DEFAULT_BUSY_PATTERN,
                DEFAULT_CHIP_PATTERN,
                DEFAULT_NOT_READY_PATTERN,
                DEFAULT_PROMPT_PATTERN,
                IdleTracker,
            )

            t.idle = IdleTracker(
                quiet=float(self.setting("claude.quiet_ms", 700)) / 1000.0,
                busy_pattern=str(self.setting("claude.busy_pattern", DEFAULT_BUSY_PATTERN)),
                prompt_pattern=str(self.setting("claude.prompt_pattern", DEFAULT_PROMPT_PATTERN)),
                not_ready_pattern=str(
                    self.setting("claude.not_ready_pattern", DEFAULT_NOT_READY_PATTERN)
                ),
                chip_pattern=str(self.setting("claude.context_chip_pattern", DEFAULT_CHIP_PATTERN)),
            )
            if self.view is not None:
                self.view.call("create", t.id, {"watch": True})
            if self.targets.get(t.id) is None:
                self.targets.add(target)
            hooks = list(self._hooks)
            t.hooks_pending = len(hooks)
            if hooks:
                timeout = float(self.setting("claude.bridge_timeout_s", 5))
                t.hook_timer = self.dispatcher.call_later(timeout, lambda: self._hooks_done(t))
            for hook in hooks:
                done = [False]

                def proceed(t: Terminal = t, done: list[bool] = done) -> None:
                    if done[0]:
                        return
                    done[0] = True
                    t.hooks_pending -= 1
                    if t.hooks_pending <= 0:
                        self._hooks_done(t)

                try:
                    hook(self.targets.get(t.id) or target, proceed)
                except Exception:
                    log.exception("terminal: launch hook failed")
                    proceed()
        self.refresh()
        self._maybe_spawn(t)

    def _hooks_done(self, t: Terminal) -> None:
        t.hooks_pending = 0
        if t.hook_timer is not None:
            t.hook_timer.cancel()
            t.hook_timer = None
        self._maybe_spawn(t)

    def _maybe_spawn(self, t: Terminal) -> None:
        if self.closed or t.state != "waiting" or t.size is None or t.hooks_pending > 0:
            return
        profile = t.profile
        assert profile is not None
        from untitled3000.core.terminal_profiles import plan_launch
        from untitled3000.services.terminal.session import TerminalProcess

        target = t.target
        if profile.kind == "claude":
            target = self.targets.get(t.id) or target  # completed by the bridge
        try:
            plan = plan_launch(
                profile,
                terminal_id=t.id,
                project_root=t.root,
                folder=t.folder,
                base_env=platform.user_environment(),
                program=t.program,
                target=target,
                env_via="wslenv" if self.setting("claude.env_via", "argv") == "wslenv" else "argv",
                compose=t.compose,
            )
        except ValueError as e:
            self._fail(t, str(e))
            return
        t.plan = plan
        cols, rows = t.size
        spec = plan.spec
        log.info("terminal %s: %s", t.id, spec.display)
        t.process = TerminalProcess(
            spec.argv,
            env=spec.env,
            cwd=str(spec.cwd) if spec.cwd is not None else None,
            post=self.dispatcher.post,
            cols=cols,
            rows=rows,
            on_started=lambda pid: self._started(t, pid),
            on_output=lambda text: self._output(t, text),
            on_exit=lambda code, err: self._exited(t, code, err),
            spawner=self.spawner(),
        )
        t.state = "running"
        t.process.start()
        self.refresh()

    def spawner(self) -> Any:
        """The PTY factory (tests replace it with a fake PTY)."""
        from untitled3000.services.terminal.pty import spawn_pty

        return spawn_pty

    # == process events ====================================================================
    def _started(self, t: Terminal, pid: int | None) -> None:
        if t.is_claude:
            cur = self.targets.get(t.id)
            if cur is not None:
                self.targets.update(cur.with_pid(pid))

    def _output(self, t: Terminal, text: str) -> None:
        if self.closed:
            return
        t.seq += 1
        t.echo_at = time.monotonic()
        if t.idle is not None:
            t.idle.output(self.clock())
            t.idle.output_seq = t.seq
        t.modes.feed(text)
        if self.view is not None:
            self.view.write(t.id, text, t.seq)

    def _exited(self, t: Terminal, code: int | None, error: str | None) -> None:
        if self.closed:
            return
        t.exit_code, t.error = code, error
        if error:
            self._fail(t, error)
            return
        t.state = "exited"
        self._ended(t)
        msg = f"process exited with code {code}" if code is not None else "process ended"
        if t.is_claude and code == 127 and t.target is not None and t.target.kind == "wsl":
            from untitled3000.core.claude_presence import WSL_INSTALL

            msg += (
                f" — is Claude Code installed in {t.target.distro}? Install it there "
                f"({WSL_INSTALL})"
            )
        target = t.target
        if t.compose is not None and code == 127 and target is not None and target.kind == "wsl":
            msg += (
                f" — is docker available in {target.distro}? With Docker Desktop: "
                "Settings → Resources → WSL integration"
            )
        self._note(t, msg)
        policy = t.close_on_exit or str(self.setting("close_on_exit", "clean"))
        if policy == "always" or (policy == "clean" and code == 0):
            self.close(t)
        else:
            self.refresh()

    def _fail(self, t: Terminal, error: str) -> None:
        t.state = "failed"
        t.error = error
        self._ended(t)
        self._note(t, f"could not start: {error}")
        self.refresh()

    def _ended(self, t: Terminal) -> None:
        if t.hook_timer is not None:
            t.hook_timer.cancel()
            t.hook_timer = None
        if t.waiting is not None:
            log.info("terminal %s ended: its waiting prompt was dropped", t.id)
            self._drop_waiting(t, "dropped", "Claude Code ended")
        if self.targets.get(t.id) is not None:
            self.targets.remove(t.id)

    def _note(self, t: Terminal, text: str) -> None:
        if self.view is not None:
            t.seq += 1
            self.view.write(t.id, f"\r\n\x1b[2m[{text}]\x1b[0m\r\n", t.seq)

    # == commands ==========================================================================
    def kill(self, t: Terminal | None = None) -> None:
        """Kill the terminal's process tree; a terminal that already ended is closed."""
        t = t or self.current()
        if t is None:
            return
        if t.process is not None and t.process.alive:
            t.process.kill()
        elif t.alive:  # not started yet
            self._fail(t, "killed")
        else:
            self.close(t)

    def close(self, t: Terminal) -> None:
        """Remove a terminal (its process must have ended — :meth:`kill` first)."""
        if t.process is not None and t.process.alive:
            t.process.kill()
        self._ended(t)
        self.terminals.pop(t.id, None)
        self.tab_view_of.pop(t.id, None)
        key = self._key(t.root)
        if self.active.get(key) == t.id:
            mine = self.of_project(t.root)
            if mine:
                self.active[key] = mine[-1].id
            else:
                self.active.pop(key, None)
        if self.view is not None:
            self.view.drop(t.id)
            self.view.call("dispose", t.id)
        self.refresh()

    def clear(self, t: Terminal | None = None) -> None:
        t = t or self.current()
        if t is not None and self.view is not None:
            self.view.call("clear", t.id)

    def kill_all(self) -> None:
        """The window closes: every process tree dies (also via the job objects)."""
        self.closed = True
        self._settings_sub.dispose()
        if self._pump_timer is not None:
            self._pump_timer.cancel()
        if self._turn_timer is not None:
            self._turn_timer.cancel()
            self._turn_timer = None
        for t in list(self.terminals.values()):
            if t.hook_timer is not None:
                t.hook_timer.cancel()
            if t.process is not None and t.process.alive:
                t.process.kill()

    # == workspace hooks ===================================================================
    def workspace_shown(self, root: Path | None, warm: bool) -> None:
        self.refresh()

    def workspace_discarded(self, root: Path | None) -> None:
        for t in self.of_project(root):
            if not t.alive:
                self.close(t)

    # == the page (ViewHost) ===============================================================
    def page_ready(self) -> None:
        self.refresh()

    def page_created(self, tid: str, cols: int, rows: int) -> None:
        t = self.terminals.get(tid)
        if t is not None:
            t.size = (cols, rows)
            self._maybe_spawn(t)

    def page_input(self, tid: str, data: str) -> None:
        t = self.terminals.get(tid)
        if t is None or t.process is None:
            return
        from untitled3000.services.terminal.prompt import is_terminal_reply

        # the terminal's own reports (focus in / out, ...) are not the user typing: they
        # must not hold a prompt back or count as text typed into Claude Code
        if t.idle is not None and not is_terminal_reply(data):
            t.idle.input(self.clock())
        t.process.write(data)

    def page_resized(self, tid: str, cols: int, rows: int) -> None:
        t = self.terminals.get(tid)
        if t is None:
            return
        t.size = (cols, rows)
        if t.process is not None:
            t.process.resize(cols, rows)

    def page_title(self, tid: str, title: str) -> None:
        t = self.terminals.get(tid)
        if t is not None:
            t.shell_title = title

    def page_key(self, key: str) -> None:
        """An editor shortcut pressed inside the terminal (the page forwarded it)."""
        from untitled3000.core.keymap import format_keys

        frame = self.frame
        if not key:
            return
        res = frame.resolver.feed(key, frame.context_keys())
        view = self.view
        if res.kind == "pending":
            frame.set_status_message(
                f"{format_keys(res.sequence)} was pressed. Waiting for second key...", timeout=0
            )
            if view is not None:
                view.call("capture", True)
            return
        if view is not None:
            view.call("capture", False)
        if res.kind == "command" and res.binding is not None:
            b = res.binding
            frame.set_status_message("")
            cmd, args = b.command, dict(b.args)

            def run() -> None:
                frame.run_command(cmd, args, "key")

            self.dispatcher.post(run)  # after the message handler unwinds (modal dialogs)
        elif res.kind == "cancelled":
            frame.set_status_message("")

    def page_copy(self, text: str) -> None:
        if text and wx.TheClipboard.Open():
            try:
                wx.TheClipboard.SetData(wx.TextDataObject(text))
            finally:
                wx.TheClipboard.Close()

    def page_paste(self, tid: str, text: str | None = None) -> None:
        """Paste the clipboard (or ``text``, what the page's own paste event carried) into
        terminal ``tid``, without control characters (``prompt.clean_paste``). Text with a
        line break asks first when the program did not switch bracketed paste on (each line
        would run at once; ``terminal.confirm_multiline_paste``)."""
        from untitled3000.services.terminal.prompt import clean_paste, has_line_break

        if text is None:
            text = ""
            if wx.TheClipboard.Open():
                try:
                    data = wx.TextDataObject()
                    if wx.TheClipboard.GetData(data):
                        text = data.GetText()
                finally:
                    wx.TheClipboard.Close()
        text = clean_paste(text)
        t = self.terminals.get(tid)
        if not text or t is None or self.view is None:
            return
        if (
            not t.modes.bracketed_paste
            and has_line_break(text)
            and bool(self.setting("confirm_multiline_paste", True))
        ):
            pasted = text
            # after the page's message handler unwinds (a modal dialog)
            self.dispatcher.post(lambda: self._confirm_paste(tid, pasted))
            return
        self.view.call("paste", tid, text)

    def _confirm_paste(self, tid: str, text: str) -> None:
        from untitled3000.services.terminal.prompt import paste_question
        from untitled3000.ui.dialogs import confirm

        if self.closed or tid not in self.terminals:
            return
        ok = confirm(self.frame, paste_question(text), action="&Paste")
        view = self.view
        if self.closed or view is None or tid not in self.terminals:
            return
        if ok:
            view.call("paste", tid, text)
        view.call("focus", tid)

    def page_menu(self, tid: str, has_selection: bool) -> None:
        t = self.terminals.get(tid)
        view = self.view
        if t is None or view is None:
            return
        entries: list[tuple[str, Any]] = [
            ("Copy", (lambda: view.call("copy", tid)) if has_selection else None),
            ("Paste", lambda: self.page_paste(tid)),
            ("Select All", lambda: view.call("selectAll", tid)),
            ("Clear", lambda: self.clear(t)),
            ("-", None),
            ("New Terminal", lambda: self.new_terminal()),
            ("Kill Terminal" if t.alive else "Close Terminal", lambda: self.kill(t)),
        ]
        self.pane.popup(entries)

    def page_hold(self, tid: str, held: bool) -> None:
        """The page queue of ``tid`` is long: its process waits (W-22)."""
        t = self.terminals.get(tid)
        if t is not None and t.process is not None:
            t.process.hold(held)

    def page_focus(self, tid: str, on: bool) -> None:
        if on:
            t = self.terminals.get(tid)
            if t is not None:
                self.active[self._key(t.root)] = tid
                if t.is_claude:
                    self.targets.set_active(tid)

    def page_screen(self, tid: str, msg: dict[str, Any]) -> None:
        t = self.terminals.get(tid)
        if t is None or t.idle is None:
            return
        from untitled3000.services.terminal.prompt import ScreenReport

        lines = tuple(str(x) for x in msg.get("lines", []) if isinstance(x, str))
        solid = tuple(str(x) for x in msg.get("solid", []) if isinstance(x, str))
        t.idle.screen(
            ScreenReport(lines, solid, int(msg.get("cursor", -1)), int(msg.get("seen", 0)))
        )
        if t.waiting is not None:
            self._pump()

    # == links ==============================================================================
    def page_links(self, tid: str, req: int, text: str) -> None:
        """The page asks for the file links of one (logical) line: candidates
        (``services/terminal/links.py``) mapped the way this terminal sees files, checked
        for existence off the GUI thread (cached :data:`LINK_CACHE_S`), answered with
        ``U3KT.links(id, req, [{start, end, path, line, col}])``."""
        t = self.terminals.get(tid)
        view = self.view
        if t is None or view is None or self.closed:
            return
        from untitled3000.services.terminal.links import find_links, host_paths

        matches = find_links(text)
        if not matches:
            view.call("links", tid, req, [])
            return
        from untitled3000.core.claude_target import PathMapper, PathNotMappable

        target = t.target
        mapper = target.mapper if target is not None else PathMapper()
        cwds: list[str] = []
        if target is not None:
            cwds.append(target.target_cwd)
            try:
                root = mapper.to_target(target.project_root)
            except PathNotMappable:
                root = None
            if root is not None and root not in cwds:
                cwds.append(root)
        compose = t.compose
        container = compose.paths if compose is not None else None
        container_cwd = compose.container_cwd if compose is not None else ""
        # a network share is only looked at when the terminal works on it itself
        trusted = [p for p in (t.root, t.folder) if p is not None]
        if target is not None:
            trusted += [target.project_root, target.cwd]
        cands = [
            (
                m,
                host_paths(
                    m.path,
                    mapper=mapper,
                    cwds=cwds,
                    container=container,
                    container_cwd=container_cwd,
                    trusted=trusted,
                ),
            )
            for m in matches
        ]
        now = time.monotonic()
        cache = self._link_cache
        unknown = sorted(
            {
                str(p)
                for _, paths in cands
                for p in paths
                if now - cache.get(str(p), (False, -1e9))[1] > LINK_CACHE_S
            }
        )

        def answer() -> None:
            if self.closed or self.view is None:
                return
            items = []
            for m, paths in cands:
                hit = next((str(p) for p in paths if cache.get(str(p), (False, 0))[0]), None)
                if hit is not None:
                    items.append(
                        {"start": m.start, "end": m.end, "path": hit, "line": m.line, "col": m.col}
                    )
            self.view.call("links", tid, req, items)

        if not unknown:
            answer()
            return

        def check() -> dict[str, bool]:
            return {p: os.path.isfile(p) for p in unknown}

        async def job() -> dict[str, bool]:
            return await asyncio.to_thread(check)

        def checked(found: dict[str, bool]) -> None:
            stamp = time.monotonic()
            for p, ok in found.items():
                cache[p] = (ok, stamp)
            if len(cache) > 2000:  # forget the oldest half
                for k in sorted(cache, key=lambda k: cache[k][1])[:1000]:
                    del cache[k]
            answer()

        run_async(self.app.runtime, self.dispatcher, job(), on_done=checked)

    def page_open(self, path: str, line: int, col: int) -> None:
        """A link was Ctrl+clicked: open the file in the editor at that line (column)."""
        if not path:
            return
        from untitled3000.core.textpos import Pos

        if line > 0:
            self.frame.open_at(Path(path), Pos(line - 1, max(0, col - 1)))
        else:
            self.frame.open_file(Path(path))

    # == the strip =========================================================================
    def strip_action(self, action: str, tid: str | None) -> None:
        t = self.terminals.get(tid) if tid else None
        if action == "select" and t is not None:
            self.select(t.id)
        elif action == "close" and t is not None:
            self.kill(t)
        elif action == "menu" and t is not None:
            self.select(t.id, focus=False)
            self.page_menu(t.id, False)
        elif action == "view" and tid:  # a bottom tab: ``tid`` is the view's key
            cur = self.current()
            if cur is not None:
                self.show_tab_view(cur.id, tid)
        elif action == "new":
            self.new_terminal()
        elif action == "profiles" or action == "pane_menu":
            self.pane.popup(self.profile_menu())
        elif action == "kill":
            self.kill()

    def profile_menu(self) -> list[tuple[str, Any]]:
        out: list[tuple[str, Any]] = [
            (f"New {p.label}", lambda pid=p.id: self.new_terminal(pid))
            for p in self.picker_profiles()
        ]
        return out or [("No terminal profiles (setting terminal.profiles)", None)]

    # == launch hooks (the IDE bridge) =====================================================
    def add_launch_hook(self, hook: LaunchHook) -> Disposable:
        """``hook(target, proceed)`` runs before every Claude Code process is spawned (after
        its target was added to the registry); the spawn waits until every hook called
        ``proceed()`` — at most ``terminal.claude.bridge_timeout_s`` seconds."""
        self._hooks.append(hook)

        def remove() -> None:
            if hook in self._hooks:
                self._hooks.remove(hook)

        return Disposable(remove)

    # == PromptSink ========================================================================
    def send_when_idle(
        self,
        target: ClaudeTarget,
        text: str,
        *,
        queue: bool = True,
        if_input: InputMode = "refuse",
    ) -> SendResult:
        """Type ``text`` into the Claude Code terminal of ``target`` as one bracketed paste
        (a trailing line break = press Enter after it) when it is idle at its prompt with an
        empty input. While it is busy the prompt waits (``queue``; one per terminal, a new
        one replaces it, it expires); a non-empty input answers ``input`` (``if_input``
        ``replace`` clears it first, ``append`` adds to it); a dialog, "not logged in" or the
        user typing there refuse it (services/terminal/prompt.py)."""
        t = self.terminals.get(target.terminal_id)
        if t is None or not t.is_claude:
            return SendResult("refused", "no Claude Code terminal for this target")
        if not t.alive:
            return SendResult("refused", "Claude Code is not running any more")
        if t.state != "running" or t.idle is None or t.process is None:
            if queue:
                return self._enqueue(t, text, if_input, "Claude Code is starting")
            return SendResult("refused", "Claude Code is starting")
        if t.gating:  # the last prompt waits for its checkpoint: this one after it
            if queue:
                return self._enqueue(t, text, if_input, "the editor is taking a checkpoint")
            return SendResult("refused", "the editor is taking a checkpoint")
        st = t.idle.state(self.clock())
        if st.kind == "idle":
            replaced = self._drop_waiting(t, "dropped", "a newer prompt was sent")
            self._type(t, text)
            return SendResult("sent", replaced=replaced)
        if st.kind == "input":
            if if_input == "refuse":
                return SendResult("input", st.reason, draft=st.draft)
            replaced = self._drop_waiting(t, "dropped", "a newer prompt was sent")
            self._type(t, text, if_input=if_input)
            return SendResult("sent", replaced=replaced)
        if st.kind in ("typing", "blocked") or not queue:
            return SendResult("refused", st.reason or "Claude Code is busy")
        self._request_report(t)
        return self._enqueue(t, text, if_input, st.reason)

    def _enqueue(self, t: Terminal, text: str, if_input: InputMode, reason: str) -> SendResult:
        replaced = self._drop_waiting(t, "dropped", "a newer prompt replaced it")
        now = self.clock()
        timeout = max(1.0, float(self.setting("claude.queue_timeout_s", 300)))
        rep = t.idle.report if t.idle is not None else None
        draft = t.idle.find_prompt(rep) if t.idle is not None and rep is not None else None
        t.waiting = _Waiting(WaitingPrompt(t.id, text, now, now + timeout), if_input, draft)
        self._emit(PromptEvent("queued", t.id, reason))
        self._schedule_pump()
        return SendResult("queued", reason, replaced=replaced)

    def waiting_prompts(self) -> list[WaitingPrompt]:
        """The prompts waiting for a busy Claude Code (at most one per terminal)."""
        return [t.waiting.prompt for t in self.terminals.values() if t.waiting is not None]

    def cancel_waiting(self, terminal_id: str | None = None) -> int:
        """Drop the waiting prompt of one terminal (``None``: of every terminal); how many."""
        n = 0
        for t in list(self.terminals.values()):
            if terminal_id is not None and t.id != terminal_id:
                continue
            if self._drop_waiting(t, "cancelled", "cancelled"):
                n += 1
        return n

    def on_prompt_event(self, listener: Callable[[PromptEvent], None]) -> Disposable:
        """``listener(PromptEvent)`` for every waiting prompt: queued, sent, expired,
        cancelled, dropped."""
        self._prompt_listeners.append(listener)

        def remove() -> None:
            if listener in self._prompt_listeners:
                self._prompt_listeners.remove(listener)

        return Disposable(remove)

    def _emit(self, event: PromptEvent) -> None:
        for fn in list(self._prompt_listeners):
            try:
                fn(event)
            except Exception:
                log.exception("terminal: prompt listener failed")

    def _drop_waiting(self, t: Terminal, kind: PromptEventKind, reason: str) -> bool:
        if t.waiting is None:
            return False
        t.waiting = None
        self._emit(PromptEvent(kind, t.id, reason))
        return True

    def _type(self, t: Terminal, text: str, *, if_input: InputMode = "refuse") -> None:
        proc = t.process
        if proc is None:
            return
        from untitled3000.services.terminal.prompt import (
            CLEAR_INPUT,
            CLEAR_KEY_DELAY,
            CLEAR_VERIFY_MAX,
            SUBMIT_SETTLE,
            SUBMIT_SETTLE_MAX,
            paste_payload,
        )

        keys: list[str] = []
        if if_input == "replace":
            raw = self.setting("claude.clear_input_keys", list(CLEAR_INPUT))
            keys = [raw] if isinstance(raw, str) else [str(k) for k in raw if isinstance(k, str)]
        elif if_input == "append":
            text = " " + text.lstrip()
        data, submit = paste_payload(text, bracketed=t.modes.bracketed_paste)
        delay = float(self.setting("claude.submit_delay_ms", 150)) / 1000.0

        def alive() -> bool:
            return t.state == "running" and t.process is proc

        def busy() -> None:  # the next prompt waits until Claude Code settles
            if t.idle is not None:
                t.idle.typed(self.clock())

        def enter(waited: float = 0.0) -> None:
            if not alive():
                return
            # the paste has settled: Claude Code's echo of it has stopped
            quiet = time.monotonic() - t.echo_at
            if quiet < SUBMIT_SETTLE and waited < SUBMIT_SETTLE_MAX:
                self.dispatcher.call_later(0.05, lambda: enter(waited + 0.05))
                return
            proc.write("\r")  # Enter as its own keystroke: a paste with line breaks stays text
            busy()
            self._arm_turn(t)

        def paste() -> None:
            if not alive():
                return
            if data:
                proc.write(data)
            busy()
            if submit:
                self.dispatcher.call_later(delay, enter)

        def failed(reason: str) -> None:
            log.info("terminal %s: prompt not typed: %s", t.id, reason)
            self._emit(PromptEvent("failed", t.id, reason))

        def cleared(seq: int, waited: float = 0.0, asked: int = -1) -> None:
            """Paste only once a screen report taken after the clear keys shows the empty
            input (a dialog instead — Rewind — is closed again; text that stayed is never
            mixed with the prompt)."""
            if not alive():
                return
            idle = t.idle
            if idle is None:
                paste()
                return
            rep = idle.report
            settled = time.monotonic() - t.echo_at >= SUBMIT_SETTLE
            if idle.output_seq > seq and rep is not None and rep.seen >= idle.output_seq:
                found = idle.find_prompt(rep)
                if found == "":
                    paste()
                elif found is None:
                    proc.write("\x1b")  # close what the Escapes opened
                    failed("Claude Code showed a dialog instead of clearing its input")
                elif settled and waited >= CLEAR_KEY_DELAY:
                    failed("Claude Code's input could not be cleared")
                else:  # the redraw may still be on its way
                    self.dispatcher.call_later(0.05, lambda: cleared(seq, waited + 0.05, asked))
                return
            if waited >= CLEAR_VERIFY_MAX:
                failed("Claude Code did not show its cleared input")
                return
            if (
                idle.output_seq > seq
                and idle.output_seq > asked
                and settled
                and self.view is not None
            ):
                asked = idle.output_seq  # the page reports by itself, but later (quiet_ms)
                self.view.call("report", t.id)
            self.dispatcher.call_later(0.05, lambda: cleared(seq, waited + 0.05, asked))

        def press(i: int) -> None:
            if not alive():
                return
            if i >= len(keys):
                paste()
                return
            seq = t.idle.output_seq if t.idle is not None else 0  # output before this key
            proc.write(keys[i])
            busy()
            if i + 1 < len(keys):
                self.dispatcher.call_later(CLEAR_KEY_DELAY, lambda: press(i + 1))
            elif t.idle is not None:
                self.dispatcher.call_later(0.05, lambda: cleared(seq))
            else:
                self.dispatcher.call_later(CLEAR_KEY_DELAY, paste)

        busy()
        gate = self.before_prompt
        if gate is None:
            press(0)
            return
        t.gate_id += 1
        token = t.gate_id
        t.gating = True
        used = False
        opened = self.clock()

        def proceed() -> None:
            # one-shot, and only for this gate: a timer or a late answer of an older gate
            # must neither type its prompt again nor release a newer gate
            nonlocal used
            if used:
                return
            used = True
            if t.gate_id != token or not t.gating:
                return
            t.gating = False
            idle = t.idle
            if alive() and idle is not None and idle.last_input > opened and if_input != "append":
                # the user typed into Claude Code while the gate was open: the input was
                # checked before it, so never paste into (refuse) or wipe (replace) that text
                failed("you typed in Claude Code while the prompt waited for its checkpoint")
            elif alive():
                busy()
                press(0)
            if t.waiting is not None:
                self._schedule_pump()

        try:
            gate(t.id, t.root, text, proceed)
        except Exception:
            log.exception("terminal %s: the before-prompt gate failed", t.id)
            proceed()

    # -- the end of a turn (a heuristic: services/terminal/prompt.TurnWatch) -----------------
    def on_turn_end(self, listener: Callable[[str, Path | None], None]) -> Disposable:
        """``listener(terminal_id, root)`` when Claude Code looks idle again after a prompt
        the editor submitted (:class:`~untitled3000.services.terminal.prompt.TurnWatch`)."""
        self._turn_listeners.append(listener)

        def remove() -> None:
            if listener in self._turn_listeners:
                self._turn_listeners.remove(listener)

        return Disposable(remove)

    def turn_pending(self, root: Path | None) -> bool:
        """A prompt the editor sent to a Claude Code of ``root`` is still being worked on
        (or waits to be typed)."""
        return any(
            t.alive and (t.turn is not None or t.gating or t.waiting is not None)
            for t in self.of_project(root)
        )

    def _arm_turn(self, t: Terminal) -> None:
        if t.idle is None or not self._turn_listeners:
            return
        from untitled3000.services.terminal.prompt import TurnWatch

        t.turn = TurnWatch(t.idle.output_seq, self.clock())
        if self._turn_timer is None and not self.closed:
            self._turn_timer = self.dispatcher.call_later(PUMP_INTERVAL, self._turn_tick)

    def _turn_tick(self) -> None:
        self._turn_timer = None
        if self.closed:
            return
        now = self.clock()
        armed = False
        for t in list(self.terminals.values()):
            w = t.turn
            if w is None:
                continue
            if not t.alive or t.idle is None:
                t.turn = None
                continue
            st = t.idle.state(now)
            if w.finished(st.kind, t.idle.output_seq, now):
                t.turn = None
                for fn in list(self._turn_listeners):
                    try:
                        fn(t.id, t.root)
                    except Exception:
                        log.exception("terminal: turn listener failed")
                continue
            if st.reason == "waiting for the terminal screen":
                self._request_report(t)
            armed = True
        if armed:
            self._turn_timer = self.dispatcher.call_later(PUMP_INTERVAL, self._turn_tick)

    def _schedule_pump(self) -> None:
        if self._pump_timer is None and not self.closed:
            self._pump_timer = self.dispatcher.call_later(PUMP_INTERVAL, self._pump_tick)

    def _pump_tick(self) -> None:
        self._pump_timer = None
        self._pump()

    def _pump(self) -> None:
        if self.closed:
            return
        waiting = False
        now = self.clock()
        for t in list(self.terminals.values()):
            w = t.waiting
            if w is None:
                continue
            if not t.alive:
                self._drop_waiting(t, "dropped", "Claude Code ended")
                continue
            if now >= w.prompt.expires_at:
                self._drop_waiting(t, "expired", "Claude Code stayed busy too long")
                continue
            if t.state != "running" or t.idle is None or t.gating:
                waiting = True
                continue
            st = t.idle.state(now)
            takes_input = w.if_input == "append" or (
                w.if_input == "replace" and w.draft is not None and st.draft == w.draft
            )
            if st.kind == "idle" or (st.kind == "input" and takes_input):
                t.waiting = None
                self._type(t, w.prompt.text, if_input=w.if_input)
                self._emit(PromptEvent("sent", t.id))
                continue
            if st.kind == "input":
                # the user typed into Claude Code meanwhile (``replace`` only replaces the
                # text that was there when the prompt was queued): never mix our prompt
                # into it, never wipe it out
                self._drop_waiting(t, "dropped", "Claude Code's input is not empty")
                continue
            if st.reason == "waiting for the terminal screen":
                self._request_report(t)
            waiting = True  # busy, a dialog, the user typing: keep waiting (it expires)
        if waiting:
            self._schedule_pump()

    def _request_report(self, t: Terminal) -> None:
        now = self.clock()
        if self.view is None or now - self._last_report_request.get(t.id, -1e9) < 0.5:
            return
        if t.idle is not None and now - t.idle.last_output < t.idle.quiet:
            return  # the page reports by itself once the output settles
        self._last_report_request[t.id] = now
        self.view.call("report", t.id)
