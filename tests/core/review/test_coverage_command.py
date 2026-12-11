"""``core/review/coverage_command.py``: a Docker project's test command as a coverage command;
the launcher / killer programs (run for real on POSIX, where the container's Linux is)."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from untitled3000.core.review import coverage_command as cc

RUN = ("-m", "coverage", "run")


@pytest.mark.parametrize(
    ("command", "python", "args", "pytest"),
    [
        (["pytest"], "python", (*RUN, "-m", "pytest"), True),
        (["pytest", "-q", "tests"], "python", (*RUN, "-m", "pytest", "-q", "tests"), True),
        (["py.test"], "python", (*RUN, "-m", "pytest"), True),
        (
            ["/opt/venv/bin/pytest", "-x"],
            "/opt/venv/bin/python",
            (*RUN, "-m", "pytest", "-x"),
            True,
        ),
        ([".venv/bin/pytest"], ".venv/bin/python", (*RUN, "-m", "pytest"), True),
        (["/root/.local/bin/pytest"], "python", (*RUN, "-m", "pytest"), True),
        (["python", "-m", "pytest", "-q"], "python", (*RUN, "-m", "pytest", "-q"), True),
        (["python3", "-m", "pytest"], "python3", (*RUN, "-m", "pytest"), True),
        (["python3.12", "-m", "pytest"], "python3.12", (*RUN, "-m", "pytest"), True),
        (
            ["python", "manage.py", "test", "app"],
            "python",
            (*RUN, "manage.py", "test", "app"),
            False,
        ),
        (["python3", "run_tests.py"], "python3", (*RUN, "run_tests.py"), False),
        (["python", "-m", "unittest", "-v"], "python", (*RUN, "-m", "unittest", "-v"), False),
        (["/opt/venv/bin/python", "t.py"], "/opt/venv/bin/python", (*RUN, "t.py"), False),
    ],
)
def test_supported_commands(
    command: list[str], python: str, args: tuple[str, ...], pytest: bool
) -> None:
    got = cc.coverage_args(command)
    assert (got.python, got.args, got.pytest) == (python, args, pytest)


def test_extra_arguments_are_for_pytest_only() -> None:
    assert cc.coverage_args(["pytest", "-q"], ["-x"]).args[-2:] == ("-q", "-x")
    assert cc.coverage_args(["python", "-m", "pytest"], ["-x"]).args[-1] == "-x"
    assert cc.coverage_args(["python", "manage.py", "test"], ["-x"]).args[-1] == "test"


@pytest.mark.parametrize(
    "command",
    [
        [],
        ["make", "test"],
        ["tox"],
        ["uv", "run", "pytest"],
        ["poetry", "run", "pytest"],
        ["sh", "-c", "pytest"],
        ["pytest", "&&", "echo"],
        ["pytest", "|", "tee", "log"],
        ["pytest", ">", "out.txt"],
        ["DEBUG=1", "pytest"],
        ["python"],
        ["python", "-m"],
        ["python", "-c", "print(1)"],
        ["python", "-u", "t.py"],
        ["python", "-m", "coverage", "run", "x"],
        ["pythonista", "x"],
    ],
)
def test_other_commands_say_what_is_possible(command: list[str]) -> None:
    with pytest.raises(cc.UnsupportedCommand, match="Possible: pytest"):
        cc.coverage_args(command)


def test_programs_are_one_line_without_quotes_in_the_way() -> None:
    for text in (cc.LAUNCHER, cc.KILLER):
        assert "\n" not in text and text.isascii()
        compile(text, "<test>", "exec")  # the outer program is valid Python
    assert cc.launch_args("python", "/tmp/x.pid", ["-m", "x"])[-3:] == ["python", "-m", "x"]


posix = pytest.mark.skipif(sys.platform == "win32", reason="process groups: POSIX only")


@posix
def test_launcher_runs_the_command_and_passes_its_exit_code(tmp_path: Path) -> None:
    pid = tmp_path / "run.pid"
    args = cc.launch_args(sys.executable, str(pid), ["-c", "import sys; sys.exit(3)"])
    assert subprocess.run(args, timeout=30).returncode == 3
    assert not pid.exists()  # removed when the command ends


@posix
def test_killer_ends_the_whole_group_and_nothing_else(tmp_path: Path) -> None:
    pid, beat = tmp_path / "run.pid", tmp_path / "beat.txt"
    grandchild = (
        f"import time\nwhile True:\n    open({str(beat)!r}, 'a').write('x')\n    time.sleep(0.05)\n"
    )
    child = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}])\n"
        "time.sleep(60)\n"
    )
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    proc = subprocess.Popen(cc.launch_args(sys.executable, str(pid), ["-c", child]))
    try:
        end = time.monotonic() + 30
        while not (pid.exists() and beat.exists()) and time.monotonic() < end:
            time.sleep(0.05)
        assert pid.exists() and beat.exists()
        subprocess.run(cc.kill_args(sys.executable, str(pid)), check=True, timeout=30)
        assert proc.wait(timeout=30) != 0
        assert not pid.exists()  # nothing is left in the container's /tmp
        size = beat.stat().st_size
        time.sleep(0.5)
        assert beat.stat().st_size == size  # the grandchild is gone too
        assert bystander.poll() is None  # a process that is not ours is untouched
    finally:
        bystander.kill()
        proc.kill()
        bystander.wait()
        proc.wait()


@posix
def test_a_kill_before_the_launcher_started_stops_it_at_once(tmp_path: Path) -> None:
    pid = tmp_path / "run.pid"
    subprocess.run(cc.kill_args(sys.executable, str(pid)), check=True, timeout=30)
    assert Path(str(pid) + ".stop").exists()
    marker = tmp_path / "ran.txt"
    args = cc.launch_args(sys.executable, str(pid), ["-c", f"open({str(marker)!r}, 'w')"])
    assert subprocess.run(args, timeout=30).returncode == 130
    assert not marker.exists()
