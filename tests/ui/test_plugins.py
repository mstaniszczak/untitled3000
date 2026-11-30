"""Plugin host + manager in the real editor: built-in plugin, user plugins installed from
local bare git repositories (file:// URLs), isolation, enable / disable / update / uninstall."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
import wx

from tests.plugin_helpers import GIT, MonoRepo, PluginRepo, isolated_git_env
from tests.ui.conftest import pump
from untitled3000.core.settings import parse_settings_object
from untitled3000.ui.plugins import decor

SAMPLE = "u3k_plugins.sample_tools.main"


@pytest.fixture
def host(u3k: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    if GIT is None:
        pytest.skip("git not found")
    for k, v in isolated_git_env(tmp_path / "gitcfg").items():
        monkeypatch.setenv(k, v)
    h = u3k.app.plugins
    h.start(defer=False)
    u3k.rebuild_menus()
    yield h
    h.shutdown()
    for mod in [m for m in sys.modules if m.startswith("u3k_plugins")]:
        del sys.modules[mod]


@pytest.fixture
def repo(tmp_path: Path) -> PluginRepo:
    r = PluginRepo(tmp_path / "remote", "sample_tools")
    r.publish("1.0.0")
    return r


def install(host: Any, url: str, **kw: Any) -> Any:
    mgr = host.manager
    results: list[Any] = []
    assert mgr.install(url, then=results.append, **kw)
    assert pump(lambda: not mgr.busy, timeout=30)
    return results[0] if results else None


def menu_labels(frame: Any, caption: str) -> list[str]:
    bar = frame.GetMenuBar()
    idx = bar.FindMenu(caption)
    if idx == wx.NOT_FOUND:
        return []
    return [i.GetItemLabelText() for i in bar.GetMenu(idx).GetMenuItems() if not i.IsSeparator()]


def status(frame: Any) -> str:
    return frame.status.GetStatusText(0)


# -- built-in plugin ---------------------------------------------------------------------------
def test_builtin_line_tools_is_lazy_and_sorts(host: Any, u3k: Any) -> None:
    reg = u3k.app.registry
    info = reg.get("line_tools.sort_lines")
    assert (
        info is not None and info.title == "Edit: Sort Lines" and info.owner == "plugin:line_tools"
    )
    assert "untitled3000.plugins.line_tools.commands" not in sys.modules  # not imported yet
    assert "Sort Lines" in menu_labels(u3k, "Edit")
    assert u3k.app.settings.get("line_tools.case_sensitive") is True
    view = u3k.new_file()
    view.SetText("pear\nApple\napple\nbanana\napple")
    assert u3k.run_command("line_tools.sort_lines")
    assert "untitled3000.plugins.line_tools.commands" in sys.modules
    assert host.records["line_tools"].state == "active"
    assert view.GetText() == "Apple\napple\napple\nbanana\npear"
    view.Undo()  # one undo step
    assert view.GetText() == "pear\nApple\napple\nbanana\napple"
    # the plugin's setting, overridden by the user
    u3k.app.settings.set_layer("user", parse_settings_object({"line_tools.case_sensitive": False}))
    assert u3k.run_command("line_tools.unique_lines")
    assert view.GetText() == "pear\nApple\nbanana"
    # a selection: only its lines, which stay selected
    view.SetText("c\nb\na\nz\ny")
    view.set_selections([(view.PositionFromLine(2), view.PositionFromLine(4) + 1)])
    assert u3k.run_command("line_tools.sort_lines", {"reverse": True})
    assert view.GetText() == "c\nb\nz\ny\na"
    assert view.GetSelectedText() == "z\ny\na"
    assert u3k.run_command("line_tools.reverse_lines")
    assert view.GetText() == "c\nb\na\ny\nz"


def test_view_set_text_is_minimal_and_one_undo_step(host: Any, u3k: Any) -> None:
    """API 1.1.0 ``View.set_text``: only the differing parts change; carets and selections
    elsewhere stay; one undo step; ``minimal=False`` replaces everything."""
    assert host.activate("line_tools")
    rt = host.records["line_tools"].runtime
    ed = u3k.new_file()
    old = "import os\nimport abc\nx=1\nvalue = 2\n"
    ed.SetText(old)
    ed.EmptyUndoBuffer()
    line3 = ed.PositionFromLine(3)
    ed.set_selections([(line3 + 6, line3 + 6), (line3, line3 + 5)], 0)
    view = rt.view(ed)
    new = "import abc\nimport os\nx = 1\nvalue = 2\n"
    assert view.set_text(new) is True
    assert ed.GetText() == new
    assert [ed.GetTextRange(a, c) for a, c in ed.selections()] == ["", "value"]
    assert ed.GetCurrentPos() == ed.PositionFromLine(3) + 6
    assert view.set_text(new) is False  # no change, nothing added to undo
    ed.Undo()
    assert ed.GetText() == old and not ed.CanUndo()
    assert view.set_text("zażółć\n", minimal=False)
    assert ed.GetText() == "zażółć\n"
    ed.Undo()
    assert ed.GetText() == old
    with pytest.raises(TypeError):
        view.set_text(b"bytes")


def test_disable_and_enable_builtin(host: Any, u3k: Any) -> None:
    reg = u3k.app.registry
    assert u3k.run_command("plugins.disable", {"name": "line_tools"})
    assert "line_tools.sort_lines" not in reg
    assert "Sort Lines" not in menu_labels(u3k, "Edit")
    assert u3k.app.settings.get("line_tools.case_sensitive") is None
    assert not host.store.is_enabled("line_tools")
    assert (u3k.app.paths.data_dir / "plugins.json").is_file()
    assert u3k.run_command("plugins.enable", {"name": "line_tools"})
    assert "line_tools.sort_lines" in reg and host.store.is_enabled("line_tools")


# -- a third-party plugin, end to end ------------------------------------------------------
def test_install_and_use_a_plugin(host: Any, u3k: Any, repo: PluginRepo, tmp_path: Path) -> None:
    repo.publish("1.1.0")
    repo.publish("2.0.0-rc.1")
    res = install(host, repo.url)
    assert res is not None and res.entry.ref == "v1.1.0"
    rec = host.records["sample_tools"]
    assert rec.state == "inactive" and SAMPLE not in sys.modules  # contributions only
    entry = host.store.get("sample_tools")
    assert entry.repo_url == repo.url and entry.ref == "v1.1.0" and entry.version == "1.1.0"
    reg = u3k.app.registry
    assert reg.get("sample_tools.insert_greeting").title == "Sample: Insert Greeting"
    assert u3k.app.keymap.keys_for("sample_tools.insert_greeting") == ("ctrl+alt+shift+g",)
    assert "Count Words" in menu_labels(u3k, "Tools")  # a new top-level menu
    assert "Insert Greeting" in menu_labels(u3k, "Edit")
    assert "Installed Sample Tools 1.1.0" in status(u3k)

    # first run imports + activates, then runs; character offsets with non-ASCII text
    view = u3k.new_file()
    view.SetText("zażółć X gęślą")
    x = view.GetText().index("X")
    a = view.PositionRelative(0, x)
    view.set_selections([(a, a + 1)])
    assert u3k.run_command("sample_tools.insert_greeting", {"name": "Ądam"})
    assert view.GetText() == "zażółć Hello, Ądam! gęślą"
    assert rec.state == "active" and SAMPLE in sys.modules
    u3k.app.settings.set_layer(
        "user", parse_settings_object({"sample_tools": {"greeting": "Cześć"}})
    )
    view.set_selections([(0, 0)])
    assert u3k.run_command("sample_tools.insert_greeting")
    assert view.GetText().startswith("Cześć, world!zażółć")
    events = sys.modules[SAMPLE].EVENTS
    assert any(e[0] == "settings_changed" and "sample_tools.greeting" in e[1] for e in events)

    # events: open + save
    p = tmp_path / "notes.txt"
    p.write_text("TODO one\nnothing\nTODO two TODO\n", encoding="utf-8")
    u3k.open_file(p)
    assert pump(lambda: u3k.find_view(p) is not None)
    notes = u3k.find_view(p)
    notes.AppendText("x")
    u3k.save_view(notes, sync=True)
    assert pump(lambda: ("file_saved", "notes.txt") in events)
    assert ("file_opened", "notes.txt") in events

    # run_async: result back on the GUI thread
    assert u3k.run_command("sample_tools.count_words")
    assert pump(lambda: "words" in status(u3k), timeout=5)
    assert status(u3k) == "7 words"
    assert any("counted 7 words" in e.message for e in host.log.for_plugin("sample_tools"))

    # a command registered at activation (not in the manifest) + decorations
    assert reg.get("sample_tools.mark_todo").owner == "plugin:sample_tools"
    u3k.focus_view(notes)
    assert u3k.run_command("sample_tools.mark_todo")
    rt = rec.runtime
    number = rt._indicators["todo"]
    assert notes.IndicatorAllOnFor(0) & (1 << number)
    assert decor.annotation_lines(notes) == {0: "3 TODOs"}
    assert notes.AnnotationGetText(0) == "3 TODOs"

    # disable: deactivate + dispose everything, no restart
    stopped = sys.modules[SAMPLE].STOPPED
    assert u3k.run_command("plugins.disable", {"name": "sample_tools"})
    assert stopped == ["deactivate", "disposed"]
    assert "sample_tools.insert_greeting" not in reg and "sample_tools.mark_todo" not in reg
    assert u3k.app.keymap.keys_for("sample_tools.insert_greeting") is None
    assert not notes.IndicatorAllOnFor(0) & (1 << number)
    assert notes.AnnotationGetText(0) == ""
    assert SAMPLE not in sys.modules
    assert menu_labels(u3k, "Tools") == []
    assert not host.store.get("sample_tools").enabled
    # enable again: contributions back, code only on first use
    assert u3k.run_command("plugins.enable", {"name": "sample_tools"})
    assert "sample_tools.insert_greeting" in reg and SAMPLE not in sys.modules


def test_install_a_monorepo_plugin(host: Any, u3k: Any, tmp_path: Path) -> None:
    mono = MonoRepo(tmp_path / "mono")
    mono.publish("sample_tools", "1.0.0")
    mono.publish("boom", "1.0.0")
    assert u3k.run_command("plugins.install_from_url", {"url": f"{mono.url}#sample_tools"})
    mgr = host.manager
    assert pump(lambda: not mgr.busy, timeout=30), status(u3k)
    entry = host.store.get("sample_tools")
    assert entry is not None and (entry.ref, entry.subdir, entry.tag_prefix) == (
        "sample_tools/v1.0.0",
        "sample_tools",
        "sample_tools/",
    )
    assert "boom" not in host.records
    assert "Installed Sample Tools 1.0.0 (tag v1.0.0)" in status(u3k)
    assert (host.records["sample_tools"].path / "plugin.json").is_file()
    view = u3k.new_file()
    assert u3k.run_command("sample_tools.insert_greeting")
    assert view.GetText() == "Hello, world!"


def test_update_notice_and_update(host: Any, u3k: Any, repo: PluginRepo) -> None:
    install(host, repo.url)
    view = u3k.new_file()
    assert u3k.run_command("sample_tools.insert_greeting")
    assert view.GetText() == "Hello, world!"
    repo.publish("1.2.0", edit={"helpers.py": "def greet(g, n):\n    return f'{g} v2 {n}'\n"})
    mgr = host.manager
    mgr.check_updates()
    assert pump(lambda: not mgr.busy, timeout=30)
    assert list(mgr.updates) == ["sample_tools"] and mgr.updates["sample_tools"].latest == "v1.2.0"
    # one notice, clicking it opens the list of updates (nothing was installed yet)
    assert status(u3k).startswith("1 plugin has an update")
    assert host.store.get("sample_tools").ref == "v1.0.0"
    ran: list[str] = []
    u3k.app.registry.on_executed(lambda cid, args, ctx: ran.append(cid))
    click_status(u3k)
    assert pump(lambda: "plugins.show_updates" in ran), (status(u3k), u3k._status_action)
    pick(u3k, "Update all (1)")
    assert pump(lambda: not mgr.busy and host.store.get("sample_tools").ref == "v1.2.0", timeout=30)
    assert host.records["sample_tools"].state == "active"  # was running: started again
    view.SetText("")
    assert u3k.run_command("sample_tools.insert_greeting")
    assert view.GetText() == "Hello v2 world"  # the new code
    assert mgr.updates == {}


def panel_items(u3k: Any) -> list[Any]:
    assert pump(lambda: u3k.palette is not None and u3k.palette.IsShown(), timeout=30)
    return list(u3k.palette.items)


def pick(u3k: Any, text: str) -> None:
    """Choose the quick panel's item ``text`` (as Enter on it would)."""
    items = panel_items(u3k)
    item = next((it for it in items if it.text == text), None)
    assert item is not None, [it.text for it in items]
    cb = u3k.palette._on_select
    u3k.palette.dismiss(accepted=True)
    cb(item)


def test_choose_version_pin_and_update_all(host: Any, u3k: Any, tmp_path: Path) -> None:
    mono = MonoRepo(tmp_path / "mono")
    mono.publish("sample_tools", "1.0.0")
    mono.publish("boom", "4.0.0")
    mono.publish("sample_tools", "1.1.0")
    mgr = host.manager
    install(host, f"{mono.url}", subdir="sample_tools")
    store = host.store
    assert store.get("sample_tools").ref == "sample_tools/v1.1.0"

    # the version list: the plugin's tags only, newest first, without the prefix
    assert u3k.run_command("plugins.choose_version", {"name": "sample_tools"})
    items = panel_items(u3k)
    assert [it.text for it in items] == ["v1.1.0", "v1.0.0"]
    assert items[0].hint == "installed · newest"
    assert "pins it here" in items[1].hint
    pick(u3k, "v1.0.0")  # downgrade → pinned
    assert pump(lambda: not mgr.busy and store.get("sample_tools").ref.endswith("v1.0.0"), 30)
    assert store.get("sample_tools").pinned
    assert "Downgraded Sample Tools to v1.0.0 (pinned)" in status(u3k)

    # a pinned plugin is not checked, the list says so
    done: list[bool] = []
    mgr.check_updates(then=lambda: done.append(True))
    assert pump(lambda: bool(done), timeout=30) and mgr.updates == {}
    assert u3k.run_command("plugins.list")
    items = panel_items(u3k)
    assert items[0].text == "Check for Updates"
    sample = next(it for it in items if it.text == "Sample Tools")
    assert "sample_tools @ v1.0.0" in sample.hint and "pinned" in sample.hint
    u3k.palette.dismiss()

    # unpin → the update is found and offered; Update all installs it
    assert u3k.run_command("plugins.unpin", {"name": "sample_tools"})
    assert not store.get("sample_tools").pinned
    done.clear()
    mgr.check_updates(then=lambda: done.append(True))
    assert pump(lambda: bool(done), timeout=30)
    assert mgr.updates["sample_tools"].latest == "sample_tools/v1.1.0"
    assert u3k.run_command("plugins.list")
    assert panel_items(u3k)[0].text == "Update all (1)"
    u3k.palette.dismiss()
    assert u3k.run_command("plugins.update_all")
    assert pump(lambda: not mgr.busy and store.get("sample_tools").ref.endswith("v1.1.0"), 30)
    assert not store.get("sample_tools").pinned and mgr.updates == {}

    # a tag as argument; the newest unpins again
    assert u3k.run_command("plugins.choose_version", {"name": "sample_tools", "tag": "v1.0.0"})
    assert pump(lambda: not mgr.busy and store.get("sample_tools").ref.endswith("v1.0.0"), 30)
    assert store.get("sample_tools").pinned
    assert u3k.run_command("plugins.choose_version", {"name": "sample_tools", "tag": "v1.1.0"})
    assert pump(lambda: not mgr.busy and store.get("sample_tools").ref.endswith("v1.1.0"), 30)
    assert not store.get("sample_tools").pinned
    assert u3k.run_command("plugins.pin", {"name": "sample_tools"})
    assert store.get("sample_tools").pinned
    assert host.records["sample_tools"].state in ("inactive", "active")


def test_update_all_checks_first(host: Any, u3k: Any, repo: PluginRepo) -> None:
    install(host, repo.url)
    repo.publish("1.0.1")
    mgr = host.manager
    assert mgr.updates == {}
    assert u3k.run_command("plugins.update_all")
    assert pump(lambda: not mgr.busy and host.store.get("sample_tools").ref == "v1.0.1", 30)


def click_status(u3k: Any) -> None:
    rect = u3k.status.GetFieldRect(0)
    evt = wx.MouseEvent(wx.wxEVT_LEFT_UP)
    evt.SetPosition(rect.GetTopLeft() + wx.Point(5, 5))
    u3k._on_status_click(evt)


def test_periodic_check_and_the_update_list(host: Any, u3k: Any, repo: PluginRepo) -> None:
    install(host, repo.url)
    repo.publish("1.1.0")
    mgr = host.manager
    assert mgr.last_check is None
    assert mgr.tick(now=1000.0)  # never checked: due
    assert pump(lambda: not mgr.busy, timeout=30)
    assert mgr.updates["sample_tools"].latest == "v1.1.0"
    assert status(u3k).startswith("1 plugin has an update")
    last = mgr.last_check
    assert last is not None
    assert not mgr.tick(now=last + 60)  # not due yet (12 hours by default)
    u3k.app.settings.set_layer(
        "user", parse_settings_object({"plugins": {"check_interval_hours": 2}})
    )
    assert not mgr.tick(now=last + 2 * 3600 - 1)
    u3k.set_status_message("something else")
    assert mgr.tick(now=last + 2 * 3600)
    assert pump(lambda: not mgr.busy, timeout=30)
    assert status(u3k) == "something else"  # the same update is not announced twice
    u3k.app.settings.set_layer("user", parse_settings_object({"plugins": {"check_updates": False}}))
    assert not mgr.tick(now=last + 100 * 3600)  # switched off
    mgr.notify_updates()

    # the notice opens the list: Update all, then old → new per plugin
    ran: list[str] = []
    u3k.app.registry.on_executed(lambda cid, args, ctx: ran.append(cid))
    click_status(u3k)
    assert pump(lambda: "plugins.show_updates" in ran), (status(u3k), u3k._status_action)
    items = panel_items(u3k)
    assert [it.text for it in items] == ["Update all (1)", "Sample Tools"]
    assert items[1].hint == "v1.0.0 → v1.1.0" and items[1].detail == "no CHANGELOG link"
    pick(u3k, "Sample Tools")
    assert [it.text for it in panel_items(u3k)] == ["Update to v1.1.0", "Choose Version…"]
    pick(u3k, "Update to v1.1.0")
    assert pump(lambda: not mgr.busy and host.store.get("sample_tools").ref == "v1.1.0", 30)
    assert mgr.updates == {}


def test_update_list_links_the_changelog(
    host: Any, u3k: Any, repo: PluginRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.services.plugin_manager import UpdateInfo
    from untitled3000.ui.commands import plugin_cmds

    install(host, repo.url)
    opened: list[str] = []
    monkeypatch.setattr(plugin_cmds, "open_link", opened.append)
    url = "https://github.com/me/plugins/blob/sample_tools/v1.1.0/sample_tools/CHANGELOG.md"
    mgr = host.manager
    mgr.updates = {
        "sample_tools": UpdateInfo(
            "sample_tools",
            "sample_tools/v1.0.0",
            "sample_tools/v1.1.0",
            "tag",
            tag_prefix="sample_tools/",
            changelog=url,
        )
    }
    assert u3k.run_command("plugins.show_updates")
    items = panel_items(u3k)
    assert items[1].hint == "v1.0.0 → v1.1.0" and items[1].detail == f"CHANGELOG: {url}"
    pick(u3k, "Sample Tools")
    assert [it.text for it in panel_items(u3k)] == [
        "Update to v1.1.0",
        "Open CHANGELOG",
        "Choose Version…",
    ]
    pick(u3k, "Open CHANGELOG")
    assert opened == [url]


def test_auto_update_setting(host: Any, u3k: Any, repo: PluginRepo) -> None:
    install(host, repo.url)
    repo.publish("1.0.1")
    u3k.app.settings.set_layer("user", parse_settings_object({"plugins.auto_update": True}))
    mgr = host.manager
    done: list[bool] = []
    mgr.check_updates(quiet=True, then=lambda: done.append(True))
    assert pump(lambda: bool(done), timeout=30)
    assert host.store.get("sample_tools").ref == "v1.0.1"


def test_uninstall(
    host: Any, u3k: Any, repo: PluginRepo, answers: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.core import fileops
    from untitled3000.services.plugin_manager import force_rmtree

    trash: list[Path] = []  # never the real Recycle Bin
    monkeypatch.setattr(fileops, "move_to_trash", lambda p: (trash.append(p), force_rmtree(p)))
    install(host, repo.url)
    path = host.records["sample_tools"].path
    assert path.is_dir()
    answers.confirms = [False]
    assert u3k.run_command("plugins.uninstall", {"name": "sample_tools"})
    assert path.is_dir() and "sample_tools" in host.records  # cancelled
    answers.confirms = [True]
    assert u3k.run_command("plugins.uninstall", {"name": "sample_tools"})
    assert pump(lambda: "sample_tools" not in host.records, timeout=10), (
        status(u3k),
        [e.format() for e in host.log.entries],
    )
    assert not path.exists() and trash == [path]
    assert host.store.get("sample_tools") is None
    assert "sample_tools.insert_greeting" not in u3k.app.registry
    assert "Uninstalled Sample Tools" in status(u3k)


# -- isolation -------------------------------------------------------------------------------
def test_plugin_errors_are_isolated(host: Any, u3k: Any, tmp_path: Path) -> None:
    boom = PluginRepo(tmp_path / "remote", "boom")
    boom.publish("1.0.0")
    install(host, boom.url)
    errors: list[str] = []
    real = u3k.show_error
    u3k.show_error = lambda m: (errors.append(m), real(m))
    assert u3k.run_command("boom.run")
    rec = host.records["boom"]
    assert rec.state == "failed" and "boom in activate" in rec.error
    assert len(errors) == 1 and "Plugin boom: activation failed" in errors[0]
    log = host.log.for_plugin("boom")
    assert any("Traceback" in e.message and "boom in activate" in e.message for e in log)
    assert any("about to fail" in e.message for e in log)
    u3k.run_command("boom.run")  # reported once; the status bar only says it failed
    assert len(errors) == 1 and "failed to start" in status(u3k)
    # the editor and other plugins keep working
    view = u3k.new_file()
    view.SetText("b\na")
    assert u3k.run_command("line_tools.sort_lines")
    assert view.GetText() == "a\nb"


def test_failing_command_is_logged(host: Any, u3k: Any, repo: PluginRepo) -> None:
    install(host, repo.url)
    host.activate("sample_tools")
    u3k.new_file()
    assert u3k.run_command("sample_tools.fail")  # handled by the host, not raised
    msgs = [e.message for e in host.log.for_plugin("sample_tools") if e.level == "error"]
    assert any("command sample_tools.fail failed" in m and "always fails" in m for m in msgs)


def test_invalid_manifest_is_not_installed(host: Any, u3k: Any, tmp_path: Path) -> None:
    bad = PluginRepo(tmp_path / "remote", "bad_manifest")
    bad.publish("1.0.0")
    assert install(host, bad.url) is None
    assert "Plugin install failed: invalid plugin" in status(u3k)
    assert host.store.get("bad_manifest") is None
    plugins_dir = u3k.app.paths.plugins_dir
    assert not plugins_dir.exists() or list(plugins_dir.iterdir()) == []


def test_forbidden_import_warns_but_runs(host: Any, u3k: Any, tmp_path: Path) -> None:
    r = PluginRepo(tmp_path / "remote", "forbidden")
    r.publish("0.1.0")
    install(host, r.url)
    rec = host.records["forbidden"]
    assert rec.state == "active"  # on_startup: activated right after the install
    warnings = [e.message for e in host.log.for_plugin("forbidden") if e.level == "warning"]
    assert any("untitled3000.core" in w for w in warnings)
    assert "warnings in Plugins: Show Log" in status(u3k)
    assert u3k.run_command("forbidden.hello")


def test_reload_picks_up_edits(host: Any, u3k: Any, repo: PluginRepo) -> None:
    install(host, repo.url)
    host.activate("sample_tools")
    path = host.records["sample_tools"].path / "helpers.py"
    path.write_text("def greet(g, n):\n    return 'reloaded'\n", encoding="utf-8")
    assert u3k.run_command("plugins.reload", {"name": "sample_tools"})
    view = u3k.new_file()
    assert u3k.run_command("sample_tools.insert_greeting")
    assert view.GetText() == "reloaded"


def test_user_plugins_load_on_startup_from_plugins_json(
    host: Any, u3k: Any, repo: PluginRepo
) -> None:
    install(host, repo.url)
    host.shutdown()
    from untitled3000.ui.plugins.host import PluginHost

    fresh = PluginHost(u3k.app)
    for rec in host.records.values():
        rec.contributions.dispose()  # free the command ids for the new host
    fresh.start(defer=False)
    assert fresh.records["sample_tools"].state == "inactive"
    assert "sample_tools.insert_greeting" in u3k.app.registry
    fresh.shutdown()


def test_show_log_tab_follows(host: Any, u3k: Any) -> None:
    assert u3k.run_command("plugins.show_log")
    view = u3k.active_view()
    assert view.buffer.title == "Plugins Log" and view.GetReadOnly()
    host.log.write("demo", "info", "hello log")
    assert "hello log" in view.GetText()
    assert not view.dirty
    assert u3k.run_command("plugins.show_log")  # the same tab again
    assert sum(1 for v in u3k.views() if getattr(v, "is_plugins_log", False)) == 1


def test_open_folder_and_list(host: Any, u3k: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from untitled3000.ui.commands import plugin_cmds

    opened: list[str] = []
    monkeypatch.setattr(plugin_cmds, "open_folder", lambda p: opened.append(str(p)))
    assert u3k.run_command("plugins.open_folder")
    assert u3k.run_command("plugins.open_folder", {"name": "line_tools"})
    assert opened[0] == str(u3k.app.paths.plugins_dir)
    assert opened[1].endswith("line_tools")
    assert u3k.run_command("plugins.list")
    panel = u3k.palette
    assert panel.IsShown() and any(it.text == "Line Tools" for it in panel.items)
    panel.Hide()
