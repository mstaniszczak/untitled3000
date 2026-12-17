"""EditorPage: one notebook page = conflict bar (hidden) + editor view (+ a preview).

The editor lives in a ``wx.SplitterWindow`` so a tab whose syntax / file a **preview
provider** applies to (the built-in Markdown preview, plugins' ``ctx.preview_provider``) can
show the preview next to or below it — :class:`~untitled3000.ui.editor.previews.PagePreview`
(``page.previews``) does the layouts, the bar, the commands and the memory:

* ``tabs`` — a bar at the bottom: *Edit* | *Preview*, one of them shown;
* ``split`` — side by side (or one above the other): editor and preview together;
* ``always`` providers: split from the start, the preview collapses / expands.

Tabs without a provider never create the bar; a preview is created on its first show.
The Markdown names (``show_markdown``, ``md_bar``, ``preview`` …) stay for the callers that
know only Markdown. The minimap is a separate dockable pane (ui/minimap.py).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.core.buffer import Buffer
from untitled3000.core.document import DocumentOwner
from untitled3000.core.previews import Layout, Shown
from untitled3000.core.settings import Settings
from untitled3000.core.theme import Theme
from untitled3000.ui.editor.preview_registry import MarkdownContent
from untitled3000.ui.editor.previews import MarkdownBar, PagePreview, PreviewBar
from untitled3000.ui.editor.styling import colour
from untitled3000.ui.editor.tab_toolbar import PageToolbars
from untitled3000.ui.editor.view import EditorView

if TYPE_CHECKING:
    from untitled3000.ui.preview import MarkdownPreview

__all__ = [
    "ConflictBar",
    "EditorPage",
    "Layout",
    "MarkdownBar",
    "PackOfferBar",
    "PreviewBar",
    "Shown",
]


class ConflictBar(wx.Panel):
    """ "File changed on disk" bar shown above a modified editor (never overwrite silently)."""

    def __init__(self, parent: wx.Window) -> None:
        super().__init__(parent)
        self.label = wx.StaticText(self, label="")
        self.on_reload: Callable[[], None] | None = None
        self.on_keep: Callable[[], None] | None = None
        self.on_diff: Callable[[], None] | None = None
        s = wx.BoxSizer(wx.HORIZONTAL)
        s.Add(self.label, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 8)
        for text, attr, tip in (
            ("Reload", "on_reload", "Discard my changes and load the file from disk"),
            ("Keep mine", "on_keep", "Keep my version; saving will overwrite the disk file"),
            ("Show diff", "on_diff", "Compare the disk file with my version"),
        ):
            b = wx.Button(self, label=text, style=wx.BU_EXACTFIT)
            b.SetToolTip(tip)
            b.Bind(wx.EVT_BUTTON, lambda e, a=attr: (getattr(self, a) or (lambda: None))())
            s.Add(b, 0, wx.ALL, 3)
        self.SetSizer(s)

    def apply_theme(self, theme: Theme) -> None:
        self.SetBackgroundColour(colour(theme.color("conflict_background", "#5a3d12")))
        self.label.SetForegroundColour(colour(theme.color("conflict_foreground", "#ffffff")))


class PackOfferBar(wx.Panel):
    """ "<Language> support is available as a plugin" bar: a message and a few buttons
    (``ui/plugins/pack_offers.py``)."""

    def __init__(self, parent: wx.Window) -> None:
        super().__init__(parent)
        self.label = wx.StaticText(self, label="")
        self.buttons: dict[str, wx.Button] = {}
        self._actions: dict[str, Callable[[], None]] = {}
        self._sizer = wx.BoxSizer(wx.HORIZONTAL)
        self._sizer.Add(self.label, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 8)
        self.SetSizer(self._sizer)

    def set(self, message: str, actions: list[tuple[str, Callable[[], None]]]) -> None:
        """Show ``message`` with one button per ``(label, callback)``; replaces the old ones."""
        for b in self.buttons.values():
            self._sizer.Detach(b)
            b.Destroy()
        self.buttons.clear()
        self._actions = dict(actions)
        self.label.SetLabel(message)
        for text, _ in actions:
            b = wx.Button(self, label=text, style=wx.BU_EXACTFIT)
            b.Bind(wx.EVT_BUTTON, lambda e, t=text: self.press(t))
            self._sizer.Add(b, 0, wx.ALL, 3)
            self.buttons[text] = b
        self.Layout()

    def press(self, label: str) -> None:
        """What a click on the button does (tests call it too)."""
        fn = self._actions.get(label)
        if fn is not None:
            fn()

    def apply_theme(self, theme: Theme) -> None:
        self.SetBackgroundColour(colour(theme.color("conflict_background", "#5a3d12")))
        self.label.SetForegroundColour(colour(theme.color("conflict_foreground", "#ffffff")))


class EditorPage(wx.Panel):
    def __init__(
        self,
        parent: wx.Window,
        buffer: Buffer,
        frame: Any = None,
        *,
        owner: DocumentOwner[EditorView] | None = None,
    ) -> None:
        """``owner``: show the document of another view (a tab moving to another window,
        ``ui/editor/move.py``); None: a new document."""
        super().__init__(parent, style=wx.BORDER_NONE)
        self.frame = frame
        self.splitter = wx.SplitterWindow(
            self, style=wx.SP_LIVE_UPDATE | wx.SP_THIN_SASH | wx.SP_NOBORDER
        )
        self.splitter.SetMinimumPaneSize(120)
        self.splitter.SetSashGravity(0.5)
        self.view = EditorView(self.splitter, buffer, owner=owner)
        self.view.page = self
        self.splitter.Initialize(self.view)
        # built on first use: its three buttons + tooltips cost ~10-50 ms per tab
        self._conflict_bar: ConflictBar | None = None
        self._pack_bar: PackOfferBar | None = None
        self._outer = wx.BoxSizer(wx.VERTICAL)
        self._outer.Add(self.splitter, 1, wx.EXPAND)
        self.SetSizer(self._outer)
        self._theme: Theme | None = None
        # the preview of the tab's provider (Markdown, plugins): built when first shown
        self.previews = PagePreview(self)
        self.toolbars = PageToolbars(self)  # plugins' tab toolbars (built when wanted)
        # settings / theme / zoom changed while the tab was hidden: configured when shown
        self._stale: tuple[Settings, Theme] | None = None
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)
        self.Bind(wx.EVT_SHOW, self._on_show)

    def configure_when_shown(self, settings: Settings, theme: Theme) -> None:
        """:meth:`configure` now if the tab is shown, else the next time it is (review W-14:
        every settings change and every zoom step restyled every tab, 20-80 ms each)."""
        if self.IsShown():
            self.configure(settings, theme)
        else:
            self._stale = (settings, theme)

    def ensure_configured(self) -> None:
        """Catch up on a change :meth:`configure_when_shown` deferred."""
        if self._stale is not None:
            self.configure(*self._stale)

    def _on_show(self, evt: wx.ShowEvent) -> None:
        evt.Skip()
        if evt.IsShown():
            self.ensure_configured()

    def configure(self, settings: Settings, theme: Theme) -> None:
        self._stale = None
        self._theme = theme
        self.view.configure(settings, theme)
        if self._conflict_bar is not None:
            self._conflict_bar.apply_theme(theme)
        if self._pack_bar is not None:
            self._pack_bar.apply_theme(theme)
        self.previews.sync()
        self.previews.apply_theme(theme)
        self.toolbars.sync()
        self.toolbars.apply_theme(theme)
        if self.view.on_configured is not None:
            self.view.on_configured(self.view)

    @property
    def conflict_bar(self) -> ConflictBar:
        """The "changed on disk" bar above the editor (created hidden on first use)."""
        if self._conflict_bar is None:
            bar = ConflictBar(self)
            bar.Hide()
            if self._theme is not None:
                bar.apply_theme(self._theme)
            self._outer.Insert(0, bar, 0, wx.EXPAND)
            self._conflict_bar = bar
        return self._conflict_bar

    def show_conflict(self, message: str) -> None:
        self.conflict_bar.label.SetLabel(message)
        self.conflict_bar.Show()
        self.Layout()

    def hide_conflict(self) -> None:
        bar = self._conflict_bar
        if bar is not None and bar.IsShown():
            bar.Hide()
            self.Layout()

    @property
    def pack_bar(self) -> PackOfferBar:
        """The "language pack available" bar above the editor (created hidden on first use)."""
        if self._pack_bar is None:
            bar = PackOfferBar(self)
            bar.Hide()
            if self._theme is not None:
                bar.apply_theme(self._theme)
            self._outer.Insert(0, bar, 0, wx.EXPAND)
            self._pack_bar = bar
        return self._pack_bar

    def show_pack_offer(self, message: str, actions: list[tuple[str, Callable[[], None]]]) -> None:
        self.pack_bar.set(message, actions)
        self.pack_bar.Show()
        self.Layout()

    def hide_pack_offer(self) -> None:
        bar = self._pack_bar
        if bar is not None and bar.IsShown():
            bar.Hide()
            self.Layout()

    # -- preview (providers: ui/editor/previews.py) ----------------------------------------
    def _on_destroy(self, evt: wx.WindowDestroyEvent) -> None:
        evt.Skip()
        if evt.GetEventObject() is self:
            self.previews.dispose()
            self.toolbars.dispose()

    @property
    def is_markdown(self) -> bool:
        from untitled3000.ui.preview import is_markdown

        return self.frame is not None and is_markdown(self.view)

    @property
    def md_bar(self) -> PreviewBar | None:
        """The preview bar at the bottom (any provider; the name is from Markdown days)."""
        return self.previews.bar

    @property
    def preview(self) -> MarkdownPreview | None:
        """The Markdown preview widget of this tab, once shown (None: none, or another
        provider's preview)."""
        content = self.previews.content
        return content.preview if isinstance(content, MarkdownContent) else None

    @property
    def md_layout(self) -> Layout | None:
        return self.previews.current().layout

    @property
    def md_shown(self) -> Shown:
        return self.previews.current().shown

    def _ensure_md_bar(self) -> PreviewBar | None:
        return self.previews.ensure_bar()

    def current_layout(self) -> Layout:
        return self.previews.layout()

    def show_markdown(self, shown: Shown, *, layout: Layout | None = None) -> None:
        """Show the editor or the preview (tabs layout), or both (split layout)."""
        self.previews.show(shown, layout=layout)

    def toggle_markdown(self) -> None:
        """Ctrl+K, Ctrl+V: tabs layout → Edit ⇄ Preview; side by side → back to the editor."""
        self.previews.toggle()

    def toggle_markdown_layout(self) -> None:
        self.previews.toggle_layout()

    @property
    def preview_visible(self) -> bool:
        return self.previews.visible
