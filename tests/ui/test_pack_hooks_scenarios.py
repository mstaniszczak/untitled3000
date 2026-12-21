"""Python hooks of language packs in the running editor (API 1.8.0), through the real install
path: the fixture pack ``hook_pack`` (language ``hooky``) is installed from a local git
repository; its server start hook shapes the server's command line, environment and
initialization options; its command asks the server through ``ctx.lsp`` (also through the
old command id it aliases); its menu entry sits next to the editor's own; its debugger's
templates are offered by a project marker. GUI tests (``-m gui``)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.plugin_helpers import GIT, PluginRepo, isolated_git_env
from tests.ui.conftest import pump
from untitled3000.core.settings import LayerData

pytestmark = pytest.mark.gui


@pytest.fixture
def host(u3k: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    if GIT is None:
        pytest.skip("git not found")
    for k, v in isolated_git_env(tmp_path / "gitcfg").items():
        monkeypatch.setenv(k, v)
    h = u3k.app.plugins
    h.start(defer=False)
    yield h
    h.shutdown()


def _install(host: Any, tmp_path: Path) -> Any:
    repo = PluginRepo(tmp_path / "remote", "hook_pack")
    repo.publish("1.0.0")
    results: list[Any] = []
    assert host.manager.install(repo.url, then=results.append)
    assert pump(lambda: not host.manager.busy, timeout=60)
    return host.records["hook_pack"]


def _open(u3k: Any, path: Path) -> Any:
    views: list[Any] = []
    u3k.open_file(path, then=views.append)
    assert pump(lambda: bool(views), timeout=10)
    return views[0]


def _project(u3k: Any, tmp_path: Path) -> Path:
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.hky").write_text("x = 1\n", encoding="utf-8")
    (proj / "a.hkh").write_text("x\n", encoding="utf-8")
    u3k.app.trust.trust(proj)
    u3k.open_folder(proj)
    return proj


def _read(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None


@pytest.mark.lsp
def test_the_server_start_hook_shapes_the_server(host: Any, u3k: Any, tmp_path: Path) -> None:
    log = tmp_path / "server.json"
    u3k.app.settings.set_layer(
        "user", LayerData({"hook_pack": {"server": {"flag": "on", "log": str(log)}}})
    )
    proj = _project(u3k, tmp_path)
    _install(host, tmp_path)
    view = _open(u3k, proj / "a.hky")
    assert view.buffer.syntax == "hooky"
    assert pump(lambda: _read(log) is not None, timeout=30)  # activated on its language
    seen = _read(log)
    assert seen is not None
    assert "--flag=on" in seen["argv"] and f"--log={log}" in seen["argv"]
    assert seen["env"] == "on"
    assert seen["init"] == {"fromHook": True, "trusted": True}

    # a change of the pack's setting restarts the server with the new command line
    log.unlink()
    u3k.app.settings.set_layer(
        "user", LayerData({"hook_pack": {"server": {"flag": "two", "log": str(log)}}})
    )
    assert pump(lambda: _read(log) is not None, timeout=30)
    again = _read(log)
    assert again is not None and "--flag=two" in again["argv"]


@pytest.mark.lsp
def test_a_refusing_hook_is_shown_and_nothing_starts(host: Any, u3k: Any, tmp_path: Path) -> None:
    u3k.app.settings.set_layer("user", LayerData({"hook_pack": {"server": {"flag": "refuse"}}}))
    proj = _project(u3k, tmp_path)
    _install(host, tmp_path)
    view = _open(u3k, proj / "a.hky")
    manager = view.lsp_doc.manager if view.lsp_doc is not None else None
    assert manager is not None

    def state() -> str | None:
        details = manager.describe().result(5)
        return next((str(d.state) for d in details if d.name == "hook_ls"), None)

    assert pump(lambda: state() == "missing", timeout=30)  # refused: not started


@pytest.mark.lsp
def test_the_packs_command_asks_its_server_through_ctx_lsp(
    host: Any, u3k: Any, tmp_path: Path
) -> None:
    proj = _project(u3k, tmp_path)
    _install(host, tmp_path)
    view = _open(u3k, proj / "a.hky")
    u3k.focus_view(view)
    assert pump(lambda: u3k.active_view() is view)
    assert u3k.run_command("hook_pack.switch_header_source")
    header = (proj / "a.hkh").resolve()
    assert pump(lambda: u3k.find_view(header) is not None, timeout=30)

    # the old id it aliases runs it too (key bindings, menu entries)
    u3k.focus_view(view)
    assert pump(lambda: u3k.active_view() is view)
    assert u3k.close_view(u3k.find_view(header))
    assert u3k.run_command("lsp.hooky_switch_header_source")
    assert pump(lambda: u3k.find_view(header) is not None, timeout=30)


def test_the_menu_entry_sits_next_to_the_editors(host: Any, u3k: Any, tmp_path: Path) -> None:
    from untitled3000.core import jsonc

    _install(host, tmp_path)
    data = Path(__file__).resolve().parents[2] / "src" / "untitled3000" / "data"
    spec = host.contributions.extend_menu(jsonc.load(data / "default_menu.jsonc"))
    code = next(t for t in spec if str(t["caption"]).replace("&", "") == "Code")
    ids = [c.get("command") if isinstance(c, dict) else c for c in code["children"]]
    i = ids.index("lsp.find_references")
    assert ids[i + 1] == "hook_pack.switch_header_source"
    bar = u3k.GetMenuBar()
    assert bar is not None and bar.FindMenu("Code") != -1


def test_templates_offered_by_a_project_marker(host: Any, u3k: Any, tmp_path: Path) -> None:
    proj = _project(u3k, tmp_path)
    (proj / "hooky.toml").write_text("", encoding="utf-8")
    _install(host, tmp_path)
    created = proj / ".untitled" / "launch.json"
    assert u3k.run_command("debug.open_launch_json")
    assert pump(created.is_file, timeout=30)
    text = created.read_text(encoding="utf-8")
    assert "commented example, kept as written" in text  # the pack's starter file
    assert "${workspaceFolder}/a.hky" in text  # the templates hook's value
