"""The editor's implementation of ``untitled3000.api`` (one :class:`PluginRuntime` per
active plugin; views and windows are thin wrappers made on demand).

Every call *into* plugin code (commands, event handlers, quick panel / open_file callbacks,
``run_async`` results) goes through :meth:`PluginRuntime.guard`: an exception is written
to the Plugins log and reported once in the status bar — it never reaches the editor.

Positions: the API speaks *character* offsets, Scintilla UTF-8 *byte* offsets; the
conversion uses ``PositionRelative`` / ``CountCharacters`` (linear in the offset — fine
for v1, wxPython has no line character index).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import sys
from collections.abc import Callable, Coroutine, Iterable, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000 import api
from untitled3000.core.async_bridge import run_async
from untitled3000.core.commands import CommandContext as CoreContext
from untitled3000.core.disposable import Disposable
from untitled3000.ui.plugins import decor

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.host import PluginHost, PluginRecord

DEFAULT_HIGHLIGHT = "#e5c07b"


# -- positions -------------------------------------------------------------------------------
def to_byte(ed: EditorView, pos: int) -> int:
    if pos <= 0:
        return 0
    b = ed.PositionRelative(0, pos)
    return ed.GetLength() if b < 0 or (b == 0 and pos > 0) else b


def to_char(ed: EditorView, byte: int) -> int:
    byte = max(0, min(byte, ed.GetLength()))
    return ed.CountCharacters(0, byte)


def _region(r: api.Region | tuple[int, int]) -> tuple[int, int]:
    return (r.a, r.b) if isinstance(r, api.Region) else (int(r[0]), int(r[1]))


# -- view ------------------------------------------------------------------------------------
class WxView(api.View):
    __slots__ = ("_ed", "_rt")

    def __init__(self, ed: EditorView, rt: PluginRuntime) -> None:
        self._ed = ed
        self._rt = rt

    def __eq__(self, other: object) -> bool:
        return isinstance(other, WxView) and other._ed is self._ed

    def __hash__(self) -> int:
        return id(self._ed)

    def __repr__(self) -> str:
        return f"<View {self.id} {self.path or 'untitled'}>"

    @property
    def editor(self) -> EditorView:
        """The underlying widget (editor-internal; plugins don't use it)."""
        if not self._ed:
            raise RuntimeError("the view was closed")
        return self._ed

    @property
    def id(self) -> int:
        return self.editor.buffer.id

    @property
    def path(self) -> Path | None:
        return self.editor.buffer.path

    @property
    def syntax(self) -> str:
        return self.editor.buffer.syntax

    @property
    def is_dirty(self) -> bool:
        return bool(self.editor.dirty)

    @property
    def is_alive(self) -> bool:
        return bool(self._ed)

    def text(self) -> str:
        return self.editor.GetText()

    def substr(self, region: api.Region) -> str:
        ed = self.editor
        return ed.GetTextRange(to_byte(ed, region.begin), to_byte(ed, region.end))

    def length(self) -> int:
        ed = self.editor
        return ed.CountCharacters(0, ed.GetLength())

    def line_count(self) -> int:
        return self.editor.GetLineCount()

    def line_of(self, pos: int) -> int:
        ed = self.editor
        return ed.LineFromPosition(to_byte(ed, pos))

    def line_region(self, line: int) -> api.Region:
        ed = self.editor
        line = max(0, min(line, ed.GetLineCount() - 1))
        return api.Region(
            to_char(ed, ed.PositionFromLine(line)), to_char(ed, ed.GetLineEndPosition(line))
        )

    def selections(self) -> list[api.Region]:
        ed = self.editor
        sels = [api.Region(to_char(ed, a), to_char(ed, c)) for a, c in ed.selections()]
        main = ed.GetMainSelection()
        if 0 < main < len(sels):
            sels.insert(0, sels.pop(main))
        return sels

    def set_selections(
        self, regions: Sequence[api.Region | tuple[int, int]], main: int = 0
    ) -> None:
        ed = self.editor
        pairs = [_region(r) for r in regions]
        if not pairs:
            raise ValueError("set_selections needs at least one region")
        ed.set_selections([(to_byte(ed, a), to_byte(ed, b)) for a, b in pairs], main)

    def insert(self, pos: int, text: str) -> None:
        ed = self.editor
        ed.InsertText(to_byte(ed, pos), text)

    def replace(self, region: api.Region, text: str) -> None:
        ed = self.editor
        a, b = to_byte(ed, region.begin), to_byte(ed, region.end)
        ed.SetTargetRange(a, b)
        ed.ReplaceTarget(text)

    def edit(self) -> AbstractContextManager[None]:
        return self.editor.undo_group()

    def set_text(self, text: str, *, minimal: bool = True) -> bool:
        if not isinstance(text, str):
            raise TypeError(f"set_text needs a str, not {type(text).__name__}")
        return self.editor.replace_all_text(text, minimal=minimal)

    # -- decorations ---------------------------------------------------------------------
    def highlight(
        self,
        key: str,
        regions: Iterable[api.Region],
        *,
        style: api.HighlightStyle = "box",
        color: str | None = None,
    ) -> None:
        ed = self.editor
        ranges = [(to_byte(ed, r.begin), to_byte(ed, r.end)) for r in regions]
        self._rt.paint_indicator(ed, key, style, color, ranges)

    def mark_lines(self, key: str, lines: Iterable[int], *, color: str | None = None) -> None:
        ed = self.editor
        last = ed.GetLineCount() - 1
        ranges = []
        for line in lines:
            if 0 <= line <= last:
                start, end = ed.PositionFromLine(line), ed.GetLineEndPosition(line)
                if end == start:  # empty line: cover the line break so it shows
                    end = ed.PositionFromLine(line + 1) if line < last else start
                ranges.append((start, end))
        self._rt.paint_indicator(ed, key, "line", color, ranges)

    def annotate(self, key: str, line: int, text: str | None) -> None:
        ed = self.editor
        self._rt.touch(ed)
        decor.set_annotation(ed, (self._rt.name, key), line, text)

    def clear_decorations(self, key: str | None = None) -> None:
        self._rt.clear_view(self.editor, key)


# -- window ----------------------------------------------------------------------------------
class WxWindow(api.Window):
    __slots__ = ("_frame", "_rt")

    def __init__(self, frame: MainFrame, rt: PluginRuntime) -> None:
        self._frame = frame
        self._rt = rt

    @property
    def frame(self) -> MainFrame:
        if not self._frame:
            raise RuntimeError("the window was closed")
        return self._frame

    @property
    def project_root(self) -> Path | None:
        return self.frame.project_root

    def active_view(self) -> api.View | None:
        ed = self.frame.active_view()
        return WxView(ed, self._rt) if ed is not None else None

    def views(self) -> list[api.View]:
        return [WxView(v, self._rt) for v in self.frame.views()]

    def open_file(
        self,
        path: str | Path,
        *,
        line: int | None = None,
        column: int = 0,
        then: Callable[[api.View], None] | None = None,
    ) -> None:
        rt = self._rt

        def arrived(ed: EditorView) -> None:
            if line is not None:
                ln = max(0, min(line, ed.GetLineCount() - 1))
                start, end = ed.PositionFromLine(ln), ed.GetLineEndPosition(ln)
                pos = ed.PositionRelative(start, column) if column > 0 else start
                pos = end if pos < 0 or pos > end or (pos == 0 and column > 0) else pos
                ed.set_selections([(pos, pos)])
                ed.EnsureCaretVisible()
            if then is not None:
                rt.guard("open_file callback", then, WxView(ed, rt))

        self.frame.open_file(Path(path), then=arrived)

    def new_file(
        self, text: str = "", *, title: str | None = None, syntax: str | None = None
    ) -> api.View:
        frame = self.frame
        ed = frame.new_file()
        if text:
            ed.SetText(text)
            ed.EmptyUndoBuffer()
            ed.SetSavePoint()
            ed.GotoPos(0)
        if syntax and ed.buffer.syntax != syntax:
            ed.set_syntax(syntax)
        if title:
            ed.buffer.title = title
            frame._update_tab(ed)
        return WxView(ed, self._rt)

    def status_message(self, text: str, timeout: float = 4.0) -> None:
        self.frame.set_status_message(text, timeout=timeout)

    def show_error(self, text: str) -> None:
        self.frame.show_error(text)

    def quick_panel(
        self,
        items: Sequence[api.QuickItem],
        on_select: Callable[[api.QuickItem], None],
        *,
        placeholder: str = "",
        on_cancel: Callable[[], None] | None = None,
    ) -> None:
        from untitled3000.ui.palette import QuickItem

        rt = self._rt
        rows = [QuickItem(i.text, i.hint, i) for i in items]

        def chosen(row: QuickItem) -> None:
            rt.guard("quick panel callback", on_select, row.payload)

        def cancelled() -> None:
            if on_cancel is not None:
                rt.guard("quick panel callback", on_cancel)

        self.frame.quick_panel().show(rows, chosen, placeholder=placeholder, on_cancel=cancelled)


# -- the rest of the context -----------------------------------------------------------------
class _Commands(api.Commands):
    def __init__(self, rt: PluginRuntime) -> None:
        self._rt = rt

    def execute(self, command_id: str, args: dict[str, Any] | None = None) -> bool:
        app = self._rt.host.app
        frame = app.active_window()
        if frame is not None:
            return frame.run_command(command_id, args, "api")
        return app.registry.execute(command_id, args, CoreContext(app=app))

    def exists(self, command_id: str) -> bool:
        return command_id in self._rt.host.app.registry

    def register(
        self,
        command_id: str,
        fn: Callable[..., Any],
        *,
        title: str | None = None,
        kind: api.CommandKind = "window",
        when: str | None = None,
        description: str | None = None,
    ) -> Disposable:
        d = self._rt.host.register_command(
            self._rt.record,
            command_id,
            fn,
            title=title,
            kind=kind,
            when=when,
            description=description,
        )
        return self._rt.subscriptions.add(d)


class _Events(api.Events):
    def __init__(self, rt: PluginRuntime) -> None:
        self._rt = rt

    def on(self, name: str, handler: Callable[[api.Event], None]) -> Disposable:
        if name not in api.EVENTS:
            raise ValueError(f"unknown event {name!r} (one of {', '.join(api.EVENTS)})")
        d = self._rt.host.add_handler(self._rt, name, handler)
        return self._rt.subscriptions.add(d)


class _Settings(api.Settings):
    def __init__(self, rt: PluginRuntime) -> None:
        self._rt = rt

    def get(self, key: str, default: Any = None, *, syntax: str | None = None) -> Any:
        return self._rt.host.app.settings.get(key, default, syntax=syntax)

    def get_own(self, key: str, default: Any = None) -> Any:
        return self._rt.host.app.settings.get(f"{self._rt.name}.{key}", default)


class _Logger(api.Logger):
    def __init__(self, rt: PluginRuntime) -> None:
        self._rt = rt

    def _w(self, level: str, message: str, exc: BaseException | None = None) -> None:
        self._rt.host.log.write(self._rt.name, level, str(message), exc)

    def debug(self, message: str) -> None:
        self._w("debug", message)

    def info(self, message: str) -> None:
        self._w("info", message)

    def warning(self, message: str) -> None:
        self._w("warning", message)

    def error(self, message: str) -> None:
        self._w("error", message)

    def exception(self, message: str) -> None:
        self._w("error", message, sys.exc_info()[1])


class _Task(api.Task):
    def __init__(self, fut: concurrent.futures.Future[Any]) -> None:
        self.fut = fut
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True
        self.fut.cancel()

    @property
    def done(self) -> bool:
        return self.fut.done()


class PluginRuntime(api.PluginContext):
    """The :class:`api.PluginContext` of one activation of a plugin."""

    def __init__(self, host: PluginHost, record: PluginRecord) -> None:
        self.host = host
        self.record = record
        self.subscriptions = api.Subscriptions()
        self.stopped = False
        self._commands = _Commands(self)
        self._events = _Events(self)
        self._settings = _Settings(self)
        self._log = _Logger(self)
        self._tasks: set[_Task] = set()
        self._indicators: dict[str, int] = {}  # key -> indicator number (from decor's pool)
        self._decorated: list[EditorView] = []

    # -- PluginContext ---------------------------------------------------------------------
    @property
    def name(self) -> str:
        return self.record.name

    @property
    def version(self) -> str:
        return self.record.manifest.version if self.record.manifest else ""

    @property
    def path(self) -> Path:
        return self.record.path

    @property
    def commands(self) -> api.Commands:
        return self._commands

    @property
    def events(self) -> api.Events:
        return self._events

    @property
    def settings(self) -> api.Settings:
        return self._settings

    @property
    def log(self) -> api.Logger:
        return self._log

    @property
    def window(self) -> api.Window | None:
        frame = self.host.app.active_window()
        return WxWindow(frame, self) if frame is not None else None

    def run_async[T](
        self,
        work: Callable[[], T] | Coroutine[Any, Any, T],
        *,
        on_done: Callable[[T], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
    ) -> api.Task:
        app = self.host.app
        if inspect.iscoroutine(work):
            coro: Coroutine[Any, Any, T] = work
        elif callable(work):
            fn = work

            async def in_thread() -> T:
                return await asyncio.get_running_loop().run_in_executor(None, fn)

            coro = in_thread()
        else:
            raise TypeError("run_async needs a function or a coroutine")
        holder: list[_Task] = []

        def live() -> bool:
            t = holder[0] if holder else None
            if t is not None:
                self._tasks.discard(t)
            return not self.stopped and (t is None or not t.cancelled)

        def done(result: T) -> None:
            if live() and on_done is not None:
                self.guard("run_async on_done", on_done, result)

        def failed(exc: BaseException) -> None:
            if not live():
                return
            if on_error is not None:
                self.guard("run_async on_error", on_error, exc)
            else:
                self.host.report(self.record, "a background task failed", exc)

        fut = run_async(app.runtime, app.dispatcher, coro, on_done=done, on_error=failed)
        task = _Task(fut)
        holder.append(task)
        if not fut.done():
            self._tasks.add(task)
        return task

    def on_will_save(
        self,
        participant: api.SaveParticipant,
        *,
        order: int = 100,
        languages: Sequence[str] | None = None,
        timeout: float | None = None,
    ) -> Disposable:
        d = self.host.add_will_save(
            self, participant, order=order, languages=languages, timeout=timeout
        )
        return self.subscriptions.add(d)

    # -- editor side -------------------------------------------------------------------------
    def guard(self, what: str, fn: Callable[..., Any], *args: Any) -> Any:
        """Call plugin code; an exception goes to the Plugins log (returns None then)."""
        if self.stopped:
            return None
        try:
            return fn(*args)
        except Exception as e:
            self.host.report(self.record, f"{what} failed", e)
            return None

    def command_context(self, ctx: CoreContext) -> api.CommandContext:
        window = WxWindow(ctx.window, self) if ctx.window is not None else None
        view = WxView(ctx.view, self) if ctx.view is not None else None
        return api.CommandContext(window, view, ctx.source)

    def view(self, ed: EditorView) -> WxView:
        return WxView(ed, self)

    def touch(self, ed: EditorView) -> None:
        if not any(v is ed for v in self._decorated):
            self._decorated.append(ed)

    def paint_indicator(
        self,
        ed: EditorView,
        key: str,
        style: str,
        color: str | None,
        ranges: list[tuple[int, int]],
    ) -> None:
        number = self._indicators.get(key)
        if number is None:
            number = self._indicators[key] = decor.allocate()
        self.touch(ed)
        accent = self.host.app.theme.color("plugin_highlight", DEFAULT_HIGHLIGHT)
        decor.define_indicator(ed, number, style, color or accent)
        decor.fill(ed, number, ranges)

    def clear_view(self, ed: EditorView, key: str | None) -> None:
        if not ed:
            return
        for k, number in list(self._indicators.items()):
            if key is None or k == key:
                decor.clear_indicator(ed, number)
        decor.clear_annotations(ed, self.name, key)

    def dispose(self) -> list[BaseException]:
        """Stop: cancel tasks, undo subscriptions, remove decorations."""
        self.stopped = True
        for t in list(self._tasks):
            t.cancel()
        self._tasks.clear()
        errors = self.subscriptions.dispose_all()
        for ed in self._decorated:
            if ed:
                try:
                    self.clear_view(ed, None)
                except Exception as e:  # a half-destroyed widget
                    errors.append(e)
        self._decorated.clear()
        for number in self._indicators.values():
            decor.release(number)
        self._indicators.clear()
        return errors
