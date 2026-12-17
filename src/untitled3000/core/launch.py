"""Debug launch configurations: ``.untitled/launch.json`` (JSONC), defaults, ``${…}`` variables.

The file is a small VS Code-like subset::

    {
      "configurations": [
        {
          "name": "Run app",                // required, unique
          "type": "python",                 // adapter type (default "python")
          "request": "launch",              // "launch" (default) or "attach"
          "program": "${workspaceFolder}/app.py",   // launch: program OR module
          "module": "pkg.main",
          "args": ["--verbose"],
          "cwd": "${workspaceFolder}",      // default: the project folder (else the file's)
          "env": {"DEBUG": "1", "UNSET_ME": null},
          "python": "C:/Python312/python.exe",       // default: project .venv / venv, PATH, editor
          "justMyCode": true,               // default: setting debug.just_my_code
          "stopOnEntry": false,             // default: setting debug.stop_on_entry
          "django": false,                  // Django template debugging (debugpy)
          "pytest": false,                  // run pytest (module defaults to "pytest")
          "connect": {"host": "localhost", "port": 5678}   // attach
        }
      ],
      "inputs": [{"id": "module", "description": "Module to run", "default": "app"}]
    }

Any other key of a configuration is passed to the debug adapter unchanged (debugpy options
such as ``pathMappings``, ``jinja``, ``gevent``, ``rules``). Variables, substituted in every
string value: ``${workspaceFolder}``, ``${workspaceFolderBasename}``, ``${file}``,
``${fileBasename}``, ``${fileBasenameNoExtension}``, ``${fileDirname}``, ``${fileExtname}``,
``${relativeFile}``, ``${pathSeparator}``, ``${env:NAME}`` (empty if unset), ``${input:ID}``
(the UI asks: :attr:`LaunchConfig.inputs`).

When the file does not exist, :func:`default_configs` provides **Python: Current File**,
**Python: Module** (asks for the module), **pytest: Current File**, **pytest: All Tests**,
**Django: runserver** (only when ``manage.py`` is in the project root) and **Attach
(localhost:5678)**; :func:`starter_text` is a commented file with the same content.

Pure (no I/O besides :func:`load_launch_file`, which reads one file — call it off the GUI
thread on network drives).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, TypeGuard

from untitled3000.core import jsonc
from untitled3000.core.cmd_quote import cmd_arg, cmd_segment
from untitled3000.core.pack_tools import PACK_DEBUGGERS

type Request = Literal["launch", "attach"]

KNOWN_KEYS = frozenset(
    {
        "name",
        "type",
        "request",
        "program",
        "module",
        "args",
        "cwd",
        "env",
        "python",
        "justMyCode",
        "stopOnEntry",
        "django",
        "pytest",
        "connect",
        "host",
        "port",
        "build",
    }
)
# C/C++ adapters (services/dap/native.py): attach by "pid" / gdb "target", checked there
NATIVE_TYPES = frozenset({"lldb-dap", "gdb"})
DEFAULT_ATTACH_HOST = "localhost"
DEFAULT_ATTACH_PORT = 5678

_VAR = re.compile(r"\$\{([^}]*)\}")
_FILE_VARS = frozenset(
    {
        "file",
        "fileBasename",
        "fileBasenameNoExtension",
        "fileDirname",
        "fileExtname",
        "relativeFile",
    }
)


class LaunchError(ValueError):
    """A problem with a launch configuration; ``line``/``col`` (1-based) when known."""

    def __init__(
        self,
        message: str,
        *,
        line: int | None = None,
        col: int | None = None,
        source: str | None = None,
        config: str | None = None,
    ) -> None:
        self.message = message
        self.line = line
        self.col = col
        self.source = source
        self.config = config
        where = ""
        if source:
            where = source + (f":{line}:{col}" if line is not None else "") + ": "
        elif line is not None:
            where = f"{line}:{col}: "
        name = f'configuration "{config}": ' if config else ""
        super().__init__(f"{where}{name}{message}")


class MissingInput(LaunchError):
    """A ``${input:ID}`` without a value."""

    def __init__(self, input_id: str, *, config: str | None = None) -> None:
        super().__init__(f"needs a value for input {input_id!r}", config=config)
        self.input_id = input_id


@dataclass(frozen=True, slots=True)
class LaunchInput:
    id: str
    description: str = ""
    default: str = ""


@dataclass(frozen=True, slots=True)
class LaunchConfig:
    name: str
    type: str = "python"
    request: Request = "launch"
    program: str | None = None
    module: str | None = None
    args: tuple[str, ...] = ()
    cwd: str | None = None
    env: Mapping[str, str | None] = field(default_factory=dict)
    python: str | None = None
    just_my_code: bool | None = None  # None: setting debug.just_my_code
    stop_on_entry: bool | None = None  # None: setting debug.stop_on_entry
    django: bool = False
    pytest: bool = False
    host: str = DEFAULT_ATTACH_HOST  # attach
    port: int | None = None  # attach
    build: str | tuple[str, ...] | None = None  # run before the debugger (services/dap/build.py)
    extra: Mapping[str, Any] = field(default_factory=dict)  # passed to the adapter as is
    input_defs: Mapping[str, LaunchInput] = field(default_factory=dict)
    builtin: bool = False  # one of default_configs()
    # a language pack's type (API 1.8.0): ``extra`` holds every key (name, type, request
    # included) except the editor's own (build, docker), sent to the adapter as written
    raw: bool = False
    line: int | None = None  # 1-based position in launch.json (None for built-ins)

    __hash__ = None  # type: ignore[assignment]  # mappings inside: compare, never hash

    def _strings(self) -> list[str]:
        out = [s for s in (self.program, self.module, self.cwd, self.python) if s]
        out += list(self.args)
        out += [self.build] if isinstance(self.build, str) else list(self.build or ())
        out += [v for v in self.env.values() if v]
        out += _nested_strings(self.extra)
        return out

    def _variables(self) -> list[str]:
        return [m.group(1).strip() for s in self._strings() for m in _VAR.finditer(s)]

    @property
    def inputs(self) -> tuple[LaunchInput, ...]:
        """``${input:ID}`` values the UI must ask for (definition from ``"inputs"`` or a
        generic one), in order of first use."""
        seen: dict[str, LaunchInput] = {}
        for v in self._variables():
            if v.startswith("input:"):
                iid = v[6:].strip()
                seen.setdefault(iid, self.input_defs.get(iid) or LaunchInput(iid, iid))
        return tuple(seen.values())

    @property
    def needs_file(self) -> bool:
        """True if a ``${file…}`` variable is used (the active editor must have a file)."""
        return any(v in _FILE_VARS for v in self._variables())

    def summary(self) -> str:
        """One line for pickers: what runs."""
        if self.raw:
            pid = self.extra.get("pid", self.extra.get("processId"))
            if self.request == "attach" and isinstance(pid, int | str) and pid != "":
                return f"attach to process {pid}"
            what = self.extra.get("program") or self.extra.get("module") or ""
            return f"{self.request} {what}".strip() if isinstance(what, str) else self.request
        if self.request == "attach":
            if self.port is not None:
                return f"attach to {self.host}:{self.port}"
            target = self.extra.get("target")
            if target:
                return f"attach to {target}"
            pid = self.extra.get("pid", self.extra.get("processId"))
            return f"attach to process {pid}" if pid is not None else "attach"
        target = f"-m {self.module}" if self.module else (self.program or "")
        if self.pytest and not self.module and not self.program:
            target = "-m pytest"
        return " ".join([target, *self.args]).strip()


@dataclass(frozen=True, slots=True)
class LaunchFile:
    """Result of reading ``launch.json``: valid configurations + readable errors."""

    configs: tuple[LaunchConfig, ...]
    errors: tuple[LaunchError, ...] = ()
    path: str | None = None
    exists: bool = False

    def get(self, name: str) -> LaunchConfig | None:
        return next((c for c in self.configs if c.name == name), None)


@dataclass(frozen=True, slots=True)
class LaunchVariables:
    """Values for ``${…}`` substitution."""

    workspace_folder: str | None = None
    file: str | None = None  # the active editor's file
    env: Mapping[str, str] = field(default_factory=lambda: dict(os.environ))
    inputs: Mapping[str, str] = field(default_factory=dict)


# == parsing ===================================================================================
def parse_launch(
    text: str, *, source: str | None = None, known_types: Sequence[str] | None = None
) -> LaunchFile:
    """Parse ``launch.json`` text. Invalid configurations are skipped and reported in
    :attr:`LaunchFile.errors`; a syntax error yields no configurations."""
    if text.startswith("\ufeff"):
        text = text[1:]
    try:
        data = jsonc.loads(text, source=source)
    except jsonc.JsoncError as e:
        err = LaunchError(e.msg, line=e.line, col=e.col, source=source)
        return LaunchFile((), (err,), source, True)
    if data is None:
        return LaunchFile((), (), source, True)
    pos = _Positions(text)
    if not isinstance(data, dict):
        err = LaunchError("must contain an object", line=1, col=1, source=source)
        return LaunchFile((), (err,), source, True)
    errors: list[LaunchError] = []
    inputs: dict[str, LaunchInput] = {}
    raw_inputs = data.get("inputs", [])
    if not isinstance(raw_inputs, list):
        errors.append(_err(pos, ("inputs",), '"inputs" must be a list', source))
        raw_inputs = []
    for i, ri in enumerate(raw_inputs):
        iid = ri.get("id") if isinstance(ri, dict) else None
        if not isinstance(iid, str) or not iid:
            errors.append(_err(pos, ("inputs", i), 'an input needs a string "id"', source))
            continue
        desc, default = ri.get("description", ""), ri.get("default", "")
        inputs[iid] = LaunchInput(
            iid,
            desc if isinstance(desc, str) else "",
            default if isinstance(default, str) else str(default),
        )
    raw_configs = data.get("configurations")
    if raw_configs is None:
        errors.append(LaunchError('missing "configurations" list', line=1, col=1, source=source))
        raw_configs = []
    elif not isinstance(raw_configs, list):
        errors.append(_err(pos, ("configurations",), '"configurations" must be a list', source))
        raw_configs = []
    configs: list[LaunchConfig] = []
    names: set[str] = set()
    for i, raw in enumerate(raw_configs):
        path = ("configurations", i)
        try:
            cfg = _config_from_json(raw, known_types, inputs)
        except _KeyError as e:
            name = raw.get("name") if isinstance(raw, dict) else None
            where = (*path, e.key) if e.key else path
            errors.append(
                _err(pos, where, e.message, source, name if isinstance(name, str) else None)
            )
            continue
        if cfg.name in names:
            errors.append(
                _err(pos, (*path, "name"), "duplicate configuration name", source, cfg.name)
            )
            continue
        names.add(cfg.name)
        line = pos.line_of(path)
        configs.append(replace(cfg, line=line))
    return LaunchFile(tuple(configs), tuple(errors), source, True)


def load_launch_file(
    path: Path,
    *,
    root: Path | None = None,
    known_types: Sequence[str] | None = None,
    language: str | None = None,
    trusted: bool = False,
    file: str | None = None,
) -> LaunchFile:
    """Read ``path``; a missing file gives :func:`default_configs` (``root``: project,
    ``language`` / ``file``: the active tab's, ``trusted``: the folder's trust)."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        configs = default_configs(root, language, trusted=trusted, file=file)
        return LaunchFile(configs, (), str(path), False)
    except (OSError, UnicodeDecodeError) as e:
        return LaunchFile((), (LaunchError(str(e), source=str(path)),), str(path), True)
    return parse_launch(text, source=str(path), known_types=known_types)


class _KeyError(Exception):
    def __init__(self, key: str | None, message: str) -> None:
        self.key = key
        self.message = message


def config_from_json(
    raw: Any,
    *,
    known_types: Sequence[str] | None = None,
    input_defs: Mapping[str, LaunchInput] | None = None,
) -> LaunchConfig:
    """One configuration object → :class:`LaunchConfig` (raises :class:`LaunchError`)."""
    try:
        return _config_from_json(raw, known_types, input_defs or {})
    except _KeyError as e:
        name = raw.get("name") if isinstance(raw, dict) else None
        raise LaunchError(e.message, config=name if isinstance(name, str) else None) from None


def _config_from_json(
    raw: Any, known_types: Sequence[str] | None, input_defs: Mapping[str, LaunchInput]
) -> LaunchConfig:
    if not isinstance(raw, dict):
        raise _KeyError(None, "a configuration must be an object")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _KeyError("name" if "name" in raw else None, 'needs a non-empty "name"')
    typ = _opt_str(raw, "type") or "python"
    if known_types is not None and typ not in known_types:
        known = ", ".join(known_types) or "none"
        raise _KeyError("type", f"unknown debugger type {typ!r} (known: {known})")
    request = raw.get("request", "launch")
    if request not in ("launch", "attach"):
        raise _KeyError("request", '"request" must be "launch" or "attach"')
    if PACK_DEBUGGERS.get(typ) is not None:
        return _pack_config(raw, name.strip(), typ, request, input_defs)
    program, module = _opt_str(raw, "program"), _opt_str(raw, "module")
    pytest = _opt_bool(raw, "pytest") or False
    django = _opt_bool(raw, "django") or False
    args = raw.get("args", [])
    if isinstance(args, str):
        raise _KeyError("args", '"args" must be a list of strings, e.g. ["--port", "8000"]')
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise _KeyError("args", '"args" must be a list of strings')
    build = raw.get("build")
    if isinstance(build, list):
        if not build or not all(isinstance(b, str) for b in build):
            raise _KeyError("build", '"build" must be a command line or a list of strings')
        build = tuple(build)
    elif build is not None and not isinstance(build, str):
        raise _KeyError("build", '"build" must be a command line or a list of strings')
    env = raw.get("env", {})
    if not isinstance(env, dict) or not all(isinstance(v, str | None) for v in env.values()):
        raise _KeyError("env", '"env" must be an object of strings (null removes a variable)')
    host, port = DEFAULT_ATTACH_HOST, None
    if request == "launch":
        if program and module:
            raise _KeyError("module", 'give either "program" or "module", not both')
        if not program and not module and not pytest:
            raise _KeyError(None, 'a "launch" configuration needs "program" or "module"')
    else:
        connect = raw.get("connect")
        if connect is not None:
            if not isinstance(connect, dict):
                raise _KeyError("connect", '"connect" must be {"host": …, "port": …}')
            h, p = connect.get("host", DEFAULT_ATTACH_HOST), connect.get("port")
        else:
            h, p = raw.get("host", DEFAULT_ATTACH_HOST), raw.get("port")
        if not isinstance(h, str) or not h:
            raise _KeyError("connect", "the attach host must be a string")
        if p is None and "processId" not in raw and typ not in NATIVE_TYPES:
            raise _KeyError(None, 'an "attach" configuration needs "connect": {"port": …}')
        if p is not None and (not _is_int(p) or not 0 < p < 65536):
            raise _KeyError("connect" if connect is not None else "port", "invalid port")
        host, port = h, p
    extra = {k: v for k, v in raw.items() if k not in KNOWN_KEYS}
    return LaunchConfig(
        name=name.strip(),
        type=typ,
        request=request,
        program=program,
        module=module,
        args=tuple(args),
        cwd=_opt_str(raw, "cwd"),
        env=dict(env),
        python=_opt_str(raw, "python"),
        build=build or None,
        just_my_code=_opt_bool(raw, "justMyCode"),
        stop_on_entry=_opt_bool(raw, "stopOnEntry"),
        django=django,
        pytest=pytest,
        host=host,
        port=port,
        extra=extra,
        input_defs=dict(input_defs),
    )


def _build(raw: dict[str, Any]) -> str | tuple[str, ...] | None:
    build = raw.get("build")
    if isinstance(build, list):
        if not build or not all(isinstance(b, str) for b in build):
            raise _KeyError("build", '"build" must be a command line or a list of strings')
        return tuple(build)
    if build is not None and not isinstance(build, str):
        raise _KeyError("build", '"build" must be a command line or a list of strings')
    return build or None


#: keys of a pack type's configuration the editor keeps for itself
PACK_EDITOR_KEYS = frozenset({"build", "docker"})


def _pack_config(
    raw: dict[str, Any],
    name: str,
    typ: str,
    request: Request,
    input_defs: Mapping[str, LaunchInput],
) -> LaunchConfig:
    """A configuration of a language pack's debugger type: only ``name`` / ``type`` /
    ``request`` / ``build`` are checked; the rest goes to the adapter as written."""
    pack = PACK_DEBUGGERS.get(typ)
    given = pack.spec.default_arguments.get(request, {}) if pack is not None else {}
    defaults = {k: v for k, v in given.items() if k not in PACK_EDITOR_KEYS}
    extra = {**defaults, **{k: v for k, v in raw.items() if k not in PACK_EDITOR_KEYS}}
    extra |= {"name": name, "type": typ, "request": request}
    return LaunchConfig(
        name=name,
        type=typ,
        request=request,
        build=_build(raw),
        extra=extra,
        input_defs=dict(input_defs),
        raw=True,
    )


def _opt_str(raw: dict[str, Any], key: str) -> str | None:
    v = raw.get(key)
    if v is None:
        return None
    if not isinstance(v, str):
        raise _KeyError(key, f'"{key}" must be a string')
    return v or None


def _opt_bool(raw: dict[str, Any], key: str) -> bool | None:
    v = raw.get(key)
    if v is None:
        return None
    if not isinstance(v, bool):
        raise _KeyError(key, f'"{key}" must be true or false')
    return v


def _is_int(v: Any) -> TypeGuard[int]:
    return isinstance(v, int) and not isinstance(v, bool)


def _err(
    pos: _Positions,
    path: tuple[str | int, ...],
    message: str,
    source: str | None,
    config: str | None = None,
) -> LaunchError:
    line, col = pos.find(path)
    return LaunchError(message, line=line, col=col, source=source, config=config)


class _Positions:
    """Line/column of values inside the JSONC text (comments blanked, same offsets)."""

    def __init__(self, text: str) -> None:
        self.text = text
        try:
            self.clean = jsonc.strip_jsonc(text)
        except jsonc.JsoncError:
            self.clean = text
        self._decoder = json.JSONDecoder()

    def find(self, path: tuple[str | int, ...]) -> tuple[int | None, int | None]:
        """1-based (line, col) of the deepest part of ``path`` that exists (key for object
        members, value start for list items)."""
        best: int | None = None
        try:
            i = self._skip_ws(0)
            for part in path:
                found = self._member(i, part)
                if found is None:
                    break
                best, i = found
        except ValueError, IndexError:
            pass
        if best is None:
            return None, None
        line = self.text.count("\n", 0, best) + 1
        col = best - (self.text.rfind("\n", 0, best) + 1) + 1
        return line, col

    def line_of(self, path: tuple[str | int, ...]) -> int | None:
        return self.find(path)[0]

    def _skip_ws(self, i: int) -> int:
        s = self.clean
        while i < len(s) and s[i] in " \t\r\n":
            i += 1
        return i

    def _member(self, i: int, part: str | int) -> tuple[int, int] | None:
        """In the container starting at ``i``: (report offset, value offset) of ``part``."""
        s = self.clean
        if isinstance(part, int):
            if s[i] != "[":
                return None
            j = self._skip_ws(i + 1)
            n = 0
            while j < len(s) and s[j] != "]":
                if n == part:
                    return j, j
                _, end = self._decoder.raw_decode(s, j)
                j = self._skip_ws(end)
                if j < len(s) and s[j] == ",":
                    j = self._skip_ws(j + 1)
                n += 1
            return None
        if s[i] != "{":
            return None
        j = self._skip_ws(i + 1)
        while j < len(s) and s[j] != "}":
            key_at = j
            key, end = self._decoder.raw_decode(s, j)
            j = self._skip_ws(end)
            if s[j] != ":":
                return None
            j = self._skip_ws(j + 1)
            if key == part:
                return key_at, j
            _, end = self._decoder.raw_decode(s, j)
            j = self._skip_ws(end)
            if j < len(s) and s[j] == ",":
                j = self._skip_ws(j + 1)
        return None


# == defaults ==================================================================================
MODULE_INPUT = LaunchInput("module", "Module to run (python -m …)", "")


PROGRAM_INPUT_ID = "program"
PID_INPUT_ID = "pid"


def cpp_configs(root: Path | None) -> list[LaunchConfig]:
    """The built-in C / C++ configurations (lldb-dap): launch the program the project
    builds (asked, with :func:`untitled3000.core.cpp.guess_program` as the default) and attach
    to a running process (asks for its id)."""
    from untitled3000.core.cpp import guess_program

    guess = guess_program(root) if root is not None else ""
    program = LaunchInput(PROGRAM_INPUT_ID, "Program to debug (relative to the project)", guess)
    pid = LaunchInput(PID_INPUT_ID, "Process id to attach to", "")
    return [
        LaunchConfig(
            "C++: Launch program (lldb-dap)",
            type="lldb-dap",
            program="${input:program}",
            input_defs={PROGRAM_INPUT_ID: program},
            builtin=True,
        ),
        LaunchConfig(
            "C++: Attach to process (lldb-dap)",
            type="lldb-dap",
            request="attach",
            extra={"pid": "${input:pid}"},
            input_defs={PID_INPUT_ID: pid},
            builtin=True,
        ),
    ]


def pack_debuggers_for(language: str | None) -> list[Any]:
    """The language packs' debuggers (``PackDebugger``) whose ``languages`` include
    ``language`` (or the language it extends), in pack order."""
    if not language:
        return []
    from untitled3000.core.syntax import REGISTRY

    family = REGISTRY.family(language)
    return [
        o.value
        for o in PACK_DEBUGGERS.snapshot().values()
        if any(x in o.value.spec.languages for x in family)
    ]


_MARKER_SCAN = 2000  # entries of one folder looked at for a glob marker


def has_marker(root: Path, markers: Sequence[str]) -> bool:
    """``root`` has one of a debugger's ``project_markers`` (relative files or globs; a glob
    matches within its folder only; case ignored on Windows, like its file system). Blocking,
    a bounded number of ``stat`` / ``iterdir``."""
    import fnmatch
    import itertools

    for m in markers:
        folder, _, name = m.replace("\\", "/").rpartition("/")
        parent = root / folder if folder else root
        if not any(ch in name for ch in "*?["):
            if (parent / name).exists():
                return True
            continue
        try:
            entries = list(itertools.islice(parent.iterdir(), _MARKER_SCAN))
        except OSError:
            continue
        if any(fnmatch.fnmatch(e.name, name) for e in entries):  # normcase: Windows
            return True
    return False


def offered_debuggers(root: Path | None, language: str | None) -> list[Any]:
    """The packs' debuggers whose templates are offered: for the active tab's ``language``,
    or with one of their ``project_markers`` in ``root`` (pack order, each once)."""
    out = pack_debuggers_for(language)
    if root is not None:
        for o in PACK_DEBUGGERS.snapshot().values():
            pd = o.value
            if (
                pd not in out
                and pd.spec.project_markers
                and has_marker(root, pd.spec.project_markers)
            ):
                out.append(pd)
    return out


def _templates_plan(
    pack: Any, root: Path | None, language: str | None, trusted: bool, file: str | None = None
) -> Any:
    """What the debugger's ``templates`` hook (API 1.8.0) says, or an empty plan (no hook,
    a failure — logged — or called on the GUI thread)."""
    import logging
    import threading

    from untitled3000.core.pack_hooks import (
        HOOKS,
        TEMPLATES_LIMIT,
        HookFailure,
        TemplatesPlan,
        check_templates,
    )

    ref = pack.spec.hooks.get("templates")
    if not ref:
        return TemplatesPlan()
    if threading.current_thread() is threading.main_thread():
        logging.getLogger(__name__).warning("templates hook of %s skipped: GUI thread", pack.plugin)
        return TemplatesPlan()
    from untitled3000.api.packs import TemplatesQuery
    from untitled3000.core.pack_tools import os_key

    query = TemplatesQuery(
        type=pack.spec.type,
        plugin=pack.plugin,
        root=root,
        language=language,
        trusted=trusted,
        inputs={i["id"]: i.get("default", "") for i in pack.spec.inputs},
        file=file,
        pack_settings=HOOKS.settings(pack.plugin),
        plugin_dir=Path(pack.paths.plugin_dir),
        os=os_key(),
    )
    try:
        result = HOOKS.call(
            pack.plugin, ref, query, point="templates",
            limit=TEMPLATES_LIMIT, activation_limit=TEMPLATES_LIMIT,
        )  # fmt: skip
        return check_templates(result, pack.plugin)
    except HookFailure as e:
        logging.getLogger(__name__).info("templates of %s: %s", pack.plugin, e)
        return TemplatesPlan()


def _pack_inputs(spec: Any, defaults: Mapping[str, str] | None = None) -> dict[str, LaunchInput]:
    given = defaults or {}
    return {
        i["id"]: LaunchInput(
            i["id"], i.get("description") or i["id"], given.get(i["id"], i.get("default") or "")
        )
        for i in spec.inputs
    }


def pack_templates(
    language: str | None,
    root: Path | None = None,
    *,
    trusted: bool = False,
    file: str | None = None,
) -> list[LaunchConfig]:
    """The launch templates of the packs' debuggers offered for ``language`` / ``root``
    (built-in configurations: offered when the project has no ``launch.json``); a
    ``templates`` hook may give the configurations and the inputs' defaults."""
    out: list[LaunchConfig] = []
    for pack in offered_debuggers(root, language):
        plan = _templates_plan(pack, root, language, trusted, file)
        inputs = _pack_inputs(pack.spec, plan.inputs)
        templates = (
            plan.configurations if plan.configurations is not None else pack.spec.launch_templates
        )
        for tpl in templates:
            raw = {"type": pack.spec.type, "request": "launch", **dict(tpl)}
            try:
                cfg = config_from_json(raw, input_defs=inputs)
            except LaunchError:
                continue
            out.append(replace(cfg, builtin=True))
    return out


def default_configs(
    root: Path | None = None,
    language: str | None = None,
    *,
    trusted: bool = False,
    file: str | None = None,
) -> tuple[LaunchConfig, ...]:
    """Built-in configurations used when the project has no ``launch.json`` (a C / C++
    project, :func:`untitled3000.core.cpp.is_cpp_project`, gets :func:`cpp_configs` first;
    then the language packs' templates offered for the project's markers or the active
    tab's ``language`` — the project's own languages before the editor's Python ones)."""
    from untitled3000.core.cpp import is_cpp_project

    out = cpp_configs(root) if root is not None and is_cpp_project(root) else []
    out += pack_templates(language, root, trusted=trusted, file=file)
    out += [
        LaunchConfig("Python: Current File", program="${file}", builtin=True),
        LaunchConfig(
            "Python: Module",
            module="${input:module}",
            input_defs={"module": MODULE_INPUT},
            builtin=True,
        ),
        LaunchConfig("pytest: Current File", pytest=True, args=("${file}",), builtin=True),
        LaunchConfig("pytest: All Tests", pytest=True, builtin=True),
    ]
    if root is not None and (root / "manage.py").is_file():
        out.append(
            LaunchConfig(
                "Django: runserver",
                program="${workspaceFolder}/manage.py",
                args=("runserver", "--noreload"),
                django=True,
                builtin=True,
            )
        )
    out.append(
        LaunchConfig(
            f"Attach ({DEFAULT_ATTACH_HOST}:{DEFAULT_ATTACH_PORT})",
            request="attach",
            host=DEFAULT_ATTACH_HOST,
            port=DEFAULT_ATTACH_PORT,
            builtin=True,
        )
    )
    return tuple(out)


_CPP_STARTER = """
    {{
      "name": "C++: Launch program (lldb-dap)",
      "type": "lldb-dap", // LLVM's lldb-dap (setting debug.lldb_dap_path); or "gdb" (GDB 14+)
      "request": "launch",
      "program": "${{workspaceFolder}}/{program}", // built with debug info (-g / /Zi)
      "args": [],
      "cwd": "${{workspaceFolder}}",
      // "build": "cmake --build build", // run before every launch; a failed build stops here
      // "env": {{"MY_VAR": "1"}},
      // "stopOnEntry": true, // stop at the program's entry point
      // "initCommands": ["settings set target.max-children-count 512"], // lldb commands
    }},
    {{
      "name": "C++: Attach to process (lldb-dap)",
      "type": "lldb-dap",
      "request": "attach",
      "pid": "${{input:pid}}", // asked when it starts
    }},
    // {{
    //   "name": "ESP32: attach over OpenOCD (gdb)",
    //   "type": "gdb", // gdb --interpreter=dap (GDB 14+ built with Python)
    //   "request": "attach",
    //   "debuggerPath": "xtensa-esp32-elf-gdb",
    //   "program": "${{workspaceFolder}}/build/app.elf",
    //   "target": "localhost:3333", // gdb "target remote"
    // }},"""


_STARTER_CACHE: dict[str, tuple[int, int, str]] = {}  # path → (mtime_ns, size, text)


def _starter_file(pack: Any) -> str | None:
    """The text of a debugger's ``starter_file`` (cached; None: missing, too large, not
    UTF-8, not a list of configurations)."""
    import logging

    from untitled3000.core.language_packs import read_starter_file

    path = Path(pack.paths.plugin_dir) / pack.spec.starter_file
    try:
        st = path.stat()
        hit = _STARTER_CACHE.get(str(path))
        if hit is not None and hit[:2] == (st.st_mtime_ns, st.st_size):
            return hit[2]
        text = read_starter_file(path)
    except (OSError, ValueError) as e:
        logging.getLogger(__name__).warning("starter_file of %s: %s", pack.plugin, e)
        return None
    _STARTER_CACHE[str(path)] = (st.st_mtime_ns, st.st_size, text)
    return text


_VALUE = re.compile(r"\$\{value:([A-Za-z0-9_.-]+)\}")


def _fill_values(text: str, values: Mapping[str, str]) -> str:
    """``${value:NAME}`` → the hook's value, escaped for a JSON string (unknown: empty)."""
    return _VALUE.sub(lambda m: json.dumps(values.get(m.group(1), ""))[1:-1], text)


def _ends_with_comma(fragment: str) -> bool:
    """A ``starter_file`` fragment ends with a comma (or holds nothing): the next
    configuration can follow it as it is."""
    try:
        jsonc.loads("[" + fragment + "\n0]")
    except jsonc.JsoncError:
        return False
    return True


def _pack_starter(
    root: Path | None, language: str | None, trusted: bool = False, file: str | None = None
) -> tuple[str, str]:
    """The offered packs' configurations and inputs for a new ``launch.json``: a debugger's
    ``starter_file`` (``${value:NAME}`` filled from its templates hook, JSON-escaped) as it
    is, else its templates as JSON."""
    configs: list[str] = []
    inputs: list[str] = []
    for pack in offered_debuggers(root, language):
        plan = _templates_plan(pack, root, language, trusted, file)
        text = _starter_file(pack) if pack.spec.starter_file else None
        if text is not None:
            filled = _fill_values(text, plan.values).rstrip()
            comma = "" if _ends_with_comma(filled) else "\n    ,"  # on its own line: a comment
            configs.append("\n" + filled + comma)
        else:
            templates = (
                plan.configurations
                if plan.configurations is not None
                else pack.spec.launch_templates
            )
            for tpl in templates:
                raw = {"type": pack.spec.type, "request": "launch", **dict(tpl)}
                body = json.dumps(raw, indent=2, ensure_ascii=False).replace("\n", "\n    ")
                configs.append(f"\n    {body},")
        for i in pack.spec.inputs:
            item = {**dict(i), "default": plan.inputs.get(i["id"], i.get("default", ""))}
            inputs.append(f"\n    {json.dumps(item, ensure_ascii=False)},")
    return "".join(configs), "".join(inputs)


def starter_text(
    root: Path | None = None,
    language: str | None = None,
    *,
    trusted: bool = False,
    file: str | None = None,
) -> str:
    """A commented ``launch.json`` with the default configurations (for "create file"):
    the language packs' offered for the project or the active tab's ``language`` first
    (after the C / C++ ones), then the editor's Python ones."""
    pack_configs, pack_inputs = _pack_starter(root, language, trusted, file)
    django = root is not None and (root / "manage.py").is_file()
    from untitled3000.core.cpp import guess_program, is_cpp_project

    cpp = (
        _CPP_STARTER.format(program=guess_program(root))
        if root is not None and is_cpp_project(root)
        else ""
    )
    cpp_inputs = (
        """
    {"id": "pid", "description": "Process id to attach to", "default": ""},"""
        if cpp
        else ""
    )
    dj = (
        """
    {
      "name": "Django: runserver",
      "type": "python",
      "request": "launch",
      "program": "${workspaceFolder}/manage.py",
      "args": ["runserver", "--noreload"], // --noreload: the debugger follows one process
      "django": true, // break in Django templates too
    },"""
        if django
        else ""
    )
    return f"""// Debug configurations for this project (JSONC: comments, trailing commas).
// Variables: ${{workspaceFolder}}, ${{file}}, ${{fileDirname}}, ${{fileBasename}},
// ${{relativeFile}}, ${{env:NAME}}, ${{input:ID}} (asked when the configuration starts).
// Interpreter: "python" if given, else the project's .venv / venv, else python on PATH.
{{
  "configurations": [{cpp}{pack_configs}
    {{
      "name": "Python: Current File",
      "type": "python",
      "request": "launch",
      "program": "${{file}}",
      "args": [],
      "cwd": "${{workspaceFolder}}",
      // "env": {{"MY_VAR": "1"}},
      // "justMyCode": false, // also step into libraries
      // "stopOnEntry": true, // stop on the first line
    }},
    {{
      "name": "Python: Module",
      "type": "python",
      "request": "launch",
      "module": "${{input:module}}",
    }},
    {{
      "name": "pytest: Current File",
      "type": "python",
      "request": "launch",
      "pytest": true, // runs "python -m pytest" with the args
      "args": ["${{file}}"],
    }},
    {{
      "name": "pytest: All Tests",
      "type": "python",
      "request": "launch",
      "pytest": true,
    }},{dj}
    {{
      "name": "Attach (localhost:5678)", // to "python -m debugpy --listen 5678 app.py"
      "type": "python",
      "request": "attach",
      "connect": {{"host": "localhost", "port": 5678}},
    }},
  ],
  "inputs": [{cpp_inputs}{pack_inputs}
    {{"id": "module", "description": "Module to run (python -m …)", "default": ""}},
  ],
}}
"""


# == substitution ==============================================================================
def env_value(
    env: Mapping[str, str], name: str, *, case_insensitive: bool = os.name == "nt"
) -> str:
    """``${env:NAME}``: the variable's value, "" when unset. On Windows names ignore case
    like the system does (``${env:Path}`` is ``PATH``; Python's ``os.environ`` copy has
    upper-case keys there)."""
    value = env.get(name)
    if value is not None or not case_insensitive:
        return value or ""
    folded = name.casefold()
    return next((v for k, v in env.items() if k.casefold() == folded), "")


def substitute(
    text: str,
    variables: LaunchVariables,
    *,
    config: str | None = None,
    quote: Callable[[str, re.Match[str]], str] | None = None,
) -> str:
    """Replace ``${…}`` in ``text``; raises :class:`LaunchError` / :class:`MissingInput`.
    ``quote(value, match)`` (a shell command line, :func:`substitute_shell`) turns each
    value into text that the shell passes on unchanged."""

    def one(m: re.Match[str]) -> str:
        v = value(m)
        return quote(v, m) if quote is not None else v

    def value(m: re.Match[str]) -> str:
        name = m.group(1).strip()
        if name.startswith("env:"):
            return env_value(variables.env, name[4:].strip())
        if name.startswith("input:"):
            iid = name[6:].strip()
            if iid not in variables.inputs:
                raise MissingInput(iid, config=config)
            return variables.inputs[iid]
        if name == "pathSeparator":
            return os.sep
        if name in ("workspaceFolder", "workspaceRoot", "workspaceFolderBasename"):
            if not variables.workspace_folder:
                raise LaunchError(f"${{{name}}} needs an open folder", config=config)
            ws = variables.workspace_folder
            return Path(ws).name if name == "workspaceFolderBasename" else ws
        if name in _FILE_VARS:
            if not variables.file:
                raise LaunchError(f"${{{name}}} needs an active file", config=config)
            f = Path(variables.file)
            match name:
                case "file":
                    return str(f)
                case "fileBasename":
                    return f.name
                case "fileBasenameNoExtension":
                    return f.stem
                case "fileDirname":
                    return str(f.parent)
                case "fileExtname":
                    return f.suffix
                case _:  # relativeFile
                    ws = variables.workspace_folder
                    if ws:
                        try:
                            return os.path.relpath(f, ws)
                        except ValueError:  # another drive
                            return str(f)
                    return str(f)
        raise LaunchError(f"unknown variable ${{{name}}}", config=config)

    return _VAR.sub(one, text)


#: What a value in a "build" line cannot hold: the line goes to any program, and only the
#: C runtime's parser reads ``""`` (core/cmd_quote.py) as a quote.
_CMD_UNSAFE = re.compile(r'["\r\n\x00]')


# == shell command lines ("build": "…") ===========================================================
def _shell_state(text: str, end: int, *, windows: bool) -> str | None:
    """The quoting in effect at ``text[end]``: None (unquoted), ``'"'`` or ``"'"`` (POSIX)."""
    state: str | None = None
    i = 0
    while i < end:
        c = text[i]
        if windows:
            if c == '"':
                state = None if state else '"'
            elif c == "^" and state is None:
                i += 1
        elif state is None:
            if c == "\\":
                i += 1
            elif c in "'\"":
                state = c
        elif state == "'":
            if c == "'":
                state = None
        elif c == "\\":
            i += 1
        elif c == '"':
            state = None
        i += 1
    return state


def quote_for_shell(value: str, state: str | None, *, windows: bool, next_char: str = "") -> str:
    """``value`` written so that the shell (``cmd.exe`` on Windows, POSIX ``sh`` elsewhere)
    passes it on as one unchanged piece of text, in the quoting ``state`` it appears in
    (:func:`_shell_state`). Raises :class:`LaunchError` for what cmd.exe cannot carry (a
    double quote, a line break)."""
    if not windows:
        if state is None:
            return shlex.quote(value)
        if state == "'":
            return value.replace("'", "'\\''")
        return re.sub(r'([\\"$`])', r"\\\1", value)
    if _CMD_UNSAFE.search(value):
        raise LaunchError(
            f"{value!r} cannot be passed to cmd.exe safely (it holds a quote or a line break)"
        )
    if state is None:
        return cmd_arg(value)
    # %NAME% expands even inside quotes: leave the quotes around each % and escape it (^%)
    parts = value.split("%")
    out = []
    for i, p in enumerate(parts):
        last = i == len(parts) - 1
        out.append(cmd_segment(p, before_quote=not last or next_char == '"'))
    return '"^%"'.join(out)


def substitute_shell(
    text: str,
    variables: LaunchVariables,
    *,
    config: str | None = None,
    windows: bool = sys.platform == "win32",
) -> str:
    """:func:`substitute` for a command line the shell runs: every value is quoted for the
    place it lands in (unquoted, inside ``"…"`` or ``'…'``), so a file named ``a & b.c``
    stays one argument and never becomes a second command."""

    def quote(v: str, m: re.Match[str]) -> str:
        state = _shell_state(text, m.start(), windows=windows)
        nxt = text[m.end()] if m.end() < len(text) else ""
        return quote_for_shell(v, state, windows=windows, next_char=nxt)

    return substitute(text, variables, config=config, quote=quote)


def resolve(config: LaunchConfig, variables: LaunchVariables) -> LaunchConfig:
    """``config`` with every variable substituted, ``cwd`` defaulted (project folder, else
    the active file's folder) and relative ``program`` / ``cwd`` made absolute."""

    def sub(s: str | None) -> str | None:
        return substitute(s, variables, config=config.name) if s is not None else None

    base = variables.workspace_folder or (
        str(Path(variables.file).parent) if variables.file else None
    )
    cwd = sub(config.cwd) or base
    if cwd and base and not os.path.isabs(cwd):
        cwd = os.path.join(base, cwd)
    program = sub(config.program)
    if program and not os.path.isabs(program) and (cwd or base):
        program = os.path.join(cwd or base or "", program)
    if program:
        program = os.path.normpath(program)
    if cwd:
        cwd = os.path.normpath(cwd)
    python = sub(config.python)
    if python and base and (os.sep in python or "/" in python) and not os.path.isabs(python):
        python = os.path.normpath(os.path.join(base, python))
    return replace(
        config,
        program=program,
        module=sub(config.module),
        args=tuple(substitute(a, variables, config=config.name) for a in config.args),
        cwd=cwd,
        env={k: sub(v) for k, v in config.env.items()},
        python=python,
        build=_sub_build(config.build, variables, config.name),
        extra=_sub_nested(config.extra, variables, config.name),
    )


def _sub_build(
    build: str | tuple[str, ...] | None, variables: LaunchVariables, name: str
) -> str | tuple[str, ...] | None:
    if isinstance(build, str):  # a shell command line: values are quoted for the shell
        return substitute_shell(build, variables, config=name)
    if build:
        return tuple(substitute(b, variables, config=name) for b in build)
    return None


def _sub_nested(v: Any, variables: LaunchVariables, name: str) -> Any:
    if isinstance(v, str):
        return substitute(v, variables, config=name)
    if isinstance(v, Mapping):
        return {k: _sub_nested(x, variables, name) for k, x in v.items()}
    if isinstance(v, list):
        return [_sub_nested(x, variables, name) for x in v]
    return v


def _nested_strings(v: Any) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, Mapping):
        return [s for x in v.values() for s in _nested_strings(x)]
    if isinstance(v, list):
        return [s for x in v for s in _nested_strings(x)]
    return []
