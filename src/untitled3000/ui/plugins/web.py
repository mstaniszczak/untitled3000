"""Plugin web surfaces (Plugin API 1.2.0): ``ctx.web_pane`` and ``Window.web_dialog``.

* :class:`PaneSurface` — one per ``(plugin, pane id)``; in every window an AUI pane named
  ``plugin.<plugin>.<id>`` whose window is a :class:`~untitled3000.ui.webview.page.WebPage`
  (its web view is created the first time the pane is shown), plus a *View* menu entry
  (``plugins.toggle_pane`` with ``{"pane": "<plugin>.<id>"}``). The layout keeps the pane's
  place while the plugin is not running (``ui/panes.py``). Its state is one value per pane,
  saved with the window's session (``misc.web_panes``, ``PluginUI.web_states``).
* :class:`DialogSurface` — a ``wx.Dialog`` with a ``WebPage``, shown without a nested event
  loop: the other windows are disabled (``wx.WindowDisabler``) while it is open, the result
  is a ``concurrent.futures.Future`` (await it, or ``then``). On macOS its modal session
  belongs to the app's main loop (:func:`modal_disabler`).

Every surface reports when it becomes visible or hidden (``on_visible``, API 1.3.0): the
editor events that may change it (a layout change, the page's ``EVT_SHOW``, the window
minimised / restored, a preview's tab switched) schedule one check per event-loop turn
(:meth:`_Base._visibility_changed`); the handlers hear only real changes.

Registered in :class:`~untitled3000.ui.plugins.plugin_ui.PluginUI` (``host.ui.web``), so
windows opened later get the panes too; everything goes when the plugin stops.

**Declared panes** (``contributes.panes`` in ``plugin.json``): the host lists them in the View
menu (``PluginContributions.menu_contributions``) and the palette (:meth:`WebPanes.titles`)
while the plugin is not running; toggling one starts the plugin (:meth:`WebPanes.toggle`),
which makes it (``ctx.web_pane`` with the declared id) or gets it made right after ``activate``
(:meth:`WebPanes.create_declared`). Such a pane adds no View menu entry of its own.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import itertools
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import wx

from untitled3000 import api
from untitled3000.core import webview as rules
from untitled3000.core.disposable import Disposable
from untitled3000.core.pane_layout import check_pane_width

if TYPE_CHECKING:
    from untitled3000.core.plugin_manifest import PaneContribution
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.panes import PaneSpec
    from untitled3000.ui.plugins.host import PluginHost
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime
    from untitled3000.ui.webview.page import WebPage

log = logging.getLogger(__name__)

PANE_SIZES = {"right": (360, 500), "left": (300, 500), "bottom": (600, 240)}


def plugin_pane_spec(frame: Any, name: str, title: str, dock: str, width: int | None) -> PaneSpec:
    """The first placement of a plugin's side pane. Without a ``width`` it joins the dock's
    first column (it shares that column's width: the minimap's, on the right); with one (API
    1.10.0, DIP; a ``"right"`` pane only) it gets a column of its own, ``frame.FromDIP(width)``
    wide, at most half the window. A layout that has a place for the pane wins over both
    (``PaneManager.add`` puts the saved part back, whether or not the user changed it)."""
    from untitled3000.core.pane_layout import PLUGIN_COLUMN_LAYER, first_width
    from untitled3000.ui.panes import PaneSpec

    size = PANE_SIZES[dock]
    wanted = first_width(dock, width, frame.ToDIP(frame.GetClientSize().width))
    if wanted is None:
        return PaneSpec(name, title, dock, size, visible=False)  # type: ignore[arg-type]
    return PaneSpec(
        name, title, dock, (frame.FromDIP(wanted), size[1]), visible=False,  # type: ignore[arg-type]
        layer=PLUGIN_COLUMN_LAYER,
    )  # fmt: skip


_dialog_ids = itertools.count(1)


def pane_name(key: str) -> str:
    """The AUI pane name of a plugin pane ``<plugin>.<id>``."""
    return f"plugin.{key}"


def theme_payload(app: Any) -> dict[str, Any]:
    """``u3k.theme`` for the current editor theme and fonts."""
    theme = app.theme
    gui = wx.SystemSettings.GetFont(wx.SYS_DEFAULT_GUI_FONT)
    get = app.settings.get
    mono_size = get("editor.font_size", 10)
    return rules.theme_vars(
        dark=theme.dark,
        ui=theme.ui,
        font_family=gui.GetFaceName() or None,
        font_size=gui.GetFractionalPointSize() or None,
        mono_family=str(get("editor.font_face", "") or "") or None,
        mono_size=float(mono_size) if isinstance(mono_size, (int, float)) else None,
        name=theme.name,
    )


def declared_pane(manifest: Any, pane_id: str) -> PaneContribution | None:
    """The manifest's declaration of pane ``pane_id`` (None: not declared)."""
    find: Any = getattr(manifest, "pane", None)  # a test may give a plain namespace
    return find(pane_id) if find is not None else None


def check_entry(plugin_root: Path, entry: object) -> str:
    """The page's path inside ``web/`` (``ValueError`` when ``entry`` is not a page there)."""
    if not isinstance(entry, str):
        raise TypeError(f"entry must be a str, not {type(entry).__name__}")
    rel = rules.entry_path(entry)
    if rel is None:
        raise ValueError(f"entry {entry!r} must be a file inside the plugin's web/ folder")
    if not (plugin_root / rules.WEB_FOLDER / rel).is_file():
        raise ValueError(f"entry {entry!r} does not exist in the plugin folder")
    return rel


class Visibility:
    """The visibility handlers of a plugin's surface (API 1.3.0) — a web page, a tree view:
    :meth:`on_visible`, and the events that may change :attr:`visible` scheduling one check
    per event-loop turn (:meth:`_visibility_changed`)."""

    def __init__(self, rt: PluginRuntime, key: str) -> None:
        self.rt = rt
        self.key = key
        self._visible_handlers: list[Callable[[bool], None]] = []
        self._last_visible = False  # what the visibility handlers heard last
        self.disposed = False

    @property
    def visible(self) -> bool:  # each surface knows
        raise NotImplementedError

    def on_visible(self, handler: Callable[[bool], None]) -> Disposable:
        if not callable(handler):
            raise TypeError("a visibility handler must be a function")
        if not self._visible_handlers:
            self._last_visible = self.visible  # only changes from now on

        def remove() -> None:
            if handler in self._visible_handlers:
                self._visible_handlers.remove(handler)

        self._visible_handlers.append(handler)
        return self.rt.subscriptions.add(Disposable(remove))

    def _visibility_changed(self, *_args: Any) -> None:
        """Something that may change :attr:`visible` happened: check once things settled
        (one check per event-loop turn, however many events)."""
        if self._visible_handlers and not self.disposed:
            self.rt.host.app.dispatcher.post_latest(("u3k-visible", id(self)), self._check_visible)

    def _check_visible(self) -> None:
        if self.disposed or self.rt.stopped or not self._visible_handlers:
            return
        now = bool(self.visible)
        if now == self._last_visible:
            return
        self._last_visible = now
        for handler in list(self._visible_handlers):
            self.rt.guard(f"{self.key} visibility handler", handler, now)

    def _on_show_event(self, evt: wx.ShowEvent) -> None:
        evt.Skip()
        self._visibility_changed()

    def _on_iconize(self, evt: wx.IconizeEvent) -> None:
        evt.Skip()
        self._visibility_changed()


class _Base(Visibility):
    """What panes and dialogs share: message handlers, errors to the Plugins log, the
    once-only "no web view" note, the visibility handlers (API 1.3.0)."""

    def __init__(self, rt: PluginRuntime, key: str) -> None:
        super().__init__(rt, key)
        self._handlers: list[Callable[[Any], None]] = []
        self._blob_handlers: list[Callable[[str, bytes], None]] = []  # API 1.3.0
        self._blobs = rules.BlobAssembler()  # u3k.postBlob chunks of the (single) page
        self._noted = False

    def _note_no_engine(self) -> None:
        if not self._noted:
            self._noted = True
            self.rt.host.log.write(
                self.rt.name, "warning", f"{self.key}: no web view engine — messages dropped"
            )

    def _add_handler(self, handler: Callable[[Any], None]) -> Disposable:
        if not callable(handler):
            raise TypeError("a message handler must be a function")

        def remove() -> None:
            if handler in self._handlers:
                self._handlers.remove(handler)

        self._handlers.append(handler)
        return self.rt.subscriptions.add(Disposable(remove))

    def on_blob(self, handler: Callable[[str, bytes], None]) -> Disposable:
        if not callable(handler):
            raise TypeError("a blob handler must be a function")

        def remove() -> None:
            if handler in self._blob_handlers:
                self._blob_handlers.remove(handler)

        self._blob_handlers.append(handler)
        return self.rt.subscriptions.add(Disposable(remove))

    def _blob_event(self, msg: rules.PageMessage, blobs: rules.BlobAssembler) -> None:
        """A ``ready`` (the page (re)loaded: transfers in progress are void) or a chunk of
        ``u3k.postBlob`` of the page whose chunks ``blobs`` collects."""
        if msg.type == "ready":
            blobs.reset()
            return
        try:
            done = blobs.feed(msg.data)
        except rules.WebMessageError as e:
            name = msg.data.get("name") if isinstance(msg.data, dict) else None
            text = f"{self.key}: blob {name!r} from the page dropped ({e.code})"
            self.rt.host.log.write(self.rt.name, "warning", text)
            return
        if done is None or self.disposed or self.rt.stopped:
            return
        name, data = done
        for handler in list(self._blob_handlers):
            self.rt.guard(f"{self.key} blob handler", handler, name, data)

    def _page_event(self, msg: rules.PageMessage) -> None:
        if self.disposed or self.rt.stopped:
            return
        if msg.type in ("blob", "ready"):
            self._blob_event(msg, self._blobs)
        elif msg.type == "message":
            for handler in list(self._handlers):
                self.rt.guard(f"{self.key} message handler", handler, msg.data)
        elif msg.type == "error":
            data = msg.data if isinstance(msg.data, dict) else {}
            where = f" ({data.get('source')}:{data.get('line')})" if data.get("source") else ""
            self.rt.host.log.write(
                self.rt.name, "warning", f"{self.key} page: {data.get('message', '')}{where}"
            )


# == panes ===================================================================================
class PaneSurface(_Base, api.WebSurface):
    def __init__(
        self,
        rt: PluginRuntime,
        pane_id: str,
        *,
        title: str,
        entry: str,
        placement: str,
        states: dict[str, Any],
        menu: bool = True,
        width: int | None = None,
    ) -> None:
        super().__init__(rt, f"{rt.name}.{pane_id}")
        self.title = title
        self.entry = entry
        self.placement = placement
        self.width = width  # DIP, the first width of a side pane (API 1.10.0)
        self.menu = menu  # False: declared in the manifest, the host has its menu entry
        self.name = pane_name(self.key)
        self.states = states
        self.wasm = bool(rt.record.manifest and rt.record.manifest.web_wasm)
        self._pages: list[tuple[MainFrame, WebPage, Disposable]] = []

    # -- windows ---------------------------------------------------------------------------
    def attach(self, frame: MainFrame) -> None:
        """Add the pane (and its View menu entry) to ``frame``."""
        from untitled3000.core.plugin_manifest import MenuContribution
        from untitled3000.ui.webview.page import WebPage

        if self.disposed or any(f is frame for f, _p, _d in self._pages):
            return
        rt = self.rt
        blobs = rules.BlobAssembler()  # this window's page sends its own chunks

        def on_event(msg: rules.PageMessage) -> None:
            if msg.type in ("blob", "ready") and not (self.disposed or rt.stopped):
                self._blob_event(msg, blobs)
                return
            self._page_event(msg)

        page = WebPage(
            frame,
            root=rt.path / rules.WEB_FOLDER,
            entry=self.entry,
            label=rules.host_label(rt.name),
            boot=self._boot,
            on_event=on_event,
            wasm=self.wasm,
            what=f"This pane ({self.title})",
            dev_tools=bool(rt.host.app.settings.get("plugins.web_dev_tools", False)),
            key_frame=lambda: frame if frame else None,
        )
        page.Hide()
        spec = plugin_pane_spec(frame, self.name, self.title, self.placement, self.width)

        def shown() -> None:
            if page and not page.built:
                page.ensure_built()

        frame.ext.add_pane(spec, page, on_shown=shown)
        layout = frame.ext.on_layout_change(self._visibility_changed)
        page.Bind(wx.EVT_SHOW, self._on_show_event)  # also: hidden behind another dock tab
        frame.Bind(wx.EVT_ICONIZE, self._on_iconize)
        menu = (
            frame.ext.add_menu(
                [MenuContribution("View", "plugins.toggle_pane", {"pane": self.key}, self.title)]
            )
            if self.menu
            else None
        )
        theme = frame.ext.on_theme(lambda _t: self._push_theme(page))

        def undo() -> None:
            if menu is not None:
                menu.dispose()
            theme.dispose()
            layout.dispose()
            if frame:
                frame.Unbind(wx.EVT_ICONIZE, handler=self._on_iconize)

        group = Disposable(undo)
        self._pages.append((frame, page, group))
        if frame.panes.is_shown(self.name):  # the saved layout shows it: load it now
            rt.host.app.dispatcher.post(shown)

    def _live(self) -> list[tuple[MainFrame, WebPage, Disposable]]:
        self._pages = [(f, p, d) for f, p, d in self._pages if f and p]
        return self._pages

    def page_in(self, frame: MainFrame) -> WebPage | None:
        return next((p for f, p, _d in self._live() if f is frame), None)

    def _boot(self) -> dict[str, Any]:
        return {
            "data": None,
            "state": self.states.get(self.key),
            "theme": theme_payload(self.rt.host.app),
            "dialog": False,
        }

    def _push_theme(self, page: WebPage) -> None:
        if page and page.built:
            page.apply_theme(
                rules.encode_json(theme_payload(self.rt.host.app), max_bytes=rules.MAX_POST_BYTES)
            )

    def _page_event(self, msg: rules.PageMessage) -> None:
        if msg.type == "state" and not self.disposed:
            self.states[self.key] = msg.data
            return
        super()._page_event(msg)

    # -- WebSurface --------------------------------------------------------------------------
    @property
    def id(self) -> str:
        return self.key

    def post(self, message: Any) -> None:
        text = rules.encode_json(message, max_bytes=rules.MAX_POST_BYTES)
        if self.disposed:
            return
        for _f, page, _d in self._live():
            if not page.send(text):
                self._note_no_engine()

    def on_message(self, handler: Callable[[Any], None]) -> Disposable:
        return self._add_handler(handler)

    @property
    def state(self) -> Any:
        return self.states.get(self.key)

    def set_state(self, state: Any) -> None:
        rules.encode_json(state, max_bytes=rules.MAX_STATE_BYTES, what="state")
        self.states[self.key] = state

    def reload(self) -> None:
        for _f, page, _d in self._live():
            page.reload()

    def focus(self) -> None:
        frame = self.rt.host.app.active_window()
        if frame is None or self.disposed:
            return
        self.show(frame, True)
        page = self.page_in(frame)
        if page is not None and page.ensure_built():
            page.focus_page()

    @property
    def visible(self) -> bool:
        """Shown in a window that is not minimised, and on screen there (not hidden
        behind another tab of its dock)."""
        return any(
            f.panes.is_shown(self.name) and p.IsShownOnScreen() and not f.IsIconized()
            for f, p, _d in self._live()
        )

    # -- the editor's side --------------------------------------------------------------------
    def show(self, frame: MainFrame, on: bool) -> None:
        frame.panes.show(self.name, on)
        frame.after_layout_change()

    def toggle(self, frame: MainFrame) -> None:
        self.show(frame, not frame.panes.is_shown(self.name))
        if frame.panes.is_shown(self.name):
            page = self.page_in(frame)
            if page is not None:
                page.ensure_built()

    def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed = True
        self._handlers.clear()
        self._visible_handlers.clear()
        pages, self._pages = self._pages, []
        for frame, _page, group in pages:
            if frame:
                group.dispose()
                frame.ext.remove_pane(self.name)


# == dialogs =================================================================================
def modal_disabler(dlg: wx.Dialog) -> wx.WindowDisabler:
    """Disable every window but ``dlg`` while it is open: modal without a nested event loop.

    macOS: wx also begins a modal session for ``dlg`` on the event loop that is active at this
    moment and ends it on that same loop when the disabler goes. A dialog opened while a
    short-lived nested loop runs (a synchronous script call while a web view is built, a
    native modal dialog, a test's ``pump``) and closed after that loop ended crashed the
    editor (SIGSEGV in ``wxGUIEventLoop::EndModalSession``). So the session goes to the app's
    main loop, which outlives every dialog. Outside ``MainLoop`` (tests) there is none: no
    session, the other windows are still disabled. Windows / GTK: no session at all."""
    if wx.Platform != "__WXMAC__":
        return wx.WindowDisabler(dlg)
    app = wx.GetApp()
    previous = wx.EventLoopBase.GetActive()
    main = app.GetMainLoop() if app else None
    wx.EventLoopBase.SetActive(main)  # pyright: ignore[reportArgumentType] - None: no active loop
    try:
        return wx.WindowDisabler(dlg)
    finally:
        wx.EventLoopBase.SetActive(previous)


class DialogSurface(_Base, api.WebDialog):
    def __init__(
        self,
        rt: PluginRuntime,
        frame: MainFrame,
        *,
        entry: str,
        title: str,
        size: tuple[int, int],
        data: Any,
    ) -> None:
        super().__init__(rt, f"{rt.name}.dialog.{next(_dialog_ids)}")
        self._future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        # Closed is our own flag, not the future's state: a plugin awaiting the dialog can
        # cancel the future (a timeout, Task.cancel()) while the dialog is still open.
        self._closed = False
        self._result: Any = None
        self._future.add_done_callback(self._future_done)
        self._data = data
        self._callbacks: list[Callable[[Any], None]] = []
        self._dialog: wx.Dialog | None = None
        self._page: WebPage | None = None
        self._disabler: Any = None
        self._dialog_id = wx.ID_NONE
        self._open(frame, entry, title, size)
        self._sub = rt.subscriptions.add(Disposable(lambda: self.close(None)))

    def _open(self, frame: MainFrame, entry: str, title: str, size: tuple[int, int]) -> None:
        from untitled3000.ui.webview.page import WebPage

        rt = self.rt
        dlg = wx.Dialog(frame, title=title, style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        page = WebPage(
            dlg,
            root=rt.path / rules.WEB_FOLDER,
            entry=entry,
            label=rules.host_label(rt.name),
            boot=self._boot,
            on_event=self._page_event,
            wasm=bool(rt.record.manifest and rt.record.manifest.web_wasm),
            what="This dialog",
            dev_tools=bool(rt.host.app.settings.get("plugins.web_dev_tools", False)),
            key_frame=None,  # modal: the editor's shortcuts do not apply
        )
        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(page, 1, wx.EXPAND)
        dlg.SetSizer(sizer)
        dlg.SetClientSize(dlg.FromDIP(wx.Size(*size)))
        dlg.CentreOnParent()
        dlg.SetBackgroundColour(wx.Colour(rt.host.app.theme.color("background", "#1e1f22")))
        dlg.Bind(wx.EVT_CLOSE, lambda _e: self.close(None))
        dlg.Bind(wx.EVT_CHAR_HOOK, self._on_key)
        dlg.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)
        self._dialog = dlg
        self._dialog_id = dlg.GetId()
        self._page = page
        self._disabler = modal_disabler(dlg)  # modal without a nested event loop
        dlg.Show()
        page.ensure_built()
        page.focus_page()

    def _on_destroy(self, evt: wx.WindowDestroyEvent) -> None:
        """The dialog went without :meth:`close` (its window was destroyed with it): the
        other windows must take input again."""
        evt.Skip()
        # by id: on Windows the event comes from the destructor, its object is no longer
        # the same Python wrapper as the dialog
        if evt.GetId() == self._dialog_id and not self._closed:
            self._dialog = None  # being destroyed: not touched again
            self.close(None)

    def _future_done(self, fut: concurrent.futures.Future[Any]) -> None:
        """The future was cancelled (any thread) while the dialog is open: close it with
        None on the GUI thread — nobody waits for its answer any more."""
        if fut.cancelled() and not self._closed:
            self.rt.host.app.dispatcher.post(lambda: self.close(None))

    def _on_key(self, evt: wx.KeyEvent) -> None:
        if evt.GetKeyCode() == wx.WXK_ESCAPE:
            self.close(None)
        else:
            evt.Skip()

    def _boot(self) -> dict[str, Any]:
        return {
            "data": self._data,
            "state": None,
            "theme": theme_payload(self.rt.host.app),
            "dialog": True,
        }

    def _page_event(self, msg: rules.PageMessage) -> None:
        if msg.type == "close":
            self.close(msg.data)
            return
        super()._page_event(msg)

    # -- WebSurface --------------------------------------------------------------------------
    @property
    def id(self) -> str:
        return self.key

    def post(self, message: Any) -> None:
        text = rules.encode_json(message, max_bytes=rules.MAX_POST_BYTES)
        page = self._page
        if self.done or page is None or not page:
            return
        if not page.send(text):
            self._note_no_engine()

    def on_message(self, handler: Callable[[Any], None]) -> Disposable:
        return self._add_handler(handler)

    @property
    def state(self) -> Any:
        return None

    def set_state(self, state: Any) -> None:
        rules.encode_json(state, max_bytes=rules.MAX_STATE_BYTES, what="state")

    def reload(self) -> None:
        if self._page and not self.done:
            self._page.reload()

    def focus(self) -> None:
        if self._dialog and self._page and not self.done:
            self._dialog.Raise()
            self._page.focus_page()

    @property
    def visible(self) -> bool:
        return not self.done

    # -- WebDialog ---------------------------------------------------------------------------
    @property
    def done(self) -> bool:
        return self._closed

    def result(self) -> Any:
        if not self.done:
            raise RuntimeError("the dialog is still open")
        return self._result

    def then(
        self, fn: Callable[[Any], None], on_error: Callable[[BaseException], None] | None = None
    ) -> None:
        if not callable(fn) or (on_error is not None and not callable(on_error)):
            raise TypeError("then needs functions")
        if self.done:
            self.rt.host.app.dispatcher.post(lambda: self._call(fn))
        else:
            self._callbacks.append(fn)

    def future(self) -> concurrent.futures.Future[Any]:
        return self._future

    def close(self, result: Any = None) -> None:
        if self._closed:
            return
        self._closed = True
        self._result = result
        with contextlib.suppress(concurrent.futures.InvalidStateError):
            self._future.set_result(result)  # unless it was cancelled
        self._check_visible()  # closed: no longer visible (heard at once)
        self.disposed = True
        self._handlers.clear()
        self._visible_handlers.clear()
        self._disabler = None  # the other windows take input again
        dlg, self._dialog = self._dialog, None
        self._page = None
        app = self.rt.host.app
        if dlg:
            dlg.Hide()

            # not inside the page's own message handler: destroy after it unwinds
            def destroy() -> None:
                if dlg:
                    dlg.Destroy()

            app.dispatcher.post(destroy)
        callbacks, self._callbacks = self._callbacks, []
        for fn in callbacks:
            app.dispatcher.post(lambda fn=fn: self._call(fn))

    def _call(self, fn: Callable[[Any], None]) -> None:
        self.rt.guard(f"{self.key} result callback", fn, self._result)

    def dispose(self) -> None:
        self.close(None)


# == the plugins' part of each window =========================================================
class WebPanes:
    """Every plugin pane (``host.ui.web``): attaches them to new windows, toggles them by
    key, keeps the states."""

    def __init__(self, host: PluginHost, states: dict[str, Any]) -> None:
        self.host = host
        self.panes: dict[str, PaneSurface] = {}
        self.states = states  # PluginUI.web_states: saved with the sessions

    def install(self, frame: MainFrame) -> None:
        for pane in list(self.panes.values()):
            pane.attach(frame)

    def create(
        self,
        rt: PluginRuntime,
        pane_id: str,
        *,
        title: str | None = None,
        entry: str | None = None,
        placement: str | None = None,
        width: int | None = None,
    ) -> PaneSurface:
        if rt.stopped:
            raise RuntimeError("the plugin has stopped")
        if not rules.valid_pane_id(pane_id):
            raise ValueError(f"pane id {pane_id!r}: use lower case letters, digits and _")
        key = f"{rt.name}.{pane_id}"
        declared = declared_pane(rt.record.manifest, pane_id)
        if declared is not None:
            existing = self.panes.get(key)
            if existing is not None and existing.rt is rt:
                return existing  # ctx.web_pane of a declared id: that pane
            title = declared.title if title is None else title
            entry = declared.entry if entry is None else entry
            placement = declared.placement if placement is None else placement
            width = declared.width if width is None else width
        width = check_pane_width(width)
        entry = "web/index.html" if entry is None else entry
        placement = "right" if placement is None else placement
        if not isinstance(title, str) or not title.strip():
            raise ValueError("a web pane needs a title")
        if placement not in PANE_SIZES:
            raise ValueError(f'placement must be "right", "left" or "bottom", not {placement!r}')
        rel = check_entry(rt.path, entry)
        if key in self.panes:
            raise ValueError(f"web pane {pane_id!r} exists already")
        if self.host.ui.has_tree_view(key):  # one AUI pane name each (API 1.3.0)
            raise ValueError(f"{pane_id!r} is the id of a tree view of the plugin")
        pane = PaneSurface(
            rt,
            pane_id,
            title=title.strip(),
            entry=rel,
            placement=placement,
            states=self.states,
            menu=declared is None,
            width=width,
        )
        self.panes[key] = pane

        def remove() -> None:
            pane.dispose()
            if self.panes.get(key) is pane:
                del self.panes[key]

        rt.subscriptions.add(Disposable(remove))
        for frame in self.host.app.windows:
            if frame:
                pane.attach(frame)
        return pane

    def create_declared(self, rt: PluginRuntime) -> None:
        """Right after ``activate``: the manifest's panes the plugin did not make itself
        (a page that is missing is reported in the Plugins log, the others still come)."""
        manifest = rt.record.manifest
        for p in getattr(manifest, "panes", ()):
            if rt.stopped or f"{rt.name}.{p.id}" in self.panes:
                continue
            try:
                self.create(rt, p.id)
            except (TypeError, ValueError) as e:
                self.host.log.write(rt.name, "error", f"declared pane {p.id!r}: {e}")

    def toggle(self, frame: MainFrame, key: str) -> bool:
        """Show / hide pane ``<plugin>.<id>`` in ``frame``, starting its plugin when it is
        not running; False when there is no such pane."""
        pane = self.panes.get(key)
        if pane is None:
            plugin = key.partition(".")[0]
            if plugin and self.host.activate(plugin, f"on_pane:{key}"):
                pane = self.panes.get(key)
        if pane is None:
            return False
        pane.toggle(frame)
        return True

    def titles(self) -> list[tuple[str, str]]:
        """``(key, title)`` of every pane — also the declared panes of plugins that are not
        running — for the palette's list."""
        out = {k: p.title for k, p in self.panes.items()}
        for key, title in self.host.declared_panes():
            out.setdefault(key, title)
        return sorted(out.items())
