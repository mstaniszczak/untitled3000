"""Offering a language pack in the running editor, with real tabs and the real install path
(a local git repository stands in for the plugins repository). GUI tests (``-m gui``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.plugin_helpers import GIT, PluginRepo, isolated_git_env
from tests.ui.conftest import pump
from untitled3000.core.pack_catalogue import Catalogue, CataloguePack
from untitled3000.ui import dialogs


@pytest.fixture
def host(u3k: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    if GIT is None:
        pytest.skip("git not found")
    for k, v in isolated_git_env(tmp_path / "gitcfg").items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(dialogs, "confirm", lambda *a, **k: True)
    h = u3k.app.plugins
    h.start(defer=False)
    yield h
    h.shutdown()


@pytest.fixture
def toy_repo(host: Any, tmp_path: Path) -> PluginRepo:
    repo = PluginRepo(tmp_path / "remote", "toy_pack")
    repo.publish("1.0.0")
    # built directly: the shipped rules accept https URLs only, a local repository is a file: URL
    pack = CataloguePack(
        name="toy_pack",
        display_name="Toy",
        description="Toy files.",
        url=repo.url,
        extensions=("toy",),
    )
    host.pack_offers._catalogue = Catalogue((pack,))
    return repo


def _open(u3k: Any, path: Path) -> Any:
    path.parent.mkdir(exist_ok=True)
    path.write_text("let x = 1\n", encoding="utf-8")
    views: list[Any] = []
    u3k.open_file(path, then=views.append)
    assert pump(lambda: bool(views), timeout=10)
    return views[0]


def test_bar_is_shown_and_install_turns_the_tab_into_the_language(
    host: Any, u3k: Any, toy_repo: PluginRepo, tmp_path: Path
) -> None:
    view = _open(u3k, tmp_path / "proj" / "a.toy")
    bar = view.page.pack_bar
    assert bar.IsShown() and "Toy support is available as a plugin" in bar.label.GetLabel()
    assert list(bar.buttons) == ["Install", "Not now", "Never for .toy"]
    bar.press("Install")
    assert not bar.IsShown()
    assert pump(lambda: "toy_pack" in host.records and not host.manager.busy, timeout=30)
    assert pump(lambda: view.buffer.syntax == "toy", timeout=10)


def test_not_now_and_a_second_file_of_the_session(
    host: Any, u3k: Any, toy_repo: PluginRepo, tmp_path: Path
) -> None:
    view = _open(u3k, tmp_path / "proj" / "a.toy")
    view.page.pack_bar.press("Not now")
    assert not view.page.pack_bar.IsShown()
    other = _open(u3k, tmp_path / "proj" / "b.toy")
    assert other.page._pack_bar is None or not other.page.pack_bar.IsShown()
    assert "toy_pack" not in host.records


def test_never_is_remembered_and_reset_brings_the_offer_back(
    host: Any, u3k: Any, toy_repo: PluginRepo, tmp_path: Path
) -> None:
    view = _open(u3k, tmp_path / "proj" / "a.toy")
    view.page.pack_bar.press("Never for .toy")
    host.pack_offers.offered.clear()  # as if in a new session
    other = _open(u3k, tmp_path / "proj" / "b.toy")
    assert other.page._pack_bar is None or not other.page.pack_bar.IsShown()
    u3k.run_command("plugins.reset_pack_offers")
    third = _open(u3k, tmp_path / "proj" / "c.toy")
    assert third.page.pack_bar.IsShown()


def test_find_language_pack_command_for_the_active_file(
    host: Any, u3k: Any, toy_repo: PluginRepo, tmp_path: Path
) -> None:
    from untitled3000.core.settings import parse_settings_object

    u3k.app.settings.set_layer("user", parse_settings_object({"plugins": {"offer_packs": False}}))
    view = _open(u3k, tmp_path / "proj" / "a.toy")
    assert view.page._pack_bar is None  # the setting is off: no automatic bar
    u3k.run_command("plugins.find_language_pack")
    assert view.page.pack_bar.IsShown()
    assert list(view.page.pack_bar.buttons) == ["Install", "Not now"]


def test_a_plugin_waits_for_its_required_pack(
    host: Any, u3k: Any, toy_repo: PluginRepo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.ui.plugins.pack_offers import PackOffers

    monkeypatch.setattr(PackOffers, "after_install", lambda self, rec: None)  # no dialog
    dep = PluginRepo(tmp_path / "remote2", "sample_tools")
    dep.publish("1.0.0", requires_packs=["toy_pack"])
    assert host.manager.install(dep.url)
    assert pump(lambda: not host.manager.busy, timeout=30)
    rec = host.records["sample_tools"]
    assert rec.state == "invalid" and "toy_pack" in rec.error
    assert host.manager.install(toy_repo.url)
    assert pump(lambda: not host.manager.busy, timeout=30)
    assert pump(lambda: host.records["sample_tools"].state in ("inactive", "active"), timeout=10)


def test_the_cpp_offer_after_old_settings_says_it_is_a_plugin_now(
    host: Any, u3k: Any, tmp_path: Path
) -> None:
    """The C / C++ upgrade path (core/cpp_upgrade.py): a user with 0.9's clangd settings
    opens a .cpp file without the pack."""
    from untitled3000.core.settings import parse_settings_object

    pack = CataloguePack(
        name="cpp",
        display_name="C / C++",
        description="C and C++.",
        url="https://example.com/plugins#cpp",
        extensions=("cpp",),
    )
    host.pack_offers._catalogue = Catalogue((pack,))
    u3k.app.settings.set_layer(
        "user", parse_settings_object({"lsp": {"clangd": {"path": "/x/clangd"}}})
    )
    view = _open(u3k, tmp_path / "proj" / "a.cpp")
    assert view.buffer.syntax == "plain"
    bar = view.page.pack_bar
    assert pump(lambda: bar.IsShown(), timeout=10)
    assert bar.label.GetLabel() == "C / C++ support is a plugin now"
