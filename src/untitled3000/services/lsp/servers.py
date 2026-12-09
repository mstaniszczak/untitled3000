"""Language server definitions (``lsp.servers`` setting) and how their commands are found.

``argv[0]`` of a server command is looked up in this order (first hit wins):

1. the project's virtual environment: ``<root>/.venv`` then ``<root>/venv``
   (``Scripts`` on Windows, ``bin`` elsewhere) — a project pins its own ruff/basedpyright;
2. ``PATH`` (:func:`untitled3000.core.programs.which`: never the current directory);
3. the programs **bundled** with an installed build (:mod:`untitled3000.core.bundled`):
   ``ruff`` and ``basedpyright-langserver`` (run as ``<bundle>/node <bundle>/basedpyright/
   langserver.index.js``) — so Python works right after installing; never when running from
   source;
4. the editor's own environment (the directory of ``sys.executable``, and its ``Scripts``
   subdirectory on Windows) — the servers installed with the editor from source;
5. for LLVM programs (``clangd``): the LLVM install folders
   (:func:`untitled3000.core.toolchain.llvm_bin_dirs`, e.g. ``%ProgramFiles%/LLVM/bin``).

A path with a directory part is used as is (relative paths are relative to the project) —
a configured absolute command is never replaced by a bundled one.

**Untrusted folders** (``trusted=False``, :mod:`untitled3000.core.trust`): the project's
``.venv`` / ``venv`` is not searched, a relative command (inside the project) is not used,
and Python servers are given an interpreter the project did not choose (``PATH``, else the
bundled one) — never the project's. ``PATH`` lookups never search the current directory
(:func:`untitled3000.core.programs.which`).

Python servers get an interpreter: when ``<root>/.venv`` (or ``venv``) has one and the
spec's settings do not set ``python.pythonPath`` themselves, it is added there — that is the
key basedpyright reads (``workspace/configuration`` section ``python``); servers that do not
know it ignore it. Without a project venv and without ``python`` on ``PATH`` (which the
server finds itself) the bundled Python is used, so the standard library resolves.

**Overlays** (:func:`effective_settings` ``overlays``, :func:`merge_overlay`): settings the
editor adds for one project — e.g. Docker support's ``extraPaths`` for the packages copied
out of a container — merged over the spec settings without overriding the user's values.

**clangd** (C / C++): a spec whose program is ``clangd`` gets the options of the ``lsp.clangd``
settings section (:func:`apply_clangd_options`: program path, ``--background-index``,
``--header-insertion``, ``--clang-tidy``, ``--query-driver``, ``--compile-commands-dir``,
extra arguments, ``fallbackFlags``); flags already in its ``command`` win. At start
(:func:`effective_command`) a relative ``--compile-commands-dir`` is made absolute against
the project, and without one the project's build trees are searched for a
``compile_commands.json`` that clangd would not find by itself
(:func:`untitled3000.core.cpp.find_compile_commands_dir`).
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from untitled3000.core import bundled, cpp, programs, toolchain
from untitled3000.core.syntax import get_syntax
from untitled3000.services.lsp.capabilities import FEATURES

log = logging.getLogger(__name__)

IS_WINDOWS = os.name == "nt"
# clangd's textDocument/switchSourceHeader: no capability announces it, so it is not one of
# capabilities.FEATURES; it can still be listed in "disabled_features"
SWITCH_SOURCE_HEADER = "switch_source_header"
VENV_DIRS = (".venv", "venv")
# a trusted project's own program folders, looked in after its virtual environment: npm's
# (typescript, intelephense, … installed with `npm install --save-dev`) and Composer's
# (phpactor, php-cs-fixer … installed with `composer require --dev`)
PROJECT_BIN_DIRS = (("node_modules", ".bin"), ("vendor", "bin"))


@dataclass(frozen=True, eq=True)
class ServerSpec:
    name: str
    command: tuple[str, ...]
    languages: tuple[str, ...]
    initialization_options: Any = None
    settings: Mapping[str, Any] = field(default_factory=dict)  # workspace/configuration tree
    disabled_features: frozenset[str] = frozenset()
    env: Mapping[str, str] = field(default_factory=dict)  # added to the editor's environment
    enabled: bool = True
    install: str = ""  # how to install the server, for the "not installed" message
    # ask for diagnostics (``textDocument/diagnostic``) instead of waiting for them to be
    # published: for servers that only answer requests (TypeScript 7)
    pull_diagnostics: bool = False
    # the server runs code of the project (phpactor loads its Composer autoloader,
    # typescript-language-server its tsserver): never started in a folder that is not trusted
    trusted_only: bool = False

    __hash__ = None  # type: ignore[assignment]  # mappings inside: compare, never hash

    def handles(self, language_id: str) -> bool:
        return self.enabled and language_id in self.languages

    def same_process(self, other: ServerSpec) -> bool:
        """Equal in everything that needs a restart to change."""
        return (
            self.command == other.command
            and self.languages == other.languages
            and self.initialization_options == other.initialization_options
            and dict(self.env) == dict(other.env)
            and self.enabled == other.enabled
            and self.pull_diagnostics == other.pull_diagnostics
            and self.trusted_only == other.trusted_only
        )


def _bin_dir(venv: Path) -> Path:
    return venv / ("Scripts" if IS_WINDOWS else "bin")


def find_venv(root: Path) -> Path | None:
    for name in VENV_DIRS:
        d = root / name
        if (d / "pyvenv.cfg").is_file() or _bin_dir(d).is_dir():
            return d
    return None


def venv_python(root: Path, *, trusted: bool = True) -> Path | None:
    """The interpreter of the project's ``.venv`` / ``venv``; None without one, or when the
    folder is not ``trusted``."""
    if not trusted:
        return None
    venv = find_venv(root)
    if venv is None:
        return None
    exe = _bin_dir(venv) / ("python.exe" if IS_WINDOWS else "python")
    return exe if exe.is_file() else None


def path_python(search_path: str | None = None) -> str | None:
    """``python`` on ``PATH`` (``python3`` first on POSIX); on Windows the Microsoft Store
    alias in ``WindowsApps`` is skipped: it opens the Store instead of running Python.
    ``search_path`` overrides ``PATH`` (tests)."""
    names = ["python"] if IS_WINDOWS else ["python3", "python"]
    path = search_path if search_path is not None else os.environ.get("PATH", "")
    for d in path.split(os.pathsep):
        if not d or (IS_WINDOWS and "windowsapps" in d.lower()):
            continue
        for n in names:
            found = programs.which(n, path=d)
            if found:
                return found
    return None


def _editor_dirs() -> list[Path]:
    exe_dir = Path(sys.executable).parent
    dirs = [exe_dir]
    if IS_WINDOWS and exe_dir.name.lower() != "scripts":
        dirs.append(exe_dir / "Scripts")
    return dirs


def resolve_command(
    argv: Sequence[str],
    root: Path,
    *,
    search_path: str | None = None,
    tools: Path | None = None,
    trusted: bool = False,
) -> list[str] | None:
    """``argv`` with ``argv[0]`` resolved to an absolute executable (a bundled program may
    need more than one word: ``[node, script]``), or ``None`` if not found.

    ``trusted``: the project folder is trusted — only then its virtual environment and
    commands relative to it are used. ``search_path`` overrides ``PATH``, ``tools`` the
    bundle folder (tests)."""
    if not argv:
        return None
    exe, rest = argv[0], list(argv[1:])
    if os.path.dirname(exe):
        p = Path(os.path.expandvars(os.path.expanduser(exe)))
        if not p.is_absolute():
            if not trusted:
                log.warning("LSP: %s is inside an untrusted folder: not started", exe)
                return None
            p = root / p
        found = programs.which(str(p))
        return [found, *rest] if found else None
    candidates: list[str | None] = []
    if trusted:
        for name in VENV_DIRS:
            d = _bin_dir(root / name)
            if d.is_dir():
                candidates.append(programs.which(exe, path=str(d)))
        for parts in PROJECT_BIN_DIRS:
            d = root.joinpath(*parts)
            if d.is_dir():
                candidates.append(programs.which(exe, path=str(d)))
    candidates.append(programs.which(exe, path=search_path))
    for c in candidates:
        if c:
            return [c, *rest]
    shipped = bundled.program(exe, tools)
    if shipped is not None:
        log.info("LSP: using the bundled %s (%s)", exe, shipped[0])
        return [*shipped, *rest]
    for d in _editor_dirs():
        if d.is_dir():
            found = programs.which(exe, path=str(d))
            if found:
                return [found, *rest]
    if _is_llvm_tool(exe):
        found = toolchain.find_program(exe, extra_dirs=toolchain.llvm_bin_dirs(), search_path="")
        if found:
            return [found, *rest]
    return None


def _is_llvm_tool(exe: str) -> bool:
    return Path(exe).stem.lower().startswith(("clangd", "clang-format"))


# == clangd =====================================================================================
COMPILE_COMMANDS_FLAG = "--compile-commands-dir"


def is_clangd(spec: ServerSpec) -> bool:
    """The spec runs clangd (``clangd``, ``clangd-18``, a full path to ``clangd.exe`` …)."""
    return bool(spec.command) and Path(spec.command[0]).stem.lower().startswith("clangd")


def is_twiggy(spec: ServerSpec) -> bool:
    """The spec runs twiggy, the Twig language server (``twiggy-language-server``, a full
    path, ``twiggy-language-server.cmd`` …) — by its program, which only a trusted folder can
    change, not by its languages."""
    return bool(spec.command) and Path(spec.command[0]).stem.lower().startswith("twiggy")


def _has_flag(argv: Sequence[str], flag: str) -> bool:
    return any(a == flag or a.startswith(flag + "=") for a in argv)


def clangd_args(options: Mapping[str, Any]) -> list[str]:
    """Command-line flags for the ``lsp.clangd`` settings (see ``default_settings.jsonc``)."""
    out: list[str] = []
    bg = options.get("background_index", True)
    out.append("--background-index" if bg else "--background-index=false")
    insertion = options.get("header_insertion", "never")
    if isinstance(insertion, str) and insertion:
        out.append(f"--header-insertion={insertion}")
    if options.get("clang_tidy"):
        out.append("--clang-tidy")
    drivers = options.get("query_driver") or []
    if isinstance(drivers, str):
        drivers = [drivers]
    drivers = [d for d in drivers if isinstance(d, str) and d]
    if drivers:
        out.append("--query-driver=" + ",".join(drivers))
    ccdir = options.get("compile_commands_dir")
    if isinstance(ccdir, str) and ccdir:
        out.append(f"{COMPILE_COMMANDS_FLAG}={ccdir}")
    extra = options.get("args") or []
    out += [a for a in extra if isinstance(a, str)]
    return out


def apply_clangd_options(spec: ServerSpec, options: Mapping[str, Any] | None) -> ServerSpec:
    """``spec`` (a clangd spec) with the ``lsp.clangd`` options applied: ``path`` replaces
    the program, each flag is appended unless the command already has it, ``fallback_flags``
    become ``initializationOptions.fallbackFlags``."""
    if not is_clangd(spec) or options is None:
        return spec
    command = list(spec.command)
    path = options.get("path")
    if isinstance(path, str) and path:
        command[0] = path
    for arg in clangd_args(options):
        flag = arg.split("=", 1)[0]
        if not arg.startswith("-") or not _has_flag(command, flag):
            command.append(arg)
    init = spec.initialization_options
    flags = options.get("fallback_flags") or []
    flags = [f for f in flags if isinstance(f, str)]
    if flags and (init is None or isinstance(init, Mapping)):
        init = dict(init or {})
        init.setdefault("fallbackFlags", flags)
    return replace(spec, command=tuple(command), initialization_options=init)


def effective_command(spec: ServerSpec, root: Path) -> tuple[str, ...]:
    """``spec.command`` as started for the project ``root`` (clangd: an absolute
    ``--compile-commands-dir``, found in the project's build trees when not configured)."""
    if not is_clangd(spec):
        return spec.command
    out: list[str] = []
    configured = False
    for arg in spec.command:
        if arg.startswith(COMPILE_COMMANDS_FLAG + "="):
            configured = True
            value = os.path.expandvars(os.path.expanduser(arg.split("=", 1)[1]))
            p = Path(value)
            arg = f"{COMPILE_COMMANDS_FLAG}={p if p.is_absolute() else root / p}"
        elif arg == COMPILE_COMMANDS_FLAG:
            configured = True
        out.append(arg)
    if not configured:
        found = cpp.find_compile_commands_dir(root)
        if found is not None:
            out.append(f"{COMPILE_COMMANDS_FLAG}={found}")
    return tuple(out)


# == language ids on the wire ===================================================================
def wire_language_id(language_id: str, uri: str) -> str:
    """The ``languageId`` sent in ``didOpen``: our syntax id, except where one syntax of ours
    is several LSP languages, by the file's extension (``SyntaxDef.lsp_ids``: ``c`` for
    ``.c`` files of the one C/C++ syntax, ``javascriptreact`` / ``typescriptreact`` for
    ``.jsx`` / ``.tsx``, ``jsonc`` for ``.jsonc``)."""
    sdef = get_syntax(language_id)
    return sdef.lsp_language_id(uri) if sdef.id == language_id else language_id


def fallback_python(
    root: Path,
    *,
    search_path: str | None = None,
    tools: Path | None = None,
    trusted: bool = False,
) -> str | None:
    """The interpreter a Python language server should be told about: the project's venv
    one (``trusted`` folders only), else ``None`` when ``python`` is on ``PATH`` (the server
    finds it itself) — in an untrusted folder that ``python``'s absolute path, so the server
    never looks for one inside the project —, else the bundled Python (``None`` without a
    bundle). Blocking (file checks)."""
    py = venv_python(root, trusted=trusted)
    if py is not None:
        return str(py)
    on_path = path_python(search_path)
    if on_path is not None:
        return None if trusted else on_path
    shipped = bundled.program("python", tools)
    return shipped[0] if shipped else None


def effective_settings(
    spec: ServerSpec,
    root: Path,
    *,
    search_path: str | None = None,
    tools: Path | None = None,
    overlays: Sequence[Mapping[str, Any]] = (),
    trusted: bool = False,
) -> dict[str, Any]:
    """Spec settings plus ``python.pythonPath`` for Python servers (see module doc) and
    ``twiggy.framework: "ignore"`` for twiggy (:func:`is_twiggy`) in a folder that is not
    trusted, then the
    ``overlays`` (settings the editor adds for this project, e.g. the container packages of
    Docker support) merged in with :func:`merge_overlay`."""
    settings: dict[str, Any] = _deep_copy(spec.settings)
    if "python" in spec.languages:
        section = settings.get("python")
        if not (isinstance(section, dict) and "pythonPath" in section):
            py = fallback_python(root, search_path=search_path, tools=tools, trusted=trusted)
            if py is not None:
                if not isinstance(section, dict):
                    section = {}
                    settings["python"] = section
                section["pythonPath"] = str(py)
    if not trusted and is_twiggy(spec):
        # twiggy runs the project's bin/console (PHP code of the project) to learn its routes
        # and Twig functions: not in a folder that is not trusted
        section = settings.get("twiggy")
        if not isinstance(section, dict):
            section = {}
            settings["twiggy"] = section
        section["framework"] = "ignore"
    for overlay in overlays:
        merge_overlay(settings, _analysis_alias(settings, overlay))
    return settings


def merge_overlay(settings: dict[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    """Merge ``overlay`` into ``settings`` in place: objects recursively, lists concatenated
    (the settings' items first, duplicates dropped), and for anything else the value already
    in ``settings`` wins — the user's own configuration is never overridden."""
    for key, value in overlay.items():
        have = settings.get(key)
        if key not in settings:
            settings[key] = _deep_copy(value)
        elif isinstance(have, dict) and isinstance(value, Mapping):
            merge_overlay(have, value)
        elif isinstance(have, list) and isinstance(value, list):
            have.extend(_deep_copy(v) for v in value if v not in have)
    return settings


def _analysis_alias(settings: Mapping[str, Any], overlay: Mapping[str, Any]) -> Mapping[str, Any]:
    """basedpyright reads ``basedpyright.analysis`` and only without that section the older
    ``python.analysis``: an overlay's ``basedpyright.analysis`` goes to ``python.analysis``
    when the settings use only that one (a new ``basedpyright`` section would hide it)."""
    based = overlay.get("basedpyright")
    py = settings.get("python")
    if (
        not isinstance(based, Mapping)
        or "analysis" not in based
        or "basedpyright" in settings
        or not (isinstance(py, Mapping) and isinstance(py.get("analysis"), Mapping))
    ):
        return overlay
    rest = {k: v for k, v in overlay.items() if k != "basedpyright"}
    based_rest = {k: v for k, v in based.items() if k != "analysis"}
    if based_rest:
        rest["basedpyright"] = based_rest
    py_overlay = dict(rest.get("python") or {})
    py_overlay["analysis"] = based["analysis"]
    rest["python"] = py_overlay
    return rest


def _deep_copy(v: Any) -> Any:
    if isinstance(v, Mapping):
        return {str(k): _deep_copy(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_deep_copy(x) for x in v]
    return v


def lookup_section(settings: Mapping[str, Any], section: str | None) -> Any:
    """``workspace/configuration`` lookup: dotted ``section`` path, ``None`` if missing."""
    if not section:
        return _deep_copy(settings)
    node: Any = settings
    for part in section.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return None
        node = node[part]
    return _deep_copy(node)


def specs_from_settings(
    servers: Mapping[str, Any] | None, *, clangd: Mapping[str, Any] | None = None
) -> list[ServerSpec]:
    """``lsp.servers`` (name → object) → specs, in the configured order (= priority for
    single-answer requests). Invalid entries are logged and skipped. ``clangd`` = the
    ``lsp.clangd`` section, applied to clangd specs (:func:`apply_clangd_options`)."""
    out: list[ServerSpec] = []
    for name, raw in (servers or {}).items():
        if not isinstance(raw, Mapping):
            log.warning("lsp.servers.%s: expected an object", name)
            continue
        command = raw.get("command")
        languages = raw.get("languages")
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(c, str) for c in command)
        ):
            log.warning("lsp.servers.%s.command: expected a non-empty list of strings", name)
            continue
        if not isinstance(languages, list) or not all(isinstance(x, str) for x in languages):
            log.warning("lsp.servers.%s.languages: expected a list of language ids", name)
            continue
        disabled = raw.get("disabled_features") or []
        unknown = [f for f in disabled if f not in FEATURES and f != SWITCH_SOURCE_HEADER]
        if unknown:
            log.warning("lsp.servers.%s.disabled_features: unknown %s", name, unknown)
        settings = raw.get("settings") or {}
        env = raw.get("env") or {}
        out.append(
            ServerSpec(
                name=str(name),
                command=tuple(command),
                languages=tuple(languages),
                initialization_options=raw.get("initialization_options"),
                settings=settings if isinstance(settings, Mapping) else {},
                disabled_features=frozenset(str(f) for f in disabled),
                env={str(k): str(v) for k, v in env.items()} if isinstance(env, Mapping) else {},
                enabled=bool(raw.get("enabled", True)),
                install=str(raw.get("install") or ""),
                pull_diagnostics=bool(raw.get("pull_diagnostics", False)),
                trusted_only=bool(raw.get("trusted_only", False)),
            )
        )
    if clangd is not None:
        if not isinstance(clangd, Mapping):
            log.warning("lsp.clangd: expected an object")
        else:
            out = [apply_clangd_options(s, clangd) for s in out]
    return out
