"""Debug adapters for PHP and Node.js: the editor's own bridges (``bridges/``), started as
``<editor interpreter> -m untitled3000.services.dap.bridges.<name>`` over stdio — nothing to
install besides the runtime itself (and Xdebug for PHP).

* ``"type": "php"`` — Xdebug 3 (:mod:`~untitled3000.services.dap.bridges.php`). ``launch``
  with ``program`` runs a script with ``php`` (``debug.php_path`` / the launch key
  ``runtimeExecutable``, else ``PATH``); without ``program`` it listens for Xdebug on
  ``port`` (9003): web requests, ``bin/console``, a container.
* ``"type": "node"`` — the V8 inspector (:mod:`~untitled3000.services.dap.bridges.node`).
  ``launch`` runs ``program`` with ``node`` (``debug.node_path`` / ``runtimeExecutable``,
  else ``PATH``); ``attach`` connects to ``node --inspect`` at ``host`` : ``port`` (9229).

Launch configuration keys we interpret: ``program``, ``args``, ``cwd``, ``env`` (``null``
removes a variable), ``stopOnEntry``, ``port``, ``runtimeExecutable``, ``runtimeArgs``; PHP
also ``hostname`` (the interface to listen on, ``127.0.0.1``), ``pathMappings``
(``{"/var/www/html": "${workspaceFolder}"}`` or ``[{"remoteRoot": …, "localRoot": …}]``) and
``xdebugSettings`` (``max_children``, ``max_data``, ``max_depth``). Everything else goes to
the bridge unchanged.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from typing import Any

from untitled3000.core import toolchain
from untitled3000.core.launch import LaunchConfig, LaunchError
from untitled3000.services.dap.adapters import (
    AdapterCommand,
    PreparedLaunch,
    ProjectContext,
    bundle_pycache_env,
    normalize_path_mappings,
)
from untitled3000.services.dap.config import DebugSettings

BRIDGE_PACKAGE = "untitled3000.services.dap.bridges"
# keys of LaunchConfig.extra that are ours, never sent to the bridge as they are
_OWN_KEYS = frozenset({"runtimeExecutable"})


class _BridgeAdapter:
    type: str
    adapter_id: str
    label: str
    runtime: str  # the program that runs the debuggee
    setting: str  # DebugSettings field with its configured path
    install_hint: str

    @property
    def module(self) -> str:
        return f"{BRIDGE_PACKAGE}.{self.type}"

    def command(self) -> AdapterCommand:
        # An installed build answers ``<editor exe> -m <bridge module>`` itself: see
        # ``untitled3000.__main__.python_module_request``.
        return AdapterCommand(
            (sys.executable, "-m", self.module), env=bundle_pycache_env(os.environ)
        )

    def find_runtime(
        self, config: LaunchConfig, settings: DebugSettings, project: ProjectContext
    ) -> str:
        configured = config.extra.get("runtimeExecutable") or getattr(settings, self.setting)
        if configured is not None and not isinstance(configured, str):
            raise LaunchError('"runtimeExecutable" must be a string', config=config.name)
        exe = toolchain.find_program(
            self.runtime,
            configured=configured or None,
            root=project.root,
            search_path=project.search_path,
        )
        if exe is None:
            if configured:
                msg = (
                    f"{self.label}: {configured} not found "
                    f"(debug.{self.setting} / runtimeExecutable)"
                )
            else:
                msg = f"{self.runtime} not found: {self.install_hint}"
            raise LaunchError(msg, config=config.name)
        return exe

    def _arguments(self, config: LaunchConfig, settings: DebugSettings) -> dict[str, Any]:
        args: dict[str, Any] = {
            "name": config.name,
            "type": self.type,
            "request": config.request,
            **{k: v for k, v in config.extra.items() if k not in _OWN_KEYS},
        }
        runtime_args = args.get("runtimeArgs")
        if runtime_args is not None and (
            not isinstance(runtime_args, list) or not all(isinstance(a, str) for a in runtime_args)
        ):
            raise LaunchError('"runtimeArgs" must be a list of strings', config=config.name)
        if config.port is not None:
            args["port"] = config.port
        if config.env:
            args["env"] = dict(config.env)
        args["stopOnEntry"] = (
            settings.stop_on_entry if config.stop_on_entry is None else config.stop_on_entry
        )
        return args

    def _program(
        self,
        args: dict[str, Any],
        config: LaunchConfig,
        settings: DebugSettings,
        project: ProjectContext,
    ) -> str:
        """Fill in what running ``config.program`` takes; returns the runtime's path."""
        program = config.program or ""
        if not os.path.isfile(program):
            raise LaunchError(f"program not found: {program}", config=config.name)
        exe = self.find_runtime(config, settings, project)
        args["program"] = program
        args["args"] = list(config.args)
        args["runtimeExecutable"] = exe
        args["cwd"] = config.cwd or (
            str(project.root) if project.root is not None else os.path.dirname(program)
        )
        return exe


class PhpAdapter(_BridgeAdapter):
    type = "php"
    adapter_id = "php"
    label = "PHP (Xdebug)"
    runtime = "php"
    setting = "php_path"
    install_hint = "install PHP with the Xdebug extension or set debug.php_path"

    def prepare(
        self, config: LaunchConfig, settings: DebugSettings, project: ProjectContext
    ) -> PreparedLaunch:
        args = self._arguments(config, settings)
        mappings = args.get("pathMappings")
        if isinstance(mappings, list):
            args["pathMappings"] = normalize_path_mappings(mappings)
        elif isinstance(mappings, Mapping):
            args["pathMappings"] = {
                remote: os.path.normpath(local) if isinstance(local, str) and local else local
                for remote, local in mappings.items()
            }
        elif mappings is not None:
            raise LaunchError(
                '"pathMappings" must be {"/path/on/server": "${workspaceFolder}"}',
                config=config.name,
            )
        if project.root is not None:  # frames outside it (and the mappings) open no tab
            args["projectRoot"] = str(project.root)
        notes: tuple[str, ...] = ()
        if config.program:
            notes = (f"php: {self._program(args, config, settings, project)}",)
        elif config.module or config.args:
            raise LaunchError(
                'a PHP configuration runs "program", or listens for Xdebug without one',
                config=config.name,
            )
        # "launch" for both: the bridge listens either way, a program is only started with it
        return PreparedLaunch(self.command(), "launch", args, None, notes)


class NodeAdapter(_BridgeAdapter):
    type = "node"
    adapter_id = "node"
    label = "Node.js"
    runtime = "node"
    setting = "node_path"
    install_hint = "install Node.js or set debug.node_path"

    def prepare(
        self, config: LaunchConfig, settings: DebugSettings, project: ProjectContext
    ) -> PreparedLaunch:
        args = self._arguments(config, settings)
        if config.request == "attach":
            args["address"] = config.host
            return PreparedLaunch(self.command(), "attach", args)
        if not config.program:
            raise LaunchError('needs "program" (the script to run)', config=config.name)
        exe = self._program(args, config, settings, project)
        return PreparedLaunch(self.command(), "launch", args, None, (f"node: {exe}",))


WEB_ADAPTERS: tuple[PhpAdapter, NodeAdapter] = (PhpAdapter(), NodeAdapter())


def bridge_modules() -> frozenset[str]:
    """The modules an installed build must be able to run with ``-m``."""
    return frozenset(a.module for a in WEB_ADAPTERS)
