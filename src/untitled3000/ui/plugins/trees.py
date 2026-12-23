"""Plugin tree views (Plugin API 1.3.0): ``ctx.tree_view(view_id, provider=...)``.

* :class:`PluginTreeView` — one per ``(plugin, view id)``, the plugin's ``api.TreeView``. It
  owns the :class:`~untitled3000.core.tree_view.TreeModel` (the loaded levels, shared by
  every window) and asks the plugin's provider for children: a returned list arrives at
  once, an awaitable runs on the editor's asyncio loop (``run_async``), an exception or a
  bad answer makes the level an error row (and goes to the Plugins log). Arrivals are
  passed on to the windows' trees through the dispatcher (never inside the call that asked).
* :class:`TreePanel` — in every window an AUI pane ``plugin.<plugin>.<id>`` (the same name
  space and pane mechanism as the web panes, ``ui/plugins/web.py``) with a ``wx.TreeCtrl``
  — the control of the editor's own side-bar trees (Files, Outline, Variables) — plus an
  optional filter box and a message line. Each window keeps its own
  :class:`~untitled3000.core.tree_view.TreeState` (expanded / collapsed ids, selection,
  first visible row), saved in its session (``misc.tree_views``, ``PluginUI.tree_session``).
  A level that arrives is merged into the shown rows (:func:`~untitled3000.core.tree_view.
  reconcile`): rows that stay keep their place, expansion, selection and scroll.
* :class:`TreeViews` — every plugin tree view (``host.ui.trees``): attaches them to new
  windows, the toggles, the titles for *Plugins: Toggle Pane…*.

Context menus come from the manifests' ``contributes.menus`` entries at
``"tree/<plugin>.<id>"`` (:meth:`~.contributions.PluginContributions.tree_menu`), filtered
by their ``when`` clauses with the window's keys plus ``tree_view`` and
``tree_item_context``; the command runs with the entry's ``args`` and ``item``.
"""

from __future__ import annotations

import concurrent.futures
import inspect
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any

import wx

from untitled3000 import api
from untitled3000.core import tree_view as rules
from untitled3000.core import webview as web_rules
from untitled3000.core.async_bridge import run_async
from untitled3000.core.disposable import Disposable
from untitled3000.core.pane_layout import check_pane_width
from untitled3000.core.theme import Theme
from untitled3000.ui.editor.styling import colour
from untitled3000.ui.plugins.host_services import PendingResult
from untitled3000.ui.plugins.web import PANE_SIZES, Visibility, pane_name, plugin_pane_spec

if TYPE_CHECKING:
    from untitled3000.core.plugin_manifest import ContextMenuEntry
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.host import PluginHost
    from untitled3000.ui.plugins.plugin_ui import PluginUI
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime

LOADING = "Loading…"


class _Row:
    """The data of a row that is not an item: *Loading…* or an error."""

    def __init__(self, kind: str) -> None:
        self.kind = kind  # "loading" | "error"


def _message(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


async def _wrap(awaitable: Awaitable[Any]) -> Any:
    return await awaitable


def _item_id(item: object) -> str | None:
    """The id of ``refresh`` / ``reveal``'s argument (a TreeItem or an id)."""
    if item is None:
        return None
    if isinstance(item, str):
        return item
    item_id = getattr(item, "id", None)
    if not isinstance(item_id, str):
        raise TypeError(f"expected an api.TreeItem or its id, not {type(item).__name__}")
    return item_id


# == one window's tree ========================================================================
class TreePanel(wx.Panel):
    def __init__(self, frame: MainFrame, view: PluginTreeView, state: rules.TreeState) -> None:
        super().__init__(frame)
        self.frame = frame
        self.view = view
        self.state = state
        self.started = False  # the top level was asked for (the pane was shown)
        self._items: dict[str, wx.TreeItemId] = {}
        self._internal = 0  # > 0: the editor changes the tree (no plugin hooks, no state)
        self.closing = False  # being destroyed: the tree's late events are ignored
        self._query = ""
        # a reveal under way: (path, select, expand, done(node or None))
        self._reveal: tuple[list[str], bool, bool, Callable[[rules.Node | None], None]] | None = (
            None
        )
        self._restore_top = state.top
        self._restore_selected = state.selected
        self._dim = wx.Colour(128, 128, 128)
        self._error = wx.Colour(240, 80, 80)
        self.filter: wx.SearchCtrl | None = None
        if view.show_filter:
            self.filter = wx.SearchCtrl(self, style=wx.TE_PROCESS_ENTER)
            self.filter.SetDescriptiveText("Filter")
            self.filter.ShowCancelButton(True)
            self.filter.Bind(wx.EVT_TEXT, lambda _e: self._filter_changed())
            self.filter.Bind(
                wx.EVT_SEARCHCTRL_CANCEL_BTN,
                lambda _e: self.filter.SetValue("") if self.filter else None,
            )
            self.filter.Bind(wx.EVT_CHAR_HOOK, self._on_filter_key)
        self.message = wx.StaticText(self, label="")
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
        self.root = self.tree.AddRoot("")
        s = wx.BoxSizer(wx.VERTICAL)
        if self.filter is not None:
            s.Add(self.filter, 0, wx.EXPAND | wx.ALL, 3)
        s.Add(self.message, 0, wx.EXPAND | wx.ALL, 6)
        s.Add(self.tree, 1, wx.EXPAND)
        self.SetSizer(s)
        self.set_message(view.message)
        t = self.tree
        t.Bind(wx.EVT_TREE_ITEM_EXPANDING, self._on_expanding)
        t.Bind(wx.EVT_TREE_ITEM_EXPANDED, self._on_expanded)
        t.Bind(wx.EVT_TREE_ITEM_COLLAPSED, self._on_collapsed)
        t.Bind(wx.EVT_TREE_SEL_CHANGED, self._on_selected)
        t.Bind(wx.EVT_TREE_ITEM_ACTIVATED, self._on_activated)
        t.Bind(wx.EVT_TREE_ITEM_MENU, self._on_menu)
        t.Bind(wx.EVT_TREE_ITEM_GETTOOLTIP, self._on_tooltip)
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)

    def _on_destroy(self, evt: wx.WindowDestroyEvent) -> None:
        evt.Skip()
        if evt.GetEventObject() is self:
            self.closing = True

    # -- looks ---------------------------------------------------------------------------------
    def apply_theme(self, theme: Theme) -> None:
        from untitled3000.ui import tree_icons

        bg_hex = theme.color(
            "sidebar_background", theme.color("chrome_background", theme.color("background"))
        )
        bg = colour(bg_hex)
        fg = colour(theme.color("sidebar_foreground", theme.color("foreground")))
        self._dim = colour(theme.color("gutter_foreground", "#808080"))
        self._error = colour(theme.color("diagnostic_error", "#f14c4c"))
        for w in (self, self.tree, self.message):
            w.SetBackgroundColour(bg)
            w.SetForegroundColour(fg)
        self.message.SetForegroundColour(self._dim)
        self.tree.SetImages(list(tree_icons.bundles(theme.dark, bg_hex)))
        self._walk(self.root, self._colour_row)
        self.Refresh()

    def _colour_row(self, item: wx.TreeItemId) -> None:
        data = self.tree.GetItemData(item)
        if isinstance(data, _Row):
            self.tree.SetItemTextColour(item, self._error if data.kind == "error" else self._dim)

    def set_message(self, text: str | None) -> None:
        self.message.SetLabel(text or "")
        self.message.Show(bool(text))
        if text:
            self.message.Wrap(max(self.GetClientSize().width - 12, 120))
        self.Layout()

    # -- helpers -------------------------------------------------------------------------------
    def _walk(self, item: wx.TreeItemId, fn: Callable[[wx.TreeItemId], None]) -> None:
        child, cookie = self.tree.GetFirstChild(item)
        while child.IsOk():
            fn(child)
            self._walk(child, fn)
            child, cookie = self.tree.GetNextChild(item, cookie)

    def _children(self, item: wx.TreeItemId) -> list[wx.TreeItemId]:
        out: list[wx.TreeItemId] = []
        child, cookie = self.tree.GetFirstChild(item)
        while child.IsOk():
            out.append(child)
            child, cookie = self.tree.GetNextChild(item, cookie)
        return out

    def node_of(self, item: wx.TreeItemId) -> rules.Node | None:
        if self.closing or not self.tree or not item.IsOk() or item == self.root:
            return None
        data = self.tree.GetItemData(item)
        return self.view.model.node(data) if isinstance(data, str) else None

    def item_of(self, item_id: str) -> wx.TreeItemId | None:
        return self._items.get(item_id)

    def selected(self) -> rules.Node | None:
        return self.node_of(self.tree.GetSelection())

    def shown_ids(self, parent: str | None = None) -> list[str]:
        """The ids of the rows under ``parent`` (tests)."""
        item = self.root if parent is None else self._items.get(parent)
        if item is None:
            return []
        out: list[str] = []
        for child in self._children(item):
            data = self.tree.GetItemData(child)
            if isinstance(data, str):
                out.append(data)
        return out

    def row_texts(self, parent: str | None = None) -> list[str]:
        """The texts of every row under ``parent``, placeholders included (tests)."""
        item = self.root if parent is None else self._items.get(parent)
        return [self.tree.GetItemText(c) for c in self._children(item)] if item else []

    def _forget(self, item: wx.TreeItemId) -> None:
        """``item`` and its rows are about to be deleted: drop them from the index."""
        rows: list[tuple[str, wx.TreeItemId]] = []

        def note(it: wx.TreeItemId) -> None:
            data = self.tree.GetItemData(it)
            if isinstance(data, str):
                rows.append((data, it))

        note(item)
        self._walk(item, note)
        for item_id, it in rows:
            if self._items.get(item_id) == it:  # not the row it has under a new parent
                del self._items[item_id]

    def _delete(self, item: wx.TreeItemId) -> None:
        self._forget(item)
        self.tree.Delete(item)

    def _delete_children(self, item: wx.TreeItemId) -> None:
        for child in self._children(item):
            self._forget(child)
        self.tree.DeleteChildren(item)

    def _placeholder(self, parent: wx.TreeItemId, kind: str, text: str) -> None:
        from untitled3000.ui.tree_icons import index

        icon = index("error") if kind == "error" else -1
        row = self.tree.AppendItem(parent, text, icon, data=_Row(kind))
        self._colour_row(row)

    # -- loading and showing -------------------------------------------------------------------
    def start(self) -> None:
        """The pane is shown: ask for the top level the first time."""
        if self.started or self.view.disposed:
            return
        self.started = True
        self.view.model.ensure(None)
        self.render(None)

    def level_changed(self, parent: str | None) -> None:
        if not self or not self.started:
            return
        if self._query:
            self._show_filtered()
        else:
            self.render(parent)

    def render(self, parent: str | None) -> None:
        """Show the level of ``parent`` as the model has it now."""
        if self._query:
            return
        item = self.root if parent is None else self._items.get(parent)
        lv = self.view.model.level(parent)
        if item is None or lv is None:
            return
        self._internal += 1
        self.tree.Freeze()
        try:
            self._render(item, parent, lv)
        finally:
            self.tree.Thaw()
            self._internal -= 1
        self._after_render()

    def _render(self, item: wx.TreeItemId, parent: str | None, lv: rules.Level) -> None:
        tree = self.tree
        for child in self._children(item):  # Loading… / an old error
            if isinstance(tree.GetItemData(child), _Row):
                tree.Delete(child)
        if lv.state == "error":
            gone = self.shown_ids(parent)
            self._delete_children(item)
            self.state.forget(gone)
            self._placeholder(item, "error", f"Error: {lv.error}")
            if item != self.root:
                tree.SetItemHasChildren(item, True)
            return
        if lv.state == "loading" and not lv.nodes:
            self._placeholder(item, "loading", LOADING)
            if item != self.root:
                tree.SetItemHasChildren(item, True)
            return
        rows = {
            data: child
            for child in self._children(item)
            if isinstance(data := tree.GetItemData(child), str)
        }
        plan = rules.reconcile(list(rows), [n.id for n in lv.nodes])
        for item_id in plan.removed:
            self._delete(rows[item_id])
        self.state.forget(plan.removed)
        new = {item_id for _i, item_id in plan.inserts}
        nodes = {n.id: n for n in lv.nodes}
        for index, item_id in plan.inserts:
            n = nodes[item_id]
            row = tree.InsertItem(item, index, n.text, self._icon(n), data=item_id)
            self._items[item_id] = row
        for n in lv.nodes:
            row = self._items[n.id]
            if n.id not in new:
                if tree.GetItemText(row) != n.text:
                    tree.SetItemText(row, n.text)
                if tree.GetItemImage(row) != self._icon(n):
                    tree.SetItemImage(row, self._icon(n))
            if not n.collapsible:
                if tree.ItemHasChildren(row):
                    self._delete_children(row)
                    tree.SetItemHasChildren(row, False)
                continue
            mine = self.view.model.level(n.id)
            empty = mine is not None and mine.state == "ready" and not mine.nodes
            tree.SetItemHasChildren(row, not empty)
            if tree.IsExpanded(row):
                self.view.model.ensure(n.id)  # stale after a refresh: loads again
                self.render_inline(n.id)
            elif rules.should_expand(n, self.state) and not empty:
                tree.Expand(row)  # → _on_expanding: asks for its children
        if item != self.root and not lv.nodes and lv.state == "ready":
            tree.SetItemHasChildren(item, False)

    def render_inline(self, parent: str) -> None:
        """:meth:`_render` of a level below the one being shown (no extra freeze)."""
        item = self._items.get(parent)
        lv = self.view.model.level(parent)
        if item is not None and lv is not None:
            self._render(item, parent, lv)

    def _icon(self, n: rules.Node) -> int:
        from untitled3000.ui.tree_icons import index

        return index(n.icon)

    def _after_render(self) -> None:
        tree = self.tree
        if self._restore_selected is not None:
            row = self._items.get(self._restore_selected)
            if row is not None:
                self._restore_selected = None
                self._internal += 1
                try:
                    tree.SelectItem(row)
                finally:
                    self._internal -= 1
        if self._restore_top is not None:
            row = self._items.get(self._restore_top)
            if row is not None:
                self._restore_top = None
                tree.ScrollTo(row)
        self._continue_reveal()

    # -- the filter ----------------------------------------------------------------------------
    def _filter_changed(self) -> None:
        if self.filter is None:
            return
        query = self.filter.GetValue().strip()
        if query == self._query:
            return
        selected = self.selected()
        self._query = query
        if query:
            self._show_filtered()
        else:
            self._rebuild()
        if selected is not None:
            row = self._items.get(selected.id)
            if row is not None:
                self._internal += 1
                try:
                    self.tree.SelectItem(row)
                    self.tree.EnsureVisible(row)
                finally:
                    self._internal -= 1

    def _on_filter_key(self, evt: wx.KeyEvent) -> None:
        code = evt.GetKeyCode()
        if code == wx.WXK_ESCAPE and self.filter is not None and self.filter.GetValue():
            self.filter.SetValue("")
        elif code in (wx.WXK_DOWN, wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self.tree.SetFocus()
            first, _cookie = self.tree.GetFirstChild(self.root)
            if first.IsOk() and not self.tree.GetSelection().IsOk():
                self.tree.SelectItem(first)
        else:
            evt.Skip()

    def _show_filtered(self) -> None:
        """The loaded items whose label contains the query, with their ancestors, all
        expanded (the state is not touched)."""
        levels, _matches = rules.filter_levels(self.view.model.loaded(), self._query)
        tree = self.tree
        self._internal += 1
        tree.Freeze()
        try:
            self._delete_children(self.root)

            def add(parent: str | None, item: wx.TreeItemId) -> None:
                for n in levels.get(parent, ()):
                    row = tree.AppendItem(item, n.text, self._icon(n), data=n.id)
                    self._items[n.id] = row
                    if n.id in levels:
                        add(n.id, row)
                        tree.Expand(row)

            add(None, self.root)
        finally:
            tree.Thaw()
            self._internal -= 1

    def _rebuild(self) -> None:
        """Show the tree again from the model and the state (the filter was cleared, the
        session's state replaced)."""
        self._internal += 1
        try:
            self._delete_children(self.root)
        finally:
            self._internal -= 1
        if self.started:
            self.render(None)

    def reset_state(self, state: rules.TreeState) -> None:
        """Another session's state for this window (a project was opened)."""
        self.state = state
        self._restore_top = state.top
        self._restore_selected = state.selected
        if not self._query:
            self._rebuild()

    def state_json(self) -> dict[str, Any]:
        node = self.selected()
        if node is not None:
            self.state.selected = node.id
        top = self.tree.GetFirstVisibleItem() if self.started else wx.TreeItemId()
        top_node = self.node_of(top) if top.IsOk() else None
        if top_node is not None:
            self.state.top = top_node.id
        return self.state.to_json()

    # -- reveal --------------------------------------------------------------------------------
    def reveal(
        self,
        path: list[str],
        *,
        select: bool,
        expand: bool,
        done: Callable[[rules.Node | None], None],
    ) -> None:
        if self.filter is not None and self._query:
            self.filter.SetValue("")  # → _filter_changed: the whole tree
            self._filter_changed()
        self._end_reveal(None)  # a newer reveal wins
        self._reveal = (path, select, expand, done)
        if not self.started:
            self.start()
        else:
            self._continue_reveal()

    def _end_reveal(self, node: rules.Node | None) -> None:
        reveal, self._reveal = self._reveal, None
        if reveal is not None:
            reveal[3](node)

    def _continue_reveal(self) -> None:
        if self._reveal is None or self._query:
            return
        path, select, expand, _done = self._reveal
        tree = self.tree
        for i, item_id in enumerate(path):
            row = self._items.get(item_id)
            if row is None:
                parent = path[i - 1] if i else None
                lv = self.view.model.level(parent)
                if lv is None or (not lv.pending and lv.state != "loading"):
                    self._end_reveal(None)  # loaded, and it is not there
                return  # waits for the parent's level
            if i < len(path) - 1:
                if not tree.IsExpanded(row):
                    self._internal += 1  # not the user's expansion (no on_expand)
                    try:
                        tree.Expand(row)  # → _on_expanding: shows / asks for its level
                    finally:
                        self._internal -= 1
                    node = self.view.model.node(item_id)
                    if node is not None:
                        self.state.expanded_now(node, True)
                continue
            node = self.view.model.node(item_id)
            if expand and node is not None and node.collapsible and not tree.IsExpanded(row):
                self._internal += 1
                try:
                    tree.Expand(row)
                finally:
                    self._internal -= 1
                self.state.expanded_now(node, True)
            tree.EnsureVisible(row)
            if select:
                if tree.GetSelection() == row:
                    self.view.selected(node)
                else:
                    tree.SelectItem(row)  # → on_select
            self._end_reveal(node)
            return

    # -- events --------------------------------------------------------------------------------
    def _on_expanding(self, evt: wx.TreeEvent) -> None:
        evt.Skip()
        if self._query:
            return
        node = self.node_of(evt.GetItem())
        if node is None:
            return
        self.view.model.ensure(node.id, retry=not self._internal)
        if self._internal:
            self.render_inline(node.id)
        else:
            self.render(node.id)

    def _on_expanded(self, evt: wx.TreeEvent) -> None:
        evt.Skip()
        if self._query:
            return
        node = self.node_of(evt.GetItem())
        if node is None:
            return
        self.state.expanded_now(node, True)
        if not self._internal:
            self.view.call("on_expand", node)

    def _on_collapsed(self, evt: wx.TreeEvent) -> None:
        evt.Skip()
        node = self.node_of(evt.GetItem())
        if node is not None and not self._query and not self._internal:
            self.state.expanded_now(node, False)

    def _on_selected(self, evt: wx.TreeEvent) -> None:
        evt.Skip()
        node = self.node_of(evt.GetItem())
        if node is not None and not self._query:
            self.state.selected = node.id
        if node is not None and not self._internal:
            self.view.selected(node)

    def _on_activated(self, evt: wx.TreeEvent) -> None:
        item = evt.GetItem()
        node = self.node_of(item)
        if node is None:
            return
        if node.collapsible and self.tree.ItemHasChildren(item):
            self.tree.Toggle(item)
        self.view.call("on_activate", node)

    def _on_tooltip(self, evt: wx.TreeEvent) -> None:
        node = self.node_of(evt.GetItem())
        if node is not None and node.tooltip:
            evt.SetToolTip(node.tooltip)

    def _on_menu(self, evt: wx.TreeEvent) -> None:
        item = evt.GetItem()
        node = self.node_of(item)
        if node is None:
            return
        if self.tree.GetSelection() != item:
            self.tree.SelectItem(item)
        entries = self.menu_entries(node)
        if not entries:
            return
        menu = wx.Menu()
        for entry in entries:
            if entry is None:
                menu.AppendSeparator()
                continue
            caption, command, args = entry
            mi = menu.Append(wx.ID_ANY, caption.replace("&", "&&"))
            menu.Bind(
                wx.EVT_MENU,
                lambda _e, c=command, a=args: self.frame.app.dispatcher.post(
                    lambda: self._run(c, a)
                ),
                mi,
            )
        self.tree.PopupMenu(menu)
        menu.Destroy()

    def _run(self, command: str, args: dict[str, Any]) -> None:
        # after the menu closed: a command may open a dialog
        if self.frame:
            self.frame.run_command(command, args, "context_menu")

    def menu_entries(self, node: rules.Node) -> list[tuple[str, str, dict[str, Any]] | None]:
        """The context menu of ``node``: ``(caption, command, args)``, None = separator."""
        from untitled3000.core.when import WhenError, compile_when

        key = self.view.key
        keys = dict(self.frame.context_keys())
        keys["tree_view"] = key
        keys["tree_item_context"] = node.context
        groups: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
        registry = self.frame.app.registry
        for entry in self.view.menu():
            if entry.when:
                try:
                    if not compile_when(entry.when)(keys):
                        continue
                except WhenError:
                    continue
            info = registry.get(entry.command)
            caption = entry.caption or (info.title if info and info.title else entry.command)
            args = {**dict(entry.args), "item": node.payload(key)}
            groups.setdefault(entry.group, []).append((caption, entry.command, args))
        out: list[tuple[str, str, dict[str, Any]] | None] = []
        for rows in groups.values():
            if out:
                out.append(None)
            out.extend(rows)
        return out


# == the plugin's view ========================================================================
class PluginTreeView(Visibility, api.TreeView):
    def __init__(
        self,
        rt: PluginRuntime,
        view_id: str,
        *,
        ui: PluginUI,
        title: str,
        provider: api.TreeDataProvider,
        placement: str,
        show_filter: bool,
        menu: bool,
        width: int | None = None,
    ) -> None:
        super().__init__(rt, f"{rt.name}.{view_id}")
        self.ui = ui
        self._title = title
        self.provider = provider
        self.placement = placement
        self.width = width  # DIP, the first width of a side pane (API 1.10.0)
        self.show_filter = show_filter
        self.menu_entry = menu  # False: declared, the host has its View menu entry
        self.name = pane_name(self.key)
        self.message: str | None = None
        self.model = rules.TreeModel(self._load, self._changed)
        self._panels: list[tuple[MainFrame, TreePanel, Disposable]] = []
        self._futures: set[concurrent.futures.Future[Any]] = set()
        self._warned: set[str] = set()
        self.forget: Callable[[], None] | None = None  # out of the registry (TreeViews)
        self._refreshing: dict[str | None, list[PendingResult[None]]] = {}  # refresh() results

    # -- windows -------------------------------------------------------------------------------
    def attach(self, frame: MainFrame) -> None:
        from untitled3000.core.plugin_manifest import MenuContribution

        if self.disposed or any(f is frame for f, _p, _d in self._panels):
            return
        panel = TreePanel(frame, self, self.ui.tree_state(frame, self.key))
        panel.Hide()
        panel.apply_theme(self.rt.host.app.theme)
        spec = plugin_pane_spec(frame, self.name, self._title, self.placement, self.width)

        def shown() -> None:
            if panel:
                panel.start()

        frame.ext.add_pane(spec, panel, on_shown=shown)
        layout = frame.ext.on_layout_change(self._visibility_changed)
        panel.Bind(wx.EVT_SHOW, self._on_show_event)
        frame.Bind(wx.EVT_ICONIZE, self._on_iconize)
        menus: list[Disposable] = []
        if self.menu_entry:
            menus.append(
                frame.ext.add_menu(
                    [
                        MenuContribution(
                            "View", "plugins.toggle_pane", {"pane": self.key}, self._title
                        )
                    ]
                )
            )
        theme = frame.ext.on_theme(lambda t: panel.apply_theme(t) if panel else None)

        def undo() -> None:
            for m in menus:
                m.dispose()
            theme.dispose()
            layout.dispose()
            if frame:
                frame.Unbind(wx.EVT_ICONIZE, handler=self._on_iconize)

        self._panels.append((frame, panel, Disposable(undo)))
        if frame.panes.is_shown(self.name):  # the saved layout shows it
            self.rt.host.app.dispatcher.post(shown)

    def _live(self) -> list[tuple[MainFrame, TreePanel, Disposable]]:
        self._panels = [(f, p, d) for f, p, d in self._panels if f and p]
        return self._panels

    def panel_in(self, frame: MainFrame | None) -> TreePanel | None:
        return next((p for f, p, _d in self._live() if f is frame), None)

    def states_of(self, frame: MainFrame) -> dict[str, Any] | None:
        panel = self.panel_in(frame)
        return panel.state_json() if panel is not None else None

    def restore(self, frame: MainFrame, state: rules.TreeState) -> None:
        panel = self.panel_in(frame)
        if panel is not None:
            panel.reset_state(state)

    # -- loading -------------------------------------------------------------------------------
    def _load(self, parent: rules.Node | None, gen: int) -> None:
        pid = parent.id if parent is not None else None
        if self.disposed or self.rt.stopped:
            return
        try:
            result = self.provider.children(parent.item if parent is not None else None)
        except (Exception, SystemExit) as e:  # sys.exit() in a plugin
            self._failed(pid, gen, e)
            return
        if not inspect.isawaitable(result):
            self._arrived(pid, gen, result)
            return
        coro = result if inspect.iscoroutine(result) else _wrap(result)
        app = self.rt.host.app
        try:
            fut = run_async(
                app.runtime,
                app.dispatcher,
                coro,
                on_done=lambda r: self._arrived(pid, gen, r),
                on_error=lambda e: self._failed(pid, gen, e),
            )
        except RuntimeError as e:  # the loop is gone (shutting down)
            if inspect.iscoroutine(coro):
                coro.close()
            self._failed(pid, gen, e)
            return
        self._futures.add(fut)
        fut.add_done_callback(self._futures.discard)

    def _arrived(self, parent: str | None, gen: int, result: Any) -> None:
        if self.disposed or self.rt.stopped:
            return
        try:
            self.model.arrived(parent, gen, result)
        except (TypeError, ValueError) as e:
            where = f"children of {parent!r}" if parent is not None else "top-level items"
            self.rt.host.log.write(self.rt.name, "error", f"tree view {self.key}: {where}: {e}")
        for item_id in self.model.duplicates:
            if item_id not in self._warned:
                self._warned.add(item_id)
                self.rt.host.log.write(
                    self.rt.name,
                    "warning",
                    f"tree view {self.key}: the id {item_id!r} is used twice (ids must be "
                    "unique in the whole view)",
                )
        self.model.duplicates.clear()

    def _failed(self, parent: str | None, gen: int, exc: BaseException) -> None:
        if self.disposed or self.rt.stopped:
            return
        if self.model.failed(parent, gen, _message(exc)):
            self.rt.host.report(self.rt.record, f"tree view {self.key}: children failed", exc)

    def _changed(self, parent: str | None) -> None:
        def tell() -> None:
            if self.disposed:
                return
            try:
                for _f, panel, _d in self._live():
                    panel.level_changed(parent)
            finally:  # a refresh() always ends
                for pending in self._refreshing.pop(parent, []):
                    if not pending.done:
                        pending.set_result(None)

        self.rt.host.app.dispatcher.post_latest(("u3k-tree", id(self), parent), tell)

    # -- the plugin's hooks --------------------------------------------------------------------
    def call(self, hook: str, node: rules.Node) -> None:
        fn = getattr(self.provider, hook, None)
        if callable(fn):
            self.rt.guard(f"tree view {self.key} {hook}", fn, node.item)

    def selected(self, node: rules.Node | None) -> None:
        if node is not None:
            self.call("on_select", node)

    def menu(self) -> list[ContextMenuEntry]:
        return self.rt.host.contributions.tree_menu(self.key)

    # -- api.TreeView --------------------------------------------------------------------------
    @property
    def id(self) -> str:
        return self.key

    @property
    def title(self) -> str:
        return self._title

    @title.setter
    def title(self, value: str) -> None:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("a tree view needs a non-empty title")
        self._title = value.strip()
        for frame, _panel, _d in self._live():
            info = frame.panes.pane(self.name)
            if info.IsOk():
                info.Caption(self._title)
                frame.panes.update()

    def refresh(self, item: api.TreeItem | str | None = None) -> api.Pending[None]:
        item_id = _item_id(item)
        pending: PendingResult[None] = PendingResult(self.rt, f"tree view {self.key} refresh")
        loaded = item_id is None or self.model.node(item_id) is not None
        if self.disposed or not loaded or not self.model.refresh(item_id):
            pending.set_result(None)  # nothing loaded: nothing to wait for
        else:
            self._refreshing.setdefault(item_id, []).append(pending)
        return pending

    def reveal(
        self, item: api.TreeItem | str | Sequence[str], *, select: bool = True, expand: bool = True
    ) -> api.Pending[api.TreeItem | None]:
        pending: PendingResult[api.TreeItem | None] = PendingResult(
            self.rt, f"tree view {self.key} reveal"
        )
        if isinstance(item, list | tuple):
            path = list(item)
            if not path or not all(isinstance(p, str) and p for p in path):
                raise TypeError("a path must be a non-empty list of item ids")
        else:
            item_id = _item_id(item)
            assert item_id is not None
            path = self.model.path_to(item_id) or []
        frame = self.rt.host.app.active_window()
        panel = self.panel_in(frame) if frame is not None and path else None
        if frame is None or panel is None or self.disposed:
            pending.set_result(None)
            return pending
        if not frame.panes.is_shown(self.name):
            self.show(frame, True)

        def done(node: rules.Node | None) -> None:
            pending.set_result(node.item if node is not None else None)

        panel.reveal(path, select=bool(select), expand=bool(expand), done=done)
        return pending

    @property
    def selection(self) -> api.TreeItem | None:
        panel = self.panel_in(self.rt.host.app.active_window())
        node = panel.selected() if panel is not None else None
        return node.item if node is not None else None

    def set_message(self, text: str | None) -> None:
        if text is not None and not isinstance(text, str):
            raise TypeError(f"the message must be a str or None, not {type(text).__name__}")
        self.message = text or None
        for _f, panel, _d in self._live():
            panel.set_message(self.message)

    def focus(self) -> None:
        frame = self.rt.host.app.active_window()
        if frame is None or self.disposed:
            return
        self.show(frame, True)
        panel = self.panel_in(frame)
        if panel is not None:
            panel.start()
            panel.tree.SetFocus()

    @property
    def visible(self) -> bool:
        return any(
            f.panes.is_shown(self.name) and p.IsShownOnScreen() and not f.IsIconized()
            for f, p, _d in self._live()
        )

    # -- the editor's side ---------------------------------------------------------------------
    def show(self, frame: MainFrame, on: bool) -> None:
        frame.panes.show(self.name, on)
        frame.after_layout_change()

    def toggle(self, frame: MainFrame) -> None:
        self.show(frame, not frame.panes.is_shown(self.name))

    def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed = True
        self._visible_handlers.clear()
        for fut in list(self._futures):
            fut.cancel()
        self._futures.clear()
        for waiting in self._refreshing.values():
            for pending in waiting:
                pending.set_result(None)
        self._refreshing.clear()
        panels, self._panels = self._panels, []
        for frame, panel, group in panels:
            if frame:
                if panel:
                    self.ui.keep_tree_state(frame, self.key, panel.state_json())
                    panel.closing = True
                group.dispose()
                frame.ext.remove_pane(self.name)
        self.model.clear()
        if self.forget is not None:
            self.forget()


# == every view ===============================================================================
class TreeViews:
    """Every plugin tree view (``host.ui.trees``)."""

    def __init__(self, host: PluginHost, ui: PluginUI) -> None:
        self.host = host
        self.ui = ui
        self.views: dict[str, PluginTreeView] = {}

    def install(self, frame: MainFrame) -> None:
        for view in list(self.views.values()):
            view.attach(frame)

    def create(
        self,
        rt: PluginRuntime,
        view_id: str,
        *,
        title: str | None = None,
        provider: api.TreeDataProvider,
        placement: str | None = None,
        show_filter: bool = False,
        width: int | None = None,
    ) -> PluginTreeView:
        if rt.stopped:
            raise RuntimeError("the plugin has stopped")
        if not web_rules.valid_pane_id(view_id):
            raise ValueError(f"tree view id {view_id!r}: use lower case letters, digits and _")
        if not callable(getattr(provider, "children", None)):
            raise TypeError("provider must be an api.TreeDataProvider (with a children method)")
        if not isinstance(show_filter, bool):
            raise TypeError(f"show_filter must be True or False, not {type(show_filter).__name__}")
        key = f"{rt.name}.{view_id}"
        manifest: Any = rt.record.manifest
        find = getattr(manifest, "tree_view", None)
        declared = find(view_id) if find is not None else None
        if declared is not None:
            title = declared.title if title is None else title
            placement = declared.placement if placement is None else placement
            width = declared.width if width is None else width
        width = check_pane_width(width)
        placement = "left" if placement is None else placement
        if not isinstance(title, str) or not title.strip():
            raise ValueError("a tree view needs a title")
        if placement not in PANE_SIZES:
            raise ValueError(f'placement must be "left", "right" or "bottom", not {placement!r}')
        if key in self.views:
            raise ValueError(f"tree view {view_id!r} exists already")
        if key in self.ui.web_pane_keys():
            raise ValueError(f"{view_id!r} is the id of a web pane of the plugin")
        view = PluginTreeView(
            rt,
            view_id,
            ui=self.ui,
            title=title.strip(),
            provider=provider,
            placement=placement,
            show_filter=show_filter,
            menu=declared is None,
            width=width,
        )
        self.views[key] = view

        def forget() -> None:
            if self.views.get(key) is view:
                del self.views[key]

        view.forget = forget
        rt.subscriptions.add(Disposable(view.dispose))
        for frame in self.host.app.windows:
            if frame:
                view.attach(frame)
        return view

    def check_declared(self, rt: PluginRuntime) -> None:
        """Right after ``activate``: a declared tree view the plugin did not make is a
        mistake of the plugin (the editor cannot make it without a provider)."""
        manifest: Any = rt.record.manifest
        for t in getattr(manifest, "tree_views", ()):
            if not rt.stopped and f"{rt.name}.{t.id}" not in self.views:
                self.host.log.write(
                    rt.name,
                    "error",
                    f"declared tree view {t.id!r} was not made in activate "
                    "(ctx.tree_view(...) with its provider)",
                )

    def toggle(self, frame: MainFrame, key: str) -> bool:
        view = self.views.get(key)
        if view is None:
            return False
        view.toggle(frame)
        return True

    def titles(self) -> list[tuple[str, str]]:
        return [(k, v.title) for k, v in self.views.items()]

    def states_of(self, frame: MainFrame) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, view in self.views.items():
            state = view.states_of(frame)
            if state is not None:
                out[key] = state
        return out

    def restore(self, frame: MainFrame, states: dict[str, Any]) -> None:
        for key, view in self.views.items():
            view.restore(frame, rules.TreeState.from_json(states.get(key)))
