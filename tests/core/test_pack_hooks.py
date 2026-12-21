"""Calling language pack hooks (API 1.8.0): activation on demand, time limits, failures and
the checks of what a hook returns (``core/pack_hooks.py``)."""

from __future__ import annotations

import concurrent.futures
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from untitled3000 import api
from untitled3000.core.pack_hooks import (
    MAX_RUNNING,
    HookFailure,
    PackHooks,
    check_adapter_launch,
    check_server_launch,
    check_templates,
)

ABS = Path(__file__).resolve().parent  # an absolute folder on every OS


def in_worker[T](fn: Any, *args: Any, **kw: Any) -> Any:
    """Run ``fn`` in a worker thread (hooks are never called on the main thread)."""
    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        return ex.submit(fn, *args, **kw).result(timeout=30)


def start(**kw: Any) -> api.ServerStart:
    base: dict[str, Any] = {
        "server": "demo_ls",
        "plugin": "demo",
        "command": ("demo-ls", "--stdio"),
        "settings": {"a": 1},
        "initialization_options": None,
        "env": {"X": "1"},
        "root": Path("/p"),
        "single_file": False,
        "trusted": True,
        "pack_settings": {},
        "plugin_dir": Path("/plugins/demo"),
        "os": "linux",
    }
    return api.ServerStart(**{**base, **kw})


def test_a_published_hook_runs_in_a_thread_of_its_own() -> None:
    hooks = PackHooks()
    seen: list[str] = []

    def hook(arg: str) -> str:
        seen.append(threading.current_thread().name)
        return arg.upper()

    hooks.publish("demo", {"h:f": hook})
    assert in_worker(hooks.call, "demo", "h:f", "x", point="start") == "X"
    assert seen[0] == "pack-hook-demo"


def test_never_on_the_main_thread() -> None:
    hooks = PackHooks()
    hooks.publish("demo", {"h:f": lambda a: a})
    with pytest.raises(RuntimeError):
        hooks.call("demo", "h:f", 1, point="start")


def test_the_pack_is_activated_on_demand() -> None:
    hooks = PackHooks()
    asked: list[str] = []

    def activate(plugin: str) -> None:
        asked.append(plugin)
        threading.Timer(0.05, lambda: hooks.publish(plugin, {"h:f": lambda a: a + 1})).start()

    hooks.activator = activate
    assert in_worker(hooks.call, "demo", "h:f", 1, point="start") == 2
    assert asked == ["demo"]


def test_activation_failure_and_time_out() -> None:
    hooks = PackHooks()
    hooks.activator = lambda p: hooks.fail(p, "ImportError: no module named x")
    with pytest.raises(HookFailure, match="not ready: ImportError"):
        in_worker(hooks.call, "demo", "h:f", 1, point="start")
    later = PackHooks()
    later.activator = lambda p: None  # never answers
    with pytest.raises(HookFailure, match=r"did not start in 0\.1 s"):
        in_worker(later.call, "demo", "h:f", 1, point="start", activation_limit=0.1)


def test_a_shared_limit_covers_the_activation_and_the_hook() -> None:
    hooks = PackHooks()

    def activate(plugin: str) -> None:
        threading.Timer(
            0.3, lambda: hooks.publish(plugin, {"h:f": lambda a: time.sleep(0.5)})
        ).start()

    hooks.activator = activate
    t0 = time.monotonic()
    with pytest.raises(HookFailure, match="did not answer"):
        in_worker(hooks.call, "demo", "h:f", 1, point="templates", limit=0.6, shared_limit=True)
    assert time.monotonic() - t0 < 0.9  # not 0.3 + 0.6


def test_a_missing_function_and_retract() -> None:
    hooks = PackHooks()
    hooks.publish("demo", {"h:f": lambda a: a})
    with pytest.raises(HookFailure, match="has no hook h:g"):
        in_worker(hooks.call, "demo", "h:g", 1, point="start")
    hooks.retract("demo")
    assert not hooks.is_ready("demo")


def test_hook_error_exceptions_and_the_log() -> None:
    hooks = PackHooks()
    logged: list[tuple[str, str, Any]] = []
    hooks.reporter = lambda p, m, e: logged.append((p, m, e))

    def refuse(_a: Any) -> None:
        raise api.HookError("clangd 9 is too old")

    def boom(_a: Any) -> None:
        raise ValueError("bad")

    hooks.publish("demo", {"h:refuse": refuse, "h:boom": boom})
    with pytest.raises(HookFailure, match=r"^clangd 9 is too old$") as e:
        in_worker(hooks.call, "demo", "h:refuse", 1, point="start")
    assert e.value.refused and logged == []
    with pytest.raises(HookFailure, match="hook start of the plugin demo failed: ValueError: bad"):
        in_worker(hooks.call, "demo", "h:boom", 1, point="start")
    assert logged and logged[0][0] == "demo" and isinstance(logged[0][2], ValueError)


def test_a_slow_hook_is_abandoned_and_two_stuck_ones_stop_the_pack() -> None:
    hooks = PackHooks()
    release = threading.Event()
    hooks.publish("demo", {"h:slow": lambda _a: release.wait(10), "h:ok": lambda a: a})
    for _ in range(2):
        with pytest.raises(HookFailure, match=r"did not answer in 0\.05 s"):
            in_worker(hooks.call, "demo", "h:slow", 1, point="start", limit=0.05)
    with pytest.raises(HookFailure, match="hooks do not answer"):
        in_worker(hooks.call, "demo", "h:ok", 1, point="start")
    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            assert in_worker(hooks.call, "demo", "h:ok", 7, point="start") == 7
            break
        except HookFailure:
            time.sleep(0.02)
    else:
        pytest.fail("the pack's hooks stayed blocked after the slow calls ended")


def test_settings_are_a_frozen_copy() -> None:
    hooks = PackHooks()
    values = {"server.path": "/x", "args": ["-v"]}
    hooks.set_settings("demo", values)
    values["args"].append("-q")
    got = hooks.settings("demo")
    assert got["args"] == ["-v"]
    with pytest.raises(TypeError):
        got["x"] = 1  # type: ignore[index]
    assert dict(hooks.settings("other")) == {}


def test_check_server_launch() -> None:
    s = start()
    plan = check_server_launch(None, s)
    assert plan.command == ("demo-ls", "--stdio") and plan.settings == {"a": 1}
    plan = check_server_launch(
        s.launch(command=["demo-ls", "--x"], search_dirs=[ABS], env={"X": None}),
        s,
    )
    assert plan.command == ("demo-ls", "--x")
    assert plan.search_dirs == (ABS,) and plan.env == {"X": None}
    for bad, msg in (
        (s.launch(command=[]), "command"),
        (s.launch(command="demo-ls"), "command"),
        (s.launch(settings=[1]), "settings"),
        (s.launch(settings={"x": object()}), "not JSON"),
        (s.launch(env={"X": 1}), "env"),
        (s.launch(search_dirs=["relative/dir"]), "absolute"),
        (s.launch(notes="one"), "notes"),
        ({"command": ["x"]}, "not api.ServerLaunch"),
    ):
        with pytest.raises(HookFailure, match=msg):
            check_server_launch(bad, s)


def test_check_adapter_launch_and_templates() -> None:
    a = api.AdapterStart(
        type="demo-dbg", label="Demo", plugin="demo", request="launch",
        arguments={"program": "x"}, command=("demo-dap",), transport="stdio", port=None,
        root=None, trusted=True, stop_on_entry=False, pack_settings={},
        plugin_dir=Path("/p"), os="windows",
    )  # fmt: skip
    plan = check_adapter_launch(a.launch(arguments={"program": "x.exe"}, env={"P": "1"}), a)
    assert plan.arguments == {"program": "x.exe"} and plan.env == {"P": "1"}
    with pytest.raises(HookFailure, match="arguments"):
        check_adapter_launch(a.launch(arguments=[]), a)
    assert check_templates(None, "demo").configurations is None
    t = check_templates(
        api.Templates(configurations=[{"name": "Run", "program": "a"}], inputs={"p": "b"}),
        "demo",
    )
    assert t.configurations == ({"name": "Run", "program": "a"},) and t.inputs == {"p": "b"}
    with pytest.raises(HookFailure, match="with a name"):
        check_templates(api.Templates(configurations=[{"program": "a"}]), "demo")
    with pytest.raises(HookFailure, match="values"):
        check_templates(api.Templates(values={"a": 1}), "demo")  # type: ignore[dict-item]


def test_a_hanging_pack_never_delays_another_packs_hooks() -> None:
    hooks = PackHooks()
    release = threading.Event()
    hooks.publish("hangs", {"h:slow": lambda _a: release.wait(10)})
    hooks.publish("fine", {"h:ok": lambda a: a})
    try:
        with concurrent.futures.ThreadPoolExecutor(8) as ex:
            slow = [
                ex.submit(hooks.call, "hangs", "h:slow", 1, point="start", limit=0.2)
                for _ in range(6)
            ]
            time.sleep(0.05)  # the hanging calls hold their threads now
            for i in range(10):
                assert in_worker(hooks.call, "fine", "h:ok", i, point="start", limit=1) == i
            failures = [str(f.exception(5)) for f in slow]
        # at most MAX_RUNNING ran; the others failed at once
        assert sum("already has" in m for m in failures) == 6 - MAX_RUNNING
        # a reload keeps the count of the calls still hanging
        hooks.retract("hangs")
        hooks.publish("hangs", {"h:slow": lambda _a: release.wait(10)})
        with pytest.raises(HookFailure, match="hooks do not answer"):
            in_worker(hooks.call, "hangs", "h:slow", 1, point="start", limit=0.05)
    finally:
        release.set()
