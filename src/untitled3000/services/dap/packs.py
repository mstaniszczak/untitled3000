"""Debug adapters of language packs (``contributes.debuggers``, API 1.8.0).

A pack's type gets a :class:`PackAdapter`: the adapter process from the pack's tool command
(``"transport": "stdio"``: DAP over its stdin / stdout; ``"tcp"``: a free port on
``127.0.0.1`` is substituted for ``${port}`` at every start, the process is started and
connected to while it lives — :class:`~.adapters.AdapterServer`). The configuration is sent
as written: every key of it (``core/launch.py`` keeps ``build`` for itself, refuses ``docker``), the
pack's ``default_arguments`` for the keys it lacks (merged when the configuration is read,
so their ``${…}`` variables are substituted with the rest), ``noDebug`` for *Run Without
Debugging*. No interpretation of adapter options. The adapter runs in the project folder
(the editor's own folder without a project).
"""

from __future__ import annotations

import copy
import dataclasses
import os
import socket
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from untitled3000.api.packs import AdapterStart
from untitled3000.core.language_packs import (
    ToolUnavailable,
    fill_run_variables,
    substitute_tool,
)
from untitled3000.core.launch import LaunchConfig, LaunchError
from untitled3000.core.pack_hooks import HOOKS, AdapterPlan, HookFailure, check_adapter_launch
from untitled3000.core.pack_tools import PackDebugger, os_key
from untitled3000.services.dap.adapters import (
    AdapterCommand,
    AdapterServer,
    PreparedLaunch,
    ProjectContext,
)
from untitled3000.services.dap.config import DebugSettings
from untitled3000.services.lsp.client import merged_env
from untitled3000.services.lsp.servers import confine_hook_launch, find_program, resolve_command


def free_port(host: str = "127.0.0.1") -> int:
    """A TCP port nobody listens on right now (the adapter takes it a moment later)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


class PackAdapter:
    def __init__(self, pack: PackDebugger) -> None:
        self.pack = pack
        self.type = pack.spec.type
        self.adapter_id = pack.spec.adapter_id or pack.spec.type
        self.label = pack.spec.label

    def prepare(
        self, config: LaunchConfig, settings: DebugSettings, project: ProjectContext
    ) -> PreparedLaunch:
        spec = self.pack.spec
        try:
            argv = substitute_tool(
                spec.command, os_key(), self.pack.paths, keep=frozenset({"port"})
            )
        except ToolUnavailable as e:
            raise LaunchError(f"{spec.label}: {e}", config=config.name) from None
        port = free_port() if spec.transport == "tcp" else None
        if port is not None:
            argv = fill_run_variables(argv, {"port": str(port)})
        root = project.root or Path(os.getcwd())
        args: dict[str, Any] = dict(config.extra)
        args.update(name=config.name, type=config.type, request=config.request)
        plan = self._hook(config, settings, project, root, tuple(argv), port, args)
        notes: list[str] = []
        if plan is not None:
            refusal, env_changes, confined = confine_hook_launch(
                plan.command, plan.env, project.root, trusted=project.trusted
            )
            if refusal is not None:
                raise LaunchError(f"{spec.label}: {refusal}", config=config.name)
            plan = dataclasses.replace(plan, env=env_changes, notes=(*plan.notes, *confined))
            argv, args = plan.command, plan.arguments
            args.update(name=config.name, type=config.type, request=config.request)
            notes += plan.notes
        resolved = resolve_command(
            list(argv),
            root,
            search_path=project.search_path,
            trusted=project.trusted,
            project_dirs=spec.command.project_dirs,
            extra_dirs=plan.search_dirs if plan is not None else (),
        )
        if resolved is None:
            hint = spec.install_hint or "install it"
            raise LaunchError(f"{spec.label}: {argv[0]} not found — {hint}", config=config.name)
        env = merged_env(os.environ, plan.env) if plan is not None and plan.env else None
        notes.insert(0, f"adapter: {' '.join(resolved)}")
        cwd = str(project.root) if project.root is not None else None  # the project folder
        if port is not None:
            command: AdapterCommand | AdapterServer = AdapterServer(
                tuple(resolved), port, cwd=cwd, env=env
            )
        else:
            command = AdapterCommand(tuple(resolved), cwd=cwd, env=env)
        return PreparedLaunch(command, config.request, args, None, tuple(notes))

    def _hook(
        self,
        config: LaunchConfig,
        settings: DebugSettings,
        project: ProjectContext,
        root: Path,
        argv: tuple[str, ...],
        port: int | None,
        args: dict[str, Any],
    ) -> AdapterPlan | None:
        """The debugger's ``start`` hook (API 1.8.0; blocking, a worker thread)."""
        spec, plugin = self.pack.spec, self.pack.plugin
        ref = spec.hooks.get("start")
        if not ref:
            return None

        def finder(*names: str, extra_dirs: Sequence[str | Path] = ()) -> str | None:
            return find_program(
                names, root, trusted=project.trusted, project_dirs=spec.command.project_dirs,
                extra_dirs=extra_dirs, search_path=project.search_path,
            )  # fmt: skip

        start = AdapterStart(
            type=spec.type,
            label=spec.label,
            plugin=plugin,
            request="attach" if config.request == "attach" else "launch",
            arguments=copy.deepcopy(args),
            command=argv,
            transport=spec.transport,
            port=port,
            root=project.root,
            trusted=project.trusted,
            stop_on_entry=settings.stop_on_entry,
            pack_settings=HOOKS.settings(plugin),
            plugin_dir=Path(self.pack.paths.plugin_dir),
            os=os_key(),
            file=project.file,
            find_program=finder,
        )
        try:
            result = HOOKS.call(plugin, ref, start, point="start")
            return check_adapter_launch(result, start)
        except HookFailure as e:
            raise LaunchError(f"{spec.label}: {e}", config=config.name) from None
