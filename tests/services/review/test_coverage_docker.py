"""The Docker target of the coverage run (``services/review/coverage_docker.py``) against the
fake docker (``tests/fake_docker.py``): which service and mode, the commands it builds, the
messages (no bind mount, engine down, a test command that cannot run under coverage), the steps
of a whole run and the cancel in every step. The tests cannot run inside a container here:
what the cancel really ends there is checked on a real engine
(``tests/services/review/test_coverage_docker_real.py``) and on POSIX by
``tests/core/review/test_coverage_command.py``."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from tests.fake_docker import read_lines

from untitled3000.core import project_state
from untitled3000.core.review import coverage as core_coverage
from untitled3000.core.review import coverage_command as cc
from untitled3000.services.review import coverage_docker as cd
from untitled3000.services.review import coverage_run as cr

FAKE = Path(__file__).resolve().parents[2] / "fake_docker.py"
WEB_ID = "c0ffee000001"
TOKEN = "t0k3n"


def _bind(source: str, target: str = "/app", **extra: Any) -> dict[str, Any]:
    return {"type": "bind", "source": source, "target": target, **extra}


class Env:
    """A project folder, a fake docker state and the output folder of the run."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        running: bool = True,
        binds: list[dict[str, Any]] | None = None,
        project: dict[str, Any] | None = None,
        services: Sequence[str] = ("web",),
    ) -> None:
        self.tmp = tmp_path
        self.root = tmp_path / "shop"
        (self.root / ".untitled").mkdir(parents=True)
        (self.root / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        if project is not None:
            (self.root / ".untitled" / "project.json").write_text(
                json.dumps(project), encoding="utf-8"
            )
        self.out = project_state.local_dir(self.root) / cr.SUBDIR
        self.out.mkdir(parents=True)
        mounts = [_bind(str(self.root))] if binds is None else binds
        svc = {"working_dir": "/app", "volumes": mounts}
        self.responses: dict[str, Any] = {
            "compose config --format json": {
                "stdout": json.dumps({"name": "shop", "services": {n: dict(svc) for n in services}})
            },
            "compose ps --all --format json": {"stdout": self.ps(running)},
        }
        self.matches: list[dict[str, Any]] = []
        self.state = tmp_path / "docker-state.json"
        self.calls_file = tmp_path / "calls.jsonl"

    @staticmethod
    def ps(running: bool) -> str:
        if not running:
            return ""
        row = {"Name": "shop-web-1", "Service": "web", "State": "running", "ID": WEB_ID}
        return json.dumps(row) + "\n"

    def settings(self, **kw: Any) -> cd.DockerSettings:
        self.state.write_text(
            json.dumps(
                {
                    "responses": self.responses,
                    "matches": self.matches,
                    "calls": str(self.calls_file),
                }
            ),
            encoding="utf-8",
        )
        return cd.DockerSettings(docker=[sys.executable, str(FAKE), str(self.state)], **kw)

    def resolve(self, extra: Sequence[str] = (), **kw: Any) -> cd.DockerTarget:
        return asyncio.run(
            cd.resolve_docker_target(self.root, extra, self.settings(**kw), token=TOKEN)
        )

    def calls(self) -> list[list[str]]:
        return [json.loads(x)["args"] for x in read_lines(self.calls_file)]

    def program_calls(self) -> list[list[str]]:
        return [c for c in self.calls() if c[:1] != ["compose"] or c[1:2] == ["run"]]

    def passing(self, *, hang: str = "") -> None:
        """The three steps of a run, answered; ``hang`` = the step (a text of its command) that
        never ends."""
        report = json.dumps(
            {"files": {"app/models.py": {"executed_lines": [1], "missing_lines": []}}}
        )
        steps = {
            "find_spec": {"stdout": "\n"},
            "-m coverage run": {"stdout": "collected 3 items\n"},
            "coverage json": {"files": {str(self.out / "coverage.json.new"): report}},
        }
        for text, resp in steps.items():
            if text in hang:
                resp = {"lines": ["working"], "forever": True, "delay": 0.05}
            self.matches.append({"contains": text, **resp})
        # the kill / removal commands are answered too
        self.matches.append({"contains": f"exec {WEB_ID} python -c", "stdout": ""})
        self.matches.append({"contains": "rm -f u3k-cov-", "stdout": ""})

    def run(
        self, target: cd.DockerTarget, *, stop_after: float | None = None
    ) -> tuple[cr.Outcome, str]:
        text: list[str] = []

        async def main() -> cr.Outcome:
            stop = asyncio.Event()
            if stop_after is not None:
                asyncio.get_running_loop().call_later(stop_after, stop.set)
            return await cr.run_coverage(
                target, self.out, [], emit=lambda _c, t: text.append(t), stop=stop
            )

        return asyncio.run(asyncio.wait_for(main(), 60)), "".join(text)


# -- which container, which mode ---------------------------------------------------------------
def test_exec_into_the_running_container(tmp_path: Path) -> None:
    env = Env(tmp_path)
    t = env.resolve()
    assert (t.service, t.mode, t.container, t.workdir) == ("web", "exec", WEB_ID, "/app")
    assert t.python == "python" and t.needs_pytest
    assert "running container" in t.where
    argv, penv = t.launch(["-m", "coverage", "json"], {"COVERAGE_FILE": "/app/x"})
    tail = argv[argv.index("exec") :]
    assert tail[:3] == ["exec", "-w", "/app"]
    assert tail[3:5] == ["-e", "COVERAGE_FILE=/app/x"]
    i = tail.index(WEB_ID)
    assert tail[i + 1 : i + 4] == ["python", "-c", cc.LAUNCHER]
    assert tail[i + 5 :] == ["python", "-m", "coverage", "json"]
    assert tail[i + 4].startswith("/tmp/u3k-cov-" + TOKEN)
    assert isinstance(penv, dict)


def test_a_new_container_when_none_runs_and_it_gets_our_name(tmp_path: Path) -> None:
    env = Env(tmp_path, running=False)
    t = env.resolve()
    assert t.mode == "run" and "new container" in t.where
    argv, _ = t.launch(["-m", "coverage", "json"], {"A": "b"})
    run = argv[argv.index("run") :]
    assert run[:6] == ["run", "--rm", "--name", f"u3k-cov-{TOKEN}-1", "--no-deps", "-T"]
    assert run[6:] == ["-w", "/app", "-e", "A=b", "web", "python", "-m", "coverage", "json"]
    argv2, _ = t.launch(["x"], {})
    assert f"u3k-cov-{TOKEN}-2" in argv2  # every step is a container of its own


def test_run_mode_setting_wins_and_exec_needs_a_running_service(tmp_path: Path) -> None:
    assert Env(tmp_path / "a").resolve(run_mode="run").mode == "run"
    with pytest.raises(cr.CoverageError, match="not running"):
        Env(tmp_path / "b", running=False).resolve(run_mode="exec")


def test_the_service_of_project_json_and_a_wrong_one(tmp_path: Path) -> None:
    env = Env(tmp_path, project={"docker": {"service": "web"}}, services=("web", "worker"))
    assert env.resolve().service == "web"
    env = Env(tmp_path / "x", project={"docker": {"service": "nope"}})
    with pytest.raises(cr.CoverageError, match="No service 'nope'"):
        env.resolve()


# -- the test command ----------------------------------------------------------------------------
def test_the_command_of_run_tests_is_used_and_extra_args_go_to_pytest_only(
    tmp_path: Path,
) -> None:
    t = Env(tmp_path / "a").resolve(["-x"], test_command="pytest -q tests")
    assert t.tests_args([]) == ["-m", "coverage", "run", "-m", "pytest", "-q", "tests", "-x"]
    env = Env(tmp_path / "b", project={"docker": {"test_command": "python3 manage.py test app"}})
    t = env.resolve(["-x"], test_command="pytest")  # project.json wins; "-x" is not for it
    assert t.python == "python3" and not t.needs_pytest
    assert t.tests_args([]) == ["-m", "coverage", "run", "manage.py", "test", "app"]


@pytest.mark.parametrize(
    "text",
    ["make test", "tox -e py", "uv run pytest", "pytest && echo done", "DEBUG=1 pytest", "python"],
)
def test_a_command_that_cannot_run_under_coverage_says_what_is_possible(
    tmp_path: Path, text: str
) -> None:
    env = Env(tmp_path)
    with pytest.raises(cr.CoverageError, match="Possible: pytest"):
        env.resolve(test_command=text)
    assert env.calls() == []  # nothing was asked of docker


# -- files ----------------------------------------------------------------------------------------
def test_no_bind_mount_is_a_message(tmp_path: Path) -> None:
    env = Env(tmp_path, binds=[])
    with pytest.raises(cr.CoverageError, match=r"No bind mount.*covers the project folder"):
        env.resolve()
    other = Env(tmp_path / "o", binds=[_bind(str(tmp_path / "elsewhere"))])
    with pytest.raises(cr.CoverageError, match="No bind mount"):
        other.resolve()


def test_a_mount_of_a_subfolder_does_not_cover_the_project(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.responses["compose config --format json"] = {
        "stdout": json.dumps(
            {
                "services": {
                    "web": {"volumes": [_bind(str(env.root / "src"), "/app/src")]},
                }
            }
        )
    }
    with pytest.raises(cr.CoverageError, match="covers the project folder"):
        env.resolve()


def test_a_read_only_mount_is_a_message(tmp_path: Path) -> None:
    env = Env(tmp_path)
    mounts = [_bind(str(env.root), read_only=True)]
    env.responses["compose config --format json"] = {
        "stdout": json.dumps({"services": {"web": {"volumes": mounts}}})
    }
    with pytest.raises(cr.CoverageError, match="read-only"):
        env.resolve()


def test_a_nested_mount_of_the_report_folder_is_found_and_paths_map(tmp_path: Path) -> None:
    env = Env(tmp_path)
    t = env.resolve()
    assert t.path(env.out / ".coverage") == "/app/.untitled/local/coverage/.coverage"
    with pytest.raises(cr.CoverageError, match="not inside a bind mount"):
        t.path(tmp_path / "elsewhere")


def test_engine_down_is_a_message(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.responses["compose ps --all --format json"] = {
        "stderr": "Cannot connect to the Docker daemon\n",
        "rc": 1,
    }
    with pytest.raises(cr.CoverageError, match=r"Docker does not answer.*Cannot connect"):
        env.resolve()


# -- a run ----------------------------------------------------------------------------------------
def test_a_whole_run_in_the_container_makes_the_report(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.passing()
    out, text = env.run(env.resolve())
    assert out == cr.Outcome("report", tests_ok=True)
    assert "collected 3 items" in text
    report = core_coverage.parse_json((env.out / cr.REPORT).read_bytes())
    assert report is not None
    # the container's working folder is the project: the names are relative, as the reader wants
    status, data = core_coverage.lookup(report, "app/models.py", str(env.root))
    assert status == "found" and data is not None
    steps = [c for c in env.calls() if c[:1] == ["exec"]]
    assert len(steps) == 3 and all(WEB_ID in c for c in steps)
    json_args = steps[2]
    assert json_args[-1] == "/app/.untitled/local/coverage/coverage.json.new"
    assert "COVERAGE_FILE=/app/.untitled/local/coverage/.coverage" in json_args


def test_a_run_in_a_new_container_removes_nothing_itself(tmp_path: Path) -> None:
    env = Env(tmp_path, running=False)
    env.passing()
    env.matches.insert(0, {"contains": "find_spec", "stdout": "\n"})
    out, _ = env.run(env.resolve())
    assert out.kind == "report"
    assert [c for c in env.calls() if c[:1] == ["rm"]] == []  # compose run --rm does that
    assert sum(1 for c in env.calls() if c[:3] == ["compose", "run", "--rm"]) == 3


def test_missing_modules_say_to_add_them_to_the_image(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.passing()
    env.matches.insert(0, {"contains": "find_spec", "stdout": "coverage pytest\n"})
    out, _ = env.run(env.resolve())
    assert out.kind == "failed"
    assert "coverage and pytest not available" in out.message
    assert "to the image" in out.message
    assert [c for c in env.calls() if "-m" in c and "coverage" in c and "run" in c] == []


def test_a_script_command_only_needs_coverage(tmp_path: Path) -> None:
    env = Env(tmp_path, project={"docker": {"test_command": "python manage.py test"}})
    env.passing()
    env.matches.insert(0, {"contains": "find_spec", "stdout": "\n"})
    env.matches.insert(0, {"contains": "manage.py test", "stdout": "ok\n", "rc": 1})
    out, _ = env.run(env.resolve())
    assert out.kind == "report" and not out.tests_ok  # 1 = tests failed: a report anyway
    env.matches.insert(0, {"contains": "manage.py test", "stdout": "", "rc": 2})
    out, _ = env.run(env.resolve())
    assert out.kind == "failed" and "exit code 2" in out.message and "pytest" not in out.message


def test_docker_could_not_run_the_command(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.passing()
    env.matches.insert(0, {"contains": "find_spec", "stderr": "not found\n", "rc": 127})
    out, _ = env.run(env.resolve())
    assert out.kind == "failed" and "could not run python in the container" in out.message


# -- cancel ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("step", ["find_spec", "-m coverage run", "coverage json"])
def test_cancel_in_every_step_ends_the_tests_in_the_container(tmp_path: Path, step: str) -> None:
    env = Env(tmp_path)
    env.passing(hang=step)
    out, _ = env.run(env.resolve(), stop_after=2.0)
    assert out.kind == "cancelled"
    calls = env.calls()
    launch = next(c for c in calls if cc.LAUNCHER in c and step in " ".join(c))
    pidfile = launch[launch.index(cc.LAUNCHER) + 1]
    # the second exec on the container's id, with the same pid file and nothing else
    assert calls[-1] == ["exec", WEB_ID, "python", "-c", cc.KILLER, pidfile]
    assert not (env.out / "coverage.json").exists()  # the old report stays (here: none)


def test_cancel_removes_the_one_off_container_by_its_name(tmp_path: Path) -> None:
    env = Env(tmp_path, running=False)
    env.passing(hang="-m coverage run")
    out, _ = env.run(env.resolve(), stop_after=2.0)
    assert out.kind == "cancelled"
    assert env.calls()[-1] == ["rm", "-f", f"u3k-cov-{TOKEN}-2"]  # the tests are step 2


def test_a_kill_that_fails_does_not_break_the_cancel(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.passing(hang="-m coverage run")
    env.matches.insert(0, {"contains": f"exec {WEB_ID} python -c", "stderr": "boom\n", "rc": 1})
    out, _ = env.run(env.resolve(), stop_after=2.0)
    assert out.kind == "cancelled"


def test_cancel_while_docker_is_not_answering(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.responses["compose ps --all --format json"] = {
        "lines": ["x"],
        "forever": True,
        "delay": 0.05,
    }

    async def main() -> None:
        task = asyncio.ensure_future(
            cd.resolve_docker_target(env.root, [], env.settings(), token=TOKEN)
        )
        await asyncio.sleep(1.0)
        task.cancel()  # what the controller does when the user cancels
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(main(), 30))


def test_the_progress_of_compose_is_not_taken_for_the_answer_of_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run_build(argv: Sequence[str], *, emit: Any, **_kw: Any) -> int:
        if any("find_spec" in a for a in argv):
            emit("stdout", "\n")  # nothing is missing
            emit("stderr", " Container u3k-cov-x Created\n")  # read after the answer
            return 0
        return 5  # the check passed: the tests ran (and found none)

    env = Env(tmp_path, running=False)
    target = env.resolve()
    monkeypatch.setattr(cr.build, "run_build", run_build)
    outcome, _ = env.run(target)
    assert outcome.message.startswith("No coverage report:"), outcome
