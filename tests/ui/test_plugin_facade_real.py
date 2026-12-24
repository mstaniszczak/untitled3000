"""Facades over the editor's real classes (Plugin API 1.11.0, F1-F3), on a fake host, no
windows: every public name of an implementation that is not API warns and still returns the
real attribute; every object a plugin gets from a context is a facade. The mechanism on
minimal fakes: ``tests/test_plugin_facade.py``."""

from __future__ import annotations

import concurrent.futures
import inspect
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.plugin_helpers import FIXTURES
from tests.ui.test_plugin_web_model import FakeHost
from untitled3000 import api
from untitled3000.api import _deprecation as dep
from untitled3000.core.disposable import Disposable
from untitled3000.ui.plugins.debug import _DebugApi, _Session
from untitled3000.ui.plugins.diagnostics import _Collection
from untitled3000.ui.plugins.facade import FACADED, expose, facade_class, is_facade, public_names
from untitled3000.ui.plugins.host_services import PendingResult
from untitled3000.ui.plugins.previews import ProviderHandle
from untitled3000.ui.plugins.toolbars import PluginTabToolbar
from untitled3000.ui.plugins.wx_api import PluginRuntime, _Task


@pytest.fixture
def rt(tmp_path: Path) -> PluginRuntime:
    dest = tmp_path / "webdemo"
    shutil.copytree(FIXTURES / "webdemo", dest)
    host = FakeHost()
    host.debug = SimpleNamespace(api_for=lambda r: _DebugApi(r))  # type: ignore[attr-defined]
    host.app.tab_toolbars = SimpleNamespace(add=lambda bar: Disposable())
    manifest = SimpleNamespace(version="1.0.0", web_wasm=True)
    record = SimpleNamespace(name="webdemo", manifest=manifest, path=dest)
    return PluginRuntime(host, record)  # type: ignore[arg-type]


def objects(rt: PluginRuntime) -> dict[str, Any]:
    """One implementation object per facaded API type that is cheap to make."""
    return {
        "PluginContext": rt,
        "DebugSession": _Session(SimpleNamespace(), rt),  # type: ignore[arg-type]
        "Debug": _DebugApi(rt),
        "DiagnosticCollection": _Collection(SimpleNamespace(), rt, "n"),  # type: ignore[arg-type]
        "WebSurface": rt.web_pane("demo", title="Demo"),
        "PreviewProvider": ProviderHandle(SimpleNamespace(key="webdemo.p"), Disposable()),  # type: ignore[arg-type]
        "Pending": PendingResult(rt, "x"),
        "TabToolbar": PluginTabToolbar(
            rt,
            "bar",
            syntaxes=None,
            globs=None,
            items=[api.ToolbarButton("go", "Go", command="x.go")],
        ),
        "Task": _Task(concurrent.futures.Future()),
        "StatusField": rt.status_field("f"),
    }


def test_objects_of_the_real_classes_have_names_outside_the_api(rt: PluginRuntime) -> None:
    for owner, impl in objects(rt).items():
        abc_cls = next(a for a, row in FACADED if dep.by_id(row).owner == owner)
        extra = {n for n in dir(impl) if not n.startswith("_")} - public_names(abc_cls)
        assert extra, owner  # the facade has something to hide


def test_every_name_outside_the_api_warns_and_returns_the_real_attribute(
    rt: PluginRuntime,
) -> None:
    hits: list[dep.Hit] = []
    dep.set_sink(hits.append)
    checked = 0
    for owner, impl in objects(rt).items():
        f = expose(impl)
        assert is_facade(f), owner
        abc_cls = next(a for a, row in FACADED if dep.by_id(row).owner == owner)
        for name in sorted({n for n in dir(impl) if not n.startswith("_")} - public_names(abc_cls)):
            dep.reset()
            hits.clear()
            expected = getattr(impl, name)
            assert getattr(f, name) == expected, (owner, name)
            assert [(h.dep.owner, h.detail) for h in hits] == [(owner, name)]
            assert hits[0].filename == __file__
            checked += 1
    assert checked > 40


def test_the_api_names_of_a_facade_do_not_warn(rt: PluginRuntime) -> None:
    hits: list[dep.Hit] = []
    dep.set_sink(hits.append)
    ctx = expose(rt)
    assert (ctx.name, ctx.version, ctx.path) == ("webdemo", "1.0.0", rt.path)
    assert ctx.subscriptions is rt.subscriptions
    assert getattr(ctx, "is_trusted", None) is not None and hasattr(ctx, "lsp")
    assert hits == []


def test_what_a_context_hands_out_is_a_facade(rt: PluginRuntime) -> None:
    ctx = expose(rt)
    field = ctx.status_field("g")
    assert is_facade(field) and isinstance(field, api.StatusField)
    field.set("x")
    assert field.text == "x"
    assert is_facade(ctx.debug) and ctx.debug is ctx.debug
    pane = ctx.web_pane("other", title="Other")
    assert is_facade(pane) and isinstance(pane, api.WebSurface)
    assert not isinstance(pane, api.WebDialog)
    bar = ctx.tab_toolbar("bar2", items=[api.ToolbarButton("go", "Go", command="x.go")])
    assert is_facade(bar) and bar.id == "webdemo.bar2"


def test_a_session_list_and_a_pending_result_are_facades(rt: PluginRuntime) -> None:
    pending = PendingResult[int](rt, "p")
    f = expose(pending)
    assert is_facade(f) and not f.done
    pending.set_result(3)
    assert f.done and f.result() == 3
    assert f.future() is pending.future()
    # a plugin that completes an editor result is told (the 2.0.0 facade has no such name)
    hits: list[dep.Hit] = []
    dep.set_sink(hits.append)
    f.set_result  # noqa: B018
    assert [h.detail for h in hits] == ["set_result"]


def test_the_facade_of_a_provider_handle_disposes_through_subscriptions(
    rt: PluginRuntime,
) -> None:
    gone: list[int] = []
    handle = ProviderHandle(SimpleNamespace(key="webdemo.p"), Disposable(lambda: gone.append(1)))  # type: ignore[arg-type]
    f = expose(handle)
    subs = api.Subscriptions()
    subs.add(f)
    assert subs.dispose_all() == [] and gone == [1]
    assert f.disposed and handle.disposed


def test_a_facade_class_exists_for_every_type() -> None:
    for abc_cls, _row in FACADED:
        assert facade_class(abc_cls).__slots__ == ("_impl", "__weakref__")


def test_open_file_returns_an_exposed_pending_without_set_result(rt: PluginRuntime) -> None:
    from untitled3000.ui.plugins.wx_window import WxWindow

    class Frame:
        def __bool__(self) -> bool:
            return True

        def open_file(self, path: Any, *, then: Any, on_error: Any) -> None:
            on_error(FileNotFoundError(str(path)))

    pending = WxWindow(Frame(), rt).open_file("missing.py")  # type: ignore[arg-type]
    assert is_facade(pending) and isinstance(pending, api.Pending)
    assert pending.done
    with pytest.raises(FileNotFoundError):
        pending.result()
    # set_result / set_exception are not API: a hidden name is reported, in 1.11.0 not refused
    hits: list[dep.Hit] = []
    dep.set_sink(hits.append)
    getattr(pending, "set_result")  # noqa: B009
    getattr(pending, "set_exception")  # noqa: B009
    assert [h.detail for h in hits] == ["set_result", "set_exception"]
    assert "set_result" not in public_names(api.Pending)


def test_a_web_dialog_facade_is_a_pending_with_then_and_on_error(rt: PluginRuntime) -> None:
    f = facade_class(api.WebDialog)
    assert {"then", "result", "done", "future", "post", "on_message"} <= public_names(api.WebDialog)
    assert callable(f.then) and "on_error" in inspect.signature(f.then).parameters
    assert "set_result" not in public_names(api.WebDialog)


def test_a_real_context_and_a_pending_behave_like_the_objects_they_stand_for(
    rt: PluginRuntime,
) -> None:
    import copy
    import gc
    import weakref

    hits: list[dep.Hit] = []
    dep.set_sink(hits.append)
    impls: list[Any] = [rt, PendingResult(rt, "p")]
    for impl in impls:
        f: Any = expose(impl)
        assert not callable(f)
        ref = weakref.ref(f)
        cache: weakref.WeakKeyDictionary[Any, int] = weakref.WeakKeyDictionary()
        cache[f] = 1
        assert ref() is f and cache[expose(impl)] == 1
        f.mine = 1  # a plugin's own note: kept on the object, reported once (an internals row)
        assert vars(f) is vars(impl) and vars(f)["mine"] == 1 and f.mine == 1
        assert {h.detail for h in hits} >= {"mine"}
        hits.clear()
        assert "mine" not in dir(f)
        g: Any = copy.copy(f)
        assert is_facade(g) and g == f and g._impl is impl
        del f, g
        gc.collect()
    assert is_facade(expose(rt))
