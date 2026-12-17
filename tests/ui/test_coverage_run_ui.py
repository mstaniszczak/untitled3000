"""Review: Run Tests with Coverage in a real window (``ui/coverage_run/``): the command, the
Debug Console output, the report on disk, the status bar, cancel, and the refusals (an untrusted
folder, a debug session). The project's Python is a fake (``tests/fake_coverage.py``): no real
suite runs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.fake_coverage import FakeTarget
from tests.ui.conftest import pump, wait_project
from untitled3000.services.review import coverage_run as service
from untitled3000.ui.debug.bridge import DebugBridge

TIMEOUT = 30.0


def enabled(reg: Any, command: str, ctx: Any) -> bool:
    return bool(reg.is_available(reg.get(command), ctx))


class Scenario:
    def __init__(self, frame: Any, tmp_path: Path, mp: pytest.MonkeyPatch, **mode: str) -> None:
        self.frame = frame
        self.root = tmp_path / "proj"
        self.root.mkdir()
        (self.root / "a.py").write_text("x = 1\n", encoding="utf-8")
        frame.workspace.load(self.root)
        wait_project(frame)
        self.target = FakeTarget(tmp_path / "fake", dict(mode))
        self.target.tmp.mkdir()
        mp.setattr(service, "resolve_target", lambda _root: self.target)
        self.errors: list[str] = []
        self.messages: list[str] = []
        mp.setattr(frame, "show_error", self.errors.append)
        real = frame.set_status_message
        mp.setattr(
            frame, "set_status_message", lambda m, t=4.0: (self.messages.append(m), real(m, t))
        )
        self.changed: list[str | None] = []
        frame.app.review_providers.subscribe(self.changed.append)
        self.out = self.root / ".untitled" / "local" / "coverage"

    @property
    def ctl(self) -> Any:
        return self.frame.ext.get("coverage_run")

    @property
    def console(self) -> str:
        return self.frame.debug.panes.console.text()

    def field(self) -> str:
        status = self.frame.ext.status
        return status._texts["coverage_run"]  # pyright: ignore[reportPrivateUsage]

    def run(self) -> None:
        assert self.frame.run_command("review.run_coverage")

    def assert_child_dead(self) -> None:
        """The child process of the fake run (a heartbeat file) stopped with the tree."""
        beat = self.target.tmp / "beat.txt"
        assert beat.exists(), "the child process never started"
        size = beat.stat().st_size
        pump(lambda: False, 0.5)
        assert beat.stat().st_size == size

    def wait_hanging(self) -> None:
        beat = self.target.tmp / "beat.txt"
        assert pump(lambda: "hanging" in self.console and beat.exists(), TIMEOUT), self.console

    def wait_idle(self) -> None:
        assert pump(lambda: not self.ctl.running(), TIMEOUT), self.console


@pytest.fixture
def mp(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    return monkeypatch


def test_a_run_streams_to_the_console_and_makes_the_report(
    u3k: Any, tmp_path: Path, mp: pytest.MonkeyPatch
) -> None:
    sc = Scenario(u3k, tmp_path, mp)
    sc.run()
    assert sc.ctl.running() and sc.field().startswith("Coverage: running")
    sc.wait_idle()
    assert "collected 3 items" in sc.console and "Coverage report made" in sc.console
    assert json.loads((sc.out / "coverage.json").read_text(encoding="utf-8"))["files"] == {}
    assert "started" in json.loads((sc.out / "run.json").read_text(encoding="utf-8"))
    assert sc.field() == ""
    assert any("report of proj made" in m for m in sc.messages)
    assert "coverage" in sc.changed
    assert not sc.errors


def test_failing_tests_still_give_a_report(
    u3k: Any, tmp_path: Path, mp: pytest.MonkeyPatch
) -> None:
    sc = Scenario(u3k, tmp_path, mp, FAKE_RUN_RC="1")
    sc.run()
    sc.wait_idle()
    assert (sc.out / "coverage.json").is_file()
    assert any("some tests failed" in m for m in sc.messages)


def test_cancel_stops_the_run_and_keeps_the_old_report(
    u3k: Any, tmp_path: Path, mp: pytest.MonkeyPatch
) -> None:
    sc = Scenario(u3k, tmp_path, mp, FAKE_HANG="run")
    sc.out.mkdir(parents=True)
    (sc.out / "coverage.json").write_text('{"old": 1}', encoding="utf-8")
    sc.run()
    sc.wait_hanging()
    assert sc.frame.run_command("review.cancel_coverage")
    sc.wait_idle()
    assert "Cancelled" in sc.console
    sc.assert_child_dead()
    assert json.loads((sc.out / "coverage.json").read_text(encoding="utf-8")) == {"old": 1}
    assert sc.field() == "" and "coverage" not in sc.changed
    assert not sc.errors


def test_the_status_field_click_cancels(u3k: Any, tmp_path: Path, mp: pytest.MonkeyPatch) -> None:
    sc = Scenario(u3k, tmp_path, mp, FAKE_HANG="run")
    sc.run()
    assert pump(lambda: "hanging" in sc.console, TIMEOUT)
    field = next(f for f in u3k.ext.status.fields if f.name == "coverage_run")
    assert field.on_click is not None
    field.on_click(None)  # type: ignore[arg-type]
    sc.wait_idle()
    assert "Cancelled" in sc.console


def test_a_second_run_in_the_same_project_is_refused(
    u3k: Any, tmp_path: Path, mp: pytest.MonkeyPatch
) -> None:
    sc = Scenario(u3k, tmp_path, mp, FAKE_HANG="run")
    sc.run()
    assert pump(lambda: "hanging" in sc.console, TIMEOUT)
    sc.run()
    assert any("already running" in m for m in sc.messages)
    sc.ctl.cancel()
    sc.wait_idle()


def test_switching_the_project_away_ends_the_run(
    u3k: Any, tmp_path: Path, mp: pytest.MonkeyPatch
) -> None:
    sc = Scenario(u3k, tmp_path, mp, FAKE_HANG="run")
    sc.run()
    assert pump(lambda: "hanging" in sc.console, TIMEOUT)
    u3k.workspace.switch(None)
    sc.wait_idle()
    assert "Cancelled" in sc.console


def test_a_run_ends_with_its_window(u3k: Any, tmp_path: Path, mp: pytest.MonkeyPatch) -> None:
    sc = Scenario(u3k, tmp_path, mp, FAKE_HANG="run")
    sc.run()
    beat = sc.target.tmp / "beat.txt"
    assert pump(lambda: "hanging" in sc.console and beat.exists(), TIMEOUT)
    ctl = sc.ctl
    u3k.Close(force=True)
    assert not ctl.running()
    sc.assert_child_dead()


def test_not_while_a_debug_session_runs(u3k: Any, tmp_path: Path, mp: pytest.MonkeyPatch) -> None:
    sc = Scenario(u3k, tmp_path, mp)
    mp.setattr(DebugBridge, "alive", property(lambda _self: True))
    sc.run()
    assert not sc.ctl.running()
    assert any("debug session" in e for e in sc.errors)
    assert not (sc.out / "coverage.json").exists()


def test_not_in_an_untrusted_folder(u3k: Any, tmp_path: Path, mp: pytest.MonkeyPatch) -> None:
    sc = Scenario(u3k, tmp_path, mp)
    u3k.app.trust.store.untrust(tmp_path)
    u3k.app.trust.store.untrust(sc.root)
    assert not u3k.app.trust.is_trusted(sc.root)
    sc.run()  # the trust question is answered "no" by the fixture
    assert not sc.ctl.running()
    assert any("not trusted" in e for e in sc.errors)


def test_a_missing_module_is_explained_in_the_console(
    u3k: Any, tmp_path: Path, mp: pytest.MonkeyPatch
) -> None:
    sc = Scenario(u3k, tmp_path, mp, FAKE_PROBE_OUT="coverage pytest")
    sc.run()
    sc.wait_idle()
    assert "pip install coverage pytest" in sc.console
    assert any("not available" in e for e in sc.errors)
    assert not (sc.out / "coverage.json").exists()


def test_a_project_without_python_gets_the_message(
    u3k: Any, tmp_path: Path, mp: pytest.MonkeyPatch
) -> None:
    sc = Scenario(u3k, tmp_path, mp)

    def none(_root: Path) -> Any:
        raise service.CoverageError("No Python found for this project")

    mp.setattr(service, "resolve_target", none)
    sc.run()
    sc.wait_idle()
    assert any("No Python found" in e for e in sc.errors) and "No Python found" in sc.console


def test_the_commands_are_enabled_by_state(
    u3k: Any, tmp_path: Path, mp: pytest.MonkeyPatch
) -> None:
    reg = u3k.app.registry
    ctx = u3k.command_context("test", None)
    assert not enabled(reg, "review.run_coverage", ctx)  # no project
    sc = Scenario(u3k, tmp_path, mp, FAKE_HANG="run")
    ctx = u3k.command_context("test", None)
    assert enabled(reg, "review.run_coverage", ctx)
    assert not enabled(reg, "review.cancel_coverage", ctx)
    sc.run()
    assert enabled(reg, "review.cancel_coverage", u3k.command_context("test", None))
    sc.ctl.cancel()
    sc.wait_idle()
