"""Preview providers and tab toolbars (API 1.2.0) without windows: argument checks, the
registries, when a session hears what, toolbar values, the session field, the commands.

With real windows and web views: ``test_plugin_previews.py`` (GUI, CI)."""

from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.plugin_helpers import FIXTURES
from untitled3000 import api
from untitled3000.core.async_bridge import ManualDispatcher
from untitled3000.core.events import BufferClosed, BufferSaved, EventBus
from untitled3000.core.session import ViewState
from untitled3000.ui.editor.preview_registry import (
    MARKDOWN,
    PreviewProvider,
    PreviewRegistry,
)
from untitled3000.ui.editor.toolbar_registry import TabToolbars
from untitled3000.ui.plugins.plugin_ui import PluginUI
from untitled3000.ui.plugins.previews import SessionDriver
from untitled3000.ui.plugins.wx_api import PluginRuntime, widget_of


class FakeHost:
    def __init__(self) -> None:
        self.dispatcher = ManualDispatcher()
        self.bus = EventBus(scheduler=self.dispatcher)
        self.app = SimpleNamespace(
            windows=[],
            settings=SimpleNamespace(get=lambda k, d=None: d),
            dispatcher=self.dispatcher,
            bus=self.bus,
        )
        self.app.previews = PreviewRegistry(self.app)
        self.app.tab_toolbars = TabToolbars(self.app)
        self.ui = PluginUI(self)  # type: ignore[arg-type]
        self.reports: list[tuple[str, BaseException | None]] = []

    def report(self, rec: Any, message: str, exc: BaseException | None = None) -> None:
        self.reports.append((message, exc))


@pytest.fixture
def plugin(tmp_path: Path) -> Path:
    dest = tmp_path / "previewdemo"
    shutil.copytree(FIXTURES / "previewdemo", dest)
    return dest


def runtime(host: FakeHost, path: Path, name: str = "previewdemo") -> PluginRuntime:
    manifest = SimpleNamespace(version="1.0.0", web_wasm=False)
    record = SimpleNamespace(name=name, manifest=manifest, path=path)
    return PluginRuntime(host, record)  # type: ignore[arg-type]


def _factory(view: Any, surface: Any) -> None:
    return None


_OK: dict[str, Any] = {"factory": _factory}


class FakeController:
    def __init__(self) -> None:
        self.synced = 0
        self.gone: list[str] = []
        self.saves: list[int] = []
        self.refreshed = 0
        self.dead = False

    def sync(self) -> None:
        self.synced += 1

    def provider_gone(self, provider: PreviewProvider) -> None:
        self.gone.append(provider.key)

    def entry_gone(self, entry: Any) -> None:
        self.gone.append(entry.key)

    def saved(self, buffer_id: int) -> None:
        self.saves.append(buffer_id)

    def refresh(self) -> None:
        self.refreshed += 1

    def alive(self) -> bool:
        return not self.dead


# -- preview providers ---------------------------------------------------------------------------
def test_preview_provider_checks_its_arguments(plugin: Path) -> None:
    host = FakeHost()
    rt = runtime(host, plugin)
    ok: dict[str, Any] = {"title": "Outline", "factory": _factory}
    with pytest.raises(ValueError, match="provider id"):
        rt.preview_provider("Bad-Id", **ok)
    with pytest.raises(ValueError, match="title"):
        rt.preview_provider("x", title=" ", factory=_factory)
    with pytest.raises(TypeError, match="factory"):
        rt.preview_provider("x", title="X", factory=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="web/ folder"):
        rt.preview_provider("x", entry="main.py", **ok)
    with pytest.raises(ValueError, match="does not exist"):
        rt.preview_provider("x", entry="web/missing.html", **ok)
    with pytest.raises(ValueError, match="placement"):
        rt.preview_provider("x", placement="left", **ok)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="mode"):
        rt.preview_provider("x", mode="sometimes", **ok)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="debounce_ms"):
        rt.preview_provider("x", debounce_ms=0.5, **ok)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="globs"):
        rt.preview_provider("x", globs="*.demo", **ok)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="content"):  # API 1.3.0
        rt.preview_provider("x", content=["import"], **ok)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="regular expression"):
        rt.preview_provider("x", content="(", **ok)
    with pytest.raises(TypeError, match="applies"):
        rt.preview_provider("x", applies=True, **ok)  # type: ignore[arg-type]
    d = rt.preview_provider("x", globs=["*.demo"], **ok)
    assert isinstance(d, api.Disposable) and isinstance(d, api.PreviewProvider)  # 1.3.0
    with pytest.raises(ValueError, match="exists already"):
        rt.preview_provider("x", **ok)
    rt.dispose()
    with pytest.raises(RuntimeError, match="stopped"):
        rt.preview_provider("y", **ok)


def test_registry_orders_chooses_and_drops_providers(plugin: Path) -> None:
    host = FakeHost()
    reg: PreviewRegistry = host.app.previews
    controller = FakeController()
    reg.attach(controller)
    rt_b = runtime(host, plugin, "zeta")
    rt_a = runtime(host, plugin, "alpha")
    rt_b.preview_provider("md", title="Zeta", syntaxes=["markdown"], factory=_factory)
    rt_a.preview_provider("md", title="Alpha", syntaxes=["markdown"], factory=_factory)
    rt_a.preview_provider("demo", title="Demo", globs=["*.demo"], factory=_factory)
    assert controller.synced == 3  # every registration reaches the tabs
    found = reg.matching(syntax="markdown", path=Path("/p/a.md"), root=None)
    assert [p.key for p in found] == [MARKDOWN, "alpha.md", "zeta.md"]
    chosen = reg.choose(syntax="markdown", path=None, root=None, remembered=None)
    assert chosen is not None and chosen.key == MARKDOWN
    chosen = reg.choose(syntax="markdown", path=None, root=None, remembered="zeta.md")
    assert chosen is not None and chosen.key == "zeta.md"
    assert reg.matching(syntax="plain", path=None, root=None) == []  # untitled: no glob
    demo = reg.matching(syntax="plain", path=Path("/p/x.demo"), root=None)
    assert [p.key for p in demo] == ["alpha.demo"]
    assert [p.label for p in found] == ["Preview", "Alpha (alpha)", "Zeta (zeta)"]

    rt_b.dispose()  # the plugin stops: its providers leave every tab
    assert controller.gone == ["zeta.md"]
    assert reg.get("zeta.md") is None
    controller.dead = True
    rt_a.dispose()
    assert controller.gone == ["zeta.md"]  # a closed tab hears nothing


def test_content_conditions_filter_the_matching_providers(plugin: Path) -> None:
    host = FakeHost()
    reg: PreviewRegistry = host.app.previews
    rt = runtime(host, plugin)
    rt.preview_provider("cad", title="Model", globs=["*.py"], content=r"^import cad", **_OK)
    rt.preview_provider("any", title="Any", globs=["*.py"], **_OK)
    cad = reg.get("previewdemo.cad")
    plain = reg.get("previewdemo.any")
    assert cad is not None and cad.conditional and plain is not None and not plain.conditional
    asked: list[str] = []

    def accept(p: PreviewProvider) -> bool:
        asked.append(p.key)
        return p is not cad

    found = reg.matching(syntax="python", path=Path("/p/a.py"), root=None, accept=accept)
    assert [p.key for p in found] == ["previewdemo.any"]
    assert asked == ["previewdemo.cad", "previewdemo.any"]
    asked.clear()
    reg.matching(syntax="plain", path=Path("/p/a.txt"), root=None, accept=accept)
    assert asked == []  # never asked where the selectors rule the provider out


def test_content_condition_reads_the_start_of_the_text(plugin: Path) -> None:
    host = FakeHost()
    rt = runtime(host, plugin)
    seen: list[str] = []

    def applies(view: api.View) -> bool:
        seen.append(view.syntax)
        return view.syntax == "python"

    rt.preview_provider(
        "cad", title="Model", globs=["*.py"], content=r"^import cad", applies=applies, **_OK
    )
    cad = host.app.previews.get("previewdemo.cad")
    assert cad is not None

    def page(text: str, syntax: str = "python") -> Any:
        data = text.encode("utf-8")
        view = SimpleNamespace(
            GetLength=lambda: len(data),
            GetTextRangeRaw=lambda a, b: data[a:b],
            buffer=SimpleNamespace(syntax=syntax),
        )
        return SimpleNamespace(view=view)

    with pytest.MonkeyPatch.context() as mp:
        from untitled3000.ui.plugins import wx_runtime

        class FakeView:
            def __init__(self, ed: Any, _rt: Any) -> None:
                self.syntax = ed.buffer.syntax

        mp.setattr(wx_runtime, "WxView", FakeView)
        assert cad.accepts(page("x = 1\nimport cad\n"))
        assert not cad.accepts(page("x = 1\n"))  # content first: applies not asked
        assert seen == ["python"]
        assert not cad.accepts(page("import cad\n", syntax="plain"))
        far = "#\n" * 40_000 + "import cad\n"  # beyond the first 64 KB
        assert not cad.accepts(page(far))

        def broken(view: api.View) -> bool:
            raise RuntimeError("boom")

        cad.applies = broken
        assert not cad.accepts(page("import cad\n"))
        assert not cad.accepts(page("import cad\n"))
        failed = [m for m, _e in host.reports if "applies" in m]
        assert len(failed) == 1  # logged once


def test_preview_only_files_and_what_the_provider_applies_to(plugin: Path) -> None:
    host = FakeHost()
    reg: PreviewRegistry = host.app.previews
    rt = runtime(host, plugin)
    with pytest.raises(TypeError, match="preview_only"):
        rt.preview_provider("w", title="W", preview_only="*.vcd", **_OK)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="preview_only"):
        rt.preview_provider("w", title="W", preview_only=[], **_OK)
    rt.preview_provider("wave", title="Waves", preview_only=["*.vcd", "*.fst"], **_OK)
    rt.preview_provider("both", title="Both", globs=["*.txt"], preview_only=["*.bin"], **_OK)
    vcd = Path("/p/dump.vcd")
    assert reg.preview_only_for(vcd, None) == "previewdemo.wave"
    assert reg.preview_only_for(Path("/p/x.bin"), None) == "previewdemo.both"
    assert reg.preview_only_for(Path("/p/a.txt"), None) is None  # an ordinary match
    assert reg.preview_only_for(Path("/p/a.py"), None) is None
    # no selectors of its own: only its preview-only files (opened as text too)
    found = reg.matching(syntax="plain", path=vcd, root=None)
    assert [p.key for p in found] == ["previewdemo.wave"]
    assert reg.matching(syntax="plain", path=Path("/p/a.py"), root=None) == []
    keys = [p.key for p in reg.matching(syntax="plain", path=Path("/p/a.txt"), root=None)]
    assert keys == ["previewdemo.both"]
    rt.dispose()  # its plugin stops: the files open as text again
    assert reg.preview_only_for(vcd, None) is None


def test_saves_reach_the_tabs_once_a_plugin_provides(plugin: Path) -> None:
    host = FakeHost()
    controller = FakeController()
    host.app.previews.attach(controller)
    host.bus.emit(BufferSaved(1, "a"))
    assert controller.saves == []  # Markdown alone: no subscription
    rt = runtime(host, plugin)
    rt.preview_provider("x", title="X", factory=_factory)
    host.bus.emit(BufferSaved(7, "a"))
    assert controller.saves == [7]


def test_markdown_default_layout_follows_the_setting() -> None:
    reg = PreviewRegistry()
    md = reg.get(MARKDOWN)
    assert md is not None
    assert md.default_layout(None) == "tabs"
    for value, layout in (("side_by_side", "split"), ("split", "split"), ("tabs", "tabs")):
        settings = SimpleNamespace(get=lambda k, d=None, v=value: v)
        assert md.default_layout(settings) == layout
    assert md.default_sash() == 0.5


class FakePreviews:
    """A tab's ``PagePreview`` as the handle sees it."""

    def __init__(self) -> None:
        self.provider: Any = None
        self.calls: list[tuple[str, Any]] = []

    def info(self) -> dict[str, Any]:
        return {
            "provider": self.provider.key,
            "mode": "always",
            "layout": "split",
            "shown": "edit",
            "collapsed": True,
            "editor_visible": True,
            "preview_visible": False,
            "preview_only": False,
        }

    def plugin_show(self, layout: Any) -> bool:
        self.calls.append(("show", layout))
        return True

    def plugin_hide(self) -> bool:
        self.calls.append(("hide", None))
        return True


def test_provider_handle_reads_and_changes_its_tabs_only(plugin: Path) -> None:
    from untitled3000.ui.plugins.wx_api import WxView

    host = FakeHost()
    rt = runtime(host, plugin)
    handle = rt.preview_provider("panel", title="Panel", mode="always", factory=_factory)
    assert handle.id == "previewdemo.panel"
    previews = FakePreviews()
    ed = SimpleNamespace(page=SimpleNamespace(previews=previews))
    view = WxView(ed, rt)  # type: ignore[arg-type]
    # not this provider's tab (another preview, or none): nothing
    assert handle.state(view) is None
    assert not handle.show(view) and not handle.hide(view) and previews.calls == []
    previews.provider = host.app.previews.get("previewdemo.panel")
    state = handle.state(view)
    assert state == api.PreviewLayoutState(
        "previewdemo.panel", "always", "split", "edit", True, True, False
    )
    assert handle.show(view) and handle.show(view, layout="split") and handle.hide(view)
    assert previews.calls == [("show", None), ("show", "split"), ("hide", None)]
    with pytest.raises(ValueError, match="layout"):
        handle.show(view, layout="side")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="view"):
        handle.state("not a view")  # type: ignore[arg-type]
    handle.dispose()  # as before 1.3.0: the provider goes
    assert host.app.previews.get("previewdemo.panel") is None


# -- when a session hears what ------------------------------------------------------------------
def _driver(debounce: float = 0.3) -> tuple[SessionDriver, ManualDispatcher, list[str]]:
    d = ManualDispatcher()
    calls: list[str] = []
    return SessionDriver(dispatcher=d, call=calls.append, debounce_s=debounce), d, calls


def test_text_changed_is_debounced_while_shown() -> None:
    drv, d, calls = _driver()
    drv.text_changed()  # not started (no factory yet): nothing
    drv.start()
    drv.show()
    assert calls == ["shown"]
    for _ in range(5):
        drv.text_changed()
        d.advance(0.1)
    assert calls == ["shown"]
    d.advance(0.3)
    assert calls == ["shown", "text_changed"]


def test_edits_while_hidden_arrive_once_when_shown() -> None:
    drv, d, calls = _driver()
    drv.start()
    drv.show()
    drv.text_changed()
    drv.hide()  # a pending change: kept for later
    d.advance(1.0)
    drv.text_changed()
    drv.text_changed()
    assert calls == ["shown", "hidden"]
    drv.show()
    assert calls == ["shown", "hidden", "shown", "text_changed"]
    drv.show()  # already shown: nothing
    assert calls.count("shown") == 2


def test_caret_moved_is_throttled_and_only_while_shown() -> None:
    drv, d, calls = _driver()
    drv.start()
    drv.caret_moved()
    assert calls == []
    drv.show()
    for _ in range(10):
        drv.caret_moved()
        d.advance(0.03)
    d.advance(0.2)
    assert calls.count("caret_moved") == 3  # 0.3 s at most every 0.1 s


def test_dispose_once_and_nothing_after() -> None:
    drv, d, calls = _driver()
    drv.start()
    drv.show()
    drv.text_changed()
    drv.saved()
    drv.dispose()
    drv.dispose()
    d.advance(1.0)
    drv.text_changed()
    drv.saved()
    drv.show()
    assert calls == ["shown", "saved", "dispose"]


def test_layout_changed_reaches_a_started_session_only() -> None:
    d = ManualDispatcher()
    calls: list[tuple[str, Any]] = []
    drv = SessionDriver(dispatcher=d, call=lambda name, *a: calls.append((name, a)), debounce_s=0.3)
    info = {"provider": "p.x", "collapsed": True}
    drv.layout_changed(info)  # no factory yet: nothing
    drv.start()
    drv.layout_changed(info)
    assert calls == [("layout_changed", (info,))]
    drv.dispose()
    drv.layout_changed(info)
    assert calls == [("layout_changed", (info,)), ("dispose", ())]


def test_a_never_started_session_is_not_disposed() -> None:
    drv, _d, calls = _driver()
    drv.dispose()
    assert calls == []


# -- tab toolbars --------------------------------------------------------------------------------
def _items() -> list[Any]:
    return [
        api.ToolbarLabel("status", "idle"),
        api.ToolbarChoice("conn", choices=["a", "b"], on_change=lambda v, x: None),
        api.ToolbarButton("run", "Run", command="x.run", when="x.ready"),
        api.ToolbarToggle("flag", "Flag", command="x.flag", checked=lambda v: True),
    ]


def test_tab_toolbar_checks_its_items(plugin: Path) -> None:
    host = FakeHost()
    rt = runtime(host, plugin)
    with pytest.raises(ValueError, match="toolbar id"):
        rt.tab_toolbar("Bar", items=_items())
    with pytest.raises(ValueError, match="needs items"):
        rt.tab_toolbar("bar", items=[])
    with pytest.raises(TypeError, match="not a toolbar item"):
        rt.tab_toolbar("bar", items=["Run"])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="used twice"):
        rt.tab_toolbar("bar", items=[api.ToolbarLabel("a", "x"), api.ToolbarLabel("a", "y")])
    with pytest.raises(ValueError, match="item id"):
        rt.tab_toolbar("bar", items=[api.ToolbarLabel("A b", "x")])
    with pytest.raises(ValueError):  # a bad `when` clause
        rt.tab_toolbar("bar", items=[api.ToolbarButton("r", "R", command="x", when="a ==")])
    with pytest.raises(ValueError, match="does not exist"):
        rt.tab_toolbar("bar", items=[api.ToolbarButton("r", "R", command="x", icon="no.png")])
    with pytest.raises(ValueError, match="inside the plugin"):
        rt.tab_toolbar("bar", items=[api.ToolbarButton("r", "R", command="x", icon="../a.png")])
    with pytest.raises(ValueError, match=r"\.png or \.svg"):
        rt.tab_toolbar("bar", items=[api.ToolbarButton("r", "R", command="x", icon="main.py")])
    with pytest.raises(TypeError, match="choices"):
        rt.tab_toolbar(
            "bar", items=[api.ToolbarChoice("c", choices="ab", on_change=lambda v, x: None)]
        )
    with pytest.raises(TypeError, match="on_change"):
        rt.tab_toolbar("bar", items=[api.ToolbarChoice("c", choices=[], on_change=None)])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="checked"):
        rt.tab_toolbar(
            "bar",
            items=[api.ToolbarToggle("t", "T", command="x", checked=True)],  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="width"):
        rt.tab_toolbar(
            "bar",
            items=[api.ToolbarChoice("c", choices=[], on_change=lambda v, x: None, width=0)],
        )
    icon = api.ToolbarButton("r", "R", command="x", icon="web/run.svg")
    bar = rt.tab_toolbar("bar", globs=["*.demo"], items=[*_items()[:2], icon])
    assert isinstance(bar, api.TabToolbar) and bar.id == "previewdemo.bar"
    with pytest.raises(ValueError, match="exists already"):
        rt.tab_toolbar("bar", items=_items())


def _view(rt: PluginRuntime, buffer_id: int) -> Any:
    from untitled3000.ui.plugins.wx_api import WxView

    ed = SimpleNamespace(buffer=SimpleNamespace(id=buffer_id))
    return WxView(ed, rt)  # type: ignore[arg-type]


class FakePanel:
    def __init__(self, view: Any) -> None:
        self.page = SimpleNamespace(view=view)
        self.refreshed: list[str | None] = []

    def refresh(self) -> None:
        self.refreshed.append(None)

    def refresh_item(self, item_id: str) -> None:
        self.refreshed.append(item_id)


def test_tab_toolbar_values_per_tab(plugin: Path) -> None:
    host = FakeHost()
    rt = runtime(host, plugin)
    seen: list[tuple[int, str]] = []
    items = _items()
    items[1] = api.ToolbarChoice(
        "conn", choices=lambda v: ["x", f"v{v.id}"], on_change=lambda v, x: seen.append((v.id, x))
    )
    bar: Any = rt.tab_toolbar("bar", items=items)
    v1, v2 = _view(rt, 1), _view(rt, 2)
    p1, p2 = FakePanel(widget_of(v1)), FakePanel(widget_of(v2))
    bar.attach_panel(p1)
    detach2 = bar.attach_panel(p2)
    bar.set_value(v1, "status", "running")
    assert bar.value(widget_of(v1), "status") == "running"
    assert bar.value(widget_of(v2), "status") is None
    assert p1.refreshed == ["status"] and p2.refreshed == []
    with pytest.raises(ValueError, match="no item"):
        bar.set_value(v1, "nope", "x")
    with pytest.raises(TypeError):
        bar.set_value(v1, "flag", "yes")
    with pytest.raises(TypeError):
        bar.set_value(v1, "status", 3)
    with pytest.raises(TypeError, match=r"api\.View"):
        bar.set_value("view", "status", "x")
    bar.set_value(v2, "flag", False)  # a toggle: until `checked` is read again
    assert bar.value(widget_of(v2), "flag") is False
    bar.update(v2)
    assert bar.value(widget_of(v2), "flag") is None
    assert p2.refreshed == ["flag", None] and p1.refreshed == ["status"]
    bar.update()
    assert p1.refreshed == ["status", None] and p2.refreshed == ["flag", None, None]

    choice = bar.items[1]
    assert bar.choices(choice, widget_of(v2)) == ["x", "v2"]
    bar.changed(choice, widget_of(v2), "v2")
    assert seen == [(2, "v2")] and bar.value(widget_of(v2), "conn") == "v2"
    toggle = bar.items[3]
    assert bar.checked(toggle, widget_of(v1)) is True

    host.bus.emit(BufferClosed(1, None))  # the tab closed: its values go
    assert bar.value(widget_of(v1), "status") is None
    assert bar.value(widget_of(v2), "conn") == "v2"
    detach2()
    bar.update()
    assert p2.refreshed == ["flag", None, None]  # a panel that went hears nothing


def test_tab_toolbar_callbacks_that_fail_are_logged(plugin: Path) -> None:
    host = FakeHost()
    rt = runtime(host, plugin)

    def broken(_v: Any, *_a: Any) -> Any:
        raise ZeroDivisionError

    bar: Any = rt.tab_toolbar(
        "bar",
        items=[
            api.ToolbarChoice("conn", choices=broken, on_change=broken),
            api.ToolbarToggle("flag", "F", command="x", checked=broken),
        ],
    )
    ed = widget_of(_view(rt, 1))
    assert bar.choices(bar.items[0], ed) == []
    assert bar.checked(bar.items[1], ed) is False
    bar.changed(bar.items[0], ed, "a")
    assert [m for m, _e in host.reports] == [
        "previewdemo.bar conn choices failed",
        "previewdemo.bar flag checked failed",
        "previewdemo.bar conn on_change failed",
    ]


def test_toolbars_registry_tabs_and_context_changes(plugin: Path) -> None:
    host = FakeHost()
    reg: TabToolbars = host.app.tab_toolbars
    controller = FakeController()
    reg.attach(controller)
    reg.context_changed()  # no toolbars: nothing queued
    host.dispatcher.run_pending()
    assert controller.refreshed == 0
    rt = runtime(host, plugin)
    rt.tab_toolbar("b", globs=["*.sql"], items=_items())
    rt.tab_toolbar("a", syntaxes=["sql"], items=_items())
    assert controller.synced == 2
    found = reg.matching(syntax="sql", path=Path("/p/q.sql"), root=None)
    assert [e.key for e in found] == ["previewdemo.b", "previewdemo.a"]  # registration order
    assert reg.matching(syntax="plain", path=Path("/p/q.txt"), root=None) == []
    rt.set_context("previewdemo.ready", True)
    rt.set_context("previewdemo.ready", False)
    host.dispatcher.run_pending()
    assert controller.refreshed == 1  # coalesced
    rt.dispose()
    assert sorted(controller.gone) == ["previewdemo.a", "previewdemo.b"]
    assert reg.entries == []


# -- the session field and the commands ----------------------------------------------------------
def test_view_state_keeps_the_preview_field() -> None:
    raw = {"provider": "markdown", "layout": "split", "shown": "edit", "sash": 0.3}
    state = ViewState(path=Path("/p/a.md"), preview=raw)
    data = state.to_json()
    assert data["preview"] == raw
    back = ViewState.from_json(data)
    assert back.preview == {**raw, "collapsed": False}
    assert "preview" not in ViewState(path=Path("/p/a.md")).to_json()
    bad = ViewState.from_json({**data, "preview": {"layout": "grid"}})
    assert bad.preview is None
    assert ViewState.from_json({**data, "preview": "split"}).preview is None


def test_generic_commands_and_markdown_aliases_exist() -> None:
    from untitled3000.ui.commands import view_cmds

    by_id = {c.id: c for c in view_cmds.commands}
    for cid in (
        "view.toggle_preview",
        "view.toggle_preview_layout",
        "view.toggle_preview_panel",
        "view.choose_preview",
    ):
        assert by_id[cid].title and by_id[cid].description
    for alias in ("markdown.toggle_preview", "markdown.toggle_side_by_side"):
        assert by_id[alias].title is None  # hidden from the palette, still bindable
        assert (by_id[alias].description or "").startswith("Alias of")
