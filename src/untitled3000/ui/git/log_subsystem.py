"""The Git Log view as a window subsystem (``ui/subsystems.py``): its pane, commands and the
shutdown, through the window's extension points (``ui/extensions.py``).

Startup: only the empty pane panel and the controller are created; the controls are built
and the history is read when the pane is first shown.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from untitled3000.ui.git.log_commands import COMMANDS

if TYPE_CHECKING:
    from untitled3000.ui.main_frame import MainFrame

__all__ = ["COMMANDS", "CONTEXT_KEYS", "install"]

CONTEXT_KEYS: dict[str, str] = {
    "git_log_focus": "true when the keyboard focus is in the Git Log pane",
    "git_log_list_focus": "true when the keyboard focus is in the Git Log's commit list (not "
    "in a filter box): the keys `j`, `k`, Enter and Ctrl+C act on the selected commit",
}


def install(frame: MainFrame) -> None:
    from untitled3000.ui.extensions import WorkspaceHook
    from untitled3000.ui.git.log_controller import PANE
    from untitled3000.ui.git.log_pane import GitLogPane
    from untitled3000.ui.panes import PaneSpec

    pane = GitLogPane(frame, frame)
    controller = pane.controller

    def shown() -> None:
        pane.ensure_built()
        controller.pane_shown()
        if controller.state is None and not controller.opening:
            controller.show_default()

    frame.ext.add_pane(
        PaneSpec(PANE, "Git Log", "bottom", (900, 320), visible=False), pane, on_shown=shown
    )
    frame.ext.provide("git_log", controller)

    def keys(focus: Any) -> dict[str, Any]:
        inside = False
        w = focus
        while pane.built and w is not None:
            if w is pane:
                inside = True
                break
            w = w.GetParent()
        return {
            "git_log_focus": inside,
            "git_log_list_focus": inside and pane.list is focus,
        }

    frame.ext.add_context_keys(keys)

    def left(_root: object) -> None:
        controller.workspace_left()

    def entered(_root: object, _warm: bool) -> None:
        if pane.active:
            controller.show_default()

    frame.ext.add_workspace_hook(WorkspaceHook(shown=entered, parked=left, discarded=left))

    def layout_changed() -> None:
        if pane.built and not pane.active:
            controller.pane_hidden()

    frame.ext.on_layout_change(layout_changed)
    frame.ext.on_theme(pane.apply_theme)
    frame.ext.on_close(controller.close)
    pane.apply_theme(frame.app.theme)
