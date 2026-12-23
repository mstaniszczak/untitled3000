"""The integrated terminal as a window subsystem (``ui/subsystems.py``, docs/dev/terminal.md):
the Terminal pane, the ``terminal_focus`` context key, the workspace hook
that pins projects with live terminals, the Terminal menu and the shutdown — all through the
window's extension points (``ui/extensions.py``).

The per-window :class:`~untitled3000.ui.terminal.manager.TerminalManager` is provided as
``frame.ext.get("terminal")`` (also the :class:`~untitled3000.core.claude_target.PromptSink`
of the window); the shared :class:`~untitled3000.core.claude_target.TargetRegistry` as
``frame.ext.get("claude_targets")`` (created here unless another subsystem provided it).

Startup: only the pane's strip and the manager are created here; the web view, xterm.js and
the PTY code load with the first terminal.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from untitled3000.ui.terminal.commands import COMMANDS

if TYPE_CHECKING:
    from untitled3000.ui.main_frame import MainFrame

__all__ = ["COMMANDS", "CONTEXT_KEYS", "install"]

CONTEXT_KEYS: dict[str, str] = {
    "terminal_focus": "true when the keyboard focus is in the integrated terminal (it keeps "
    "typing, Ctrl+letters, Alt+letters, Escape, arrows …; other bound shortcuts stay global)",
}


def install(frame: MainFrame) -> None:
    from untitled3000.core.plugin_manifest import MenuContribution
    from untitled3000.ui.extensions import WorkspaceHook
    from untitled3000.ui.panes import PaneSpec
    from untitled3000.ui.terminal.manager import PANE, TerminalManager
    from untitled3000.ui.terminal.pane import TerminalPane

    ext = frame.ext
    holder: list[TerminalManager] = []
    pane = TerminalPane(frame, lambda action, tid: holder[0].strip_action(action, tid))
    manager = TerminalManager(frame, pane)
    holder.append(manager)
    ext.add_pane(
        PaneSpec(PANE, "Terminal", "bottom", (700, 260), visible=False),
        pane,
        on_shown=manager.on_pane_shown,
    )
    ext.provide("terminal", manager)

    def keys(focus: Any) -> dict[str, Any]:
        view = manager.view
        return {"terminal_focus": view is not None and view.has_focus(focus)}

    ext.add_context_keys(keys)
    ext.add_workspace_hook(
        WorkspaceHook(
            shown=manager.workspace_shown,
            discarded=manager.workspace_discarded,
            keep_alive=manager.has_live_process,
            close_warnings=manager.running_claude,
        )
    )
    ext.add_menu(
        [
            MenuContribution("Terminal", "terminal.toggle", caption="Toggle Terminal"),
            MenuContribution("Terminal", "terminal.new", caption="New Terminal…"),
            MenuContribution("Terminal", "terminal.new_default", caption="New Default Terminal"),
            MenuContribution("Terminal", "terminal.new_claude", caption="New Claude Code"),
            MenuContribution("Terminal", "terminal.run_script", caption="Run Project Script…"),
            MenuContribution("Terminal", "terminal.clear", caption="Clear"),
            MenuContribution("Terminal", "terminal.kill", caption="Kill Terminal"),
        ]
    )
    ext.on_theme(manager.apply_theme)
    ext.on_close(manager.kill_all)
    pane.apply_theme(frame.app.theme)
