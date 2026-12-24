"""The static check for retired Plugin API names (``core/plugin_api_lint.py``): one test per
table row, the limits of the heuristic (aliasing), the bounds and the command line."""

from __future__ import annotations

from pathlib import Path

import pytest

from untitled3000.api._deprecation import DEPRECATIONS
from untitled3000.core import plugin_api_lint as lint
from untitled3000.core.plugin_api_warnings import PluginApiWarnings


def found(source: str) -> list[tuple[str, int]]:
    return [(h.label, h.line) for h in lint.scan_source(source)]


def test_keyword_rows() -> None:
    src = (
        "def activate(ctx):\n"
        "    window.open_file(p, then=cb)\n"
        "    ctx.window.open_file(p, line=3)\n"  # not retired
        "    ctx.on_will_save(fn, languages=['python'])\n"
        "    ctx.on_will_save(fn, syntaxes=['python'])\n"
    )
    assert found(src) == [
        ("Window.open_file(then=)", 2),
        ("PluginContext.on_will_save(languages=)", 4),
    ]


def test_every_keyword_row_of_the_table_is_found() -> None:
    for dep in (d for d in DEPRECATIONS if d.kind == "keyword"):
        hits = lint.scan_source(f"x.{dep.name}(1, {dep.keyword}=2)\n")
        assert [h.dep.id for h in hits] == [dep.id]


def test_plugin_context_names_that_are_not_api() -> None:
    src = (
        "def activate(ctx):\n"
        "    ctx.host\n"
        "    ctx.record = 1\n"
        "    ctx.window\n"  # API
        "    ctx.on_will_save\n"  # API
        "    ctx.settings.get('a')\n"  # API
    )
    assert found(src) == [("PluginContext.host", 2), ("PluginContext.record", 3)]


def test_context_bound_by_annotation_activate_parameter_alias_and_self() -> None:
    src = (
        "from untitled3000 import api\n"
        "def activate(c):\n"
        "    c.host\n"  # first parameter of activate
        "def helper(x: api.PluginContext, y: 'PluginContext'):\n"
        "    x.rt\n"
        "    y.rt\n"
        "class P:\n"
        "    def __init__(self, ctx):\n"
        "        self.ctx = ctx\n"
        "        alias = ctx\n"
        "        alias.record\n"
        "    def go(self):\n"
        "        self.ctx.host\n"
    )
    assert found(src) == [
        ("PluginContext.host", 3),
        ("PluginContext.rt", 5),
        ("PluginContext.rt", 6),
        ("PluginContext.record", 11),
        ("PluginContext.host", 13),
    ]


def test_editor_on_views_and_frame_on_windows() -> None:
    src = (
        "def f(view, active_view, v: View, w: api.Window, ctx):\n"
        "    view.editor\n"
        "    active_view.editor\n"
        "    v.editor\n"
        "    w.frame\n"
        "    ctx.window.frame\n"
        "    self.window.frame\n"
        "    cur = ctx.window.active_view\n"
        "    cur.editor\n"
        "    other.editor\n"  # a name that does not look like a view: not reported
        "    view.frame\n"  # only the rows of the table
    )
    assert found(src) == [
        ("View.editor", 2),
        ("View.editor", 3),
        ("View.editor", 4),
        ("Window.frame", 5),
        ("Window.frame", 6),
        ("Window.frame", 7),
        ("View.editor", 9),
    ]


def test_the_heuristic_misses_what_it_cannot_follow() -> None:
    src = (
        "def activate(ctx):\n"
        "    c = make(ctx)\n"  # a call result: not an alias
        "    c.host\n"
        "    getattr(ctx, 'host')\n"
        "    kw = {'then': cb}\n"
        "    window.open_file(p, **kw)\n"
        "def other(thing):\n"
        "    thing.host\n"  # not bound to a context
    )
    assert found(src) == []


def test_a_file_that_does_not_parse_is_skipped() -> None:
    assert lint.scan_source("def (:\n") == []
    assert lint.scan_source("x = '\0'\n") == []


def test_scan_plugin_bounds_and_skips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("def activate(ctx):\n    ctx.host\n", encoding="utf-8")
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "b.py").write_text("ctx.host\n", encoding="utf-8")
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "c.py").write_text("ctx.host\n", encoding="utf-8")
    (tmp_path / "bad.py").write_bytes(b"\xff\xfe ctx.host")
    hits = lint.scan_plugin(tmp_path, skip=["backend"])
    assert [(h.file, h.line) for h in hits] == [("pkg/a.py", 2)]
    monkeypatch.setattr(lint, "MAX_FILE_BYTES", 5)
    assert lint.scan_plugin(tmp_path, skip=["backend"]) == []
    monkeypatch.setattr(lint, "MAX_FILE_BYTES", 10**6)
    monkeypatch.setattr(lint, "MAX_HITS", 1)
    (tmp_path / "pkg" / "d.py").write_text("ctx.host\nctx.rt\n", encoding="utf-8")
    assert len(lint.scan_plugin(tmp_path, skip=["backend"])) == 1


def test_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "main.py").write_text(
        "def activate(ctx):\n    ctx.host\n", encoding="utf-8"
    )
    assert lint.main([str(tmp_path / "demo")]) == 1
    out = capsys.readouterr().out
    assert "demo/main.py:2" in out and "PluginContext.host" in out and "heuristic" in out
    (tmp_path / "demo" / "main.py").write_text("def activate(ctx):\n    pass\n", encoding="utf-8")
    assert lint.main([str(tmp_path / "demo")]) == 0
    assert lint.main([str(tmp_path / "missing")]) == 2


def test_the_report_has_a_separate_section_without_repeating_runtime_hits() -> None:
    from untitled3000.api._deprecation import by_id
    from untitled3000.core.plugin_api_warnings import ApiWarningSite

    store = PluginApiWarnings()
    seen: list[str] = []
    store.listeners.append(seen.append)
    assert "No plugin used" in store.text()
    hits = lint.scan_source(
        "def activate(ctx):\n    ctx.on_will_save(f, languages=[])\n    ctx.host\n", "main.py"
    )
    store.set_static("demo", hits)
    assert seen == ["demo"] and store.count("demo") == 0  # the manager's line: runtime only
    text = store.text()
    assert "demo\n====" in text
    assert "heuristic" in text and text.index("heuristic") < text.index("demo/main.py:3")
    assert "  at demo/main.py:2\n" in text and "  at demo/main.py:3\n" in text
    store.record(
        "demo",
        by_id("plugin_context.on_will_save.languages"),
        ApiWarningSite("demo/main.py", 2, "x"),
    )
    text = store.text()
    assert text.count("demo/main.py:2") == 1  # reported at runtime: not repeated
    assert "  at demo/main.py:3\n" in text
    store.set_static("demo", [])
    assert "heuristic" not in store.text()
    store.set_static("demo", hits)
    store.clear("demo")
    assert "No plugin used" in store.text()
