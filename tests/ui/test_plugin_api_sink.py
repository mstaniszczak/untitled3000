"""The host's sink for retired Plugin API names (ui/plugins/api_warnings.py) on a fake host:
which plugin a call site belongs to, the Plugins log + editor log mirror, the store, no
status-bar message, strictness for ``"api": 2``."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.api import _deprecation as dep
from untitled3000.core.plugin_api_warnings import PluginApiWarnings
from untitled3000.ui.plugins.api_warnings import ApiDeprecationSink
from untitled3000.ui.plugins.log import PluginLog

THEN = dep.by_id("window.open_file.then")


class FakeHost:
    def __init__(self, tmp: Path, **majors: int) -> None:
        self.log = PluginLog()
        self.api_warnings = PluginApiWarnings()
        self.status: list[str] = []  # nothing may ever land here
        self.records: dict[str, Any] = {}
        for name, major in majors.items():
            (tmp / name).mkdir()
            self.records[name] = SimpleNamespace(
                name=name, path=tmp / name, manifest=SimpleNamespace(api_major=major)
            )
        self.sink = ApiDeprecationSink(self)  # type: ignore[arg-type]
        dep.set_sink(self.sink, strict_for=self.sink.strict_for)


def run_plugin_code(path: Path, source: str) -> None:
    """Execute ``source`` as a file at ``path`` (the call site's file is the plugin's)."""
    path.write_text(source, encoding="utf-8")
    exec(compile(source, str(path), "exec"), {"dep": dep, "row": THEN})


def test_a_hit_is_a_warning_in_the_plugins_log_and_a_store_entry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    host = FakeHost(tmp_path, vim=1, other=1)
    with caplog.at_level(logging.DEBUG, logger="untitled3000.plugins"):
        run_plugin_code(tmp_path / "vim" / "main.py", "\n\ndep.report(row, 1)\n")
    [entry] = host.log.entries
    assert (entry.plugin, entry.level) == ("vim", "warning")
    assert entry.message.startswith("Plugin API: Window.open_file(then=) is deprecated")
    assert entry.message.endswith("(vim/main.py:3)")
    assert [r.name for r in caplog.records] == ["untitled3000.plugins.vim"]  # the editor log
    assert host.api_warnings.plugins() == ["vim"] and host.api_warnings.count("vim") == 1
    assert host.status == []


def test_the_longest_plugin_folder_wins_and_subfolders_count(tmp_path: Path) -> None:
    host = FakeHost(tmp_path, a=1)
    (tmp_path / "a" / "inner").mkdir()
    host.records["inner"] = SimpleNamespace(
        name="inner", path=tmp_path / "a" / "inner", manifest=SimpleNamespace(api_major=1)
    )
    run_plugin_code(tmp_path / "a" / "util.py", "dep.report(row, 1)")
    run_plugin_code(tmp_path / "a" / "inner" / "util.py", "dep.report(row, 1)")
    assert host.api_warnings.plugins() == ["a", "inner"]
    assert host.sink.plugin_of(str(tmp_path / "ab" / "x.py")) is None  # a sibling prefix


def test_a_hit_from_an_editor_file_is_debug_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    host = FakeHost(tmp_path, vim=1)
    with caplog.at_level(logging.DEBUG):
        dep.report(THEN, 1)  # this test file: not a plugin
    assert list(host.log.entries) == [] and host.api_warnings.plugins() == []
    assert [r.levelno for r in caplog.records if "Plugin API" in r.getMessage()] == [logging.DEBUG]


def test_api_2_is_strict_and_api_1_is_not(tmp_path: Path) -> None:
    host = FakeHost(tmp_path, old=1, new=2)
    run_plugin_code(tmp_path / "old" / "m.py", "dep.report(row, 1)")
    for _ in range(2):  # not once per site: every use raises
        with pytest.raises(dep.PluginApiDeprecationWarning):
            run_plugin_code(tmp_path / "new" / "m.py", "dep.report(row, 1)")
    assert host.api_warnings.plugins() == ["old"]


def test_unrelated_files_are_not_strict(tmp_path: Path) -> None:
    host = FakeHost(tmp_path, new=2)
    assert host.sink.strict_for(__file__) is False
    assert host.sink.strict_for(str(tmp_path / "new" / "x.py")) is True


def test_the_hosts_sink_is_removed_with_it(tmp_path: Path) -> None:
    host = FakeHost(tmp_path, vim=1)
    other = ApiDeprecationSink(host)  # type: ignore[arg-type]
    dep.clear_sink(other)  # not the installed one: nothing happens
    run_plugin_code(tmp_path / "vim" / "a.py", "dep.report(row, 1)")
    dep.clear_sink(host.sink)
    with pytest.warns(dep.PluginApiDeprecationWarning):
        dep.report(THEN, 1)


def test_the_owner_of_a_file_is_cached_until_the_folders_change(tmp_path: Path) -> None:
    host = FakeHost(tmp_path, a=1)
    f = str(tmp_path / "a" / "m.py")
    assert host.sink.plugin_of(f) == ("a", "m.py")
    del host.records["a"]
    assert host.sink.plugin_of(f) is None  # a removed plugin is not served from the cache
    host.records["a"] = SimpleNamespace(
        name="a", path=tmp_path / "a", manifest=SimpleNamespace(api_major=1)
    )
    assert host.sink.plugin_of(f) == ("a", "m.py")
    host.sink.invalidate()
    assert host.sink._owner == {}
