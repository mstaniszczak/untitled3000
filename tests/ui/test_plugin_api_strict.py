"""Strict built-ins (Plugin API 1.11.0): every built-in plugin and every fixture plugin of the
test suite activates with ``U3K_PLUGIN_API_DEPRECATIONS=error``, so none of them uses a retired
spelling **while activating**. It covers `activate()` only, not the commands, events and
callbacks a plugin runs later (the static lint of R10f and the plugins' own tests cover those).
(Fixtures that fail on purpose, need a download or start a process are left out.)"""

from __future__ import annotations

import shutil
import sys
from typing import Any

import pytest

from tests.plugin_helpers import FIXTURES
from tests.ui.conftest import pump
from untitled3000.api import _deprecation
from untitled3000.core.plugin_store import InstalledPlugin

#: fixtures that do not activate cleanly by design / need more than a copy of the folder
LEFT_OUT = {
    "bad_manifest",
    "boom",
    "forbidden",
    "needs_pkgs",
    "backend_demo",
    "oldspell",  # uses a retired spelling on purpose (tests/ui/test_plugin_api_warnings_ui.py)
}
#: still on a retired spelling (none: every fixture is migrated)
PENDING: dict[str, str] = {}


@pytest.fixture
def strict_host(u3k: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv(_deprecation.ENV_VAR, "error")
    host = u3k.app.plugins
    host.start(defer=False)
    yield host
    host.shutdown()
    for mod in [m for m in sys.modules if m.startswith("u3k_plugins")]:
        del sys.modules[mod]


def fixture_names() -> list[str]:
    return sorted(
        p.name for p in FIXTURES.iterdir() if p.is_dir() and p.name not in LEFT_OUT | set(PENDING)
    )


def test_builtin_plugins_activate_in_error_mode(strict_host: Any) -> None:
    builtin = [r for r in strict_host.records.values() if r.builtin]
    assert builtin
    for rec in builtin:
        assert strict_host.activate(rec.name), (rec.name, rec.error)
        assert rec.state == "active"
    assert not [e for e in strict_host.log.entries if "deprecated" in e.message]


@pytest.mark.parametrize("name", fixture_names())
def test_fixture_plugins_activate_in_error_mode(strict_host: Any, name: str) -> None:
    dest = strict_host.app.paths.plugins_dir / name
    shutil.copytree(FIXTURES / name, dest)
    rec = strict_host.add_user_plugin(InstalledPlugin(name))
    strict_host.activate(name)
    pump(lambda: False, timeout=0.1)
    bad = [e for e in strict_host.log.entries if "deprecated" in e.message]
    assert not bad, [e.message for e in bad]
    assert rec.state in ("active", "inactive"), (rec.state, rec.error)


# == the mechanism end to end: a plugin that uses a retired spelling =============================
SOURCE = """
def activate(ctx):
    ctx.on_will_save(lambda save: None, languages=["python"])
"""


def old_plugin(host: Any, api: int | None) -> Any:
    folder = host.app.paths.plugins_dir / "oldspell"
    folder.mkdir(parents=True)
    manifest = (
        '{"name": "oldspell", "version": "1.0.0", "entry": "main:activate", '
        '"min_editor_version": "0.0.1", "activation": []' + (f', "api": {api}' if api else "") + "}"
    )
    (folder / "plugin.json").write_text(manifest, encoding="utf-8")
    (folder / "main.py").write_text(SOURCE, encoding="utf-8")
    return host.add_user_plugin(InstalledPlugin("oldspell"))


def test_a_retired_spelling_is_a_log_warning_and_nothing_else(
    u3k: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = u3k.app.plugins
    host.start(defer=False)
    try:
        before = u3k.status.GetStatusText(0)
        rec = old_plugin(host, None)
        assert host.activate("oldspell") and rec.state == "active"
        [entry] = [e for e in host.log.entries if "deprecated" in e.message]
        assert (entry.plugin, entry.level) == ("oldspell", "warning")
        assert "on_will_save(languages=)" in entry.message
        assert entry.message.endswith("(oldspell/main.py:3)")
        assert host.api_warnings.count("oldspell") == 1
        assert u3k.status.GetStatusText(0) == before  # no status-bar message
    finally:
        host.shutdown()
        for mod in [m for m in sys.modules if m.startswith("u3k_plugins")]:
            del sys.modules[mod]


def test_api_2_in_the_manifest_makes_the_same_use_an_error(u3k: Any) -> None:
    host = u3k.app.plugins
    host.start(defer=False)
    try:
        rec = old_plugin(host, 2)
        assert rec.manifest is not None and rec.manifest.api_major == 2
        assert not host.activate("oldspell")
        assert rec.state == "failed" and "PluginApiDeprecationWarning" in " ".join(
            e.message for e in host.log.entries
        )
        assert host.api_warnings.count("oldspell") == 0
    finally:
        host.shutdown()
        for mod in [m for m in sys.modules if m.startswith("u3k_plugins")]:
            del sys.modules[mod]


def test_reload_forgets_a_fixed_call_site_and_reports_an_unfixed_one_again(u3k: Any) -> None:
    host = u3k.app.plugins
    host.start(defer=False)
    try:
        rec = old_plugin(host, None)
        assert host.activate("oldspell")
        assert host.api_warnings.count("oldspell") == 1
        assert host.reload("oldspell")  # not fixed: reported again, not remembered as seen
        warned = [e for e in host.log.entries if "deprecated" in e.message]
        assert len(warned) == 2 and host.api_warnings.count("oldspell") == 1
        (rec.path / "main.py").write_text(
            SOURCE.replace(', languages=["python"]', ""), encoding="utf-8"
        )
        assert host.reload("oldspell")  # fixed: its warnings are gone
        assert host.api_warnings.count("oldspell") == 0
        assert len([e for e in host.log.entries if "deprecated" in e.message]) == 2
        host.deactivate("oldspell")
        assert host.api_warnings.plugins() == []
        host.remove_user_plugin("oldspell")
        assert host.api_warnings.plugins() == []
    finally:
        host.shutdown()
        for mod in [m for m in sys.modules if m.startswith("u3k_plugins")]:
            del sys.modules[mod]


def test_removing_a_running_plugin_deactivates_it(u3k: Any) -> None:
    host = u3k.app.plugins
    host.start(defer=False)
    try:
        folder = host.app.paths.plugins_dir / "runner"
        folder.mkdir(parents=True)
        (folder / "plugin.json").write_text(
            '{"name": "runner", "version": "1.0.0", "entry": "main:activate", '
            '"min_editor_version": "0.0.1", "activation": []}',
            encoding="utf-8",
        )
        (folder / "main.py").write_text(
            "def activate(ctx):\n    pass\n\ndef deactivate():\n    pass\n",
            encoding="utf-8",
        )
        rec = host.add_user_plugin(InstalledPlugin("runner"))
        assert host.activate("runner") and rec.runtime is not None
        rt = rec.runtime
        host.remove_user_plugin("runner")
        assert rt.stopped and rec.runtime is None and "runner" not in host.records
        assert any("deactivated" in e.message for e in host.log.entries if e.plugin == "runner")
    finally:
        host.shutdown()
        for mod in [m for m in sys.modules if m.startswith("u3k_plugins")]:
            del sys.modules[mod]
