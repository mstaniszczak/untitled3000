"""The window side of the coverage run without a window (``ui/coverage_run/controller.py``):
the order of the checks around the trust question, what a run that ends while its window
closes may touch, ``close()`` that never raises and never waits long. A fake frame, the real
``AsyncRuntime`` and the fake interpreter of ``tests/fake_coverage.py``."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fake_coverage import FakeTarget
from untitled3000.core.async_bridge import AsyncRuntime, ManualDispatcher
from untitled3000.services.review import coverage_run as service
from untitled3000.ui.coverage_run import controller as ctl_mod
from untitled3000.ui.coverage_run.controller import CoverageController


class Console:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def begin(self, name: str) -> None:
        self.calls.append(("begin", name))

    def output(self, category: str, text: str) -> None:
        self.calls.append((category, text))

    def info(self, text: str) -> None:
        self.calls.append(("info", text))

    def error(self, text: str) -> None:
        self.calls.append(("error", text))

    def text(self) -> str:
        return "".join(t for _c, t in self.calls)


class Frame:
    def __init__(self, root: Path, runtime: AsyncRuntime) -> None:
        self.project_root: Path | None = root
        self.console = Console()
        self.errors: list[str] = []
        self.messages: list[str] = []
        self.fields: dict[str, str] = {}
        self.dispatcher = ManualDispatcher()
        self.settings: dict[str, Any] = {}
        self.trusted = True
        self.during_dialog: Any = None
        self.dialog_answer = True
        self.registry_calls: list[str] = []
        self.debug = SimpleNamespace(
            alive=False, panes=SimpleNamespace(console=self.console, show=lambda *_a: None)
        )
        self.ext = SimpleNamespace(
            has=lambda _n: False,
            status=SimpleNamespace(
                set=lambda n, t: self.fields.__setitem__(n, t), set_tip=lambda n, t: None
            ),
        )
        trust = SimpleNamespace(is_trusted=lambda _r: self.trusted, ask_for=self.ask_for)
        self.app = SimpleNamespace(
            settings=SimpleNamespace(get=lambda k, d=None: self.settings.get(k, d)),
            trust=trust,
            runtime=runtime,
            dispatcher=self.dispatcher,
            _review_providers=SimpleNamespace(changed=self.registry_calls.append),
        )

    def ask_for(self, _frame: Any, _root: Path, _needs: Any) -> bool:
        if self.during_dialog is not None:
            self.during_dialog()
        return self.dialog_answer

    def show_error(self, message: str) -> None:
        self.errors.append(message)

    def set_status_message(self, message: str, timeout: float = 4.0) -> None:
        self.messages.append(message)

    def pump(self, until: Any, timeout: float = 30.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.dispatcher.run_pending()
            if until():
                return
            time.sleep(0.01)
        raise AssertionError(f"timeout; console: {self.console.text()}")


@pytest.fixture
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime("u3k-test-cov").start()
    yield rt
    rt.shutdown()


@pytest.fixture(autouse=True)
def clean_active() -> Iterator[None]:
    ctl_mod._ACTIVE.clear()
    yield
    ctl_mod._ACTIVE.clear()


class Setup:
    def __init__(self, tmp_path: Path, runtime: AsyncRuntime, mp: pytest.MonkeyPatch, **mode: str):
        self.root = tmp_path / "proj"
        self.root.mkdir()
        self.frame = Frame(self.root, runtime)
        self.target = FakeTarget(tmp_path / "fake", dict(mode))
        self.target.tmp.mkdir()
        mp.setattr(service, "resolve_target", lambda _r: self.target)
        self.ctl = CoverageController(self.frame)  # pyright: ignore[reportArgumentType]


@pytest.fixture
def setup(tmp_path: Path, runtime: AsyncRuntime, monkeypatch: pytest.MonkeyPatch) -> Any:
    def make(**mode: str) -> Setup:
        return Setup(tmp_path, runtime, monkeypatch, **mode)

    return make


def test_a_run_goes_to_the_console_in_batches(setup: Any) -> None:
    s = setup()
    s.ctl.start()
    s.frame.pump(lambda: not s.ctl.running())
    assert "collected 3 items" in s.frame.console.text()
    assert "Coverage report made" in s.frame.console.text()
    assert s.frame.registry_calls == ["coverage"] and not s.frame.errors
    assert s.frame.fields["coverage_run"] == ""


def test_output_is_joined_and_bounded() -> None:
    out = ctl_mod.Output()
    assert out.add("stdout", "a\n") is True and out.add("stdout", "b\n") is False
    out.add("stderr", "e\n")
    assert out.take() == [("stdout", "a\nb\n"), ("stderr", "e\n")]
    assert out.add("stdout", "x") is True  # taken: the next add schedules again
    out.take()
    out.add("stdout", "x" * (ctl_mod.PENDING_LIMIT + 5))
    out.add("stdout", "tail")
    taken = out.take()
    assert taken[0][1].startswith("[... output skipped") or taken[0][0] == "console"
    assert taken[-1][1].endswith("tail")


# -- the trust question: everything is read after it (7) -------------------------------------------
def test_a_debug_session_started_during_the_question_refuses_the_run(setup: Any) -> None:
    s = setup()
    s.frame.trusted = False

    def during() -> None:
        s.frame.debug.alive = True

    s.frame.during_dialog = during
    s.ctl.start()
    assert not s.ctl.running() and any("debug session" in e for e in s.frame.errors)


def test_a_project_switched_during_the_question_refuses_the_run(setup: Any, tmp_path: Path) -> None:
    s = setup()
    s.frame.trusted = False
    other = tmp_path / "other"
    other.mkdir()

    def during() -> None:
        s.frame.project_root = other

    s.frame.during_dialog = during
    s.ctl.start()
    assert not s.ctl.running() and any("changed meanwhile" in m for m in s.frame.messages)


def test_a_run_started_during_the_question_is_not_doubled(setup: Any) -> None:
    s = setup(FAKE_HANG="run")
    s.frame.trusted = False
    other = CoverageController(s.frame)  # pyright: ignore[reportArgumentType]

    def during() -> None:
        s.frame.trusted = True
        other.start()  # a second window / command got there first

    s.frame.during_dialog = during
    s.ctl.start()
    assert any("already running" in m for m in s.frame.messages)
    s.frame.pump(lambda: "hanging" in s.frame.console.text())
    other.cancel()
    s.frame.pump(lambda: not other.running())


def test_the_setting_is_read_after_the_question(setup: Any) -> None:
    s = setup()
    s.frame.trusted = False
    s.frame.during_dialog = lambda: s.frame.settings.update({"review.coverage_command": "-x"})
    s.ctl.start()
    assert not s.ctl.running() and any("list of strings" in e for e in s.frame.errors)


def test_untrusted_and_refused(setup: Any) -> None:
    s = setup()
    s.frame.trusted = False
    s.frame.dialog_answer = False
    s.ctl.start()
    assert not s.ctl.running() and any("not trusted" in e for e in s.frame.errors)


# -- a run that ends while the window closes (4) ---------------------------------------------------
def test_nothing_is_touched_after_close(setup: Any, caplog: pytest.LogCaptureFixture) -> None:
    s = setup(FAKE_HANG="run")
    s.ctl.start()
    s.frame.pump(lambda: "hanging" in s.frame.console.text())
    run = next(iter(ctl_mod._ACTIVE.values()))
    s.ctl.close()
    seen = len(s.frame.console.calls)
    errors, messages = len(s.frame.errors), len(s.frame.messages)
    s.ctl._finished(run, service.Outcome("cancelled"))  # pyright: ignore[reportPrivateUsage]
    with caplog.at_level(logging.ERROR):
        s.ctl._crashed(run, RuntimeError("boom"))  # pyright: ignore[reportPrivateUsage]
    s.ctl._flush(run)  # pyright: ignore[reportPrivateUsage]
    assert (len(s.frame.console.calls), len(s.frame.errors), len(s.frame.messages)) == (
        seen,
        errors,
        messages,
    )
    assert "coverage run failed" in caplog.text  # a crash is logged before anything else


def test_a_report_still_tells_the_diff_tabs_when_the_window_closes(setup: Any) -> None:
    s = setup()
    run = ctl_mod.Run(s.root, "k", s.frame)
    ctl_mod._ACTIVE["k"] = run
    s.ctl.closing = True
    s.ctl._finished(run, service.Outcome("report"))  # pyright: ignore[reportPrivateUsage]
    assert s.frame.registry_calls == ["coverage"] and not s.frame.console.calls


# -- close() (5) ----------------------------------------------------------------------------------
def test_close_kills_the_tree_quickly(setup: Any, tmp_path: Path) -> None:
    s = setup(FAKE_HANG="run")
    s.ctl.start()
    beat = tmp_path / "fake" / "beat.txt"
    s.frame.pump(lambda: "hanging" in s.frame.console.text() and beat.exists())
    t0 = time.monotonic()
    s.ctl.close()
    assert time.monotonic() - t0 < service_wait() and not s.ctl.running()
    size = beat.stat().st_size
    time.sleep(0.4)
    assert beat.stat().st_size == size


def service_wait() -> float:
    return ctl_mod.CLOSE_WAIT + 3.0


def test_close_never_raises(setup: Any) -> None:
    s = setup(FAKE_HANG="run")
    s.ctl.start()
    s.frame.pump(lambda: "hanging" in s.frame.console.text())

    def broken(_fn: Any) -> None:
        raise RuntimeError("runtime is gone")

    real = s.frame.app.runtime.call_soon
    s.frame.app.runtime = SimpleNamespace(call_soon=broken)
    s.ctl.close()  # must not raise
    s.frame.app.runtime = SimpleNamespace(call_soon=real)
    run_gone = not s.ctl.running()
    assert run_gone


def test_close_does_not_wait_for_a_run_still_looking_for_its_python(
    setup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup()
    release = threading.Event()
    monkeypatch.setattr(service, "resolve_target", lambda _r: (release.wait(30), s.target)[1])
    monkeypatch.setattr(ctl_mod, "CLOSE_WAIT", 0.3)
    s.ctl.start()
    t0 = time.monotonic()
    s.ctl.close()
    assert time.monotonic() - t0 < 2.0
    release.set()  # the executor thread ends; the run notices the stop and starts nothing
    time.sleep(0.3)
    assert not (s.target.tmp / "calls.log").exists()


def test_json_of_run_is_made(setup: Any) -> None:
    s = setup()
    s.ctl.start()
    s.frame.pump(lambda: not s.ctl.running())
    p = s.root / ".untitled" / "local" / "coverage" / "run.json"
    assert "started" in json.loads(p.read_text(encoding="utf-8"))


def _docker_project(s: Any, mp: pytest.MonkeyPatch, resolver: Any) -> None:
    from untitled3000.services.review import coverage_docker

    def in_a_container(_root: Path) -> Any:
        raise service.DockerRequired("in a container")

    mp.setattr(service, "resolve_target", in_a_container)
    mp.setattr(coverage_docker, "resolve_docker_target", resolver)


def test_a_docker_project_is_resolved_with_the_docker_settings(
    setup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup()
    s.frame.settings.update(
        {
            "review.coverage_command": ["-x"],
            "docker.run_mode": "run",
            "docker.test_command": "pytest -q",
            "docker.docker_path": "/opt/docker",
        }
    )
    seen: list[Any] = []

    async def resolver(root: Path, extra: list[str], settings: Any) -> Any:
        seen.append((root, extra, settings))
        return s.target

    _docker_project(s, monkeypatch, resolver)
    s.ctl.start()
    s.frame.pump(lambda: not s.ctl.running())
    root, extra, settings = seen[0]
    assert (root, extra) == (s.root, ["-x"])
    assert (settings.run_mode, settings.test_command, settings.docker_path) == (
        "run",
        "pytest -q",
        "/opt/docker",
    )
    assert "Coverage report made" in s.frame.console.text()


def test_a_docker_message_is_shown_like_any_other(
    setup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup()

    async def resolver(*_a: Any) -> Any:
        raise service.CoverageError("Docker does not answer: engine down")

    _docker_project(s, monkeypatch, resolver)
    s.ctl.start()
    s.frame.pump(lambda: not s.ctl.running())
    assert s.frame.errors == ["Docker does not answer: engine down"]


def test_cancel_ends_the_wait_for_docker(setup: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    s = setup()
    started, ended = threading.Event(), threading.Event()

    async def resolver(*_a: Any) -> Any:
        import asyncio

        started.set()
        try:
            await asyncio.sleep(60)  # docker that does not answer
        finally:
            ended.set()

    _docker_project(s, monkeypatch, resolver)
    s.ctl.start()
    assert started.wait(10)
    assert s.ctl.cancel()
    s.frame.pump(lambda: not s.ctl.running(), timeout=10)
    assert ended.wait(5)  # the pending docker call was cancelled, not left behind
    assert "cancelled" in " ".join(s.frame.messages).lower()


# -- the test command of this machine / WSL (review.coverage_test_command) -------------------------
def test_the_test_command_setting_is_given_to_the_target(
    setup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup()
    s.frame.settings["review.coverage_test_command"] = "python manage.py test"
    seen: list[Any] = []

    def apply(target: Any, value: Any) -> Any:
        seen.append(value)
        return target

    monkeypatch.setattr(service, "with_test_command", apply)
    s.ctl.start()
    s.frame.settings["review.coverage_test_command"] = "changed while running"  # read at the start
    s.frame.pump(lambda: not s.ctl.running())
    assert seen == ["python manage.py test"] and not s.frame.errors


def test_the_default_test_command_is_pytest(setup: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    s = setup()
    seen: list[Any] = []
    monkeypatch.setattr(service, "with_test_command", lambda t, v: (seen.append(v), t)[1])
    s.ctl.start()
    s.frame.pump(lambda: not s.ctl.running())
    assert seen == ["pytest"]


def test_a_refused_test_command_starts_nothing(setup: Any) -> None:
    s = setup()
    s.target = service.LocalTarget("python", None, {})  # not the fake: the command is judged
    s.frame.settings["review.coverage_test_command"] = "make test"
    s.ctl.start()
    s.frame.pump(lambda: not s.ctl.running())
    assert any("review.coverage_test_command" in e and "Possible:" in e for e in s.frame.errors)
    assert not s.frame.registry_calls and "collected" not in s.frame.console.text()
