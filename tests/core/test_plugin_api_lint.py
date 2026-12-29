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


HEAD = "from untitled3000 import api\n"


def test_keyword_rows_on_a_context_or_window_only() -> None:
    src = (
        HEAD
        + "def activate(ctx):\n"
        + "    ctx.window.open_file(p, then=cb)\n"  # 3
        + "    ctx.window.open_file(p, line=3)\n"  # not retired
        + "    ctx.on_will_save(fn, languages=['python'])\n"  # 5
        + "    ctx.on_will_save(fn, syntaxes=['python'])\n"
        + "    window = ctx.window\n"
        + "    window.open_file(p, then=cb)\n"  # 8
    )
    assert found(src) == [
        ("Window.open_file(then=)", 3),
        ("PluginContext.on_will_save(languages=)", 5),
        ("Window.open_file(then=)", 8),
    ]


def test_every_keyword_row_of_the_table_is_found() -> None:
    kinds = {"Window": "ctx.window", "PluginContext": "ctx"}
    for dep in (d for d in DEPRECATIONS if d.kind == "keyword"):
        hits = lint.scan_source(
            f"def activate(ctx):\n    {kinds[dep.owner]}.{dep.name}(1, {dep.keyword}=2)\n"
        )
        assert [h.dep.id for h in hits] == [dep.id]


def test_plugin_context_names_that_are_not_api() -> None:
    src = (
        "def activate(ctx):\n"
        "    ctx.host\n"
        "    ctx.record = 1\n"
        "    ctx._rt\n"  # underscore names are reported too, like at runtime
        "    ctx.window\n"  # API
        "    ctx.on_will_save\n"  # API
        "    ctx.settings.get('a')\n"  # API
    )
    assert found(src) == [
        ("PluginContext.host", 2),
        ("PluginContext.record", 3),
        ("PluginContext._rt", 4),
    ]


def test_context_bound_by_annotation_alias_self_and_closure() -> None:
    src = (
        HEAD
        + "def helper(x: api.PluginContext, y: 'api.PluginContext', z: api.PluginContext | None):\n"
        + "    x.rt\n"  # 3
        + "    y.rt\n"  # 4
        + "    z.rt\n"  # 5
        + "class P:\n"
        + "    def __init__(self, ctx: api.PluginContext):\n"
        + "        self.ctx = ctx\n"
        + "        alias = ctx\n"
        + "        alias.record\n"  # 10
        + "        def inner():\n"
        + "            return ctx.host\n"  # 12
        + "    def go(self):\n"
        + "        self.ctx.host\n"  # 14
        + "class Q:\n"
        + "    def go(self):\n"
        + "        self.ctx.host\n"  # 17: another class, the name holds the context all over
    )
    assert [line for _, line in found(src)] == [3, 4, 5, 10, 12, 14, 17]


def test_names_that_merely_look_like_a_context_are_not_one() -> None:
    src = (
        "import ssl\n"
        "def fetch(ctx):\n"  # an unrelated parameter called ctx
        "    ctx.host\n"
        "def tls():\n"
        "    ctx = ssl.create_default_context()\n"
        "    ctx.wrap_socket(s)\n"
        "class T:\n"
        "    def __init__(self):\n"
        "        self.ctx = ssl.create_default_context()\n"
        "    def go(self):\n"
        "        self.ctx.wrap_socket(s)\n"
        "def activate(ctx):\n"
        "    ctx = something_else()\n"  # reassigned: no longer proven
        "    ctx.host\n"
    )
    assert found(src) == []


def test_activate_binds_only_a_module_level_function() -> None:
    src = (
        "class Formatter:\n"
        "    def activate(self):\n"
        "        self.host\n"
        "        self.record\n"
        "    @classmethod\n"
        "    def activate(cls, other):\n"
        "        other.host\n"
        "def activate(ctx):\n"
        "    ctx.host\n"  # 9
    )
    assert found(src) == [("PluginContext.host", 9)]


def test_editor_on_views_and_frame_on_windows_with_a_proven_origin() -> None:
    src = (
        HEAD
        + "def f(v: api.View, w: api.Window, ctx: api.PluginContext, other):\n"
        + "    v.editor\n"  # 3
        + "    w.frame\n"  # 4
        + "    ctx.window.frame\n"  # 5
        + "    cur = ctx.window.active_view\n"
        + "    cur.editor\n"  # 7
        + "    cur2 = w.active_view()\n"
        + "    cur2.editor\n"  # 9
        + "    new = w.new_file()\n"
        + "    new.editor\n"  # 11
        + "    win = v.window\n"
        + "    win.frame\n"  # 13
        + "    other.editor\n"
        + "    other.frame\n"
        + "    v.frame\n"  # a view has no .frame row
    )
    assert [line for _, line in found(src)] == [3, 4, 5, 7, 9, 11, 13]


def test_own_widgets_called_view_or_window_are_not_the_api() -> None:
    src = (
        "import wx\n"
        "from mylib import View, Window\n"
        "class Frame(wx.Frame):\n"
        "    def __init__(self, window: wx.Window, view: View, active_view):\n"
        "        self.window = window\n"
        "        window.frame\n"
        "        view.editor\n"
        "        active_view.editor\n"
        "        self.window.frame\n"
        "def f(my_view: Window, window):\n"
        "    my_view.frame\n"
        "    window.frame\n"
        "    window.open_file(p, then=cb)\n"
    )
    assert found(src) == []


def test_an_own_open_file_with_a_then_keyword_is_not_the_api() -> None:
    src = (
        "class Opener:\n"
        "    def open_file(self, path, then=None): ...\n"
        "    def go(self):\n"
        "        self.open_file(p, then=cb)\n"
        "        self.editor.open_file(p, then=cb)\n"
        "def activate(ctx):\n"
        "    helper.open_file(p, then=cb)\n"
    )
    assert found(src) == []


def test_the_heuristic_misses_what_it_cannot_follow() -> None:
    src = (
        "def activate(ctx):\n"
        "    c = make(ctx)\n"  # a call result: not an alias
        "    c.host\n"
        "    getattr(ctx, 'host')\n"
        "    kw = {'then': cb}\n"
        "    ctx.window.open_file(p, **kw)\n"
        "    for w in ctx.window.views:\n"
        "        w.editor\n"
    )
    assert found(src) == []


def test_a_file_that_does_not_parse_is_skipped() -> None:
    assert lint.scan_source("def (:\n") == []
    assert lint.scan_source("x = '\0'\n") == []


def test_the_context_attribute_is_learned_across_the_files_of_a_plugin(tmp_path: Path) -> None:
    (tmp_path / "main.py").write_text(
        "from untitled3000 import api\n"
        "class Core:\n"
        "    def __init__(self, ctx: api.PluginContext):\n"
        "        self.ctx = ctx\n"
        "def activate(ctx):\n"
        "    Core(ctx)\n",
        encoding="utf-8",
    )
    (tmp_path / "other.py").write_text(
        "class Panel:\n"
        "    def __init__(self, core):\n"
        "        self.ctx = core.ctx\n"
        "    def go(self):\n"
        "        self.ctx.window.open_file(p, then=cb)\n"
        "        self.ctx.host\n",
        encoding="utf-8",
    )
    assert [(h.file, h.line) for h in lint.scan_plugin(tmp_path)] == [
        ("other.py", 5),
        ("other.py", 6),
    ]


BAD = "def activate(ctx):\n    ctx.host\n"


def test_scan_plugin_bounds_and_skips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text(BAD, encoding="utf-8")
    for skipped in ("backend", ".hidden", "tests", "venv", ".venv", "node_modules", "build"):
        (tmp_path / skipped).mkdir()
        (tmp_path / skipped / "c.py").write_text(BAD, encoding="utf-8")
    (tmp_path / "bad.py").write_bytes(b"\xff\xfe ctx.host")
    (tmp_path / "bom.py").write_bytes(b"\xef\xbb\xbf" + BAD.encode())
    hits = lint.scan_plugin(tmp_path, skip=["backend"])
    assert [(h.file, h.line) for h in hits] == [("bom.py", 2), ("pkg/a.py", 2)]
    monkeypatch.setattr(lint, "MAX_FILE_BYTES", 5)
    assert lint.scan_plugin(tmp_path, skip=["backend"]) == []
    monkeypatch.setattr(lint, "MAX_FILE_BYTES", 10**6)
    monkeypatch.setattr(lint, "MAX_HITS", 1)
    assert len(lint.scan_plugin(tmp_path, skip=["backend"])) == 1


def test_command_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "main.py").write_text(BAD, encoding="utf-8")
    assert lint.main([str(tmp_path / "demo")]) == 1
    out = capsys.readouterr().out
    assert "demo/main.py:2" in out and "PluginContext.host" in out and "heuristic" in out
    (tmp_path / "demo" / "main.py").write_text("def activate(ctx):\n    pass\n", encoding="utf-8")
    assert lint.main([str(tmp_path / "demo")]) == 0
    assert lint.main([str(tmp_path / "missing")]) == 2


def test_command_line_skips_the_backends_of_the_manifest(tmp_path: Path) -> None:
    (tmp_path / "plugin.json").write_text(
        '{"name": "demo", "version": "1.0.0", "entry": "main:activate",'
        ' "backends": {"b": {"module": "back.run"}}}',
        encoding="utf-8",
    )
    (tmp_path / "main.py").write_text("def activate(ctx):\n    pass\n", encoding="utf-8")
    (tmp_path / "back").mkdir()
    (tmp_path / "back" / "run.py").write_text(BAD, encoding="utf-8")
    assert lint.main([str(tmp_path)]) == 0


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
    assert len(hits) == 2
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


# fixtures that use a retired spelling on purpose (tests of the warnings themselves)
ON_PURPOSE = {"oldspell"}


def test_the_built_in_plugins_and_the_fixtures_are_clean() -> None:
    import untitled3000

    roots = [
        Path(untitled3000.__file__).parent / "plugins",
        Path(__file__).parents[1] / "plugin_fixtures",
    ]
    folders = [d for r in roots if r.is_dir() for d in sorted(r.iterdir()) if d.is_dir()]
    assert folders
    dirty = {
        d.name: [str(h) for h in lint.scan_plugin(d)]
        for d in folders
        if d.name not in ON_PURPOSE and lint.scan_plugin(d)
    }
    assert dirty == {}
    assert lint.scan_plugin(next(d for d in folders if d.name == "oldspell"))
