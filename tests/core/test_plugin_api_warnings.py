"""The session's hits of retired Plugin API names, per plugin (core/plugin_api_warnings.py)."""

from __future__ import annotations

from untitled3000.api import _deprecation as dep
from untitled3000.core.plugin_api_warnings import MAX_SITES, ApiWarningSite, PluginApiWarnings

THEN = dep.by_id("window.open_file.then")
LANG = dep.by_id("plugin_context.on_will_save.languages")


def site(line: int, where: str = "vim/main.py") -> ApiWarningSite:
    return ApiWarningSite(where, line, "Window.open_file(then=)")


def test_count_is_the_number_of_different_deprecations() -> None:
    w = PluginApiWarnings()
    assert w.plugins() == [] and w.count("vim") == 0
    w.record("vim", THEN, site(447))
    w.record("vim", THEN, site(500))
    w.record("vim", LANG, site(10))
    w.record("c64_asm", THEN, site(953, "c64_asm/debugger.py"))
    assert w.plugins() == ["c64_asm", "vim"]
    assert w.count("vim") == 2 and w.count("c64_asm") == 1
    [then, lang] = w.entries("vim")
    assert then.dep is THEN and [s.line for s in then.sites] == [447, 500]
    assert lang.dep is LANG


def test_the_same_site_twice_is_one_site_and_sites_are_bounded() -> None:
    w = PluginApiWarnings()
    w.record("vim", THEN, site(1))
    w.record("vim", THEN, site(1))
    assert len(w.entries("vim")[0].sites) == 1
    for i in range(MAX_SITES + 50):
        w.record("vim", THEN, site(i + 10))
    assert len(w.entries("vim")[0].sites) == MAX_SITES


def test_entries_are_a_snapshot() -> None:
    w = PluginApiWarnings()
    w.record("vim", THEN, site(1))
    snap = w.entries("vim")
    snap[0].sites.clear()
    assert len(w.entries("vim")[0].sites) == 1


def test_clear_one_plugin_or_all_and_listeners_hear_it() -> None:
    w = PluginApiWarnings()
    heard: list[str] = []
    w.listeners.append(heard.append)
    w.record("vim", THEN, site(1))
    w.record("c64_asm", THEN, site(2))
    w.clear("vim")
    assert w.plugins() == ["c64_asm"]
    w.clear()
    assert w.plugins() == [] and heard == ["vim", "c64_asm", "vim", ""]


def test_text_lists_plugin_deprecation_sites_replacement_removal_and_guide() -> None:
    w = PluginApiWarnings()
    assert "No plugin used" in w.text()
    w.record("vim", THEN, site(447))
    w.record("vim", THEN, site(500))
    text = w.text()
    assert text.splitlines()[0] == "vim"
    for part in (
        "Window.open_file(then=): deprecated since 1.11.0, removed in 2.0.0",
        "use: the Pending it returns: window.open_file(path).then(fn)",
        "at vim/main.py:447",
        "at vim/main.py:500",
        "docs/dev/plugin-api-2.md#p1-open-file",
    ):
        assert part in text
    assert "No plugin used" in w.text(["other"])
