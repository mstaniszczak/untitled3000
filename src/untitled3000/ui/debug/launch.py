"""Starting a session: launch.json, the picker, trust, Docker, plugin starts, panes."""

from __future__ import annotations

import dataclasses
import functools
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import run_async
from untitled3000.ui.debug import dialogs
from untitled3000.ui.debug.model import (
    PANES,
    launch_error_text,
    order_configs,
    start_error_text,
)
from untitled3000.ui.deferred import post_alive

if TYPE_CHECKING:
    from untitled3000.core.launch import LaunchConfig, LaunchFile, LaunchVariables
    from untitled3000.ui.editor.view import EditorView

from untitled3000.ui.debug.host import (
    DOCKER_KEY,
    BridgeHost,
    Waiter,
    when_done,
)

log = logging.getLogger(__name__)


class _Shown:
    """``_launch(root=…)`` default: the project the window shows."""


_SHOWN = _Shown()


def _shown_path(path: str, root: Path | None) -> str:
    """``path`` relative to the project when inside it (for messages)."""
    if root is None:
        return path
    try:
        rel = os.path.relpath(path, root)
    except ValueError:  # another drive
        return path
    return path if rel.startswith("..") else rel


class LaunchMixin(BridgeHost):
    """Session start of the debugger bridge."""

    # == launching ===========================================================================
    def start(self, *, name: str | None = None, pick: bool = False, no_debug: bool = False) -> None:
        """F5: continue when stopped; otherwise start the last used (or a picked)
        configuration of the project's launch.json (built-in defaults without one)."""
        if self.alive:
            if self.stopped and name is None and not pick and not no_debug:
                self.continue_()
                return
            if self.life.starting:
                return
            if self.sstate == "running" and name is None and not pick and not no_debug:
                self.frame.set_status_message(
                    "The program is running (F6 pauses it)"
                    if self.pauseable
                    else "The program is running"
                )
                return
            if not dialogs.confirm(
                self.frame, f'"{self.sname}" is running. Stop it and start again?', action="Stop"
            ):
                return
            self._after_end = functools.partial(self.start, name=name, pick=pick, no_debug=no_debug)
            self.stop()
            return
        root = self.frame.project_root
        active = self.frame.active_view()
        language = active.buffer.syntax if active is not None else None  # packs' templates
        file = str(active.buffer.path) if active is not None and active.buffer.path else None
        trusted = root is not None and self.app.trust.is_trusted(root)  # templates hooks

        def load() -> tuple[LaunchFile, Any]:
            from untitled3000.core.launch import load_launch_file
            from untitled3000.core.project import Project
            from untitled3000.services.dap import DebugManager

            if root is None:
                from untitled3000.core.launch import LaunchFile, default_configs

                configs = default_configs(None, language, trusted=trusted, file=file)
                return LaunchFile(configs), None
            project = Project.open(root)
            lf = load_launch_file(
                project.launch_path,
                root=root,
                known_types=DebugManager.known_types(),
                language=language,
                trusted=trusted,
                file=file,
            )
            return lf, project.config.python

        async def work() -> tuple[LaunchFile, Any]:
            import asyncio

            return await asyncio.get_running_loop().run_in_executor(None, load)

        def loaded(result: tuple[LaunchFile, Any]) -> None:
            if self.closed or not self.frame:
                return
            lf, python = result
            self._choose(lf, python, name=name, pick=pick, no_debug=no_debug)

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            work(),
            on_done=loaded,
            on_error=lambda e: self.frame.show_error(f"Debug: cannot read launch.json: {e}"),
        )

    def _choose(
        self, lf: LaunchFile, python: Any, *, name: str | None, pick: bool, no_debug: bool
    ) -> None:
        configs = list(lf.configs)
        if lf.errors:
            n = len(lf.errors)
            self.frame.show_error(
                f"launch.json: {n} problem{'s' if n != 1 else ''} — "
                f"{launch_error_text(lf.errors[0])}"
            )
            if not configs:
                self.show_launch_errors(lf)
                return
        if name is not None:
            cfg = lf.get(name)
            if cfg is None:
                self.frame.show_error(f'Debug: no launch configuration named "{name}"')
                return
            self._launch(cfg, python, no_debug=no_debug)
            return
        last = self.state.last_config
        if not pick and last is not None and lf.get(last) is not None:
            self._launch(lf.get(last), python, no_debug=no_debug)  # type: ignore[arg-type]
            return
        if not pick and len(configs) == 1:
            self._launch(configs[0], python, no_debug=no_debug)
            return
        self._pick(lf, python, no_debug=no_debug)

    def _pick(self, lf: LaunchFile, python: Any, *, no_debug: bool) -> None:
        from untitled3000.ui.palette import QuickItem

        items = [
            QuickItem(c.name, c.summary(), ("config", c))
            for c in order_configs(lf.configs, self.state.last_config)
        ]
        if lf.errors:
            items.append(
                QuickItem(
                    f"⚠ Show the problems in launch.json ({len(lf.errors)})", "", ("errors", lf)
                )
            )
        items.append(
            QuickItem(
                "Open launch.json" if lf.exists else "Create launch.json…",
                ".untitled/launch.json",
                ("open", None),
            )
        )

        def chosen(it: QuickItem) -> None:
            kind, payload = it.payload
            if kind == "config":
                post_alive(
                    self.app.dispatcher,
                    self.frame,
                    self._launch,
                    payload,
                    python,
                    no_debug=no_debug,
                )
            elif kind == "errors":
                post_alive(self.app.dispatcher, self.frame, self.show_launch_errors, payload)
            else:
                post_alive(self.app.dispatcher, self.frame, self.open_launch_json)

        verb = "run" if no_debug else "debug"
        self.frame.quick_panel().show(
            items, chosen, placeholder=f"Select a launch configuration to {verb}…"
        )

    def show_launch_errors(self, lf: LaunchFile) -> None:
        if not lf.errors:
            return
        path = lf.path or ".untitled/launch.json"
        idx = dialogs.launch_errors(self.frame, path, [launch_error_text(e) for e in lf.errors])
        if idx is None:
            return
        err = lf.errors[idx]
        self.open_at_char(Path(path), (err.line or 1) - 1, (err.col or 1) - 1)

    def open_at_char(self, path: Path, line: int, col: int) -> None:
        """Open ``path`` with the caret at 0-based ``line`` / character column ``col``."""

        def arrived(view: EditorView) -> None:
            ln = max(0, min(line, view.GetLineCount() - 1))
            text = view.GetLine(ln)
            pos = view.PositionFromLine(ln) + len(text[: max(0, col)].encode("utf-8"))
            pos = min(pos, view.GetLineEndPosition(ln))
            view.EnsureVisibleEnforcePolicy(ln)
            view.set_selections([(pos, pos)])
            view.VerticalCentreCaret()

        self.frame.open_file(path, then=arrived)

    def open_launch_json(self) -> None:
        """Open ``.untitled/launch.json`` (created from the built-in configurations first)."""
        root = self.frame.project_root
        if root is None:
            self.frame.show_error("Open a folder first: launch configurations belong to a project")
            return
        from untitled3000.core.project import CONFIG_DIR, LAUNCH_FILE

        path = root / CONFIG_DIR / LAUNCH_FILE
        active = self.frame.active_view()
        language = active.buffer.syntax if active is not None else None  # packs' templates
        file = str(active.buffer.path) if active is not None and active.buffer.path else None
        trusted = self.app.trust.is_trusted(root)

        def create() -> bool:
            if path.exists():
                return False
            from untitled3000.core.launch import starter_text

            path.parent.mkdir(parents=True, exist_ok=True)
            text = starter_text(root, language, trusted=trusted, file=file)
            path.write_bytes(text.encode("utf-8"))
            return True

        async def work() -> bool:
            import asyncio

            return await asyncio.get_running_loop().run_in_executor(None, create)

        def done(created: bool) -> None:
            if created:
                self.frame.set_status_message("Created .untitled/launch.json")
            self.frame.open_file(path)

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            work(),
            on_done=done,
            on_error=lambda e: self.frame.show_error(f"Cannot create {path}: {e}"),
        )

    def launch_config(
        self,
        config: LaunchConfig,
        *,
        variables: LaunchVariables | None = None,
        root: Path | _Shown | None = _SHOWN,
    ) -> bool:
        """Start ``config`` with the project's usual start (Debug UI, save-before-start,
        a ``"docker"`` block): the entry point for the Docker debug controller, which
        restarts and relaunches sessions. Arguments and result as ``_launch`` (the Python
        interpreter is picked there)."""
        return self._launch(config, None, variables=variables, root=root)

    def _launch(
        self,
        config: LaunchConfig,
        python: Any,
        *,
        no_debug: bool = False,
        variables: LaunchVariables | None = None,
        root: Path | _Shown | None = _SHOWN,
    ) -> bool:
        """Start ``config``; ``variables`` given (a restart of a Docker session, a plugin's
        start): no input prompts, those values. ``root``: the project the session belongs
        to (default: the shown one; a Docker restart passes the one it started in). False
        when it gave up before starting (a session runs, the window closes, the user
        cancelled, saving failed)."""
        from untitled3000.core.launch import LaunchVariables

        if self.alive or self.closed:
            return False
        frame = self.frame
        if isinstance(root, _Shown):
            root = frame.project_root
        if root is not None and not self.app.trust.is_trusted(root):
            # a debug session runs what the folder chooses (launch.json, its build step,
            # the project's interpreter): only in a trusted folder (ui/trust.py)
            from untitled3000.core.trust import TrustNeeds

            if not self.app.trust.ask_for(frame, root, TrustNeeds(launch=True)):
                frame.show_error(
                    "Debug: this folder is not trusted — Project: Trust This Folder lets "
                    "it start programs"
                )
                return False
        if variables is None:
            view = frame.active_view()
            file = view.buffer.path if view is not None else None
            if config.needs_file and file is None:
                frame.show_error(
                    f'"{config.name}" debugs the active tab\'s file: open (and save) one'
                )
                return False
            inputs: dict[str, str] = {}
            for inp in config.inputs:
                value = dialogs.ask_text(
                    frame, inp.description or inp.id, inp.default, title=config.name
                )
                if value is None:
                    return False
                inputs[inp.id] = value
            variables = LaunchVariables(
                workspace_folder=str(root) if root is not None else None,
                file=str(file) if file is not None else None,
                inputs=inputs,
            )
        if self.setting("save_before_start", True):
            for v in frame.views():
                if (
                    v.dirty
                    and v.buffer.path is not None
                    and not frame.save_view(v, sync=True, reason="auto")
                ):
                    return False
        if no_debug:
            config = dataclasses.replace(config, extra={**config.extra, "noDebug": True})
        self.sconfig = config
        self.life.relaunching()  # (a Docker restart starts its session here)
        self._spd, self._sroot = self._state_for(root), root
        if self._start_waiter is None:  # a plugin's configuration is not "the last used"
            self._spd.last_config = config.name
        from untitled3000.services.dap import settings_from

        m = self.manager
        m.configure(settings=settings_from(self.app.settings.get), root=root, project_python=python)
        self._flush_send()
        if self._spd is not self.state:  # a Docker restart of a project not shown
            self._sync_store(m, self._spd.store)
            self._resync = True  # back to the shown project's breakpoints at the end
        self._reset_session(config.name)
        self.life.begin()
        self.panes.console.begin(f"{config.name}" + (" (without debugging)" if no_debug else ""))
        self._open_panes()
        self._update_status()
        docker = self.docker_debug if DOCKER_KEY in config.extra else None
        if DOCKER_KEY in config.extra and docker is None:
            from untitled3000.core.launch import LaunchError

            self._start_failed(LaunchError("Docker debugging is not available in this window"))
            return True
        if docker is not None:  # start the container under debugpy first, then attach
            launch_vars = variables
            docker.prepare(
                config,
                variables,
                ready=lambda cfg: self._start_session(cfg, launch_vars),
                failed=self._start_failed,
                root=root,
            )
            return True
        self._start_session(config, variables)
        return True

    def start_config(
        self,
        config: LaunchConfig,
        *,
        ready: Callable[[int], None],
        failed: Callable[[BaseException], None],
    ) -> None:
        """Start a plugin's ``config`` (Plugin API 1.3.0) like a configuration the user
        picked — the Debug UI, ``debug.save_before_start``, a ``"docker"`` block — but
        without the picker or input prompts (``${file…}`` = the active tab's file).
        ``ready(session id)`` once the session runs (or stopped on entry), else
        ``failed(exception)``: a session already runs in this window, the start failed."""
        from untitled3000.core.launch import LaunchError, LaunchVariables

        busy = "is running in this window: stop it first"
        if self.closed or not self.frame:
            failed(LaunchError("the window is closing"))
            return
        if self.alive or self._start_waiter is not None:
            failed(LaunchError(f'"{self.sname}" {busy}'))
            return
        root = self.frame.project_root

        def load() -> Any:
            if root is None:
                return None
            from untitled3000.core.project import Project

            return Project.open(root).config.python

        async def work() -> Any:
            import asyncio

            return await asyncio.get_running_loop().run_in_executor(None, load)

        def loaded(python: Any) -> None:
            if self.closed or not self.frame:
                failed(LaunchError("the window is closing"))
                return
            if self.alive or self._start_waiter is not None:
                failed(LaunchError(f'"{self.sname}" {busy}'))
                return
            view = self.frame.active_view()
            file = view.buffer.path if view is not None else None
            if config.needs_file and file is None:
                failed(LaunchError("${file} needs an active tab with a file", config=config.name))
                return
            variables = LaunchVariables(
                workspace_folder=str(root) if root is not None else None,
                file=str(file) if file is not None else None,
            )
            self._start_waiter = (ready, failed)
            if not self._launch(config, python, variables=variables):
                self._start_waiter = None
                failed(LaunchError("the session did not start (saving a file failed?)"))

        run_async(self.app.runtime, self.app.dispatcher, work(), on_done=loaded, on_error=failed)

    def _waiter(self) -> Waiter | None:
        waiter, self._start_waiter = self._start_waiter, None
        return waiter

    @property
    def docker_debug(self) -> Any:
        """The window's Docker debug controller (``ui/docker_debug``), if installed."""
        ext = self.frame.ext
        return ext.get("docker_debug") if ext.has("docker_debug") else None

    def _start_session(self, config: LaunchConfig, variables: LaunchVariables) -> None:
        if not self.life.open or self.closed:
            return  # stopped while the container was starting
        self._check_mappings(config, variables)
        folder = variables.workspace_folder
        trusted = folder is not None and self.app.trust.is_trusted(Path(folder))
        fut = self.manager.start(config, variables, trusted=trusted)

        def started(sid: int) -> None:
            self.life.start_answered()
            if self.sid is None:
                self.sid = sid
            self._update_status()
            waiter = self._waiter()
            if waiter is not None:
                waiter[0](sid)

        when_done(self.app.dispatcher, fut, started, self._start_failed)

    def _start_failed(self, exc: BaseException) -> None:
        self.life.start_answered()
        waiter = self._waiter()
        if waiter is not None:
            waiter[1](exc)
        if not self.life.open:
            return  # the "terminated" event told it already
        msg = start_error_text(exc)
        self.panes.console.error(f"Could not start: {msg}\n")
        self.frame.show_error(f"Debug: {msg}")
        self.sstate = "terminated"
        self._ended()

    def _check_mappings(self, config: LaunchConfig, variables: LaunchVariables) -> None:
        """Attach with ``pathMappings`` (a container, another machine): warn about
        breakpoints in files no ``localRoot`` covers — they can never bind there."""
        if config.request != "attach" or not isinstance(config.extra.get("pathMappings"), list):
            return
        from untitled3000.core.docker_debug import NOT_MOUNTED, unmapped_files
        from untitled3000.core.launch import LaunchError, resolve

        try:
            mappings = resolve(config, variables).extra.get("pathMappings")
        except LaunchError:
            return  # the manager reports the configuration's problem
        if not isinstance(mappings, list):
            return
        snapshot = self.session_store.snapshot()
        files = [p for p, bps in snapshot.items() if any(b.enabled for b in bps)]
        bad = unmapped_files(files, mappings)
        if not bad:
            return
        root = self._sroot
        for path in bad:
            self.panes.console.error(f"{_shown_path(path, root)}: {NOT_MOUNTED}\n")
        n = len(bad)
        self.frame.set_status_message(
            f"{n} file{'s' if n != 1 else ''} with breakpoints {'are' if n != 1 else 'is'} "
            "not mounted into the container: those breakpoints can't bind",
            timeout=10,
        )

    def _reset_session(self, name: str) -> None:
        self.sid = None
        self.sname = name
        self.sstate = "initializing"
        self.stop_reason = ""
        self.exit_code = None
        self.threads = []
        self.frames = {}
        self.frames_total = {}
        self.current_frame = None
        self.current_thread = None
        self.stopped_thread = None
        self.exec_mark = self.frame_mark = None
        self._gen += 1
        # container sources of an earlier session may be stale (other image, other code)
        self._ref_views.clear()
        self._library_notes.clear()

    def _open_panes(self) -> None:
        if not self.setting("open_panes_on_start", True):
            return
        hidden = self.state.hidden_panes
        wanted = [n for n in PANES if n not in hidden]
        if not wanted:
            return
        pm = self.frame.panes
        changed = False
        for n in wanted:
            p = pm.pane(n)
            if p.IsOk() and not p.IsShown():
                p.Show(True)
                changed = True
        if changed:
            pm.update()
            self.frame.after_layout_change()

    def _on_pane_close(self, evt: Any) -> None:
        evt.Skip()
        pane = evt.GetPane()
        name = pane.name if pane is not None else ""
        if name in PANES and self.alive:
            self.state.hidden_panes.add(name)

    def pane_toggled(self, name: str, shown: bool) -> None:
        """A debug pane was shown / hidden with a command (remembered for the next start)."""
        if shown:
            self.state.hidden_panes.discard(name)
        elif self.alive:
            self.state.hidden_panes.add(name)
