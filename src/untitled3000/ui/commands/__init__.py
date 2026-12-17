"""Built-in commands. Each module exposes a ``commands`` CommandSet."""

from __future__ import annotations

from untitled3000.core.commands import CommandRegistry
from untitled3000.core.disposable import Disposable, DisposableGroup


def register_builtin_commands(registry: CommandRegistry) -> Disposable:
    from untitled3000.ui.commands import (
        app_cmds,
        debug_cmds,
        diff_cmds,
        edit_preview_cmds,
        editor_cmds,
        file_cmds,
        find_cmds,
        forge_cmds,
        format_cmds,
        git_cmds,
        goto_cmds,
        history_cmds,
        import_cmds,
        lsp_cmds,
        micropython_cmds,
        plugin_cmds,
        prefs_cmds,
        project_cmds,
        project_switch_cmds,
        review_cmds,
        sidebar_cmds,
        tab_cmds,
        view_cmds,
    )

    group = DisposableGroup()
    for mod in (
        app_cmds,
        file_cmds,
        tab_cmds,
        view_cmds,
        editor_cmds,
        find_cmds,
        goto_cmds,
        history_cmds,
        lsp_cmds,
        format_cmds,
        git_cmds,
        diff_cmds,
        edit_preview_cmds,
        forge_cmds,
        project_cmds,
        sidebar_cmds,
        project_switch_cmds,
        review_cmds,
        prefs_cmds,
        debug_cmds,
        micropython_cmds,
        plugin_cmds,
        import_cmds,
    ):
        group.add(registry.register_set(mod.commands))
    from untitled3000.ui.subsystems import command_sets

    for cs in command_sets():  # commands a subsystem module carries itself (ui/subsystems.py)
        group.add(registry.register_set(cs))
    return group
