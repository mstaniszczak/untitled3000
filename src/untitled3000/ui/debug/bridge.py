"""Per-window debugger bridge: editor views + debug panes ↔ the window's ``DebugManager``.

* **State per project** (:class:`~.model.ProjectDebug`: ``BreakpointStore``, ``WatchList``,
  last configuration, panes the user closed): kept in the project session's ``misc``
  (``capture`` / ``restore_state``), swapped on project switch (``project_changed``). A
  session stays with the project it was started in (``_spd`` / ``_sroot``): switching the
  shown project while it runs changes neither its breakpoints nor its root; the manager
  follows the shown project once the session has ended.
* **Breakpoints in the gutter** (``ui/debug/gutter.py``): the breakpoint margin left of the
  line numbers; click toggles, right click offers conditional / logpoint / enable / remove.
  Breakpoints follow edits (``BreakpointStore.shift`` from Scintilla's modification events)
  and are re-sent to a running session (debounced).
* **The manager** is created on first use (never at startup), configured with the project
  root + interpreter before every start, shut down with the window. Events arrive on the
  loop thread and are posted to the GUI thread (``_on_event``).
* **Stops**: the top frame's file opens at the line (arrow + line background), the panes
  refresh (call stack, variables, watches); continue clears the marks; the end of a session
  prints the exit code and resets the breakpoints' verified state.
* **Hover** while stopped: ``evaluate(context="hover")`` of the name under the mouse in a
  call tip; with a language server the debugger value comes first, the server's text below.
* **Plugins** (API 1.3.0, ``ui/plugins/debug.py``): :meth:`DebugBridge.start_config` starts
  a plugin's configuration like a picked one (no picker, no input prompts); every manager
  event is handed to ``listeners`` after the bridge handled it (``None`` when the window
  closes), so plugins can follow any session.

Never blocks the GUI thread: every manager call is a future handled via ``dispatcher.post``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import wx.aui as aui

from untitled3000.ui.debug.breakpoint_ops import BreakpointsMixin
from untitled3000.ui.debug.control import ControlMixin
from untitled3000.ui.debug.events import EventsMixin
from untitled3000.ui.debug.frames import FramesMixin
from untitled3000.ui.debug.host import CLOSE_WAIT, STATUS_FIELD, BridgeHost
from untitled3000.ui.debug.hover import HoverMixin
from untitled3000.ui.debug.inspection import InspectionMixin
from untitled3000.ui.debug.launch import LaunchMixin
from untitled3000.ui.debug.model import (
    PANES,
    status_text,
)
from untitled3000.ui.debug.views import ViewHook, ViewsMixin
from untitled3000.ui.debug.views import _shift_line as _shift_line
from untitled3000.ui.deferred import post_alive

if TYPE_CHECKING:
    from untitled3000.ui.main_frame import MainFrame


log = logging.getLogger(__name__)


class DebugBridge(
    ViewsMixin,
    BreakpointsMixin,
    LaunchMixin,
    ControlMixin,
    EventsMixin,
    FramesMixin,
    InspectionMixin,
    HoverMixin,
    BridgeHost,
):
    def __init__(self, frame: MainFrame) -> None:
        super().__init__(frame)
        from untitled3000.ui.debug.panes import DebugPanes

        self.panes = DebugPanes(frame, self)
        frame.Bind(aui.EVT_AUI_PANE_CLOSE, self._on_pane_close)
        from untitled3000.ui.extensions import StatusField

        # session state; takes no room without a session (click → Call Stack)
        frame.ext.add_status_field(
            StatusField(
                STATUS_FIELD,
                260,
                order=20,
                collapse_when_empty=True,
                on_click=lambda _pos: post_alive(
                    self.app.dispatcher, frame, self.panes.show, "debug_stack", True
                ),
            )
        )

    # == status / lifetime ===================================================================
    def _update_status(self) -> None:
        if self.closed or not self.frame:
            return
        if self.sstate is None:
            text = ""
        else:
            text = status_text(self.sname, self.sstate, self.stop_reason, self.exit_code)
        self.frame.ext.status.set(STATUS_FIELD, text)
        self.panes.stack_changed()

    def _hide_panes(self, *, keep_console: bool) -> None:
        """Session over: the debug panes go away (found in a click test). AUI keeps each
        hidden pane's place, size and floating position, and ``_open_panes`` shows them there
        again at the next session. A failing run keeps the console up to show why."""
        if not self.setting("hide_panes_on_end", True):
            return
        pm = self.frame.panes
        changed = False
        for name in PANES:
            if keep_console and name == "debug_console":
                continue
            p = pm.pane(name)
            if p.IsOk() and p.IsShown():
                p.Show(False)
                changed = True
        if changed:
            pm.update()
            self.frame.after_layout_change()

    def after_layout_change(self) -> None:
        self.panes.after_layout_change()

    def apply_theme(self) -> None:
        self.panes.apply_theme(self.app.theme)
        for v in self.frame.views():
            hook: ViewHook | None = v.debug_doc
            if hook is not None:
                hook.icon_size = 0
                self.repaint(v)

    def close(self) -> None:
        """The window closes: end the session (waits up to ``CLOSE_WAIT`` s for the debuggee)."""
        self._tell_listeners(None)
        self.listeners = []
        self.closed = True
        for t in (self._send_timer, self._stale_timer):
            if t is not None:
                t.cancel()
        m, self._manager = self._manager, None
        if m is None:
            return
        live = bool(m.sessions())
        fut = m.shutdown()
        if live:
            try:
                fut.result(timeout=CLOSE_WAIT)
            except Exception:
                log.debug("debug manager shutdown", exc_info=True)


__all__ = ["DebugBridge"]
