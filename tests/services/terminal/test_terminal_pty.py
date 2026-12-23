"""The terminal's PTY service with real short-lived processes (ConPTY on Windows, openpty
elsewhere): output, exit codes, resize, writing, killing a whole process tree."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from untitled3000.core.terminal_profiles import terminal_env
from untitled3000.services.terminal.pty import env_block, windows_command
from untitled3000.services.terminal.session import TerminalProcess

PY = sys.executable
WIN = sys.platform == "win32"


class Runner:
    """A TerminalProcess with a thread-safe ``post`` pumped by the test."""

    def __init__(self, argv: list[str], *, cols: int = 80, rows: int = 24, cwd: str | None = None):
        self.q: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self.out: list[str] = []
        self.exit: list[tuple[int | None, str | None]] = []
        self.started: list[int | None] = []
        self.proc = TerminalProcess(
            argv,
            env=terminal_env(os.environ),
            cwd=cwd,
            post=self.q.put,
            cols=cols,
            rows=rows,
            on_started=self.started.append,
            on_output=self.out.append,
            on_exit=lambda c, e: self.exit.append((c, e)),
        )
        self.proc.start()

    def pump(self, until: Callable[[], bool], timeout: float = 15.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if until():
                return True
            with contextlib.suppress(queue.Empty):
                self.q.get(timeout=0.02)()
        return until()

    @property
    def text(self) -> str:
        return "".join(self.out)

    def wait_exit(self, timeout: float = 15.0) -> tuple[int | None, str | None]:
        assert self.pump(lambda: bool(self.exit), timeout), self.text
        return self.exit[0]


def _script(tmp: Path, body: str) -> str:
    p = tmp / "child.py"
    p.write_text(textwrap.dedent(body), encoding="utf-8")
    return str(p)


def test_output_and_exit_code(tmp_path: Path) -> None:
    r = Runner([PY, "-c", "print('hello from the pty'); raise SystemExit(3)"])
    assert r.wait_exit() == (3, None)
    assert "hello from the pty" in r.text
    assert r.started and r.started[0] == r.proc.pid
    assert r.proc.state == "exited" and r.proc.exit_code == 3
    assert "hello from the pty" in r.proc.transcript


@pytest.mark.skipif(not WIN, reason="cmd.exe")
def test_cmd_echo() -> None:
    r = Runner(["cmd.exe", "/c", "echo", "echo from cmd"])
    assert r.wait_exit()[0] == 0
    assert "echo from cmd" in r.text


def test_missing_program_reports_an_error() -> None:
    r = Runner(["no-such-program-u3k"])
    code, err = r.wait_exit()
    assert code is None and err and "not found" in err
    assert r.proc.state == "exited"


def test_cwd_and_unicode_round_trip(tmp_path: Path) -> None:
    folder = tmp_path / "zażółć"
    folder.mkdir()
    r = Runner([PY, "-c", "import os; print('cwd=' + os.getcwd() + ' ąę€')"], cwd=str(folder))
    assert r.wait_exit()[0] == 0
    flat = r.text.replace("\r", "").replace("\n", "")
    assert "zażółć" in flat and "ąę€" in flat


def test_write_and_resize(tmp_path: Path) -> None:
    child = _script(
        tmp_path,
        """
        import os, sys
        def size():
            s = os.get_terminal_size(sys.__stdout__.fileno())
            print(f"size={s.columns}x{s.lines}", flush=True)
        size()
        for line in sys.stdin:
            if line.strip() == "quit":
                break
            print("got:" + line.strip(), flush=True)
            size()
        """,
    )
    r = Runner([PY, child], cols=90, rows=30)
    assert r.pump(lambda: "size=90x30" in r.text), r.text
    r.proc.write("ping\r")
    assert r.pump(lambda: "got:ping" in r.text), r.text
    r.proc.resize(120, 40)
    r.proc.write("again\r")
    assert r.pump(lambda: "size=120x40" in r.text), r.text
    r.proc.write("quit\r")
    assert r.wait_exit()[0] == 0


def test_kill_ends_the_whole_tree(tmp_path: Path) -> None:
    beat = tmp_path / "beat.txt"
    grandchild = _script(
        tmp_path,
        f"""
        import time
        while True:
            with open({str(beat)!r}, "a") as f:
                f.write(".")
            time.sleep(0.05)
        """,
    )
    r = Runner(
        [
            PY,
            "-c",
            "import subprocess, sys, time; "
            f"p = subprocess.Popen([sys.executable, {grandchild!r}]); "
            "print('child', p.pid, flush=True); time.sleep(60)",
        ]
    )
    assert r.pump(lambda: beat.exists() and beat.stat().st_size > 3), r.text
    r.proc.kill()
    _code, err = r.wait_exit()
    assert err is None
    time.sleep(0.3)
    size = beat.stat().st_size
    time.sleep(0.5)
    assert beat.stat().st_size == size, "the grandchild is still running"


def test_backpressure_delivers_everything() -> None:
    n = 20000
    r = Runner([PY, "-c", f"import sys\nfor i in range({n}): print(f'line {{i}}')"])
    assert r.wait_exit(timeout=60)[0] == 0
    assert f"line {n - 1}" in r.text
    assert r.proc.output_chars == len(r.text)


def test_hold_stops_delivery_until_resumed() -> None:
    """While the view is behind (hold), nothing is delivered; resuming delivers it all."""
    n = 3000
    r = Runner(
        [
            PY,
            "-c",
            f"import time\nfor i in range({n}): print(f'line {{i}}', flush=True)\ntime.sleep(4)",
        ]
    )
    r.proc.hold(True)
    r.pump(lambda: False, timeout=1.5)  # the output arrives; the process is still running
    assert r.out == [] and not r.exit
    r.proc.hold(False)
    assert r.pump(lambda: "line 2999" in r.text)
    assert r.wait_exit(timeout=60)[0] == 0
    assert f"line {n - 1}" in r.text
    assert r.proc.output_chars == len(r.text)


def test_transcript_is_bounded() -> None:
    q: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
    p = TerminalProcess(["x"], env={}, cwd=None, post=q.put, transcript_chars=10)
    for chunk in ("abcdef", "ghijkl", "mnopqrstuvwxyz"):
        p._pending.append(chunk)
        p._deliver()
    assert p.transcript == "qrstuvwxyz"
    assert p.output_chars == 26


def test_windows_command_line() -> None:
    env = {"COMSPEC": r"C:\Windows\System32\cmd.exe"}
    assert windows_command(r"C:\x\pwsh.exe", ["-NoLogo"], env) == (r"C:\x\pwsh.exe", " -NoLogo")
    assert windows_command(r"C:\x\pwsh.exe", [], env) == (r"C:\x\pwsh.exe", "")
    app, args = windows_command(r"C:\Program Files\n\claude.cmd", ["a b"], env)
    assert app == r"C:\Windows\System32\cmd.exe"
    assert args == ' /d /v:off /s /c "C:\\Program^ Files\\n\\claude.cmd "a b""'
    _app, args = windows_command(r"C:\n\claude.cmd", ["x&calc.exe", "%PATH%"], env)
    assert args == ' /d /v:off /s /c "C:\\n\\claude.cmd "x&calc.exe" ""^%"PATH"^%"""'
    with pytest.raises(ValueError):
        windows_command(r"C:\n\claude.cmd", ["two\nlines"], env)
    _app, args = windows_command(r"C:\100% (x)\claude.cmd", [], env)
    assert args == ' /d /v:off /s /c "C:\\100^%^ ^(x^)\\claude.cmd"'
    with pytest.raises(ValueError, match="folder name contains"):
        windows_command(r"C:\no such\a&b\claude.cmd", [], env)
    assert env_block({"A": "1", "B": "x y"}) == "A=1\0B=x y\0"


#: Arguments a batch file (an npm shim such as claude.cmd) must get unchanged.
BATCH_ARGS = [
    "x&echo.INJECTED",
    "x&echo INJECTED",
    "a|echo INJECTED",
    "%PATH%",
    "%1 %~dp0",
    "!PATH!",
    'say "hi" & echo INJECTED',
    "^caret^ ^&",
    "with space",
    "tail\\",
    "",
    "zażółć ☃",
]


def _echo_batch(tmp: Path) -> Path:
    """A batch file in a folder with a space and an ampersand (its short name has none) that
    prints its ``%*`` arguments as ASCII JSON through Python."""
    d = tmp / "npm tools & co"
    d.mkdir()
    script = d / "echo_args.py"
    script.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    batch = d / "echo_args.cmd"
    batch.write_text(f'@"{PY}" "%~dp0echo_args.py" %*\r\n', encoding="ascii")
    return batch


@pytest.mark.skipif(not WIN, reason="cmd.exe")
def test_batch_file_arguments_reach_the_program_unchanged(tmp_path: Path) -> None:
    batch = _echo_batch(tmp_path)
    app, args = windows_command(str(batch), BATCH_ARGS, os.environ)
    proc = subprocess.run(f'"{app}"{args}', executable=app, capture_output=True, timeout=30)
    out = proc.stdout.decode("utf-8", "replace")
    lines = out.strip().splitlines()
    assert len(lines) == 1, (out, proc.stderr)  # nothing else ran
    assert json.loads(lines[0]) == BATCH_ARGS


@pytest.mark.skipif(not WIN, reason="cmd.exe")
def test_hook_settings_json_reaches_an_npm_shim_unchanged(tmp_path: Path) -> None:
    """The inline ``--settings`` of the Claude Code hooks (quotes, braces, ``$``) through a
    ``claude.cmd`` npm shim."""
    from untitled3000.core.claude_hooks import hook_argv

    batch = _echo_batch(tmp_path)
    args = hook_argv(["--model", "opus"], "127.0.0.1", 4712, "t3")
    assert "/prompt/t3" in args[-1]
    app, cmdline = windows_command(str(batch), args, os.environ)
    proc = subprocess.run(f'"{app}"{cmdline}', executable=app, capture_output=True, timeout=30)
    lines = proc.stdout.decode("utf-8", "replace").strip().splitlines()
    assert len(lines) == 1, (lines, proc.stderr)
    assert json.loads(lines[0]) == args


@pytest.mark.skipif(not WIN, reason="ConPTY + cmd.exe")
def test_batch_file_arguments_through_the_pty(tmp_path: Path) -> None:
    batch = _echo_batch(tmp_path)
    r = Runner([str(batch), *BATCH_ARGS], cols=400)
    assert r.wait_exit()[0] == 0, r.text
    flat = r.text.replace("\r", "").replace("\n", "")
    want = json.dumps(BATCH_ARGS)
    assert want in flat, flat
    assert "INJECTED" not in [line.strip() for line in r.text.splitlines()]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc")
def test_session_members() -> None:
    from untitled3000.platform.posixpty import session_members

    assert os.getpid() in session_members(os.getsid(0))  # pyright: ignore[reportAttributeAccessIssue]


@pytest.mark.skipif(not WIN, reason="cmd.exe")
def test_a_terminal_batch_file_in_a_folder_with_percent_and_parentheses(tmp_path: Path) -> None:
    (tmp_path / "100% (x) p%PATH%z").mkdir()
    batch = _echo_batch(tmp_path / "100% (x) p%PATH%z")
    app, args = windows_command(str(batch), ["a&b", "50%"], os.environ)
    proc = subprocess.run(f'"{app}"{args}', executable=app, capture_output=True, timeout=30)
    lines = proc.stdout.decode("utf-8", "replace").strip().splitlines()
    assert len(lines) == 1, (lines, proc.stderr)
    assert json.loads(lines[0]) == ["a&b", "50%"]
