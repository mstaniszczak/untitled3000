"""Device Files pane (dockable AUI pane ``device_files``): the board's filesystem.

A lazy tree (a folder is listed when it is expanded) with sizes. Double-click / Enter on
a file = **edit on device** (downloaded into the edit cache and opened; saving the tab
uploads it back). Context menu and buttons: Upload Files… (file dialog), upload the file
or folder selected in the Files pane, New Folder, Rename, Delete (asks; folders with their
contents), Download to…, Refresh. Transfers show a progress bar.

Controls are created on first show (startup budget); nothing is listed while the pane is
hidden or the board is not connected.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.core.theme import Theme
from untitled3000.ui.command_calls import command_call
from untitled3000.ui.editor.styling import colour
from untitled3000.ui.micropython import dialogs

if TYPE_CHECKING:
    from untitled3000.services.micropython import RemoteEntry, TransferProgressEvent
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.micropython.bridge import DeviceBridge

_PLACEHOLDER = "…"


# core.mpy_sync / mpy_paths are imported on first use (pathspec costs ~20 ms at startup)
def human_size(n: int) -> str:
    from untitled3000.core.mpy_sync import human_size as hs

    return hs(n)


def join(*parts: str) -> str:
    from untitled3000.core.mpy_paths import join as j

    return j(*parts)


def parent(path: str) -> str:
    from untitled3000.core.mpy_paths import parent as p

    return p(path)


class DeviceFilesPane(wx.Panel):
    def __init__(self, parent: wx.Window, frame: MainFrame) -> None:
        super().__init__(parent)
        self.frame = frame
        self._built = False
        self._theme: Theme | None = None
        self._gen = 0  # refresh generation: results of an older refresh are dropped
        self._want_expanded: set[str] = set()
        self._stale = False  # a refresh was skipped while the pane was hidden
        self.loaded: dict[str, list[RemoteEntry]] = {}  # folder → its entries (for tests)

    @property
    def bridge(self) -> DeviceBridge:
        return self.frame.micropython

    # -- building ---------------------------------------------------------------------------
    def ensure_built(self) -> None:
        """Create the controls on first show; later shows catch up on skipped refreshes."""
        if self._built:
            if self._stale and self._visible():
                self.refresh()
            return
        self._built = True
        self.Freeze()
        bar = wx.BoxSizer(wx.HORIZONTAL)
        self.buttons: dict[str, wx.Button] = {}
        for name, label, tip in (
            ("refresh", "↻", "Refresh the list"),
            ("upload", "Upload…", "Upload local files into the selected board folder"),
            ("mkdir", "New Folder", "Create a folder in the selected board folder"),
            ("delete", "Delete", "Delete the selected file / folder on the board (asks first)"),
        ):
            b = wx.Button(self, label=label, style=wx.BU_EXACTFIT)
            b.SetToolTip(tip)
            b.Bind(wx.EVT_BUTTON, lambda e, n=name: self._on_button(n))
            self.buttons[name] = b
            bar.Add(b, 0, wx.RIGHT, 2)
        self.label = wx.StaticText(self, label="", style=wx.ST_ELLIPSIZE_END)
        self.gauge = wx.Gauge(self, range=1000, size=(-1, 6))
        self.gauge.Hide()
        self.tree = wx.TreeCtrl(
            self,
            style=wx.TR_HIDE_ROOT
            | wx.TR_HAS_BUTTONS
            | wx.TR_LINES_AT_ROOT
            | wx.TR_FULL_ROW_HIGHLIGHT
            | wx.TR_NO_LINES
            | wx.BORDER_NONE,
        )
        self.root = self.tree.AddRoot("/")
        self.tree.Bind(wx.EVT_TREE_ITEM_EXPANDING, self._on_expanding)
        self.tree.Bind(wx.EVT_TREE_ITEM_ACTIVATED, self._on_activated)
        self.tree.Bind(wx.EVT_TREE_ITEM_MENU, self._on_item_menu)
        self.tree.Bind(wx.EVT_CONTEXT_MENU, self._on_context_menu)
        self.tree.Bind(wx.EVT_TREE_KEY_DOWN, self._on_tree_key)
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(bar, 0, wx.EXPAND | wx.ALL, 3)
        s.Add(self.label, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)
        s.Add(self.gauge, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)
        s.Add(self.tree, 1, wx.EXPAND | wx.TOP, 2)
        self.SetSizer(s)
        self.apply_theme(self._theme or self.frame.app.theme)
        self.Layout()
        self.Thaw()
        if self.bridge.connected:
            self.refresh()
        else:
            self.on_disconnected()

    def apply_theme(self, theme: Theme) -> None:
        self._theme = theme
        if not self._built:
            return
        bg = colour(theme.color("chrome_background", theme.color("background")))
        fg = colour(theme.color("chrome_foreground", theme.color("foreground")))
        self.SetBackgroundColour(bg)
        self.label.SetBackgroundColour(bg)
        self.label.SetForegroundColour(fg)
        self.tree.SetBackgroundColour(
            colour(theme.color("sidebar_background", theme.color("chrome_background", "#000000")))
        )
        self.tree.SetForegroundColour(
            colour(theme.color("sidebar_foreground", theme.color("foreground")))
        )

    def _visible(self) -> bool:
        return self._built and self.frame.panes.is_shown("device_files")

    # -- connection -------------------------------------------------------------------------
    def on_connected(self) -> None:
        self.refresh()

    def on_disconnected(self) -> None:
        if not self._built:
            return
        self._gen += 1
        self.tree.DeleteChildren(self.root)
        self.loaded.clear()
        self.label.SetLabel("Not connected — connect from the status bar or the REPL pane")
        self.set_progress(None)

    # -- listing ----------------------------------------------------------------------------
    def refresh(self) -> None:
        """List the board again, keeping expanded folders expanded (later, when hidden)."""
        if not self._visible():
            self._stale = self._built
            return
        self._stale = False
        if not self.bridge.connected:
            self.on_disconnected()
            return
        self._want_expanded = self._expanded_paths() | self._want_expanded
        self._gen += 1
        self.tree.DeleteChildren(self.root)
        self.loaded.clear()
        self.label.SetLabel(f"{self.bridge.port}  /")
        self._load(self.root, "/")

    def _expanded_paths(self) -> set[str]:
        out: set[str] = set()

        def walk(item: wx.TreeItemId) -> None:
            child, cookie = self.tree.GetFirstChild(item)
            while child.IsOk():
                e = self.tree.GetItemData(child)
                if e is not None and e.is_dir and self.tree.IsExpanded(child):
                    out.add(e.path)
                    walk(child)
                child, cookie = self.tree.GetNextChild(item, cookie)

        walk(self.root)
        return out

    def _load(self, item: wx.TreeItemId, path: str) -> None:
        gen = self._gen

        def done(entries: list[RemoteEntry]) -> None:
            if gen != self._gen or not self or not item.IsOk():
                return
            self._fill(item, path, entries)

        def failed(exc: BaseException) -> None:
            if gen != self._gen or not self or not item.IsOk():
                return
            self.tree.DeleteChildren(item)
            self.tree.AppendItem(item, f"(cannot list: {exc})")
            self.bridge.report(f"MicroPython: ls {path}", exc)

        self.bridge.list_dir(path, done, failed)

    def _fill(self, item: wx.TreeItemId, path: str, entries: list[RemoteEntry]) -> None:
        self.tree.DeleteChildren(item)
        self.loaded[path] = list(entries)
        for e in entries:
            label = f"{e.name}/" if e.is_dir else f"{e.name}    {human_size(e.size)}"
            child = self.tree.AppendItem(item, label, data=e)
            if e.is_dir:
                self.tree.AppendItem(child, _PLACEHOLDER)
        if not entries and item == self.root:
            self.tree.AppendItem(item, "(empty)")
        for child in self._children(item):
            e = self.tree.GetItemData(child)
            if e is not None and e.is_dir and e.path in self._want_expanded:
                self._want_expanded.discard(e.path)
                self.tree.Expand(child)

    def _children(self, item: wx.TreeItemId) -> list[wx.TreeItemId]:
        out = []
        child, cookie = self.tree.GetFirstChild(item)
        while child.IsOk():
            out.append(child)
            child, cookie = self.tree.GetNextChild(item, cookie)
        return out

    def _on_expanding(self, evt: wx.TreeEvent) -> None:
        item = evt.GetItem()
        e = self.tree.GetItemData(item)
        if e is None or not e.is_dir:
            return
        kids = self._children(item)
        if len(kids) == 1 and self.tree.GetItemText(kids[0]) == _PLACEHOLDER:
            self.tree.SetItemText(kids[0], "loading…")
            self._load(item, e.path)

    def item_for(self, path: str) -> wx.TreeItemId | None:
        """The tree item of a loaded board path (tests, selection after actions)."""

        def find(item: wx.TreeItemId) -> wx.TreeItemId | None:
            for child in self._children(item):
                e = self.tree.GetItemData(child)
                if e is None:
                    continue
                if e.path == path:
                    return child
                if e.is_dir and path.startswith(e.path.rstrip("/") + "/"):
                    return find(child)
            return None

        return find(self.root)

    # -- selection --------------------------------------------------------------------------
    def entry_at(self, path: str | None) -> RemoteEntry | None:
        """The loaded entry at board path ``path``; without a path, the selected one."""
        if path is None:
            return self.selected_entry()
        item = self.item_for(path) if self._built else None
        return self.tree.GetItemData(item) if item is not None else None

    def selected_entry(self) -> RemoteEntry | None:
        if not self._built:
            return None
        item = self.tree.GetSelection()
        if not item.IsOk():
            return None
        return self.tree.GetItemData(item)

    def has_selection(self) -> bool:
        """A board entry is selected (false before the pane was shown)."""
        return self._built and self.selected_entry() is not None

    def select(self, path: str) -> bool:
        item = self.item_for(path)
        if item is None:
            return False
        self.tree.SelectItem(item)
        return True

    def target_dir(self, folder: str | None = None) -> str:
        """Board folder for uploads / new folders: ``folder`` when given, else the selected
        folder, or the selected file's folder, or ``/``."""
        if folder:
            return folder
        e = self.selected_entry()
        if e is None:
            return "/"
        return e.path if e.is_dir else parent(e.path)

    # -- actions ----------------------------------------------------------------------------
    def open_selected(self, path: str | None = None) -> None:
        e = self.entry_at(path)
        if e is not None and not e.is_dir:
            self.bridge.edit_remote(e.path)

    def download_selected(self, path: str | None = None) -> None:
        e = self.entry_at(path)
        if e is None or e.is_dir:
            return
        local = dialogs.choose_save_path(self.frame, e.name, self.frame.project_root)
        if local is not None:
            self.bridge.download(e.path, local)

    def upload_dialog(self, folder: str | None = None) -> None:
        paths = dialogs.choose_files(self.frame, self.frame.project_root)
        if paths:
            self.bridge.upload_files(paths, self.target_dir(folder))

    def upload_sidebar_selection(self, folder: str | None = None) -> None:
        sb = self.frame.sidebar
        path = sb.selected_path() if sb is not None else None
        if path is None:
            self.frame.set_status_message("Select a file or folder in the Files pane first")
            return
        self.bridge.upload_files([path], self.target_dir(folder))

    def new_folder(self, folder: str | None = None) -> None:
        base = self.target_dir(folder)
        name = dialogs.ask_text(self.frame, f"New folder in {base}:")
        if name:
            self.bridge.mkdir(join(base, name))

    def rename_selected(self, path: str | None = None) -> None:
        e = self.entry_at(path)
        if e is None:
            return
        name = dialogs.ask_text(self.frame, f"Rename {e.path} to:", e.name)
        if name and name != e.name:
            self.bridge.rename(e.path, join(parent(e.path), name))

    def delete_selected(self, path: str | None = None) -> None:
        e = self.entry_at(path)
        if e is None or e.path == "/":
            return
        what = f"the folder {e.path} and everything in it" if e.is_dir else e.path
        if dialogs.confirm(self.frame, f"Delete {what} on the board?", action="Delete"):
            self.bridge.remove(e.path, recursive=e.is_dir)

    def _on_button(self, name: str) -> None:
        command = {
            "refresh": "micropython.refresh_device_files",
            "upload": "micropython.upload_files",
            "mkdir": "micropython.new_device_folder",
            "delete": "micropython.delete_device_file",
        }.get(name)
        if command is not None:
            self.frame.run_command(command, None, "button")

    def _on_activated(self, evt: wx.TreeEvent) -> None:
        e = self.tree.GetItemData(evt.GetItem())
        if e is not None and not e.is_dir:
            self.frame.run_command("micropython.open_device_file", {"path": e.path}, "key")
        else:
            evt.Skip()

    def _on_tree_key(self, evt: wx.TreeEvent) -> None:
        code = evt.GetKeyCode()
        e = self.selected_entry()
        if code in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE):
            if e is not None:
                self.frame.run_command("micropython.delete_device_file", {"path": e.path}, "key")
        elif code == wx.WXK_F2:
            if e is not None:
                self.frame.run_command("micropython.rename_device_file", {"path": e.path}, "key")
        else:
            evt.Skip()

    def _on_item_menu(self, evt: wx.TreeEvent) -> None:
        item = evt.GetItem()
        if item.IsOk():
            self.tree.SelectItem(item)
        self._popup()

    def _on_context_menu(self, evt: wx.ContextMenuEvent) -> None:
        self._popup()

    def menu_entries(self) -> list[tuple[str, Any] | None]:
        e = self.selected_entry()
        live = self.bridge.connected
        entries: list[tuple[str, Any] | None] = []

        here = self.target_dir()  # the clicked row (the menu selects it), as an explicit target

        def run(command: str, **args: Any) -> Callable[[], None]:
            return command_call(self.frame, command, args or None, "menu")

        if e is not None and not e.is_dir:
            entries += [
                ("Open (edit on the board)", run("micropython.open_device_file", path=e.path)),
                ("Download to…", run("micropython.download_device_file", path=e.path)),
                None,
            ]
        sb = self.frame.sidebar
        local = sb.selected_path() if sb is not None else None
        entries += [("Upload Files Here…", run("micropython.upload_files", folder=here))]
        if local is not None:
            entries.append(
                (
                    f"Upload “{local.name}” from the Files pane",
                    run("micropython.upload_selected_in_files", folder=here),
                )
            )
        entries += [("New Folder…", run("micropython.new_device_folder", folder=here))]
        if e is not None:
            entries += [
                None,
                ("Rename…", run("micropython.rename_device_file", path=e.path)),
                ("Delete…", run("micropython.delete_device_file", path=e.path)),
            ]
        refresh = ("Refresh", run("micropython.refresh_device_files"))
        entries += [None, refresh]
        return entries if live else [refresh]

    def _popup(self) -> None:
        menu = wx.Menu()
        for entry in self.menu_entries():
            if entry is None:
                menu.AppendSeparator()
                continue
            label, fn = entry
            item = menu.Append(wx.ID_ANY, label)
            menu.Bind(wx.EVT_MENU, lambda _e, f=fn: f(), item)
        self.tree.PopupMenu(menu)
        menu.Destroy()

    # -- progress ---------------------------------------------------------------------------
    def set_progress(self, ev: TransferProgressEvent | None) -> None:
        if not self._built:
            return
        if ev is None:
            if self.gauge.IsShown():
                self.gauge.Hide()
                if self.bridge.connected:
                    self.label.SetLabel(f"{self.bridge.port}  /")
                self.Layout()
            return
        total = ev.overall_total if ev.overall_total else ev.total
        done = ev.overall_done if ev.overall_total else ev.done
        self.gauge.SetValue(int(done * 1000 / total) if total else 1000)
        self.label.SetLabel(f"{ev.operation} {ev.path}  {human_size(done)} / {human_size(total)}")
        if not self.gauge.IsShown():
            self.gauge.Show()
            self.Layout()
