"""GUI scenario of the unix-port tests (no board, no Docker, no network): Run Tests -> the image
question -> the failure shows in Problems and the output -> the project's fix, a second green run
clears the row; cancel; an untrusted folder is refused."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.fake_mip_site import FakeSite
from tests.ui.conftest import pump, wait_project
from untitled3000.core.mpy_unix import DEFAULT_IMAGE
from untitled3000.services.micropython import unix_tests as svc

pytestmark = pytest.mark.gui

FAKE = Path(__file__).resolve().parents[1] / "fake_docker.py"
INSPECT = f"image inspect --format {{{{.Id}}}} {DEFAULT_IMAGE}"
FILE = "/proj/tests/test_math.py"
TOKEN = "t0k3n"


def result(outcome: str, message: str = "", tb: str = "") -> str:
    rec = {
        "id": "test_math.MathTests.test_add",
        "file": FILE,
        "outcome": outcome,
        "message": message,
        "traceback": tb,
        "duration": 0.01,
    }
    return f"U3K-RESULT {TOKEN} " + json.dumps(rec)


def summary(failed: int) -> str:
    return f"U3K-SUMMARY {TOKEN} " + json.dumps(
        {"ran": 1, "failed": failed, "errors": 0, "skipped": 0, "files": 1}
    )


RED = [
    result(
        "failed",
        "AssertionError: 4 != 5",
        "Traceback (most recent call last):\n"
        f'  File "{FILE}", line 2, in test_add\nAssertionError: 4 != 5\n',
    ),
    summary(1),
]
GREEN = [result("passed"), summary(0)]


class Env:
    def __init__(self, u3k: Any, tmp_path: Path, targets: list[Any] | None = None) -> None:
        self.u3k = u3k
        self.state = tmp_path / "docker-state.json"
        self.calls = tmp_path / "calls.jsonl"
        self.root = tmp_path / "demo"
        (self.root / ".untitled").mkdir(parents=True)
        (self.root / "tests").mkdir()
        self.test = self.root / "tests" / "test_math.py"
        self.test.write_text("import unittest\nassert 4 == 5\n", encoding="utf-8")
        if targets:
            (self.root / ".untitled" / "project.json").write_text(
                json.dumps({"micropython": {"targets": targets}}), encoding="utf-8"
            )
            for t in targets:
                (self.root / t["sync_root"]).mkdir()
        self.docker(image=True, lines=RED, rc=1)
        site = FakeSite()
        site.add_index(["unittest"])
        site.add_package("unittest", {"unittest/__init__.py": b"#\n"}, flavour="py")
        u3k.open_folder(self.root)
        wait_project(u3k)
        ctl = u3k.micropython.unit_tests()
        ctl.http = site
        ctl.tools = tmp_path / "tools"
        ctl.emulated = False
        ctl.token = TOKEN
        ctl.docker = [sys.executable, str(FAKE), str(self.state)]
        self.ctl = ctl

    def docker(self, *, image: bool, lines: list[str], rc: int = 0) -> None:
        responses: dict[str, Any] = {
            INSPECT: {"stdout": "id\n"} if image else {"rc": 1, "stderr": "No such image\n"}
        }
        responses[f"pull {DEFAULT_IMAGE}"] = {"lines": ["pulling"]}
        self.state.write_text(
            json.dumps(
                {
                    "responses": responses,
                    "matches": [{"contains": "--entrypoint micropython", "lines": lines, "rc": rc}],
                    "calls": str(self.calls),
                }
            ),
            encoding="utf-8",
        )

    def rows(self) -> list[Any]:
        return [
            p for p in self.u3k.micropython.pins.store.problems() if p.path.endswith("test_math.py")
        ]

    def status(self) -> str:
        return self.u3k.status.GetStatusText(0)

    def done(self) -> bool:
        return not self.ctl.running


@pytest.fixture
def env(u3k: Any, tmp_path: Path) -> Env:
    return Env(u3k, tmp_path)


def test_red_run_shows_a_problem_and_green_run_clears_it(u3k: Any, env: Env) -> None:
    u3k.run_command("micropython.run_tests")
    assert pump(env.done, timeout=30)
    assert "FAILED" in env.status(), env.status()
    assert pump(lambda: len(env.rows()) == 1, timeout=5)
    (row,) = env.rows()
    assert "test_add" in row.message and "4 != 5" in row.message and row.line == 1
    junit = env.root / ".untitled" / "local" / "mpy-tests.xml"
    assert junit.is_file() and b"<failure" in junit.read_bytes()
    assert (env.ctl.tools / "lib" / "unittest" / "__init__.py").is_file()

    env.docker(image=True, lines=GREEN)  # the code was fixed
    u3k.run_command("micropython.run_tests")
    assert pump(env.done, timeout=30)
    assert pump(lambda: "OK" in env.status(), timeout=5), env.status()
    assert env.rows() == []
    assert b"<failure" not in junit.read_bytes()


def test_missing_image_asks_then_pulls_once(u3k: Any, env: Env, monkeypatch) -> None:
    from untitled3000.ui.micropython import dialogs

    asked: list[str] = []
    monkeypatch.setattr(
        dialogs, "confirm", lambda parent, msg, action="OK": asked.append(msg) or True
    )
    env.docker(image=False, lines=GREEN)
    u3k.run_command("micropython.run_tests")
    assert pump(lambda: bool(asked), timeout=20)
    assert "330 MB" in asked[0]
    # the fake image stays missing after the pull: one question, then a clear error (no loop)
    assert pump(env.done, timeout=30)
    assert len(asked) == 1
    keys = [
        " ".join(json.loads(x)["args"]) for x in env.calls.read_text(encoding="utf-8").splitlines()
    ]
    assert sum(k.startswith("pull") for k in keys) == 1


def test_declining_the_download_pulls_nothing(u3k: Any, env: Env, monkeypatch) -> None:
    from untitled3000.ui.micropython import dialogs

    monkeypatch.setattr(dialogs, "confirm", lambda *a, **k: False)
    env.docker(image=False, lines=GREEN)
    u3k.run_command("micropython.run_tests")
    assert pump(env.done, timeout=20)
    assert "image was not downloaded" in env.status()
    calls = env.calls.read_text(encoding="utf-8")
    assert '"pull' not in calls


def test_cancel_stops_a_running_run(u3k: Any, env: Env) -> None:
    env.state.write_text(
        json.dumps(
            {
                "responses": {INSPECT: {"stdout": "id\n"}},
                "matches": [
                    {"contains": "--entrypoint", "lines": ["tick"], "forever": True, "delay": 0.05}
                ],
                "calls": str(env.calls),
            }
        ),
        encoding="utf-8",
    )
    u3k.run_command("micropython.run_tests")
    assert pump(
        lambda: env.calls.exists() and "--network" in env.calls.read_text(encoding="utf-8"),
        timeout=30,
    )
    u3k.run_command("micropython.cancel_tests")
    assert env.done() and "cancelled" in env.status()
    assert pump(lambda: '"kill"' in env.calls.read_text(encoding="utf-8"), timeout=10)


def test_run_current_file(u3k: Any, env: Env) -> None:
    u3k.open_files([env.test])
    assert pump(lambda: u3k.active_view() is not None, timeout=10)
    u3k.run_command("micropython.run_test_file")
    assert env.ctl.running
    assert pump(env.done, timeout=30)
    assert pump(lambda: len(env.rows()) == 1, timeout=5)


def test_untrusted_folder_is_refused(u3k: Any, env: Env) -> None:
    u3k.app.trust.store.untrust(env.root)
    u3k.run_command("micropython.run_tests")
    assert not env.ctl.running
    assert svc.junit_path(env.root).exists() is False


def test_a_junit_file_that_cannot_be_written_does_not_fail_the_run(u3k: Any, env: Env) -> None:
    (env.root / ".untitled" / "local").write_text("in the way", encoding="utf-8")
    u3k.run_command("micropython.run_tests")
    assert pump(env.done, timeout=30)
    assert "FAILED" in env.status(), env.status()  # the summary, not an error
    assert pump(lambda: len(env.rows()) == 1, timeout=5)  # Problems kept


def test_a_fatal_report_is_an_error_even_with_a_summary(u3k: Any, env: Env) -> None:
    from untitled3000.core import mpy_unittest as ut
    from untitled3000.ui.micropython.unit_tests import _Run

    errors: list[str] = []
    u3k.show_error = errors.append
    run = _Run(env.root, None)
    env.ctl._run = run
    report = ut.RunReport(
        summary=ut.Summary(1, 0, 0, 0, 1), fatal="output limit reached", exit_code=None
    )
    env.ctl._finished(run, (report, "img", {}), False)
    assert errors and "output limit reached" in errors[0]
    assert "OK" not in env.status() and not env.ctl.running


def test_run_test_file_refuses_odd_names(u3k: Any, env: Env, tmp_path: Path) -> None:
    errors: list[str] = []
    u3k.show_error = errors.append
    env.ctl.run_file(env.root / "tests" / "test.v2.py")
    env.ctl.run_file(env.root / "tests" / "notes.txt")
    assert len(errors) == 2 and "dot" in errors[0] and "not a .py" in errors[1]
    assert not env.ctl.running


def test_the_run_uses_the_active_target_it_started_on(u3k: Any, tmp_path: Path) -> None:
    env = Env(
        u3k,
        tmp_path,
        [{"name": "esp", "sync_root": "esp"}, {"name": "pico", "sync_root": "pico"}],
    )
    br = u3k.micropython
    br.refresh_board()
    assert pump(lambda: br._project_section is not None)
    u3k.run_command("micropython.select_target", {"name": "pico"})
    assert pump(lambda: br.active_target_name() == "pico")
    u3k.run_command("micropython.run_tests")
    assert env.ctl.running
    # the run keeps its target even when another one is picked while it works
    u3k.run_command("micropython.select_target", {"name": "esp"})
    assert pump(env.done, timeout=30)
    runs = [
        json.loads(x)["args"]
        for x in env.calls.read_text(encoding="utf-8").splitlines()
        if "--entrypoint" in x
    ]
    assert runs, "no container run"
    args = runs[0]
    assert args[args.index("-w") + 1].endswith("/pico"), args
