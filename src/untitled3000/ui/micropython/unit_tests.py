"""MicroPython: run the project's tests on the unix port, without a board
(``micropython.run_tests`` / ``run_test_file`` / ``cancel_tests``; one controller per window,
``bridge.unit_tests()``).

The work is ``services/micropython/unix_tests.py`` (Docker or a ``micropython`` binary, no
network, the project read-only) and ``core/mpy_unittest.py`` (the results); this is the GUI
side: the trust and image questions, the output in the **Debug Console** (like the coverage
run: it shows the run line by line), the failures as **Problems** rows (the window's shared
diagnostics store of the MicroPython checks, server key
:data:`~untitled3000.services.micropython.unix_tests.PROBLEMS_SERVER`; cleared when the next
run starts) and ``.untitled/local/mpy-tests.xml`` (JUnit).

Nothing runs by itself and nothing is downloaded without a click: the first run fetches
``unittest`` (says so in the output), and a missing Docker image is downloaded only after the
question "Download the MicroPython unix image (about 330 MB)?" is answered yes.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core import mpy_unittest as ut
from untitled3000.core.uris import path_to_uri
from untitled3000.ui.micropython import dialogs

if TYPE_CHECKING:
    import concurrent.futures

    from untitled3000.services.micropython.mip import Http
    from untitled3000.services.micropython.unix_tests import Request
    from untitled3000.ui.micropython.bridge import DeviceBridge

log = logging.getLogger(__name__)

STATUS_PREFIX = "MicroPython tests"
CONSOLE_TITLE = "MicroPython tests"
PENDING_LIMIT = 2_000_000  # characters of output waiting for the GUI thread (older: dropped)


@dataclass(eq=False)
class _Run:
    root: Path
    files: list[Path] | None  # None: the test glob
    lock: threading.Lock = field(default_factory=threading.Lock)
    pending: list[tuple[str, str]] = field(default_factory=list)  # (console category, text)
    future: concurrent.futures.Future[Any] | None = None
    over: bool = False
    size: int = 0  # characters waiting in ``pending``
    dropped: bool = False
    snap: dict[str, Any] = field(default_factory=dict)  # settings + the target the run started on
    label: str = ""  # that target's name when the project has 2+ targets


class UnitTestsController:
    def __init__(self, bridge: DeviceBridge) -> None:
        self.bridge = bridge
        self.http: Http | None = None  # tests inject a fake package site; None = the real one
        self.docker: Sequence[str] | None = None  # tests inject a fake docker command
        self.tools: Path | None = None  # tests: the tools folder (None: the user cache)
        self.emulated: bool | None = None  # tests: force / forbid --platform
        self.token = ""  # tests: a fixed marker token ("": random per run)
        self._run: _Run | None = None

    # ------------------------------------------------------------------ helpers

    @property
    def _frame(self) -> Any:
        return self.bridge.frame

    @property
    def running(self) -> bool:
        return self._run is not None

    def _say(self, text: str, seconds: float = 6.0) -> None:
        self._frame.set_status_message(f"{STATUS_PREFIX}: {text}", seconds)

    def _console(self) -> Any:
        return self._frame.debug.panes.console

    def _post(self, run: _Run, category: str, text: str) -> None:
        """Queue console output from the loop thread; one flush per burst."""
        if run.over:
            return
        with run.lock:
            run.pending.append((category, text))
            run.size += len(text)
            while run.size > PENDING_LIMIT and len(run.pending) > 1:
                run.size -= len(run.pending.pop(0)[1])
                run.dropped = True
        self.bridge.app.dispatcher.post_latest(("mpy-tests", id(run)), lambda: self._flush(run))

    def _flush(self, run: _Run) -> None:
        with run.lock:
            items, run.pending, run.size = run.pending, [], 0
            dropped, run.dropped = run.dropped, False
        if run.over or self.bridge.closed or not self._frame:
            return  # nothing is written after "Cancelled."
        console = self._console()
        if dropped:
            console.output("console", "[... output skipped ...]\n")
        for category, text in items:
            console.output(category, text)

    # ------------------------------------------------------------------ start

    def run_all(self) -> None:
        self._start(None)

    def run_file(self, path: Path | None) -> None:
        if path is None:
            self._frame.show_error(f"{STATUS_PREFIX}: save the file first")
            return
        if path.suffix != ".py":
            self._frame.show_error(f"{STATUS_PREFIX}: {path.name} is not a .py file")
            return
        if "." in path.stem:
            self._frame.show_error(
                f"{STATUS_PREFIX}: {path.name} cannot be imported as a module (the name has a "
                "dot): rename it, e.g. test_v2.py"
            )
            return
        self._start([path])

    def _start(self, files: list[Path] | None) -> None:
        frame = self._frame
        app = self.bridge.app
        root = frame.project_root
        if root is None:
            frame.show_error(f"{STATUS_PREFIX}: open a project folder first")
            return
        if self._run is not None:
            self._say("a run is already going (MicroPython: Cancel Tests stops it)")
            return
        if not app.trust.is_trusted(root):
            from untitled3000.core.trust import TrustNeeds

            needs = TrustNeeds(programs=("the project's tests (MicroPython unix port)",))
            if not app.trust.ask_for(frame, root, needs):
                frame.show_error(
                    f"{STATUS_PREFIX}: this folder is not trusted - Project: Trust This "
                    "Folder lets it start programs"
                )
                return
            if self.bridge.closed or frame.project_root != root:
                return
        if frame.debug.alive:
            frame.show_error(
                f"{STATUS_PREFIX}: the output goes to the Debug Console, which belongs to the "
                "running debug session. Stop the session first."
            )
            return
        bridge = self.bridge
        run = _Run(root, files, snap=bridge._snapshot()[0], label=bridge.target_label())
        self._run = run
        self._clear_problems()
        console = self._console()
        where = f" [{run.label}]" if run.label else ""
        console.begin(f"{CONSOLE_TITLE}: {root.name}{where}")
        frame.debug.panes.show("debug_console")
        self._say(f"running ({run.label})…" if run.label else "running…", 3.0)
        self._launch(run)

    def _launch(self, run: _Run, *, pulled: bool = False) -> None:
        bridge = self.bridge
        snap = run.snap  # the target the run started on, also after an image download
        docker_setting = bridge.app.settings.get("docker.docker_path", "")
        mip_index = bridge.app.settings.get("micropython.mip_index", "")
        docker_cmd = self._docker_command()

        async def go() -> Any:
            return await self._work(run, snap, docker_setting, mip_index, docker_cmd)

        def done(result: Any) -> None:
            self._finished(run, result, pulled)

        def failed(exc: BaseException) -> None:
            self._failed(run, exc)

        run.future = bridge._submit(go(), "tests", done, failed)

    def _docker_command(self) -> Sequence[str] | None:
        if self.docker is not None:
            return self.docker
        ext = self._frame.ext
        return ext.get("docker").docker_command if ext.has("docker") else None

    # ------------------------------------------------------------------ the work (loop thread)

    async def _work(
        self,
        run: _Run,
        snap: dict[str, Any],
        docker_path: Any,
        mip_index: Any,
        docker_cmd: Sequence[str] | None,
    ) -> tuple[ut.RunReport | None, str, dict[Path, list[Any]]]:
        """``(report, image, problems)``: ``report`` None = the image must be downloaded
        first."""
        import asyncio

        from untitled3000.core.mpy_unix import DEFAULT_IMAGE, clean_runner
        from untitled3000.services.docker.cli import configured_cli
        from untitled3000.services.micropython import unix_tests as svc
        from untitled3000.services.micropython.mip import Mip

        bridge = self.bridge
        resolved = await bridge._resolve(snap, run.root)
        st = resolved.settings
        sync_root = resolved.target.local_root(run.root)  # the run's target, captured at start
        files = run.files
        if files is None:
            files = await asyncio.to_thread(svc.discover, run.root, st.test_glob)
        runner = clean_runner(st.unix_runner)
        cli = None
        if runner == "docker":
            cli = configured_cli(
                run.root,
                docker_path=docker_path if isinstance(docker_path, str) else "",
                docker=docker_cmd,
            )
        mip = Mip(http=self.http, index=mip_index if isinstance(mip_index, str) else "")
        if run.label:
            self._post(run, "console", f"Target: {run.label}\n")
        self._post(run, "console", "Preparing the runner…\n")
        downloaded = await svc.prepare_tools(
            mip, self.tools, say=lambda t: self._post(run, "console", t + "\n")
        )
        if downloaded:
            self._post(run, "console", "unittest is in the cache now.\n")
        req: Request = svc.Request(
            project=run.root,
            sync_root=sync_root,
            files=tuple(files),
            runner=runner,
            image=st.unix_image.strip() or DEFAULT_IMAGE,
            command=st.unix_command,
            cli=cli,
            tools=self.tools,
            emulated=self.emulated,
            token=self.token,
            timeout=float(st.test_timeout_s) if st.test_timeout_s > 0 else None,
        )
        where = "Docker" if runner == "docker" else st.unix_command
        self._post(
            run, "console", f"Running {len(files)} test file(s) with MicroPython ({where})…\n"
        )

        def emit(line: ut.ParsedLine) -> None:
            if line.kind == "result" and line.result is not None:
                self._post(run, "console", ut.format_result(line.result) + "\n")
            elif line.kind == "text":
                self._post(run, "stdout", line.text + "\n")
            elif line.kind == "fatal":
                self._post(run, "stderr", line.text + "\n")

        try:
            report = await svc.run_tests(req, emit)
        except svc.ImageMissing as e:
            return None, e.image, {}
        problems = await asyncio.to_thread(svc.problems_for, report.results)
        try:  # the XML is a by-product: a folder that cannot be written does not fail the run
            await asyncio.to_thread(svc.write_junit, run.root, report.results)
        except svc.UnixTestError as e:
            log.warning("mpy-tests.xml not written: %s", e)
            self._post(run, "stderr", f"Warning: the JUnit file was not written: {e}\n")
        return report, req.image, problems

    # ------------------------------------------------------------------ end

    def _end(self, run: _Run) -> bool:
        """Forget the run; False when it was cancelled or the window is gone."""
        was_over = run.over
        run.over = True
        if self._run is run:
            self._run = None
        return not was_over and not self.bridge.closed and bool(self._frame)

    def _finished(
        self,
        run: _Run,
        result: tuple[ut.RunReport | None, str, dict[Path, list[Any]]],
        pulled: bool,
    ) -> None:
        if run.over:
            return
        self._flush(run)
        report, image, problems = result
        if report is None:
            self._ask_pull(run, image, pulled)
            return
        if not self._end(run):
            return
        console = self._console()
        self._show_problems(problems)
        text = ut.format_summary(report)
        if report.fatal:  # a timeout / output limit / missing unittest: never reported as OK
            console.error(f"{report.fatal}\n")
            self._frame.show_error(f"{STATUS_PREFIX}: {report.fatal.splitlines()[0]}")
            return
        if report.summary is None:
            reason = ut.crash_text(report) or f"exit code {report.exit_code}"
            console.error(f"The tests did not finish: {reason}\n")
            self._frame.show_error(f"{STATUS_PREFIX}: did not finish ({reason.splitlines()[0]})")
            return
        if report.ok:
            console.info(text + "\n")
        else:
            console.error(text + "\n")
        self._say(text, 8.0)

    def _failed(self, run: _Run, exc: BaseException) -> None:
        self._flush(run)
        if not self._end(run):
            return
        from untitled3000.services.micropython import MpyError

        text = str(exc) if isinstance(exc, (MpyError, OSError)) else f"{type(exc).__name__}: {exc}"
        if not isinstance(exc, (MpyError, OSError)):
            log.error("running the MicroPython tests failed", exc_info=exc)
        self._console().error(text + "\n")
        self._frame.show_error(f"{STATUS_PREFIX}: {text.splitlines()[0] if text else 'failed'}")

    # ------------------------------------------------------------------ the image

    def _ask_pull(self, run: _Run, image: str, pulled: bool) -> None:
        if pulled:  # it was just downloaded and is still missing: do not loop
            self._failed(run, RuntimeError(f"{image} is still not available after the download"))
            return
        ok = dialogs.confirm(
            self._frame,
            "Download the MicroPython unix image (about 330 MB)?\n\n"
            f"{image}\n\nIt is the official image the tests run in; it is downloaded once "
            "from Docker Hub by Docker. The tests themselves run without network access.",
            action="Download",
        )
        if run.over or self.bridge.closed or not self._frame:
            return
        if not ok:
            self._end(run)
            self._console().info("Cancelled: the image was not downloaded.\n")
            self._say("cancelled (the MicroPython image was not downloaded)")
            return
        self._pull(run, image)

    def _pull(self, run: _Run, image: str) -> None:
        bridge = self.bridge
        docker_setting = bridge.app.settings.get("docker.docker_path", "")
        docker_cmd = self._docker_command()
        self._console().info(f"Downloading {image}…\n")
        self._say("downloading the MicroPython image…", 10.0)

        async def go() -> None:
            from untitled3000.services.docker.cli import configured_cli
            from untitled3000.services.micropython import unix_tests as svc

            cli = configured_cli(
                run.root,
                docker_path=docker_setting if isinstance(docker_setting, str) else "",
                docker=docker_cmd,
            )
            await svc.pull_image(
                cli,
                image,
                lambda t: self._post(run, "console", t + "\n"),
                emulated=self.emulated,
            )

        def done(_r: Any) -> None:
            if run.over:
                return
            self._flush(run)
            self._launch(run, pulled=True)

        run.future = bridge._submit(go(), "tests", done, lambda exc: self._failed(run, exc))

    # ------------------------------------------------------------------ problems

    def _store(self) -> Any:
        pins = self.bridge.pins
        return pins.store if pins is not None else None

    def _clear_problems(self) -> None:
        from untitled3000.services.micropython.unix_tests import PROBLEMS_SERVER

        store = self._store()
        if store is not None:
            store.clear_server(PROBLEMS_SERVER)

    def _show_problems(self, problems: dict[Path, list[Any]]) -> None:
        from untitled3000.services.micropython.unix_tests import PROBLEMS_SERVER

        store = self._store()
        if store is None:
            return
        for path, diags in problems.items():
            store.set(path_to_uri(path), PROBLEMS_SERVER, diags)

    # ------------------------------------------------------------------ cancel / close

    def cancel(self) -> bool:
        """Stop the run (the process tree and the container are killed); False when none runs."""
        run = self._run
        if run is None:
            return False
        if run.future is not None:
            run.future.cancel()
        self._flush(run)  # what was already printed, then nothing more
        self._end(run)
        self._console().info("Cancelled.\n")
        self._say("cancelled")
        return True

    def close(self) -> None:
        run = self._run
        self._run = None
        if run is not None:
            run.over = True
            if run.future is not None:
                run.future.cancel()
