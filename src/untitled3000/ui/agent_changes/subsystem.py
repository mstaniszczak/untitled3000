"""The agent changes review as a window subsystem (``ui/subsystems.py``): the Claude Code
hooks (``hooks.py``) that take checkpoints and feed the store, the "Agent changes" list
(``pane.py``, ``review.py``: in the tab of a Claude Code terminal and as a pane of its
own), its context keys and its menu entries. The store itself is
one per application (``Application.agent_changes``, created on first use). The per-window
:class:`~untitled3000.ui.agent_changes.review.AgentReview` is ``frame.ext.get(SERVICE)``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from untitled3000.ui.agent_changes.commands import commands

if TYPE_CHECKING:
    from untitled3000.ui.main_frame import MainFrame

SERVICE = "agent_changes"

CONTEXT_KEYS: dict[str, str] = {
    "agent_changes_pane": "true when the Agent changes list (in a Claude Code terminal's "
    "tab or in its own pane) has the keyboard focus",
    "agent_diff": "true when the active tab is an agent changes diff (a file since a checkpoint)",
    "agent_has_changes": "true when the Agent changes pane lists at least one changed file",
}

COMMANDS = commands


def install(frame: MainFrame) -> None:
    from untitled3000.ui.agent_changes.hooks import AgentHooks
    from untitled3000.ui.agent_changes.pane import PANE
    from untitled3000.ui.agent_changes.review import AgentReview
    from untitled3000.ui.extensions import WorkspaceHook
    from untitled3000.ui.panes import PaneSpec

    ext = frame.ext
    review: list[AgentReview] = []

    def changed(root: object, new: bool) -> None:
        if review:
            review[0].changed(root, new)  # type: ignore[arg-type]

    hooks = AgentHooks(frame, changed)
    ext.provide("agent_hooks", hooks)
    rv = AgentReview(frame, hooks)
    review.append(rv)
    ext.provide(SERVICE, rv)
    ext.add_pane(
        PaneSpec(PANE, "Agent changes", "bottom", (700, 260), visible=False),
        rv.pane,
        on_shown=rv.pane_shown,
    )
    ext.add_context_keys(rv.context)
    from untitled3000.core.plugin_manifest import MenuContribution

    ext.add_menu(
        [
            MenuContribution("Claude", "agent.show_changes", caption="Agent Changes"),
            MenuContribution("Claude", "agent.new_checkpoint", caption="New Checkpoint"),
            MenuContribution("View", "agent.show_changes", caption="Agent Changes"),
        ]
    )

    def shown(root: object, _warm: bool) -> None:
        if root is not None:
            hooks.watch(root)  # type: ignore[arg-type]
        rv.workspace_shown(root)  # type: ignore[arg-type]

    ext.add_workspace_hook(WorkspaceHook(shown=shown))
    ext.on_theme(rv.apply_theme)
    from untitled3000.core.events import BufferSaved

    saved = frame.app.bus.on(BufferSaved, rv.file_saved, owner="window")
    ext.on_close(saved.dispose)
    from untitled3000.core.events import ActiveViewChanged, BufferClosed, DirtyChanged

    for event in (DirtyChanged, BufferClosed, ActiveViewChanged):
        sub = frame.app.bus.on(event, lambda _ev: rv.tabs_changed(), owner="window")
        ext.on_close(sub.dispose)
    ext.on_close(hooks.close)
    ext.on_close(rv.close)
    hooks.on_attention = rv.attention

    def late() -> None:  # after the other subsystems: they provide the terminal, the bridge
        if not frame:
            return
        hooks.hook()
        if ext.has("claude_bridge") and hasattr(ext.get("claude_bridge"), "guide_listeners"):
            listeners = ext.get("claude_bridge").guide_listeners
            listeners.append(rv.guide_received)
            ext.on_close(
                lambda: (
                    listeners.remove(rv.guide_received) if rv.guide_received in listeners else None
                )
            )
        if ext.has("terminal"):
            rv.embed(ext.get("terminal"))

    frame.app.dispatcher.post(late)
