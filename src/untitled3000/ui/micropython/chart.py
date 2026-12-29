"""The Live chart pane (dockable AUI pane ``mpy_chart``): the numbers a MicroPython program
prints, drawn as it runs (docs/dev/micropython.md, "Live chart").

The data side is the wx-free :mod:`untitled3000.core.mpy_chart` (parser, capped buffer,
decimation, CSV); the page (``data/webview/chart/``) draws it. This module connects them:

* **Free while hidden.** The web view is created on first show. Only while the pane is shown
  the pane owns a :class:`~untitled3000.core.mpy_chart.ChartBuffer`, a tap on the bridge's
  output events (``DeviceBridge.output_taps``: the ``repl`` and ``stdout`` streams, the REPL
  itself is fed as before) and a 0.12 s timer. Hidden: no tap, no parsing, no buffer, no timer
  (the data is dropped; showing the pane starts an empty chart).
* **Batched.** The tap only parses (cheap, capped per call); drawing data goes to the page at
  most every :data:`TICK_S` and only when the buffer changed, already decimated to the plot's
  width, so a board printing kHz lines costs one small message per tick.
* The page tells its view (time window, plot width), pause, clear and export through
  ``u3k.post``; every message is validated by ``mpy_chart.parse_command``.
* **Export CSV** writes what is in the buffer (the page draws only a window of it).
"""

from __future__ import annotations

import asyncio
import collections
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.core import mpy_chart
from untitled3000.core import webview as rules
from untitled3000.core.async_bridge import Cancellable, run_async
from untitled3000.core.paths import package_data_dir

if TYPE_CHECKING:
    from untitled3000.core.theme import Theme
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.micropython.bridge import DeviceBridge

log = logging.getLogger(__name__)

PANE = "mpy_chart"
SETTING = "micropython.chart_max_points"
TICK_S = 0.12
SLOW_S = 0.03  # a drawing-data message that took longer lengthens the tick (x5, up to 2 s)
STREAMS = frozenset({"repl", "stdout"})  # not stderr: a traceback is never data
PENDING_CHARS = 2 * mpy_chart.MAX_FEED_CHARS  # unparsed text kept between two ticks


def _round(values: list[Any]) -> list[Any]:
    """7 significant digits keep the message small (None stays None)."""
    return [None if v is None else float(f"{v:.7g}") for v in values]


class ChartPane(wx.Panel):
    def __init__(self, parent: wx.Window, frame: MainFrame) -> None:
        super().__init__(parent)
        from untitled3000.ui.webview.page import WebPage

        self.frame = frame
        self.app = frame.app
        self.page = WebPage(
            self,
            root=package_data_dir() / "webview" / "chart",
            entry="index.html",
            label="mpy-chart",
            boot=self._boot,
            on_event=self._on_event,
            what="The Live chart",
            key_frame=lambda: frame if frame else None,
        )
        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(self.page, 1, wx.EXPAND)
        self.SetSizer(sizer)
        self.active = False  # shown: buffer, tap, timer
        self.buffer: mpy_chart.ChartBuffer | None = None
        self.paused = False
        self.window: tuple[str, float, int] = ("all", 0.0, 800)  # the page's view
        self.last_model: dict[str, Any] | None = None  # the data message last sent (tests)
        self.sent = 0  # data messages sent to the page (tests)
        self.parsed_chunks = 0  # chunks the tap handed to the parser (tests)
        self.exported: Path | None = None  # the last CSV written (tests)
        self._sent_version = -1
        self._pending: collections.deque[str] = collections.deque()  # text waiting for a tick
        self._pending_chars = 0
        self._frozen: int | None = None  # buffer.total when paused: the drawing stays as it was
        self._interval = TICK_S  # lengthened while the drawing data is slow to build
        self._timer: Cancellable | None = None
        self._theme = frame.ext.on_theme(self.apply_theme)

    @property
    def bridge(self) -> DeviceBridge:
        return self.frame.micropython

    # -- showing / hiding -------------------------------------------------------------------
    def layout_changed(self) -> None:
        """After every layout change (``ext.on_layout_change``): start when shown, stop when
        hidden."""
        if not self:
            return
        if self.frame.panes.is_shown(PANE):
            self.activate()
        elif self.active:
            self.deactivate()

    def activate(self) -> None:
        if self.active:
            return
        self.active = True
        self.paused = False
        self._frozen = None
        self._interval = TICK_S
        self._pending.clear()
        self._pending_chars = 0
        self.page.ensure_built()
        self.buffer = mpy_chart.ChartBuffer(self._max_points())
        self._sent_version = -1
        self.bridge.output_taps.append(self.on_output)
        self._arm()
        self._push(force=True)

    def deactivate(self) -> None:
        if not self.active:
            return
        self.active = False
        if self.on_output in self.bridge.output_taps:
            self.bridge.output_taps.remove(self.on_output)
        t, self._timer = self._timer, None
        if t is not None:
            t.cancel()
        self.buffer = None
        self.last_model = None
        self._pending.clear()
        self._pending_chars = 0

    def close(self) -> None:
        self.deactivate()
        self._theme.dispose()

    def _max_points(self) -> int:
        return mpy_chart.clamp_max_points(self.app.settings.get(SETTING, None))

    def settings_changed(self) -> None:
        if self.buffer is not None:
            self.buffer.set_max_points(self._max_points())

    def _arm(self) -> None:
        if self._timer is None and self.active:
            self._timer = self.app.dispatcher.call_later(self._interval, self._tick)

    def _tick(self) -> None:
        self._timer = None
        if not self.active or not self:
            return
        if not self.frame.panes.is_shown(PANE):  # closed with its own button
            self.deactivate()
            return
        self.settings_changed()
        self.flush()
        self._push()
        self._arm()

    # -- data -------------------------------------------------------------------------------
    def on_output(self, text: str, stream: str) -> None:
        """The tap: a chunk of the board's output (GUI thread, from the bridge's drain). Only
        queued here (bounded: the oldest text of a flood is dropped and counted); the next
        tick parses it."""
        if self.buffer is None or stream not in STREAMS:
            return
        self.parsed_chunks += 1
        self._pending.append(text)
        self._pending_chars += len(text)
        while self._pending_chars > PENDING_CHARS and len(self._pending) > 1:
            gone = len(self._pending.popleft())
            self._pending_chars -= gone
            self.buffer.dropped += gone  # characters, like feed() counts when it cuts a flood
        if self._pending_chars > PENDING_CHARS:  # one chunk over the whole budget
            self.buffer.dropped += self._pending_chars - PENDING_CHARS
            self._pending[0] = self._pending[0][-PENDING_CHARS:]
            self._pending_chars = PENDING_CHARS

    def flush(self) -> None:
        """Parse what the tap queued (a tick does it; export does it before it snapshots)."""
        buf = self.buffer
        if buf is None or not self._pending:
            return
        text = "".join(self._pending)
        self._pending.clear()
        self._pending_chars = 0
        try:
            buf.feed(text)  # cuts a flood to MAX_FEED_CHARS, counting what it drops
        except Exception:  # a parser bug must never break the REPL's output
            log.exception("live chart: parsing failed")

    def clear(self) -> None:
        if self.buffer is not None:
            self._pending.clear()
            self._pending_chars = 0
            self.buffer.clear()
            if self.paused:
                self._frozen = 0
            self._push(force=True)

    def set_paused(self, on: bool) -> None:
        self.flush()
        self.paused = on
        self._frozen = self.buffer.total if on and self.buffer is not None else None
        self._push(force=True)  # one last message: the model says whether it is paused

    def _model(self) -> dict[str, Any] | None:
        buf = self.buffer
        if buf is None:
            return None
        kind, value, width = self.window
        snap = buf.snapshot(kind, value, width, until_total=self._frozen)
        return {
            "type": "data",
            "names": snap["names"],
            "t": [round(t, 4) for t in snap["t"]],
            "lo": [_round(s) for s in snap["lo"]],
            "decimated": snap["decimated"],
            "hi": [_round(s) for s in snap["hi"]] if snap["decimated"] else [],  # else = lo
            "count": snap["count"],
            "buffered": len(buf),
            "total": snap["total"],
            "dropped": buf.dropped,
            "max_points": buf.max_points,
            "paused": self.paused,
        }

    def _push(self, *, force: bool = False) -> None:
        buf = self.buffer
        if buf is None or not self.page.built or (self.paused and not force):
            return
        if not force and buf.version == self._sent_version:
            return
        started = time.perf_counter()
        model = self._model()
        if model is None:
            return
        took = time.perf_counter() - started
        self._interval = TICK_S if took < SLOW_S else min(2.0, max(TICK_S, took * 5))
        self._sent_version = buf.version
        self.last_model = model
        try:
            text = rules.encode_json(model, max_bytes=rules.MAX_POST_BYTES, what="chart")
        except (TypeError, ValueError) as e:
            log.warning("live chart: data not sent: %s", e)
            return
        self.sent += 1
        self.page.send(text)

    # -- page ---------------------------------------------------------------------------------
    def _boot(self) -> dict[str, Any]:
        from untitled3000.ui.plugins.web import theme_payload

        return {"data": None, "state": None, "theme": theme_payload(self.app), "dialog": False}

    def apply_theme(self, _theme: Theme | None = None) -> None:
        if not self or not self.page.built:
            return
        from untitled3000.ui.plugins.web import theme_payload

        self.page.apply_theme(
            rules.encode_json(theme_payload(self.app), max_bytes=rules.MAX_POST_BYTES)
        )

    def _on_event(self, msg: rules.PageMessage) -> None:
        if msg.type == "ready":
            self._push(force=True)
        elif msg.type == "message":
            data = msg.data
            self.app.dispatcher.post(lambda: self.handle_command(data) if self else None)
        elif msg.type == "error":
            log.warning("live chart page: %s", msg.data)

    def handle_command(self, data: Any) -> None:
        """A validated message of the page (``view``, ``pause``, ``clear``, ``export``)."""
        cmd = mpy_chart.parse_command(data)
        if cmd is None:
            log.warning("live chart: message from the page refused: %r", data)
            return
        kind, value = cmd
        if kind == "view":
            if value != self.window:
                self.window = value
                self._push(force=True)
        elif kind == "pause":
            self.set_paused(bool(value))
        elif kind == "clear":
            self.clear()
        elif kind == "export":
            self.export_csv()

    # -- export -------------------------------------------------------------------------------
    def _ask_path(self) -> Path | None:
        """The native save dialog (tests replace this)."""
        from untitled3000.ui.micropython.dialogs import choose_csv_path

        return choose_csv_path(self.frame, "live-chart.csv", self.frame.project_root)

    def export_csv(self) -> bool:
        """Ask where, then write what is in the buffer as CSV (on a worker thread). False:
        nothing to export or cancelled."""
        self.flush()
        buf = self.buffer
        if buf is None or len(buf) == 0:
            self.frame.set_status_message("Live chart: nothing to export yet")
            return False
        path = self._ask_path()
        if path is None:
            return False
        names, rows = list(buf.names), buf.rows()  # a snapshot, taken on the GUI thread

        async def work() -> int:
            def write() -> int:
                text = mpy_chart.format_csv(names, rows)
                path.write_bytes(text.encode("utf-8"))
                return len(rows)

            return await asyncio.to_thread(write)

        def done(count: int) -> None:
            self.exported = path
            if self:
                self.frame.set_status_message(f"Live chart: {count} samples written to {path}")

        def failed(exc: BaseException) -> None:
            log.warning("live chart: export failed: %s", exc)
            if self:
                self.frame.set_status_message(f"Live chart: could not write {path}: {exc}")

        run_async(self.app.runtime, self.app.dispatcher, work(), on_done=done, on_error=failed)
        return True
