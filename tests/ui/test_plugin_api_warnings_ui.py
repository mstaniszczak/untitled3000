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
from untitled3000.ui.plugins.manager import API_WARNINGS_TITLE, LOG_TITLE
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
        "from untitled3000 import api\n\n"
        "def never_called(ctx: api.PluginContext) -> None:\n"
        "    ctx.host\n"  # line 4
        "    ctx.window.open_file('x.py', then=print)\n"  # line 5
    )
    repo.publish("1.0.0", edit={"unused.py": never})
    assert host.manager.install(repo.url)
    assert pump(lambda: not host.manager.busy, timeout=30)
    u3k.run_command("plugins.show_api_warnings")
    view = report_view(u3k)
    assert pump(lambda: "unused.py:5" in view.GetText(), timeout=10)
    text = view.GetText()
    assert "heuristic" in text and "may miss aliased uses" in text
    # the runtime hit (main.py) comes first, the static section after it, with the code's rows
    assert text.index(f"oldspell/main.py:{CALL_LINE}") < text.index("may miss aliased uses")
    assert text.index("may miss aliased uses") < text.index("  at oldspell/unused.py:4")
    assert "  at oldspell/unused.py:5\n" in text
    assert host.api_warnings.count("oldspell") == 1  # the manager's line counts runtime hits only
    # a double click on a static row opens the line, like for a runtime one
    row = next(i for i, ln in enumerate(text.splitlines()) if ln.endswith("unused.py:4"))
    path = host.manager.api_warning_site(text.splitlines()[row])
    assert path is not None and path[0].name == "unused.py" and path[1] == 3


def _hold_lint(host: Any, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Make the API lint finish only when the test says so: returns the futures it started."""
    from concurrent.futures import Future

    held: list[Any] = []
    real = host.app.runtime.run_blocking

    def run_blocking(fn: Any, *a: Any, **kw: Any) -> Any:
        if "lint_plugin" in getattr(getattr(fn, "__code__", None), "co_freevars", ()):
            fut: Future[Any] = Future()
            held.append((fut, fn))
            return fut
        return real(fn, *a, **kw)

    monkeypatch.setattr(host.app.runtime, "run_blocking", run_blocking)
    return held


def _finish(held: list[Any], index: int) -> None:
    fut, fn = held[index]
    fut.set_result(fn())


def test_a_lint_that_finishes_after_the_plugin_was_removed_or_reloaded_is_dropped(
    u3k: Any, host: Any, oldspell: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = _hold_lint(host, monkeypatch)
    assert host.reload("oldspell")
    assert host.reload("oldspell")
    assert len(held) == 2
    _finish(held, 1)  # the newest run finishes first
    assert pump(lambda: "oldspell" in host.api_warnings._static)
    host.api_warnings.set_static("oldspell", [])  # forget it, then the older run arrives
    _finish(held, 0)
    pump(lambda: False, timeout=0.3)
    assert "oldspell" not in host.api_warnings._static  # dropped: it was superseded
    assert host.reload("oldspell")
    _finish(held, 2)
    assert pump(lambda: "oldspell" in host.api_warnings._static)
    assert host.reload("oldspell")
    host.records.pop("oldspell")  # removed while the lint is running
    _finish(held, 3)
    pump(lambda: False, timeout=0.3)
    assert "oldspell" not in host.api_warnings._static


def test_a_plugin_that_fails_at_import_is_still_linted(
    u3k: Any, host: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if GIT is None:
        pytest.skip("git not found")
    for k, v in isolated_git_env(tmp_path / "gitcfg").items():
        monkeypatch.setenv(k, v)
    repo = PluginRepo(tmp_path / "remote", "oldspell")
    broken = (
        "from untitled3000 import api\n"
        "def activate(ctx: api.PluginContext) -> None:\n"
        "    ctx.window.open_file('x', then=print)\n"  # line 3
        "raise RuntimeError('broken at import')\n"
    )
    repo.publish("1.0.0", edit={"main.py": broken})
    host.manager.install(repo.url)
    assert pump(lambda: not host.manager.busy, timeout=30)
    assert host.records["oldspell"].state != "active"
    assert pump(lambda: bool(host.api_warnings.static_entries("oldspell")), timeout=10)
    site = host.api_warnings.static_entries("oldspell")[0].sites[0]
    assert (site.where, site.line) == ("oldspell/main.py", 3)


def test_the_plugins_log_tab_is_transient_too(u3k: Any, host: Any, monkeypatch: Any) -> None:
    frame = u3k
    frame.run_command("plugins.show_log")
    view = next(v for v in frame.views() if getattr(v, "is_plugins_log", False))
    assert view.buffer.transient and view.buffer.is_untitled
    session, buffers, _h = capture(frame)
    assert LOG_TITLE not in [v.display_name for v in session.views()]
    assert not any(LOG_TITLE in t for t, _fmt in buffers.values())
    saved: list[Any] = []
    monkeypatch.setattr(frame.docs, "save_view", lambda v: saved.append(v) or True)
    frame.save_all()
    assert view not in saved
    assert not view.dirty
