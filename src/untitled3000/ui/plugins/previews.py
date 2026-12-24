"""Plugin preview providers (``ctx.preview_provider``, Plugin API 1.2.0).

* :func:`make_provider` — validates the arguments into a :class:`PluginPreviewProvider`,
  which ``PluginRuntime.preview_provider`` adds to ``app.previews``
  (``ui/editor/preview_registry.py``); disposing of it (the plugin stops) takes the previews
  out of every tab, the tabs keep their state.
* :class:`PluginPreviewContent` — one tab's preview: a
  :class:`~untitled3000.ui.webview.page.WebPage` with the plugin's page (its web view is
  created on the first show), the tab's :class:`PreviewSurface` (``api.WebSurface``) and the
  plugin's ``PreviewSession`` (from the factory, called on the first show).
* :class:`SessionDriver` — when the session hears what (no wx): ``text_changed`` debounced
  and only while shown (once on showing again after edits), ``caret_moved`` throttled,
  ``shown`` / ``hidden`` on changes only, ``layout_changed`` (API 1.3.0) after them,
  ``dispose`` once.
* :class:`ProviderHandle` — what ``ctx.preview_provider`` returns (``api.PreviewProvider``,
  API 1.3.0): a tab's layout state, ``show`` / ``hide``; ``dispose()`` removes the provider.

The layouts, the bar, the commands and the memory are the editor's
(``ui/editor/previews.py``), the same for every provider.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import wx

from untitled3000 import api
from untitled3000.core import webview as rules
from untitled3000.core.async_bridge import Cancellable, Dispatcher
from untitled3000.core.disposable import Disposable
from untitled3000.core.previews import (
    CARET_THROTTLE_MS,
    CONTENT_SCAN_BYTES,
    Layout,
    check_content,
    check_debounce,
    check_layout,
    check_mode,
    check_placement,
    content_matches,
    head_text,
    valid_provider_id,
)
from untitled3000.core.providers import SLOW_SYNC_MS, Selector, make_selector
from untitled3000.ui.editor.preview_registry import PreviewContent, PreviewProvider
from untitled3000.ui.plugins.facade import expose
from untitled3000.ui.plugins.web import _Base, check_entry, theme_payload

if TYPE_CHECKING:
    from untitled3000.core.theme import Theme
    from untitled3000.ui.editor.page import EditorPage
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime
    from untitled3000.ui.webview.page import WebPage

SESSION_METHODS = (
    "text_changed",
    "saved",
    "caret_moved",
    "shown",
    "hidden",
    "layout_changed",  # API 1.3.0
    "file_changed",  # API 1.3.0
    "dispose",
)


# == when the session hears what ================================================================
class SessionDriver:
    """Calls ``call(name, *args)`` for the session methods (module doc)."""

    def __init__(
        self,
        *,
        dispatcher: Dispatcher,
        call: Callable[..., None],
        debounce_s: float,
        throttle_s: float = CARET_THROTTLE_MS / 1000,
    ) -> None:
        self.dispatcher = dispatcher
        self.call = call
        self.debounce_s = debounce_s
        self.throttle_s = throttle_s
        self.started = False
        self.visible = False
        self.disposed = False
        self._text_due = False  # edited while hidden: text_changed when shown again
        self._text_timer: Cancellable | None = None
        self._caret_timer: Cancellable | None = None

    def start(self) -> None:
        self.started = True

    def show(self) -> None:
        if self.disposed or not self.started or self.visible:
            return
        self.visible = True
        self.call("shown")
        if self._text_due:
            self._text_due = False
            self.call("text_changed")

    def hide(self) -> None:
        if not self.visible:
            return
        self.visible = False
        if self._text_timer is not None:
            self._text_timer.cancel()
            self._text_timer = None
            self._text_due = True
        if self._caret_timer is not None:
            self._caret_timer.cancel()
            self._caret_timer = None
        self.call("hidden")

    def text_changed(self) -> None:
        if self.disposed or not self.started:
            return
        if not self.visible:
            self._text_due = True
            return
        if self._text_timer is not None:
            self._text_timer.cancel()
        self._text_timer = self.dispatcher.call_later(self.debounce_s, self._text_now)

    def _text_now(self) -> None:
        self._text_timer = None
        if self.visible and not self.disposed:
            self.call("text_changed")

    def caret_moved(self) -> None:
        if self.disposed or not self.visible or self._caret_timer is not None:
            return
        self._caret_timer = self.dispatcher.call_later(self.throttle_s, self._caret_now)

    def _caret_now(self) -> None:
        self._caret_timer = None
        if self.visible and not self.disposed:
            self.call("caret_moved")

    def saved(self) -> None:
        if self.started and not self.disposed:
            self.call("saved")

    def layout_changed(self, info: dict[str, Any]) -> None:
        if self.started and not self.disposed:
            self.call("layout_changed", info)

    def file_changed(self) -> None:
        if self.started and not self.disposed:
            self.call("file_changed")

    def dispose(self) -> None:
        if self.disposed:
            return
        for timer in (self._text_timer, self._caret_timer):
            if timer is not None:
                timer.cancel()
        self._text_timer = self._caret_timer = None
        self.visible = False
        self.disposed = True
        if self.started:
            self.call("dispose")


# == the provider ==============================================================================
class PluginPreviewProvider(PreviewProvider):
    def __init__(
        self,
        rt: PluginRuntime,
        provider_id: str,
        *,
        title: str,
        entry: str,
        syntaxes: Any,
        globs: Any,
        placement: Any,
        mode: Any,
        factory: Callable[..., Any],
        debounce_ms: int,
        content: re.Pattern[str] | None = None,
        applies: Callable[..., Any] | None = None,
        preview_only: Any = None,
    ) -> None:
        super().__init__(
            f"{rt.name}.{provider_id}",
            title,
            selector=make_selector(syntaxes, globs),
            placement=check_placement(placement),
            mode=check_mode(mode),
            plugin=rt.name,
            only=_only_selector(preview_only),
        )
        self.rt = rt
        self.entry = entry
        self.factory = factory
        self.debounce_ms = debounce_ms
        self.content = content
        self.applies = applies
        self._applies_noted = False  # a failing / slow `applies` is logged once

    @property
    def alive(self) -> bool:
        return not self.rt.stopped

    @property
    def conditional(self) -> bool:
        return self.content is not None or self.applies is not None

    def accepts(self, page: Any) -> bool:
        view = page.view
        if self.content is not None:
            n = min(view.GetLength(), CONTENT_SCAN_BYTES)
            head = head_text(bytes(view.GetTextRangeRaw(0, n)) if n > 0 else b"")
            if not content_matches(self.content, head):
                return False
        if self.applies is None or self.rt.stopped:
            return not self.rt.stopped
        started = time.perf_counter()
        try:
            ok = bool(self.applies(self.rt.view(view)))
        except (Exception, SystemExit) as e:  # sys.exit() in a plugin
            if not self._applies_noted:
                self._applies_noted = True
                self.rt.host.report(self.rt.record, f"{self.key} preview applies() failed", e)
            return False
        ms = (time.perf_counter() - started) * 1000
        if ms > SLOW_SYNC_MS and not self._applies_noted:
            self._applies_noted = True
            self.rt.host.log.write(
                self.rt.name,
                "warning",
                f"{self.key} preview applies() took {ms:.0f} ms on the GUI thread — keep it "
                "under a millisecond (look at the start of the text only)",
            )
        return ok

    def default_layout(self, settings: Any) -> Layout:
        return "split" if self.mode == "always" else "tabs"

    def create(self, page: Any) -> PreviewContent:
        return PluginPreviewContent(self, page)


def _only_selector(globs: Any) -> Selector | None:
    """``preview_only=``: None, or globs as for ``globs``."""
    if globs is None:
        return None
    try:
        return make_selector(None, globs)
    except (TypeError, ValueError) as e:
        raise type(e)(f"preview_only: {e}") from None


def make_provider(
    rt: PluginRuntime,
    provider_id: Any,
    *,
    title: Any,
    entry: Any,
    syntaxes: Any,
    globs: Any,
    placement: Any,
    mode: Any,
    factory: Any,
    debounce_ms: Any,
    content: Any = None,
    applies: Any = None,
    preview_only: Any = None,
) -> PluginPreviewProvider:
    """``ctx.preview_provider``'s arguments, checked (``TypeError`` / ``ValueError``)."""
    if not valid_provider_id(provider_id):
        raise ValueError(f"provider id {provider_id!r}: use lower case letters, digits and _")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("a preview provider needs a title")
    if not callable(factory):
        raise TypeError("factory must be a function: factory(view, surface) -> session")
    if applies is not None and not callable(applies):
        raise TypeError("applies must be a function: applies(view) -> bool")
    pattern = check_content(content)
    rel = check_entry(rt.path, entry)
    return PluginPreviewProvider(
        rt,
        provider_id,
        title=title.strip(),
        entry=rel,
        syntaxes=syntaxes,
        globs=globs,
        placement=placement,
        mode=mode,
        factory=factory,
        debounce_ms=check_debounce(debounce_ms),
        content=pattern,
        applies=applies,
        preview_only=preview_only,
    )


# == the plugin's handle ========================================================================
class ProviderHandle(api.PreviewProvider):
    """``api.PreviewProvider`` for one registered :class:`PluginPreviewProvider`."""

    def __init__(self, provider: PluginPreviewProvider, registration: Disposable) -> None:
        super().__init__(registration.dispose)
        self.provider = provider

    @property
    def id(self) -> str:
        return self.provider.key

    def _previews(self, view: api.View) -> Any:  # PagePreview | None
        from untitled3000.ui.plugins.toolbars import _editor

        page = getattr(_editor(view), "page", None)
        previews = getattr(page, "previews", None) if page else None
        if previews is None or previews.provider is not self.provider:
            return None
        return previews

    def state(self, view: api.View) -> api.PreviewLayoutState | None:
        previews = self._previews(view)
        info = previews.info() if previews is not None else None
        return api.PreviewLayoutState(**info) if info is not None else None

    def show(self, view: api.View, *, layout: api.PreviewLayout | None = None) -> bool:
        layout = check_layout(layout)
        previews = self._previews(view)
        if previews is None:
            return False
        return previews.plugin_show(layout)

    def hide(self, view: api.View) -> bool:
        previews = self._previews(view)
        if previews is None:
            return False
        return previews.plugin_hide()


# == one tab's preview ==========================================================================
class PluginPreviewContent(PreviewContent):
    def __init__(self, provider: PluginPreviewProvider, page: EditorPage) -> None:
        from untitled3000.ui.webview.page import WebPage

        rt = provider.rt
        self.provider = provider
        self.page = page
        frame = page.frame
        self.surface = PreviewSurface(self)
        self.web: WebPage = WebPage(
            page.splitter,
            root=rt.path / rules.WEB_FOLDER,
            entry=provider.entry,
            label=rules.host_label(rt.name),
            boot=self._boot,
            on_event=self.surface._page_event,
            wasm=bool(rt.record.manifest and rt.record.manifest.web_wasm),
            what=f"This preview ({provider.title})",
            dev_tools=bool(rt.host.app.settings.get("plugins.web_dev_tools", False)),
            key_frame=lambda: frame if frame else None,
        )
        self.web.Hide()
        self.window = self.web
        # visibility (API 1.3.0): the tab switched, the preview shown / hidden, minimised
        page.Bind(wx.EVT_SHOW, self.surface._on_show_event)
        self.web.Bind(wx.EVT_SHOW, self.surface._on_show_event)
        self._frame = frame
        if frame is not None:
            frame.Bind(wx.EVT_ICONIZE, self.surface._on_iconize)
        self.session: Any = None
        self.driver = SessionDriver(
            dispatcher=rt.host.app.dispatcher,
            call=self._call,
            debounce_s=provider.debounce_ms / 1000,
        )

    @property
    def view(self) -> Any:  # EditorView
        return self.page.view

    def _boot(self) -> dict[str, Any]:
        state = self.page.previews.current().state if self.page else None
        return {
            "data": None,
            "state": state,
            "theme": theme_payload(self.provider.rt.host.app),
            "dialog": False,
        }

    # -- the session --------------------------------------------------------------------------
    def _start(self) -> None:
        rt = self.provider.rt
        self.driver.start()
        self.session = rt.guard(
            f"{self.provider.key} preview factory",
            self.provider.factory,
            rt.view(self.view),
            expose(self.surface),
        )

    def _call(self, name: str, *extra: Any) -> None:
        session = self.session
        fn = getattr(session, name, None) if session is not None else None
        if not callable(fn):
            return
        rt = self.provider.rt
        args: tuple[Any, ...] = ()
        ed = self.view
        if name == "layout_changed":
            args = (api.PreviewLayoutState(**extra[0]),)
        elif name in ("text_changed", "saved", "caret_moved", "file_changed"):
            if not ed:
                return
            args = (rt.view(ed),)
            if name == "caret_moved":
                from untitled3000.ui.plugins.wx_positions import to_char

                args = (*args, to_char(ed, ed.GetCurrentPos()))
        what = f"{self.provider.key} preview {name}"
        if name == "dispose":  # also while the plugin stops
            try:
                fn()
            except (Exception, SystemExit) as e:
                rt.host.report(rt.record, f"{what} failed", e)
            return
        rt.guard(what, fn, *args)

    # -- PreviewContent -----------------------------------------------------------------------
    def shown(self) -> None:
        if self.driver.disposed or not self.web:
            return
        self.web.ensure_built()
        if not self.driver.started:
            self._start()
        self.driver.show()
        self.surface._visibility_changed()

    def hidden(self) -> None:
        self.driver.hide()
        self.surface._visibility_changed()

    def text_changed(self) -> None:
        self.driver.text_changed()

    def caret_moved(self) -> None:
        self.driver.caret_moved()

    def saved(self) -> None:
        self.driver.saved()

    def layout_changed(self, info: dict[str, Any]) -> None:
        self.driver.layout_changed(info)

    def file_changed(self) -> None:
        self.driver.file_changed()

    def apply_theme(self, theme: Theme) -> None:
        if self.web and self.web.built:
            payload = theme_payload(self.provider.rt.host.app)
            self.web.apply_theme(rules.encode_json(payload, max_bytes=rules.MAX_POST_BYTES))

    def focus(self) -> bool:
        if self.web and self.web.ensure_built():
            self.web.focus_page()
            return True
        return False

    def dispose(self, *, destroy: bool = True) -> None:
        self.surface.disposed = True  # posts from the session's dispose go nowhere
        self.surface._handlers.clear()
        self.surface._visible_handlers.clear()
        if self.page:
            self.page.Unbind(wx.EVT_SHOW, handler=self.surface._on_show_event)
        if self._frame:
            self._frame.Unbind(wx.EVT_ICONIZE, handler=self.surface._on_iconize)
        self.driver.dispose()
        if destroy and self.web:
            self.web.Destroy()


class PreviewSurface(_Base, api.WebSurface):
    """The page of one tab's preview, as the plugin sees it (``api.WebSurface``)."""

    def __init__(self, content: PluginPreviewContent) -> None:
        super().__init__(content.provider.rt, f"{content.provider.key}.{content.view.buffer.id}")
        self.content = content

    def _page_event(self, msg: rules.PageMessage) -> None:
        if msg.type == "state" and not self.disposed:
            page = self.content.page
            if page:
                page.previews.set_page_state(msg.data)
            return
        super()._page_event(msg)

    @property
    def id(self) -> str:
        return self.key

    def post(self, message: Any) -> None:
        text = rules.encode_json(message, max_bytes=rules.MAX_POST_BYTES)
        web = self.content.web
        if self.disposed or not web:
            return
        if not web.send(text):
            self._note_no_engine()

    def on_message(self, handler: Callable[[Any], None]) -> Disposable:
        return self._add_handler(handler)

    @property
    def state(self) -> Any:
        page = self.content.page
        return page.previews.current().state if page else None

    def set_state(self, state: Any) -> None:
        rules.encode_json(state, max_bytes=rules.MAX_STATE_BYTES, what="state")
        page = self.content.page
        if page and not self.disposed:
            page.previews.set_page_state(state)

    def reload(self) -> None:
        if not self.disposed and self.content.web:
            self.content.web.reload()

    def focus(self) -> None:
        page = self.content.page
        if self.disposed or not page:
            return
        frame = page.frame
        if frame is not None and frame.active_view() is not page.view:
            frame.focus_view(page.view)
        page.previews.focus_preview()

    @property
    def visible(self) -> bool:
        """The preview is shown in its tab, the tab is the selected one of its group and
        the window is not minimised."""
        web = self.content.web
        page = self.content.page
        if self.disposed or not self.content.driver.visible or not web or not web.IsShown():
            return False
        if not page or not page.previews.tab_shown():
            return False
        frame = page.frame
        return not (frame and frame.IsIconized())
