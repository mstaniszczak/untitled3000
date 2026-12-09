"""The editor's right-click menu (replaces Scintilla's built-in one).

Groups of named commands, separated by lines: undo / redo, the clipboard, code intelligence
(only while a language server has the file; without one *Go to Definition* alone when a
plugin's definition provider or the built-in lookup, ``core/definitions``, applies), git
hunks (only on a changed line) and code review (only for a file of the checked-out pull /
merge request: *Comment on Line / Selection…*, plus the thread actions when the line has a
review thread), then the groups contributed by subsystems (``frame.ext.add_editor_menu``,
e.g. the *Claude* submenu). A right-click outside the selection first moves the caret to the
clicked spot, so line-based commands act on the clicked line; inside the selection it is
kept (comment on the selected lines).

:func:`entries` decides what is shown (tested); :func:`show` turns it into a ``wx.Menu``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.ui.deferred import post_alive

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame


@dataclass(frozen=True, slots=True)
class Entry:
    """One menu item: ``command`` run with ``args``; ``label`` replaces the command's title.

    A submenu is an entry with ``children`` (and no command): :meth:`submenu`.
    """

    command: str
    enabled: bool = True
    args: Mapping[str, Any] = field(default_factory=dict)
    label: str | None = None
    children: tuple[Entry | None, ...] | None = None  # a submenu (None = separator)

    @classmethod
    def submenu(cls, label: str, children: Sequence[Entry | None]) -> Entry:
        return cls("", label=label, children=tuple(children))


def _git_change_here(view: EditorView) -> bool:
    """The caret's line carries a git gutter mark (added / modified / deleted below)."""
    if getattr(view, "git_doc", None) is None:
        return False
    from untitled3000.ui.editor.git_decor import MARKER_MASK

    return bool(view.MarkerGet(view.GetCurrentLine()) & MARKER_MASK)


def entries(frame: MainFrame, view: EditorView) -> list[Entry | None]:
    """What the menu shows for ``view`` at its caret (``None`` = separator)."""
    has_sel = not view.GetSelectionEmpty()
    writable = not view.GetReadOnly()
    groups: list[Sequence[Entry | None]] = [
        [
            Entry("editor.undo", view.CanUndo()),
            Entry("editor.redo", view.CanRedo()),
        ],
        [
            Entry("editor.cut", has_sel and writable),
            Entry("editor.copy", has_sel),
            Entry("editor.paste", view.CanPaste()),
            Entry("editor.select_all"),
        ],
    ]
    if getattr(view, "lsp_doc", None) is not None:
        groups.append(
            [
                Entry("lsp.goto_definition"),
                Entry("lsp.find_references"),
                Entry("lsp.rename", writable),
                Entry("lsp.code_actions", writable),
            ]
        )
    elif frame.lsp.plugin_providers("definition", view) or _builtin_definitions(view):
        # a plugin's (API 1.2.0) or the built-in lookup (core/definitions)
        groups.append([Entry("lsp.goto_definition")])
    if writable and _git_change_here(view):
        groups.append([Entry("git.stage_hunk"), Entry("git.discard_hunk")])
    forge = frame.forge
    if forge.in_change_request(view):
        review: list[Entry | None] = [Entry("forge.add_comment")]
        items = forge.threads_at(view, view.GetCurrentLine())
        if items:
            review += [Entry("forge.reply"), Entry("forge.resolve")]
            tab = forge.patch_tab(view)  # a diff tab applies to the checked-out file
            applies = writable if tab is None else forge.is_current(tab)
            if applies and any(
                c.is_suggestion
                for i in items
                if tab is None or i.thread.side == "new"
                for c in i.thread.comments
            ):
                review.append(Entry("forge.apply_suggestion"))
            review.append(Entry("forge.thread_actions"))
        groups.append(review)
    groups.extend(frame.ext.editor_menu_groups(view))  # the subsystems' groups (Claude …)
    out: list[Entry | None] = []
    for g in groups:
        if out:
            out.append(None)
        out.extend(g)
    return out


def place_caret(view: EditorView, point: wx.Point) -> None:
    """Move the caret to ``point`` (client coordinates) unless it is inside the selection."""
    pos = view.PositionFromPoint(point)
    if pos < 0:
        return
    if not view.GetSelectionEmpty():
        for i in range(view.GetSelections()):
            if view.GetSelectionNStart(i) <= pos <= view.GetSelectionNEnd(i):
                return
    view.SetEmptySelection(pos)


def show(frame: MainFrame, view: EditorView, point: wx.Point | None) -> None:
    """Pop the menu up at ``point`` (client coordinates; None: the keyboard menu key → at
    the caret)."""
    if point is not None:
        place_caret(view, point)
    else:
        caret = view.PointFromPosition(view.GetCurrentPos())
        point = wx.Point(caret.x, caret.y + view.TextHeight(view.GetCurrentLine()))
    menu = wx.Menu()
    with wx.LogNull():  # shortcut text is deliberately unparseable (no accelerators)
        _fill(frame, menu, entries(frame, view), frame.command_context("context_menu"))
    view.PopupMenu(menu, point)
    menu.Destroy()


def _fill(frame: MainFrame, menu: wx.Menu, items: Sequence[Entry | None], ctx: Any) -> None:
    """Append ``items`` to ``menu``; separators only between shown items (entries of
    unknown commands and empty submenus are left out)."""
    from untitled3000.core.keymap import format_keys
    from untitled3000.ui.main_frame import SHORTCUT_GUARD

    reg = frame.app.registry
    separate = False
    for entry in items:
        if entry is None:
            separate = bool(menu.GetMenuItemCount())
            continue
        if entry.children is not None:
            sub = wx.Menu()
            _fill(frame, sub, entry.children, ctx)
            if not sub.GetMenuItemCount():
                sub.Destroy()
                continue
            if separate:
                menu.AppendSeparator()
                separate = False
            menu.AppendSubMenu(sub, entry.label or "…").Enable(entry.enabled)
            continue
        info = reg.get(entry.command)
        if info is None:
            continue
        if separate:
            menu.AppendSeparator()
            separate = False
        label = entry.label or info.short_title or info.title or entry.command
        args = dict(entry.args)
        keys = frame.app.keymap.keys_for(entry.command, args)
        if keys:
            label = f"{label}\t{format_keys(keys)}{SHORTCUT_GUARD}"
        item = menu.Append(wx.ID_ANY, label, info.description or "")
        item.Enable(entry.enabled and reg.is_available(info, ctx))
        # bound on the menu that holds the item (a submenu handles its own items)
        menu.Bind(
            wx.EVT_MENU,
            lambda e, c=entry.command, a=args: post_alive(
                frame.app.dispatcher, frame, frame.run_command, c, dict(a), "context_menu"
            ),
            item,
        )


def _builtin_definitions(view: EditorView) -> bool:
    from untitled3000.core import definitions

    return definitions.supports(view.buffer.syntax) and bool(
        view.setting("lsp.builtin_definitions", True)
    )
