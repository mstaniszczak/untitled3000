"""Running the tests with coverage (``services/review/coverage_run.py``): the steps, the exit
codes, the report put in place atomically, cancel in every step and the process tree, output
that is not UTF-8, parallel data files, which Python is chosen. A fake interpreter
(``tests/fake_coverage.py``) stands in for coverage.py and pytest."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from tests.fake_coverage import FakeTarget

from untitled3000.core.review import coverage_command as cc
from untitled3000.services.dap.python import Interpreter
from untitled3000.services.review import coverage_run as cr


class Run:
    def __init__(self, tmp_path: Path, **mode: str) -> None:
        self.out = tmp_path / "out"
        self.out.mkdir()
        self.target = FakeTarget(tmp_path, dict(mode))
        self.text: list[tuple[str, str]] = []

    def go(
        self,
        extra: Sequence[str] = (),
        *,
        stop_after: float | None = None,
        clock: float = 1234.5,
    ) -> cr.Outcome:
        async def main() -> cr.Outcome:
            stop = asyncio.Event()
            if stop_after is not None:
                asyncio.get_running_loop().call_later(stop_after, stop.set)
            return await cr.run_coverage(
                self.target,
                self.out,
                list(extra),
                emit=lambda c, t: self.text.append((c, t)),
                stop=stop,
                clock=lambda: clock,
            )

        return asyncio.run(asyncio.wait_for(main(), 60))

    @property
    def console(self) -> str:
        return "".join(t for _c, t in self.text)

    def report(self) -> dict[str, object] | None:
        p = self.out / cr.REPORT
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def test_passing_run_makes_the_report_and_run_json(tmp_path: Path) -> None:
    r = Run(tmp_path)
    out = r.go(["-x", "tests"], clock=1234.5)
    assert out == cr.Outcome("report", tests_ok=True)
    assert r.report() == {"files": {}, "data": "data"}
    assert json.loads((r.out / cr.RUN_FILE).read_text(encoding="utf-8")) == {"started": 1234.5}
    calls = r.target.calls()
    assert calls[0][0] == "-c"
    assert calls[1] == ["-m", "coverage", "run", "-m", "pytest", "-x", "tests"]
    assert calls[2][:3] == ["-m", "coverage", "json"]
    assert len(calls) == 3  # no combine without parallel data files
    assert sorted(p.name for p in r.out.iterdir()) == [".coverage", "coverage.json", "run.json"]
    assert "> " in r.console and "collected 3 items" in r.console


def test_failing_tests_still_give_a_report(tmp_path: Path) -> None:
    r = Run(tmp_path, FAKE_RUN_RC="1")
    out = r.go()
    assert out.kind == "report" and not out.tests_ok
    assert r.report() is not None


@pytest.mark.parametrize("code", [2, 3, 4, 5, 7, 255])
def test_no_report_when_pytest_did_not_run_the_tests(tmp_path: Path, code: int) -> None:
    r = Run(tmp_path, FAKE_RUN_RC=str(code))
    old = {"old": True}
    (r.out / cr.REPORT).write_text(json.dumps(old), encoding="utf-8")
    (r.out / cr.RUN_FILE).write_text('{"started": 1}', encoding="utf-8")
    out = r.go()
    assert out.kind == "failed" and out.message.startswith("No coverage report")
    assert r.report() == old  # the old report stays
    assert json.loads((r.out / cr.RUN_FILE).read_text(encoding="utf-8")) == {"started": 1}
    assert not any(p.name.endswith(".new") for p in r.out.iterdir())
    assert len(r.target.calls()) == 2  # probe + tests: no json step


def test_missing_modules_say_how_to_add_them_and_install_nothing(tmp_path: Path) -> None:
    r = Run(tmp_path, FAKE_PROBE_OUT="coverage")
    out = r.go()
    assert out.kind == "failed"
    assert "coverage" in out.message and "pip install coverage pytest" in out.message
    assert "the editor installs nothing" in out.message
    assert len(r.target.calls()) == 1  # only the probe ran


def test_probe_that_fails_is_reported(tmp_path: Path) -> None:
    out = Run(tmp_path, FAKE_PROBE_RC="1", FAKE_PROBE_OUT="Traceback: boom").go()
    assert out.kind == "failed" and "did not run the check" in out.message
    assert "Traceback: boom" in out.message and "not available" not in out.message
    assert out.message.splitlines()[0].endswith("(exit code 1): Traceback: boom")


def test_the_last_line_of_the_probe_decides(tmp_path: Path) -> None:
    r = Run(tmp_path, FAKE_PROBE_OUT="site noise\ncoverage pytest")
    out = r.go()
    assert out.kind == "failed" and out.message.startswith("coverage and pytest not available")
    (tmp_path / "second").mkdir()
    out = Run(tmp_path / "second", FAKE_PROBE_OUT="coverage here\nsome other text").go()
    assert out.kind == "failed" and "did not run the check" in out.message  # not the answer


def test_parallel_data_files_are_combined(tmp_path: Path) -> None:
    r = Run(tmp_path, FAKE_PARALLEL="1")
    out = r.go()
    assert out.kind == "report"
    calls = r.target.calls()
    assert ["-m", "coverage", "combine"] in calls
    assert calls.index(["-m", "coverage", "combine"]) < len(calls) - 1
    assert r.report() == {
        "files": {},
        "data": "combined of .coverage.host.1,.coverage.host.2",
    }
    assert sorted(p.name for p in r.out.iterdir()) == [".coverage", "coverage.json", "run.json"]


def test_old_data_files_do_not_leak_into_a_new_run(tmp_path: Path) -> None:
    r = Run(tmp_path, FAKE_PARALLEL="1")
    (r.out / ".coverage.old.9").write_text("stale", encoding="utf-8")
    r.go()
    assert r.report() == {"files": {}, "data": "combined of .coverage.host.1,.coverage.host.2"}


def test_failed_combine_and_failed_json_leave_the_old_report(tmp_path: Path) -> None:
    for mode in (
        {"FAKE_PARALLEL": "1", "FAKE_COMBINE_RC": "1"},
        {"FAKE_JSON_RC": "1"},
        {"FAKE_JSON_NOFILE": "1"},
    ):
        sub = tmp_path / ("-".join(sorted(mode)))
        sub.mkdir()
        r = Run(sub, **mode)
        (r.out / cr.REPORT).write_text('{"old": 1}', encoding="utf-8")
        out = r.go()
        assert out.kind == "failed", mode
        assert r.report() == {"old": 1}
        assert not (r.out / (cr.REPORT + ".new")).exists()


def test_output_that_is_not_utf8_does_not_break_the_run(tmp_path: Path) -> None:
    r = Run(tmp_path, FAKE_BAD_BYTES="1")
    assert r.go().kind == "report"
    assert "caf" in r.console


def test_a_program_that_cannot_start_is_a_failure_not_an_exception(tmp_path: Path) -> None:
    class Missing(FakeTarget):
        def launch(
            self, args: Sequence[str], env: Mapping[str, str]
        ) -> tuple[list[str], dict[str, str]]:
            return [str(self.tmp / "no-such-python"), *args], dict(os.environ)

    r = Run(tmp_path)
    r.target = Missing(tmp_path)
    out = r.go()
    assert out.kind == "failed" and "Cannot start" in out.message


# -- cancel -------------------------------------------------------------------------------------
def _grows(path: Path) -> bool:
    before = path.stat().st_size if path.exists() else 0
    time.sleep(0.4)
    return (path.stat().st_size if path.exists() else 0) > before


@pytest.mark.parametrize("step", ["probe", "run", "combine", "json"])
def test_cancel_in_every_step_kills_the_tree_and_keeps_the_old_report(
    tmp_path: Path, step: str
) -> None:
    r = Run(tmp_path, FAKE_HANG=step, FAKE_PARALLEL="1")
    (r.out / cr.REPORT).write_text('{"old": 1}', encoding="utf-8")
    (r.out / cr.RUN_FILE).write_text('{"started": 1}', encoding="utf-8")
    t0 = time.monotonic()
    out = r.go(stop_after=2.0)
    assert out == cr.Outcome("cancelled")
    assert time.monotonic() - t0 < 30
    assert r.report() == {"old": 1}
    assert json.loads((r.out / cr.RUN_FILE).read_text(encoding="utf-8")) == {"started": 1}
    assert not any(p.name.endswith(".new") for p in r.out.iterdir())
    beat = tmp_path / "beat.txt"
    assert beat.exists(), "the child process never started"
    assert not _grows(beat)  # the grandchild died with the tree


def test_cancel_before_anything_runs(tmp_path: Path) -> None:
    r = Run(tmp_path, FAKE_HANG="probe")
    assert r.go(stop_after=0.0).kind == "cancelled"


# -- output folder ------------------------------------------------------------------------------
def test_prepare_makes_the_local_folder(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    out = cr.prepare(project)
    assert out == project / ".untitled" / "local" / "coverage" and out.is_dir()
    assert (project / ".untitled" / "local" / ".gitignore").is_file()


def test_prepare_refuses_a_folder_that_cannot_hold_local_state(tmp_path: Path) -> None:
    with pytest.raises(cr.CoverageError, match="cannot have"):
        cr.prepare(Path(tmp_path.anchor))


# -- which Python -------------------------------------------------------------------------------
def _venv(root: Path, name: str = ".venv") -> Path:
    exe = (
        root
        / name
        / ("Scripts" if os.name == "nt" else "bin")
        / ("python.exe" if os.name == "nt" else "python")
    )
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    (root / name / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    return exe


def test_the_project_venv_is_used_with_its_environment(tmp_path: Path) -> None:
    exe = _venv(tmp_path)
    t = cr.resolve_target(tmp_path, search_path="", base_env={"PATH": "x", "VIRTUAL_ENV": "y"})
    assert isinstance(t, cr.LocalTarget) and t.python == str(exe) and t.cwd == str(tmp_path)
    assert t.base_env["VIRTUAL_ENV"] == str(exe.parents[1])
    argv, env = t.launch(["-m", "coverage"], {"COVERAGE_FILE": "d"})
    assert argv == [str(exe), "-m", "coverage"] and env["COVERAGE_FILE"] == "d"
    assert env["PATH"].startswith(str(exe.parent))


def test_project_json_python_wins(tmp_path: Path) -> None:
    _venv(tmp_path)
    other = _venv(tmp_path, "env2")
    (tmp_path / ".untitled").mkdir()
    (tmp_path / ".untitled" / "project.json").write_text(
        json.dumps({"python": "env2"}), encoding="utf-8"
    )
    t = cr.resolve_target(tmp_path, search_path="", base_env={})
    assert t.python == str(other)


def test_python_on_path_is_used_without_a_venv(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / ("python.exe" if os.name == "nt" else "python3")
    exe.write_bytes(b"")
    if os.name != "nt":
        exe.chmod(0o755)
    project = tmp_path / "proj"
    project.mkdir()
    t = cr.resolve_target(project, search_path=str(bindir), base_env={})
    assert Path(t.python).samefile(exe)


def test_the_editors_own_and_the_bundled_python_are_never_used(tmp_path: Path) -> None:
    # no venv, nothing on PATH: resolve_interpreter would fall back to sys.executable
    with pytest.raises(cr.CoverageError, match="own Python is never used"):
        cr.resolve_target(tmp_path, search_path="", base_env={})


def test_a_docker_only_project_gets_a_message(tmp_path: Path) -> None:
    (tmp_path / ".untitled").mkdir()
    (tmp_path / ".untitled" / "project.json").write_text(
        json.dumps({"docker": {"service": "web"}}), encoding="utf-8"
    )
    with pytest.raises(cr.CoverageError, match="Docker container"):
        cr.resolve_target(tmp_path, search_path="", base_env={})
    # a compose file alone does not decide while the project has its own venv
    (tmp_path / ".untitled" / "project.json").unlink()
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    with pytest.raises(cr.CoverageError, match="Docker container"):
        cr.resolve_target(tmp_path, search_path="", base_env={})
    _venv(tmp_path)
    assert isinstance(cr.resolve_target(tmp_path, search_path="", base_env={}), cr.LocalTarget)


def test_a_missing_configured_python_is_an_error(tmp_path: Path) -> None:
    (tmp_path / ".untitled").mkdir()
    (tmp_path / ".untitled" / "project.json").write_text(
        json.dumps({"python": "nowhere/python"}), encoding="utf-8"
    )
    with pytest.raises(cr.CoverageError, match="not found"):
        cr.resolve_target(tmp_path, search_path="", base_env={})


def test_wsl_target_builds_the_wsl_command() -> None:
    t = cr.WslTarget("/home/me/p/.venv/bin/python", "Ubuntu", "/home/me/p", "wsl.exe")
    argv, env = t.launch(["-m", "coverage", "run"], {"COVERAGE_FILE": "/home/me/p/.c"})
    assert argv[:7] == ["wsl.exe", "-d", "Ubuntu", "--cd", "/", "--exec", "env"]
    assert "COVERAGE_FILE=/home/me/p/.c" in argv
    assert argv[-4:] == ["/home/me/p/.venv/bin/python", "-m", "coverage", "run"]
    assert env["WSL_UTF8"] == "1"
    assert t.path(Path(r"\\wsl.localhost\Ubuntu\home\me\p\.untitled")) == "/home/me/p/.untitled"
    with pytest.raises(cr.CoverageError):
        t.path(Path(r"\\wsl.localhost\Debian\home"))


def test_interpreter_type_is_the_debuggers() -> None:
    assert Interpreter("p", "venv").source == "venv"


def test_extra_arguments_are_a_list_of_strings() -> None:
    assert cr.parse_extra_args(None) == [] and cr.parse_extra_args([]) == []
    assert cr.parse_extra_args(["-x", "tests/a b"]) == ["-x", "tests/a b"]
    for bad in ("-x tests", ["-x", 1], {"a": 1}, 5):
        with pytest.raises(cr.CoverageError, match="list of strings"):
            cr.parse_extra_args(bad)


# -- the test command of this machine and WSL (review.coverage_test_command) --------------------
def local(command: str | None = None) -> cr.LocalTarget:
    t = cr.LocalTarget("C:/demo/.venv/Scripts/python.exe", "C:/demo", {})
    return t if command is None else cast(cr.LocalTarget, cr.with_test_command(t, command))


def wsl(command: str | None = None) -> cr.WslTarget:
    t = cr.WslTarget("/home/me/p/.venv/bin/python", "Ubuntu", "/home/me/p", "wsl.exe")
    return t if command is None else cast(cr.WslTarget, cr.with_test_command(t, command))


@pytest.mark.parametrize("make", [local, wsl])
def test_the_default_command_is_pytest(make: Callable[..., Any]) -> None:
    for t in (make(), make("pytest")):
        assert t.needs_pytest
        assert t.tests_args(["-x"]) == ["-m", "coverage", "run", "-m", "pytest", "-x"]


@pytest.mark.parametrize("make", [local, wsl])
@pytest.mark.parametrize(
    ("text", "args", "pytest_"),
    [
        ("pytest -q tests", ["-m", "coverage", "run", "-m", "pytest", "-q", "tests"], True),
        ("python -m pytest -q", ["-m", "coverage", "run", "-m", "pytest", "-q"], True),
        # whichever interpreter or pytest the command names, the project's Python runs it
        ("/usr/bin/python3 -m pytest", ["-m", "coverage", "run", "-m", "pytest"], True),
        ("/opt/other/bin/pytest -q", ["-m", "coverage", "run", "-m", "pytest", "-q"], True),
        ("python manage.py test", ["-m", "coverage", "run", "manage.py", "test"], False),
        (
            "python3 manage.py test -v 2",
            ["-m", "coverage", "run", "manage.py", "test", "-v", "2"],
            False,
        ),
        ("python -m unittest -v", ["-m", "coverage", "run", "-m", "unittest", "-v"], False),
        (
            'python manage.py test "my app"',
            ["-m", "coverage", "run", "manage.py", "test", "my app"],
            False,
        ),
    ],
)
def test_the_test_command_is_run_by_the_projects_python(
    make: Callable[..., Any], text: str, args: list[str], pytest_: bool
) -> None:
    t = make(text)
    assert t.needs_pytest is pytest_
    # the extra arguments (review.coverage_command) belong to pytest only
    assert t.tests_args(["-x"]) == ([*args, "-x"] if pytest_ else args)
    argv, _env = t.launch(t.tests_args([]), {})
    assert (
        t.python in argv and "/usr/bin/python3" not in argv and "/opt/other/bin/pytest" not in argv
    )


@pytest.mark.parametrize("make", [local, wsl])
@pytest.mark.parametrize(
    "text",
    [
        "",
        "make test",
        "tox",
        "uv run pytest",
        "pytest && echo done",
        "python",
        "python -m coverage run x",
        "python -m",
        "python -u manage.py test",
        "'unbalanced",
    ],
)
def test_a_refused_command_says_what_is_possible(make: Callable[..., Any], text: str) -> None:
    with pytest.raises(cr.CoverageError, match=r"review\.coverage_test_command") as e:
        make(text)
    assert text == "" or "Possible:" in str(e.value) or "cannot parse" in str(e.value)


def test_the_test_command_must_be_a_string() -> None:
    for bad in (None, 5, ["pytest"]):
        with pytest.raises(cr.CoverageError, match="must be a string"):
            cr.with_test_command(local(), bad)


def test_another_target_keeps_its_own_command() -> None:
    fake = FakeTarget(Path("."), {})
    assert cr.with_test_command(fake, "make test") is fake  # not ours to judge (Docker)


def test_a_run_of_a_test_command_that_is_not_pytest(tmp_path: Path) -> None:
    r = Run(tmp_path)
    r.target.command = cc.coverage_args(["python", "manage.py", "test"])
    out = r.go(["-x"])
    assert out == cr.Outcome("report", tests_ok=True)
    calls = r.target.calls()
    assert calls[0] == ["-c", cr.PROBE_COVERAGE]  # only coverage is needed
    assert calls[1] == ["-m", "coverage", "run", "manage.py", "test"]
    assert calls[2][:3] == ["-m", "coverage", "json"]
    assert r.report() is not None


def test_failing_tests_of_another_command_still_give_a_report(tmp_path: Path) -> None:
    r = Run(tmp_path, FAKE_RUN_RC="1")
    r.target.command = cc.coverage_args(["python", "-m", "unittest"])
    assert r.go() == cr.Outcome("report", tests_ok=False)
    assert r.report() is not None


def test_a_crashed_run_of_another_command_makes_no_report(tmp_path: Path) -> None:
    r = Run(tmp_path, FAKE_RUN_RC="2")
    r.target.command = cc.coverage_args(["python", "manage.py", "test"])
    out = r.go()
    assert out.kind == "failed" and "exit code 2" in out.message
    assert r.report() is None


def test_coverage_missing_is_named_without_pytest(tmp_path: Path) -> None:
    r = Run(tmp_path, FAKE_PROBE_OUT="coverage")
    r.target.command = cc.coverage_args(["python", "manage.py", "test"])
    out = r.go()
    assert out.kind == "failed" and out.message.startswith("coverage not available")


# -- the loop is never blocked by file work -----------------------------------------------------
def test_slow_file_work_does_not_block_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = cr._replace  # pyright: ignore[reportPrivateUsage]

    def slow(src: Path, dst: Path) -> None:
        time.sleep(0.8)
        real(src, dst)

    monkeypatch.setattr(cr, "_replace", slow)
    r = Run(tmp_path)
    gaps: list[float] = []

    async def main() -> cr.Outcome:
        async def ticker() -> None:
            last = time.monotonic()
            while True:
                await asyncio.sleep(0.02)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        t = asyncio.create_task(ticker())
        try:
            return await cr.run_coverage(
                r.target, r.out, [], emit=lambda c, x: None, stop=asyncio.Event()
            )
        finally:
            t.cancel()

    assert asyncio.run(main()).kind == "report"
    assert max(gaps) < 0.5  # the 0.8 s of the replace happened in a thread


def test_cancel_works_while_the_file_work_is_slow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow(_out: Path) -> None:
        time.sleep(1.0)

    monkeypatch.setattr(cr, "_clear_data", slow)
    r = Run(tmp_path)
    r.target.mode["FAKE_HANG"] = "run"
    out = r.go(stop_after=0.3)
    assert out == cr.Outcome("cancelled") and r.report() is None


# -- the editor's own Python is never the project's ---------------------------------------------
def test_the_editors_own_python_on_path_is_refused(tmp_path: Path) -> None:
    editor_bin = str(Path(sys.executable).parent)
    with pytest.raises(cr.CoverageError, match="own Python is never used"):
        cr.resolve_target(tmp_path, search_path=editor_bin, base_env={})


def test_is_editors_own(tmp_path: Path) -> None:
    assert cr._is_editors_own(sys.executable)  # pyright: ignore[reportPrivateUsage]
    assert not cr._is_editors_own(str(_venv(tmp_path)))  # pyright: ignore[reportPrivateUsage]


# -- the report and run.json --------------------------------------------------------------------
def test_run_json_failing_still_reports_with_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = cr._replace  # pyright: ignore[reportPrivateUsage]
    calls: list[str] = []

    def flaky(src: Path, dst: Path) -> None:
        calls.append(dst.name)
        if dst.name == cr.RUN_FILE:
            raise PermissionError("locked")
        real(src, dst)

    monkeypatch.setattr(cr, "_replace", flaky)
    r = Run(tmp_path)
    (r.out / cr.RUN_FILE).write_text('{"started": 1}', encoding="utf-8")
    out = r.go()
    assert out.kind == "report" and "run.json could not be updated" in out.message
    assert calls == [cr.REPORT, cr.RUN_FILE] and r.report() is not None
    assert json.loads((r.out / cr.RUN_FILE).read_text(encoding="utf-8")) == {"started": 1}


def test_a_failing_report_replace_is_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(src: Path, dst: Path) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(cr, "_replace", broken)
    out = Run(tmp_path).go()
    assert out.kind == "failed" and "Cannot store" in out.message


def test_a_link_at_the_temporary_name_is_never_written_through(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("precious", encoding="utf-8")
    new = tmp_path / "run.json.new"
    os.link(victim, new)  # a second name for the same file
    cr._write_started(new, 5.0)  # pyright: ignore[reportPrivateUsage]
    assert victim.read_text(encoding="utf-8") == "precious"
    assert json.loads(new.read_text(encoding="utf-8")) == {"started": 5.0}


def test_the_captured_output_is_capped() -> None:
    assert len(cr._tail("x" * 100_000)) == cr.CAPTURE_LIMIT  # pyright: ignore[reportPrivateUsage]
