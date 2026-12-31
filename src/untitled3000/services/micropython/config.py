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

log = logging.getLogger(__name__)


DEFAULT_TARGET = "default"  # name of the one implicit target built from the flat keys


@dataclass(frozen=True, slots=True)
class Target:
    """The per-board part of the ``micropython`` settings: what differs between two boards of
    one project (where they are, what is copied to them, how it is compiled). Everything else
    (baud rate, timeouts, checks) stays on :class:`MicroPythonSettings`."""

    name: str = DEFAULT_TARGET
    port: str = "auto"
    sync_root: str = ""
    device_root: str = "/"
    sync_exclude: tuple[str, ...] = field(default=())
    sync_delete_remote: bool = False
    board: str = ""  # board id / alias for pin checks ("" = detect from the device)
    mpy_compile: bool = False  # compile .py to .mpy at sync (mpy-cross, managed environment)
    mpy_exclude: tuple[str, ...] = ("main.py", "boot.py")  # globs (sync root) never compiled
    mpy_opt_level: int = -1  # mpy-cross -O<n> (0-3); -1 = its default
    secrets_file: str = "secrets.py"  # the generated board-secrets file (device root relative)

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
        """Board-path <-> local-file mapping for tracebacks."""
        return DevicePathMapper(
            self.local_root(project_root), normpath(self.device_root or "/"), stdin_path
        )

    @property
    def compile_options(self) -> MpyCompileOptions:
        """The compile settings as one value (the only place that reads the three keys)."""
        level = self.mpy_opt_level if 0 <= self.mpy_opt_level <= MAX_OPT_LEVEL else None
        return MpyCompileOptions(self.mpy_compile, self.mpy_exclude, level)


@dataclass(frozen=True, slots=True)
class MicroPythonSettings:
    """The keys that are the same for every board of a project (the per-board ones are on
    :class:`Target`)."""

    baudrate: int = 115200
    interrupt_on_connect: bool = True
    run_timeout_s: int = 0
    soft_reset_before_run: bool = False
    reconnect_timeout_s: int = 10
    pin_checks: bool = True  # check GPIO use in files that import machine (squiggles, hover)
    check_imports: bool = True  # flag imports the board / lib/ / the project cannot satisfy

    @property
    def run_timeout(self) -> float | None:
        return float(self.run_timeout_s) if self.run_timeout_s > 0 else None


_DEFAULT_EXCLUDES: tuple[str, ...] = (
    ".untitled/",
    ".venv/",
    "venv/",
    ".vscode/",
    ".idea/",
    "typings/",
    "*.pyc",
)


def _read[T](
    cls: type[T],
    defaults: T,
    get: Callable[[str, Any], Any],
    project: Mapping[str, Any] | None,
    skip: tuple[str, ...] = (),
) -> T:
    """The dataclass ``cls`` from ``micropython.*`` (``get``) over ``defaults``, then the
    project's object over that. A value of the wrong type is logged and ignored."""
    values: dict[str, Any] = {}
    for f in fields(cls):  # pyright: ignore[reportArgumentType]
        if f.name in skip:
            continue
        default = getattr(defaults, f.name)
        v = _check(f.name, get(f"micropython.{f.name}", default), default)
        if project is not None and f.name in project:
            v = _check(f.name, project[f.name], v)  # invalid project value -> keep v
        values[f.name] = v
    return cls(**values)


def settings_from(
    get: Callable[[str, Any], Any], project: Mapping[str, Any] | None = None
) -> MicroPythonSettings:
    """Read the global ``micropython.*`` keys with ``get(key, default)`` (e.g.
    ``Settings.get``), then apply the project's ``micropython`` object
    (``Project.config.micropython``). Values of the wrong type are logged and replaced by
    the default."""
    return _read(MicroPythonSettings, MicroPythonSettings(), get, project)


def targets_from(
    get: Callable[[str, Any], Any], project: Mapping[str, Any] | None = None
) -> tuple[Target, ...]:
    """The project's targets (never empty). Today: the one implicit target
    :data:`DEFAULT_TARGET` built from the flat per-board keys (user settings, then the
    project's ``micropython`` object); it is never written anywhere."""
    base = _read(Target, Target(sync_exclude=_DEFAULT_EXCLUDES), get, project, skip=("name",))
    return (base,)


def active_target(targets: tuple[Target, ...], name: str | None = None) -> Target:
    """The target called ``name``, else the first one (``targets`` is never empty)."""
    for t in targets:
        if t.name == name:
            return t
    return targets[0]


def target_from(
    get: Callable[[str, Any], Any],
    project: Mapping[str, Any] | None = None,
    active_name: str | None = None,
) -> Target:
    """:func:`active_target` of :func:`targets_from`: the one place every reader builds its
    target (``active_name`` ``None`` = the implicit / first target)."""
    return active_target(targets_from(get, project), active_name)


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
