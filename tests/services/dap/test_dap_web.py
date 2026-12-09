"""End-to-end against real PHP + Xdebug and real Node.js through the editor's own bridges
(skipped when the runtime is missing)."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from dap_helpers import Recorder

from untitled3000.core.breakpoints import BreakpointStore
from untitled3000.core.launch import LaunchConfig, LaunchVariables
from untitled3000.services.dap.config import DebugSettings
from untitled3000.services.dap.events import (
    ExitedEvent,
    OutputEvent,
    SessionStateEvent,
    StoppedEvent,
    ThreadEvent,
)
from untitled3000.services.dap.manager import DebugManager

pytestmark = pytest.mark.dap_integration

type MakeManager = Callable[..., DebugManager]

TIMEOUT = 30.0
SETTINGS = DebugSettings(adapter_timeout_s=TIMEOUT, request_timeout_s=TIMEOUT)


def _has_xdebug() -> bool:
    php = shutil.which("php")
    if php is None:
        return False
    try:
        out = subprocess.run([php, "-m"], capture_output=True, text=True, timeout=20).stdout
    except OSError, subprocess.SubprocessError:
        return False
    return "xdebug" in out.lower()


needs_xdebug = pytest.mark.skipif(not _has_xdebug(), reason="php with Xdebug missing")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node missing")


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


def _locals(m: DebugManager, frame_id: int) -> dict[str, tuple[str, str | None]]:
    scopes = m.scopes(frame_id).result(TIMEOUT)
    local = next(s for s in scopes if s.presentation_hint == "locals")
    found = m.variables(local.variables_reference).result(TIMEOUT)
    return {v.name: (v.value, v.type) for v in found}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# == PHP =======================================================================================
PHP = """\
<?php
function greet(int $n): int {
    $greeting = "Zażółć gęślą jaźń";
    $total = $n * 2;
    return $total;
}
$items = ['x' => 1, 'list' => [1, 2, 3]];
$x = greet(21);
echo "wynik $x\\n";
exit(3);
"""


@needs_xdebug
def test_php_breakpoint_inspect_step_continue_exit_code(
    make_manager: MakeManager, recorder: Recorder, tmp_path: Path
) -> None:
    prog = _write(tmp_path, "greet.php", PHP)
    m = make_manager(settings=SETTINGS)
    store = BreakpointStore()
    bp = store.add(prog, 3)  # $total = $n * 2;
    m.set_exception_filters({"Error": False})
    sid = _start(m, tmp_path, store, LaunchConfig("greet", type="php", program=prog))

    stopped = recorder.wait(StoppedEvent, timeout=TIMEOUT)
    assert stopped.reason == "breakpoint" and bp.id is not None
    page = m.stack_trace().result(TIMEOUT)
    top, outer = page.frames[0], page.frames[1]
    assert (top.name, top.line) == ("greet", 3) and outer.line == 7
    assert top.path is not None and os.path.samefile(top.path, prog)
    variables = _locals(m, top.id)
    assert variables["$n"] == ("21", "int")
    assert variables["$greeting"] == ('"Zażółć gęślą jaźń"', "string")
    assert m.evaluate("strtoupper('a') . $n", top.id, "repl").result(TIMEOUT).result == '"A21"'
    # a variable of an outer frame is read there, and can be opened
    items = m.evaluate("$items", outer.id, "watch").result(TIMEOUT)
    assert items.result == "array(2)" and items.variables_reference
    children = {v.name: v.value for v in m.variables(items.variables_reference).result(TIMEOUT)}
    assert children == {"x": "1", "list": "array(3)"}
    with pytest.raises(Exception, match="error evaluating code"):
        m.evaluate("nosuch(", top.id, "repl").result(TIMEOUT)

    m.next().result(TIMEOUT)
    assert recorder.wait(StoppedEvent, timeout=TIMEOUT).reason == "step"
    assert m.stack_trace(levels=1).result(TIMEOUT).frames[0].line == 4
    m.continue_().result(TIMEOUT)
    assert recorder.wait(ExitedEvent, timeout=TIMEOUT).exit_code == 3
    end = recorder.wait(SessionStateEvent, lambda e: e.state == "terminated", timeout=TIMEOUT)
    assert end.exit_code == 3 and not end.error
    assert "wynik 42" in _output(recorder, sid)


PHP_THROW = """\
<?php
$total = 0;
for ($i = 0; $i < 4; $i++) {
    $total += $i;
}
echo "suma $total\\n";
throw new RuntimeException("boom");
"""


@needs_xdebug
def test_php_conditions_logpoints_and_exceptions(
    make_manager: MakeManager, recorder: Recorder, tmp_path: Path
) -> None:
    prog = _write(tmp_path, "loop.php", PHP_THROW)
    m = make_manager(settings=SETTINGS)
    store = BreakpointStore()
    store.add(prog, 3, condition="$i == 2")
    store.add(prog, 5, log_message="total is {$total}, twice {$total * 2}")
    m.set_exception_filters({"Error": False, "Exception": True})
    sid = _start(m, tmp_path, store, LaunchConfig("loop", type="php", program=prog))

    assert recorder.wait(StoppedEvent, timeout=TIMEOUT).reason == "breakpoint"
    top = m.stack_trace(levels=1).result(TIMEOUT).frames[0]
    assert _locals(m, top.id)["$i"] == ("2", "int")
    m.continue_().result(TIMEOUT)
    stopped = recorder.wait(StoppedEvent, timeout=TIMEOUT)
    assert stopped.reason == "exception"
    info = m.exception_info().result(TIMEOUT)
    assert info is not None and info.exception_id == "RuntimeException"
    assert info.description == "boom"
    assert "total is 6, twice 12" in _output(recorder, sid, "console")
    m.continue_().result(TIMEOUT)
    assert recorder.wait(ExitedEvent, timeout=TIMEOUT).exit_code == 255


@needs_xdebug
def test_php_listens_for_requests_with_mapped_paths(
    make_manager: MakeManager, recorder: Recorder, tmp_path: Path
) -> None:
    # the "server" sees the project under another path (a symlink plays the container)
    local = tmp_path / "local"
    local.mkdir()
    prog = _write(local, "greet.php", PHP)
    remote = tmp_path / "remote"
    try:
        remote.symlink_to(local, target_is_directory=True)
    except OSError:
        pytest.skip("cannot create a symlink")
    port = _free_port()
    m = make_manager(settings=SETTINGS)
    store = BreakpointStore()
    store.add(prog, 3)
    config = LaunchConfig(
        "listen", type="php", port=port, extra={"pathMappings": {str(remote): str(local)}}
    )
    sid = _start(m, tmp_path, store, config)
    assert f"127.0.0.1:{port}" in _output(recorder, sid, "console")

    env = {**os.environ, "XDEBUG_MODE": "debug", "XDEBUG_SESSION": "1"}
    php = subprocess.Popen(
        [
            "php",
            "-dxdebug.start_with_request=yes",
            "-dxdebug.client_host=127.0.0.1",
            f"-dxdebug.client_port={port}",
            str(remote / "greet.php"),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        started = recorder.wait(ThreadEvent, lambda e: e.reason == "started", timeout=TIMEOUT)
        assert recorder.wait(StoppedEvent, timeout=TIMEOUT).thread_id == started.thread_id
        top = m.stack_trace(started.thread_id, levels=1).result(TIMEOUT).frames[0]
        assert top.path is not None and Path(top.path) == Path(prog)  # mapped back
        m.continue_(started.thread_id).result(TIMEOUT)
        assert php.wait(TIMEOUT) == 3
        recorder.wait(ThreadEvent, lambda e: e.reason == "exited", timeout=TIMEOUT)
        assert m.active_session() is not None  # still listening: the next request is debugged too
    finally:
        php.kill()
        php.wait()
    m.terminate().result(TIMEOUT)
    recorder.wait(SessionStateEvent, lambda e: e.state == "terminated", timeout=TIMEOUT)


@needs_xdebug
def test_php_script_that_xdebug_never_joins_says_so(
    make_manager: MakeManager, recorder: Recorder, tmp_path: Path
) -> None:
    prog = _write(tmp_path, "plain.php", '<?php echo "ok\\n";')
    m = make_manager(settings=SETTINGS)
    config = LaunchConfig(
        "plain",
        type="php",
        program=prog,
        extra={"runtimeArgs": ["-n"]},  # -n: no php.ini
    )
    sid = _start(m, tmp_path, BreakpointStore(), config)
    assert recorder.wait(ExitedEvent, timeout=TIMEOUT).exit_code == 0
    recorder.wait(SessionStateEvent, lambda e: e.state == "terminated", timeout=TIMEOUT)
    assert "Xdebug did not connect" in _output(recorder, sid, "important")


# == Node.js ===================================================================================
JS = """\
function greet(n) {
  const greeting = "Zażółć gęślą jaźń";
  const total = n * 2;
  return total;
}
const items = { x: 1, list: [1, 2, 3] };
const x = greet(21);
console.log("wynik", x);
process.exitCode = 3;
"""


@needs_node
def test_node_breakpoint_inspect_step_continue_exit_code(
    make_manager: MakeManager, recorder: Recorder, tmp_path: Path
) -> None:
    prog = _write(tmp_path, "greet.js", JS)
    m = make_manager(settings=SETTINGS)
    store = BreakpointStore()
    bp = store.add(prog, 2)  # const total = n * 2;
    m.set_exception_filters({"uncaught": True})
    sid = _start(m, tmp_path, store, LaunchConfig("greet", type="node", program=prog))

    stopped = recorder.wait(StoppedEvent, timeout=TIMEOUT)
    assert stopped.reason == "breakpoint" and stopped.hit_breakpoint_ids == (bp.id,)
    page = m.stack_trace().result(TIMEOUT)
    top, outer = page.frames[0], page.frames[1]
    assert (top.name, top.line) == ("greet", 2) and outer.line == 6
    assert top.path is not None and os.path.samefile(top.path, prog)
    variables = _locals(m, top.id)
    assert variables["n"] == ("21", "number")
    assert variables["greeting"] == ('"Zażółć gęślą jaźń"', "string")
    r = m.evaluate("greeting.toUpperCase() + n", top.id, "repl").result(TIMEOUT)
    assert r.result == '"ZAŻÓŁĆ GĘŚLĄ JAŹŃ21"'
    items = m.evaluate("items", outer.id, "watch").result(TIMEOUT)
    assert items.result == "{x: 1, list: Array(3)}" and items.variables_reference
    children = {v.name: v.value for v in m.variables(items.variables_reference).result(TIMEOUT)}
    assert children["x"] == "1" and children["list"] == "Array(3) [1, 2, 3]"
    with pytest.raises(Exception, match="SyntaxError"):
        m.evaluate("nosuch(", top.id, "repl").result(TIMEOUT)
    # a hover must not run code with side effects
    with pytest.raises(Exception, match="side-effect"):
        m.evaluate("items.x = 5", outer.id, "hover").result(TIMEOUT)

    m.next().result(TIMEOUT)
    assert recorder.wait(StoppedEvent, timeout=TIMEOUT).reason == "step"
    assert m.stack_trace(levels=1).result(TIMEOUT).frames[0].line == 3
    m.continue_().result(TIMEOUT)
    assert recorder.wait(ExitedEvent, timeout=TIMEOUT).exit_code == 3
    end = recorder.wait(SessionStateEvent, lambda e: e.state == "terminated", timeout=TIMEOUT)
    assert end.exit_code == 3 and not end.error
    assert "wynik 42" in _output(recorder, sid)
    assert "Debugger listening" not in _output(recorder, sid, "stderr")


JS_THROW = """\
let total = 0;
for (let i = 0; i < 4; i++) {
  total += i;
}
console.log("suma", total);
try { throw new Error("handled"); } catch (e) {}
throw new TypeError("boom");
"""


@needs_node
def test_node_conditions_logpoints_and_exceptions(
    make_manager: MakeManager, recorder: Recorder, tmp_path: Path
) -> None:
    prog = _write(tmp_path, "loop.js", JS_THROW)
    m = make_manager(settings=SETTINGS)
    store = BreakpointStore()
    store.add(prog, 2, condition="i == 2")
    store.add(prog, 4, log_message="total is {total}, twice {total * 2}")
    m.set_exception_filters({"uncaught": True, "all": False})
    sid = _start(m, tmp_path, store, LaunchConfig("loop", type="node", program=prog))

    assert recorder.wait(StoppedEvent, timeout=TIMEOUT).reason == "breakpoint"
    top = m.stack_trace(levels=1).result(TIMEOUT).frames[0]
    assert m.evaluate("i", top.id, "watch").result(TIMEOUT).result == "2"
    m.continue_().result(TIMEOUT)
    stopped = recorder.wait(StoppedEvent, timeout=TIMEOUT)
    assert stopped.reason == "exception"  # the uncaught one: "handled" did not stop
    info = m.exception_info().result(TIMEOUT)
    assert info is not None and info.exception_id == "TypeError"
    assert info.description == "TypeError: boom"
    assert m.stack_trace(levels=1).result(TIMEOUT).frames[0].line == 6
    assert "total is 6, twice 12" in _output(recorder, sid)
    m.continue_().result(TIMEOUT)
    assert recorder.wait(ExitedEvent, timeout=TIMEOUT).exit_code == 1


JS_SERVER = """\
let ticks = 0;
function tick() {
  ticks += 1;
  if (ticks > 2000) process.exit(0);
}
setInterval(tick, 20);
"""


@needs_node
def test_node_attach_pause_and_detach(
    make_manager: MakeManager, recorder: Recorder, tmp_path: Path
) -> None:
    prog = _write(tmp_path, "server.js", JS_SERVER)
    port = _free_port()
    node = subprocess.Popen(
        ["node", f"--inspect=127.0.0.1:{port}", prog],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        assert node.stderr is not None
        assert b"Debugger listening" in node.stderr.readline()
        m = make_manager(settings=SETTINGS)
        store = BreakpointStore()
        store.add(prog, 2)
        config = LaunchConfig("attach", type="node", request="attach", host="127.0.0.1", port=port)
        _start(m, tmp_path, store, config)
        assert recorder.wait(StoppedEvent, timeout=TIMEOUT).reason == "breakpoint"
        top = m.stack_trace(levels=1).result(TIMEOUT).frames[0]
        assert (top.name, top.line) == ("tick", 2)
        m.set_all_breakpoints({})
        m.continue_().result(TIMEOUT)
        m.pause().result(TIMEOUT)
        assert recorder.wait(StoppedEvent, timeout=TIMEOUT).reason == "pause"
        m.terminate().result(TIMEOUT)
        recorder.wait(SessionStateEvent, lambda e: e.state == "terminated", timeout=TIMEOUT)
        assert node.poll() is None  # detached: the program runs on
    finally:
        node.kill()
        node.wait()
