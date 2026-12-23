"""Plugin tree views in the real editor (Plugin API 1.3.0): a demo plugin ``sql`` (its runtime,
as ``activate`` would get it, with a manifest) shows a lazy database tree — top level at
once, tables from a coroutine (a *Loading…* row meanwhile), columns at once; refresh keeps
the rows, expansion and selection; the context menu follows ``contributes.menus`` and its
``when`` clauses; reveal walks a path of ids, loading the levels on the way; the state
goes into the window's session and comes back. The pure rules: tests/core/test_tree_view.py."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.ui.conftest import pump
from untitled3000 import api
from untitled3000.core.plugin_manifest import parse_manifest

pytestmark = pytest.mark.gui

KEY = "sql.databases"
PANE = "plugin.sql.databases"


class Databases(api.TreeDataProvider):
    """db1 / db2 at once; their tables from a coroutine; a table's columns at once."""

    def __init__(self) -> None:
        self.tables: dict[str, list[str]] = {"db1": ["users", "orders"], "db2": ["x"]}
        self.calls: list[str | None] = []
        self.selected: list[str] = []
        self.activated: list[str] = []
        self.expanded: list[str] = []
        self.broken: set[str] = set()

    def children(self, parent: api.TreeItem | None) -> Any:
        pid = parent.id if parent is not None else None
        self.calls.append(pid)
        if pid in self.broken:
            raise RuntimeError("connection refused")
        if pid is None:
            return [
                api.TreeItem("db1", "db1", icon="database", collapsible=True, context="db"),
                api.TreeItem("db2", "db2", icon="database", collapsible=True, context="db"),
            ]
        if pid in self.tables:
            names = list(self.tables[pid])

            async def later() -> list[api.TreeItem]:
                await asyncio.sleep(0.05)
                return [
                    api.TreeItem(
                        f"{pid}/{t}",
                        t,
                        description=f"{len(t)} rows",
                        icon="table",
                        collapsible=True,
                        context="table",
                        data={"db": pid, "table": t},
                    )
                    for t in names
                ]

            return later()
        return [
            api.TreeItem(f"{pid}/id", "id", description="integer", icon="key"),
            api.TreeItem(f"{pid}/name", "name", description="text", icon="column"),
        ]

    def on_select(self, item: api.TreeItem) -> None:
        self.selected.append(item.id)

    def on_activate(self, item: api.TreeItem) -> None:
        self.activated.append(item.id)

    def on_expand(self, item: api.TreeItem) -> None:
        self.expanded.append(item.id)


MANIFEST = {
    "name": "sql",
    "version": "1.0.0",
    "entry": "main:activate",
    "contributes": {  # the commands: registered by the tests (no manifest stubs here)
        "tree_views": [{"id": "databases", "title": "Databases"}],
        "menus": {
            "tree/sql.databases": [
                {"command": "sql.new_query", "caption": "New Query", "args": {"limit": 5}},
                {
                    "command": "sql.drop_table",
                    "caption": "Drop Table…",
                    "when": "tree_item_context == 'table'",
                    "group": "danger",
                },
            ]
        },
    },
}


@pytest.fixture
def plugin(u3k: Any, tmp_path: Path) -> Iterator[Any]:
    """A running plugin ``sql`` with the manifest above (its runtime)."""
    from untitled3000.ui.plugins.host import PluginRecord
    from untitled3000.ui.plugins.wx_api import PluginRuntime

    host = u3k.app.plugins
    rec = PluginRecord("sql", tmp_path / "sql", builtin=False)
    rec.manifest = parse_manifest(MANIFEST)
    rec.contributed = True
    rec.state = "active"
    host.records["sql"] = rec
    rt = rec.runtime = PluginRuntime(host, rec)
    yield rt
    rt.dispose()
    host.records.pop("sql", None)


def _shown(frame: Any, view: Any) -> Any:
    """Show the view's pane; its tree in ``frame``."""
    assert frame.run_command("plugins.toggle_pane", {"pane": view.id})
    assert frame.panes.is_shown(PANE)
    panel = view.panel_in(frame)
    assert panel is not None
    assert pump(lambda: panel.shown_ids() == ["db1", "db2"])
    return panel


def _expand(panel: Any, item_id: str) -> None:
    panel.tree.Expand(panel.item_of(item_id))  # as the user does


def test_lazy_async_children_and_hooks(u3k: Any, plugin: Any) -> None:
    provider = Databases()
    view = plugin.tree_view("databases", provider=provider)
    assert view.id == KEY and view.title == "Databases"  # the manifest's title
    assert provider.calls == []  # nothing asked before the pane is shown
    panel = _shown(u3k, view)
    assert provider.calls == [None]
    assert panel.row_texts() == ["db1", "db2"]
    _expand(panel, "db1")
    assert panel.row_texts("db1") == ["Loading…"]
    assert pump(lambda: panel.shown_ids("db1") == ["db1/users", "db1/orders"])
    assert panel.row_texts("db1") == ["users — 5 rows", "orders — 6 rows"]
    assert provider.expanded == ["db1"]
    _expand(panel, "db1/users")  # columns: at once
    assert panel.shown_ids("db1/users") == ["db1/users/id", "db1/users/name"]
    # selection and activation reach the provider
    panel.tree.SelectItem(panel.item_of("db1/users/id"))
    assert provider.selected[-1] == "db1/users/id"
    assert view.selection is not None and view.selection.id == "db1/users/id"
    assert view.visible
    # the state of the window
    state = panel.state_json()
    assert set(state["expanded"]) == {"db1", "db1/users"} and state["selected"] == "db1/users/id"
    assert u3k.app.plugins.ui.tree_session(u3k)[KEY]["selected"] == "db1/users/id"
    from untitled3000.ui import workspace

    session, _buffers, _histories = workspace.capture(u3k)
    assert session.misc["tree_views"][KEY]["selected"] == "db1/users/id"


def test_refresh_keeps_expansion_and_selection(u3k: Any, plugin: Any) -> None:
    provider = Databases()
    view = plugin.tree_view("databases", provider=provider)
    panel = _shown(u3k, view)
    _expand(panel, "db1")
    assert pump(lambda: panel.shown_ids("db1") == ["db1/users", "db1/orders"])
    _expand(panel, "db1/users")
    users = panel.item_of("db1/users")
    panel.tree.SelectItem(panel.item_of("db1/users/name"))
    provider.tables["db1"] = ["audit", "users"]  # orders went, audit came
    provider.calls.clear()
    pending = view.refresh()
    assert not pending.done
    assert pump(lambda: pending.done)  # the top level is there; db1 (expanded) follows
    assert pump(lambda: panel.shown_ids("db1") == ["db1/audit", "db1/users"])
    assert panel.item_of("db1/users") == users  # the same row, still expanded
    assert panel.tree.IsExpanded(users)
    assert panel.shown_ids("db1/users") == ["db1/users/id", "db1/users/name"]
    assert panel.selected() is not None and panel.selected().id == "db1/users/name"
    # the expanded levels were asked again, the collapsed db2 was not
    assert pump(lambda: provider.calls == [None, "db1", "db1/users"])
    # refresh of one item, by id; an unknown id does nothing
    view.refresh("db1/users")
    assert provider.calls[-1] == "db1/users"
    assert view.refresh("nope").done  # not loaded: nothing to wait for
    with pytest.raises(TypeError):
        view.refresh(3)  # type: ignore[arg-type]


def test_errors_show_a_row_and_are_logged(u3k: Any, plugin: Any) -> None:
    provider = Databases()
    provider.broken.add("db1/users")
    view = plugin.tree_view("databases", provider=provider)
    panel = _shown(u3k, view)
    _expand(panel, "db1")
    assert pump(lambda: panel.shown_ids("db1") == ["db1/users", "db1/orders"])
    _expand(panel, "db1/users")
    assert pump(lambda: panel.row_texts("db1/users") == ["Error: connection refused"])
    log = u3k.app.plugins.log
    assert any("children failed" in e.message for e in log.entries)
    # expanding it again (after a collapse) tries again
    provider.broken.clear()
    panel.tree.Collapse(panel.item_of("db1/users"))
    _expand(panel, "db1/users")
    assert pump(lambda: panel.shown_ids("db1/users") == ["db1/users/id", "db1/users/name"])


def test_context_menu_entries_and_commands(u3k: Any, plugin: Any) -> None:
    got: list[dict[str, Any]] = []
    plugin.commands.register("sql.new_query", lambda c, **args: got.append(args))
    plugin.commands.register("sql.drop_table", lambda c, **args: got.append(args))
    view = plugin.tree_view("databases", provider=Databases())
    panel = _shown(u3k, view)
    db = panel.node_of(panel.item_of("db1"))
    assert [e[0] if e else None for e in panel.menu_entries(db)] == ["New Query"]
    _expand(panel, "db1")
    assert pump(lambda: panel.item_of("db1/users") is not None)
    table = panel.node_of(panel.item_of("db1/users"))
    entries = panel.menu_entries(table)
    assert [e[0] if e else None for e in entries] == ["New Query", None, "Drop Table…"]
    _caption, command, args = entries[2]
    assert u3k.run_command(command, args, "context_menu")
    assert got == [
        {
            "item": {
                "id": "db1/users",
                "label": "users",
                "context": "table",
                "data": {"db": "db1", "table": "users"},
                "view": KEY,
            }
        }
    ]
    assert entries[0][2]["limit"] == 5


def test_reveal_loads_the_path(u3k: Any, plugin: Any) -> None:
    provider = Databases()
    view = plugin.tree_view("databases", provider=provider)
    assert not u3k.panes.is_shown(PANE)
    got: list[Any] = []
    pending = view.reveal(["db2", "db2/x", "db2/x/name"])  # nothing loaded: shows the pane
    pending.then(got.append)
    assert u3k.panes.is_shown(PANE)
    panel = view.panel_in(u3k)
    assert pump(lambda: bool(got))
    assert got[0].id == "db2/x/name" and pending.result() is got[0]
    assert panel.selected() is not None and panel.selected().id == "db2/x/name"
    assert provider.selected[-1] == "db2/x/name"
    assert panel.tree.IsExpanded(panel.item_of("db2/x"))
    assert provider.expanded == []  # not the user's expansions
    # a loaded id
    view.reveal("db2", expand=False)
    assert panel.selected().id == "db2"
    ghost = view.reveal(["db2", "ghost"])  # not there: nothing
    assert pump(lambda: ghost.done) and ghost.result() is None
    assert panel.selected().id == "db2"
    assert view.reveal("unknown").result() is None


def test_filter_shows_matches_and_their_ancestors(u3k: Any, plugin: Any) -> None:
    view = plugin.tree_view("databases", provider=Databases(), show_filter=True)
    panel = _shown(u3k, view)
    assert panel.filter is not None
    _expand(panel, "db1")
    assert pump(lambda: panel.shown_ids("db1") == ["db1/users", "db1/orders"])
    _expand(panel, "db2")
    assert pump(lambda: panel.shown_ids("db2") == ["db2/x"])
    panel.filter.SetValue("ORD")
    panel._filter_changed()
    assert panel.shown_ids() == ["db1"] and panel.shown_ids("db1") == ["db1/orders"]
    panel.filter.SetValue("")
    panel._filter_changed()
    assert panel.shown_ids() == ["db1", "db2"]
    assert panel.shown_ids("db1") == ["db1/users", "db1/orders"]  # expansion back
    assert panel.tree.IsExpanded(panel.item_of("db2"))


def test_state_survives_the_plugin_and_the_session(u3k: Any, plugin: Any) -> None:
    provider = Databases()
    view = plugin.tree_view("databases", provider=provider)
    panel = _shown(u3k, view)
    _expand(panel, "db1")
    assert pump(lambda: panel.item_of("db1/orders") is not None)
    panel.tree.SelectItem(panel.item_of("db1/orders"))
    view.set_message("Connected")
    assert panel.message.IsShown()
    view.title = "DBs"
    assert u3k.panes.pane(PANE).caption == "DBs"
    view.dispose()  # the plugin stopped: the state is kept for the window
    assert not u3k.panes.pane(PANE).IsOk()
    ui = u3k.app.plugins.ui
    saved = ui.tree_session(u3k)[KEY]
    assert saved["expanded"] == ["db1"] and saved["selected"] == "db1/orders"
    # a session's state (e.g. the next start) comes back when the view is made again
    ui.restore_tree_session(u3k, {KEY: saved, 3: "junk"})
    again = plugin.tree_view("databases", provider=Databases())
    assert u3k.panes.is_shown(PANE)  # back where it was, shown: the layout kept its place
    panel = again.panel_in(u3k)
    assert pump(lambda: panel.selected() is not None and panel.selected().id == "db1/orders")
    assert panel.tree.IsExpanded(panel.item_of("db1"))


def test_arguments_are_checked(u3k: Any, plugin: Any) -> None:
    with pytest.raises(ValueError):
        plugin.tree_view("Bad", title="x", provider=Databases())
    with pytest.raises(TypeError):
        plugin.tree_view("t", title="x", provider=object())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        plugin.tree_view("t", provider=Databases())  # not declared: needs a title
    with pytest.raises(ValueError):
        plugin.tree_view("t", title="T", provider=Databases(), placement="top")  # type: ignore[arg-type]
    plugin.tree_view("t", title="T", provider=Databases(), placement="bottom")
    with pytest.raises(ValueError):
        plugin.tree_view("t", title="T", provider=Databases())  # exists
    view_menu = u3k.GetMenuBar().GetMenu(u3k.GetMenuBar().FindMenu("View"))
    labels = [i.GetItemLabelText() for i in view_menu.GetMenuItems()]
    assert labels.count("Databases") == 1  # declared: the host's entry
    assert "T" in labels  # not declared: its own entry
    assert ("sql.t", "T") in u3k.app.plugins.ui.pane_titles()


def _width_view(plugin: Any, view_id: str, **kw: Any) -> Any:
    return plugin.tree_view(view_id, title="W", provider=Databases(), placement="right", **kw)


def test_a_pane_asking_for_a_width_opens_that_wide_and_a_saved_layout_wins(
    u3k: Any, plugin: Any
) -> None:
    name = "plugin.sql.wide"
    view = _width_view(plugin, "wide", width=360)
    assert u3k.run_command("plugins.toggle_pane", {"pane": view.id})
    assert pump(lambda: u3k.panes.is_shown(name))
    win = u3k.panes.pane(name).window
    assert pump(lambda: abs(win.GetSize().width - u3k.FromDIP(360)) <= 8)  # its own column
    # no request: it shares the narrow minimap column, as before
    plain = _width_view(plugin, "plain")
    assert u3k.run_command("plugins.toggle_pane", {"pane": plain.id})
    assert pump(lambda: u3k.panes.is_shown("plugin.sql.plain"))
    assert u3k.panes.pane("plugin.sql.plain").window.GetSize().width < u3k.FromDIP(200)
    # the user's layout wins: saved with another size, the pane absent, then back
    saved = u3k.panes.save().replace(f"bestw={u3k.FromDIP(360)};", f"bestw={u3k.FromDIP(520)};")
    assert f"bestw={u3k.FromDIP(520)};" in saved
    view.dispose()
    u3k.panes.load(saved)
    again = _width_view(plugin, "wide", width=360)
    assert again is not view
    assert u3k.panes.pane(name).IsOk()
    win = u3k.panes.pane(name).window
    u3k.panes.show(name)
    assert pump(lambda: abs(win.GetSize().width - u3k.FromDIP(520)) <= 8)


@pytest.mark.needs_webview
def test_a_web_pane_asking_for_a_width_opens_that_wide_and_left_ignores_it(
    u3k: Any, plugin: Any, tmp_path: Path
) -> None:
    web = tmp_path / "sql" / "web"
    web.mkdir(parents=True)
    (web / "index.html").write_text("<html><body>x</body></html>", encoding="utf-8")
    wide = plugin.web_pane("wide", title="Wide", placement="right", width=360)
    left = plugin.web_pane("lefty", title="Left", placement="left", width=500)
    assert u3k.run_command("plugins.toggle_pane", {"pane": wide.id})
    win = u3k.panes.pane("plugin.sql.wide").window
    assert pump(lambda: abs(win.GetSize().width - u3k.FromDIP(360)) <= 8)
    assert u3k.panes.pane("plugin.sql.wide").dock_layer == 2  # its own column
    assert u3k.run_command("plugins.toggle_pane", {"pane": left.id})
    assert u3k.panes.pane("plugin.sql.lefty").dock_layer == 0  # no column of its own
