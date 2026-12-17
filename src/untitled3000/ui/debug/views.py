"""Editor views: the breakpoint margin, markers, execution marks and edit tracking."""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import wx.stc as stc

from untitled3000.core.document import live_view
from untitled3000.core.paths import path_key
from untitled3000.ui.debug import gutter
from untitled3000.ui.debug.model import (
    ProjectDebug,
)
from untitled3000.ui.deferred import post_alive
from untitled3000.ui.editor.styling import MARGIN_DEBUG

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView

from untitled3000.ui.debug.host import (
    DEBUG_SYNTAXES,
    BridgeHost,
)

log = logging.getLogger(__name__)


@dataclasses.dataclass
class ViewHook:
    """Debugger state of one editor view (``EditorView.debug_doc``)."""

    on_modified: Callable[[stc.StyledTextEvent], None]
    on_margin: Callable[[stc.StyledTextEvent], None]
    on_margin_menu: Callable[[stc.StyledTextEvent], None]
    on_zoom: Callable[[stc.StyledTextEvent], None]
    on_dwell_start: Callable[[stc.StyledTextEvent], None]
    on_dwell_end: Callable[[stc.StyledTextEvent], None]
    icon_size: int = 0  # size the markers were defined for (0: not yet)
    dwell_set: bool = False  # the view holds the "debug" mouse dwell (View.acquire_dwell)


def _shift_line(mark: int, line: int, added: int, col: int) -> int:
    """Where an execution mark goes after an edit (like ``BreakpointStore.shift``)."""
    if added > 0:
        return mark + added if mark > line or (mark == line and col == 0) else mark
    last = line - added
    if mark > last:
        return mark + added
    return line if mark > line else mark


class ViewsMixin(BridgeHost):
    """Views of the debugger bridge (see ``bridge.py``)."""

    # == views ===============================================================================
    def attach(self, view: EditorView) -> None:
        """Track ``view`` (after its text is loaded / restored): margin, markers, edits."""
        if view.debug_doc is not None:
            self.repaint(view)
            return

        def on_modified(evt: stc.StyledTextEvent, v: EditorView = view) -> None:
            evt.Skip()
            if evt.GetLinesAdded():
                self._on_lines_changed(v, evt)

        def on_margin(evt: stc.StyledTextEvent, v: EditorView = view) -> None:
            if evt.GetMargin() != MARGIN_DEBUG:
                evt.Skip()
                return
            self.toggle_breakpoint(v, v.LineFromPosition(evt.GetPosition()))

        def on_margin_menu(evt: stc.StyledTextEvent, v: EditorView = view) -> None:
            if evt.GetMargin() != MARGIN_DEBUG:
                evt.Skip()
                return
            line = v.LineFromPosition(evt.GetPosition())
            post_alive(self.app.dispatcher, v, self._margin_menu, v, line)

        def on_zoom(evt: stc.StyledTextEvent, v: EditorView = view) -> None:
            evt.Skip()
            post_alive(self.app.dispatcher, v, self.repaint, v)

        def on_dwell_start(evt: stc.StyledTextEvent, v: EditorView = view) -> None:
            evt.Skip()
            self._hover_start(v, evt.GetPosition())

        def on_dwell_end(evt: stc.StyledTextEvent, v: EditorView = view) -> None:
            evt.Skip()
            self._hover_end(v)

        hook = ViewHook(
            on_modified, on_margin, on_margin_menu, on_zoom, on_dwell_start, on_dwell_end
        )
        view.debug_doc = hook
        view.Bind(stc.EVT_STC_MODIFIED, on_modified)
        view.Bind(stc.EVT_STC_MARGINCLICK, on_margin)
        view.Bind(stc.EVT_STC_MARGIN_RIGHT_CLICK, on_margin_menu)
        view.Bind(stc.EVT_STC_ZOOM, on_zoom)
        view.Bind(stc.EVT_STC_DWELLSTART, on_dwell_start)
        view.Bind(stc.EVT_STC_DWELLEND, on_dwell_end)
        self.repaint(view)
        if self.stopped:
            self._ensure_dwell(view)

    def view_moved(self, old: EditorView, new: EditorView) -> None:
        """``old``'s tab moved to another window as ``new``, a view of the same document
        (``ui/editor/move.py``). The debugger's state of a view is only its handlers, its
        mouse dwell and its marker icons (breakpoints live in the store, by path): the old
        view lets go of them, the new one gets its own and repaints the markers."""
        self.detach(old)  # handlers and dwell only: the markers are document data
        self.attach(new)

    def detach(self, view: EditorView) -> None:
        hook: ViewHook | None = getattr(view, "debug_doc", None)
        if hook is None:
            return
        view.debug_doc = None
        if not view:
            return
        view.release_dwell("debug")
        view.Unbind(stc.EVT_STC_MODIFIED, handler=hook.on_modified)
        view.Unbind(stc.EVT_STC_MARGINCLICK, handler=hook.on_margin)
        view.Unbind(stc.EVT_STC_MARGIN_RIGHT_CLICK, handler=hook.on_margin_menu)
        view.Unbind(stc.EVT_STC_ZOOM, handler=hook.on_zoom)
        view.Unbind(stc.EVT_STC_DWELLSTART, handler=hook.on_dwell_start)
        view.Unbind(stc.EVT_STC_DWELLEND, handler=hook.on_dwell_end)
        if self._hover is not None and self._hover[0] is view:
            self._hover = None

    def reconfigured(self, view: EditorView) -> None:
        """Settings / theme / syntax re-applied: redefine the icons, show / hide the margin."""
        hook: ViewHook | None = view.debug_doc
        if hook is not None:
            hook.icon_size = 0  # theme may have changed
            self.repaint(view)

    def saved(self, view: EditorView, old_path: Path | None) -> None:
        """Save As / first save: breakpoints move with the file."""
        new = view.buffer.path
        renamed = old_path is not None and new is not None and path_key(old_path) != path_key(new)
        if renamed and self.store.rename_path(str(old_path), str(new)):
            self._send(str(old_path), now=True)
            self._send(str(new), now=True)
            self.panes.breakpoints_changed()
        self.repaint(view)

    def files_renamed(self, old: Path, new: Path) -> None:
        """A file or folder was renamed in the file tree: breakpoints of every file below it
        move along — also files without an open tab and projects in the background."""
        for st in self._parsed_states():
            moved = st.store.rename_under(str(old), str(new))
            if moved and st is self.state:
                for a, b in moved:
                    self._send(a, now=True)
                    self._send(b, now=True)
                self.panes.breakpoints_changed()

    def files_deleted(self, path: Path) -> None:
        """A file or folder was deleted in the file tree: its breakpoints go too."""
        for st in self._parsed_states():
            gone = st.store.remove_under(str(path))
            if gone and st is self.state:
                for p in gone:
                    self._send(p, now=True)
                self.panes.breakpoints_changed()

    def _parsed_states(self) -> list[ProjectDebug]:
        """Every project's state, parsing the ones still raw (rename / delete must reach
        projects in the background too)."""
        for key in list(self._raw):
            raw = self._raw.pop(key)
            if key not in self._projects:
                self._projects[key] = ProjectDebug.from_json(raw)
        return list(self._projects.values())

    def _views_of(self, path: str) -> list[EditorView]:
        key = path_key(path)
        return [v for v in self.frame.views() if v.buffer.path and path_key(v.buffer.path) == key]

    def _mark_line(self, mark: tuple[str, int] | None, path: Path | None) -> int | None:
        if mark is None or path is None or path_key(mark[0]) != path_key(path):
            return None
        return mark[1]

    def margin_wanted(self, view: EditorView, has_marks: bool) -> bool:
        if not self.setting("breakpoint_margin", True) or view.buffer.path is None:
            return False
        if has_marks or view.buffer.syntax in DEBUG_SYNTAXES:
            return True
        from untitled3000.core.launch import pack_debuggers_for  # language packs (1.8.0)

        return bool(pack_debuggers_for(view.buffer.syntax))

    def repaint(self, view: EditorView) -> None:
        """Markers + margin of ``view`` from the store and the execution marks."""
        hook: ViewHook | None = view.debug_doc
        if hook is None or not view:
            return
        path = view.buffer.path
        exec_line = self._mark_line(self.exec_mark, path)
        frame_line = self._mark_line(self.frame_mark, path)
        if (
            hook.icon_size == 0
            and exec_line is None
            and frame_line is None
            and not self.margin_wanted(view, False)
            and not self._may_have_breakpoints()
        ):
            return  # nothing to show, never defined: keep it free (e.g. a Markdown file)
        bps = self.store.for_path(str(path)) if path is not None else []
        marks = bool(bps) or exec_line is not None or frame_line is not None
        show = self.margin_wanted(view, marks)
        if not show and not marks and hook.icon_size == 0:
            return
        size = gutter.icon_size(view)
        if hook.icon_size != size:
            gutter.define(view, self.app.theme)
            hook.icon_size = size
        gutter.show_margin(view, show)
        gutter.paint(
            view,
            bps,
            session_alive=self.alive and self.sstate != "initializing",
            exec_line=exec_line,
            frame_line=frame_line,
        )

    def repaint_path(self, path: str) -> None:
        for v in self._views_of(path):
            self.repaint(v)

    def repaint_all(self) -> None:
        for v in self.frame.views():
            self.repaint(v)

    def _on_lines_changed(self, view: EditorView, evt: stc.StyledTextEvent) -> None:
        path = view.buffer.path
        if path is None:
            return
        mt = evt.GetModificationType()
        length = view.GetLength()
        if (mt & stc.STC_MOD_INSERTTEXT and evt.GetLength() == length) or (
            mt & stc.STC_MOD_DELETETEXT and length == 0
        ):
            return  # the whole text was replaced (load / reload / restore): keep the lines
        added = evt.GetLinesAdded()
        pos = evt.GetPosition()
        line = view.LineFromPosition(pos)
        col = pos - view.PositionFromLine(line)
        moved = self.store.shift(str(path), line, added, column=col)
        for attr in ("exec_mark", "frame_mark"):
            mark = getattr(self, attr)
            if mark is not None and path_key(mark[0]) == path_key(path):
                setattr(self, attr, (mark[0], _shift_line(mark[1], line, added, col)))
        if moved:
            self._send(str(path))
            self.panes.breakpoints_changed()
        if moved or self.exec_mark or self.frame_mark:
            key = ("debug-repaint", id(getattr(view, "owner", view)))
            # a tab moved meanwhile (ui/editor/move.py): its new view, never the retired one
            self.app.dispatcher.post_latest(key, lambda: self.repaint(live_view(view) or view))
