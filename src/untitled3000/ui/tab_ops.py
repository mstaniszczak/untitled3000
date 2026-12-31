"""Tab commands behind the tab context menu: close this / others / to the right / unmodified /
with deleted files; copy the tab's file name / full path; move it to a new (floating) window
or back to the main window.

A *group* is one tab bar of the editor area (splits make several, ``ui/tabs.py``), so
"others" and "to the right" stay inside the group of the target tab. The target is the
clicked tab (the tab menu passes the page itself as ``CommandContext.target``, in whichever
editor area it is), a page index in the active area's tabs (``index`` argument: key
bindings, plugins) or the active area's current tab (palette, keys).

Closing asks **once** about every modified tab (Save / Don't Save / Cancel); nothing is ever
discarded silently. Pinned tabs don't exist yet — when they do, ``others`` / ``right`` should
skip them (``select``).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import wx

from untitled3000.core.async_bridge import run_async
from untitled3000.ui.deferred import post_alive
from untitled3000.ui.editor.page import EditorPage
from untitled3000.ui.lazy_tabs import TabPlaceholder

if TYPE_CHECKING:
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.tabs import EditorTabs

type CloseKind = Literal["close", "others", "right", "unmodified", "deleted"]
type CopyKind = Literal["name", "path"]
type MoveKind = Literal["new_window", "main_window"]
type HistoryKind = Literal["history"]

# (command id, kind) in menu order; None = separator
MENU: tuple[tuple[str, CloseKind | CopyKind | MoveKind | HistoryKind] | None, ...] = (
    ("tab.close", "close"),
    ("tab.close_others", "others"),
    None,
    ("tab.close_right", "right"),
    ("tab.close_unmodified", "unmodified"),
    ("tab.close_with_deleted_files", "deleted"),
    None,
    ("tab.copy_file_name", "name"),
    ("tab.copy_path", "path"),
    None,
    ("history.show_file", "history"),
    ("git.show_history", "history"),
    None,
    ("tab.move_to_new_window", "new_window"),
    ("tab.move_to_main_window", "main_window"),
)


def select[T](
    kind: CloseKind,
    group: Sequence[T],
    target: T,
    *,
    dirty: Callable[[T], bool],
    deleted: Callable[[T], bool],
) -> list[T]:
    """Which tabs of ``group`` (display order) a close kind affects (pure)."""
    if kind == "close":
        return [target]
    if kind == "others":
        return [t for t in group if t is not target]
    if kind == "right":
        if target not in group:
            return []
        return list(group[group.index(target) + 1 :])
    if kind == "unmodified":
        return [t for t in group if not dirty(t)]
    return [t for t in group if deleted(t)]


# -- notebook helpers ---------------------------------------------------------------------------
def target_page(
    frame: MainFrame, index: int | None, page: wx.Window | None = None
) -> wx.Window | None:
    """``page`` while it is still a tab of one of the window's areas; else the tab at
    ``index`` (default: the current one) of the active area."""
    if page is not None:  # closed meanwhile: no target
        return page if page and frame.areas.of_page(page) is not None else None
    nb = frame.active_notebook()
    idx = nb.GetSelection() if index is None else index
    if idx < 0 or idx >= nb.GetPageCount():
        return None
    return nb.GetPage(idx)


def group_of(nb: EditorTabs, page: wx.Window) -> list[wx.Window]:
    """Pages of ``page``'s tab bar in display order."""
    return nb.group_pages(page)


def _dirty(page: wx.Window) -> bool:
    if isinstance(page, TabPlaceholder):  # a restored tab not shown yet (ui/lazy_tabs.py)
        return page.dirty
    return isinstance(page, EditorPage) and page.view.dirty


def _deleted(page: wx.Window) -> bool:
    return (
        isinstance(page, EditorPage)
        and page.view.buffer.path is not None
        and page.view.buffer.deleted_on_disk
    )


def candidates(
    frame: MainFrame, kind: CloseKind, index: int | None = None, page: wx.Window | None = None
) -> list[wx.Window]:
    page = target_page(frame, index, page)
    area = frame.areas.of_page(page)
    if page is None or area is None:
        return []
    group = group_of(area.notebook, page)
    return select(kind, group, page, dirty=_dirty, deleted=_deleted)


# -- closing ------------------------------------------------------------------------------------
def close_pages(frame: MainFrame, pages: Sequence[wx.Window]) -> bool:
    """Close ``pages``; one Save / Don't Save / Cancel question for the modified ones.
    False = cancelled (nothing closed)."""
    # hot-exit placeholders become real tabs first: their unsaved text gets the question
    pages = [
        frame.lazy.realize_if_dirty(p) for p in pages if p and frame.areas.of_page(p) is not None
    ]
    dirty = [p.view for p in pages if isinstance(p, EditorPage) and p.view.dirty]
    if dirty:
        if not frame._confirm_discard(dirty):
            return False
        for v in dirty:
            v.SetSavePoint()  # saved, or "Don't Save" was chosen: no second question
    for p in pages:
        if not p:
            continue
        if isinstance(p, EditorPage):
            frame.close_view(p.view)
        elif isinstance(p, TabPlaceholder):  # never shown: nothing to save
            frame.lazy.close(p)
        else:  # documentation viewer: nothing to save
            frame.delete_page(p)
    return True


def run(
    frame: MainFrame, kind: CloseKind, index: int | None = None, page: wx.Window | None = None
) -> None:
    """The ``tab.*`` commands."""
    if kind == "deleted":
        close_deleted(frame, index, page)
        return
    pages = candidates(frame, kind, index, page)
    if pages:
        close_pages(frame, pages)
    elif kind == "unmodified":
        frame.set_status_message("Every tab in this group has unsaved changes")


def _disk_state(path: Path) -> str:
    """``gone`` / ``back`` (the file exists again) / ``unknown`` (location unreachable)."""
    if path.exists():
        return "back"
    return "gone" if os.path.exists(path.anchor) else "unknown"


def close_deleted(
    frame: MainFrame, index: int | None = None, target: wx.Window | None = None
) -> None:
    """Close the group's tabs whose file was deleted. The watcher's flag is re-checked off
    the GUI thread first: a file that is back keeps its tab (and loses the stale mark)."""
    pages = candidates(frame, "deleted", index, target)
    if not pages:
        frame.set_status_message("No tabs with deleted files")
        return
    paths: list[Path] = []
    for p in pages:
        assert isinstance(p, EditorPage) and p.view.buffer.path is not None
        paths.append(p.view.buffer.path)

    async def check() -> list[str]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: [_disk_state(x) for x in paths])

    def done(states: list[str]) -> None:
        if not frame:
            return
        doomed: list[wx.Window] = []
        for page, path, state in zip(pages, paths, states, strict=True):
            if not page or not isinstance(page, EditorPage) or page.view.buffer.path != path:
                continue  # closed or saved elsewhere meanwhile
            if state == "back":
                page.view.buffer.deleted_on_disk = False
                frame._update_tab(page.view)
            elif state == "gone":
                doomed.append(page)
        if doomed:
            close_pages(frame, doomed)
        elif any(s == "unknown" for s in states):
            frame.set_status_message("The location of the deleted files is not reachable")

    run_async(
        frame.app.runtime,
        frame.app.dispatcher,
        check(),
        on_done=done,
        on_error=lambda e: frame.show_error(f"Cannot check the deleted files: {e}"),
    )


# -- copying the file name / path ---------------------------------------------------------------
def page_path(page: wx.Window | None) -> Path | None:
    """The file of a tab (editor tab or a restored tab not shown yet); None when unsaved."""
    if isinstance(page, EditorPage):
        return page.view.buffer.path
    if isinstance(page, TabPlaceholder):
        return page.path
    return None


def copy_text(kind: CopyKind, path: Path) -> str:
    """What *Copy File Name* / *Copy Full Path* put on the clipboard (pure)."""
    return path.name if kind == "name" else str(path)


def copy(
    frame: MainFrame, kind: CopyKind, index: int | None = None, page: wx.Window | None = None
) -> None:
    """Put the tab's file name or full path on the clipboard."""
    path = page_path(target_page(frame, index, page))
    if path is None:
        frame.set_status_message("This tab has no file yet")
        return
    text = copy_text(kind, path)
    if not wx.TheClipboard.Open():
        frame.set_status_message("The clipboard is not available")
        return
    try:
        wx.TheClipboard.SetData(wx.TextDataObject(text))
    finally:
        wx.TheClipboard.Close()
    frame.set_status_message(f"Copied: {text}")


# -- moving to another window ------------------------------------------------------------------
def can_move(
    frame: MainFrame, kind: MoveKind, index: int | None = None, page: wx.Window | None = None
) -> bool:
    """The tab can move to a new floating window (not the only tab of one: that would just
    be another window; not beyond the window limit) / back to the main window (it is in a
    floating window)."""
    from untitled3000.ui.tab_transfer import movable

    page = target_page(frame, index, page)
    area = frame.areas.of_page(page)
    if page is None or area is None or not movable(page):
        return False
    if kind == "main_window":
        return area.floating
    if area.floating and area.notebook.GetPageCount() < 2:
        return False
    return frame.can_create_floating_window()


def move_to_window(
    frame: MainFrame, kind: MoveKind, index: int | None = None, page: wx.Window | None = None
) -> None:
    """``tab.move_to_new_window`` / ``tab.move_to_main_window``: the tab moves (a restored
    tab is built first) and is focused in that window."""
    from untitled3000.ui import tab_transfer
    from untitled3000.ui.floating_window import default_rect

    page = target_page(frame, index, page)
    area = frame.areas.of_page(page)
    if page is None or area is None or not can_move(frame, kind, None, page):
        frame.set_status_message("This tab cannot move there")
        return
    if kind == "main_window":
        tab_transfer.move(frame, page, frame.notebook)
        frame.Raise()
        return
    tab_transfer.to_new_window(frame, page, default_rect(area.host))


# -- context menu -------------------------------------------------------------------------------
def show_tab_menu(frame: MainFrame, page: wx.Window) -> None:
    """The tab menu of ``page`` (a tab of any of the window's areas), shown in the window
    that has the tab; its commands get the page as ``CommandContext.target``."""
    from untitled3000.core.keymap import format_keys
    from untitled3000.ui.main_frame import SHORTCUT_GUARD

    menu = wx.Menu()
    reg = frame.app.registry
    with wx.LogNull():  # shortcut text is deliberately unparseable (no accelerators)
        for entry in MENU:
            if entry is None:
                menu.AppendSeparator()
                continue
            cid, kind = entry
            info = reg.get(cid)
            if info is None:
                continue
            label = info.short_title or cid
            keys = frame.app.keymap.keys_for(cid, {})
            if keys:
                label = f"{label}\t{format_keys(keys)}{SHORTCUT_GUARD}"
            item = menu.Append(wx.ID_ANY, label, info.description or "")
            if kind == "name" or kind == "path" or kind == "history":
                item.Enable(page_path(target_page(frame, None, page)) is not None)
            elif kind == "new_window" or kind == "main_window":
                item.Enable(can_move(frame, kind, None, page))
            elif kind != "close":
                item.Enable(bool(candidates(frame, kind, None, page)))
            menu.Bind(
                wx.EVT_MENU,
                lambda e, c=cid: post_alive(
                    frame.app.dispatcher,
                    frame,
                    lambda c=c: frame.run_command(c, None, "context_menu", target=page),
                ),
                item,
            )
    page.GetTopLevelParent().PopupMenu(menu)
    menu.Destroy()
