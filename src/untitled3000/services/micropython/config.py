"""The ``"micropython"`` settings section as a typed value (defaults =
``default_settings.jsonc``), with per-project overrides from ``.untitled/project.json``
(``"micropython": {"port": "COM7", "sync_root": "firmware", ...}``)."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from untitled3000.core.mpy_compile import MAX_OPT_LEVEL, MpyCompileOptions
from untitled3000.core.mpy_paths import DevicePathMapper, normpath
from untitled3000.core.mpy_unix import (
    DEFAULT_COMMAND,
    DEFAULT_IMAGE,
    DEFAULT_RUNNER,
    DEFAULT_TEST_GLOB,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MicroPythonSettings:
    port: str = "auto"
    baudrate: int = 115200
    interrupt_on_connect: bool = True
    sync_root: str = ""
    device_root: str = "/"
    sync_exclude: tuple[str, ...] = field(default=())
    sync_delete_remote: bool = False
    run_timeout_s: int = 0
    soft_reset_before_run: bool = False
    reconnect_timeout_s: int = 10
    board: str = ""  # board id / alias for pin checks ("" = detect from the device)
    pin_checks: bool = True  # check GPIO use in files that import machine (squiggles, hover)
    mpy_compile: bool = False  # compile .py to .mpy at sync (mpy-cross, managed environment)
    mpy_exclude: tuple[str, ...] = ("main.py", "boot.py")  # globs (sync root) never compiled
    mpy_opt_level: int = -1  # mpy-cross -O<n> (0-3); -1 = its default
    check_imports: bool = True  # flag imports the board / lib/ / the project cannot satisfy
    unix_runner: str = DEFAULT_RUNNER  # tests without a board: "docker" or "command"
    unix_image: str = DEFAULT_IMAGE  # the micropython/unix image of the docker runner
    unix_command: str = DEFAULT_COMMAND  # the micropython binary of the command runner
    test_glob: str = DEFAULT_TEST_GLOB  # test files, relative to the project
    test_timeout_s: int = 120  # stop a test run after this long (0 = no limit)

    def local_root(self, project_root: str | os.PathLike[str]) -> Path:
        """The local folder mirrored to the board (``sync_root`` relative to the project)."""
        root = Path(project_root)
        if not self.sync_root.strip():
            return root
        sub = Path(self.sync_root.strip())
        return sub if sub.is_absolute() else root / sub

    def mapper(
        self, project_root: str | os.PathLike[str], stdin_path: Path | None = None
    ) -> DevicePathMapper:
        """Board-path ↔ local-file mapping for tracebacks."""
        return DevicePathMapper(
            self.local_root(project_root), normpath(self.device_root or "/"), stdin_path
        )

    @property
    def compile_options(self) -> MpyCompileOptions:
        """The compile settings as one value (the only place that reads the three keys)."""
        level = self.mpy_opt_level if 0 <= self.mpy_opt_level <= MAX_OPT_LEVEL else None
        return MpyCompileOptions(self.mpy_compile, self.mpy_exclude, level)

    @property
    def run_timeout(self) -> float | None:
        return float(self.run_timeout_s) if self.run_timeout_s > 0 else None


#: Keys the project.json ``micropython`` object cannot set: they name a program or an image
#: (machine scope, ``core/settings_scope.py``); a trusted folder sets them in its ``settings``.
_NOT_FROM_PROJECT_OBJECT = frozenset(
    {"unix_runner", "unix_image", "unix_command", "test_timeout_s"}
)

_DEFAULT_EXCLUDES: tuple[str, ...] = (
    ".untitled/",
    ".venv/",
    "venv/",
    ".vscode/",
    ".idea/",
    "typings/",
    "*.pyc",
)


def settings_from(
    get: Callable[[str, Any], Any], project: Mapping[str, Any] | None = None
) -> MicroPythonSettings:
    """Read ``micropython.*`` with ``get(key, default)`` (e.g. ``Settings.get``), then apply
    the project's ``micropython`` object (``Project.config.micropython``). Values of the
    wrong type are logged and replaced by the default."""
    defaults = MicroPythonSettings(sync_exclude=_DEFAULT_EXCLUDES)
    values: dict[str, Any] = {}
    for f in fields(MicroPythonSettings):
        default = getattr(defaults, f.name)
        v = _check(f.name, get(f"micropython.{f.name}", default), default)
        if project is not None and f.name in project and f.name not in _NOT_FROM_PROJECT_OBJECT:
            v = _check(f.name, project[f.name], v)  # invalid project value → keep v
        values[f.name] = v
    return MicroPythonSettings(**values)


def _check(name: str, v: Any, default: Any) -> Any:
    """``v`` if it has the type of ``default`` (lists of strings for tuples), else
    ``default`` (logged)."""
    if isinstance(default, tuple):
        if isinstance(v, (list, tuple)) and all(isinstance(x, str) for x in v):
            return tuple(v)
        if isinstance(v, str):
            return (v,)
    elif isinstance(default, bool):
        if isinstance(v, bool):
            return v
    elif name == "mpy_opt_level":
        if isinstance(v, int) and not isinstance(v, bool) and -1 <= v <= MAX_OPT_LEVEL:
            return v
    elif isinstance(default, int):
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            return v
    elif isinstance(default, str) and isinstance(v, str):
        return v
    log.warning("micropython.%s: invalid value %r, using %r", name, v, default)
    return default
