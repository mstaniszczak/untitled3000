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
import threading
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
TEST_COMMAND_SETTING = "review.coverage_test_command"
CLOSE_WAIT = 2.0  # s the closing window waits for the process tree to be killed
PENDING_LIMIT = 2_000_000  # characters of output waiting for the GUI thread (older: dropped)


class Output:
    """The output of one run on its way to the console: the loop thread appends, the GUI
    thread takes everything that is waiting in one go, so a suite that prints a lot costs one
    posted callback per flush and not one per chunk."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: list[tuple[str, str]] = []
        self._size = 0
        self._dropped = False
        self.scheduled = False

    def add(self, category: str, text: str) -> bool:
        """Queue ``text``; True when the caller must schedule a flush."""
        with self._lock:
            self._items.append((category, text))
            self._size += len(text)
            while self._size > PENDING_LIMIT and len(self._items) > 1:
                self._size -= len(self._items.pop(0)[1])
                self._dropped = True
            first = not self.scheduled
            self.scheduled = True
            return first

    def take(self) -> list[tuple[str, str]]:
        """Everything waiting, neighbours of one category joined."""
        with self._lock:
            items, self._items, self._size = self._items, [], 0
            dropped, self._dropped = self._dropped, False
            self.scheduled = False
        out: list[tuple[str, str]] = [("console", "[... output skipped ...]\n")] if dropped else []
        for cat, text in items:
            if out and out[-1][0] == cat:
                out[-1] = (cat, out[-1][1] + text)
            else:
                out.append((cat, text))
        return out


@dataclass(eq=False)
class Run:
    root: Path
    key: str
    frame: Any
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    future: concurrent.futures.Future[service.Outcome] | None = None
    output: Output = field(default_factory=Output)
    cancelling: bool = False
    over: bool = False  # ended, or its window is closing: nothing may touch the window
    docker: Any = None  # the Docker settings (DockerSettings), read when the run starts
    test_command: Any = "pytest"  # review.coverage_test_command, read when the run starts


_ACTIVE: dict[str, Run] = {}  # path_key(root) → the run (GUI thread only)


def first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else text


class CoverageController:
    """``frame.ext.get("coverage_run")``."""

    def __init__(self, frame: MainFrame) -> None:
        self.frame = frame
        self.closing = False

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
        if not app.trust.is_trusted(root):
            from untitled3000.core.trust import TrustNeeds

            needs = TrustNeeds(programs=("the project's Python and its tests",))
            asked = app.trust.ask_for(frame, root, needs)  # a dialog: the world may move on
            if self.closing or not frame:
                return
            if not asked:
                frame.show_error(
                    "Run Tests with Coverage: this folder is not trusted - Project: Trust This "
                    "Folder lets it start programs"
                )
                return
        # everything below is read after the question above, not before it
        if frame.project_root != root:
            frame.set_status_message("Run Tests with Coverage: the project changed meanwhile")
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
        run = Run(root, key, frame)
        run.test_command = app.settings.get(TEST_COMMAND_SETTING, "pytest")
        run.docker = self._docker()
        _ACTIVE[key] = run
        panes = frame.debug.panes
        panes.console.begin(f"Tests with coverage: {root.name}")
        panes.show("debug_console")
        self._field(f"Coverage: running {root.name}")
        frame.set_status_message(f"Running the tests of {root.name} with coverage...", 6.0)
        run.future = run_async(
            app.runtime,
            app.dispatcher,
            self._work(run, args, app.dispatcher),
            on_done=lambda outcome: self._finished(run, outcome),
            on_error=lambda exc: self._crashed(run, exc),
        )

    async def _work(self, run: Run, args: list[str], dispatcher: Any) -> service.Outcome:
        loop = asyncio.get_running_loop()

        def emit(category: str, text: str) -> None:
            if run.output.add(category, text):
                dispatcher.post(lambda: self._flush(run))

        target = await self._resolve(run, args, loop)
        if target is None or run.stop.is_set():  # cancelled while looking: nothing was started
            return service.Outcome("cancelled")
        target = service.with_test_command(target, run.test_command)  # CoverageError: refused
        out = await loop.run_in_executor(None, service.prepare, run.root)
        emit("console", f"{target.where}\n")
        return await service.run_coverage(target, out, args, emit=emit, stop=run.stop)

    async def _resolve(
        self, run: Run, args: list[str], loop: asyncio.AbstractEventLoop
    ) -> service.Target | None:
        """The target of the run; for a project whose Python is in a container the docker CLI
        is asked (it may hang: a cancel ends the wait). None when cancelled meanwhile."""
        try:
            return await loop.run_in_executor(None, service.resolve_target, run.root)
        except service.DockerRequired:
            pass
        from untitled3000.services.review import coverage_docker

        task = asyncio.ensure_future(
            coverage_docker.resolve_docker_target(run.root, args, run.docker or self._docker())
        )
        stopper = asyncio.ensure_future(run.stop.wait())
        try:
            await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
            if not task.done():
                return None
            return task.result()
        finally:
            stopper.cancel()
            if not task.done():
                task.cancel()

    def _docker(self) -> Any:
        """The Docker settings, read on the GUI thread (``docker.*`` as *Docker: Run Tests*
        sees them; a test's fake docker command wins)."""
        from untitled3000.services.review.coverage_docker import DockerSettings

        app = self.frame.app
        ext = self.frame.ext
        override = ext.get("docker").docker_command if ext.has("docker") else None

        def text(key: str, default: str) -> str:
            return str(app.settings.get(f"docker.{key}", default) or default)

        return DockerSettings(
            docker=override,
            docker_path=text("docker_path", ""),
            run_mode=text("run_mode", "auto"),
            test_command=text("test_command", "pytest"),
        )

    def _flush(self, run: Run) -> None:
        items = run.output.take()
        if run.over or self.closing or not self.frame:
            return
        console = self.frame.debug.panes.console
        for category, text in items:
            console.output(category, text)

    # -- end -----------------------------------------------------------------------------------
    def _end(self, run: Run) -> bool:
        """Forget the run; False when the window is closing or gone (touch nothing)."""
        was_over = run.over
        run.over = True
        if _ACTIVE.get(run.key) is run:
            del _ACTIVE[run.key]
        if was_over or self.closing or not self.frame:
            return False
        if not self.running():
            self._field("")
        return True

    def _finished(self, run: Run, outcome: service.Outcome) -> None:
        if outcome.kind == "report":  # the diff tabs hear of it even when the window goes
            self._notify_report(run)
        if not self._end(run):
            return
        frame = self.frame
        console = frame.debug.panes.console
        for category, text in run.output.take():
            console.output(category, text)
        name = run.root.name
        if outcome.kind == "report":
            how = "the tests passed" if outcome.tests_ok else "some tests failed"
            console.info(f"Coverage report made ({how}).\n")
            if outcome.message:
                console.error(outcome.message + "\n")
            frame.set_status_message(f"Coverage report of {name} made ({how})", 8.0)
        elif outcome.kind == "cancelled":
            console.info("Cancelled; the earlier coverage report is kept.\n")
            frame.set_status_message(f"Coverage run of {name} cancelled", 6.0)
        else:
            console.error(outcome.message + "\n")
            frame.show_error(first_line(outcome.message))

    def _notify_report(self, run: Run) -> None:
        registry = getattr(run.frame.app, "_review_providers", None)
        if registry is not None:
            try:
                registry.changed("coverage")
            except Exception:
                log.exception("coverage: telling the diff tabs failed")

    def _crashed(self, run: Run, exc: BaseException) -> None:
        known = isinstance(exc, service.CoverageError)
        if not known:
            log.error("coverage run failed", exc_info=exc)
        if not self._end(run):
            return
        text = str(exc) if known else f"{type(exc).__name__}: {exc}"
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
        """The window closes: kill the tree of its runs and wait a little until it is. Never
        raises (the window must finish closing); nothing is shown, nothing is asked."""
        self.closing = True
        try:
            runs = self.mine()
            for run in runs:
                run.over = run.cancelling = True
                try:
                    self.frame.app.runtime.call_soon(run.stop.set)
                except Exception:
                    log.debug("cannot stop the coverage run", exc_info=True)
            for run in runs:
                if run.future is not None:
                    try:
                        run.future.result(timeout=CLOSE_WAIT)
                    except BaseException:
                        log.debug("coverage run did not end cleanly", exc_info=True)
                _ACTIVE.pop(run.key, None)
        except Exception:
            log.exception("closing the coverage runs failed")

    def _field(self, text: str) -> None:
        status = self.frame.ext.status
        status.set(STATUS_FIELD, text)
        status.set_tip(STATUS_FIELD, "Click to cancel the coverage run" if text else "")
