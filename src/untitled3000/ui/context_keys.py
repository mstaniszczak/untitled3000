"""Context keys available in ``when`` clauses (keymap entries and commands).

:data:`CONTEXT_KEYS` documents the window's own keys; a subsystem documents the keys it
provides in its module's ``CONTEXT_KEYS`` (``ui/subsystems.py``); plugins set keys of their
own namespace (:data:`PLUGIN_CONTEXT_KEYS`). :func:`all_context_keys`
is the documentation source (tools/gen_docs.py) and a test checks that
``MainFrame.context_keys()`` provides exactly these keys.
"""

from __future__ import annotations

CONTEXT_KEYS: dict[str, str] = {
    "editor_focus": "true when the keyboard focus is in an editor",
    "has_open_views": "true when at least one tab is open",
    "floating_window": "true when the active editor area is a floating editor window's (the "
    "one focused last), false in the main window",
    "syntax": "syntax id of the active tab, e.g. `syntax == 'python'` (absent without a tab)",
    "has_selection": "true when any selection in the active tab is non-empty",
    "has_multiple_selections": "true when the active tab has more than one selection/caret",
    "palette_visible": "true while the command palette / quick panel is open",
    "find_panel_visible": "true while the find panel is shown",
    "find_panel_focus": "true when the focus is in the find panel",
    "sidebar_focus": "true when the focus is in the side bar file tree",
    "sidebar_visible": "true when a project is open and the side bar is shown",
    "has_project": "true when a folder/project is open",
    "docs_active": "true when the active tab is the documentation viewer (Help → Documentation)",
    "diff_focus": "true when the keyboard focus is in a diff tab's page (the diff view)",
    "history_diff": "true while the active tab is a local history diff (a stored version of a "
    "file against its current text): `history.restore_version` and `history.restore_hunk` "
    "apply",
    "review_hunk": "true when the cursor of the active diff tab is on a hunk that has a "
    "reviewed state (`review.mark_hunk` / `review.unmark_hunk` apply)",
    "review_unreviewed": "true when the active diff tab has hunks not marked reviewed yet "
    "(`review.next_unreviewed` / `review.prev_unreviewed` apply)",
    "edit_preview_focus": "true when the keyboard focus is in the Edit Preview pane (a "
    "multi-file edit waiting to be applied)",
    "completion_visible": "true while the completion list (language server, plugins) is shown",
    # debugger
    "debug_active": "true while a debug session is starting or running (paused or not)",
    "debug_stopped": "true while the debugged program is paused (breakpoint, step, pause)",
    "debug_running": "true while the debugged program runs (not paused)",
    "debug_can_pause": "true while the debugged program runs and its debugger can pause it "
    "(a pack's debugger may not: `can_pause: false`)",
}

#: Keys plugins define (Plugin API 1.1.0, ``ctx.set_context``): not provided by the window
#: itself, so not in :func:`all_context_keys`; the generated reference lists them as one row.
PLUGIN_CONTEXT_KEYS: dict[str, str] = {
    "<plugin>.*": "plugin-defined: keys a plugin sets for its own `when` clauses, always in its "
    "namespace `<plugin name>.` (e.g. `vim.mode`) — see the plugin's documentation",
}

#: Keys of a plugin tree view's context menu only (Plugin API 1.3.0, ``contributes.menus`` →
#: ``"tree/<plugin>.<view id>"``): set on top of the window's keys while its entries are
#: chosen, so not in :func:`all_context_keys` either; listed in the generated reference.
TREE_CONTEXT_KEYS: dict[str, str] = {
    "tree_view": "in a plugin tree view's context menu: the view, `<plugin name>.<view id>`",
    "tree_item_context": "in a plugin tree view's context menu: the `context` string of the "
    "item clicked (absent when the item has none), e.g. `tree_item_context == 'table'`",
}


def all_context_keys() -> dict[str, str]:
    """The window's keys followed by those of every subsystem."""
    from untitled3000.ui.subsystems import documented_context_keys

    keys = dict(CONTEXT_KEYS)
    for key, desc in documented_context_keys().items():
        if key in keys:
            raise ValueError(f"context key {key!r} is defined twice")
        keys[key] = desc
    return keys
