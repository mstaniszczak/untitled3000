"""Breakpoint editing and sync to the manager (gutter clicks, dialogs, filters)."""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import wx

from untitled3000.core.textpos import Pos
from untitled3000.ui.debug import dialogs

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView

from untitled3000.ui.debug.host import (
    SEND_DELAY,
    BridgeHost,
)

log = logging.getLogger(__name__)


class BreakpointsMixin(BridgeHost):
    """Breakpoints of the debugger bridge."""

    # == breakpoints =========================================================================
    def _send(self, path: str, *, now: bool = False) -> None:
        """Give the manager the breakpoints of ``path`` (debounced unless ``now``)."""
        if self._manager is None:
            return  # created later with set_all_breakpoints
        self._unsent[path] = self.store
        if now:
            self._flush_send()
        elif self._send_timer is None:
            self._send_timer = self.app.dispatcher.call_later(SEND_DELAY, self._flush_send)

    def _flush_send(self) -> None:
        if self._send_timer is not None:
            self._send_timer.cancel()
            self._send_timer = None
        m = self._manager
        if m is None or self.closed:
            return
        for path, store in sorted(self._unsent.items()):
            m.set_breakpoints(path, store.for_path(path))
        self._unsent.clear()

    def _bp_changed(self, path: str) -> None:
        self.repaint_path(path)
        self._send(path, now=True)
        self.panes.breakpoints_changed()

    def _view_line(self, view: EditorView, line: int | None) -> tuple[str, int] | None:
        path = view.buffer.path
        if path is None:
            self.frame.set_status_message("Save the file first: breakpoints belong to files")
            return None
        if line is None:
            line = view.LineFromPosition(view.GetCurrentPos())
        return str(path), line

    def toggle_breakpoint(self, view: EditorView, line: int | None = None) -> None:
        where = self._view_line(view, line)
        if where is None:
            return
        path, line = where
        self.store.toggle(path, line)
        self._bp_changed(path)

    def edit_breakpoint(
        self, view: EditorView, line: int | None = None, *, focus: dialogs.Field = "condition"
    ) -> None:
        """Condition / hit count / log message of the breakpoint at ``line`` (added if none)."""
        where = self._view_line(view, line)
        if where is None:
            return
        path, line = where
        bp = self.store.at(path, line)
        self.edit_breakpoint_by_id(bp.id if bp else None, path=path, line=line, focus=focus)

    def edit_breakpoint_by_id(
        self,
        bp_id: int | None,
        *,
        path: str | None = None,
        line: int | None = None,
        focus: dialogs.Field = "condition",
    ) -> None:
        bp = self.store.get(bp_id) if bp_id is not None else None
        if bp is not None:
            path, line = bp.path, bp.line
        if path is None or line is None:
            return
        current = dialogs.BreakpointEdit(
            bp.condition if bp else "", bp.hit_condition if bp else "", bp.log_message if bp else ""
        )
        answer = dialogs.edit_breakpoint(
            self.frame, f"{Path(path).name}:{line + 1}", current, focus=focus
        )
        if answer is None:
            return
        fields = dataclasses.asdict(answer)
        if bp is None:
            self.store.add(path, line, **fields)
        else:
            self.store.update(bp.id, **fields)
        self._bp_changed(path)

    def set_enabled(self, bp_id: int, enabled: bool) -> None:
        bp = self.store.get(bp_id)
        if bp is not None and bp.enabled != enabled:
            self.store.set_enabled(bp_id, enabled)
            self._bp_changed(bp.path)

    def toggle_enabled_at(self, view: EditorView) -> None:
        where = self._view_line(view, None)
        if where is None:
            return
        bp = self.store.at(*where)
        if bp is None:
            self.frame.set_status_message("No breakpoint on this line")
            return
        self.set_enabled(bp.id, not bp.enabled)

    def go_to_breakpoint(self, bp_id: int) -> None:
        bp = self.store.get(bp_id)
        if bp is not None:
            self.frame.open_at(bp.path, Pos(bp.display_line, 0))

    def remove_breakpoint(self, bp_id: int) -> None:
        bp = self.store.remove(bp_id)
        if bp is not None:
            self._bp_changed(bp.path)

    def remove_all_breakpoints(self) -> None:
        paths = self.store.paths()
        if not paths:
            return
        self.store.clear()
        for p in paths:
            self._bp_changed(p)

    def set_all_enabled(self, enabled: bool) -> None:
        paths = self.store.paths()
        self.store.set_all_enabled(enabled)
        for p in paths:
            self._bp_changed(p)

    def set_exception_filter(self, filter_id: str, enabled: bool) -> None:
        self.store.exception_filters[filter_id] = enabled
        self.store.revision += 1
        if self._manager is not None:
            st = self.store
            self._manager.set_exception_filters(st.exception_filters, st.exception_conditions)

    def set_exception_condition(self, filter_id: str, condition: str) -> None:
        st = self.store
        if condition:
            st.exception_conditions[filter_id] = condition
        else:
            st.exception_conditions.pop(filter_id, None)
        st.revision += 1
        if self._manager is not None:
            self._manager.set_exception_filters(st.exception_filters, st.exception_conditions)

    def exception_filter_rows(self) -> list[tuple[str, str, bool, bool, str]]:
        """``(filter id, label, enabled, supports condition, condition)`` for the pane:
        the session's filters, else those seen last time."""
        st = self.store
        rows: list[tuple[str, str, bool, bool, str]] = []
        if self.exc_filters:
            for f in self.exc_filters:
                on = st.exception_filters.get(f.filter, f.default)
                cond = st.exception_conditions.get(f.filter, "")
                rows.append((f.filter, f.label, on, f.supports_condition, cond))
        else:
            for fid, label, default in self.state.filters:
                on = st.exception_filters.get(fid, default)
                rows.append((fid, label, on, False, st.exception_conditions.get(fid, "")))
        return rows

    def _margin_menu(self, view: EditorView, line: int) -> None:
        if not view or view.buffer.path is None:
            return
        path = str(view.buffer.path)
        bp = self.store.at(path, line)
        menu = wx.Menu()

        def add(label: str, fn: Callable[[], None]) -> None:
            item = menu.Append(wx.ID_ANY, label)
            menu.Bind(wx.EVT_MENU, lambda e: fn(), item)

        if bp is None:
            add("Add Breakpoint", lambda: self.toggle_breakpoint(view, line))
            add("Add Conditional Breakpoint…", lambda: self.edit_breakpoint(view, line))
            add("Add Logpoint…", lambda: self.edit_breakpoint(view, line, focus="log_message"))
        else:
            add("Edit Breakpoint…", lambda: self.edit_breakpoint_by_id(bp.id))
            add(
                "Disable Breakpoint" if bp.enabled else "Enable Breakpoint",
                lambda: self.set_enabled(bp.id, not bp.enabled),
            )
            add("Remove Breakpoint", lambda: self.remove_breakpoint(bp.id))
        if self.stopped:
            menu.AppendSeparator()
            add("Run to Line", lambda: self.run_to_line(view, line))
        view.PopupMenu(menu)
        menu.Destroy()
