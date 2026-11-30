"""Save participants without windows: :class:`SaveRun` (ui/plugins/save_run.py) driven by a
``ManualDispatcher`` + a real ``AsyncRuntime``, and the plugin host's registry
(``ctx.on_will_save``: validation, order, ``plugins.save_order``, disposal) on a minimal
fake application. The editor side (minimal edit, undo, carets, closing) is in
``test_save_participants.py`` (GUI)."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from untitled3000 import api
from untitled3000.core.async_bridge import AsyncRuntime, ManualDispatcher
from untitled3000.core.save_participants import ParticipantSpec
from untitled3000.core.settings import Settings, parse_settings_object
from untitled3000.ui.plugins.host import PluginHost
from untitled3000.ui.plugins.save_run import SaveRun, Skipped, WillSaveEntry


@pytest.fixture(scope="module")
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime("test-save-run").start()
    yield rt
    rt.shutdown()


class FakeRuntime:
    """The bits of a ``PluginRuntime`` a save run touches."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.stopped = False
        self.subscriptions = api.Subscriptions()

    def view(self, ed: Any) -> Any:
        return ed


def entry(
    name: str, fn: Callable[[api.WillSave], Any], timeout_s: float | None = None
) -> WillSaveEntry:
    return WillSaveEntry(cast(Any, FakeRuntime(name)), fn, ParticipantSpec(name), timeout_s)


class Harness:
    def __init__(self, runtime: AsyncRuntime, entries: list[WillSaveEntry], **kw: Any) -> None:
        self.disp = ManualDispatcher()
        self.results: list[str] = []
        self.skips: list[tuple[str, Skipped]] = []
        self.saves: list[api.WillSave] = []

        def make_save(e: WillSaveEntry, text: str) -> api.WillSave:
            save = api.WillSave(cast(Any, None), Path("x.py"), text, "python", "manual")
            self.saves.append(save)
            return save

        self.run = SaveRun(
            entries,
            make_save,
            runtime=runtime,
            dispatcher=self.disp,
            default_timeout_s=kw.get("timeout", 5.0),
            budget_s=kw.get("budget", 10.0),
            on_done=self.results.append,
            on_skip=lambda e, s: self.skips.append((e.plugin, s)),
            clock=lambda: self.disp.now,
        )

    def settle(self, until: Callable[[], bool], timeout: float = 5.0) -> None:
        """Deliver background results until ``until()`` (results arrive from the loop)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.disp.run_pending()
            if until():
                return
            time.sleep(0.002)
        raise AssertionError("condition not reached")


# -- SaveRun -------------------------------------------------------------------------------
def test_sync_participants_chain_their_text(runtime: AsyncRuntime) -> None:
    h = Harness(
        runtime,
        [
            entry("upper", lambda s: s.text.upper()),
            entry("nothing", lambda s: None),
            entry("exclaim", lambda s: s.text + "!"),
        ],
    )
    h.run.start("abc")
    assert h.run.done and h.results == ["ABC!"]
    assert [s.text for s in h.saves] == ["abc", "ABC", "ABC"]
    assert h.skips == []


def test_coroutine_result_comes_back_through_the_dispatcher(runtime: AsyncRuntime) -> None:
    seen: list[bool] = []

    def participant(save: api.WillSave) -> Any:
        text = save.text  # read on the GUI thread, then work in the background

        async def work() -> str:
            seen.append(threading.current_thread() is threading.main_thread())
            await asyncio.sleep(0)
            return text.replace("a", "b")

        return work()

    h = Harness(runtime, [entry("fmt", participant), entry("after", lambda s: s.text + ".")])
    h.run.start("aaa")
    assert not h.run.done  # nothing waits on the GUI thread
    h.settle(lambda: h.run.done)
    assert h.results == ["bbb."] and seen == [False]


def test_exception_skips_only_that_participant(runtime: AsyncRuntime) -> None:
    class FormatError(Exception):
        pass

    def broken(save: api.WillSave) -> str:
        raise FormatError("cannot parse line 3", "the long detail")

    h = Harness(runtime, [entry("bad", broken), entry("good", lambda s: s.text + "!")])
    h.run.start("x")
    assert h.results == ["x!"]
    assert len(h.skips) == 1
    name, skipped = h.skips[0]
    assert name == "bad" and skipped.why == "cannot parse line 3"
    assert isinstance(skipped.exc, FormatError)


def test_failing_coroutine_is_skipped(runtime: AsyncRuntime) -> None:
    async def fails() -> str:
        raise RuntimeError("tool not found")

    h = Harness(runtime, [entry("bad", lambda s: fails()), entry("ok", lambda s: "done")])
    h.run.start("x")
    h.settle(lambda: h.run.done)
    assert h.results == ["done"]
    assert [(n, s.why) for n, s in h.skips] == [("bad", "tool not found")]


def test_wrong_result_type_is_skipped(runtime: AsyncRuntime) -> None:
    h = Harness(runtime, [entry("bytes", lambda s: b"x"), entry("ok", lambda s: s.text + "y")])
    h.run.start("x")
    assert h.results == ["xy"]
    assert h.skips[0][1].why == "returned bytes, not the text or None"


def test_timeout_cancels_the_coroutine_and_goes_on(runtime: AsyncRuntime) -> None:
    started, cancelled = threading.Event(), threading.Event()

    async def slow() -> str:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "too late"

    h = Harness(
        runtime,
        [entry("slow", lambda s: slow(), timeout_s=2.0), entry("next", lambda s: s.text + "+")],
    )
    h.run.start("x")
    assert started.wait(5)
    h.disp.advance(1.9)
    assert not h.run.done
    h.disp.advance(0.2)
    assert h.results == ["x+"]
    assert [(n, s.why) for n, s in h.skips] == [("slow", "timed out after 2.0 s")]
    assert cancelled.wait(5)


def test_default_timeout_from_the_setting(runtime: AsyncRuntime) -> None:
    async def slow() -> str:
        await asyncio.sleep(30)
        return "x"

    h = Harness(runtime, [entry("slow", lambda s: slow())], timeout=0.5)
    h.run.start("a")
    h.disp.advance(0.6)
    assert h.results == ["a"] and h.skips[0][1].why == "timed out after 0.5 s"


def test_budget_caps_the_whole_save(runtime: AsyncRuntime) -> None:
    async def slow() -> str:
        await asyncio.sleep(30)
        return "x"

    h = Harness(
        runtime,
        [entry("slow", lambda s: slow(), timeout_s=10), entry("late", lambda s: "never")],
        budget=3.0,
    )
    h.run.start("a")
    h.disp.advance(3.1)
    assert h.results == ["a"]
    assert [(n, s.why) for n, s in h.skips] == [
        ("slow", "timed out after 3.0 s"),
        ("late", "no time left in the save budget"),
    ]


def test_late_result_after_a_timeout_is_ignored(runtime: AsyncRuntime) -> None:
    release = threading.Event()

    async def stubborn() -> str:
        # ignores cancellation for a moment, like a tool that is slow to die
        while not release.is_set():
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                continue
        return "late"

    h = Harness(runtime, [entry("slow", lambda s: stubborn(), timeout_s=1)])
    h.run.start("a")
    h.disp.advance(1.1)
    assert h.results == ["a"]
    release.set()
    time.sleep(0.05)
    h.disp.run_pending()
    assert h.results == ["a"]


def test_check_timeout_works_without_the_timers(runtime: AsyncRuntime) -> None:
    """A caller waiting for the run (closing) polls the timeout itself."""

    async def slow() -> str:
        await asyncio.sleep(30)
        return "x"

    h = Harness(runtime, [entry("slow", lambda s: slow(), timeout_s=1)])
    h.run.start("a")
    h.run.check_timeout()
    assert not h.run.done
    h.disp.now = 1.0  # the clock moved, no timer ran
    h.run.check_timeout()
    assert h.results == ["a"] and h.skips[0][1].why == "timed out after 1.0 s"


def test_finish_now_skips_the_running_and_the_rest(runtime: AsyncRuntime) -> None:
    async def slow() -> str:
        await asyncio.sleep(30)
        return "x"

    h = Harness(runtime, [entry("slow", lambda s: slow()), entry("rest", lambda s: "never")])
    h.run.start("a")
    h.run.finish_now("timed out (closing)")
    assert h.results == ["a"]
    assert [(n, s.why) for n, s in h.skips] == [
        ("slow", "timed out (closing)"),
        ("rest", "no time left in the save budget"),
    ]


def test_cancel_drops_everything(runtime: AsyncRuntime) -> None:
    async def quick() -> str:
        await asyncio.sleep(0.01)
        return "x"

    h = Harness(runtime, [entry("q", lambda s: quick())])
    h.run.start("a")
    h.run.cancel()
    time.sleep(0.05)
    h.disp.advance(10)
    assert h.run.done and h.results == []


def test_stopped_plugin_is_left_out(runtime: AsyncRuntime) -> None:
    e = entry("gone", lambda s: "changed")
    e.runtime.stopped = True
    h = Harness(runtime, [e, entry("ok", lambda s: None)])
    h.run.start("a")
    assert h.results == ["a"] and h.skips == []


def test_any_awaitable_works(runtime: AsyncRuntime) -> None:
    class Awaitable:
        def __await__(self) -> Any:
            yield from asyncio.sleep(0).__await__()
            return "from an awaitable"

    h = Harness(runtime, [entry("a", lambda s: Awaitable())])
    h.run.start("a")
    h.settle(lambda: h.run.done)
    assert h.results == ["from an awaitable"]


# -- the host's registry -------------------------------------------------------------------
@pytest.fixture
def host(tmp_path: Path, runtime: AsyncRuntime) -> PluginHost:
    app = SimpleNamespace(
        paths=SimpleNamespace(data_dir=tmp_path, plugins_dir=tmp_path / "plugins"),
        settings=Settings(),
        runtime=runtime,
        dispatcher=ManualDispatcher(),
    )
    return PluginHost(cast(Any, app), builtin_dir=tmp_path / "none")


def _register(host: PluginHost, name: str, fn: Any = None, **kw: Any) -> api.Disposable:
    rt = cast(Any, FakeRuntime(name))
    return host.add_will_save(
        rt,
        fn or (lambda s: None),
        order=kw.get("order", 100),
        languages=kw.get("languages"),
        timeout=kw.get("timeout"),
    )


def test_host_orders_by_order_name_and_setting(host: PluginHost) -> None:
    _register(host, "black_format", order=20, languages=["python"])
    _register(host, "isort_format", order=10, languages=("python",))
    _register(host, "md", order=1, languages=["markdown"])
    _register(host, "everything")
    names = [e.plugin for e in host.save_participants("python")]
    assert names == ["isort_format", "black_format", "everything"]
    host.app.settings.set_layer(
        "user", parse_settings_object({"plugins.save_order": ["everything", "black_format"]})
    )
    names = [e.plugin for e in host.save_participants("python")]
    assert names == ["everything", "black_format", "isort_format"]
    assert [e.plugin for e in host.save_participants("markdown")] == ["everything", "md"]


def test_host_without_participants_is_free(host: PluginHost) -> None:
    ed = SimpleNamespace(buffer=SimpleNamespace(syntax="python"))
    assert host.save_participants("python") == []
    run = host.will_save(
        cast(Any, ed), path=Path("a.py"), reason="manual", project_root=None, on_done=print
    )
    assert run is None


def test_host_disposal_and_stopped_plugins(host: PluginHost) -> None:
    d = _register(host, "a")
    _register(host, "b")
    d.dispose()
    assert [e.plugin for e in host.save_participants("plain")] == ["b"]
    host.save_participants("plain")[0].runtime.stopped = True
    assert host.save_participants("plain") == []


def test_host_will_save_builds_the_run(host: PluginHost, tmp_path: Path) -> None:
    got: list[api.WillSave] = []

    def participant(save: api.WillSave) -> str:
        got.append(save)
        return save.text.strip() + "\n"

    _register(host, "fmt", participant, languages=["python"])
    host.app.settings.set_layer(
        "user",
        parse_settings_object({"plugins": {"save_budget_ms": 8000, "save_close_budget_ms": 1500}}),
    )
    ed = SimpleNamespace(buffer=SimpleNamespace(syntax="plain"))
    done: list[str] = []
    run = host.will_save(
        cast(Any, ed),
        path=tmp_path / "a.py",
        reason="close",
        project_root=tmp_path,
        on_done=done.append,
        closing=True,
        syntax="python",  # a first save of an untitled buffer as .py
    )
    assert run is not None and run.budget_s == 1.5
    run.start("  x = 1  ")
    assert done == ["x = 1\n"]
    save = got[0]
    assert (save.view, save.path, save.syntax, save.reason, save.project_root) == (
        ed,
        tmp_path / "a.py",
        "python",
        "close",
        tmp_path,
    )
    assert host.log.for_plugin("fmt") == []


def test_host_logs_skipped_participants(host: PluginHost) -> None:
    def broken(save: api.WillSave) -> str:
        raise ValueError("bad config")

    _register(host, "broken", broken)
    ed = SimpleNamespace(buffer=SimpleNamespace(syntax="plain"))
    run = host.will_save(
        cast(Any, ed), path=Path("a.txt"), reason="manual", project_root=None, on_done=print
    )
    assert run is not None
    run.start("x")
    assert "save participant skipped: bad config" in host.log.text()


@pytest.mark.parametrize(
    ("kw", "error"),
    [
        ({"order": "10"}, TypeError),
        ({"order": True}, TypeError),
        ({"languages": "python"}, TypeError),
        ({"languages": ["python", 3]}, TypeError),
        ({"timeout": 0}, ValueError),
        ({"timeout": -1.0}, ValueError),
        ({"timeout": "5"}, ValueError),
    ],
)
def test_host_validates_registration(host: PluginHost, kw: dict[str, Any], error: type) -> None:
    with pytest.raises(error):
        _register(host, "p", **kw)


def test_host_refuses_a_non_callable(host: PluginHost) -> None:
    with pytest.raises(TypeError):
        host.add_will_save(
            cast(Any, FakeRuntime("p")), cast(Any, "nope"), order=1, languages=None, timeout=None
        )
