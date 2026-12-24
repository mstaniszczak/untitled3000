"""Plugins: Show API Warnings in the real editor: the fixture plugin ``oldspell`` (installed
from a local bare git repository) uses a retired spelling → the plugin manager notes it →
the command opens a read-only tab with the call site, the replacement and the guide anchor;
the tab follows new hits. Nothing is shown in the status bar. Logic of the store:
``test_plugin_api_warnings.py``."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from tests.plugin_helpers import GIT, PluginRepo, isolated_git_env
from tests.ui.conftest import pump
from untitled3000.core.plugin_api_warnings import ApiWarningSite
from untitled3000.ui.commands.plugin_cmds import _describe
from untitled3000.ui.plugins.manager import API_WARNINGS_TITLE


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


def report_view(frame: Any) -> Any:
    return next((v for v in frame.views() if getattr(v, "is_api_warnings", False)), None)


def test_a_retired_spelling_shows_in_the_manager_and_the_command_lists_the_call_site(
    u3k: Any, host: Any, oldspell: Any
) -> None:
    frame = u3k
    assert host.api_warnings.count("oldspell") == 1
    # the manager's line
    assert "uses 1 retired API name — Plugins: Show API Warnings" in _describe(oldspell, host)
    assert "retired API" not in _describe(host.records["line_tools"], host)  # others: nothing
    # nothing for ordinary users
    assert all(
        "API" not in frame.status.GetStatusText(i) for i in range(frame.status.GetFieldsCount())
    )
    assert report_view(frame) is None  # no tab until the author asks
    # the command
    frame.run_command("plugins.show_api_warnings")
    view = report_view(frame)
    assert view is not None and view.buffer.title == API_WARNINGS_TITLE
    assert view.GetReadOnly()
    text = view.GetText()
    assert "oldspell" in text
    assert "oldspell/main.py:" in text and "plugin-api-2.md#" in text
    assert "use:" in text
    assert "  at oldspell/main.py:" in text  # the call site in the plugin's own file
    # a second call focuses the same tab
    frame.run_command("plugins.show_api_warnings")
    assert sum(1 for v in frame.views() if getattr(v, "is_api_warnings", False)) == 1


def test_the_tab_follows_new_hits_and_forgets_a_reloaded_plugin(
    u3k: Any, host: Any, oldspell: Any
) -> None:
    frame = u3k
    frame.run_command("plugins.show_api_warnings")
    view = report_view(frame)
    host.api_warnings.record(
        "other", host.api_warnings.entries("oldspell")[0].dep, ApiWarningSite("other/x.py", 7, "x")
    )
    assert pump(lambda: "other/x.py:7" in view.GetText())
    host.api_warnings.clear()
    assert pump(lambda: "No plugin used a deprecated" in view.GetText())


def test_the_empty_state_and_closing_the_tab(u3k: Any, host: Any) -> None:
    frame = u3k
    frame.run_command("plugins.show_api_warnings")
    view = report_view(frame)
    assert "No plugin used a deprecated" in view.GetText()
    assert frame.close_view(view)
    host.api_warnings.clear()  # the listener of a closed tab goes quietly
    pump(lambda: False, timeout=0.1)
