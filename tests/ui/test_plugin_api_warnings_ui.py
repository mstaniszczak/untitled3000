"""Plugins: Show API Warnings in the real editor: the fixture plugin ``oldspell`` (installed
from a local bare git repository) uses a retired spelling → the plugin manager notes it →
the command opens a read-only tab with the call site, the replacement and the guide anchor;
the tab follows new hits. Nothing is shown in the status bar. Logic of the store:
``test_plugin_api_warnings.py``."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.plugin_helpers import GIT, PluginRepo, isolated_git_env
from tests.ui.conftest import pump
from untitled3000.core.plugin_api_warnings import ApiWarningSite
from untitled3000.ui.commands.plugin_cmds import _describe
from untitled3000.ui.plugins.manager import API_WARNINGS_TITLE
from untitled3000.ui.workspace import capture


@pytest.fixture
def host(u3k: Any) -> Any:
    h = u3k.app.plugins
    h.start(defer=False)
    yield h
    h.shutdown()
    for mod in [m for m in sys.modules if m.startswith("u3k_plugins")]:
        del sys.modules[mod]


@pytest.fixture
def oldspell(host: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    if GIT is None:
        pytest.skip("git not found")
    for k, v in isolated_git_env(tmp_path / "gitcfg").items():
        monkeypatch.setenv(k, v)
    repo = PluginRepo(tmp_path / "remote", "oldspell")
    repo.publish("1.0.0")
    assert host.manager.install(repo.url)
    assert pump(lambda: not host.manager.busy, timeout=30)
    assert host.records["oldspell"].state == "active"
    return host.records["oldspell"]


CALL_LINE = 11  # the retired call in tests/plugin_fixtures/oldspell/main.py


def report_view(frame: Any) -> Any:
    return next((v for v in frame.views() if getattr(v, "is_api_warnings", False)), None)


def status_texts(frame: Any) -> list[str]:
    """The status bar's fields, with the installer's own message (field 0) taken out."""
    texts = [frame.status.GetStatusText(i) for i in range(frame.status.GetFieldsCount())]
    return ["" if t.startswith("Installed ") else t for t in texts[:1]] + texts[1:]


@pytest.fixture
def status_before(u3k: Any) -> list[str]:
    """The status bar before the plugin is installed (request it before ``oldspell``)."""
    return status_texts(u3k)


def test_a_retired_spelling_shows_in_the_manager_and_the_command_lists_the_call_site(
    u3k: Any, host: Any, status_before: list[str], oldspell: Any
) -> None:
    frame = u3k
    assert host.api_warnings.count("oldspell") == 1
    # the manager's line
    assert "uses 1 retired API name — Plugins: Show API Warnings" in _describe(oldspell, host)
    assert "retired API" not in _describe(host.records["line_tools"], host)  # others: nothing
    # nothing for ordinary users: no status field changed, no tab until the author asks
    pump(lambda: False, timeout=0.1)
    assert status_texts(frame) == status_before
    assert report_view(frame) is None
    # the command
    frame.run_command("plugins.show_api_warnings")
    view = report_view(frame)
    assert view is not None and view.buffer.title == API_WARNINGS_TITLE
    assert view.GetReadOnly() and not view.dirty
    text = view.GetText()
    assert "oldspell\n=======" in text
    assert f"  at oldspell/main.py:{CALL_LINE}\n" in text
    assert "  use: " in text and "plugin-api-2.md#" in text
    # a second call focuses the same tab
    frame.run_command("plugins.show_api_warnings")
    assert sum(1 for v in frame.views() if getattr(v, "is_api_warnings", False)) == 1


def test_reloading_the_plugin_drops_and_brings_back_its_hits(
    u3k: Any, host: Any, oldspell: Any
) -> None:
    frame = u3k
    frame.run_command("plugins.show_api_warnings")
    view = report_view(frame)
    assert f"oldspell/main.py:{CALL_LINE}" in view.GetText()
    original = host.records["oldspell"].path / "main.py"
    old = original.read_text(encoding="utf-8")
    original.write_text(old.replace(', languages=["python"]', ""), encoding="utf-8")
    assert host.reload("oldspell")  # the fixed code runs: no retired name, no hit
    assert pump(lambda: "No plugin used a deprecated" in view.GetText())
    assert host.api_warnings.count("oldspell") == 0
    assert "retired API" not in _describe(host.records["oldspell"], host)
    original.write_text(old, encoding="utf-8")
    assert host.reload("oldspell")  # the old spelling again: reported again
    assert pump(lambda: f"oldspell/main.py:{CALL_LINE}" in view.GetText())
    assert host.api_warnings.count("oldspell") == 1


def test_the_tab_follows_new_hits_and_keeps_the_place(u3k: Any, host: Any, oldspell: Any) -> None:
    frame = u3k
    frame.run_command("plugins.show_api_warnings")
    view = report_view(frame)
    dep = host.api_warnings.entries("oldspell")[0].dep
    view.SetSelection(3, 6)
    for n in range(40):  # a long report: the view can be scrolled
        host.api_warnings.record("other", dep, ApiWarningSite("other/x.py", 100 + n, "x"))
    assert pump(lambda: "other/x.py:139" in view.GetText())
    assert view.GetSelection() == (3, 6)  # the selection stays across the refresh
    view.SetFirstVisibleLine(5)
    host.api_warnings.record("other", dep, ApiWarningSite("other/y.py", 7, "y"))
    assert pump(lambda: "other/y.py:7" in view.GetText())
    assert view.GetFirstVisibleLine() == 5  # and so does the scroll position
    host.api_warnings.clear()
    assert pump(lambda: "No plugin used a deprecated" in view.GetText())


def test_a_hit_after_the_tab_closed_removes_its_listener(u3k: Any, host: Any) -> None:
    frame = u3k
    store = host.api_warnings
    frame.run_command("plugins.show_api_warnings")
    view = report_view(frame)
    assert len(store.listeners) == 1
    assert frame.close_view(view)  # not dirty: closes without asking
    assert len(store.listeners) == 1  # still there until the next hit
    store.clear()
    assert pump(lambda: not store.listeners)


def test_a_double_click_on_a_call_site_opens_that_line(u3k: Any, host: Any, oldspell: Any) -> None:
    frame = u3k
    frame.run_command("plugins.show_api_warnings")
    view = report_view(frame)
    [row] = [ln for ln in view.GetText().splitlines(keepends=True) if "  at oldspell" in ln]
    path, line = host.manager.api_warning_site(row)
    assert path == (host.records["oldspell"].path / "main.py").resolve()
    assert line == CALL_LINE - 1
    assert host.manager.api_warning_site("  at ../../etc/passwd:1\n") is None
    assert host.manager.api_warning_site("  at nobody/main.py:1\n") is None
    assert host.manager.api_warning_site("  use: syntaxes=\n") is None
    host.manager._open_site(
        frame,
        view,
        SimpleNamespace(
            Skip=lambda: None,
            GetPosition=lambda: view.PositionFromLine(
                view.GetText().splitlines().index(row.rstrip())
            ),
        ),
    )
    assert pump(lambda: any(v.buffer.path == path for v in frame.views()))
    opened = next(v for v in frame.views() if v.buffer.path == path)
    assert opened.LineFromPosition(opened.GetCurrentPos()) == CALL_LINE - 1


def test_the_tab_is_transient_never_in_the_session_save_all_or_the_unsaved_lists(
    u3k: Any, host: Any, oldspell: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = u3k
    frame.run_command("plugins.show_api_warnings")
    view = report_view(frame)
    assert view.buffer.transient and view.buffer.is_untitled and view.GetLength() > 0
    session, buffers, _h = capture(frame)
    assert API_WARNINGS_TITLE not in [v.display_name for v in session.views()]
    assert not any(API_WARNINGS_TITLE in t for t, _fmt in buffers.values())
    saved: list[Any] = []
    monkeypatch.setattr(frame.docs, "save_view", lambda v: saved.append(v) or True)
    frame.save_all()
    assert view not in saved
    assert not view.dirty


def test_code_that_never_runs_shows_in_the_static_section(
    u3k: Any, host: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if GIT is None:
        pytest.skip("git not found")
    for k, v in isolated_git_env(tmp_path / "gitcfg").items():
        monkeypatch.setenv(k, v)
    repo = PluginRepo(tmp_path / "remote", "oldspell")
    never = (
        "def never_called(ctx, window):\n"
        "    ctx.host\n"  # line 2
        "    window.open_file('x.py', then=print)\n"  # line 3
    )
    repo.publish("1.0.0", edit={"unused.py": never})
    assert host.manager.install(repo.url)
    assert pump(lambda: not host.manager.busy, timeout=30)
    u3k.run_command("plugins.show_api_warnings")
    view = report_view(u3k)
    assert pump(lambda: "unused.py:3" in view.GetText(), timeout=10)
    text = view.GetText()
    assert "heuristic" in text and "may miss aliased uses" in text
    # the runtime hit (main.py) comes first, the static section after it, with the code's rows
    assert text.index(f"oldspell/main.py:{CALL_LINE}") < text.index("may miss aliased uses")
    assert text.index("may miss aliased uses") < text.index("  at oldspell/unused.py:2")
    assert "  at oldspell/unused.py:3\n" in text
    assert host.api_warnings.count("oldspell") == 1  # the manager's line counts runtime hits only
    # a double click on a static row opens the line, like for a runtime one
    row = next(i for i, ln in enumerate(text.splitlines()) if ln.endswith("unused.py:2"))
    path = host.manager.api_warning_site(text.splitlines()[row])
    assert path is not None and path[0].name == "unused.py" and path[1] == 1
