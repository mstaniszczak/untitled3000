"""Sidebar file tree: lazy, async directory listing, manual refresh (folder / whole project).

Directory listing runs on the async runtime's executor (network / WSL folders can be slow);
results are applied on the GUI thread via the Dispatcher. Refresh re-lists a folder and all
of its *expanded* descendants, keeping expansion and selection.

``decorate(path, is_dir) -> colour | None`` (set by the git bridge) colours items, e.g. by git
status; ``refresh_decorations()`` re-applies it to every loaded item.

What is listed: ``hidden(path, is_dir)`` entries never (built-in names such as ``.git`` and
caches, hidden files with ``files.show_hidden`` off); entries ``ignored(path, is_dir)`` by
the project's ignore rules follow ``mode()`` — the setting ``files.tree_ignored``
(``core.ignore.tree_visibility``): ``"dim"`` greys them out (theme ``tree_ignored``; the
children of an ignored folder too), ``"hide"`` leaves them out, ``"show"`` shows them
normally. :meth:`Sidebar.refresh_all` re-lists every loaded folder (the setting changed).

Inline name editing (New File / New Folder / Rename; ui/file_ops.py does the disk work):
``begin_new`` / ``begin_rename`` open the label editor on a temporary / the item;
``commit_edit`` validates the typed name (``core.fileops.validate_name``) and hands it to the
caller's ``on_commit``, which ends with ``finish_edit`` (success, then ``reload_folder``) or
``reopen_edit`` (error: edit again). Labels are editable only while such an edit runs.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import wx

from untitled3000 import platform
from untitled3000.core.async_bridge import run_async
from untitled3000.core.paths import display_name
from untitled3000.core.theme import Theme
from untitled3000.ui.deferred import post_alive
from untitled3000.ui.editor.styling import colour

if TYPE_CHECKING:
    from untitled3000.ui.app import Application

DEFAULT_IGNORED = frozenset(
    {".git", "__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache", ".DS_Store", "Thumbs.db"}
)
IgnorePredicate = Callable[[Path, bool], bool]  # (abs path, is_dir) -> ignored?
Decorator = Callable[[Path, bool], "wx.Colour | None"]  # (abs path, is_dir) -> text colour
MenuEntry = tuple[str, str]  # (label, command id)


@dataclass
class _Node:
    path: Path
    is_dir: bool
    loaded: bool = False
    dim: bool = False  # ignored by the project's rules, shown greyed out


@dataclass
class _Edit:
    """An inline name edit in progress."""

    kind: str  # "new_file" | "new_folder" | "rename"
    item: wx.TreeItemId  # the temporary item (new) or the renamed one
    folder: Path  # where the name lives
    original: str  # the current name ("" for new items)
    is_dir: bool
    on_commit: Callable[[str], None]
    busy: bool = False  # the disk operation runs


Entry = tuple[str, bool]  # (name, dim)


def _list_dir(
    path: Path,
    hidden: IgnorePredicate,
    ignored: IgnorePredicate,
    mode: str,
    parent_dim: bool = False,
) -> tuple[list[Entry], list[Entry]]:
    """Sorted (folders, files) of ``path`` to show (runs on the executor). ``parent_dim``:
    ``path`` itself is ignored — everything in it is, too (no rule lookups needed)."""
    from untitled3000.core.ignore import tree_visibility  # pathspec: not at import time

    dirs: list[Entry] = []
    files: list[Entry] = []
    with os.scandir(path) as it:
        for e in it:
            try:
                is_dir = e.is_dir()
            except OSError:
                continue
            p = Path(e.path)
            if hidden(p, is_dir):
                continue
            show = tree_visibility(
                mode, always_hidden=False, ignored=parent_dim or ignored(p, is_dir)
            )
            if show is None:
                continue
            (dirs if is_dir else files).append((e.name, show == "dim"))

    def key(entry: Entry) -> str:
        return entry[0].casefold()

    return sorted(dirs, key=key), sorted(files, key=key)


class Sidebar(wx.Panel):
    def __init__(
        self,
        parent: wx.Window,
        app: Application,
        root: Path,
        on_open: Callable[[Path], None],
        ignored: IgnorePredicate | None = None,
        *,
        hidden: IgnorePredicate | None = None,
        mode: Callable[[], str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.app = app
        self.root = root
        self.on_open = on_open
        self.hidden: IgnorePredicate = hidden or (lambda p, d: p.name in DEFAULT_IGNORED)
        self.ignored: IgnorePredicate = ignored or (lambda p, d: False)
        self.mode: Callable[[], str] = mode or (lambda: "hide")
        self.tree = wx.TreeCtrl(
            self,
            style=wx.TR_HAS_BUTTONS
            | wx.TR_LINES_AT_ROOT
            | wx.TR_HIDE_ROOT
            | wx.TR_SINGLE
            | wx.TR_FULL_ROW_HIGHLIGHT
            | wx.TR_NO_LINES
            | wx.TR_EDIT_LABELS  # only while begin_new / begin_rename runs (vetoed otherwise)
            | wx.BORDER_NONE,
        )
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(self.tree, 1, wx.EXPAND)
        self.SetSizer(s)
        self._hidden_root = self.tree.AddRoot("")
        self.root_item = self.tree.AppendItem(self._hidden_root, display_name(root))
        self.tree.SetItemData(self.root_item, _Node(root, True))
        self.tree.SetItemBold(self.root_item, True)
        self.tree.SetItemHasChildren(self.root_item, True)
        self._pending: dict[Path, int] = {}  # path -> generation (latest refresh wins)
        self._pending_expand: set[str] = set()  # relative paths to expand once loaded
        self.decorate: Decorator | None = None
        self._fg = self.tree.GetForegroundColour()
        self._dim_fg = wx.Colour(128, 128, 128)
        self._edit: _Edit | None = None

        self.tree.Bind(wx.EVT_TREE_ITEM_EXPANDING, self._on_expanding)
        self.tree.Bind(wx.EVT_TREE_ITEM_ACTIVATED, self._on_activated)
        self.tree.Bind(wx.EVT_TREE_ITEM_MENU, self._on_menu)
        self.tree.Bind(wx.EVT_TREE_BEGIN_LABEL_EDIT, self._on_begin_edit)
        self.tree.Bind(wx.EVT_TREE_END_LABEL_EDIT, self._on_end_edit)
        self.tree.Expand(self.root_item)

    def apply_theme(self, theme: Theme) -> None:
        bg = colour(
            theme.color(
                "sidebar_background", theme.color("chrome_background", theme.color("background"))
            )
        )
        fg = colour(theme.color("sidebar_foreground", theme.color("foreground")))
        self.tree.SetBackgroundColour(bg)
        self.tree.SetForegroundColour(fg)
        self.SetBackgroundColour(bg)
        self._fg = fg
        self._dim_fg = colour(
            theme.color(
                "tree_ignored", theme.color("git_tree_ignored", theme.color("gutter_foreground"))
            )
        )
        self.refresh_decorations()

    # -- model helpers ----------------------------------------------------------------------
    def _node(self, item: wx.TreeItemId) -> _Node | None:
        data = self.tree.GetItemData(item) if item.IsOk() else None
        return data if isinstance(data, _Node) else None

    def selected_path(self) -> Path | None:
        node = self._node(self.tree.GetSelection())
        return node.path if node else None

    def selected_node(self) -> tuple[Path, bool] | None:
        """(path, is_dir) of the selected item."""
        node = self._node(self.tree.GetSelection())
        return (node.path, node.is_dir) if node else None

    def item_of(self, path: Path) -> wx.TreeItemId | None:
        """Tree item for ``path`` (the root included; None if not loaded)."""
        if path == self.root:
            return self.root_item
        return self.find_item(path)

    def is_dir(self, path: Path) -> bool | None:
        """Whether a shown item is a folder (None: not shown)."""
        item = self.item_of(path)
        node = self._node(item) if item is not None else None
        return node.is_dir if node else None

    def find_item(self, path: Path) -> wx.TreeItemId | None:
        """Tree item for an already-loaded path (None if not shown)."""
        try:
            rel = path.relative_to(self.root)
        except ValueError:
            return None
        item = self.root_item
        for part in rel.parts:
            child, cookie = self.tree.GetFirstChild(item)
            found = None
            while child.IsOk():
                n = self._node(child)
                if n is not None and n.path.name.casefold() == part.casefold():
                    found = child
                    break
                child, cookie = self.tree.GetNextChild(item, cookie)
            if found is None:
                return None
            item = found
        return item

    # -- loading ----------------------------------------------------------------------------
    def _load(self, item: wx.TreeItemId, *, then: Callable[[], None] | None = None) -> None:
        node = self._node(item)
        if node is None or not node.is_dir:
            return
        path = node.path
        gen = self._pending.get(path, 0) + 1
        self._pending[path] = gen
        hidden, ignored, mode, parent_dim = self.hidden, self.ignored, self.mode(), node.dim

        async def work() -> tuple[list[Entry], list[Entry]]:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(
                None, _list_dir, path, hidden, ignored, mode, parent_dim
            )

        def done(result: tuple[list[Entry], list[Entry]]) -> None:
            if not self or self._pending.get(path) != gen:
                return  # a newer refresh of this folder superseded us
            item_now = self.root_item if path == self.root else self.find_item(path)
            if item_now is None:
                return
            from untitled3000.core import startup_trace as trace

            with trace.span("tree_populate"):
                self._populate(item_now, *result)
            trace.mark("tree_root_listed" if path == self.root else "tree_subfolder_listed")
            if then is not None:
                then()

        def failed(exc: BaseException) -> None:
            if self:
                self.app.show_error(f"Cannot list {path}: {exc}")

        run_async(self.app.runtime, self.app.dispatcher, work(), on_done=done, on_error=failed)

    def _populate(self, item: wx.TreeItemId, dirs: list[Entry], files: list[Entry]) -> None:
        node = self._node(item)
        assert node is not None
        if self._edit_in(item):
            self.cancel_edit()  # the folder is re-listed under the editor (refresh)
        expanded = {p for p in self._expanded_paths(item) if p != node.path}
        selected = self.selected_path()
        self.tree.Freeze()
        try:
            self.tree.DeleteChildren(item)
            for name, dim in dirs:
                child = self.tree.AppendItem(item, name)
                self.tree.SetItemData(child, _Node(node.path / name, True, dim=dim))
                self.tree.SetItemHasChildren(child, True)
                self._decorate_item(child, node.path / name, True)
            for name, dim in files:
                child = self.tree.AppendItem(item, name)
                self.tree.SetItemData(child, _Node(node.path / name, False, dim=dim))
                self._decorate_item(child, node.path / name, False)
            node.loaded = True
            if not dirs and not files:
                self.tree.SetItemHasChildren(item, False)
        finally:
            self.tree.Thaw()
        # re-expand previously expanded sub-folders (each reloads itself → recursive refresh)
        for p in sorted(expanded, key=lambda x: len(x.parts)):
            sub = self.find_item(p)
            if sub is not None:
                self.tree.Expand(sub)
        if selected is not None:
            sel = self.find_item(selected)
            if sel is not None:
                self.tree.SelectItem(sel)
        for rel in sorted(self._pending_expand, key=lambda r: r.count("/")):
            sub = self.find_item(self.root / rel)
            if sub is not None:
                self._pending_expand.discard(rel)
                self.tree.Expand(sub)

    # -- decorations (git status colours) -----------------------------------------------------
    def _decorate_item(self, item: wx.TreeItemId, path: Path, is_dir: bool) -> None:
        node = self._node(item)
        if node is not None and node.dim:
            want = self._dim_fg  # ignored: greyed out, whatever its git status
        else:
            c = self.decorate(path, is_dir) if self.decorate is not None else None
            want = c if c is not None else self._fg
        if self.tree.GetItemTextColour(item) != want:
            self.tree.SetItemTextColour(item, want)

    def refresh_decorations(self) -> None:
        """Re-colour every loaded item (after the git status changed)."""

        def walk(it: wx.TreeItemId) -> None:
            child, cookie = self.tree.GetFirstChild(it)
            while child.IsOk():
                n = self._node(child)
                if n is not None:
                    self._decorate_item(child, n.path, n.is_dir)
                    if n.is_dir and n.loaded:
                        walk(child)
                child, cookie = self.tree.GetNextChild(it, cookie)

        n = self._node(self.root_item)
        if n is not None:
            self._decorate_item(self.root_item, n.path, True)
        walk(self.root_item)

    def is_dimmed(self, path: Path) -> bool | None:
        """Whether a shown item is greyed out as ignored (None: not shown)."""
        item = self.item_of(path)
        node = self._node(item) if item is not None else None
        return node.dim if node else None

    def colour_of(self, path: Path) -> wx.Colour | None:
        """Text colour of a loaded item (tests)."""
        item = self.root_item if path == self.root else self.find_item(path)
        return self.tree.GetItemTextColour(item) if item is not None else None

    # -- session state ----------------------------------------------------------------------
    def expanded_relative(self) -> list[str]:
        """Expanded folders as POSIX paths relative to the root (for the session)."""
        out = []
        for p in self._expanded_paths(self.root_item):
            if p != self.root:
                out.append(p.relative_to(self.root).as_posix())
        return out

    def expand_relative(self, rels: list[str]) -> None:
        """Expand these folders as soon as they are loaded (listing is asynchronous)."""
        self._pending_expand.update(r for r in rels if r and ".." not in r.split("/"))
        for rel in sorted(self._pending_expand, key=lambda r: r.count("/")):
            sub = self.find_item(self.root / rel)
            if sub is not None:
                self._pending_expand.discard(rel)
                self.tree.Expand(sub)

    def _expanded_paths(self, item: wx.TreeItemId) -> list[Path]:
        out: list[Path] = []

        def walk(it: wx.TreeItemId) -> None:
            n = self._node(it)
            if n is not None and n.is_dir and self.tree.IsExpanded(it):
                out.append(n.path)
                child, cookie = self.tree.GetFirstChild(it)
                while child.IsOk():
                    walk(child)
                    child, cookie = self.tree.GetNextChild(it, cookie)

        walk(item)
        return out

    def refresh_folder(self, path: Path | None = None) -> None:
        """Recursive rescan of ``path`` (default: selected folder) independent of the watcher."""
        target = path or self.selected_path() or self.root
        item = self.root_item if target == self.root else self.find_item(target)
        if item is None:
            return
        node = self._node(item)
        if node is not None and not node.is_dir:
            item = self.tree.GetItemParent(item)
            node = self._node(item)
        if node is None:
            return
        # _populate recreates the children and re-expands previously expanded sub-folders;
        # those are new (unloaded) nodes, so each re-lists itself → recursive refresh.
        self._load(item)
        self.app.flash(f"Refreshing {node.path.name or node.path}…")

    def refresh_all(self) -> None:
        """Re-list the whole tree, keeping expansion and selection (``files.tree_ignored`` /
        ``files.show_hidden`` changed); quietly, unlike :meth:`refresh_folder`."""
        self._load(self.root_item)

    def reload_folder(
        self,
        folder: Path,
        *,
        select: Path | None = None,
        renamed: tuple[Path, Path] | None = None,
    ) -> None:
        """Re-list ``folder`` after a file operation, then select ``select``. ``renamed`` =
        (old, new): folders expanded below ``old`` stay expanded below ``new``."""
        item = self.item_of(folder)
        if item is None:
            return
        if renamed is not None:
            old, new = renamed
            old_item = self.item_of(old)
            if old_item is not None:
                for p in self._expanded_paths(old_item):
                    try:
                        target = new / p.relative_to(old)
                        self._pending_expand.add(target.relative_to(self.root).as_posix())
                    except ValueError:
                        pass

        def then() -> None:
            sel = self.item_of(select) if select is not None else None
            if sel is not None:
                self.tree.SelectItem(sel)
                self.tree.EnsureVisible(sel)

        self._load(item, then=then)

    def remove_path(self, path: Path) -> None:
        """Drop a deleted file / folder from the tree (other folders keep their state)."""
        item = self.find_item(path)
        if item is None or item == self.root_item:
            return
        parent = self.tree.GetItemParent(item)
        if self._edit is not None and self._edit.item == item:
            self.cancel_edit()
        self.tree.Delete(item)
        if parent.IsOk() and self.tree.GetChildrenCount(parent, False) == 0:
            self.tree.SetItemHasChildren(parent, False)

    # -- inline name editing ----------------------------------------------------------------
    @property
    def editing(self) -> bool:
        return self._edit is not None

    def _edit_in(self, folder_item: wx.TreeItemId) -> bool:
        edit = self._edit
        if edit is None or not edit.item.IsOk():
            return False
        return self.tree.GetItemParent(edit.item) == folder_item

    def child_names(self, folder: Path, *, skip: wx.TreeItemId | None = None) -> list[str]:
        """Names shown below ``folder`` (validation of a new name)."""
        item = self.item_of(folder)
        out: list[str] = []
        if item is None:
            return out
        child, cookie = self.tree.GetFirstChild(item)
        while child.IsOk():
            n = self._node(child)
            if n is not None and (skip is None or child != skip):
                out.append(n.path.name)
            child, cookie = self.tree.GetNextChild(item, cookie)
        return out

    def begin_new(self, folder: Path, is_dir: bool, on_commit: Callable[[str], None]) -> bool:
        """Show a temporary item with an empty name editor in ``folder`` (listing and
        expanding it first). False when the folder isn't shown in the tree."""
        item = self.item_of(folder)
        node = self._node(item) if item is not None else None
        if item is None or node is None or not node.is_dir:
            return False
        self.cancel_edit()

        def start() -> None:
            it = self.item_of(folder)
            if not self or it is None:
                return
            self.tree.Expand(it)
            pos = 0
            if not is_dir:  # files go after the folders
                child, cookie = self.tree.GetFirstChild(it)
                while child.IsOk():
                    n = self._node(child)
                    if n is None or not n.is_dir:
                        break
                    pos += 1
                    child, cookie = self.tree.GetNextChild(it, cookie)
            temp = self.tree.InsertItem(it, pos, "")
            self.tree.SetItemHasChildren(it, True)
            kind = "new_folder" if is_dir else "new_file"
            self._edit = _Edit(kind, temp, folder, "", is_dir, on_commit)
            self.tree.EnsureVisible(temp)
            self.tree.SelectItem(temp)
            self._open_editor("")

        if node.loaded:
            start()
        else:
            self.tree.Expand(item)  # lists it; the listing below (newer) wins
            self._load(item, then=start)
        return True

    def begin_rename(self, path: Path, on_commit: Callable[[str], None]) -> bool:
        """Edit the name of a shown item (for files the name without the extension is
        pre-selected). False when it isn't shown."""
        item = self.find_item(path)
        node = self._node(item) if item is not None else None
        if item is None or node is None or item == self.root_item:
            return False
        self.cancel_edit()
        self._edit = _Edit("rename", item, path.parent, path.name, node.is_dir, on_commit)
        self.tree.EnsureVisible(item)
        self.tree.SelectItem(item)
        self._open_editor(path.name)
        return True

    def _open_editor(self, text: str) -> None:
        edit = self._edit
        if not self or edit is None or not edit.item.IsOk():
            return
        from untitled3000.core.fileops import stem_length

        self.tree.SetItemText(edit.item, text)
        self.tree.SetFocus()
        self.tree.EditLabel(edit.item)
        ctrl = self.tree.GetEditControl()
        if ctrl is not None:
            ctrl.SetValue(text)
            ctrl.SetSelection(0, stem_length(text, edit.is_dir) if text else 0)

    def edit_text(self) -> str | None:
        """Text of the open label editor (None: none open)."""
        ctrl = self.tree.GetEditControl()
        return ctrl.GetValue() if ctrl is not None else None

    def end_label_edit(self, text: str | None) -> None:
        """Close the label editor as if ``text`` was typed + Enter (None = Esc)."""
        edit = self._edit
        if edit is None or not edit.item.IsOk():
            return
        ctrl = self.tree.GetEditControl()
        if ctrl is None:
            if text is None:
                self.cancel_edit()
            else:
                self.commit_edit(text)
            return
        if text is not None:
            ctrl.SetValue(text)
        self.tree.EndEditLabel(edit.item, discardChanges=text is None)

    def _on_begin_edit(self, evt: wx.TreeEvent) -> None:
        edit = self._edit
        if edit is None or edit.busy or evt.GetItem() != edit.item:
            evt.Veto()  # labels are edited only through begin_new / begin_rename

    def _on_end_edit(self, evt: wx.TreeEvent) -> None:
        evt.Veto()  # the label comes from the re-listing after the operation
        edit = self._edit
        if edit is None or edit.busy:
            return
        if evt.IsEditCancelled():
            post_alive(self.app.dispatcher, self, self.cancel_edit)
        else:
            post_alive(self.app.dispatcher, self, self.commit_edit, evt.GetLabel())

    def commit_edit(self, text: str) -> str:
        """Validate ``text`` and hand it to the edit's ``on_commit``. Returns the error (the
        editor opens again with the text) or ""."""
        from untitled3000.core.fileops import validate_name

        edit = self._edit
        if not self or edit is None or edit.busy:
            return ""
        if (edit.kind == "rename" and text == edit.original) or not text.strip():
            self.cancel_edit()  # unchanged, or left empty (e.g. clicked elsewhere): no error
            return ""
        current = edit.original if edit.kind == "rename" else None
        error = validate_name(text, self.child_names(edit.folder, skip=edit.item), current=current)
        if error:
            self.reopen_edit(text, error)
            return error
        edit.busy = True
        if edit.item.IsOk():
            self.tree.SetItemText(edit.item, text)
        edit.on_commit(text)
        return ""

    def reopen_edit(self, text: str, error: str) -> None:
        """The name was refused (validation or the disk): say why and edit it again."""
        edit = self._edit
        if not self or edit is None:
            return
        edit.busy = False
        self.app.show_error(error)
        post_alive(self.app.dispatcher, self, self._open_editor, text)

    def finish_edit(self) -> None:
        """The operation succeeded: forget the edit (the caller re-lists the folder)."""
        self._edit = None

    def cancel_edit(self) -> None:
        """Esc / refresh: drop the temporary item, restore a renamed item's label."""
        edit, self._edit = self._edit, None
        if not self or edit is None or not edit.item.IsOk():
            return
        if edit.kind == "rename":
            self.tree.SetItemText(edit.item, edit.original)
            return
        parent = self.tree.GetItemParent(edit.item)
        self.tree.Delete(edit.item)
        if parent.IsOk() and self.tree.GetChildrenCount(parent, False) == 0:
            self.tree.SetItemHasChildren(parent, False)

    # -- events -----------------------------------------------------------------------------
    def _on_expanding(self, evt: wx.TreeEvent) -> None:
        item = evt.GetItem()
        node = self._node(item)
        if node is not None and node.is_dir and not node.loaded:
            if not self.tree.ItemHasChildren(item) or self.tree.GetChildrenCount(item) == 0:
                self.tree.AppendItem(item, "…")  # placeholder while loading
            self._load(item)
        evt.Skip()

    def _on_activated(self, evt: wx.TreeEvent) -> None:
        node = self._node(evt.GetItem())
        if node is None:
            return
        if node.is_dir:
            self.tree.Toggle(evt.GetItem())
        else:
            # after the double click is done: the tree takes the focus back once the event
            # returns, which would push a floating window holding the file behind the main one
            post_alive(self.app.dispatcher, self, self.on_open, node.path)

    def menu_entries(self, path: Path, is_dir: bool) -> list[MenuEntry | None]:
        """The context menu of an item: (label, action) pairs, None = separator. Actions
        are command ids, run with ``{"path": …}``."""
        is_root = path == self.root
        out: list[MenuEntry | None] = []
        if not is_dir:
            out.append(("Open", "sidebar.open"))
        out += [("New File…", "sidebar.new_file"), ("New Folder…", "sidebar.new_folder")]
        if not is_root:
            out += [
                None,
                ("Rename…", "sidebar.rename"),
                ("Delete Folder…" if is_dir else "Delete File…", "sidebar.delete"),
            ]
        out.append(None)
        if is_dir:
            out.append(("Find in Folder…", "sidebar.find_in_folder"))
            if is_root:
                out.append(("Refresh", "project.refresh"))
            else:
                out.append(("Refresh Folder", "sidebar.refresh_folder"))
            out.append(None)
        out.append(("Git: Show History", "git.show_history"))
        if not is_dir:
            out.append(("Local History: Show File History", "history.show_file"))
        out.append(None)
        out += [("Copy Path", "sidebar.copy_path"), ("Reveal in Explorer", "sidebar.reveal")]
        return out

    def run_menu_action(self, action: str, path: Path) -> None:
        run = getattr(self.GetTopLevelParent(), "run_command", None)
        if run is not None:
            args = None if action == "project.refresh" else {"path": str(path)}
            run(action, args, "context_menu")

    def _on_menu(self, evt: wx.TreeEvent) -> None:
        item = evt.GetItem()
        node = self._node(item)
        if node is None or self._edit is not None:
            return
        self.tree.SelectItem(item)
        from untitled3000.core.keymap import format_keys
        from untitled3000.ui.main_frame import SHORTCUT_GUARD

        path = node.path
        menu = wx.Menu()
        with wx.LogNull():  # shortcut text is deliberately unparseable (no accelerators)
            for entry in self.menu_entries(path, node.is_dir):
                if entry is None:
                    menu.AppendSeparator()
                    continue
                label, action = entry
                keys = self.app.keymap.keys_for(action, {}) if "." in action else None
                if keys:
                    label = f"{label}\t{format_keys(keys)}{SHORTCUT_GUARD}"
                mi = menu.Append(wx.ID_ANY, label)
                # after the menu closed: commands start inline edits or open dialogs
                menu.Bind(
                    wx.EVT_MENU,
                    lambda e, a=action: post_alive(
                        self.app.dispatcher, self, self.run_menu_action, a, path
                    ),
                    mi,
                )
        self.PopupMenu(menu)
        menu.Destroy()


def copy_text(text: str) -> None:
    if wx.TheClipboard.Open():
        try:
            wx.TheClipboard.SetData(wx.TextDataObject(text))
        finally:
            wx.TheClipboard.Close()


def reveal(path: Path) -> None:
    """Show ``path`` in the system file manager: selected (Explorer, Finder) or, on Linux,
    its folder opened."""
    argv = platform.reveal_command(path)
    if argv is not None:
        try:
            subprocess.Popen(argv)
            return
        except OSError:
            pass
    wx.LaunchDefaultApplication(str(path.parent))
