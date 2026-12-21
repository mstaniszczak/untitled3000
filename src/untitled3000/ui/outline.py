"""Outline pane: the symbol tree of the active tab (dockable AUI pane ``outline``).

Symbols come from ``ui/symbol_source.py`` (a plugin's outline provider, LSP
``documentSymbol``, or our own outline for Python and Markdown). Items show the name with
its signature / type when known (:func:`core.symbols.outline_label`) and a visibility dot on
the kind badge (``Symbol.visibility``). The tree follows the active tab, refreshes shortly
after edits, highlights the symbol under the caret, and filters by a fuzzy query typed into
the box at the top. Enter / click goes to a symbol.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import wx

from untitled3000.core.async_bridge import Cancellable
from untitled3000.core.document import live_view
from untitled3000.core.fuzzy import match_prepared, prepare
from untitled3000.core.symbols import Symbol, outline_label, outline_shape, symbol_at
from untitled3000.core.theme import Theme
from untitled3000.ui.deferred import post_alive
from untitled3000.ui.editor.styling import colour
from untitled3000.ui.kind_icons import KindImages

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame

REFRESH_DELAY = 0.4  # s after the last edit (small files)
# Python's own outline holds the GIL while it parses (~0.5 s for 1 MB): the bigger the
# file, the longer typing has to pause before the outline follows
REFRESH_DELAY_PER_MB = 1.5  # s added per MB of text
REFRESH_DELAY_MAX = 3.0


def refresh_delay(length: int) -> float:
    """Seconds after the last edit of a ``length``-byte document before the outline is
    computed again."""
    return min(REFRESH_DELAY_MAX, REFRESH_DELAY + REFRESH_DELAY_PER_MB * length / 1_000_000)


class OutlinePane(wx.Panel):
    def __init__(self, parent: wx.Window, frame: MainFrame) -> None:
        super().__init__(parent)
        self.frame = frame
        self.view: EditorView | None = None
        self.symbols: list[Symbol] = []
        self._version = -1
        self._timer: Cancellable | None = None
        self._items: dict[int, wx.TreeItemId] = {}  # id(symbol) → tree item
        self._current: wx.TreeItemId | None = None  # bold: symbol under the caret
        self._built = False  # controls are created when the pane is first shown (startup)
        self._theme: Theme | None = None
        self.images: KindImages | None = None
        frame.symbols.listeners.append(self._on_symbols)

    def _build(self) -> None:
        if self._built:
            return
        self._built = True
        self.Freeze()
        self.filter = wx.SearchCtrl(self, style=wx.TE_PROCESS_ENTER)
        self.filter.SetDescriptiveText("Filter symbols")
        self.filter.ShowCancelButton(True)
        self.tree = wx.TreeCtrl(
            self,
            style=wx.TR_HAS_BUTTONS
            | wx.TR_LINES_AT_ROOT
            | wx.TR_HIDE_ROOT
            | wx.TR_SINGLE
            | wx.TR_FULL_ROW_HIGHLIGHT
            | wx.TR_NO_LINES
            | wx.BORDER_NONE,
        )
        self.message = wx.StaticText(self, label="")
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(self.filter, 0, wx.EXPAND | wx.ALL, 3)
        s.Add(self.message, 0, wx.EXPAND | wx.LEFT | wx.TOP, 6)
        s.Add(self.tree, 1, wx.EXPAND)
        self.SetSizer(s)
        self.filter.Bind(wx.EVT_TEXT, lambda e: self._rebuild())
        self.filter.Bind(wx.EVT_SEARCHCTRL_CANCEL_BTN, lambda e: self.filter.SetValue(""))
        self.filter.Bind(wx.EVT_TEXT_ENTER, lambda e: self._go_first())
        self.filter.Bind(wx.EVT_CHAR_HOOK, self._on_filter_key)
        self.tree.Bind(wx.EVT_TREE_ITEM_ACTIVATED, self._on_activated)
        self.tree.Bind(wx.EVT_LEFT_UP, self._on_click)
        if self._theme is not None:
            self.apply_theme(self._theme)
        self.Layout()
        self.Thaw()

    def apply_theme(self, theme: Theme) -> None:
        self._theme = theme
        if not self._built:
            return
        bg_hex = theme.color(
            "sidebar_background", theme.color("chrome_background", theme.color("background"))
        )
        bg = colour(bg_hex)
        fg = colour(theme.color("sidebar_foreground", theme.color("foreground")))
        for w in (self, self.tree, self.message):
            w.SetBackgroundColour(bg)
            w.SetForegroundColour(fg)
        self.images = KindImages(16, bg_hex)
        self.tree.SetImageList(self.images.list)
        self._rebuild()

    # -- following the editor -----------------------------------------------------------------
    def attach(self, view: EditorView | None) -> None:
        """Show the outline of ``view`` (``None``: nothing)."""
        if view is self.view and view is not None and self._version == view.change_counter:
            return
        self.view = view
        self._version = -1
        if view is not None:
            self._build()
        if view is None:
            self.symbols = []
            self._rebuild()
            return
        cached = self.frame.symbols.cached(view)
        if cached is not None:
            self._show(view, cached)
        else:
            self.symbols = self.frame.symbols.latest(view)
            self._rebuild()
            self._schedule(0.0)

    def on_caret(self, view: EditorView) -> None:
        """Caret moved or text changed in ``view`` (cheap; called on every UI update)."""
        if view is not self.view or not self.IsShownOnScreen():
            return
        if view.change_counter != self._version:
            self._schedule(refresh_delay(view.GetLength()))
        else:
            self._follow_caret()

    def _schedule(self, delay: float) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self._timer = self.frame.app.dispatcher.call_later(delay, self._refresh)

    def refresh(self) -> None:
        """Ask for the symbols again (e.g. the language server became ready)."""
        if self.view is not None:
            self._version = -1
            self._schedule(0.0)

    def _refresh(self) -> None:
        self._timer = None
        # a retired view (its tab moved: ui/editor/move.py) shows an empty document of its
        # own: ask for the symbols of the view that shows the document now
        view = live_view(self.view) if self.view is not None else None
        if view is None or not self:
            return
        self.view = view
        if not self.frame.symbols.supports(view):
            self._version = view.change_counter
            self.symbols = []
            self._rebuild()
            return
        self.frame.symbols.request(view)

    def _on_symbols(self, view: EditorView, symbols: list[Symbol]) -> None:
        if view is self.view and self:
            self._show(view, symbols)

    def _show(self, view: EditorView, symbols: list[Symbol]) -> None:
        self._version = view.change_counter
        if symbols != self.symbols or not self._items:
            if self._can_relink(symbols):
                self._relink(self.symbols, symbols)  # same tree, moved ranges: no rebuild
                self.symbols = symbols
            else:
                self.symbols = symbols
                self._rebuild()
        self._follow_caret()

    def _can_relink(self, symbols: list[Symbol]) -> bool:
        return (
            self._built
            and bool(self._items)
            and bool(self.symbols)
            and not self.filter.GetValue().strip()
            and outline_shape(symbols) == outline_shape(self.symbols)
        )

    def _relink(
        self, old: tuple[Symbol, ...] | list[Symbol], new: tuple[Symbol, ...] | list[Symbol]
    ) -> None:
        """Point the existing tree items at the new symbols (same shape, new ranges)."""
        for o, n in zip(old, new, strict=True):
            item = self._items.pop(id(o), None)
            if item is not None and item.IsOk():
                self.tree.SetItemData(item, n)
                self._items[id(n)] = item
            self._relink(o.children, n.children)

    # -- tree -------------------------------------------------------------------------------
    def _rebuild(self) -> None:
        if not self._built or self.images is None:
            return
        tree = self.tree
        expanded_state = self._collapsed_names()
        focus = wx.Window.FindFocus()
        tree.Freeze()
        try:
            tree.DeleteAllItems()
            self._items.clear()
            self._current = None
            root = tree.AddRoot("")
            query = self.filter.GetValue().strip()
            if query:
                self._add_filtered(root, query)
            else:
                self._add(root, self.symbols, expanded_state)
        finally:
            tree.Thaw()
        if focus is not None and focus is not tree and wx.Window.FindFocus() is not focus:
            focus.SetFocus()  # refreshing while the user types must never move the focus
        if self.view is None:
            msg = ""
        elif not self.frame.symbols.supports(self.view):
            msg = "No outline for this syntax"
        elif not self.symbols and self._version == self.view.change_counter:
            msg = "No symbols"
        else:
            msg = ""
        self.message.SetLabel(msg)
        self.message.Show(bool(msg))
        self.Layout()

    def _add(self, parent: wx.TreeItemId, symbols: list[Symbol], collapsed: set[str]) -> None:
        assert self.images is not None
        for sym in symbols:
            label = outline_label(sym)
            item = self.tree.AppendItem(
                parent, label, self.images.index(sym.kind_label, sym.visibility)
            )
            self.tree.SetItemData(item, sym)
            self._items[id(sym)] = item
            if sym.children:
                self._add(item, list(sym.children), collapsed)
                if sym.qualified not in collapsed:
                    self.tree.Expand(item)

    def _add_filtered(self, root: wx.TreeItemId, query: str) -> None:
        assert self.images is not None
        from untitled3000.core.symbols import flatten

        q_low = query.lower()
        scored: list[tuple[int, int, Symbol]] = []
        for i, flat in enumerate(flatten(self.symbols)):
            m = match_prepared(query, prepare(flat.qualified), q_low)
            if m is not None:
                scored.append((-m.score, i, flat.symbol))
        for _, _, sym in sorted(scored)[:500]:
            label = sym.qualified
            item = self.tree.AppendItem(
                root, label, self.images.index(sym.kind_label, sym.visibility)
            )
            self.tree.SetItemData(item, sym)
            self._items[id(sym)] = item
        first, _ = self.tree.GetFirstChild(root)
        if first.IsOk():
            self.tree.SelectItem(first)

    def _collapsed_names(self) -> set[str]:
        out: set[str] = set()
        for item in self._items.values():
            if not item.IsOk():
                continue
            sym = self.tree.GetItemData(item)
            if isinstance(sym, Symbol) and sym.children and not self.tree.IsExpanded(item):
                out.add(sym.qualified)
        return out

    def _follow_caret(self) -> None:
        """Mark the symbol under the caret in bold (never select it: selection is the user's
        own cursor in the tree, and changing it while typing must not disturb the editor)."""
        view = self.view
        if view is None or not self._built or self.filter.GetValue().strip():
            return
        sym = symbol_at(self.symbols, view.pos_of(view.GetCurrentPos()))
        item = self._items.get(id(sym)) if sym is not None else None
        if item is not None and not item.IsOk():
            item = None
        old = self._current
        if old is not None and item is not None and old == item:
            return
        focus = wx.Window.FindFocus()
        if old is not None and old.IsOk():
            self.tree.SetItemBold(old, False)
        self._current = item
        if item is not None:
            self.tree.SetItemBold(item, True)
            self.tree.EnsureVisible(item)
        if focus is not None and wx.Window.FindFocus() is not focus:
            focus.SetFocus()  # safety net: following the caret never takes the focus

    def current_symbol(self) -> Symbol | None:
        """The symbol marked as "you are here" (bold)."""
        item = self._current
        if item is None or not item.IsOk():
            return None
        data = self.tree.GetItemData(item)
        return data if isinstance(data, Symbol) else None

    # -- navigation -------------------------------------------------------------------------
    def _go(self, item: wx.TreeItemId, *, focus: bool = True) -> None:
        if not item.IsOk() or self.view is None:
            return
        sym = self.tree.GetItemData(item)
        if not isinstance(sym, Symbol):
            return
        view = self.view
        pos = view.offset_of(sym.selection_range.start)
        end = view.offset_of(sym.selection_range.end)
        view.set_selections([(pos, end)])
        view.EnsureCaretVisible()
        view.VerticalCentreCaret()
        if focus:
            self.frame.focus_view(view)

    def _go_first(self) -> None:
        sel = self.tree.GetSelection()
        if sel.IsOk():
            self._go(sel)

    def _on_activated(self, evt: wx.TreeEvent) -> None:
        self._go(evt.GetItem())

    def _on_click(self, evt: wx.MouseEvent) -> None:
        evt.Skip()
        item, flags = self.tree.HitTest(evt.GetPosition())  # pyright: ignore[reportCallIssue]
        if item.IsOk() and flags & (wx.TREE_HITTEST_ONITEMLABEL | wx.TREE_HITTEST_ONITEMICON):
            post_alive(self.frame.app.dispatcher, self, self._go, item, focus=False)

    def _on_filter_key(self, evt: wx.KeyEvent) -> None:
        code = evt.GetKeyCode()
        if code in (wx.WXK_DOWN, wx.WXK_UP):
            self.tree.SetFocus()
            sel = self.tree.GetSelection()
            if not sel.IsOk():
                first, _ = self.tree.GetFirstChild(self.tree.GetRootItem())
                if first.IsOk():
                    self.tree.SelectItem(first)
        elif code == wx.WXK_ESCAPE:
            self.filter.SetValue("")
            if self.view is not None:
                self.frame.focus_view(self.view)
        else:
            evt.Skip()

    def focus_filter(self) -> None:
        self._build()
        self.filter.SetFocus()
        self.filter.SelectAll()
