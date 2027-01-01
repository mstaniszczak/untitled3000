"""The Git Log pane (``git_log``, dockable / floating like every pane): the ref tree on the
left, the filter row and the commit list in the middle, the details of the selected commit
(with its changed files) on the right. All state lives in
:class:`~untitled3000.ui.git.log_controller.GitLogController`; this module only shows it.

The controls are created the first time the pane is shown (startup budget).
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, cast

import wx

from untitled3000.core.theme import Theme
from untitled3000.services.git import RefNode
from untitled3000.services.git.history import FAVORITES_PATH
from untitled3000.services.git.logview import absolute_date, ref_badges, selected_refs
from untitled3000.ui.deferred import later_alive, post_alive
from untitled3000.ui.editor.styling import colour
from untitled3000.ui.git.log_actions import PICK_NAMES, operation_of
from untitled3000.ui.git.log_controller import PANE, CommitDetails, GitLogController, ViewFilters
from untitled3000.ui.git.log_list import CommitListPanel

if TYPE_CHECKING:
    from untitled3000.core.async_bridge import Cancellable
    from untitled3000.services.git import ChangedFile, LogRow
    from untitled3000.ui.main_frame import MainFrame

FILTER_DELAY = 0.35  # s after the last key in a filter box
SEARCH_DELAY = 0.15  # s after the last key in the ref search box
SEARCH_SHOW_MAX = 200  # refs a search lists; the rest is "N more"
SEARCH_EXPAND_MAX = 100  # a search with more matches than this leaves its folders closed
REBUILD_ABOVE = 150  # ref nodes added + removed at once from which the tree is built anew
REF_DELAY = 0.2  # s after the last change of the ref selection
_STATUS_TEXT = {"A": "A", "M": "M", "D": "D", "R": "R", "C": "C", "T": "T"}
STATUS_EVERY = 0.25  # s between status label updates while loading
MAX_FILES = 3000  # changed files listed (a huge commit): the rest is summarised


def _node_paths(nodes: list[RefNode]) -> set[str]:
    out: set[str] = set()
    stack = list(nodes)
    while stack:
        n = stack.pop()
        out.add(n.path)
        stack.extend(n.children)
    return out


class GitLogPane(wx.Panel):
    def __init__(self, parent: wx.Window, frame: MainFrame) -> None:
        super().__init__(parent)
        self.frame = frame
        self._built = False
        self._head_item: Any = None
        self._theme: Theme | None = None
        self._timer: Cancellable | None = None
        self._ref_timer: Cancellable | None = None
        self._search_timer: Cancellable | None = None
        self._all_nodes: list[RefNode] = []
        self._expand_found = True
        self._shown_paths: set[str] = set()  # the ref nodes the tree shows (their paths)
        self._ref_query = ""  # the text of the ref search box that the tree shows
        self._status_time = 0.0
        self._syncing = False  # widgets are being set from the controller: no events
        self._details: CommitDetails | None = None
        self._files: list[ChangedFile] = []
        self.controller = GitLogController(frame, self)

    @property
    def built(self) -> bool:
        return self._built

    @property
    def active(self) -> bool:
        """The pane is built and shown (a hidden pane does not follow the repository)."""
        return self._built and self.frame.panes.is_shown(PANE)

    # -- building -----------------------------------------------------------------------
    def ensure_built(self) -> None:
        if self._built:
            return
        self._built = True
        self.Freeze()
        sc = self.FromDIP
        # filter row
        self.text = wx.SearchCtrl(self, style=wx.TE_PROCESS_ENTER)
        self.text.SetDescriptiveText("Message or hash")
        self.text.ShowCancelButton(True)
        self.text.SetToolTip("Search the commit messages; a hash jumps to that commit")
        self.match_case = wx.ToggleButton(self, label="Aa", style=wx.BU_EXACTFIT)
        self.match_case.SetToolTip("Match case")
        self.regex = wx.ToggleButton(self, label=".*", style=wx.BU_EXACTFIT)
        self.regex.SetToolTip("Regular expression (text and author)")
        self.author = wx.SearchCtrl(self, size=sc(wx.Size(140, -1)), style=wx.TE_PROCESS_ENTER)
        self.author.SetDescriptiveText("Author")
        self.author.ShowCancelButton(True)
        self.since = wx.SearchCtrl(self, size=sc(wx.Size(170, -1)), style=wx.TE_PROCESS_ENTER)
        self.since.SetDescriptiveText("Since (2026-12-01, 2 weeks ago)")
        self.since.ShowCancelButton(True)
        self.since.SetToolTip("Only commits after this date: 2026-12-01, '2 weeks ago', yesterday")
        self.until = wx.SearchCtrl(self, size=sc(wx.Size(170, -1)), style=wx.TE_PROCESS_ENTER)
        self.until.SetDescriptiveText("Until (2026-12-31, yesterday)")
        self.until.ShowCancelButton(True)
        self.until.SetToolTip("Only commits before this date: 2026-12-31, '1 month ago', yesterday")
        self.all_branches = wx.ToggleButton(self, label="All branches")
        self.all_branches.SetToolTip("Show every branch, not only the selected refs")
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(self.text, 3, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, sc(4))
        row.Add(self.match_case, 0, wx.RIGHT, sc(2))
        row.Add(self.regex, 0, wx.RIGHT, sc(6))
        row.Add(self.author, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, sc(6))
        row.Add(self.all_branches, 0)
        dates = wx.BoxSizer(wx.HORIZONTAL)
        dates.Add(self.since, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, sc(6))
        dates.Add(self.until, 1, wx.ALIGN_CENTER_VERTICAL)
        self.chips = wx.WrapSizer(wx.HORIZONTAL)
        self.error = wx.StaticText(self, label="")
        self.error.SetForegroundColour(wx.Colour(215, 58, 73))
        self.error.Hide()
        # the three columns
        self.main_split = wx.SplitterWindow(self, style=wx.SP_LIVE_UPDATE | wx.SP_3DSASH)
        self.main_split.SetMinimumPaneSize(sc(80))
        self.main_split.SetSashGravity(0.0)
        self.left = wx.Panel(self.main_split)
        self.ref_search = wx.SearchCtrl(self.left, style=wx.TE_PROCESS_ENTER)
        self.ref_search.SetDescriptiveText("Find a branch or tag")
        self.ref_search.ShowCancelButton(True)
        self.ref_search.SetToolTip("Narrow the ref tree to names containing this text (Esc clears)")
        self.tree = wx.TreeCtrl(
            self.left,
            style=wx.TR_HIDE_ROOT
            | wx.TR_HAS_BUTTONS
            | wx.TR_MULTIPLE
            | wx.TR_NO_LINES
            | wx.BORDER_NONE,
        )
        self.right_split = wx.SplitterWindow(
            self.main_split, style=wx.SP_LIVE_UPDATE | wx.SP_3DSASH
        )
        self.right_split.SetMinimumPaneSize(sc(120))
        self.right_split.SetSashGravity(1.0)
        self.list_panel = CommitListPanel(self.right_split)
        self.list = self.list_panel.list
        self.list.max_lanes = self.controller.max_lanes
        self.details = _Details(self.right_split, self)
        self.right_split.SplitVertically(self.list_panel, self.details, -sc(340))
        left_sizer = wx.BoxSizer(wx.VERTICAL)
        left_sizer.Add(self.ref_search, 0, wx.EXPAND | wx.BOTTOM, sc(2))
        self.found = wx.TreeCtrl(self.left, style=self.tree.GetWindowStyle())
        self.found.Hide()  # the result of a ref search; the full tree stays as it was
        left_sizer.Add(self.tree, 1, wx.EXPAND)
        left_sizer.Add(self.found, 1, wx.EXPAND)
        self.left.SetSizer(left_sizer)
        self.main_split.SplitVertically(self.left, self.right_split, sc(200))
        self.status = wx.StaticText(self, label="")
        # a cherry-pick / revert that stopped (conflicts): the way on, shown only then
        self.banner = wx.Panel(self)
        self.banner_text = wx.StaticText(self.banner, label="")
        self.banner_continue = wx.Button(self.banner, label="Continue", style=wx.BU_EXACTFIT)
        self.banner_abort = wx.Button(self.banner, label="Abort", style=wx.BU_EXACTFIT)
        banner_row = wx.BoxSizer(wx.HORIZONTAL)
        banner_row.Add(self.banner_text, 1, wx.ALIGN_CENTER_VERTICAL | wx.ALL, sc(4))
        banner_row.Add(self.banner_continue, 0, wx.ALL, sc(3))
        banner_row.Add(self.banner_abort, 0, wx.ALL, sc(3))
        self.banner.SetSizer(banner_row)
        self.banner.SetBackgroundColour(wx.Colour(255, 244, 206))
        self.banner.SetForegroundColour(wx.Colour(60, 45, 0))
        self.banner.Hide()
        top = wx.BoxSizer(wx.VERTICAL)
        top.Add(row, 0, wx.EXPAND | wx.ALL, sc(4))
        top.Add(dates, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, sc(4))
        top.Add(self.chips, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, sc(4))
        top.Add(self.error, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, sc(6))
        top.Add(self.banner, 0, wx.EXPAND)
        top.Add(self.main_split, 1, wx.EXPAND)
        top.Add(self.status, 0, wx.EXPAND | wx.ALL, sc(3))
        self.SetSizer(top)
        # events
        self.text.Bind(wx.EVT_TEXT, self._on_filter_text)
        for ctrl in (self.text, self.author, self.since, self.until):
            ctrl.Bind(wx.EVT_TEXT, self._on_filter_text)
            ctrl.Bind(wx.EVT_TEXT_ENTER, lambda e: self._apply_filters())
            ctrl.Bind(wx.EVT_SEARCH_CANCEL, self._on_cancel_search)
        for b in (self.match_case, self.regex, self.all_branches):
            b.Bind(wx.EVT_TOGGLEBUTTON, lambda e: self._apply_filters())
        for t in (self.tree, self.found):
            t.Bind(wx.EVT_TREE_SEL_CHANGED, self._on_ref_selection)
            t.Bind(wx.EVT_TREE_ITEM_MENU, self._on_tree_menu)
        self.ref_search.Bind(wx.EVT_TEXT, self._on_ref_search)
        self.ref_search.Bind(wx.EVT_SEARCH_CANCEL, lambda e: self.clear_ref_search())
        self.ref_search.Bind(wx.EVT_CHAR_HOOK, self._on_ref_search_key)
        self.banner_continue.Bind(wx.EVT_BUTTON, lambda e: self._banner_command("continue"))
        self.banner_abort.Bind(wx.EVT_BUTTON, lambda e: self._banner_command("abort"))
        self.list.on_select = self._on_select
        self.list.on_activate = lambda row: self.activate_selected()
        self.list.on_context = self._on_context
        self.list.on_load_more = self.controller.load_more
        self.list_panel.on_widths_changed = self.controller.save_widths
        self.controller.load_widths_async(lambda saved: self.list_panel.set_widths(*saved))
        self.Layout()
        self.Thaw()
        if self._theme is not None:
            self.apply_theme(self._theme)
        self.refs_changed()
        self.filters_changed()
        self.status_changed()
        self.operation_changed()

    # -- theme ----------------------------------------------------------------------------
    def apply_theme(self, theme: Theme) -> None:
        self._theme = theme
        if not self._built:
            return
        bg = colour(theme.color("chrome_background", theme.color("background")))
        fg = colour(theme.color("chrome_foreground", theme.color("foreground")))
        tree_bg = colour(
            theme.color("sidebar_background", theme.color("chrome_background", "#000000"))
        )
        self.SetBackgroundColour(bg)
        for w in (self.status,):
            w.SetBackgroundColour(bg)
            w.SetForegroundColour(fg)
        self.left.SetBackgroundColour(tree_bg)
        for t in (self.tree, self.found):
            t.SetBackgroundColour(tree_bg)
            t.SetForegroundColour(
                colour(theme.color("sidebar_foreground", theme.color("foreground")))
            )
        self.list.apply_theme(theme)
        self.details.apply_theme(theme, bg, fg)
        self.Refresh()

    # -- controller → pane ------------------------------------------------------------------
    def reset(self) -> None:
        if not self._built:
            return
        self.list.set_model(None)
        self.list.set_message("")
        self.details.show(None)
        self.refs_changed()
        self.filters_changed()
        self.status_changed()

    def filters_changed(self) -> None:
        """Set the widgets from the controller's filters (an open of another repository, a
        Show History)."""
        if not self._built:
            return
        f = self.controller.filters
        self._syncing = True
        try:
            self.text.ChangeValue(f.text)
            self.author.ChangeValue(f.author)
            self.since.ChangeValue(f.since)
            self.until.ChangeValue(f.until)
            self.match_case.SetValue(f.match_case)
            self.regex.SetValue(f.regex)
            self.all_branches.SetValue(f.all_branches)
            self._rebuild_chips(f.paths)
        finally:
            self._syncing = False
        self.show_filter_error("")
        self._select_refs(f.refs)

    def _rebuild_chips(self, paths: tuple[str, ...]) -> None:
        had = not self.chips.IsEmpty()
        if not had and not paths:
            return  # nothing to show, nothing to lay out again
        self.chips.Clear(True)
        for p in paths:
            b = wx.Button(self, label=f"{p}  \u00d7", style=wx.BU_EXACTFIT)
            b.SetToolTip("Remove this path from the filter")
            b.Bind(wx.EVT_BUTTON, lambda e, path=p: self._remove_path(path))
            self.chips.Add(b, 0, wx.RIGHT | wx.BOTTOM, self.FromDIP(3))
        self.Layout()

    def _remove_path(self, path: str) -> None:
        f = self.controller.filters
        paths = tuple(p for p in f.paths if p != path)
        self.controller.set_filters(self._replace(f, paths=paths, follow=False))
        self.filters_changed()

    @staticmethod
    def _replace(f: ViewFilters, **kw: Any) -> ViewFilters:
        import dataclasses

        return dataclasses.replace(f, **kw)

    def show_filter_error(self, text: str) -> None:
        if not self._built:
            return
        if text == self.error.GetLabel() and self.error.IsShown() == bool(text):
            return  # nothing changed: no layout pass
        self.error.SetLabel(text)
        self.error.Show(bool(text))
        self.Layout()

    def model_replaced(self, keep_oid: str | None, *, keep_scroll: bool = False) -> None:
        if not self._built:
            return
        top = self.list.top_oid() if keep_scroll else None
        self.list.max_lanes = self.controller.max_lanes
        self.list.set_model(self.controller.model, keep_oid=keep_oid)
        if top is not None:
            self.list.scroll_to_oid(top)
        if keep_oid is not None and self.list.selected_oid() is None:
            self.controller.select(None)
            self.details.show(None)
        self._update_message()

    def rows_added(self) -> None:
        if self._built:
            self.list.rows_added()
            self._update_message()

    def select_commit(self, oid: str) -> None:
        if self._built and self.list.select_oid(oid):
            self.list.SetFocus()

    def status_changed(self) -> None:
        if not self._built:
            return
        c = self.controller
        now = time.monotonic()
        if c.loading and now - self._status_time < STATUS_EVERY and not c.error:
            return  # a load in progress: the label (and its layout) at most 4 times a second
        self._status_time = now
        m = c.model
        n = len(m) if m is not None else 0
        if c.error:
            text = f"git log failed: {c.error}"
        elif c.loading:
            text = f"Loading\u2026 {n} commits"
        elif m is not None and m.truncated:
            text = f"{n} commits (limit reached: choose \u201cLoad more\u201d at the end)"
        elif c.state is None:
            text = ""
        else:
            text = f"{n} commits" if n != 1 else "1 commit"
        if c.state is not None:
            text = f"{c.state.name}: {text}" if text else c.state.name
        self.status.SetLabel(text)
        if c.error:
            self.show_filter_error(c.error)
        elif self.error.IsShown():
            self.show_filter_error("")
        self._update_message()

    def operation_changed(self) -> None:
        """Show or hide the banner of a cherry-pick / revert in progress."""
        if not self._built:
            return
        op = operation_of(self.controller.state)
        if op not in PICK_NAMES:
            if self.banner.IsShown():
                self.banner.Hide()
                self.Layout()
            return
        name = PICK_NAMES[str(op)]
        self.banner_text.SetLabel(
            f"{name} in progress \u2014 resolve the conflicts, then Continue or Abort"
        )
        if not self.banner.IsShown():
            self.banner.Show()
        self.Layout()

    def _banner_command(self, what: str) -> None:
        op = operation_of(self.controller.state)
        if op in PICK_NAMES:
            post_alive(
                self.frame.app.dispatcher,
                self,
                self.frame.run_command,
                f"git.{op}_{what}",
                None,
                "banner",
            )

    def _update_message(self) -> None:
        c = self.controller
        m = c.model
        if m is not None and len(m):
            self.list.set_message("")
        elif c.error:
            self.list.set_message(c.error)
        elif c.loading:
            self.list.set_message("Loading\u2026")
        elif c.state is None:
            self.list.set_message("Open a project inside a git repository to see its history")
        else:
            self.list.set_message("No commits match")

    # -- ref tree -----------------------------------------------------------------------
    @property
    def active_tree(self) -> wx.TreeCtrl:
        """The tree on screen: the full one, or the result of a ref search."""
        return self.found if self._ref_query else self.tree

    def refs_changed(self) -> None:
        """Bring the ref trees up to date with the controller's snapshot **in place**: items of
        refs that are still there stay (so do the expansion, the selection and the scroll
        position), new refs are inserted, vanished ones deleted. The full tree always holds
        every ref (a search only hides it, so clearing the search costs nothing); while a
        search is on, the result tree follows too."""
        if not self._built:
            return
        from untitled3000.services.git.history import favorites_node, group_refs

        snap = self.controller.refs
        self._syncing = True
        tree = self.tree
        tree.Freeze()
        try:
            root = tree.GetRootItem()
            if not root.IsOk():
                root = tree.AddRoot("")
            head_label = "HEAD"
            if snap is not None and snap.head_branch:
                head_label = f"HEAD ({snap.head_branch})"
            elif snap is not None and snap.detached:
                head_label = "HEAD (detached)"
            nodes = group_refs(snap.refs) if snap is not None else []
            if snap is not None:
                fav = favorites_node(snap.refs, self.controller.favorites)
                if fav is not None:
                    nodes.insert(0, fav)  # the starred refs on top
            self._all_nodes = nodes
            paths = _node_paths(nodes)
            if len(paths ^ self._shown_paths) > REBUILD_ABOVE:
                # a big change (3000 tags arrive): deleting and inserting item by item costs
                # ~0.5 ms each, a tree built from scratch only what it shows
                tree.DeleteAllItems()
                root = tree.AddRoot("")
                head = self._head_item = None
            self._shown_paths = paths
            head = self._head_item
            if head is None or not head.IsOk():
                head = self._head_item = tree.InsertItem(root, 0, head_label, data="HEAD")
                tree.SetItemBold(head, True)
            elif tree.GetItemText(head) != head_label:
                tree.SetItemText(head, head_label)
            current = snap.head_branch if snap is not None else None
            self._sync_nodes(tree, root, head, nodes, current, top=True)
            if self._ref_query:
                self._show_found(rebuild=False)
        finally:
            tree.Thaw()
            self._syncing = False
        self._restore_selection()

    def _restore_selection(self) -> None:
        """Select what the controller's filters say in the tree on screen (only when it
        differs: touching the selection moves the scroll position)."""
        want = set(self.controller.filters.refs)
        tree = self.active_tree
        if tree is self.tree:
            if not tree.GetSelections() or set(self._selected_ref_names(tree)) != want:
                self._select_refs(tuple(want))
        elif not tree.GetSelections():
            self._select_refs(tuple(want))

    def _show_found(self, *, rebuild: bool) -> None:
        """Fill the result tree with the refs matching the search (at most
        :data:`SEARCH_SHOW_MAX`, then a "N more" line). A new query builds it anew (a few
        hundred items), a refresh of the refs under the same query syncs in place, so folders
        the user closed stay closed."""
        from untitled3000.services.git.history import cap_refs, count_leaves, filter_refs

        found = self.found
        matches = filter_refs(self._all_nodes, self._ref_query)
        total = count_leaves(matches)
        nodes, more = cap_refs(matches, SEARCH_SHOW_MAX)
        if more:
            nodes.append(RefNode(f"\u2026 {more} more \u2014 refine the search", "more"))
        snap = self.controller.refs
        current = snap.head_branch if snap is not None else None
        found.Freeze()
        try:
            if rebuild or not found.GetRootItem().IsOk():
                found.DeleteAllItems()
                found.AddRoot("")
                self._expand_found = total <= SEARCH_EXPAND_MAX
            self._sync_nodes(found, found.GetRootItem(), 0, nodes, current, top=True)
        finally:
            found.Thaw()

    def _sync_nodes(
        self,
        tree: wx.TreeCtrl,
        parent: Any,
        after: Any,
        nodes: list[RefNode],
        current: str | None,
        *,
        top: bool,
    ) -> None:
        """Make the children of ``parent`` match ``nodes`` (``after``: the item the first one
        goes behind). Items are found by the node's unique path."""
        existing: dict[str, Any] = {}
        child, cookie = tree.GetFirstChild(parent)
        while child.IsOk():
            data = tree.GetItemData(child)
            if data != "HEAD" and data is not None:
                existing[data.path] = child
            child, cookie = tree.GetNextChild(parent, cookie)
        wanted = {n.path for n in nodes}
        for path, item in existing.items():
            if path not in wanted:
                tree.Delete(item)
        prev = after
        for node in nodes:
            item = existing.get(node.path)
            label = self._ref_label(node)
            if item is None:
                item = tree.InsertItem(parent, prev, label, data=node)
                new = True
            else:
                tree.SetItemData(item, node)
                if tree.GetItemText(item) != label:
                    tree.SetItemText(item, label)
                new = False
            if node.ref is not None and node.ref.kind == "branch":
                tree.SetItemBold(item, node.ref.name == current)
            if node.children:
                self._sync_nodes(tree, item, 0, node.children, current, top=False)
                if new and (top if tree is self.tree else self._expand_found):
                    tree.Expand(item)
            prev = item

    def _ref_label(self, node: RefNode) -> str:
        """The text of a ref item: a starred ref (outside the Favourites group) has a star."""
        ref = node.ref
        if (
            ref is not None
            and not node.path.startswith(FAVORITES_PATH + "/")
            and self.controller.is_favorite(ref.full)
        ):
            return f"\u2605 {node.name}"
        return node.name

    def single_selected_ref(self) -> str | None:
        """The full name of the one ref selected in the tree (None: none, or several)."""
        tree = self.active_tree
        nodes = [d for i in tree.GetSelections() if (d := tree.GetItemData(i)) != "HEAD"]
        if len(nodes) == 1 and nodes[0] is not None and nodes[0].ref is not None:
            return nodes[0].ref.full
        return None

    def _on_tree_menu(self, evt: wx.TreeEvent) -> None:
        tree = cast("wx.TreeCtrl", evt.GetEventObject())
        item = evt.GetItem()
        data = tree.GetItemData(item) if item.IsOk() else None
        if data is None or data == "HEAD" or data.ref is None:
            return
        full = data.ref.full
        menu = wx.Menu()
        label = (
            "Remove from Favourites" if self.controller.is_favorite(full) else "Add to Favourites"
        )
        self._menu_item(menu, label, "git.toggle_favorite_ref", {"ref": full})
        tree.PopupMenu(menu)
        menu.Destroy()

    def _walk(self, tree: wx.TreeCtrl | None = None) -> list[tuple[Any, Any]]:
        tree = tree or self.tree
        out: list[tuple[Any, Any]] = []

        def visit(item: Any) -> None:
            child, cookie = tree.GetFirstChild(item)
            while child.IsOk():
                out.append((child, tree.GetItemData(child)))
                visit(child)
                child, cookie = tree.GetNextChild(item, cookie)

        root = tree.GetRootItem()
        if root.IsOk():
            visit(root)
        return out

    def _select_refs(self, refs: tuple[str, ...]) -> None:
        """Select the items of the refs (``HEAD`` / full names) in the tree on screen; refs it
        does not show (hidden by a search) stay selected in the controller's filters."""
        tree = self.active_tree
        if not self._built or not tree.GetRootItem().IsOk():
            return
        self._syncing = True
        try:
            tree.UnselectAll()
            want = set(refs)
            for item, data in self._walk(tree):
                if data == "HEAD":
                    if "HEAD" in want:
                        tree.SelectItem(item)
                elif data is not None and data.ref is not None and data.ref.full in want:
                    tree.SelectItem(item)
                    tree.EnsureVisible(item)
        finally:
            self._syncing = False

    def _selected_ref_names(self, tree: wx.TreeCtrl | None = None) -> tuple[str, ...]:
        """The refs selected in ``tree`` (default: the one on screen); a folder stands for all
        refs below it. Empty when nothing is selected."""
        tree = tree or self.active_tree
        nodes: list[RefNode] = []
        head = False
        for item in tree.GetSelections():
            data = tree.GetItemData(item)
            if data == "HEAD":
                head = True
            elif data is not None:
                nodes.append(data)
        return selected_refs(nodes, head=head)

    def _merged_refs(self) -> tuple[str, ...]:
        """The ref selection for the filters: what the controller has, changed only by what
        the user can see. Refs hidden by a search stay selected; a ref shown and not selected
        is dropped."""
        old = self.controller.filters.refs
        selected = self._selected_ref_names()
        if not self._ref_query:
            return selected or ("HEAD",)
        shown = {d.ref.full for _i, d in self._walk(self.found) if d is not None and d.ref}
        out = [r for r in old if r not in shown]
        out += [r for r in selected if r not in out]
        return tuple(out) or ("HEAD",)

    def _on_ref_selection(self, evt: wx.TreeEvent) -> None:
        evt.Skip()
        if self._syncing:
            return
        if self._ref_timer is not None:
            self._ref_timer.cancel()
        self._ref_timer = later_alive(
            self.frame.app.dispatcher, REF_DELAY, self, self._apply_filters
        )

    # -- ref search -----------------------------------------------------------------------
    def _on_ref_search(self, evt: wx.CommandEvent) -> None:
        evt.Skip()
        if self._syncing:
            return
        if self._search_timer is not None:
            self._search_timer.cancel()
        self._search_timer = later_alive(
            self.frame.app.dispatcher, SEARCH_DELAY, self, self.apply_ref_search
        )

    def apply_ref_search(self) -> None:
        """Show only the refs matching the search box. The matches (at most
        :data:`SEARCH_SHOW_MAX`) go into a small tree of their own; the full tree is left
        alone and comes back at once when the search is cleared."""
        if self._search_timer is not None:
            self._search_timer.cancel()
            self._search_timer = None
        if not self._built:
            return
        query = self.ref_search.GetValue().strip()
        if query == self._ref_query:
            return
        had = bool(self._ref_query)
        self._ref_query = query
        self._syncing = True
        try:
            if query:
                self._show_found(rebuild=True)
            self.found.Show(bool(query))
            self.tree.Show(not query)
            self.left.Layout()
        finally:
            self._syncing = False
        if query != "" or had:
            self._select_refs(self.controller.filters.refs)

    def clear_ref_search(self) -> None:
        if not self._built:
            return
        self.ref_search.ChangeValue("")
        self.apply_ref_search()

    def _on_ref_search_key(self, evt: wx.KeyEvent) -> None:
        if evt.GetKeyCode() == wx.WXK_ESCAPE and self.ref_search.GetValue():
            self.clear_ref_search()
            return
        evt.Skip()

    # -- filters ------------------------------------------------------------------------
    def _on_filter_text(self, evt: wx.CommandEvent) -> None:
        evt.Skip()
        if self._syncing:
            return
        if self._timer is not None:
            self._timer.cancel()
        self._timer = later_alive(
            self.frame.app.dispatcher, FILTER_DELAY, self, self._apply_filters
        )

    def _on_cancel_search(self, evt: wx.CommandEvent) -> None:
        cast("wx.TextCtrl", evt.GetEventObject()).ChangeValue("")
        self._apply_filters()

    def _apply_filters(self) -> None:
        if not self._built or self._syncing:
            return
        for t in (self._timer, self._ref_timer):
            if t is not None:
                t.cancel()
        self._timer = self._ref_timer = None
        old = self.controller.filters
        new = ViewFilters(
            text=self.text.GetValue(),
            regex=self.regex.GetValue(),
            match_case=self.match_case.GetValue(),
            author=self.author.GetValue(),
            since=self.since.GetValue().strip(),
            until=self.until.GetValue().strip(),
            paths=old.paths,
            follow=old.follow,
            refs=self._merged_refs(),
            all_branches=self.all_branches.GetValue(),
        )
        if new == old:
            if self.error.IsShown() and not self.controller.error:
                self.show_filter_error("")  # back to the filters that run: the hint goes
            return
        err = self.controller.set_filters(new)
        self.show_filter_error(err or "")

    def activate_selected(self) -> None:
        """Enter in the list: the DIFF of the selected commit; on the "Load more" row, more."""
        if self.list.selected_row() is None and self.list.selection >= 0:
            self.controller.load_more()
        else:
            self.controller.open_commit_diff()

    # -- the list ----------------------------------------------------------------------
    def _on_select(self, row: LogRow | None) -> None:
        self.controller.select(row.oid if row is not None else None)

    def _on_context(self, row: LogRow, pos: wx.Point) -> None:
        menu = self.context_menu(row)
        self.list.PopupMenu(menu, self.list.ScreenToClient(pos))
        menu.Destroy()

    def context_menu(self, row: LogRow) -> wx.Menu:
        """The commit menu of ``row``; every entry runs a ``git.*`` command on that commit."""
        menu = wx.Menu()
        oid = {"oid": row.oid}
        entries: list[tuple[str, str, dict[str, Any]] | None] = [
            ("Copy Hash", "git.copy_commit_hash", {**oid, "short": False}),
            ("Copy Short Hash", "git.copy_commit_hash", {**oid, "short": True}),
            None,
            ("Checkout\u2026", "git.checkout_commit", oid),
            ("New Branch Here\u2026", "git.create_branch_at", oid),
            ("New Tag Here\u2026", "git.create_tag_at", oid),
            None,
            ("Cherry-Pick", "git.cherry_pick", oid),
            ("Revert", "git.revert_commit", oid),
        ]
        for entry in entries:
            if entry is None:
                menu.AppendSeparator()
            else:
                self._menu_item(menu, *entry)
        reset = wx.Menu()
        for label, mode in (
            ("Soft", "soft"),
            ("Mixed", "mixed"),
            ("Hard\u2026", "hard"),
        ):
            self._menu_item(reset, label, "git.reset_to_commit", {**oid, "mode": mode})
        menu.AppendSubMenu(reset, "Reset Here")
        menu.AppendSeparator()
        self._menu_item(menu, "Compare with Local\u2026", "git.compare_with_local", oid)
        return menu

    def _menu_item(self, menu: wx.Menu, label: str, command: str, args: dict[str, Any]) -> None:
        mi = menu.Append(wx.ID_ANY, label)
        menu.Bind(
            wx.EVT_MENU,
            lambda e: post_alive(
                self.frame.app.dispatcher,
                self,
                self.frame.run_command,
                command,
                args,
                "context_menu",
            ),
            mi,
        )

    def show_details(self, details: CommitDetails | None, fresh: bool = True) -> None:
        if self._built:
            self.details.show(details, fresh=fresh)

    def jump_to_parent(self, oid: str) -> None:
        if not self.list.select_oid(oid):
            self.controller.jump_to(oid)
        else:
            self.list.SetFocus()


class _Details(wx.Panel):
    """The right column: hash, people, parents, refs, message and the changed files."""

    def __init__(self, parent: wx.Window, pane: GitLogPane) -> None:
        super().__init__(parent)
        self.pane = pane
        sc = self.FromDIP
        self.hash = wx.TextCtrl(self, style=wx.TE_READONLY | wx.BORDER_NONE)
        self.copy = wx.Button(self, label="Copy", style=wx.BU_EXACTFIT)
        self.copy.SetToolTip("Copy the full hash")
        self.meta = wx.StaticText(self, label="")
        self.parents_row = wx.WrapSizer(wx.HORIZONTAL)
        self.parents_label = wx.StaticText(self, label="Parents:")
        self.refs = wx.StaticText(self, label="")
        self.message = wx.TextCtrl(
            self,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_RICH2 | wx.BORDER_THEME,
            size=wx.Size(-1, sc(50)),
        )
        self.files = wx.ListCtrl(self, style=wx.LC_REPORT | wx.LC_NO_HEADER | wx.LC_SINGLE_SEL)
        self.files.InsertColumn(0, "", width=sc(28))
        self.files.InsertColumn(1, "File", width=sc(280))
        self.files_label = wx.StaticText(self, label="Changed files")
        hrow = wx.BoxSizer(wx.HORIZONTAL)
        hrow.Add(self.hash, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, sc(4))
        hrow.Add(self.copy, 0)
        prow = wx.BoxSizer(wx.HORIZONTAL)
        prow.Add(self.parents_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, sc(4))
        prow.Add(self.parents_row, 1, wx.ALIGN_CENTER_VERTICAL)
        top = wx.BoxSizer(wx.VERTICAL)
        top.Add(hrow, 0, wx.EXPAND | wx.ALL, sc(4))
        top.Add(self.meta, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, sc(6))
        top.Add(prow, 0, wx.EXPAND | wx.ALL, sc(4))
        top.Add(self.refs, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, sc(6))
        top.Add(self.message, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, sc(4))
        top.Add(self.files_label, 0, wx.EXPAND | wx.ALL, sc(4))
        top.Add(self.files, 2, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, sc(4))
        self.SetSizer(top)
        self.copy.Bind(wx.EVT_BUTTON, self._on_copy)
        self.files.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._on_file_activated)
        self.files.Bind(wx.EVT_LEFT_UP, self._on_files_click)
        self._current: CommitDetails | None = None
        self._shown_oid = ""
        self.show(None)

    def apply_theme(self, theme: Theme, bg: wx.Colour, fg: wx.Colour) -> None:
        self.SetBackgroundColour(bg)
        ebg = colour(theme.color("background"))
        efg = colour(theme.color("foreground"))
        for w in (self.meta, self.parents_label, self.refs, self.files_label):
            w.SetBackgroundColour(bg)
            w.SetForegroundColour(fg)
        for w in (self.hash, self.message, self.files):
            w.SetBackgroundColour(ebg)
            w.SetForegroundColour(efg)

    def focus_files(self) -> None:
        if self.files.GetItemCount():
            self.files.SetFocus()
            if self.files.GetFirstSelected() < 0:
                self.files.Select(0)
                self.files.Focus(0)
        else:
            self.message.SetFocus()

    def show(self, details: CommitDetails | None, *, fresh: bool = True) -> None:
        self._current = details
        if details is None:
            self._clear()
            return
        row = details.row
        if fresh:
            self._shown_oid = row.oid
            self.hash.ChangeValue(row.oid)
            lines = [f"Author: {row.author} <{row.author_email}>  {absolute_date(row.author_time)}"]
            if (row.committer, row.committer_email, row.committer_time) != (
                row.author,
                row.author_email,
                row.author_time,
            ):
                lines.append(
                    f"Committer: {row.committer} <{row.committer_email}>  "
                    f"{absolute_date(row.committer_time)}"
                )
            self.meta.SetLabel("\n".join(lines))
            self._set_parents(row)
            shown, _more = ref_badges(row.refs, limit=99)
            names = [("HEAD" if r.kind == "head" else r.name) for r in shown]
            self.refs.SetLabel("Refs: " + ", ".join(names) if names else "")
            self.message.ChangeValue(row.subject)
            self.files.DeleteAllItems()
            self.files_label.SetLabel("Changed files (loading\u2026)")
        if details.message is not None:
            self.message.ChangeValue(details.message or row.subject)
        if details.files is not None:
            self._set_files(details.files, details.error)
        self.Layout()

    def _clear(self) -> None:
        self._shown_oid = ""
        self.hash.ChangeValue("")
        self.meta.SetLabel("")
        self._set_parents(None)
        self.refs.SetLabel("")
        self.message.ChangeValue("")
        self.files.DeleteAllItems()
        self.files_label.SetLabel("Select a commit to see its details")
        self.Layout()

    def _set_parents(self, row: LogRow | None) -> None:
        import wx.adv

        self.parents_row.Clear(True)
        parents = row.parents if row is not None else ()
        self.parents_label.Show(bool(parents))
        for p in parents:
            link = wx.adv.HyperlinkCtrl(self, label=p[:7], url="")
            link.SetToolTip(f"Go to {p}")
            link.Bind(wx.adv.EVT_HYPERLINK, lambda e, oid=p: self.pane.jump_to_parent(oid))
            self.parents_row.Add(link, 0, wx.RIGHT, self.FromDIP(6))

    def _set_files(self, files: list[ChangedFile], error: str) -> None:
        self.pane._files = files
        lst = self.files
        lst.Freeze()
        lst.DeleteAllItems()
        for f in files[:MAX_FILES]:
            i = lst.InsertItem(lst.GetItemCount(), _STATUS_TEXT.get(f.status, f.status))
            lst.SetItem(i, 1, f"{f.old_path} \u2192 {f.path}" if f.old_path else f.path)
        if len(files) > MAX_FILES:
            lst.InsertItem(lst.GetItemCount(), "")
            lst.SetItem(lst.GetItemCount() - 1, 1, f"\u2026 and {len(files) - MAX_FILES} more")
        lst.Thaw()
        label = f"Changed files ({len(files)})" if files else "Changed files: none"
        self.files_label.SetLabel(f"{label} \u2014 {error}" if error else label)

    def _on_copy(self, _evt: wx.CommandEvent) -> None:
        if self._shown_oid:
            self.pane.controller.copy_hash(self._shown_oid)

    def _open(self, index: int) -> None:
        files = self.pane._files
        if self._current is None or not 0 <= index < min(len(files), MAX_FILES):
            return
        self.pane.controller.open_file_diff(self._current.row.oid, files[index].path)

    def _on_file_activated(self, evt: wx.ListEvent) -> None:
        self._open(evt.GetIndex())

    def _on_files_click(self, evt: wx.MouseEvent) -> None:
        evt.Skip()
        index, _flags = self.files.HitTest(evt.GetPosition())
        if index >= 0:
            post_alive(self.pane.frame.app.dispatcher, self, self._open, index)
