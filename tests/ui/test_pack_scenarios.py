"""Language packs in the running editor (API 1.8.0), through the real install path: the
fixture pack ``toy_pack`` is installed from a local git repository with a tab open, then
disabled / enabled / uninstalled. GUI tests (``-m gui``)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from tests.plugin_helpers import GIT, PluginRepo, isolated_git_env
from tests.ui.conftest import pump
from untitled3000.core.syntax import detect_syntax, get_syntax
from untitled3000.ui.editor import lexers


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
    repo = PluginRepo(tmp_path / "remote", "toy_pack")
    repo.publish("1.0.0")
    results: list[Any] = []
    assert host.manager.install(repo.url, then=results.append)
    assert pump(lambda: not host.manager.busy, timeout=30)
    return host.records["toy_pack"]


def _open(u3k: Any, path: Path) -> Any:
    views: list[Any] = []
    u3k.open_file(path, then=views.append)
    assert pump(lambda: bool(views), timeout=10)
    return views[0]


def test_install_with_an_open_tab_then_disable_and_enable(
    host: Any, u3k: Any, tmp_path: Path
) -> None:
    src = tmp_path / "proj" / "hello.toy"
    src.parent.mkdir()
    src.write_text("let x = error\n", encoding="utf-8")
    view = _open(u3k, src)
    assert view.buffer.syntax == "plain"  # no pack yet

    rec = _install(host, tmp_path)
    assert rec.state == "inactive" and rec.manifest.data_only  # nothing imported
    assert "u3k_plugins.toy_pack" not in sys.modules
    assert pump(lambda: view.buffer.syntax == "toy", timeout=10)  # the open tab follows
    assert lexers.lexer_for("toy") is not None
    assert get_syntax("css").name == "CSS (toy pack)"
    assert u3k.app.settings.get("lsp.servers.toy_ls.languages") == ["toy"]
    assert u3k.app.settings.get("lsp.servers.typescript.enabled") is False  # "replaces"
    assert u3k.app.settings.get("format.formatters.toyfmt.on_save") is True
    assert u3k.debug.margin_wanted(view, False)  # breakpoint margin for toy files
    from untitled3000.core.launch import default_configs

    assert "Toy: Run File" in [c.name for c in default_configs(None, "toy")]

    # disable: everything gone, the editor's own back, the tab detected again
    host.disable("toy_pack")
    assert pump(lambda: view.buffer.syntax == "plain", timeout=10)
    assert detect_syntax(src) == "plain"
    assert lexers.lexer_for("toy") is None
    assert get_syntax("css").name == "CSS"
    assert u3k.app.settings.get("lsp.servers.toy_ls") is None
    assert u3k.app.settings.get("lsp.servers.typescript.enabled") is not False
    assert u3k.app.settings.get("format.formatters.toyfmt") is None
    assert "Toy: Run File" not in [c.name for c in default_configs(None, "toy")]

    host.enable("toy_pack")
    assert pump(lambda: view.buffer.syntax == "toy", timeout=10)


def test_a_picked_syntax_survives_install_and_disable(host: Any, u3k: Any, tmp_path: Path) -> None:
    src = tmp_path / "picked.toy"
    src.write_text("x\n", encoding="utf-8")
    view = _open(u3k, src)
    view.set_syntax("markdown")  # the user's choice
    _install(host, tmp_path)
    pump(lambda: False, timeout=0.3)
    assert view.buffer.syntax == "markdown"
    host.disable("toy_pack")
    pump(lambda: False, timeout=0.3)
    assert view.buffer.syntax == "markdown"


def test_format_on_save_runs_the_packs_formatter(host: Any, u3k: Any, tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    u3k.app.trust.trust(proj)  # pack formatters are trusted_only by default
    src = proj / "f.toy"
    src.write_text("let a = 1\n", encoding="utf-8")
    _install(host, tmp_path)
    view = _open(u3k, src)
    assert view.buffer.syntax == "toy"
    view.SetText("let a = 2\nfn b\n")
    assert u3k.run_command("file.save")
    assert pump(lambda: src.read_text(encoding="utf-8") == "LET a = 2\nFN b\n", timeout=20)
    assert view.GetText() == "LET a = 2\nFN b\n"


def test_the_packs_language_server_reports_problems(host: Any, u3k: Any, tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    u3k.app.trust.trust(proj)  # pack servers are trusted_only by default
    src = proj / "s.toy"
    src.write_text("one error here\n", encoding="utf-8")
    _install(host, tmp_path)
    u3k.open_folder(proj)
    view = _open(u3k, src)
    from untitled3000.ui.editor import decorations

    assert pump(lambda: bool(view.MarkerGet(0) & decorations.MARKER_MASK), timeout=30)


def test_uninstall_waits_for_the_server_and_removes_everything(
    host: Any, u3k: Any, tmp_path: Path
) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    u3k.app.trust.trust(proj)
    src = proj / "u.toy"
    src.write_text("error\n", encoding="utf-8")
    rec = _install(host, tmp_path)
    u3k.open_folder(proj)
    view = _open(u3k, src)
    folder = rec.path
    assert host.manager.uninstall("toy_pack")
    assert pump(lambda: not folder.exists() and not host.manager.busy, timeout=30)
    assert view.buffer.syntax == "plain"
    assert "toy_pack" not in host.records
