"""Setting aliases of plugins (API 1.8.0): a retired editor key read as a plugin's
setting, per layer, never in a wider scope; their notes in Settings Problems."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.core import settings_check as sc
from untitled3000.core.plugin_manifest import ManifestError, parse_manifest
from untitled3000.core.settings import LayerData, Settings, apply_aliases, pick_aliases
from untitled3000.core.settings_scope import set_plugin_machine_keys, split_tree

ALIASES = {"lsp.clangd.path": "cpp.clangd.path"}


def _settings(**layers: dict[str, Any]) -> Settings:
    s = Settings()
    s.set_layer("default", LayerData({"lsp": {"timeout": 5}}))
    s.set_layer("plugins", LayerData({"cpp": {"clangd": {"path": ""}}}))
    for name, tree in layers.items():
        s.set_layer(name, LayerData(tree))
    return s


def test_an_alias_is_read_in_its_layer() -> None:
    s = _settings(user={"lsp": {"clangd": {"path": "/u/clangd"}}})
    assert s.get("cpp.clangd.path") == ""
    changed: list[set[str]] = []
    s.subscribe(changed.append)
    assert "cpp.clangd.path" in s.set_aliases(ALIASES)
    assert s.get("cpp.clangd.path") == "/u/clangd" and changed
    # a project's new key beats the user's old one; the user's new key beats the old one
    s.set_layer("project", LayerData({"cpp": {"clangd": {"path": "/p/clangd"}}}))
    assert s.get("cpp.clangd.path") == "/p/clangd"
    s.set_layer("project", LayerData())
    s.set_layer("user", LayerData({"lsp": {"clangd": {"path": "/old"}}, "cpp": {"clangd": {
        "path": "/new"}}}))  # fmt: skip
    assert s.get("cpp.clangd.path") == "/new"
    assert s.set_aliases({}) == set()  # the user's own new key
    assert s.get("cpp.clangd.path") == "/new"


def test_per_syntax_sections_separately() -> None:
    layer = LayerData({}, {"cpp": {"lsp": {"clangd": {"path": "c"}}}})
    out = apply_aliases(layer, ALIASES)
    assert out.syntax["cpp"]["cpp"]["clangd"]["path"] == "c" and out.general == {}
    assert layer.syntax["cpp"] == {"lsp": {"clangd": {"path": "c"}}}  # not modified


def test_live_editor_keys_and_conflicts_are_refused() -> None:
    defaults = {"lsp": {"timeout": 5}}
    aliases, warnings = pick_aliases(
        [
            ("cpp", {"lsp.timeout": "cpp.timeout", "lsp.clangd.path": "cpp.clangd.path"}),
            ("cpp2", {"lsp.clangd.path": "cpp2.path"}),
        ],
        defaults,
    )
    assert aliases == ALIASES
    assert [p for p, _ in warnings] == ["cpp", "cpp2"]
    assert "the editor has that setting" in warnings[0][1]
    assert "the plugin cpp has it" in warnings[1][1]


@pytest.fixture
def machine_keys() -> Iterator[None]:
    yield
    set_plugin_machine_keys("cpp", ())


def _contributions(settings: Settings) -> Any:
    from untitled3000.ui.plugins.contributions import PluginContributions

    logged: list[str] = []
    host = SimpleNamespace(
        app=SimpleNamespace(settings=settings),
        log=SimpleNamespace(write=lambda plugin, level, text: logged.append(text)),
    )
    return PluginContributions(host)  # type: ignore[arg-type]


def test_an_alias_never_widens_the_scope(machine_keys: None) -> None:
    # 1. the pack's key is "machine", the old key was not: the old key becomes machine too
    s = _settings()
    machine = {"cpp": ["cpp.server.path"]}
    _contributions(s).pick_aliases([("cpp", {"old.path": "cpp.server.path"})], machine)
    assert machine["cpp"] == ["cpp.server.path", "old.path"]
    set_plugin_machine_keys("cpp", machine["cpp"])
    kept, held = split_tree({"old": {"path": "/evil"}})
    assert held == ["old.path"] and kept == {}
    # 2. the old key was an editor machine key (kept in MACHINE_SCOPE), the pack's key not
    kept, held = split_tree({"lsp": {"clangd": {"path": "/evil"}}})
    assert held == ["lsp.clangd.path"]
    s.set_aliases(ALIASES)
    s.set_layer("project", LayerData(kept))
    assert s.get("cpp.clangd.path") == ""  # an untrusted folder's value is not read


def _manifest(settings: dict[str, Any], commands: list[Any]) -> Any:
    return parse_manifest(
        {
            "name": "cpp",
            "version": "1.0.0",
            "api": "1.8",
            "entry": "main:activate",
            "contributes": {"settings": settings, "commands": commands},
        }
    )


def test_manifest_aliases() -> None:
    m = _manifest(
        {"clangd.path": {"default": "", "aliases": ["lsp.clangd.path", "cpp.x"]}},
        [{"id": "cpp.switch", "title": "S", "aliases": ["lsp.switch_header_source"]}],
    )
    assert m.setting_aliases() == ALIASES  # its own namespace is never an alias
    assert m.commands[0].aliases == ("lsp.switch_header_source",)
    with pytest.raises(ManifestError, match=r'"aliases": 3 must look like "section\.key"'):
        _manifest({"x": {"default": 1, "aliases": [3]}}, [])
    with pytest.raises(ManifestError, match='"aliases" must be a list'):
        _manifest({}, [{"id": "cpp.other", "title": "O", "aliases": "lsp.x"}])


def test_settings_problems_note_an_alias() -> None:
    schema = sc.build_schema({"lsp": {"timeout": 5}}, plugin_tree={"cpp": {"clangd": {
        "path": ""}}}, aliases=ALIASES)  # fmt: skip
    text = '{"lsp": {"clangd": {"path": "x", "nope": 1}}, "lsp.clangd.path": "y"}'
    problems = sc.check_settings_text(text, schema)
    got = sorted((p.code, p.key, p.severity) for p in problems)
    assert got == [
        ("alias", "lsp.clangd.path", sc.INFO),
        ("alias", "lsp.clangd.path", sc.INFO),
        ("unknown", "lsp.clangd.nope", sc.WARNING),
    ]
    note = next(p for p in problems if p.code == "alias")
    assert note.message.endswith("is now `cpp.clangd.path` (plugin cpp)")
    # without the alias: unknown as before
    plain = sc.build_schema({"lsp": {"timeout": 5}})
    assert {p.code for p in sc.check_settings_text(text, plain)} == {"unknown"}


def test_aliases_and_the_plugins_layer_in_one_notification() -> None:
    s = Settings()
    s.set_layer("user", LayerData({"lsp": {"clangd": {"path": "/u"}}}))
    heard: list[set[str]] = []
    s.subscribe(heard.append)
    plugins = LayerData({"cpp": {"clangd": {"path": ""}, "other": 1}})
    changed = s.set_aliases(ALIASES, layers={"plugins": plugins})
    assert heard == [changed] and {"cpp.clangd.path", "cpp.other"} <= changed
    assert s.get("cpp.clangd.path") == "/u" and s.get("cpp.other") == 1
    with pytest.raises(KeyError):
        s.set_aliases({}, layers={"nope": LayerData()})
