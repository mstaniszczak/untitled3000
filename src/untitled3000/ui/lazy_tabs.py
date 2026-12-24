"""Lazy restored tabs: a restored session shows every tab at once, but only the active one
gets an editor; the others are light :class:`TabPlaceholder` pages (title, path, the saved
``ViewState``) that become a real ``EditorPage`` the first time they are shown.

Why: building an ``EditorPage`` (Scintilla, splitter, styles) costs 50-80 ms on the GUI
thread; restoring 15 tabs that way kept a big project's window busy for 1-2 s and painted
it in pieces (measured on a big project).

Rules (docs/dev/sessions.md):

* **Enumeration.** ``frame.pages()`` / ``frame.views()`` list materialised tabs only — a
  placeholder has no editor, no LSP / git / debug state and is never dirty for the close
  commands (a hot-exit buffer is realised first, see below). Code that must see *every*
  tab (session capture, Goto Anything's open files, file renames / deletes, tab closing)
  asks this module too (:meth:`LazyTabs.placeholders`, :func:`is_placeholder`).
* **Materialisation** happens when the placeholder is shown — selected in any tab group
  (``frame._on_page_changed`` → :meth:`LazyTabs.page_changed`, a restored split shows one
  tab per group) — or opened (``frame.open_file`` of its path → :meth:`LazyTabs.open`):
  the file is read off the GUI thread, the real page is inserted at the placeholder's
  position (same tab group, still the one shown there), the saved carets / scroll / folds
  are applied, then LSP / git / debug / forge attach as for any opened file.
* **Hot-exit buffers** (unsaved text) keep their text in the placeholder (no disk read
  needed) and are realised eagerly, one per dispatcher turn, right after the active tab;
  anything that asks about unsaved changes first calls :meth:`LazyTabs.realize_dirty`, so
  such text is never closed or skipped silently. Session capture writes a placeholder's
  state (and text) back unchanged, under a buffer id that is unique in this process.
* **Every editor area.** Placeholders live in the main window's tabs and in floating
  windows' (``ui/editor_area.py``); each is built in the area that holds it. "Shown" means
  the current tab of a group in any area; the keyboard focus goes to it only when its area
  is the active one.
* **Preview-only tabs** (``ViewState.preview_only``, Plugin API 1.3.0) are realised
  without reading the file (a stat only), whether or not their provider is there yet.
* **A file that vanished** drops its placeholder: a background existence check after the
  restore, or the failed read on activation (an unreachable location keeps the tab).
"""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.core import startup_trace as trace
from untitled3000.core.async_bridge import run_async
from untitled3000.core.paths import path_key
from untitled3000.core.session import ViewState
from untitled3000.core.textfile import BinaryFileError, LoadedText, TextFormat
from untitled3000.core.undo_journal import JournalSnapshot

if TYPE_CHECKING:
    from untitled3000.core.buffer import Buffer
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.tabs import EditorTabs

log = logging.getLogger(__name__)

DIRTY_MARK = " " + chr(0x25CF)  # same as the frame's tab title marker
Build = Callable[[int, bool], "EditorView"]  # (insert at, select) → the new view


class TabPlaceholder(wx.Panel):
    """A restored tab whose editor is not built yet. Deliberately has no ``view``."""

    def __init__(
        self,
        parent: wx.Window,
        state: ViewState,
        *,
        text: tuple[str, TextFormat] | None = None,
        history: JournalSnapshot | None = None,
        buffer: Buffer | None = None,
    ) -> None:
        super().__init__(parent, style=wx.BORDER_NONE)
        self.state = state
        self.text = text  # hot-exit text; None → the file is read from disk
        self.history = history
        self.buffer = buffer  # pre-made for hot-exit text (its id names the saved buffer)
        self.loading = False
        self.focus = False
        self.waiters: list[Callable[[EditorView], None]] = []  # after a successful build
        self.error_waiters: list[Callable[[BaseException], None]] = []  # after a failed one
        self.settled: list[Callable[[], None]] = []  # after the attempt, whatever happened

    @property
    def path(self) -> Path | None:
        return self.state.path

    @property
    def dirty(self) -> bool:
        """Holds unsaved text (a hot-exit buffer) — realise it before closing / saving. An
        empty untitled tab kept only for its plugin state is not dirty."""
        return self.text is not None and (self.state.dirty or bool(self.text[0]))

    @property
    def title(self) -> str:
        name = self.state.display_name or (self.path.name if self.path else "untitled")
        return name + (DIRTY_MARK if self.dirty else "")

    @property
    def tooltip(self) -> str:
        return str(self.path) if self.path is not None else self.title


def is_placeholder(page: object) -> bool:
    return isinstance(page, TabPlaceholder)


def _disk_states(paths: list[Path]) -> list[str]:
    """``ok`` / ``gone`` / ``unknown`` (location unreachable) per path (worker thread)."""
    out = []
    for p in paths:
        if os.path.exists(p):
            out.append("ok")
        else:
            out.append("gone" if os.path.exists(p.anchor) else "unknown")
    return out


class LazyTabs:
    """The frame's placeholders (``frame.lazy``)."""

    def __init__(self, frame: MainFrame) -> None:
        self.frame = frame

    # -- enumeration ----------------------------------------------------------------------
    def _shown_notebooks(self) -> list[EditorTabs]:
        """The tabs of every editor area of the shown workspace (main window first)."""
        return [area.notebook for area in self.frame.areas.all()]

    def placeholders(self, nb: Any = None) -> list[TabPlaceholder]:
        """Placeholders of ``nb`` (default: every area of the shown workspace), in display
        order."""
        out = []
        for book in [nb] if nb is not None else self._shown_notebooks():
            for i in range(book.GetPageCount()):
                page = book.GetPage(i)
                if isinstance(page, TabPlaceholder):
                    out.append(page)
        return out

    def notebook_of(self, ph: TabPlaceholder) -> EditorTabs | None:
        """The shown area's tabs holding ``ph`` (None: closed, or its workspace is parked)."""
        if not ph:
            return None
        return next((nb for nb in self._shown_notebooks() if nb.GetPageIndex(ph) >= 0), None)

    def all_placeholders(self) -> list[TabPlaceholder]:
        """Of the shown and the parked (warm) workspaces."""
        out = self.placeholders()
        for nb in self.frame.workspace_notebooks():
            out.extend(self.placeholders(nb))
        return out

    def find(self, path: Path) -> TabPlaceholder | None:
        key = path_key(path)
        for ph in self.placeholders():
            if ph.path is not None and path_key(ph.path) == key:
                return ph
        return None

    def paths(self) -> list[Path]:
        return [ph.path for ph in self.placeholders() if ph.path is not None]

    # -- building -------------------------------------------------------------------------
    def add(
        self,
        state: ViewState,
        *,
        text: tuple[str, TextFormat] | None = None,
        history: JournalSnapshot | None = None,
        group: int | None = None,
        notebook: EditorTabs | None = None,
    ) -> TabPlaceholder:
        """Append a placeholder tab (not selected) for a restored ``state`` to ``notebook``
        (default: the main window's tabs), tab group ``group`` (default: the active one)."""
        frame = self.frame
        buffer = None
        if text is not None:
            from untitled3000.ui.workspace import restored_buffer

            buffer = restored_buffer(
                state, text[1], frame.app.settings.get("files.associations") or {}, text[0]
            )
            # the buffer's own id from now on (session capture writes buffers by id)
            unsaved = state.dirty or bool(text[0])
            state = dataclasses.replace(state, buffer_id=buffer.session_id, dirty=unsaved)
        nb = notebook if notebook is not None else frame.notebook
        ph = TabPlaceholder(nb, state, text=text, history=history, buffer=buffer)
        bg = frame.app.theme.color("background")
        if bg:
            from untitled3000.ui.editor.styling import colour

            ph.SetBackgroundColour(colour(bg))
        nb.AddPage(ph, ph.title, select=False, group=group)
        idx = nb.GetPageIndex(ph)
        nb.SetPageToolTip(idx, ph.tooltip)
        return ph

    # -- materialisation ------------------------------------------------------------------
    def page_changed(self) -> None:
        """The selection moved: a shown placeholder (the current tab of an area, or the tab
        shown in another group) starts loading; the active area's current tab gets the
        keyboard focus."""
        active = self.frame.areas.active
        for area in self.frame.areas.all():
            nb = area.notebook
            current = nb.GetCurrentPage()
            if isinstance(current, TabPlaceholder):
                self.materialise(current, focus=area is active)
            for page in nb.visible_pages():
                if isinstance(page, TabPlaceholder) and page is not current:
                    self.materialise(page)

    def open(
        self,
        ph: TabPlaceholder,
        *,
        focus: bool,
        select: bool,
        then: Callable[[EditorView], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
    ) -> None:
        """``frame.open_file`` of a placeholder's path: show it (if asked) and load it."""
        if then is not None:
            ph.waiters.append(then)
        if on_error is not None:
            ph.error_waiters.append(on_error)
        frame = self.frame
        area = frame.areas.of_page(ph)
        if area is not None and (select or focus):
            nb = area.notebook
            if focus and area is not frame.areas.active:
                if area.floating and not area.host.IsActive():
                    area.host.Raise()  # as focus_view does for a built tab
                frame.focus_area(area)
            idx = nb.GetPageIndex(ph)
            if idx >= 0 and nb.GetSelection() != idx:
                nb.SetSelection(idx)  # → page_changed → materialise
        self.materialise(ph, focus=focus)

    def realize(self, ph: TabPlaceholder, then: Callable[[EditorView], None]) -> None:
        """Build ``ph``'s editor (at once for hot-exit text, else after reading its file) and
        call ``then`` with it; never called when the build fails (e.g. the file is gone)."""
        ph.waiters.append(then)
        self.materialise(ph)

    def materialise(self, ph: TabPlaceholder, *, focus: bool = False) -> None:
        """Build the real tab (async read for files; at once for hot-exit text)."""
        ph.focus = ph.focus or focus
        if ph.loading or not ph:
            return
        if ph.text is not None:
            self._realize_text(ph)
            return
        path = ph.path
        if path is None:  # pragma: no cover - placeholders without text always have a path
            self._drop(ph)
            return
        ph.loading = True
        frame = self.frame
        only = ph.state.preview_only

        def done(loaded: LoadedText | None) -> None:
            ph.loading = False
            settled, ph.settled = ph.settled, []
            try:
                nb = self.notebook_of(ph) if frame else None
                if nb is None:
                    if not ph or not frame:  # closed: nobody will build it
                        self._fail_waiters(ph, RuntimeError("the tab or window was closed"))
                    return  # (else its workspace was parked meanwhile: loads when shown)
                if loaded is None:  # it became a folder
                    self._fail_waiters(
                        ph, IsADirectoryError(errno.EISDIR, "is a folder", str(path))
                    )
                    self._drop(ph, f"{path.name} is a folder now — tab closed")
                    return
                with trace.span("lazy_tab_build"):
                    frame._finish_open(
                        path,
                        loaded,
                        # only while it is still the current tab: a tab that was current
                        # for a moment (a focus change during a restore, a quick switch)
                        # must not take the focus back from the one shown now
                        focus=ph.focus
                        and nb.GetCurrentPage() is ph
                        and frame.areas.active.notebook is nb,
                        select=False,
                        then=self._then(ph),
                        place=lambda build: self._swap(ph, build),
                        preview_only=only,
                        into=nb,
                    )
            finally:
                _run_all(settled)

        def failed(exc: BaseException) -> None:
            ph.loading = False
            settled, ph.settled = ph.settled, []
            try:
                if not ph or not frame:
                    LazyTabs._fail_waiters(ph, RuntimeError("the tab or window was closed"))
                    return
                self._fail_waiters(ph, exc)
                if isinstance(exc, FileNotFoundError | NotADirectoryError):
                    self._drop(ph, f"{path.name} no longer exists — tab closed")
                elif isinstance(exc, BinaryFileError):
                    self._drop(ph, f"{path.name} looks like a binary file — tab closed")
                else:  # e.g. an unreachable share: keep the tab, try again when shown again
                    frame.show_error(f"Cannot open {path}: {exc}")
            finally:
                _run_all(settled)

        frame.read_file_async(path, done, failed, text=only is None)

    @staticmethod
    def _fail_waiters(ph: TabPlaceholder, exc: BaseException) -> None:
        """Tell the plugins' ``open_file`` waiters of ``ph`` that its file did not open."""
        waiters, ph.error_waiters = ph.error_waiters, []
        for fn in waiters:
            try:
                fn(exc)
            except Exception:
                log.exception("open error callback of a restored tab failed")

    def _then(self, ph: TabPlaceholder) -> Callable[[EditorView], None]:
        from untitled3000.ui.workspace import apply_view_state

        def arrived(view: EditorView) -> None:
            apply_view_state(view, ph.state)
            for fn in ph.waiters:
                try:
                    fn(view)
                except Exception:
                    log.exception("open callback of a restored tab failed")
            ph.waiters.clear()
            ph.error_waiters.clear()

        return arrived

    def _realize_text(self, ph: TabPlaceholder) -> EditorView | None:
        """A hot-exit placeholder → its editor, synchronously (the text is in memory)."""
        assert ph.text is not None
        text, fmt = ph.text
        frame = self.frame
        nb = self.notebook_of(ph)
        if nb is None:  # pragma: no cover - callers pass placeholders of a shown area
            return None
        with trace.span("lazy_tab_build"):
            view = frame.add_restored_view(
                ph.state,
                text,
                fmt,
                ph.history,
                place=lambda build: self._swap(ph, build),
                buffer=ph.buffer,
                into=nb,
            )
        then = self._then(ph)
        ph.text = None
        then(view)
        if ph.focus and view is frame.active_view():
            view.SetFocus()
        return view

    def realize_dirty(self) -> None:
        """Realise every hot-exit placeholder of the shown workspace (every area) now
        (before closing, saving all or asking about unsaved changes)."""
        for ph in self.placeholders():
            if ph.dirty:
                self._realize_text(ph)

    def realize_if_dirty(self, page: wx.Window) -> wx.Window:
        """``page``, or the real page that replaced a hot-exit placeholder."""
        if isinstance(page, TabPlaceholder) and page.dirty:
            view = self._realize_text(page)
            if view is not None and view.page is not None:
                return view.page
        return page

    def _swap(self, ph: TabPlaceholder, build: Build) -> EditorView:
        """Insert the real page where ``ph`` is (``InsertPage`` uses ``ph``'s group) and
        remove ``ph``; a placeholder shown in its group leaves the real page shown there."""
        nb = self.notebook_of(ph)
        assert nb is not None  # materialise / _realize_text found it just before
        idx = nb.GetPageIndex(ph)
        current = nb.GetSelection() == idx
        shown = ph in nb.visible_pages()
        view = build(idx, current)
        if ph.state.plugin_state:  # before the tab's BufferOpened: plugins find their state
            view.buffer.plugin_state = dict(ph.state.plugin_state)
        if shown and not current and view.page is not None:
            nb.select_in_group(view.page)
        idx = nb.GetPageIndex(ph)
        if idx >= 0:
            nb.RemovePage(idx)
        ph.Destroy()
        return view

    # -- closing / dropping ---------------------------------------------------------------
    def close(self, ph: TabPlaceholder) -> None:
        """Close a (clean) placeholder tab: nothing to save, remembered for Reopen."""
        frame = self.frame
        if ph.path is not None:
            frame.closed_paths.append(ph.path)
            del frame.closed_paths[:-50]
        nb = self.notebook_of(ph)
        if nb is not None:
            nb.DeletePage(nb.GetPageIndex(ph))
        frame._update_status()

    def _drop(self, ph: TabPlaceholder, message: str = "") -> None:
        if not ph:
            return
        for nb in (*self._shown_notebooks(), *self.frame.workspace_notebooks()):
            idx = nb.GetPageIndex(ph)
            if idx >= 0:
                nb.DeletePage(idx)
                break
        if message:
            self.frame.set_status_message(message, timeout=8)

    # -- restore --------------------------------------------------------------------------
    def after_restore(self) -> None:
        """Right after a restore (placeholders built, the right one selected): load the
        active area's current tab, then realise hot-exit buffers one per dispatcher turn,
        load the tabs shown in the other groups and windows, and drop the placeholders of
        files that are gone (checked off the GUI thread)."""
        active = self.frame.areas.active.notebook.GetCurrentPage()
        if isinstance(active, TabPlaceholder):
            if active.text is not None:  # built at once from its text
                self.materialise(active, focus=True)
            else:  # the rest once the active tab is built (or failed: then too)
                active.settled.append(self._continue_restore)
                self.materialise(active, focus=True)
                return
        self._continue_restore()

    def _continue_restore(self) -> None:
        app = self.frame.app
        for ph in self.placeholders():
            if ph.dirty:
                app.dispatcher.post(lambda p=ph: self._realize_later(p))
        for nb in self._shown_notebooks():  # the other groups of a split, other windows
            for page in nb.visible_pages():
                if isinstance(page, TabPlaceholder) and not page.dirty:
                    self.materialise(page)
        self.check_missing()

    def _realize_later(self, ph: TabPlaceholder) -> None:
        # one per dispatcher turn (time-sliced): the window stays responsive meanwhile
        if ph and ph.dirty and self.notebook_of(ph) is not None:
            self._realize_text(ph)

    def check_missing(self) -> None:
        """Drop placeholders whose file is gone (the stats run off the GUI thread)."""
        phs = [ph for ph in self.placeholders() if not ph.dirty and ph.path is not None]
        if not phs:
            return
        paths = [ph.path for ph in phs if ph.path is not None]

        async def work() -> list[str]:
            return await asyncio.get_running_loop().run_in_executor(None, _disk_states, paths)

        def done(states: list[str]) -> None:
            gone = [ph for ph, st in zip(phs, states, strict=True) if st == "gone" and ph]
            for ph in gone:
                if not ph.loading:
                    self._drop(ph)
            if gone:
                names = ", ".join(ph.title for ph in gone[:3]) + ("…" if len(gone) > 3 else "")
                self.frame.set_status_message(f"No longer on disk, tabs closed: {names}", 8)

        app = self.frame.app

        def failed(exc: BaseException) -> None:
            log.warning("checking for tabs of deleted files failed: %s", exc)

        run_async(app.runtime, app.dispatcher, work(), on_done=done, on_error=failed)

    # -- files renamed / deleted in the file tree -----------------------------------------
    def remap(self, old: Path, new: Path) -> None:
        from untitled3000.core import fileops

        for ph in self.all_placeholders():
            if ph.path is None:
                continue
            target = fileops.remap_path(ph.path, old, new)
            if target is not None:
                ph.state = dataclasses.replace(ph.state, path=target, display_name=target.name)
                self._retitle(ph)

    def drop_under(self, path: Path) -> None:
        """A file / folder was deleted: clean placeholders under it disappear."""
        from untitled3000.core import fileops

        for ph in self.all_placeholders():
            if ph.path is not None and not ph.dirty and fileops.is_inside(ph.path, path):
                self._drop(ph)

    def _retitle(self, ph: TabPlaceholder) -> None:
        for nb in (*self._shown_notebooks(), *self.frame.workspace_notebooks()):
            idx = nb.GetPageIndex(ph)
            if idx >= 0:
                nb.SetPageText(idx, ph.title)
                nb.SetPageToolTip(idx, ph.tooltip)


def _run_all(fns: list[Callable[[], None]]) -> None:
    for fn in fns:
        try:
            fn()
        except Exception:
            log.exception("restored tab callback failed")
