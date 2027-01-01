"""The ``"micropython"`` settings section as a typed value (defaults =
``default_settings.jsonc``), with per-project overrides from ``.untitled/project.json``
(``"micropython": {"port": "COM7", "sync_root": "firmware", ...}``)."""

from __future__ import annotations

import copy
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, replace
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
    unix_runner: str = DEFAULT_RUNNER  # tests without a board: "docker" or "command"
    unix_image: str = DEFAULT_IMAGE  # the micropython/unix image of the docker runner
    unix_command: str = DEFAULT_COMMAND  # the micropython binary of the command runner
    test_glob: str = DEFAULT_TEST_GLOB  # test files, relative to the project
    test_timeout_s: int = 120  # stop a test run after this long (0 = no limit)
    mount_writable: bool = False  # the mounted folder may be changed by the board

    @property
    def run_timeout(self) -> float | None:
        return float(self.run_timeout_s) if self.run_timeout_s > 0 else None


#: Keys the project.json ``micropython`` object cannot set: they name a program or an image
#: (machine scope, ``core/settings_scope.py``); a trusted folder sets them in its ``settings``.
_NOT_FROM_PROJECT_OBJECT = frozenset(
    {"unix_runner", "unix_image", "unix_command", "test_timeout_s", "mount_writable"}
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


def _read[T](
    cls: type[T],
    defaults: T,
    get: Callable[[str, Any], Any],
    project: Mapping[str, Any] | None,
    skip: tuple[str, ...] = (),
    report: Callable[[str], None] | None = None,
) -> T:
    """The dataclass ``cls`` from ``micropython.*`` (``get``) over ``defaults``, then the
    project's object over that. A value of the wrong type is logged and ignored (or handed
    to ``report`` instead of the log: the caller says it once)."""
    values: dict[str, Any] = {}
    for f in fields(cls):  # pyright: ignore[reportArgumentType]
        if f.name in skip:
            continue
        default = getattr(defaults, f.name)
        v = _check(f.name, get(f"micropython.{f.name}", default), default)
        if project is not None and f.name in project and f.name not in _NOT_FROM_PROJECT_OBJECT:
            v = _check(f.name, project[f.name], v, report)  # invalid project value -> keep v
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


@dataclass(frozen=True, slots=True)
class RawTarget:
    """One valid entry of ``targets`` in the project's ``micropython`` object."""

    index: int  # position in the raw list (what a writer edits)
    name: str
    entry: Mapping[str, Any]


def parse_targets(project: Mapping[str, Any] | None) -> tuple[list[RawTarget], list[str]]:
    """The valid entries of ``project["targets"]`` and a problem line for every entry that was
    skipped (not an object, no / empty / duplicate name — names are unique case-insensitively;
    the first one wins). ``targets`` that is not a list: no entries, one problem. Never
    raises."""
    raw = project.get("targets") if project is not None else None
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], ["micropython.targets is not a list"]
    out: list[RawTarget] = []
    problems: list[str] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        if not isinstance(item, Mapping):
            problems.append(f"micropython.targets[{i}]: not an object")
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            problems.append(f'micropython.targets[{i}]: needs a non-empty "name"')
            continue
        name = name.strip()
        if name.casefold() in seen:
            problems.append(f"micropython.targets[{i}]: the name {name!r} is used twice")
            continue
        seen.add(name.casefold())
        out.append(RawTarget(i, name, item))
    return out, problems


def target_names(project: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The names of the project's explicit targets (``()``: the implicit one only)."""
    return tuple(t.name for t in parse_targets(project)[0])


def targets_from(
    get: Callable[[str, Any], Any],
    project: Mapping[str, Any] | None = None,
    problems: list[str] | None = None,
) -> tuple[Target, ...]:
    """The project's targets (never empty). The flat per-board keys (user settings, then the
    project's ``micropython`` object) are the defaults; ``project["targets"]`` (a list of
    objects with a ``name`` and any of the per-board keys) gives one target per valid entry,
    each key falling back to the flat value. Without a valid entry: the one implicit target
    :data:`DEFAULT_TARGET`. Nothing is ever written. Skipped entries and invalid values
    inside an entry go to ``problems`` (not logged here: the same project is read on every
    operation; the caller says it once)."""
    base = _read(Target, Target(sync_exclude=_DEFAULT_EXCLUDES), get, project, skip=("name",))
    entries, found = parse_targets(project)
    if not entries:
        if problems is not None:
            problems.extend(found)
        return (base,)
    out: list[Target] = []
    for e in entries:

        def report(msg: str, e: RawTarget = e) -> None:
            found.append(f"micropython.targets[{e.index}] ({e.name}): {msg}")

        t = _read(Target, base, lambda _k, d: d, e.entry, skip=("name",), report=report)
        out.append(replace(t, name=e.name))
    if problems is not None:
        problems.extend(found)
    return tuple(out)


def active_target(targets: tuple[Target, ...], name: str | None = None) -> Target:
    """The target called ``name`` (case-insensitive), else the first one (``targets`` is never
    empty)."""
    if name is not None:
        key = name.casefold()
        for t in targets:
            if t.name.casefold() == key:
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


def resolve_active_name(project: Mapping[str, Any] | None, stored: str | None) -> str | None:
    """The name of the active target: ``stored`` (the choice kept in local state) when the
    project has a target of that name, else the first target's; ``None`` when the project has
    no explicit targets (the implicit one)."""
    names = target_names(project)
    if not names:
        return None
    if stored is not None:
        key = stored.casefold()
        for n in names:
            if n.casefold() == key:
                return n
    return names[0]


def with_target_value(
    project: Mapping[str, Any] | None, name: str | None, key: str, value: Any
) -> list[Any] | None:
    """A copy of ``project["targets"]`` with ``key`` set to ``value`` in the entry called
    ``name`` (what to write to ``micropython.targets``), or ``None`` when the project has no
    such target (then the flat key is the place to write)."""
    if name is None:
        return None
    entries, _ = parse_targets(project)
    key_name = name.casefold()
    for e in entries:
        if e.name.casefold() == key_name:
            raw = copy.deepcopy(list(project["targets"]))  # pyright: ignore[reportOptionalSubscript]
            raw[e.index][key] = value
            return raw
    return None


def packages_value(project: Mapping[str, Any] | None, name: str | None) -> Any:
    """The recorded ``packages`` list for target ``name``: the entry's own list when it has one,
    else the flat ``micropython.packages`` (the default of every target)."""
    if project is None:
        return None
    if name is not None:
        for e in parse_targets(project)[0]:
            if e.name.casefold() == name.casefold() and "packages" in e.entry:
                return e.entry["packages"]
    return project.get("packages")


def _check(name: str, v: Any, default: Any, report: Callable[[str], None] | None = None) -> Any:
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
    if report is not None:
        report(f"{name}: invalid value {v!r}, using {default!r}")
    else:
        log.warning("micropython.%s: invalid value %r, using %r", name, v, default)
    return default
