"""Language server definitions (``lsp.servers`` setting) and how their commands are found.

``argv[0]`` of a server command is looked up in this order (first hit wins):

1. the project's virtual environment: ``<root>/.venv`` then ``<root>/venv``
   (``Scripts`` on Windows, ``bin`` elsewhere) — a project pins its own ruff/basedpyright —
   then ``<root>/node_modules/.bin`` (npm tools: a project pins its own ``tsc``; on Windows
   npm writes ``tsc.cmd`` there, which ``PATHEXT`` finds);
2. ``PATH`` (:func:`untitled3000.core.programs.which`: never the current directory);
3. the programs **bundled** with an installed build (:mod:`untitled3000.core.bundled`):
   ``ruff`` and ``basedpyright-langserver`` (run as ``<bundle>/node <bundle>/basedpyright/
   langserver.index.js``) — so Python works right after installing; never when running from
   source;
4. the editor's own environment (the directory of ``sys.executable``, and its ``Scripts``
   subdirectory on Windows) — the servers installed with the editor from source;
5. for LLVM programs (``clangd``): the LLVM install folders
   (:func:`untitled3000.core.toolchain.llvm_bin_dirs`, e.g. ``%ProgramFiles%/LLVM/bin``).

**TypeScript** (``tsc --lsp --stdio``, TypeScript 7+): a ``tsc`` older than 7 has no language
server. Before starting a ``tsc`` command the manager runs ``tsc --version`` once per resolved
program (in the async runtime, never on the GUI thread; :func:`parse_tsc_version`,
:func:`tsc_too_old`) and reports an old one like a missing server.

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
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from untitled3000.core import bundled, cpp, programs, syntax, toolchain
from untitled3000.services.lsp.capabilities import FEATURES

log = logging.getLogger(__name__)

IS_WINDOWS = os.name == "nt"
# clangd's textDocument/switchSourceHeader: no capability announces it, so it is not one of
# capabilities.FEATURES; it can still be listed in "disabled_features"
SWITCH_SOURCE_HEADER = "switch_source_header"
VENV_DIRS = (".venv", "venv")
NODE_BIN = ("node_modules", ".bin")  # where npm puts the programs of a project's packages
TSC_MIN_MAJOR = 7  # the first TypeScript with its own language server (tsc --lsp)
# in the message of a too old tsc: the status bar recognises it by this text
TSC_OLD_MARK = f"needs TypeScript {TSC_MIN_MAJOR} or newer"


@dataclass(frozen=True, eq=True)
class ServerSpec:
    name: str
    command: tuple[str, ...]
    languages: tuple[str, ...]
    initialization_options: Any = None
    settings: Mapping[str, Any] = field(default_factory=dict)  # workspace/configuration tree
    disabled_features: frozenset[str] = frozenset()
    # added to the editor's environment (None: removed — a language pack's start hook)
    env: Mapping[str, str | None] = field(default_factory=dict)
    enabled: bool = True
    # a language pack's "start" hook ("module:function"; API 1.8.0) and the pack's settings
    # it reads (a change of either restarts the server)
    hook: str = ""
    pack_settings: Mapping[str, Any] = field(default_factory=dict)

    __hash__ = None  # type: ignore[assignment]  # mappings inside: compare, never hash

    def handles(self, language_id: str, uri: str | None = None) -> bool:
        """The server is for a file of syntax ``language_id`` (``uri``: the file). ``languages``
        lists syntax ids, or the ids sent on the wire (:func:`wire_language_id`) — then it
        serves the files announced with that id: ``["typescript"]`` serves ``.ts`` only."""
        if not self.enabled:
            return False
        # the syntax, or the language it extends (a language pack's split-off language)
        if any(x in self.languages for x in syntax.REGISTRY.family(language_id)):
            return True
        return uri is not None and wire_language_id(language_id, uri) in self.languages

    def serves_syntax(self, language_id: str) -> bool:
        """Enabled and for some file of ``language_id`` (or of the language it extends)."""
        ids = self.syntax_ids
        return self.enabled and any(x in ids for x in syntax.REGISTRY.family(language_id))

    @property
    def syntax_ids(self) -> frozenset[str]:
        """The syntaxes (editor language ids) ``languages`` can match: wire ids mapped back
        (``typescript`` → ``javascript``); for decisions made without a file."""
        wire = syntax.REGISTRY.wire_syntax()
        return frozenset(wire.get(x, x) for x in self.languages) | frozenset(self.languages)

    def same_process(self, other: ServerSpec) -> bool:
        """Equal in everything that needs a restart to change."""
        return (
            self.command == other.command
            and self.languages == other.languages
            and self.initialization_options == other.initialization_options
            and dict(self.env) == dict(other.env)
            and self.enabled == other.enabled
            and self.hook == other.hook
            and dict(self.pack_settings) == dict(other.pack_settings)
            # a hook may derive anything from the settings: a change restarts the server
            and (not self.hook or dict(self.settings) == dict(other.settings))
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
    project_dirs: Sequence[str] = (),
    extra_dirs: Sequence[Path] = (),
) -> list[str] | None:
    """``argv`` with ``argv[0]`` resolved to an absolute executable (a bundled program may
    need more than one word: ``[node, script]``), or ``None`` if not found.

    ``trusted``: the project folder is trusted — only then its virtual environment, the
    ``project_dirs`` (folders of the project a language pack names, searched first:
    ``vendor/bin``) and commands relative to it are used. ``extra_dirs``: absolute folders
    searched last (a language pack's hook names them; those inside the project only when
    ``trusted``). ``search_path`` overrides ``PATH``, ``tools`` the bundle folder (tests)."""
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
        for rel in project_dirs:
            d = root / rel
            if d.is_dir():
                candidates.append(programs.which(exe, path=str(d)))
        for name in VENV_DIRS:
            d = _bin_dir(root / name)
            if d.is_dir():
                candidates.append(programs.which(exe, path=str(d)))
        node_bin = root.joinpath(*NODE_BIN)
        if node_bin.is_dir():
            candidates.append(programs.which(exe, path=str(node_bin)))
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
    for d in extra_dirs:
        if not trusted and _inside(d, root):
            continue
        if d.is_dir():
            found = programs.which(exe, path=str(d))
            if found:
                return [found, *rest]
    return None


#: variables whose value is a list of folders / files a program loads code from
PATH_LIKE_ENV = frozenset(
    {
        "PATH", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "NODE_PATH",
        "LD_LIBRARY_PATH", "LD_PRELOAD", "DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES", "GEM_PATH", "GEM_HOME", "PERL5LIB", "RUBYLIB", "CLASSPATH",
        "LUA_PATH", "LUA_CPATH",
    }
)  # fmt: skip


def confine_hook_launch(
    command: Sequence[str],
    env: Mapping[str, str | None],
    root: Path | None,
    *,
    trusted: bool,
) -> tuple[str | None, dict[str, str | None], tuple[str, ...]]:
    """What a language pack's start hook returned, held to an untrusted folder's rules
    (API 1.8.0): ``(refusal, env, notes)``. In an untrusted folder an absolute program
    inside the project is refused, and entries of path-like variables (:data:`PATH_LIKE_ENV`)
    inside the project or relative (they would resolve in the project) are dropped, each
    with a note. A trusted folder or no project: everything as it came."""
    env = dict(env)
    if trusted or root is None:
        return None, env, ()
    if command:
        exe = os.path.expandvars(os.path.expanduser(command[0]))
        if os.path.isabs(exe) and _inside(Path(exe), root):
            return f"{command[0]} is inside the untrusted folder {root}: not started", env, ()
    notes: list[str] = []
    for name, value in list(env.items()):
        if value is None or name.upper() not in PATH_LIKE_ENV:
            continue
        kept: list[str] = []
        for entry in value.split(os.pathsep):
            p = os.path.expandvars(os.path.expanduser(entry))
            if entry and (not os.path.isabs(p) or _inside(Path(p), root)):
                notes.append(f"{name}: {entry} dropped (inside the untrusted folder)")
            else:
                kept.append(entry)
        if kept:
            env[name] = os.pathsep.join(kept)
        else:
            del env[name]  # nothing left: the editor's own value
    return None, env, tuple(notes)


def _inside(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return True  # cannot tell: treat it as the project's


def find_program(
    names: Sequence[str],
    root: Path,
    *,
    trusted: bool,
    project_dirs: Sequence[str] = (),
    extra_dirs: Sequence[str | Path] = (),
    search_path: str | None = None,
) -> str | None:
    """The absolute path of the first of ``names`` found the way :func:`resolve_command`
    finds a server's program (a bundled program that needs an interpreter does not count),
    then in ``extra_dirs`` — ``ServerStart.find_program`` of a language pack's hook."""
    dirs = tuple(Path(d) for d in extra_dirs)
    for name in names:
        found = resolve_command(
            [name], root, search_path=search_path, trusted=trusted,
            project_dirs=project_dirs, extra_dirs=dirs,
        )  # fmt: skip
        if found is not None and len(found) == 1:
            return found[0]
    return None


def _is_llvm_tool(exe: str) -> bool:
    return Path(exe).stem.lower().startswith(("clangd", "clang-format"))


# == TypeScript ================================================================================
def is_tsc(argv: Sequence[str]) -> bool:
    """``argv`` runs ``tsc`` (``tsc``, ``tsc.cmd``, a full path to it …) as a language server."""
    return bool(argv) and Path(argv[0]).stem.lower() == "tsc" and "--lsp" in argv


def parse_tsc_version(output: str) -> tuple[int, ...] | None:
    """The version in the output of ``tsc --version`` (``Version 7.0.2``; ``6.0.3`` of
    older ones); None when it is not there."""
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", output)
    return tuple(int(g) for g in m.groups() if g is not None) if m else None


def tsc_too_old(version: tuple[int, ...] | None) -> bool:
    """A known version below :data:`TSC_MIN_MAJOR` (an unreadable one is tried anyway)."""
    return version is not None and version[0] < TSC_MIN_MAJOR


# == clangd =====================================================================================
COMPILE_COMMANDS_FLAG = "--compile-commands-dir"


def is_clangd(spec: ServerSpec) -> bool:
    """The spec runs clangd (``clangd``, ``clangd-18``, a full path to ``clangd.exe`` …)."""
    return bool(spec.command) and Path(spec.command[0]).stem.lower().startswith("clangd")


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
# wire language id → the one syntax it is a variant of
def wire_language_id(language_id: str, uri: str) -> str:
    """The ``languageId`` sent in ``didOpen``: the syntax's ``lsp_ids`` entry for the file's
    extension (:meth:`~untitled3000.core.syntax.SyntaxDef.lsp_id`: the one C/C++ syntax
    announces ``.c`` files as ``c``, the one JavaScript syntax ``typescript`` /
    ``typescriptreact`` / ``javascriptreact`` by extension; language packs bring their own),
    else the syntax id. (A server's ``languages`` are syntax ids; this only changes what is
    sent.)"""
    if not syntax.is_known(language_id):
        return language_id
    return syntax.get_syntax(language_id).lsp_id(PurePosixPath(uri.rsplit("/", 1)[-1]))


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
    """Spec settings plus ``python.pythonPath`` for Python servers (see module doc), then the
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
        if command is None and languages is None:
            # e.g. only "enabled": false for a language pack's server while that pack is
            # disabled: incomplete without the pack, not a mistake
            log.debug("lsp.servers.%s: no command and languages (a pack's server?)", name)
            continue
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
        unknown = [  # a feature name, or a request method by name ("rust-analyzer/…")
            f for f in disabled if f not in FEATURES and f != SWITCH_SOURCE_HEADER and "/" not in f
        ]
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
            )
        )
    if clangd is not None:
        if not isinstance(clangd, Mapping):
            log.warning("lsp.clangd: expected an object")
        else:
            out = [apply_clangd_options(s, clangd) for s in out]
    return out
