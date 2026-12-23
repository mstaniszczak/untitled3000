"""Outline providers of plugins (API 1.9.0) without windows: the registry, the worker-thread
runner (timeouts, trouble, no thread pile-up) and the order of the sources in
``SymbolSource``. The Outline pane with a real plugin: ``test_outline_providers_gui.py``."""

from __future__ import annotations

import concurrent.futures
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from untitled3000 import api
from untitled3000.core.async_bridge import AsyncRuntime, ManualDispatcher
from untitled3000.core.symbols import Symbol, SymbolKind
from untitled3000.ui.plugins.host import PluginHost
from untitled3000.ui.symbol_source import SymbolSource


@pytest.fixture(scope="module")
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime("test-outline-providers").start()
    yield rt
    rt.shutdown()


class FakeRuntime:
    def __init__(self, name: str) -> None:
        self.name = name
        self.stopped = False
        self.subscriptions = api.Subscriptions()

    def view(self, ed: Any) -> Any:
        return ed


@pytest.fixture
def host(tmp_path: Path, runtime: AsyncRuntime) -> PluginHost:
    from untitled3000.core.settings import Settings

    app = SimpleNamespace(
        paths=SimpleNamespace(data_dir=tmp_path, plugins_dir=tmp_path / "plugins"),
        settings=Settings(),
        runtime=runtime,
        dispatcher=ManualDispatcher(),
        windows=[],
    )
    return PluginHost(cast(Any, app), builtin_dir=tmp_path / "none")


def disp(host: PluginHost) -> ManualDispatcher:
    return cast(ManualDispatcher, host.app.dispatcher)


def add(
    host: PluginHost,
    name: str,
    fn: Callable[..., Any],
    *,
    syntaxes: Any = ("php",),
    prefer: bool = False,
    timeout: float = 5.0,
    rt: FakeRuntime | None = None,
) -> api.Disposable:
    return host.provider_hub.add(
        cast(Any, rt or FakeRuntime(name)),
        "outline",
        fn,
        syntaxes=syntaxes,
        globs=None,
        timeout=timeout,
        prefer=prefer,
    )


def one(name: str = "Thing") -> list[api.OutlineItem]:
    return [api.OutlineItem(name, "class", 0, 5, 0, 5, visibility="public")]


def wait_for(host: PluginHost, cond: Callable[[], bool], seconds: float = 5.0) -> None:
    end = time.monotonic() + seconds
    while not cond():
        disp(host).run_pending()
        if time.monotonic() > end:
            raise AssertionError("timed out waiting")
        time.sleep(0.005)


# -- the registry --------------------------------------------------------------------------
def test_an_outline_provider_needs_syntaxes_and_a_bool_prefer(host: PluginHost) -> None:
    with pytest.raises(ValueError):
        host.provider_hub.add(
            cast(Any, FakeRuntime("a")),
            "outline",
            lambda s: None,
            syntaxes=None,
            globs=None,
            timeout=1.0,
        )
    with pytest.raises(ValueError):
        add(host, "a", lambda s: None, syntaxes=[])
    with pytest.raises(TypeError):
        add(host, "a", lambda s: None, syntaxes="php")
    with pytest.raises(TypeError):
        add(host, "a", lambda s: None, prefer="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        add(host, "a", lambda s: None, timeout=0)
    assert host.provider_hub.registry.entries == []


def test_matching_by_syntax_and_plugin_name(host: PluginHost) -> None:
    add(host, "zeta", lambda s: None)
    add(host, "alpha", lambda s: None)
    add(host, "other", lambda s: None, syntaxes=["ruby"])
    ed = SimpleNamespace(buffer=SimpleNamespace(syntax="php", path=None))
    got = host.provider_hub.entries("outline", cast(Any, ed), None)
    assert [e.plugin for e in got] == ["alpha", "zeta"]


def test_registering_and_disposing_tell_the_windows_once_per_burst(host: PluginHost) -> None:
    calls: list[str] = []
    frame = SimpleNamespace(
        symbols=SimpleNamespace(providers_changed=lambda syntaxes: calls.append("x"))
    )
    host.app.windows.append(cast(Any, frame))
    d1 = add(host, "a", lambda s: None)
    add(host, "b", lambda s: None)
    disp(host).run_pending()
    assert calls == ["x"]
    d1.dispose()
    disp(host).run_pending()
    assert calls == ["x", "x"]


def test_a_stopped_plugin_is_not_asked(host: PluginHost) -> None:
    rt = FakeRuntime("a")
    add(host, "a", lambda s: one(), rt=rt)
    rt.stopped = True
    ed = SimpleNamespace(buffer=SimpleNamespace(syntax="php", path=None))
    assert host.provider_hub.entries("outline", cast(Any, ed), None) == []


# -- the runner ----------------------------------------------------------------------------
def ask(host: PluginHost, doc: object = "doc", text: str = "class Thing {}\n") -> Any:
    (entry,) = host.provider_hub.registry.entries[-1:]
    return host.provider_hub.outlines.ask(entry, doc, text, "php", Path("a.php"))


def result(host: PluginHost, fut: concurrent.futures.Future[list[Symbol]]) -> list[Symbol]:
    wait_for(host, fut.done)
    return fut.result()


def test_the_provider_runs_in_a_worker_thread_with_the_source(host: PluginHost) -> None:
    seen: list[Any] = []

    def fn(source: api.OutlineSource) -> list[api.OutlineItem]:
        seen.append((source, threading.current_thread()))
        return one("Thing")

    add(host, "php", fn)
    (sym,) = result(host, ask(host))
    assert sym.name == "Thing" and sym.kind == SymbolKind.CLASS and sym.visibility == "public"
    source, thread = seen[0]
    assert source == api.OutlineSource("class Thing {}\n", "php", Path("a.php"))
    assert thread is not threading.main_thread() and thread.daemon


def test_trouble_is_skipped_and_logged_once_per_kind(host: PluginHost) -> None:
    mode = ["raise"]

    def fn(source: api.OutlineSource) -> Any:
        if mode[0] == "raise":
            raise ValueError("parser blew up")
        if mode[0] == "str":
            return "nope"
        if mode[0] == "mixed":
            return [one()[0], "x"]
        return one()

    add(host, "php", fn)
    for m in ("raise", "raise", "str", "str", "mixed"):
        mode[0] = m
        assert result(host, ask(host)) == []
        disp(host).run_pending()
    text = host.log.text()
    assert text.count("outline provider skipped (logged once): parser blew up") == 1
    assert text.count("not a list of api.OutlineItem") == 1
    assert "not an OutlineItem" not in text  # the same kind of trouble: not logged again
    mode[0] = "ok"
    assert len(result(host, ask(host))) == 1


def test_none_and_empty_answers_are_just_nothing(host: PluginHost) -> None:
    answers: list[Any] = [None, []]
    add(host, "php", lambda s: answers.pop(0))
    assert result(host, ask(host)) == []
    assert result(host, ask(host)) == []
    assert "skipped" not in host.log.text()


def test_a_timeout_skips_and_the_busy_provider_is_not_asked_again(host: PluginHost) -> None:
    release = threading.Event()
    started = threading.Event()
    calls: list[int] = []

    def slow(source: api.OutlineSource) -> list[api.OutlineItem]:
        calls.append(1)
        started.set()
        release.wait(10)
        return one()

    add(host, "php", slow, timeout=2.0)
    fut = ask(host)
    assert started.wait(5)
    assert not fut.done()
    disp(host).advance(2.5)  # the timer of the dispatcher
    assert fut.result(timeout=2) == []
    assert "timed out after 2.0 s" in host.log.text()
    # still running: asking again (the same document) does not start another thread
    again = ask(host)
    assert again.result(timeout=2) == []
    assert calls == [1]
    assert "still running" in host.log.text()
    # another document is its own business
    other = ask(host, doc="other")
    assert started.wait(5)
    assert calls == [1, 1] and not other.done()
    release.set()
    wait_for(host, other.done)
    assert len(other.result()) == 1
    # the first call returned: the provider is asked again for the first document
    wait_for(
        host,
        lambda: not host.provider_hub.outlines.busy(host.provider_hub.registry.entries[0], "doc"),
    )
    assert len(result(host, ask(host))) == 1
    assert len(calls) == 3


def test_a_late_answer_after_the_timeout_is_dropped(host: PluginHost) -> None:
    release = threading.Event()
    add(host, "php", lambda s: (release.wait(10), one())[1], timeout=1.0)
    fut = ask(host)
    disp(host).advance(1.5)
    assert fut.result(timeout=2) == []
    release.set()  # the call returns now: nothing to settle twice, no error
    entry = host.provider_hub.registry.entries[0]
    wait_for(host, lambda: not host.provider_hub.outlines.busy(entry, "doc"))
    assert fut.result() == []


def test_a_list_that_is_too_big_is_cut_and_noted(host: PluginHost) -> None:
    from untitled3000.core import plugin_outline

    n = plugin_outline.MAX_OUTLINE_ITEMS + 5
    add(host, "php", lambda s: [api.OutlineItem("x", "function", 0, 1, 0, 1)] * n)
    assert len(result(host, ask(host))) == plugin_outline.MAX_OUTLINE_ITEMS
    disp(host).run_pending()
    assert "outline cut: more than" in host.log.text()


# -- the order of the sources ----------------------------------------------------------------
class FakeView:
    def __init__(self, text: str, syntax: str = "php", large: bool = False) -> None:
        self.text = text
        self.buffer = SimpleNamespace(syntax=syntax, path=Path("a.php"))
        self.change_counter = 1
        self.lsp_doc = None
        self._large = large

    def GetText(self) -> str:
        return self.text

    def is_large(self) -> bool:
        return self._large

    def __bool__(self) -> bool:
        return True


def make_source(host: PluginHost) -> SymbolSource:
    frame = SimpleNamespace(app=host.app, project_root=None, outline=None)
    host.app.plugins = host  # type: ignore[attr-defined]
    return SymbolSource(cast(Any, frame))


def server(symbols: list[Symbol] | None, calls: list[str] | None = None) -> Any:
    def lsp(view: Any) -> concurrent.futures.Future[Any]:
        if calls is not None:
            calls.append("lsp")
        f: concurrent.futures.Future[Any] = concurrent.futures.Future()
        if symbols is None:
            f.set_exception(RuntimeError("server down"))
        else:
            f.set_result(symbols)
        return f

    return lsp


def sym(name: str) -> Symbol:
    from untitled3000.core.textpos import Pos, Span

    sp = Span(Pos(0, 0), Pos(0, 1))
    return Symbol(name, SymbolKind.FUNCTION, sp, sp)


def names(host: PluginHost, src: SymbolSource, view: FakeView) -> list[str]:
    got: list[list[Symbol]] = []
    src.request(cast(Any, view), lambda v, s: got.append(s))
    wait_for(host, lambda: bool(got))
    return [s.name for s in got[0]]


def test_the_server_comes_first_and_the_provider_when_it_has_nothing(host: PluginHost) -> None:
    calls: list[str] = []
    add(host, "php", lambda s: calls.append("plugin") or one("FromPlugin"))
    src = make_source(host)
    view = FakeView("class A {}")
    src.lsp = server([sym("FromServer")])
    assert names(host, src, view) == ["FromServer"]
    assert calls == []  # not asked: the server answered
    view.change_counter += 1
    src.lsp = server([])  # answers with no symbols
    assert names(host, src, view) == ["FromPlugin"]
    view.change_counter += 1
    src.lsp = server(None)  # fails
    assert names(host, src, view) == ["FromPlugin"]


def test_prefer_puts_the_provider_before_the_server(host: PluginHost) -> None:
    calls: list[str] = []
    add(host, "php", lambda s: one("FromPlugin"), prefer=True)
    src = make_source(host)
    src.lsp = server([sym("FromServer")], calls)
    view = FakeView("class A {}")
    assert names(host, src, view) == ["FromPlugin"]
    assert calls == []
    # nothing from the preferred provider: on to the server
    view.change_counter += 1
    host.provider_hub.registry.entries[0].fn = lambda s: None
    assert names(host, src, view) == ["FromServer"]


def test_several_providers_by_plugin_name_first_non_empty_wins(host: PluginHost) -> None:
    add(host, "zeta", lambda s: one("Zeta"))
    add(host, "beta", lambda s: None)
    add(host, "alpha", lambda s: one("Alpha"))
    src = make_source(host)
    assert names(host, src, FakeView("x")) == ["Alpha"]


def test_our_own_outline_is_the_last_fallback(host: PluginHost) -> None:
    add(host, "py", lambda s: None, syntaxes=["python"])
    src = make_source(host)
    view = FakeView("def f():\n    pass\n", syntax="python")
    assert names(host, src, view) == ["f"]
    assert src.supports(cast(Any, view))


def test_supports_follows_the_providers(host: PluginHost) -> None:
    src = make_source(host)
    view = FakeView("x")
    assert not src.supports(cast(Any, view))
    d = add(host, "php", lambda s: one())
    assert src.supports(cast(Any, view))
    d.dispose()
    assert not src.supports(cast(Any, view))


def test_large_files_are_not_asked(host: PluginHost) -> None:
    calls: list[str] = []
    add(host, "php", lambda s: calls.append("x") or one())
    src = make_source(host)
    assert names(host, src, FakeView("x", large=True)) == []
    assert calls == []


def test_a_slow_provider_hands_over_to_the_next_source(host: PluginHost) -> None:
    release = threading.Event()
    add(host, "slow", lambda s: (release.wait(10), one("Late"))[1], timeout=1.0)
    src = make_source(host)
    src.lsp = server([sym("FromServer")])
    # the server is first: no wait at all
    assert names(host, src, FakeView("x")) == ["FromServer"]
    src.lsp = None
    view = FakeView("x")
    view.change_counter = 9
    got: list[list[Symbol]] = []
    src.request(cast(Any, view), lambda v, s: got.append(s))
    time.sleep(0.05)
    disp(host).advance(1.5)
    wait_for(host, lambda: bool(got))
    assert got == [[]]  # no other source: nothing, not an error
    release.set()


def test_disposing_drops_the_cache_and_answers_on_their_way(host: PluginHost) -> None:
    release = threading.Event()
    d = add(host, "php", lambda s: one("FromPlugin"))
    src = make_source(host)
    view = FakeView("x")
    assert names(host, src, view) == ["FromPlugin"]
    assert src.cached(cast(Any, view)) is not None
    d.dispose()
    disp(host).run_pending()  # the registry told the windows … (none here): call it ourselves
    src.providers_changed({"php"})
    assert src.cached(cast(Any, view)) is None  # same text version, but not the dead provider's
    assert names(host, src, view) == []
    # an answer already on its way when the provider goes away is not delivered
    d2 = add(host, "php", lambda s: (release.wait(10), one("Zombie"))[1])
    got: list[list[Symbol]] = []
    view.change_counter += 1
    src.request(cast(Any, view), lambda v, s: got.append(s))
    d2.dispose()
    src.providers_changed({"php"})  # the waiting request is asked again, from scratch
    release.set()
    wait_for(host, lambda: bool(got))
    time.sleep(0.1)
    disp(host).run_pending()
    assert got == [[]]  # the dead provider's answer was dropped, the request answered once


# -- ctx.project_files -----------------------------------------------------------------------
def _runtime(host: PluginHost, tmp_path: Path) -> Any:
    from untitled3000.ui.plugins.host import PluginRecord
    from untitled3000.ui.plugins.wx_api import PluginRuntime

    return PluginRuntime(host, PluginRecord("tool", tmp_path, builtin=False))


def test_project_files_shares_the_index_snapshot(host: PluginHost, tmp_path: Path) -> None:
    from untitled3000.core.file_index import FileIndex

    root = tmp_path / "proj"
    root.mkdir()
    fidx = FileIndex(root)
    fidx.add(["a.php", "src/b.php"], check_ignored=False)
    fidx.ready = True
    index = SimpleNamespace(root=root, index=fidx)
    host.app.active_window = lambda: SimpleNamespace(project_root=root)  # type: ignore[attr-defined]
    host.app.index_of = lambda r: index if r == root else None  # type: ignore[attr-defined]
    rt = _runtime(host, tmp_path)
    got = rt.project_files()
    assert isinstance(got, api.ProjectFiles)
    assert got.root == root and got.paths == ("a.php", "src/b.php") and got.ready
    assert got.paths is fidx.snapshot()[1]  # the index's own tuple, not a copy
    assert got.version == fidx.version
    assert rt.project_files(root).paths is got.paths
    fidx.add(["c.php"], check_ignored=False)
    assert rt.project_files().version > got.version
    assert got.paths == ("a.php", "src/b.php")  # a snapshot never changes
    assert rt.project_files(tmp_path / "elsewhere") is None
    with pytest.raises(TypeError):
        rt.project_files(5)


def test_project_files_without_a_project_or_a_finished_scan(
    host: PluginHost, tmp_path: Path
) -> None:
    from untitled3000.core.file_index import FileIndex

    rt = _runtime(host, tmp_path)
    host.app.active_window = lambda: None  # type: ignore[attr-defined]
    assert rt.project_files() is None
    root = tmp_path / "p"
    host.app.active_window = lambda: SimpleNamespace(project_root=root)  # type: ignore[attr-defined]
    host.app.index_of = lambda r: None  # type: ignore[attr-defined]  # still opening
    got = rt.project_files()
    assert got == api.ProjectFiles(root, (), 0, False)
    fidx = FileIndex(root)  # first scan not finished
    host.app.index_of = lambda r: SimpleNamespace(root=root, index=fidx)  # type: ignore[attr-defined]
    assert rt.project_files().ready is False  # type: ignore[union-attr]


def test_fallback_is_a_definition_only_bool(host: PluginHost) -> None:
    reg = host.provider_hub.registry
    kw: dict[str, Any] = {"syntaxes": None, "globs": None, "timeout": 1.0}
    with pytest.raises(TypeError):
        reg.add(cast(Any, FakeRuntime("a")), "definition", lambda v, p: None, fallback=1, **kw)
    with pytest.raises(ValueError):
        reg.add(cast(Any, FakeRuntime("a")), "hover", lambda v, p: None, fallback=True, **kw)
    reg.add(cast(Any, FakeRuntime("a")), "definition", lambda v, p: None, fallback=True, **kw)
    assert [e.fallback for e in reg.entries] == [True]


# -- coalescing: typing during a slow call ---------------------------------------------------
def started(host: PluginHost, gate: Any) -> None:
    """Pump the dispatcher until the provider's next call has started."""
    end = time.monotonic() + 5
    while not gate.started.acquire(timeout=0.01):
        disp(host).run_pending()
        assert time.monotonic() < end, "the provider was not called"


class Gate:
    """A provider whose calls wait for the test to let them go; records the texts it got."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.started = threading.Semaphore(0)
        self.release = threading.Semaphore(0)

    def __call__(self, source: api.OutlineSource) -> list[api.OutlineItem]:
        self.texts.append(source.text)
        self.started.release()
        assert self.release.acquire(timeout=10)
        return one(source.text)


def test_typing_during_a_slow_call_is_coalesced_and_never_answers_empty(host: PluginHost) -> None:
    gate = Gate()
    add(host, "php", gate, timeout=5.0)
    runner = host.provider_hub.outlines
    (entry,) = host.provider_hub.registry.entries
    f1 = runner.ask(entry, "doc", "v1", "php", None)
    assert gate.started.acquire(timeout=5)
    f2 = runner.ask(entry, "doc", "v2", "php", None)  # typing while the first call runs …
    f3 = runner.ask(entry, "doc", "v3", "php", None)  # … the newest text wins
    disp(host).run_pending()
    assert not (f1.done() or f2.done() or f3.done())  # nothing answered "empty" meanwhile
    gate.release.release()
    wait_for(host, f1.done)
    assert [s.name for s in f1.result()] == ["v1"]
    assert not f2.done()
    assert gate.started.acquire(timeout=5)  # the queued call started with the newest text
    gate.release.release()
    wait_for(host, lambda: f2.done() and f3.done())
    assert [s.name for s in f2.result()] == ["v3"] == [s.name for s in f3.result()]
    assert gate.texts == ["v1", "v3"]  # two calls, not three
    wait_for(host, lambda: not runner.busy(entry, "doc"))


def test_the_timeout_of_a_queued_call_starts_when_it_starts(host: PluginHost) -> None:
    gate = Gate()
    add(host, "php", gate, timeout=5.0)
    runner = host.provider_hub.outlines
    (entry,) = host.provider_hub.registry.entries
    f1 = runner.ask(entry, "doc", "v1", "php", None)
    assert gate.started.acquire(timeout=5)
    f2 = runner.ask(entry, "doc", "v2", "php", None)
    disp(host).advance(4.0)
    gate.release.release()
    wait_for(host, f1.done)
    assert gate.started.acquire(timeout=5)
    disp(host).advance(4.0)  # 8 s since the request, 4 s since the call started
    assert not f2.done()
    gate.release.release()
    wait_for(host, f2.done)
    assert [s.name for s in f2.result()] == ["v2"]
    assert "timed out" not in host.log.text()


def test_a_queued_call_behind_a_timed_out_one_is_skipped(host: PluginHost) -> None:
    gate = Gate()
    add(host, "php", gate, timeout=2.0)
    runner = host.provider_hub.outlines
    (entry,) = host.provider_hub.registry.entries
    f1 = runner.ask(entry, "doc", "v1", "php", None)
    assert gate.started.acquire(timeout=5)
    f2 = runner.ask(entry, "doc", "v2", "php", None)
    disp(host).advance(2.5)
    assert f1.result(timeout=2) == [] and f2.result(timeout=2) == []
    assert gate.texts == ["v1"]  # the queued call never started: its thread is taken
    assert runner.ask(entry, "doc", "v3", "php", None).result(timeout=2) == []
    gate.release.release()
    wait_for(host, lambda: not runner.busy(entry, "doc"))
    assert host.log.text().count("timed out") == 1


def test_a_stopped_plugin_is_not_called(host: PluginHost) -> None:
    calls: list[int] = []
    rt = FakeRuntime("php")
    add(host, "php", lambda s: calls.append(1) or one(), rt=rt)
    (entry,) = host.provider_hub.registry.entries
    rt.stopped = True
    assert host.provider_hub.outlines.ask(entry, "doc", "x", "php", None).result(timeout=2) == []
    assert calls == []


@pytest.mark.parametrize("prefer", [True, False])
def test_typing_never_flips_the_outline(host: PluginHost, prefer: bool) -> None:
    gate = Gate()
    add(host, "php", gate, prefer=prefer)
    src = make_source(host)
    src.lsp = server([])  # the server has nothing: the provider decides in both orders
    view = FakeView("v1")
    seen: list[list[str]] = []
    src.listeners.append(lambda v, symbols: seen.append([s.name for s in symbols]))
    got: list[list[str]] = []
    src.request(cast(Any, view), lambda v, s: got.append([x.name for x in s]))
    started(host, gate)
    view.text, view.change_counter = "v2", 2  # typing while the first call runs
    src.request(cast(Any, view), lambda v, s: got.append([x.name for x in s]))
    disp(host).run_pending()
    gate.release.release()
    started(host, gate)
    gate.release.release()
    wait_for(host, lambda: len(got) == 2)
    assert got == [["v2"], ["v2"]]  # both asks were served by the newest text
    assert seen == [["v2"]]  # the pane never saw an empty or an older outline
    assert [s.name for s in cast(Any, src.cached(cast(Any, view)))] == ["v2"]


def test_a_raising_source_is_skipped_and_the_next_asked(host: PluginHost) -> None:
    add(host, "php", lambda s: one("FromPlugin"))
    src = make_source(host)

    def broken(view: Any) -> Any:
        raise RuntimeError("bridge exploded")

    src.lsp = broken
    assert names(host, src, FakeView("x")) == ["FromPlugin"]


def test_providers_changed_forgets_only_the_syntaxes_it_covers(host: PluginHost) -> None:
    d = add(host, "php", lambda s: one("Php"))
    add(host, "py", lambda s: one("Py"), syntaxes=["ruby"])
    src = make_source(host)
    php, ruby = FakeView("x"), FakeView("y", syntax="ruby")
    ruby.buffer.path = Path("b.rb")
    assert names(host, src, php) == ["Php"] and names(host, src, ruby) == ["Py"]
    d.dispose()
    disp(host).run_pending()
    src.providers_changed({"php"})
    assert src.cached(cast(Any, php)) is None
    assert src.cached(cast(Any, ruby)) is not None  # not touched


def test_the_registry_tells_which_syntaxes_changed(host: PluginHost) -> None:
    reg = host.provider_hub.registry
    d = add(host, "a", lambda s: None, syntaxes=["php", "twig"])
    assert reg.outline_changed == {"php", "twig"}
    reg.outline_changed.clear()
    d.dispose()
    assert reg.outline_changed == {"php", "twig"}


def test_project_files_reads_ready_before_the_snapshot(host: PluginHost, tmp_path: Path) -> None:
    order: list[str] = []

    class Idx:
        @property
        def ready(self) -> bool:
            order.append("ready")
            return True

        def snapshot(self) -> tuple[int, tuple[str, ...]]:
            order.append("snapshot")
            return 3, ("a",)

    root = tmp_path / "p"
    host.app.active_window = lambda: SimpleNamespace(project_root=root)  # type: ignore[attr-defined]
    host.app.index_of = lambda r: SimpleNamespace(root=root, index=Idx())  # type: ignore[attr-defined]
    got = _runtime(host, tmp_path).project_files()
    assert order == ["ready", "snapshot"] and got.version == 3 and got.ready  # type: ignore[union-attr]


@pytest.mark.parametrize("change", ["text", "syntax"])
def test_a_caller_is_answered_when_the_file_changes_and_nobody_asks_again(
    host: PluginHost, change: str
) -> None:
    """The Claude actions ask once: an edit (or another syntax) while the server works must
    not leave them without an answer, nor hand them the old outline."""
    src = make_source(host)
    asked: list[concurrent.futures.Future[Any]] = []

    def lsp(view: Any) -> concurrent.futures.Future[Any]:
        asked.append(concurrent.futures.Future())
        return asked[-1]

    src.lsp = lsp
    view = FakeView("v1")
    got: list[list[str]] = []
    src.request(cast(Any, view), lambda v, s: got.append([x.name for x in s]))
    if change == "text":
        view.text, view.change_counter = "v2", 2
    else:
        view.buffer.syntax = "ruby"
    asked[0].set_result([sym("Old")])
    disp(host).run_pending()
    assert got == [] and len(asked) == 2  # asked again for what the file is now
    asked[1].set_result([sym("New")])
    disp(host).run_pending()
    assert got == [["New"]]
    assert [s.name for s in cast(Any, src.cached(cast(Any, view)))] == ["New"]


def test_a_new_syntax_is_asked_for_while_the_old_request_runs(host: PluginHost) -> None:
    add(host, "rb", lambda s: one("Ruby"), syntaxes=["ruby"])
    src = make_source(host)
    never: concurrent.futures.Future[Any] = concurrent.futures.Future()
    src.lsp = lambda view: never if view.buffer.syntax == "php" else None
    view = FakeView("x")
    src.request(cast(Any, view))
    view.buffer.syntax = "ruby"  # same text, so the same version
    assert names(host, src, view) == ["Ruby"]
    never.set_result([sym("Php")])
    disp(host).run_pending()
    assert [s.name for s in cast(Any, src.cached(cast(Any, view)))] == ["Ruby"]
