"""DebugManager + DebugSession against the scriptable fake adapter (deterministic)."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from dap_helpers import Recorder, commands, read_log, wait_until

from untitled3000.core.breakpoints import BreakpointStore, FunctionBreakpoint
from untitled3000.core.launch import LaunchConfig, LaunchError
from untitled3000.services.dap.client import AdapterNotRunning
from untitled3000.services.dap.config import DebugSettings
from untitled3000.services.dap.events import (
    BreakpointStatusEvent,
    CapabilitiesEvent,
    ContinuedEvent,
    ExitedEvent,
    OutputEvent,
    ProcessEvent,
    SessionStateEvent,
    StoppedEvent,
    ThreadEvent,
)
from untitled3000.services.dap.manager import DebugManager, NoSession, SessionActive
from untitled3000.services.dap.protocol import DapError

type MakeManager = Callable[..., DebugManager]
type FakeConfig = Callable[..., LaunchConfig]


def _states(rec: Recorder, sid: int) -> list[str]:
    return [e.state for e in rec.of(SessionStateEvent) if e.session_id == sid]


def _prog(tmp_path: Path) -> str:
    return str(tmp_path / "prog.py")


def test_handshake_order_and_initialize_arguments(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    store = BreakpointStore()
    store.add(_prog(tmp_path), 4)
    m.set_all_breakpoints(store.snapshot())
    m.set_function_breakpoints([FunctionBreakpoint("main")])
    sid = m.start(fake_config()).result(15)
    recorder.wait(StoppedEvent)
    cmds = commands(tmp_path / "fake.jsonl")
    assert cmds[:2] == ["initialize", "launch"]
    config_phase = cmds[2 : cmds.index("configurationDone")]
    assert sorted(config_phase) == [
        "setBreakpoints",
        "setExceptionBreakpoints",
        "setFunctionBreakpoints",
    ]
    log = read_log(tmp_path / "fake.jsonl")
    init = log[0]["arguments"]
    assert init["linesStartAt1"] is True and init["columnsStartAt1"] is True
    assert init["pathFormat"] == "path"
    assert init["supportsVariableType"] is True
    assert init["supportsRunInTerminalRequest"] is False
    assert init["adapterID"] == "fake"
    sb = next(x for x in log if x.get("command") == "setBreakpoints")["arguments"]
    assert sb["breakpoints"] == [{"line": 5}]  # 0-based 4 → DAP 5
    exc = next(x for x in log if x.get("command") == "setExceptionBreakpoints")["arguments"]
    assert exc == {"filters": ["uncaught"]}  # adapter defaults
    assert _states(recorder, sid)[0] == "initializing"
    assert recorder.of(CapabilitiesEvent)[0].exception_filters[1].filter == "uncaught"


def test_stop_inspect_step_continue_exit(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    store = BreakpointStore()
    bp = store.add(_prog(tmp_path), 2)  # DAP line 3
    m.set_all_breakpoints(store.snapshot())
    sid = m.start(fake_config(exit_code=7, depth=30)).result(15)

    st = recorder.wait(BreakpointStatusEvent)
    assert st.statuses[0].id == bp.id and st.statuses[0].verified
    assert st.statuses[0].line == 2 and st.statuses[0].adapter_id is not None
    stopped = recorder.wait(StoppedEvent)
    assert stopped.reason == "breakpoint" and stopped.thread_id == 1
    assert stopped.hit_breakpoint_ids == (bp.id,)
    assert stopped.all_threads_stopped
    wait_until(lambda: (s := m.active_session()) is not None and s.state == "stopped")
    info = m.active_session()
    assert info is not None and info.stopped_thread_id == 1 and info.debuggee_pid

    out = recorder.wait(OutputEvent, lambda e: e.category == "stdout")
    assert out.output == "hello from fake\n"
    assert not [e for e in recorder.of(OutputEvent) if e.category == "telemetry"]
    assert recorder.of(ProcessEvent)[0].name == "fake-program"
    assert recorder.of(ThreadEvent)[0].reason == "started"

    threads = m.threads().result(5)
    assert [(t.id, t.name) for t in threads] == [(1, "MainThread")]
    page = m.stack_trace(levels=10).result(5)
    assert page.total == 31 and len(page.frames) == 10 and page.start == 0
    top = page.frames[0]
    assert top.line == 2 and top.column == 0 and top.path == "fake.py"
    page2 = m.stack_trace(start=30, levels=10).result(5)
    assert [f.name for f in page2.frames] == ["frame30"] and page2.start == 30

    scopes = m.scopes(top.id).result(5)
    assert scopes[0].name == "Locals" and scopes[0].presentation_hint == "locals"
    variables = m.variables(scopes[0].variables_reference).result(5)
    by_name = {v.name: v for v in variables}
    assert by_name["text"].value == "'zażółć gęślą jaźń'"
    assert by_name["text"].attributes == ("rawString",)
    big = by_name["big"]
    assert big.expandable and big.indexed_variables == 250 and big.evaluate_name == "big"
    chunk = m.variables(big.variables_reference, start=100, count=50, filter="indexed").result(5)
    assert [v.name for v in chunk][:2] == ["[100]", "[101]"] and len(chunk) == 50

    r = m.evaluate("a + 41", top.id, "watch").result(5)
    assert (r.result, r.type) == ("42", "int")
    with pytest.raises(DapError) as ei:
        m.evaluate("nope", top.id).result(5)
    assert ei.value.message == "NameError: name 'nope' is not defined"
    assert ei.value.short == "evaluate failed"
    changed = m.set_variable(scopes[0].variables_reference, "a", "5").result(5)
    assert changed.value == "5"
    assert m.evaluate("a", top.id).result(5).result == "5"
    assert m.exception_info().result(5).type_name == "ValueError"

    m.next().result(5)
    s2 = recorder.wait(StoppedEvent)
    assert s2.reason == "step"
    assert m.stack_trace(levels=1).result(5).frames[0].line == 3
    m.step_in().result(5)
    recorder.wait(StoppedEvent)
    assert m.stack_trace(levels=0).result(5).total == 32
    m.step_out().result(5)
    recorder.wait(StoppedEvent)
    m.pause().result(5)
    assert recorder.wait(StoppedEvent).reason == "pause"

    m.continue_().result(5)
    recorder.wait(ContinuedEvent)
    assert recorder.wait(ExitedEvent).exit_code == 7
    end = recorder.wait(SessionStateEvent, lambda e: e.state == "terminated")
    assert end.exit_code == 7 and not end.error
    states = _states(recorder, sid)
    # "running" appears only if the launch response and the stop arrive in separate reads
    assert states[0] == "initializing" and "stopped" in states[1:3]
    assert states[-2:] == ["exited", "terminated"]
    assert m.active_session() is None
    with pytest.raises(NoSession):
        m.threads().result(5)


def test_breakpoints_moved_unverified_disabled_and_logpoint(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    store = BreakpointStore()
    moved = store.add(_prog(tmp_path), 2)  # DAP 3 → bound to 6
    bad = store.add(_prog(tmp_path), 9)  # DAP 10 → unverified
    off = store.add(_prog(tmp_path), 11, enabled=False)
    store.add(_prog(tmp_path), 0, log_message="value is {a}")  # DAP 1: logpoint
    m.set_all_breakpoints(store.snapshot())
    m.start(fake_config(move={"3": 6}, unverified=[10])).result(15)
    ev = recorder.wait(BreakpointStatusEvent)
    changed = store.apply_status(ev.statuses)
    assert {b.id for b in changed} >= {moved.id, bad.id}
    got = store.get(moved.id)
    assert got is not None and got.verified and got.actual_line == 5 and got.display_line == 5
    got_bad = store.get(bad.id)
    assert got_bad is not None and not got_bad.verified
    assert got_bad.message == "no code on this line"
    got_off = store.get(off.id)
    assert got_off is not None and got_off.message == "disabled"
    log_sb = next(
        x for x in read_log(tmp_path / "fake.jsonl") if x.get("command") == "setBreakpoints"
    )
    assert [b["line"] for b in log_sb["arguments"]["breakpoints"]] == [1, 3, 10]
    assert log_sb["arguments"]["breakpoints"][0]["logMessage"] == "value is {a}"
    out = recorder.wait(OutputEvent, lambda e: e.category == "console")
    assert out.output == "value is {a}\n"
    assert recorder.wait(StoppedEvent).hit_breakpoint_ids == (moved.id,)


def test_breakpoints_changed_while_running(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    store = BreakpointStore()
    store.add(_prog(tmp_path), 1)
    m.set_all_breakpoints(store.snapshot())
    m.start(fake_config()).result(15)
    recorder.wait(StoppedEvent)
    later = store.add(_prog(tmp_path), 7)
    m.set_breakpoints(_prog(tmp_path), store.for_path(_prog(tmp_path)))
    st = recorder.wait(BreakpointStatusEvent, lambda e: any(s.id == later.id for s in e.statuses))
    assert all(s.verified for s in st.statuses)
    m.continue_().result(5)
    assert recorder.wait(StoppedEvent).hit_breakpoint_ids == (later.id,)
    # clear the file: the next continue runs to the end
    m.set_breakpoints(_prog(tmp_path), [])
    wait_until(lambda: commands(tmp_path / "fake.jsonl").count("setBreakpoints") == 3)
    m.continue_().result(5)
    recorder.wait(SessionStateEvent, lambda e: e.state == "terminated")


def test_exception_filter_choices_and_stop_on_entry(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager(settings=DebugSettings(stop_on_entry=True, adapter_timeout_s=10))
    m.set_exception_filters({"raised": True, "uncaught": False})
    sid = m.start(fake_config(stop_on_entry=True)).result(15)
    assert recorder.wait(StoppedEvent).reason == "entry"
    exc = next(
        x
        for x in read_log(tmp_path / "fake.jsonl")
        if x.get("command") == "setExceptionBreakpoints"
    )
    assert exc["arguments"] == {"filters": ["raised"]}
    launch = next(x for x in read_log(tmp_path / "fake.jsonl") if x.get("command") == "launch")
    assert launch["arguments"]["stopOnEntry"] is True
    # a stop that arrives around the launch response must not be overwritten by "running"
    wait_until(lambda: (s := m.active_session()) is not None and s.state == "stopped")
    assert _states(recorder, sid)[-1] == "stopped"
    m.set_exception_filters({"uncaught": True})
    wait_until(lambda: commands(tmp_path / "fake.jsonl").count("setExceptionBreakpoints") == 2)
    last = [
        x
        for x in read_log(tmp_path / "fake.jsonl")
        if x.get("command") == "setExceptionBreakpoints"
    ][-1]
    assert last["arguments"] == {"filters": ["uncaught"]}


def test_terminate_and_single_session_limit(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    store = BreakpointStore()
    store.add(_prog(tmp_path), 3)
    m.set_all_breakpoints(store.snapshot())
    sid = m.start(fake_config()).result(15)
    recorder.wait(StoppedEvent)
    with pytest.raises(SessionActive):
        m.start(fake_config("second")).result(15)
    info = m.active_session()
    assert info is not None and info.adapter_pid
    m.terminate().result(15)
    end = recorder.wait(SessionStateEvent, lambda e: e.state == "terminated")
    assert end.session_id == sid and not end.error
    assert "terminate" in commands(tmp_path / "fake.jsonl")
    assert "disconnect" in commands(tmp_path / "fake.jsonl")
    assert m.sessions() == []
    m.terminate().result(5)  # no session: no-op


def test_restart_starts_a_new_session(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    store = BreakpointStore()
    store.add(_prog(tmp_path), 3)
    m.set_all_breakpoints(store.snapshot())
    sid = m.start(fake_config()).result(15)
    recorder.wait(StoppedEvent)
    new = m.restart().result(20)
    assert new != sid
    recorder.wait(SessionStateEvent, lambda e: e.session_id == sid and e.state == "terminated")
    assert recorder.wait(StoppedEvent, lambda e: e.session_id == new).reason == "breakpoint"
    assert [s.id for s in m.sessions()] == [new]


def test_adapter_crash_ends_the_session(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    store = BreakpointStore()
    store.add(_prog(tmp_path), 3)
    m.set_all_breakpoints(store.snapshot())
    m.start(fake_config(crash_on="scopes")).result(15)
    recorder.wait(StoppedEvent)
    with pytest.raises(AdapterNotRunning):
        m.scopes(1).result(10)
    end = recorder.wait(SessionStateEvent, lambda e: e.state == "terminated")
    assert end.error and "code 5" in end.message and "crash" in end.message


def test_launch_error_is_formatted_and_ends_the_session(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder
) -> None:
    m = make_manager()
    with pytest.raises(DapError) as ei:
        m.start(fake_config(launch_error=True)).result(15)
    assert ei.value.message == "File x.py not found" and ei.value.show_user
    end = recorder.wait(SessionStateEvent, lambda e: e.state == "terminated")
    assert end.error and "File x.py not found" in end.message
    assert m.sessions() == []


def test_missing_initialized_times_out(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder
) -> None:
    m = make_manager(settings=DebugSettings(adapter_timeout_s=0.5))
    t0 = time.perf_counter()
    with pytest.raises(TimeoutError):
        m.start(fake_config(no_initialized=True)).result(15)
    assert time.perf_counter() - t0 < 5
    end = recorder.wait(SessionStateEvent, lambda e: e.state == "terminated")
    assert "initialized" in end.message


def test_launch_answered_before_initialized_is_fine(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder
) -> None:
    m = make_manager()
    m.start(fake_config(launch_first=True, lines=3)).result(15)
    assert recorder.wait(ExitedEvent).exit_code == 0


def test_reverse_request_gets_an_error_response(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    m.start(fake_config(reverse_request=True, lines=3)).result(15)
    recorder.wait(SessionStateEvent, lambda e: e.state == "terminated")
    resp = next(x for x in read_log(tmp_path / "fake.jsonl") if x.get("type") == "response")
    assert resp["command"] == "runInTerminal" and resp["success"] is False
    assert "not supported" in resp["message"]


def test_cancelling_a_request_sends_cancel(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    store = BreakpointStore()
    store.add(_prog(tmp_path), 3)
    m.set_all_breakpoints(store.snapshot())
    m.start(fake_config(slow={"evaluate": 5})).result(15)
    recorder.wait(StoppedEvent)
    fut = m.evaluate("a", 1)
    wait_until(lambda: "evaluate" in commands(tmp_path / "fake.jsonl"))
    fut.cancel()
    with pytest.raises(concurrent.futures.CancelledError):
        fut.result(5)
    wait_until(lambda: "cancel" in commands(tmp_path / "fake.jsonl"))
    cancel = next(x for x in read_log(tmp_path / "fake.jsonl") if x.get("command") == "cancel")
    evaluate = next(x for x in read_log(tmp_path / "fake.jsonl") if x.get("command") == "evaluate")
    assert cancel["arguments"] == {"requestId": evaluate["seq"]}
    # the session still works (the late "cancelled" response is dropped)
    assert m.threads().result(5)[0].id == 1


def test_request_timeout(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager(settings=DebugSettings(adapter_timeout_s=10, request_timeout_s=0.3))
    store = BreakpointStore()
    store.add(_prog(tmp_path), 3)
    m.set_all_breakpoints(store.snapshot())
    m.start(fake_config(slow={"scopes": 3})).result(15)
    recorder.wait(StoppedEvent)
    with pytest.raises(TimeoutError):
        m.scopes(1).result(5)


def test_attach_stop_disconnects_without_terminate(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    store = BreakpointStore()
    store.add(_prog(tmp_path), 3)
    m.set_all_breakpoints(store.snapshot())
    m.start(fake_config(request="attach")).result(15)
    recorder.wait(StoppedEvent)
    m.terminate().result(15)
    recorder.wait(SessionStateEvent, lambda e: e.state == "terminated")
    cmds = commands(tmp_path / "fake.jsonl")
    assert cmds[1] == "attach" and "terminate" not in cmds
    disconnect = next(
        x for x in read_log(tmp_path / "fake.jsonl") if x.get("command") == "disconnect"
    )
    assert disconnect["arguments"]["terminateDebuggee"] is False


def test_unknown_type_and_missing_input(make_manager: MakeManager) -> None:
    m = make_manager()
    with pytest.raises(LaunchError, match="no debug adapter"):
        m.start(LaunchConfig("x", type="cobol", program="a")).result(5)
    with pytest.raises(LaunchError, match="input 'module'"):
        m.start(LaunchConfig("m", module="${input:module}")).result(5)


def test_shutdown_ends_live_sessions(
    runtime: object, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    from untitled3000.core.async_bridge import AsyncRuntime

    assert isinstance(runtime, AsyncRuntime)
    m = DebugManager(runtime, recorder, settings=DebugSettings(adapter_timeout_s=10))
    store = BreakpointStore()
    store.add(_prog(tmp_path), 3)
    m.set_all_breakpoints(store.snapshot())
    m.start(fake_config()).result(15)
    recorder.wait(StoppedEvent)
    pid = m.active_session()
    assert pid is not None
    m.shutdown().result(15)
    recorder.wait(SessionStateEvent, lambda e: e.state == "terminated")
    with pytest.raises(RuntimeError):
        m.start(fake_config("again")).result(5)


# == "build" before the session ===============================================================
def _py(code: str) -> tuple[str, ...]:
    return (sys.executable, "-c", code)


def test_build_runs_first_and_streams_its_output(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    marker = tmp_path / "built.txt"
    code = (
        "import os, pathlib, sys; print('compiling żółć'); print('warn', file=sys.stderr); "
        f"pathlib.Path({str(marker)!r}).write_text(os.environ['BUILD_MODE'] + os.getcwd())"
    )
    cfg = dataclasses.replace(
        fake_config(),
        build=_py(code),
        cwd=str(tmp_path),
        # the child's pipe encoding is the Windows locale (cp1252) unless asked for UTF-8
        env={"BUILD_MODE": "debug", "PYTHONIOENCODING": "utf-8"},
    )
    sid = m.start(cfg).result(30)
    out = [e for e in recorder.of(OutputEvent) if e.session_id == sid]
    text = {c: "".join(e.output for e in out if e.category == c) for c in ("console", "stdout")}
    assert text["console"].startswith("> ") and "Build finished" in text["console"]
    assert "compiling żółć\n" in text["stdout"]
    assert "warn\n" in "".join(e.output for e in out if e.category == "stderr")
    assert marker.read_text(encoding="utf-8") == "debug" + str(tmp_path)
    assert commands(tmp_path / "fake.jsonl")[0] == "initialize"  # the adapter after the build


def test_shell_build_command(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    echo = "echo built-by-shell"
    sid = m.start(dataclasses.replace(fake_config(), build=echo, cwd=str(tmp_path))).result(30)
    out = "".join(e.output for e in recorder.of(OutputEvent) if e.session_id == sid)
    assert "built-by-shell" in out


def test_failed_build_does_not_start_the_adapter(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    cfg = dataclasses.replace(fake_config(), build=_py("import sys; sys.exit(2)"))
    with pytest.raises(LaunchError, match=r"build failed \(exit code 2\)"):
        m.start(cfg).result(30)
    assert not (tmp_path / "fake.jsonl").exists()
    assert m.sessions() == []
    missing = dataclasses.replace(fake_config(), build=("definitely-not-a-program-xyz",))
    with pytest.raises(LaunchError, match="cannot run the build command"):
        m.start(missing).result(30)


def test_stop_while_building_kills_the_build(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    m = make_manager()
    started = tmp_path / "started.txt"
    code = f"import pathlib, time; pathlib.Path({str(started)!r}).write_text('x'); time.sleep(60)"
    fut = m.start(dataclasses.replace(fake_config(), build=_py(code)))
    wait_until(started.exists, 20)
    t0 = time.perf_counter()
    m.terminate().result(10)
    with pytest.raises(LaunchError, match="build was stopped"):
        fut.result(20)
    assert time.perf_counter() - t0 < 10
    assert not (tmp_path / "fake.jsonl").exists()


def test_no_debug_sends_no_breakpoints(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    """Run Without Debugging: adapters that ignore "noDebug" (lldb-dap 21) must not stop."""
    m = make_manager()
    store = BreakpointStore()
    store.add(_prog(tmp_path), 3)
    m.set_all_breakpoints(store.snapshot())
    m.set_function_breakpoints([FunctionBreakpoint("main")])
    m.set_exception_filters({"raised": True})
    cfg = fake_config()
    cfg = dataclasses.replace(cfg, extra={**cfg.extra, "noDebug": True})
    sid = m.start(cfg).result(15)
    m.set_breakpoints(_prog(tmp_path), store.snapshot()[_prog(tmp_path)])
    time.sleep(0.2)
    cmds = commands(tmp_path / "fake.jsonl")
    assert cmds[:3] == ["initialize", "launch", "configurationDone"]
    assert not {"setBreakpoints", "setFunctionBreakpoints", "setExceptionBreakpoints"} & set(cmds)
    m.terminate(sid).result(15)


# == stopping while the session starts (review D-12) ==========================================
def test_stop_while_the_adapter_spawns_kills_it(
    make_manager: MakeManager,
    fake_config: FakeConfig,
    recorder: Recorder,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop while the adapter process is being created: the new adapter is killed at once
    and never launches the program (it used to run on without an owner)."""
    import asyncio
    import threading

    from untitled3000.services import process

    real_spawn = process.spawn
    entered, release = threading.Event(), threading.Event()
    spawned: list[process.Process] = []

    async def slow_spawn(*args: object, **kwargs: object) -> process.Process:
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        proc = await real_spawn(*args, **kwargs)  # pyright: ignore[reportArgumentType]
        spawned.append(proc)
        return proc

    monkeypatch.setattr(process, "spawn", slow_spawn)
    m = make_manager()
    fut = m.start(fake_config())
    assert entered.wait(15)
    m.terminate().result(10)
    recorder.wait(SessionStateEvent, lambda e: e.state == "terminated")
    release.set()
    with pytest.raises(AdapterNotRunning):
        fut.result(15)
    assert spawned and spawned[0].returncode is not None  # killed, not left running
    assert "launch" not in commands(tmp_path / "fake.jsonl")
    assert m.sessions() == []


def test_closing_the_window_during_the_build_starts_nothing(
    make_manager: MakeManager, fake_config: FakeConfig, recorder: Recorder, tmp_path: Path
) -> None:
    """Window closed during a long "build": the build stops and no adapter starts after it
    (it used to start the adapter and the program without a UI)."""
    m = make_manager()
    started = tmp_path / "started.txt"
    code = f"import pathlib, time; pathlib.Path({str(started)!r}).write_text('x'); time.sleep(60)"
    fut = m.start(dataclasses.replace(fake_config(), build=_py(code)))
    wait_until(started.exists, 20)
    t0 = time.perf_counter()
    m.shutdown().result(10)
    with pytest.raises(LaunchError):
        fut.result(20)
    assert time.perf_counter() - t0 < 10
    assert not (tmp_path / "fake.jsonl").exists()
    assert m.sessions() == []


def test_stop_while_the_adapter_is_prepared_starts_nothing(
    make_manager: MakeManager,
    fake_config: FakeConfig,
    recorder: Recorder,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop during ``adapter.prepare`` (a pack's start hook, seconds): the prepared launch is
    discarded, no adapter starts, and the type counts as running until the start ends."""
    import threading

    from untitled3000.services.dap import manager as manager_module

    cfg = fake_config()
    real = manager_module.get_adapter(cfg.type)
    assert real is not None
    entered, release = threading.Event(), threading.Event()

    class Slow:
        adapter_id = real.adapter_id

        def prepare(self, *args: object) -> object:
            entered.set()
            release.wait(15)
            return real.prepare(*args)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(manager_module, "get_adapter", lambda _t: Slow())
    m = make_manager()
    fut = m.start(cfg)
    assert entered.wait(15)
    assert cfg.type in m.types_running()  # a start in progress is "running"
    m.terminate(12345).result(10)  # a late stop of a session that ended: not this start
    assert not any(stop.is_set() for stop in m._start_stops)
    m.terminate().result(10)
    release.set()
    with pytest.raises(LaunchError, match="start was stopped"):
        fut.result(15)
    assert not (tmp_path / "fake.jsonl").exists()
    assert m.sessions() == [] and m.types_running() == frozenset()
