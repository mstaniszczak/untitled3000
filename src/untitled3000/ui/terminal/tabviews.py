"""The views a terminal's tab can show in place of its console (``TabView``): the Agent
changes list of a Claude Code terminal is one. Part of the terminal manager
(docs/dev/terminal.md); :class:`~untitled3000.ui.terminal.manager.TerminalManager` keeps the
public methods and delegates here.

GUI thread only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from untitled3000.core.disposable import Disposable
from untitled3000.core.terminal_views import CONSOLE, shown_key, tab_labels
from untitled3000.ui.terminal.model import TabView, Terminal

if TYPE_CHECKING:
    from untitled3000.ui.terminal.manager import TerminalManager


class TabViews:
    """The registered tab views and which of them each terminal's tab shows. ``m`` is the
    manager it belongs to (terminals, pane, current terminal)."""

    def __init__(self, manager: TerminalManager) -> None:
        self.m = manager
        #: the views a tab can show in place of its console, by key (:meth:`add_tab_view`)
        self.tab_views: dict[str, TabView] = {}
        #: terminal id -> the key of the view its tab shows (absent: its console)
        self.tab_view_of: dict[str, str] = {}

    def add_tab_view(self, view: TabView) -> Disposable:
        """Offer ``view`` in the tabs of the terminals it applies to (see :class:`TabView`)."""
        self.tab_views[view.key] = view
        self.m.pane.add_extra(view.key, view.window)
        self.refresh_tab_views()

        def remove() -> None:
            if self.tab_views.get(view.key) is view:
                del self.tab_views[view.key]
                self.m.pane.remove_extra(view.key)
                self.refresh_tab_views()

        return Disposable(remove)

    def views_of(self, t: Terminal | None) -> list[TabView]:
        return [v for v in self.tab_views.values() if t is not None and v.applies(t)]

    def view_key(self, t: Terminal | None) -> str:
        """What ``t``'s tab shows: the key of one of its views, else the console."""
        if t is None:
            return CONSOLE
        return shown_key(self.tab_view_of.get(t.id), (v.key for v in self.views_of(t)))

    def tab_view_visible(self, key: str) -> bool:
        """The view ``key`` is on screen: the pane is shown and the current terminal's tab
        shows it."""
        return self.m.pane_shown() and self.view_key(self.m.current()) == key

    def refresh_tab_views(self) -> None:
        """Bring the pane's bottom tabs and its body in line with the current terminal (its
        views, the one shown, their labels); tell the views whose tab is on screen."""
        if self.m.closed or not self.m.pane:
            return
        cur = self.m.current()
        views = self.views_of(cur)
        key = self.view_key(cur)
        attention = cur is not None and any(
            v.console_mark is not None and v.console_mark(cur.id) for v in views
        )
        self.m.pane.show_views(tab_labels([(v.key, v.title()) for v in views], key, attention), key)
        if views and self.m.pane_shown():
            for view in views:
                if view.shown is not None:
                    view.shown()

    def show_tab_view(self, terminal_id: str, key: str, *, focus: bool = True) -> None:
        """Show the view ``key`` (or the console) in ``terminal_id``'s tab."""
        t = self.m.terminals.get(terminal_id)
        if t is None:
            return
        before = self.view_key(t)
        if key == CONSOLE:
            self.tab_view_of.pop(t.id, None)
        else:
            self.tab_view_of[t.id] = key
        after = self.view_key(t)
        if before != CONSOLE and after == CONSOLE:
            left = self.tab_views.get(before)
            if left is not None and left.left is not None:
                left.left(t.id)
        self.refresh_tab_views()
        if focus and t is self.m.current():
            self.m.focus()
