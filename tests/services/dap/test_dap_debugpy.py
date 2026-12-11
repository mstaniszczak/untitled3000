"""End-to-end against the real debugpy adapter (skipped if debugpy is missing).

Each test starts one real debug session (debugpy start ≈ 1 s on Windows). Timings of the
first test are printed (``-s``): start → stopped at a breakpoint, step latency.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from dap_helpers import Recorder, wait_until

from untitled3000.core.breakpoints import BreakpointStore
from untitled3000.core.launch import LaunchConfig, LaunchVariables
from untitled3000.services.dap.config import DebugSettings
from untitled3000.services.dap.events import (
    BreakpointStatusEvent,
    ExitedEvent,
    OutputEvent,
    SessionStateEvent,
    StoppedEvent,
)
from untitled3000.services.dap.manager import DebugManager

pytestmark = [
    pytest.mark.dap_integration,
    pytest.mark.skipif(importlib.util.find_spec("debugpy") is None, reason="debugpy missing"),
]

type MakeManager = Callable[..., DebugManager]

TIMEOUT = 30.0
SETTINGS = DebugSettings(adapter_timeout_s=TIMEOUT, request_timeout_s=TIMEOUT)

GREET = """\
import sys


def greet(n):
    greeting = "Zażółć gęślą jaźń"
    total = n * 2
    return total


x = greet(21)
print("wynik", x)
sys.exit(3)
"""


def _write(tmp_path: Path, name: str, text: str) -> str:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def _start(m: DebugManager, tmp_path: Path, store: BreakpointStore, config: LaunchConfig) -> int:
    m.set_all_breakpoints(store.snapshot())
    return m.start(config, LaunchVariables(str(tmp_path), None)).result(TIMEOUT)


def _output(rec: Recorder, sid: int, category: str = "stdout") -> str:
    return "".join(
        e.output for e in rec.of(OutputEvent) if e.session_id == sid and e.category == category
    )


def test_breakpoint_inspect_step_continue_exit_code(
    make_manager: MakeManager, recorder: Recorder, tmp_path: Path
) -> None:
    prog = _write(tmp_path, "greet.py", GREET)
    m = make_manager(settings=SETTINGS)
    store = BreakpointStore()
    bp = store.add(prog, 5)  # total = n * 2
    m.set_exception_filters({"uncaught": False})  # sys.exit(3) must not stop
    t0 = time.perf_counter()
    sid = _start(m, tmp_path, store, LaunchConfig("greet", program=prog))
    t_started = time.perf_counter() - t0

    st = recorder.wait(BreakpointStatusEvent, timeout=TIMEOUT)
    assert st.statuses[0].id == bp.id and st.statuses[0].verified and st.statuses[0].line == 5
    stopped = recorder.wait(StoppedEvent, timeout=TIMEOUT)
    t_stopped = time.perf_counter() - t0
    assert stopped.reason == "breakpoint" and stopped.hit_breakpoint_ids == (bp.id,)

    page = m.stack_trace().result(TIMEOUT)
    top = page.frames[0]
    assert top.name == "greet" and top.line == 5
    assert top.path is not None and os.path.samefile(top.path, prog)
    assert page.frames[1].name == "<module>" and page.frames[1].line == 9
    scopes = m.scopes(top.id).result(TIMEOUT)
    local = next(s for s in scopes if s.presentation_hint == "locals" or s.name == "Locals")
    variables = {v.name: v for v in m.variables(local.variables_reference).result(TIMEOUT)}
    assert variables["n"].value == "21" and variables["n"].type == "int"
    assert variables["greeting"].value == "'Zażółć gęślą jaźń'"
    r = m.evaluate("greeting.upper() + '!'", top.id, "repl").result(TIMEOUT)
    assert r.result == "'ZAŻÓŁĆ GĘŚLĄ JAŹŃ!'" and r.type == "str"
    assert m.evaluate("n * 2", top.id, "watch").result(TIMEOUT).result == "42"

    t1 = time.perf_counter()
    m.next().result(TIMEOUT)
    assert recorder.wait(StoppedEvent, timeout=TIMEOUT).reason == "step"
    t_step = time.perf_counter() - t1
    assert m.stack_trace(levels=1).result(TIMEOUT).frames[0].line == 6

    m.continue_().result(TIMEOUT)
    assert recorder.wait(ExitedEvent, timeout=TIMEOUT).exit_code == 3
    end = recorder.wait(SessionStateEvent, lambda e: e.state == "terminated", timeout=TIMEOUT)
    t_end = time.perf_counter() - t0
    assert end.exit_code == 3 and not end.error
    assert "wynik 42" in _output(recorder, sid)
    print(
        f"\n[debugpy] handshake {t_started:.2f}s, stopped at breakpoint {t_stopped:.2f}s, "
        f"step {t_step * 1000:.0f} ms, terminated {t_end:.2f}s"
    )


LOOP = """\
total = 0
for i in range(6):
    total += i
    marker = i * 10
    other = i
print("suma", total)
"""


def _make_bare_venv(path: Path) -> None:
    """A venv without debugpy (no pip, no system site-packages): ``uv venv`` if available
    (fast), else ``python -m venv --without-pip``."""
    kwargs: dict[str, object] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    uv = shutil.which("uv")
    if uv:
        argv = [uv, "venv", "--quiet", "--python", sys.executable, str(path)]
    else:
        base = getattr(sys, "_base_executable", sys.executable)
        argv = [base, "-m", "venv", "--without-pip", str(path)]
    subprocess.run(argv, check=True, capture_output=True, timeout=120, **kwargs)  # type: ignore[call-overload]


def test_logpoint_condition_hit_count_in_the_project_venv_without_debugpy(
    make_manager: MakeManager, recorder: Recorder, tmp_path: Path
) -> None:
    prog = _write(tmp_path, "loop.py", LOOP)
    _make_bare_venv(tmp_path / ".venv")  # found as the project interpreter
    venv_python = tmp_path / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    check = subprocess.run([venv_python, "-c", "import debugpy"], capture_output=True, check=False)
    assert check.returncode != 0  # the debuggee's interpreter has no debugpy of its own
    m = make_manager(settings=SETTINGS)
    store = BreakpointStore()
    store.add(prog, 2, log_message="i={i} total={total}")
    cond = store.add(prog, 3, condition="i == 4")
    hit = store.add(prog, 4, hit_condition="2")
    sid = _start(m, tmp_path, store, LaunchConfig("loop", program=prog))

    first = recorder.wait(StoppedEvent, timeout=TIMEOUT)
    assert first.hit_breakpoint_ids == (hit.id,)
    frame = m.stack_trace(levels=1).result(TIMEOUT).frames[0]
    prefix = m.evaluate("__import__('sys').prefix", frame.id).result(TIMEOUT).result
    assert os.path.samefile(prefix.strip("'").replace("\\\\", "\\"), tmp_path / ".venv")
    assert m.evaluate("i", frame.id).result(TIMEOUT).result == "1"  # second hit
    m.continue_().result(TIMEOUT)
    second = recorder.wait(StoppedEvent, timeout=TIMEOUT)
    assert second.hit_breakpoint_ids == (cond.id,)
    frame = m.stack_trace(levels=1).result(TIMEOUT).frames[0]
    assert m.evaluate("i", frame.id).result(TIMEOUT).result == "4"
    m.continue_().result(TIMEOUT)
    recorder.wait(SessionStateEvent, lambda e: e.state == "terminated", timeout=TIMEOUT)
    # debugpy sends logpoint messages as "stdout" ("\r\n" on Windows), interleaved with the
    # program's own writes (one print is several writes: a message may land between them)
    logged = _output(recorder, sid, "console") + _output(recorder, sid)
    for i, total in enumerate((0, 0, 1, 3, 6, 10)):
        assert f"i={i} total={total}" in logged
    out = _output(recorder, sid)
    assert "suma" in out and "15" in out


RAISES = """\
def f():
    try:
        raise ValueError("zła wartość")
    except ValueError:
        pass


f()
print("po")
"""


def test_exception_breakpoint_on_raised(
    make_manager: MakeManager, recorder: Recorder, tmp_path: Path
) -> None:
    prog = _write(tmp_path, "raises.py", RAISES)
    m = make_manager(settings=SETTINGS)
    m.set_exception_filters({"raised": True})
    _start(m, tmp_path, BreakpointStore(), LaunchConfig("raises", program=prog))
    stopped = recorder.wait(StoppedEvent, timeout=TIMEOUT)
    assert stopped.reason == "exception"
    info = m.exception_info().result(TIMEOUT)
    assert "ValueError" in (info.exception_id + info.type_name)
    assert info.description == "zła wartość" or info.message == "zła wartość"
    assert m.stack_trace(levels=1).result(TIMEOUT).frames[0].line == 2
    m.continue_().result(TIMEOUT)
    assert recorder.wait(ExitedEvent, timeout=TIMEOUT).exit_code == 0


JSON_STEP = """\
import json

data = json.dumps({"a": 1})
print(data)
"""


@pytest.mark.parametrize("just_my_code", [True, False])
def test_just_my_code_controls_stepping_into_libraries(
    make_manager: MakeManager, recorder: Recorder, tmp_path: Path, just_my_code: bool
) -> None:
    prog = _write(tmp_path, "jmc.py", JSON_STEP)
    m = make_manager(settings=DebugSettings(just_my_code=just_my_code, adapter_timeout_s=TIMEOUT))
    store = BreakpointStore()
    store.add(prog, 2)
    _start(m, tmp_path, store, LaunchConfig("jmc", program=prog))
    recorder.wait(StoppedEvent, timeout=TIMEOUT)
    m.step_in().result(TIMEOUT)
    recorder.wait(StoppedEvent, timeout=TIMEOUT)
    top = m.stack_trace(levels=1).result(TIMEOUT).frames[0]
    assert top.path is not None
    in_json = os.path.join("json", "__init__.py") in top.path
    assert in_json is (not just_my_code), top
    m.terminate().result(TIMEOUT)
    recorder.wait(SessionStateEvent, lambda e: e.state == "terminated", timeout=TIMEOUT)


SPIN = """\
import time

while True:
    time.sleep(0.05)
"""


def test_terminate_a_running_program(
    make_manager: MakeManager, recorder: Recorder, tmp_path: Path
) -> None:
    prog = _write(tmp_path, "spin.py", SPIN)
    m = make_manager(settings=SETTINGS)
    _start(m, tmp_path, BreakpointStore(), LaunchConfig("spin", program=prog))
    wait_until(lambda: (s := m.active_session()) is not None and s.debuggee_pid is not None, 20)
    info = m.active_session()
    assert info is not None and info.state == "running"
    pid = info.debuggee_pid
    m.pause().result(TIMEOUT)
    assert recorder.wait(StoppedEvent, timeout=TIMEOUT).reason == "pause"
    t0 = time.perf_counter()
    m.terminate().result(TIMEOUT)
    recorder.wait(SessionStateEvent, lambda e: e.state == "terminated", timeout=TIMEOUT)
    assert time.perf_counter() - t0 < 10
    assert pid is not None
    wait_until(lambda: not _alive(pid), 10)


def _alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


ATTACHED = """\
import time

for step in range(200):
    value = step * 3
    time.sleep(0.05)
print("koniec")
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_attach_to_debugpy_listen(
    make_manager: MakeManager, recorder: Recorder, tmp_path: Path
) -> None:
    prog = _write(tmp_path, "attached.py", ATTACHED)
    port = _free_port()
    kwargs: dict[str, object] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    debuggee = subprocess.Popen(
        [sys.executable, "-m", "debugpy", "--listen", f"127.0.0.1:{port}", prog],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **kwargs,  # type: ignore[arg-type]
    )
    try:
        m = make_manager(settings=SETTINGS)
        store = BreakpointStore()
        bp = store.add(prog, 3)
        config = LaunchConfig("attach", request="attach", host="127.0.0.1", port=port)
        _start(m, tmp_path, store, config)
        stopped = recorder.wait(StoppedEvent, timeout=TIMEOUT)
        assert stopped.hit_breakpoint_ids == (bp.id,)
        frame = m.stack_trace(levels=1).result(TIMEOUT).frames[0]
        assert frame.line == 3
        assert m.evaluate("step >= 0", frame.id).result(TIMEOUT).result == "True"
        m.terminate().result(TIMEOUT)  # attach: detach, the program keeps running
        recorder.wait(SessionStateEvent, lambda e: e.state == "terminated", timeout=TIMEOUT)
        assert debuggee.poll() is None
    finally:
        debuggee.kill()
        debuggee.wait(10)
