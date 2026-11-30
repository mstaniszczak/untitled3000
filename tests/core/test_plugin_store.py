from __future__ import annotations

import json
from pathlib import Path

from untitled3000.core.plugin_store import InstalledPlugin, PluginStore


def test_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "plugins.json"
    store = PluginStore(path).load()
    assert list(store) == []
    store.put(
        InstalledPlugin(
            "demo",
            repo_url="https://github.com/me/demo",
            ref="v1.2.0",
            ref_kind="tag",
            version="1.2.0",
            source="git",
            installed="2026-11-28T10:00:00+01:00",
        )
    )
    store.set_enabled("line_tools", False, builtin=True)
    store.save()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["line_tools"] == {"builtin": True, "enabled": False}
    assert data["demo"]["repo_url"] == "https://github.com/me/demo"
    assert "builtin" not in data["demo"]

    again = PluginStore(path).load()
    demo = again.get("demo")
    assert demo is not None and demo.pinned_to_tag and demo.enabled and demo.source == "git"
    assert [p.name for p in again.user_plugins()] == ["demo"]
    assert not again.is_enabled("line_tools")
    assert again.is_enabled("unknown")  # built-ins are enabled unless recorded otherwise


def test_enabling_a_builtin_drops_its_entry(tmp_path: Path) -> None:
    store = PluginStore(tmp_path / "p.json")
    store.set_enabled("line_tools", False, builtin=True)
    assert "line_tools" in store
    store.set_enabled("line_tools", True, builtin=True)
    assert "line_tools" not in store


def test_corrupt_or_odd_files_never_raise(tmp_path: Path) -> None:
    path = tmp_path / "plugins.json"
    path.write_text("{ not json", encoding="utf-8")
    assert list(PluginStore(path).load()) == []
    assert (tmp_path / "plugins.json.bak").exists() or not path.exists()
    path.write_text("[1, 2]", encoding="utf-8")
    assert list(PluginStore(path).load()) == []
    path.write_text(
        '{"a": 5, "b": {"repo_url": 3, "ref_kind": "weird", "source": "ftp", "enabled": 0}}',
        encoding="utf-8",
    )
    items = list(PluginStore(path).load())
    assert [p.name for p in items] == ["b"]
    b = items[0]
    assert (b.repo_url, b.ref_kind, b.source, b.enabled) == ("", "", "local", True)


def test_monorepo_fields_are_optional(tmp_path: Path) -> None:
    path = tmp_path / "plugins.json"
    store = PluginStore(path)
    store.put(InstalledPlugin("root", repo_url="https://x/root", ref="v1.0.0", ref_kind="tag"))
    store.put(
        InstalledPlugin(
            "vim",
            repo_url="https://github.com/me/plugins",
            ref="vim/v0.1.0",
            ref_kind="tag",
            source="git",
            subdir="vim",
            tag_prefix="vim/",
            commit="abc123",
            pinned=True,
        )
    )
    store.save()
    data = json.loads(path.read_text(encoding="utf-8"))
    # a plugin at a repository root is written exactly as before
    assert not {"subdir", "tag_prefix", "commit", "pinned"} & set(data["root"])
    assert data["vim"]["subdir"] == "vim" and data["vim"]["tag_prefix"] == "vim/"
    assert data["vim"]["commit"] == "abc123" and data["vim"]["pinned"] is True
    again = PluginStore(path).load()
    assert again.get("vim") == store.get("vim")
    assert again.get("root") == store.get("root")
    path.write_text('{"x": {"repo_url": "u", "subdir": 5, "pinned": "yes"}}', encoding="utf-8")
    x = PluginStore(path).load().get("x")
    assert x is not None and (x.subdir, x.pinned) == ("", False)


def test_remove(tmp_path: Path) -> None:
    store = PluginStore(tmp_path / "p.json")
    store.put(InstalledPlugin("x"))
    assert store.remove("x") is not None
    assert store.remove("x") is None
