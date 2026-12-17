"""File operations of the file tree: new file / folder, rename, delete, find in folder.

Disk work runs on the async runtime's executor (network / WSL paths can be slow); results
come back on the GUI thread. After an operation everything that knows the path follows it:

* open tabs (every window, parked workspaces too): buffer path, tab title, syntax, the file
  watcher (unwatch old / watch new with the buffer's disk state), LSP (re-opened under the
  new URI), git gutter, breakpoints (``debug.saved``), Reopen Closed File history;
* the project file index (Goto Anything) and the file tree (re-listed / node removed);
* git status (refreshed for the touched paths).

Delete moves to the Recycle Bin (Send2Trash) on local disks. WSL / UNC / network paths
(``core.paths.classify_path`` → remote) have no Recycle Bin — Send2Trash would delete them
permanently without saying so — so they get a second, explicit "delete permanently?"
confirmation and ``core.fileops.delete_permanently``.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core import fileops
from untitled3000.core.async_bridge import run_async
from untitled3000.core.paths import path_key
from untitled3000.core.syntax import detect_syntax, first_line_of
from untitled3000.ui import dialogs

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.sidebar import Sidebar

log = logging.getLogger(__name__)


class FileOps:
    def __init__(self, frame: MainFrame) -> None:
        self.frame = frame

    # -- helpers ----------------------------------------------------------------------------
    def _windows(self) -> list[MainFrame]:
        return [w for w in self.frame.app.windows if w] or [self.frame]

    def views_under(self, path: Path) -> list[tuple[MainFrame, EditorView]]:
        """Open tabs (all windows, parked workspaces too) on ``path`` or below it."""
        out: list[tuple[MainFrame, EditorView]] = []
        for w in self._windows():
            for v in w.all_views():
                p = v.buffer.path
                if p is not None and fileops.is_inside(p, path):
                    out.append((w, v))
        return out

    def _sidebars(self) -> list[Sidebar]:
        return [w.sidebar for w in self._windows() if w.sidebar is not None]

    def _run(
        self,
        fn: Callable[..., Any],
        *args: Any,
        on_done: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
    ) -> None:
        call = functools.partial(fn, *args)

        async def work() -> Any:
            return await asyncio.get_running_loop().run_in_executor(None, call)

        app = self.frame.app
        run_async(app.runtime, app.dispatcher, work(), on_done=on_done, on_error=on_error)

    def _git_refresh(self, *paths: Path) -> None:
        for w in self._windows():
            w.git.paths_changed(*paths)

    def _status(self, text: str) -> None:
        if self.frame:
            self.frame.set_status_message(text)

    # -- new file / folder ------------------------------------------------------------------
    def new_item(self, folder: Path, is_dir: bool) -> None:
        """Ask for a name (inline in the file tree when ``folder`` is shown there, else a
        dialog), create it, open a new file."""
        sb = self.frame.sidebar
        if sb is not None and sb.begin_new(
            folder, is_dir, lambda name: self._create(folder, name, is_dir, sb)
        ):
            return
        what = "folder" if is_dir else "file"
        name = dialogs.ask_name(
            self.frame, f"New {what} in {folder}:", "", lambda n: fileops.validate_name(n)
        )
        if name:
            self._create(folder, name, is_dir, None)

    def _create(self, folder: Path, name: str, is_dir: bool, sb: Sidebar | None) -> None:
        target = folder / name

        def done(_: object) -> None:
            if sb:
                sb.finish_edit()
            for tree in self._sidebars():
                tree.reload_folder(folder, select=target if tree is sb else None)
            if not is_dir:
                for idx in self.frame.app.indexes.values():
                    idx.index.add([target])
                if self.frame:
                    self.frame.open_file(target)
                self._git_refresh(target)
            self._status(f"Created {target}")

        def failed(exc: BaseException) -> None:
            msg = f"Cannot create {name}: {fileops.describe_error(exc)}"
            if sb and sb.editing:
                sb.reopen_edit(name, msg)
            elif self.frame:
                self.frame.show_error(msg)

        fn = fileops.create_folder if is_dir else fileops.create_file
        self._run(fn, target, on_done=done, on_error=failed)

    # -- rename -----------------------------------------------------------------------------
    def rename(self, path: Path, is_dir: bool) -> None:
        """Rename inline in the tree (dialog when the item isn't shown there)."""
        sb = self.frame.sidebar
        if sb is not None and sb.begin_rename(
            path, lambda name: self._rename(path, name, is_dir, sb)
        ):
            return

        def check(n: str) -> str:
            return "" if n == path.name else fileops.validate_name(n, current=path.name)

        name = dialogs.ask_name(self.frame, f"Rename {path.name} to:", path.name, check)
        if name and name != path.name:
            self._rename(path, name, is_dir, None)

    def _rename(self, old: Path, name: str, is_dir: bool, sb: Sidebar | None) -> None:
        new = old.parent / name
        affected = self.views_under(old)
        dirty = [(w, v) for w, v in affected if v.dirty]
        if dirty:
            answer = dialogs.ask_save_changes(
                self.frame,
                [v.buffer.display_name for _, v in dirty],
                verb="Before renaming, save changes to",
            )
            if answer == "cancel" or (
                answer == "save" and not all(w.save_view(v, sync=True) for w, v in dirty)
            ):
                if sb:
                    sb.cancel_edit()
                return
            # "Don't Save": rename on disk, the edits stay in the renamed tab
        watcher = self.frame.app.watcher
        held = list({path_key(p): p for p in (v.buffer.path for _, v in affected) if p}.values())
        for p in held:
            watcher.begin_write(p)  # the old path vanishing is not a deletion

        def done(_: object) -> None:
            for w, v in affected:
                if v and v.buffer.path is not None:
                    target = fileops.remap_path(v.buffer.path, old, new)
                    if target is not None:
                        self._move_view(w, v, target)
            for p in held:
                watcher.cancel_write(p)  # no-op once unwatched
            for w in self._windows():
                w.closed_paths[:] = [fileops.remap_path(p, old, new) or p for p in w.closed_paths]
                w.lazy.remap(old, new)  # restored tabs not shown yet
            self._reindex_renamed(old, new, is_dir)
            for w in self._windows():  # breakpoints of files without an open tab, too
                w.debug.files_renamed(old, new)
            if sb:
                sb.finish_edit()
            for tree in self._sidebars():
                tree.reload_folder(
                    old.parent, select=new if tree is sb else None, renamed=(old, new)
                )
            self._git_refresh(old, new)
            self._status(f"Renamed {old.name} → {new.name}")

        def failed(exc: BaseException) -> None:
            for p in held:
                watcher.cancel_write(p)
            msg = f"Cannot rename {old.name}: {fileops.describe_error(exc)}"
            if sb and sb.editing:
                sb.reopen_edit(name, msg)
            elif self.frame:
                self.frame.show_error(msg)

        def work() -> None:
            if is_dir:  # Windows: no rename while a watch handle inside is open
                watcher.release_folder(old)
            fileops.rename_path(old, new)

        self._run(work, on_done=done, on_error=failed)

    def _move_view(self, w: MainFrame, v: EditorView, target: Path) -> None:
        """Point an open tab at its renamed file."""
        b = v.buffer
        old = b.path
        assert old is not None
        watcher = w.app.watcher
        watcher.unwatch_file(old)
        b.path = target
        watcher.watch_file(target, mtime_ns=b.disk_mtime_ns, size=b.disk_size)
        assoc = w.app.settings.get("files.associations") or {}
        first = first_line_of(v.GetLine(0) if v.GetLineCount() > 0 else "")
        old_auto, new_auto = detect_syntax(old, assoc, first), detect_syntax(target, assoc, first)
        if new_auto != old_auto and b.syntax != new_auto:  # a manual choice survives a.py → b.py
            b.syntax = new_auto
            w.configure_view(v)
        w.lsp.attach(v)  # path changed → closes the old URI, opens the new one
        w.git.attach(v)
        w.debug.saved(v, old)  # breakpoints follow the file
        w._update_tab(v)
        if v is w.active_view():
            w.refresh_status()
            watcher.set_active(target)

    def _reindex_renamed(self, old: Path, new: Path, is_dir: bool) -> None:
        for idx in self.frame.app.indexes.values():
            fi = idx.index
            if not is_dir:
                fi.remove([old])
                fi.add([new])
                continue
            if fi.relpath(old) not in (None, ""):
                fi.remove_prefix(old)
            if fi.relpath(new) not in (None, ""):
                idx.build(new)  # rescan the renamed folder (ignore rules may differ)

    # -- delete -----------------------------------------------------------------------------
    def delete(self, path: Path, is_dir: bool) -> None:
        """Confirm (a folder's content is counted first, off the GUI thread), then move to
        the Recycle Bin — or, where there is none, delete permanently after a warning."""
        if not is_dir:
            self._confirm_delete(path, False, "")
            return
        self._status(f"Counting the items in {path.name}…")

        def counted(result: tuple[int, int, bool]) -> None:
            self._status("")
            files, dirs, _ = result
            summary = fileops.tree_summary(*result) if files or dirs else ""
            self._confirm_delete(path, True, summary)

        def failed(exc: BaseException) -> None:
            if self.frame:
                self.frame.show_error(f"Cannot read {path.name}: {fileops.describe_error(exc)}")

        self._run(fileops.count_tree, path, on_done=counted, on_error=failed)

    def _confirm_delete(self, path: Path, is_dir: bool, summary: str) -> None:
        if not self.frame:
            return
        what = "folder" if is_dir else "file"
        contents = f" and everything in it ({summary})" if summary else ""
        trash = fileops.has_recycle_bin(path)
        if trash:
            ok = dialogs.confirm(
                self.frame,
                f'Move the {what} "{path.name}"{contents} to the Recycle Bin?\n\n{path}',
                action="Move to Recycle Bin",
            )
        else:
            ok = dialogs.confirm(
                self.frame,
                f'Delete the {what} "{path.name}"{contents}?\n\n{path}',
                action="Delete",
            ) and dialogs.confirm(
                self.frame,
                "This location has no Recycle Bin — delete permanently?\n\n"
                f"{path}\n\nThe {what} can't be restored.",
                action="Delete Permanently",
            )
        if not ok:
            return
        fn = fileops.move_to_trash if trash else fileops.delete_permanently
        watcher = self.frame.app.watcher

        def work() -> None:
            if is_dir:  # Windows: open watch handles inside would block it
                watcher.release_folder(path)
            fn(path)

        def done(_: object) -> None:
            self._deleted(path, is_dir)
            where = "moved to the Recycle Bin" if trash else "deleted permanently"
            self._status(f"{path.name} {where}")

        def failed(exc: BaseException) -> None:
            if self.frame:
                self.frame.show_error(f"Cannot delete {path.name}: {fileops.describe_error(exc)}")
            for tree in self._sidebars():  # a folder may be half gone
                tree.reload_folder(path.parent)

        self._run(work, on_done=done, on_error=failed)

    def _deleted(self, path: Path, is_dir: bool) -> None:
        for tree in self._sidebars():
            tree.remove_path(path)
        for w in self._windows():
            w.debug.files_deleted(path)
        for w in self._windows():
            w.lazy.drop_under(path)  # restored tabs not shown yet: nothing to keep
        for idx in self.frame.app.indexes.values():
            fi = idx.index
            if not is_dir:
                fi.remove([path])
            elif fi.relpath(path) not in (None, ""):
                fi.remove_prefix(path)
        affected = self.views_under(path)
        dirty: list[tuple[MainFrame, EditorView]] = []
        for w, v in affected:
            if w.page_index(v) < 0:  # parked workspace: keep the tab, marked deleted
                v.buffer.deleted_on_disk = True
            elif v.dirty:
                dirty.append((w, v))
            else:
                w.close_view(v)
        if dirty:
            answer = dialogs.ask_deleted_dirty(
                self.frame, [v.buffer.display_name for _, v in dirty]
            )
            for w, v in dirty:
                if not v:
                    continue
                if answer == "close":
                    v.SetSavePoint()
                    w.close_view(v)
                    continue
                v.buffer.deleted_on_disk = True
                w._update_tab(v)
                if answer == "save_as":
                    w.save_view(v, save_as=True)
        self._git_refresh(path)

    # -- find in folder ---------------------------------------------------------------------
    def find_in_folder(self, folder: Path) -> None:
        self.frame.run_command("find.in_files", {"where": str(folder)})
