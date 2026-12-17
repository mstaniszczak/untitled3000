"""Debug adapters by launch configuration ``type``: how to start one, what to send it.

A :class:`DebugAdapter` knows, for a *resolved* :class:`~untitled3000.core.launch.LaunchConfig`
(variables substituted):

* :meth:`~DebugAdapter.prepare` — the adapter process command and the ``launch`` / ``attach``
  arguments (blocking work allowed: it runs in a worker thread);
* ``adapter_id`` — sent as ``initialize.adapterID``.

Built in: ``python`` = debugpy (:class:`PythonAdapter`). For ``launch`` the adapter process
is always ``<editor interpreter> -m debugpy.adapter`` (stdio): the debugpy version shipped
with the editor, whatever the project has. The *debuggee* runs with the project's interpreter
(the ``"python"`` launch argument, see :mod:`~untitled3000.services.dap.python`); debugpy's
launcher injects its own copy, so the project does not need debugpy installed. ``attach``
with ``connect`` talks TCP to the adapter that ``python -m debugpy --listen …`` (or
``debugpy.listen()``) started next to the debuggee (:class:`AdapterSocket`); debugpy's stdio
adapter cannot connect out to it.

C/C++: ``lldb-dap`` and ``gdb`` (:mod:`~untitled3000.services.dap.native`, added on first
use). More adapters: implement the protocol (``adapter_id``, ``prepare``) and
:func:`register_adapter` it; nothing else in the service is language-specific.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from untitled3000.core.launch import LaunchConfig, LaunchError
from untitled3000.core.pack_tools import PACK_DEBUGGERS
from untitled3000.services.dap.config import DebugSettings
from untitled3000.services.dap.python import Interpreter, debuggee_env, resolve_interpreter


@dataclass(frozen=True, slots=True)
class AdapterCommand:
    """Start the adapter as a process and speak DAP over its stdin/stdout."""

    argv: tuple[str, ...]
    cwd: str | None = None
    env: Mapping[str, str] | None = None  # full environment; None = the editor's


@dataclass(frozen=True, slots=True)
class AdapterSocket:
    """Connect to an adapter that is already listening (debugpy's ``--listen``)."""

    host: str
    port: int
    connect_timeout: float = 5.0  # keep retrying while the debuggee is starting up


@dataclass(frozen=True, slots=True)
class AdapterServer:
    """Start the adapter as a process that listens on ``host:port`` (a language pack's
    ``"transport": "tcp"``) and connect to it, retrying only while that process is alive;
    the process belongs to the session like a stdio adapter."""

    argv: tuple[str, ...]
    port: int
    host: str = "127.0.0.1"
    cwd: str | None = None
    env: Mapping[str, str] | None = None
    connect_timeout: float = 10.0


@dataclass(frozen=True, slots=True)
class PreparedLaunch:
    """Everything a :class:`~untitled3000.services.dap.session.DebugSession` needs."""

    command: AdapterCommand | AdapterSocket | AdapterServer
    request: str  # "launch" | "attach"
    arguments: dict[str, Any]
    interpreter: Interpreter | None = None
    notes: tuple[str, ...] = field(default=())  # e.g. which interpreter was picked


@dataclass(frozen=True, slots=True)
class ProjectContext:
    root: Path | None = None
    project_python: Any = None  # project.json "python"
    search_path: str | None = None  # PATH override (tests)
    trusted: bool = False  # the folder is trusted: a pack's project_dirs are searched
    file: str | None = None  # the active tab's file as the session starts (pack hooks)


class DebugAdapter(Protocol):
    type: str
    adapter_id: str
    label: str

    def prepare(
        self, config: LaunchConfig, settings: DebugSettings, project: ProjectContext
    ) -> PreparedLaunch:
        """Blocking; raises :class:`LaunchError` for unusable configurations."""
        ...


def normalize_path_mappings(mappings: list[Any]) -> list[Any]:
    """``pathMappings`` with each ``localRoot`` in the editor's own spelling
    (``${workspaceFolder}/src`` → ``D:\\proj\\src`` on Windows): debugpy matches client paths
    by prefix, so mixed separators would never match a breakpoint path."""
    out: list[Any] = []
    for m in mappings:
        if isinstance(m, Mapping) and isinstance(m.get("localRoot"), str) and m["localRoot"]:
            m = {**m, "localRoot": os.path.normpath(m["localRoot"])}
        out.append(m)
    return out


def bundle_pycache_env(
    base: Mapping[str, str], *, frozen: bool | None = None
) -> dict[str, str] | None:
    """The adapter's environment in an installed build, ``None`` (the editor's) otherwise.

    The adapter starts debugpy's launcher, and that the debuggee, with the *project's*
    Python, importing debugpy and its pydevd from the bundle's plain ``.py`` files. Left
    alone, that Python writes ``__pycache__`` folders into the bundle: inside the signed
    macOS ``.app`` they break its signature seal ("damaged" on the next start); the AppImage
    is read-only, so the files are compiled again on every debug start. Both processes
    inherit the adapter's environment, so ``PYTHONPYCACHEPREFIX`` there sends their bytecode
    (the debugged project's too) to ``<cache>/pycache``. A prefix the user set is kept."""
    if not (getattr(sys, "frozen", False) if frozen is None else frozen):
        return None
    env = dict(base)
    if not env.get("PYTHONPYCACHEPREFIX"):
        from untitled3000.core.paths import cache_dir

        env["PYTHONPYCACHEPREFIX"] = str(cache_dir() / "pycache")
    return env


class PythonAdapter:
    type = "python"
    adapter_id = "debugpy"
    label = "Python (debugpy)"

    def __init__(self, adapter_python: str | None = None) -> None:
        self.adapter_python = adapter_python or sys.executable

    def command(self) -> AdapterCommand:
        # An installed build answers ``<editor exe> -m debugpy.adapter`` itself (it bundles
        # debugpy as plain files): see ``untitled3000.__main__.python_module_request``.
        if self.adapter_python == sys.executable and importlib.util.find_spec("debugpy") is None:
            raise LaunchError("debugpy is not installed in the editor's environment")
        argv = (self.adapter_python, "-m", "debugpy.adapter")
        return AdapterCommand(argv, env=bundle_pycache_env(os.environ))

    def prepare(
        self, config: LaunchConfig, settings: DebugSettings, project: ProjectContext
    ) -> PreparedLaunch:
        common: dict[str, Any] = {
            "name": config.name,
            "type": "python",
            "request": config.request,
            "justMyCode": settings.just_my_code
            if config.just_my_code is None
            else config.just_my_code,
            "showReturnValue": settings.show_return_values,
            "subProcess": False,  # child processes need a client listener (not supported)
        }
        if config.django:
            common["django"] = True
        if config.request == "attach":
            if config.port is None:  # e.g. "processId": a local adapter injects debugpy
                return PreparedLaunch(self.command(), "attach", {**common, **config.extra})
            # "connect": `debugpy --listen` started an adapter inside the debuggee's process
            # tree; we talk to that adapter over TCP (no local adapter process). The debuggee
            # may run on another OS (a container, WSL): "clientOS" tells debugpy how to read
            # our paths in "pathMappings" and breakpoints (without it a Windows client's
            # paths never match inside a Linux container: "file does not exist").
            args = {
                **common,
                "connect": {"host": config.host, "port": config.port},
                "clientOS": "windows" if os.name == "nt" else "unix",
                **config.extra,
            }
            if isinstance(args.get("pathMappings"), list):
                args["pathMappings"] = normalize_path_mappings(args["pathMappings"])
            return PreparedLaunch(AdapterSocket(config.host, config.port), "attach", args)
        command = self.command()
        interp = resolve_interpreter(
            project.root,
            configured=config.python,
            project_python=project.project_python,
            search_path=project.search_path,
        )
        env: dict[str, str | None] = debuggee_env(interp)
        env.update(config.env)
        args = {
            **common,
            "python": [interp.path],
            "console": "internalConsole",
            "redirectOutput": True,
            "stopOnEntry": settings.stop_on_entry
            if config.stop_on_entry is None
            else config.stop_on_entry,
            "args": list(config.args),
            "env": env,
        }
        if config.cwd:
            args["cwd"] = config.cwd
        if config.module:
            args["module"] = config.module
        elif config.program:
            args["program"] = config.program
        elif config.pytest:
            args["module"] = "pytest"
        else:
            raise LaunchError('needs "program" or "module"', config=config.name)
        args.update(config.extra)
        note = f"interpreter: {interp.path} ({interp.source})"
        return PreparedLaunch(command, "launch", args, interp, (note,))


_ADAPTERS: dict[str, DebugAdapter] = {"python": PythonAdapter()}
_native_loaded = False


def _load_native() -> None:
    """Add the C/C++ adapters (``lldb-dap``, ``gdb``: ``native.py``) on first use."""
    global _native_loaded
    if _native_loaded:
        return
    _native_loaded = True
    from untitled3000.services.dap.native import NATIVE_ADAPTERS

    for adapter in NATIVE_ADAPTERS:
        _ADAPTERS.setdefault(adapter.type, adapter)


def register_adapter(adapter: DebugAdapter) -> None:
    """Add (or replace) the adapter for ``adapter.type``."""
    _load_native()
    _ADAPTERS[adapter.type] = adapter


def get_adapter(type_: str) -> DebugAdapter | None:
    """The adapter of a configuration ``type``: a language pack's first (API 1.8.0; it
    replaces the editor's own of that type while the pack is enabled)."""
    _load_native()
    pack = PACK_DEBUGGERS.get(type_)
    if pack is not None:
        from untitled3000.services.dap.packs import PackAdapter

        return PackAdapter(pack)
    return _ADAPTERS.get(type_)


def known_types() -> tuple[str, ...]:
    _load_native()
    return (*_ADAPTERS, *(t for t in PACK_DEBUGGERS.snapshot() if t not in _ADAPTERS))
