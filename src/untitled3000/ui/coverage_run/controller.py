"""The window's coverage run (``review.run_coverage`` / ``review.cancel_coverage``): the checks
before a start, the Debug Console output, the status field, the end of a run.

The work is :mod:`untitled3000.services.review.coverage_run` (wx-free); this module is the
GUI side: it starts it on the ``AsyncRuntime``, brings its output to the Debug Console through
the ``Dispatcher`` and says how it ended in the status bar. One run per project in the whole
process (``_ACTIVE``, keyed by the project's path); a run belongs to the window that started it
and ends when that window closes or switches away from the project.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import run_async
from untitled3000.core.paths import path_key
from untitled3000.services.review import coverage_run as service

if TYPE_CHECKING:
    import concurrent.futures

    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

STATUS_FIELD = "coverage_run"
SETTING = "review.coverage_command"
CLOSE_WAIT = 8.0  # s the closing window waits for the process tree to be killed


@dataclass(eq=False)
class Run:
    root: Path
    key: str
    frame: Any
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    future: concurrent.futures.Future[service.Outcome] | None = None
    cancelling: bool = False
    over: bool = False


_ACTIVE: dict[str, Run] = {}  # path_key(root) → the run (GUI thread only)


def first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else text


class CoverageController:
    """``frame.ext.get("coverage_run")``."""

    def __init__(self, frame: MainFrame) -> None:
        self.frame = frame

    # -- state ---------------------------------------------------------------------------------
    def mine(self) -> list[Run]:
        return [r for r in _ACTIVE.values() if r.frame is self.frame]

    def running(self) -> bool:
        """A run started by this window is going (what ``review.cancel_coverage`` ends)."""
        return bool(self.mine())

    # -- start ---------------------------------------------------------------------------------
    def start(self) -> None:
        frame = self.frame
        app = frame.app
        root = frame.project_root
        if root is None:
            frame.show_error("Run Tests with Coverage: open a project folder first")
            return
        key = path_key(root)
        if key in _ACTIVE:
            frame.set_status_message("Tests with coverage are already running in this project")
            return
        if frame.debug.alive:
            frame.show_error(
                "Run Tests with Coverage: its output goes to the Debug Console, which belongs "
                "to the running debug session. Stop the session first."
            )
            return
        try:
            args = service.parse_extra_args(app.settings.get(SETTING, []))
        except service.CoverageError as e:
            frame.show_error(str(e))
            return
        if not app.trust.is_trusted(root):
            from untitled3000.core.trust import TrustNeeds

            needs = TrustNeeds(programs=("the project's Python and its tests",))
            if not app.trust.ask_for(frame, root, needs):
                frame.show_error(
                    "Run Tests with Coverage: this folder is not trusted - Project: Trust This "
                    "Folder lets it start programs"
                )
                return
        run = Run(root, key, frame)
        _ACTIVE[key] = run
        panes = frame.debug.panes
        panes.console.begin(f"Tests with coverage: {root.name}")
        panes.show("debug_console")
        self._field(f"Coverage: running {root.name}")
        frame.set_status_message(f"Running the tests of {root.name} with coverage...", 6.0)
        run.future = run_async(
            app.runtime,
            app.dispatcher,
            self._work(run, args),
            on_done=lambda outcome: self._finished(run, outcome),
            on_error=lambda exc: self._crashed(run, exc),
        )

    async def _work(self, run: Run, args: list[str]) -> service.Outcome:
        loop = asyncio.get_running_loop()
        dispatcher = self.frame.app.dispatcher

        def emit(category: str, text: str) -> None:
            dispatcher.post(lambda: self._output(run, category, text))

        target = await loop.run_in_executor(None, service.resolve_target, run.root)
        out = await loop.run_in_executor(None, service.prepare, run.root)
        emit("console", f"{target.where}\n")
        return await service.run_coverage(target, out, args, emit=emit, stop=run.stop)

    def _output(self, run: Run, category: str, text: str) -> None:
        if self.frame and not run.over:
            self.frame.debug.panes.console.output(category, text)

    # -- end -----------------------------------------------------------------------------------
    def _end(self, run: Run) -> bool:
        """Forget the run; False when the window is gone (nothing to show)."""
        run.over = True
        if _ACTIVE.get(run.key) is run:
            del _ACTIVE[run.key]
        if not self.frame:
            return False
        if not self.running():
            self._field("")
        return True

    def _finished(self, run: Run, outcome: service.Outcome) -> None:
        if not self._end(run):
            return
        frame = self.frame
        console = frame.debug.panes.console
        name = run.root.name
        if outcome.kind == "report":
            how = "the tests passed" if outcome.tests_ok else "some tests failed"
            console.info(f"Coverage report made ({how}).\n")
            frame.set_status_message(f"Coverage report of {name} made ({how})", 8.0)
            registry = getattr(frame.app, "_review_providers", None)
            if registry is not None:
                registry.changed("coverage")
        elif outcome.kind == "cancelled":
            console.info("Cancelled; the earlier coverage report is kept.\n")
            frame.set_status_message(f"Coverage run of {name} cancelled", 6.0)
        else:
            console.error(outcome.message + "\n")
            frame.show_error(first_line(outcome.message))

    def _crashed(self, run: Run, exc: BaseException) -> None:
        if not self._end(run):
            return
        if not isinstance(exc, service.CoverageError):
            log.error("coverage run failed", exc_info=exc)
        text = (
            str(exc) if isinstance(exc, service.CoverageError) else f"{type(exc).__name__}: {exc}"
        )
        self.frame.debug.panes.console.error(text + "\n")
        self.frame.show_error(first_line(text))

    # -- cancel / close ------------------------------------------------------------------------
    def cancel(self, root: Path | None = None) -> bool:
        """Stop this window's run (of ``root`` only, when given): the process tree is killed
        and the earlier report stays. False when none runs."""
        runs = [r for r in self.mine() if root is None or r.key == path_key(root)]
        for run in runs:
            if not run.cancelling:
                run.cancelling = True
                self.frame.app.runtime.call_soon(run.stop.set)
                self.frame.set_status_message(f"Cancelling the coverage run of {run.root.name}...")
        return bool(runs)

    def project_parked(self, root: Path | None) -> None:
        """The window switched away from ``root``: its run ends (a project that is not
        shown keeps no process running)."""
        if root is not None:
            self.cancel(root)

    def close(self) -> None:
        """The window closes: kill the tree of its runs and wait (a little) until it is."""
        runs = self.mine()
        for run in runs:
            run.cancelling = True
            self.frame.app.runtime.call_soon(run.stop.set)
        for run in runs:
            run.over = True
            if run.future is not None:
                try:
                    run.future.result(timeout=CLOSE_WAIT)
                except Exception:
                    log.debug("coverage run did not end cleanly", exc_info=True)
            _ACTIVE.pop(run.key, None)

    def _field(self, text: str) -> None:
        status = self.frame.ext.status
        status.set(STATUS_FIELD, text)
        status.set_tip(STATUS_FIELD, "Click to cancel the coverage run" if text else "")
