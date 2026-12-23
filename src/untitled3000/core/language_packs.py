"""Language packs (plugin API 1.8.0): the ``contributes`` keys ``languages``, ``lexers``,
``lsp_servers``, ``debuggers`` and ``formatters`` of a ``plugin.json`` — their shapes and
checks (pure, no wx). The contract is ``docs/dev/language-packs.md``.

:func:`parse_pack` reads them into a :class:`LanguagePack`; like the rest of the manifest
every wrong value is one problem (messages a pack author reads, keys and values written as
in JSON), unknown keys are warnings. Checks that need wx (does Scintilla have that
``STC_LEX_*``?) are the plugin host's. Test vectors: ``tests/vectors/language_packs/``.

:func:`substitute_tool` turns a :class:`ToolCommand` into the argv of one OS with the
placeholders (``${node}``, ``${python}``, ``${plugin_dir}``, ``${plugin_python}``,
``${plugin_bin}``) filled in.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from untitled3000.core import jsonc
from untitled3000.core.syntax import MATCHABLE_BRACKETS, RESERVED_IDS, SYNTAXES, SyntaxDef

_q = jsonc.quote

#: the editor version that understands language packs (``min_editor_version``)
MIN_EDITOR_VERSION = "0.10.0"
CONTRIB_KEYS = ("languages", "lexers", "lsp_servers", "debuggers", "formatters")

ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_LEXER_RE = re.compile(r"^STC_LEX_[A-Z0-9_]+$")
_STYLE_RE = re.compile(r"^STC_[A-Z0-9_]+$")
_SCOPE_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)*$")
_SHEBANG_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,64}$")
_WIRE_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.+-]{0,63}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PLACEHOLDER_RE = re.compile(r"\$\{([^}]*)\}")
#: ``"module:function"`` of a hook (like ``entry``)
HOOK_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*$")
SERVER_HOOKS = ("start",)
DEBUGGER_HOOKS = ("start", "templates")
MAX_MARKERS = 32
MAX_STARTER_BYTES = 64 * 1024  # a debugger's starter_file
MAX_KEYWORD_SETS = 9
MAX_TEXT = 128  # patterns, prefixes, hints' cousins: short literal texts

OS_KEYS = ("windows", "macos", "linux", "default")
type OsKey = Literal["windows", "macos", "linux"]
TOOL_PLACEHOLDERS = frozenset({"node", "python", "plugin_dir", "plugin_python", "plugin_bin"})
ENV_PLACEHOLDERS = frozenset({"plugin_python", "plugin_bin"})
FILE_PLACEHOLDERS = frozenset({"file", "fileDirname", "fileBasename", "workspaceFolder"})
PORT_PLACEHOLDER = "port"

#: Python is the editor's own: no pack claims its extensions, file names or servers
_PY = next(s for s in SYNTAXES if s.id == "python")
PROTECTED_EXTENSIONS = frozenset(_PY.extensions)
PROTECTED_FILENAMES = frozenset(_PY.filenames)
PROTECTED_SERVERS = frozenset({"basedpyright", "ruff"})
PROTECTED_DEBUGGERS = frozenset({"python"})


@dataclass(frozen=True, slots=True)
class ToolCommand:
    """A program the editor starts: one argv per OS (``default`` for the others) and the
    project folders searched first for its program (trusted folders only)."""

    argv: Mapping[str, tuple[str, ...]]
    project_dirs: tuple[str, ...] = ()

    def for_os(self, os_key: OsKey) -> tuple[str, ...] | None:
        """The argv on ``os_key``; None when the tool does not exist there."""
        return self.argv.get(os_key) or self.argv.get("default")

    def placeholders(self) -> set[str]:
        return {
            m.group(1) for a in self.argv.values() for s in a for m in _PLACEHOLDER_RE.finditer(s)
        }


@dataclass(frozen=True, slots=True)
class LexerContribution:
    language: str
    lexer: str  # STC_LEX_* name
    keywords: tuple[str, ...] = ()
    styles: Mapping[str, str] = field(default_factory=dict)
    properties: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ServerContribution:
    name: str
    command: ToolCommand
    languages: tuple[str, ...]
    settings: Mapping[str, Any] = field(default_factory=dict)
    initialization_options: Any = None
    env: Mapping[str, str] = field(default_factory=dict)
    disabled_features: tuple[str, ...] = ()
    enabled: bool = True
    install_hint: str = ""
    replaces: tuple[str, ...] = ()
    trusted_only: bool = True
    hooks: Mapping[str, str] = field(default_factory=dict)  # call point → "module:function"


@dataclass(frozen=True, slots=True)
class DebuggerContribution:
    type: str
    label: str
    command: ToolCommand
    transport: Literal["stdio", "tcp"] = "stdio"
    languages: tuple[str, ...] = ()
    adapter_id: str = ""
    launch_templates: tuple[Mapping[str, Any], ...] = ()
    inputs: tuple[Mapping[str, str], ...] = ()
    default_arguments: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    install_hint: str = ""
    hooks: Mapping[str, str] = field(default_factory=dict)  # call point → "module:function"
    project_markers: tuple[str, ...] = ()  # files / globs of a project that offer templates
    starter_file: str = ""  # JSONC configurations for a new launch.json (pack-relative)
    can_pause: bool = True  # False: the adapter cannot interrupt a running program (API 1.10.0)


@dataclass(frozen=True, slots=True)
class FormatterContribution:
    name: str
    languages: tuple[str, ...]
    command: ToolCommand
    title: str = ""
    mode: Literal["stdin", "temp_file"] = "stdin"
    exit_codes: tuple[int, ...] = (0,)
    cwd: Literal["project", "file"] = "project"
    env: Mapping[str, str] = field(default_factory=dict)
    on_save: bool = False
    order: int = 100
    timeout_ms: int | None = None
    enabled: bool = True
    install_hint: str = ""
    trusted_only: bool = True


@dataclass(frozen=True, slots=True)
class LanguagePack:
    """What one manifest contributes as a language pack (all empty: not a pack)."""

    languages: tuple[SyntaxDef, ...] = ()
    lexers: tuple[LexerContribution, ...] = ()
    servers: tuple[ServerContribution, ...] = ()
    debuggers: tuple[DebuggerContribution, ...] = ()
    formatters: tuple[FormatterContribution, ...] = ()

    @property
    def empty(self) -> bool:
        return not (
            self.languages or self.lexers or self.servers or self.debuggers or self.formatters
        )

    @property
    def has_hooks(self) -> bool:
        """Some server or debugger names a Python hook (the pack needs its code)."""
        return any(s.hooks for s in self.servers) or any(d.hooks for d in self.debuggers)

    def hook_languages(self) -> tuple[str, ...]:
        """The languages of the servers and debuggers with hooks (they activate the pack)."""
        out: list[str] = []
        for x in (*self.servers, *self.debuggers):
            if x.hooks:
                out += [lang for lang in x.languages if lang not in out]
        return tuple(out)


# == helpers ===================================================================================
class _Ctx:
    """Problems / warnings of one manifest, and whether it has a private environment."""

    def __init__(self, problems: list[str], warnings: list[str], private_env: bool) -> None:
        self.problems = problems
        self.warnings = warnings
        self.private_env = private_env

    def bad(self, msg: str) -> None:
        self.problems.append(msg)

    def unknown_keys(self, obj: Mapping[str, Any], known: set[str], where: str) -> None:
        for k in obj:
            if k not in known:
                self.warnings.append(f"{where}unknown key {_q(k)} ignored")


def _id(v: Any, where: str, key: str, c: _Ctx) -> str | None:
    if not isinstance(v, str) or not ID_RE.match(v):
        c.bad(
            f"{where}{_q(key)}: {_q(v)} must be lower case letters, digits, _ and - (starting "
            "with a letter, at most 64)"
        )
        return None
    return v


def _text(obj: Mapping[str, Any], key: str, where: str, c: _Ctx, *, required: bool = False) -> str:
    v = obj.get(key)
    if v is None and not required:
        return ""
    if not isinstance(v, str) or (required and not v.strip()):
        c.bad(f"{where}{_q(key)} must be a non-empty string, not {_q(v)}")
        return ""
    return v


MAX_HINT = 200  # an install hint is one line in the status bar


def _hint(obj: Mapping[str, Any], where: str, c: _Ctx) -> str:
    """``install_hint``: one line of at most :data:`MAX_HINT` characters."""
    v = _text(obj, "install_hint", where, c)
    if len(v) > MAX_HINT or "\n" in v or "\r" in v:
        c.bad(f'{where}"install_hint" must be one line of at most {MAX_HINT} characters')
        return ""
    return v


def _bool(obj: Mapping[str, Any], key: str, default: bool, where: str, c: _Ctx) -> bool:
    v = obj.get(key, default)
    if not isinstance(v, bool):
        c.bad(f"{where}{_q(key)} must be true or false, not {_q(v)}")
        return default
    return v


def _strings(
    obj: Mapping[str, Any],
    key: str,
    where: str,
    c: _Ctx,
    *,
    check: Callable[[str], str | None] | None = None,
) -> tuple[str, ...]:
    """A list of strings (``check(s)`` → a problem text or None)."""
    v = obj.get(key, [])
    if not isinstance(v, list) or not all(isinstance(s, str) for s in v):
        c.bad(f"{where}{_q(key)} must be a list of strings, not {_q(v)}")
        return ()
    out: list[str] = []
    for s in v:
        why = check(s) if check is not None else None
        if why:
            c.bad(f"{where}{_q(key)}: {_q(s)} {why}")
        elif s in out:
            c.bad(f"{where}{_q(key)}: {_q(s)} is listed twice")
        else:
            out.append(s)
    return tuple(out)


def _ids(
    obj: Mapping[str, Any], key: str, where: str, c: _Ctx, *, required: bool
) -> tuple[str, ...]:
    if required and not obj.get(key):
        c.bad(f"{where}{_q(key)} must be a non-empty list of language ids")
        return ()
    return _strings(
        obj,
        key,
        where,
        c,
        check=lambda s: (
            None if ID_RE.match(s) else "is not a language id (lower case letters, digits, _ and -)"
        ),
    )


def _env(obj: Mapping[str, Any], where: str, c: _Ctx) -> dict[str, str]:
    v = obj.get("env", {})
    if not isinstance(v, dict) or not all(
        isinstance(k, str) and _ENV_NAME_RE.match(k) and isinstance(x, str) for k, x in v.items()
    ):
        c.bad(f'{where}"env" must be an object of variable names to strings, not {_q(v)}')
        return {}
    return dict(v)


def _hooks(obj: Mapping[str, Any], where: str, c: _Ctx, known: tuple[str, ...]) -> dict[str, str]:
    """``hooks``: ``{"<call point>": "module:function"}`` (unknown call points: warnings)."""
    v = obj.get("hooks", {})
    if not isinstance(v, dict):
        c.bad(f'{where}"hooks" must be an object of call points to "module:function", not {_q(v)}')
        return {}
    out: dict[str, str] = {}
    for k, ref in v.items():
        if k not in known:
            c.warnings.append(f'{where}"hooks": unknown call point {_q(k)} ignored')
            continue
        if not isinstance(ref, str) or not HOOK_RE.match(ref):
            c.bad(f'{where}"hooks": {_q(k)}: {_q(ref)} must look like "module:function"')
            continue
        out[k] = ref
    return out


def _relative_file(p: str) -> str | None:
    """A problem text for a path that is not a plain relative path (``/`` separated, no
    ``..``, not absolute), else None."""
    norm = p.replace("\\", "/")
    if (
        not p
        or norm.startswith("/")
        or _absolute(p)
        or (len(p) >= 2 and p[1] == ":")
        or ".." in norm.split("/")
        or "${" in p
        or len(p) > MAX_TEXT
    ):
        return f"must be a path relative to the folder, without .. (at most {MAX_TEXT} characters)"
    return None


def _list_of_objects(
    contrib: Mapping[str, Any], key: str, c: _Ctx
) -> list[tuple[str, dict[str, Any]]]:
    raw = contrib.get(key, [])
    if not isinstance(raw, list):
        c.bad(f'"contributes.{key}" must be a list, not {_q(raw)}')
        return []
    out: list[tuple[str, dict[str, Any]]] = []
    for i, item in enumerate(raw):
        where = f"{key}[{i}]: "
        if not isinstance(item, dict):
            c.bad(f"{where}must be an object")
            continue
        out.append((where, item))
    return out


# == tool commands =============================================================================
def _argv(v: Any, where: str, c: _Ctx, allowed: frozenset[str]) -> tuple[str, ...] | None:
    if not isinstance(v, list) or not v or not all(isinstance(s, str) for s in v):
        c.bad(f"{where}must be a non-empty list of strings, not {_q(v)}")
        return None
    ok = True
    for s in v:
        for m in _PLACEHOLDER_RE.finditer(s):
            name = m.group(1)
            if name not in allowed:
                c.bad(
                    f"{where}{_q(s)}: unknown placeholder {_q('${' + name + '}')} (allowed: "
                    f"{', '.join('${' + a + '}' for a in sorted(allowed))})"
                )
                ok = False
            elif name in ENV_PLACEHOLDERS and not c.private_env:
                c.bad(
                    f'{where}{_q(s)}: ${{{name}}} needs a private environment ("requires" '
                    'and "env": "plugin")'
                )
                ok = False
        if "${" in _PLACEHOLDER_RE.sub("", s):
            c.bad(f"{where}{_q(s)}: an unfinished placeholder")
            ok = False
    exe = v[0]
    if not exe.startswith("${") and ("/" in exe or "\\" in exe) and not _absolute(exe):
        c.bad(
            f"{where}{_q(exe)}: a relative path — write ${{plugin_dir}}/… for a file of the "
            'pack, or a program name with "project_dirs" for a program of the project'
        )
        ok = False
    return tuple(v) if ok else None


def _absolute(p: str) -> bool:
    return p.startswith("/") or bool(re.match(r"^[A-Za-z]:[\\/]", p))


def parse_tool(
    v: Any, where: str, c: _Ctx, allowed: frozenset[str] = TOOL_PLACEHOLDERS
) -> ToolCommand | None:
    """``command``: a list (every OS) or ``{"windows"|"macos"|"linux"|"default": argv,
    "project_dirs": [...]}``."""
    where = f'{where}"command": '
    if isinstance(v, list):
        argv = _argv(v, where, c, allowed)
        return ToolCommand({"default": argv}) if argv is not None else None
    if not isinstance(v, dict):
        c.bad(f"{where}must be a list of strings or an object with argv per OS, not {_q(v)}")
        return None
    c.unknown_keys(v, {*OS_KEYS, "project_dirs"}, where)
    per_os: dict[str, tuple[str, ...]] = {}
    ok = True
    for k in OS_KEYS:
        if k in v:
            argv = _argv(v[k], f"{where}{_q(k)} ", c, allowed)
            if argv is None:
                ok = False
            else:
                per_os[k] = argv
    if ok and not per_os:
        c.bad(f'{where}needs an argv for "windows", "macos", "linux" or "default"')
        ok = False

    def check_dir(d: str) -> str | None:
        norm = d.replace("\\", "/")
        parts = norm.split("/")
        rooted = norm.startswith("/") or (len(d) >= 2 and d[1] == ":")  # \x, C:x, C:\x, //x
        if not d or rooted or _absolute(d) or ".." in parts or "${" in d:
            return "must be a folder relative to the project, without .."
        return None

    dirs = _strings(v, "project_dirs", where, c, check=check_dir)
    return ToolCommand(per_os, dirs) if ok else None


# == languages =================================================================================
_LANGUAGE_KEYS = {
    "id", "name", "extensions", "filenames", "patterns", "shebangs", "first_line_prefixes",
    "line_comment", "block_comment", "brackets", "word_chars", "extends", "lsp_ids",
    "diff_ignores_indentation",
}  # fmt: skip


def _check_extension(e: str) -> str | None:
    if e.startswith("."):
        return "— write extensions without the dot"
    if not e or e != e.lower() or any(ch in e for ch in " \t/\\*?[]") or e.endswith("."):
        return 'must be a lower-case file extension (e.g. "php" or "blade.php")'
    if e in PROTECTED_EXTENSIONS:
        return "is a Python extension: Python is the editor's own"
    return None


def _check_filename(n: str) -> str | None:
    if not n or "/" in n or "\\" in n:
        return "must be a file name (no folders)"
    if n in PROTECTED_FILENAMES:
        return "is a Python file name: Python is the editor's own"
    return None


def _check_pattern(p: str) -> str | None:
    if not p or len(p) > MAX_TEXT or p != p.lower() or "/" in p or "\\" in p:
        return f"must be a lower-case file name glob of at most {MAX_TEXT} characters"
    return None


def _language(where: str, obj: dict[str, Any], c: _Ctx) -> SyntaxDef | None:
    c.unknown_keys(obj, _LANGUAGE_KEYS, where)
    n = len(c.problems)
    lid = _id(obj.get("id"), where, "id", c)
    if lid in RESERVED_IDS:
        c.bad(f'{where}"id": {_q(lid)} is the editor\'s own language (no pack replaces it)')
    name = _text(obj, "name", where, c, required=True)
    exts = _strings(obj, "extensions", where, c, check=_check_extension)
    names = _strings(obj, "filenames", where, c, check=_check_filename)
    pats = _strings(obj, "patterns", where, c, check=_check_pattern)
    bangs = _strings(
        obj, "shebangs", where, c,
        check=lambda s: None if _SHEBANG_RE.match(s) else "must be a program name (e.g. \"php\")",
    )  # fmt: skip
    prefixes = _strings(
        obj, "first_line_prefixes", where, c,
        check=lambda s: None if s and len(s) <= MAX_TEXT and "\n" not in s and "\r" not in s
        else f"must be a non-empty text of at most {MAX_TEXT} characters on one line",
    )  # fmt: skip
    line = obj.get("line_comment")
    if line is not None and (not isinstance(line, str) or not line.strip()):
        c.bad(f'{where}"line_comment" must be a non-empty string, not {_q(line)}')
        line = None
    block = obj.get("block_comment")
    if block is not None and not (
        isinstance(block, list) and len(block) == 2 and all(isinstance(b, str) and b for b in block)
    ):
        c.bad(
            f'{where}"block_comment" must be two non-empty strings (["/*", "*/"]), not {_q(block)}'
        )
        block = None
    brackets = obj.get("brackets")
    pairs: tuple[tuple[str, str], ...] | None = None
    if brackets is not None:
        allowed = [list(p) for p in MATCHABLE_BRACKETS]
        if not isinstance(brackets, list) or not all(b in allowed for b in brackets):
            c.bad(
                f'{where}"brackets" must be a list of pairs from {_q(allowed)}, not {_q(brackets)}'
            )
        else:
            pairs = tuple((b[0], b[1]) for b in brackets)
    word = obj.get("word_chars", "")
    if not isinstance(word, str) or any(not (33 <= ord(ch) <= 126) or ch.isalnum() for ch in word):
        c.bad(
            f'{where}"word_chars" must be printable ASCII characters other than letters and '
            f"digits, not {_q(word)}"
        )
        word = ""
    extends = obj.get("extends")
    if extends is not None:
        extends = _id(extends, where, "extends", c)
        if extends == "plain" or (extends is not None and extends == lid):
            c.bad(f'{where}"extends": {_q(extends)} cannot be a parent language')
            extends = None
    lsp_ids = obj.get("lsp_ids", {})
    if not isinstance(lsp_ids, dict) or not all(
        isinstance(k, str)
        and _check_extension(k) is None
        and isinstance(v, str)
        and _WIRE_ID_RE.match(v)
        for k, v in lsp_ids.items()
    ):
        c.bad(
            f'{where}"lsp_ids" must map file extensions (no dot) to language ids '
            f'({{"tsx": "typescriptreact"}}), not {_q(lsp_ids)}'
        )
        lsp_ids = {}
    indent_free = obj.get("diff_ignores_indentation")
    if indent_free is not None and not isinstance(indent_free, bool):
        c.bad(f'{where}"diff_ignores_indentation" must be true or false, not {_q(indent_free)}')
        indent_free = None
    if len(c.problems) != n or lid is None:
        return None
    return SyntaxDef(
        lid,
        name.strip(),
        exts,
        names,
        line,
        (block[0], block[1]) if block else None,
        pats,
        shebangs=bangs,
        first_line_prefixes=prefixes,
        brackets=pairs if pairs is not None else SyntaxDef.__dataclass_fields__["brackets"].default,
        word_chars=word,
        extends=extends,
        lsp_ids=tuple(sorted(lsp_ids.items())),
        diff_ignores_indentation=indent_free,
    )


# == lexers ====================================================================================
def _lexer(where: str, obj: dict[str, Any], c: _Ctx) -> LexerContribution | None:
    c.unknown_keys(obj, {"language", "lexer", "keywords", "styles", "properties"}, where)
    n = len(c.problems)
    lang = _id(obj.get("language"), where, "language", c)
    if lang in RESERVED_IDS:
        c.bad(f'{where}"language": {_q(lang)} is the editor\'s own language')
    lexer = obj.get("lexer")
    if not isinstance(lexer, str) or not _LEXER_RE.match(lexer):
        c.bad(f'{where}"lexer": {_q(lexer)} must be a Scintilla lexer name like "STC_LEX_CPP"')
    kw = obj.get("keywords", [])
    if (
        not isinstance(kw, list)
        or len(kw) > MAX_KEYWORD_SETS
        or not all(isinstance(k, str) for k in kw)
    ):
        c.bad(
            f'{where}"keywords" must be a list of at most {MAX_KEYWORD_SETS} strings (one per '
            f'keyword set, "" for an empty one), not {_q(kw)}'
        )
        kw = []
    styles = obj.get("styles", {})
    if not isinstance(styles, dict):
        c.bad(f'{where}"styles" must be an object of style names to scopes, not {_q(styles)}')
        styles = {}
    for k, v in styles.items():
        if not _STYLE_RE.match(k):
            c.bad(f'{where}"styles": {_q(k)} must be a Scintilla style name like "STC_C_WORD"')
        if not isinstance(v, str) or not _SCOPE_RE.match(v):
            c.bad(
                f'{where}"styles"[{_q(k)}]: {_q(v)} must be a theme scope like "keyword" or '
                '"string.heredoc"'
            )
    props = obj.get("properties", {})
    if not isinstance(props, dict) or not all(isinstance(v, str) for v in props.values()):
        c.bad(
            f'{where}"properties" must be an object of strings ({{"fold": "1"}}), not {_q(props)}'
        )
        props = {}
    if len(c.problems) != n or lang is None:
        return None
    assert isinstance(lexer, str)
    return LexerContribution(lang, lexer, tuple(kw), dict(styles), dict(props))


# == language servers ==========================================================================
_SERVER_KEYS = {
    "name", "command", "languages", "settings", "initialization_options", "env",
    "disabled_features", "enabled", "install_hint", "replaces", "trusted_only", "hooks",
}  # fmt: skip


def _server(where: str, obj: dict[str, Any], c: _Ctx) -> ServerContribution | None:
    c.unknown_keys(obj, _SERVER_KEYS, where)
    n = len(c.problems)
    name = _id(obj.get("name"), where, "name", c)
    if name in PROTECTED_SERVERS:
        c.bad(
            f'{where}"name": {_q(name)} is one of the editor\'s Python servers (Python is the '
            "editor's own)"
        )
    command = parse_tool(obj.get("command"), where, c)
    languages = _ids(obj, "languages", where, c, required=True)
    settings = obj.get("settings", {})
    if not isinstance(settings, dict):
        c.bad(f'{where}"settings" must be an object, not {_q(settings)}')
    env = _env(obj, where, c)
    disabled = _strings(obj, "disabled_features", where, c)
    enabled = _bool(obj, "enabled", True, where, c)
    hint = _hint(obj, where, c)
    replaces = _strings(
        obj, "replaces", where, c,
        check=lambda s: "is one of the editor's Python servers (Python is the editor's own)"
        if s in PROTECTED_SERVERS else ("is this server itself" if s == name else None),
    )  # fmt: skip
    trusted_only = _bool(obj, "trusted_only", True, where, c)
    hooks = _hooks(obj, where, c, SERVER_HOOKS)
    if len(c.problems) != n or name is None or command is None:
        return None
    return ServerContribution(
        name, command, languages, dict(settings), obj.get("initialization_options"), env,
        disabled, enabled, hint, replaces, trusted_only, hooks,
    )  # fmt: skip


# == debuggers =================================================================================
_DEBUGGER_KEYS = {
    "type", "label", "command", "transport", "languages", "adapter_id", "launch_templates",
    "inputs", "default_arguments", "install_hint", "hooks", "project_markers", "starter_file",
    "can_pause",
}  # fmt: skip


def _debugger(where: str, obj: dict[str, Any], c: _Ctx) -> DebuggerContribution | None:
    c.unknown_keys(obj, _DEBUGGER_KEYS, where)
    n = len(c.problems)
    dtype = _id(obj.get("type"), where, "type", c)
    if dtype in PROTECTED_DEBUGGERS:
        c.bad(f'{where}"type": {_q(dtype)} is the editor\'s own Python debugger')
    label = _text(obj, "label", where, c, required=True)
    transport = obj.get("transport", "stdio")
    if transport not in ("stdio", "tcp"):
        c.bad(f'{where}"transport": {_q(transport)} must be "stdio" or "tcp"')
        transport = "stdio"
    allowed = TOOL_PLACEHOLDERS | ({PORT_PLACEHOLDER} if transport == "tcp" else frozenset())
    command = parse_tool(obj.get("command"), where, c, frozenset(allowed))
    if command is not None and transport == "tcp":
        for k, argv in command.argv.items():
            if not any("${port}" in s for s in argv):
                c.bad(f'{where}"command": {_q(k)}: a "tcp" adapter needs ${{port}} in its command')
    languages = _ids(obj, "languages", where, c, required=False)
    adapter_id = _text(obj, "adapter_id", where, c)
    templates: list[dict[str, Any]] = []
    raw_t = obj.get("launch_templates", [])
    if not isinstance(raw_t, list):
        c.bad(f'{where}"launch_templates" must be a list, not {_q(raw_t)}')
        raw_t = []
    names: set[str] = set()
    for i, t in enumerate(raw_t):
        tw = f"{where}launch_templates[{i}]: "
        if not isinstance(t, dict):
            c.bad(f"{tw}must be an object (a launch.json configuration)")
            continue
        tname = t.get("name")
        if not isinstance(tname, str) or not tname.strip():
            c.bad(f'{tw}"name" must be a non-empty string, not {_q(tname)}')
            continue
        if tname in names:
            c.bad(f"{tw}{_q(tname)} is named twice")
        names.add(tname)
        if "type" in t and t["type"] != dtype:
            c.bad(
                f'{tw}"type": {_q(t["type"])} must be the debugger\'s own {_q(dtype)} (or left out)'
            )
        if t.get("request", "launch") not in ("launch", "attach"):
            c.bad(f'{tw}"request": {_q(t.get("request"))} must be "launch" or "attach"')
        templates.append({**t, "type": dtype, "request": t.get("request", "launch")})
    inputs: list[dict[str, str]] = []
    raw_i = obj.get("inputs", [])
    if not isinstance(raw_i, list):
        c.bad(f'{where}"inputs" must be a list, not {_q(raw_i)}')
        raw_i = []
    for i, inp in enumerate(raw_i):
        if not (
            isinstance(inp, dict)
            and isinstance(inp.get("id"), str)
            and inp["id"]
            and all(isinstance(inp.get(k, ""), str) for k in ("description", "default"))
        ):
            c.bad(f'{where}inputs[{i}]: must be {{"id", "description", "default"}} (strings)')
            continue
        inputs.append({k: inp.get(k, "") for k in ("id", "description", "default")})
    defaults = obj.get("default_arguments", {})
    if not isinstance(defaults, dict) or not all(
        k in ("launch", "attach") and isinstance(v, dict) for k, v in defaults.items()
    ):
        c.bad(
            f'{where}"default_arguments" must be {{"launch": {{…}}, "attach": {{…}}}}, '
            f"not {_q(defaults)}"
        )
        defaults = {}
    hint = _hint(obj, where, c)
    hooks = _hooks(obj, where, c, DEBUGGER_HOOKS)
    markers = _strings(obj, "project_markers", where, c, check=_relative_file)
    if len(markers) > MAX_MARKERS:
        c.bad(f'{where}"project_markers": at most {MAX_MARKERS} entries')
    starter = obj.get("starter_file", "")
    if not isinstance(starter, str) or (starter and _relative_file(starter)):
        c.bad(
            f'{where}"starter_file": {_q(starter)} must be a file of the pack (a path relative '
            "to its folder, without ..)"
        )
        starter = ""
    can_pause = obj.get("can_pause", True)
    if not isinstance(can_pause, bool):
        c.bad(f'{where}"can_pause" must be true or false, not {_q(can_pause)}')
        can_pause = True
    if len(c.problems) != n or dtype is None or command is None:
        return None
    return DebuggerContribution(
        dtype, label.strip(), command, transport, languages, adapter_id or dtype,
        tuple(templates), tuple(inputs), dict(defaults), hint, hooks, markers, starter, can_pause,
    )  # fmt: skip


# == formatters ================================================================================
_FORMATTER_KEYS = {
    "name", "title", "languages", "command", "mode", "exit_codes", "cwd", "env", "on_save",
    "order", "timeout_ms", "enabled", "install_hint", "trusted_only",
}  # fmt: skip


def _formatter(where: str, obj: dict[str, Any], c: _Ctx) -> FormatterContribution | None:
    c.unknown_keys(obj, _FORMATTER_KEYS, where)
    n = len(c.problems)
    name = _id(obj.get("name"), where, "name", c)
    title = _text(obj, "title", where, c)
    languages = _ids(obj, "languages", where, c, required=True)
    command = parse_tool(obj.get("command"), where, c, TOOL_PLACEHOLDERS | FILE_PLACEHOLDERS)
    mode = obj.get("mode", "stdin")
    if mode not in ("stdin", "temp_file"):
        c.bad(f'{where}"mode": {_q(mode)} must be "stdin" or "temp_file"')
    if mode == "temp_file" and command is not None and "file" not in command.placeholders():
        c.bad(
            f'{where}"command": a "temp_file" formatter must pass ${{file}} (the copy it formats)'
        )
    codes = obj.get("exit_codes", [0])
    if (
        not isinstance(codes, list)
        or not codes
        or not all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 255 for x in codes)
    ):
        c.bad(
            f'{where}"exit_codes" must be a non-empty list of exit codes (0 to 255), '
            f"not {_q(codes)}"
        )
        codes = [0]
    cwd = obj.get("cwd", "project")
    if cwd not in ("project", "file"):
        c.bad(f'{where}"cwd": {_q(cwd)} must be "project" or "file"')
    env = _env(obj, where, c)
    on_save = _bool(obj, "on_save", False, where, c)
    order = obj.get("order", 100)
    if not isinstance(order, int) or isinstance(order, bool):
        c.bad(f'{where}"order" must be a whole number, not {_q(order)}')
        order = 100
    timeout = obj.get("timeout_ms")
    if timeout is not None and (
        not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0
    ):
        c.bad(f'{where}"timeout_ms" must be a positive whole number, not {_q(timeout)}')
        timeout = None
    enabled = _bool(obj, "enabled", True, where, c)
    hint = _hint(obj, where, c)
    trusted_only = _bool(obj, "trusted_only", True, where, c)
    if len(c.problems) != n or name is None or command is None:
        return None
    return FormatterContribution(
        name, languages, command, title or name, mode, tuple(codes), cwd, env, on_save, order,
        timeout, enabled, hint, trusted_only,
    )  # fmt: skip


def parse_formatter_setting(
    name: str, obj: Any, problems: list[str], warnings: list[str]
) -> FormatterContribution | None:
    """One ``format.formatters.<name>`` entry of the settings (the fields of a pack's
    formatter except ``install_hint``, which comes from the pack; ``trusted_only`` defaults
    to true for the user's formatters too). An entry
    without ``command`` and ``languages`` (a user's partial override of a disabled pack's
    formatter) is None without a problem."""
    where = f"format.formatters.{name}: "
    if not isinstance(obj, dict):
        problems.append(f"{where}must be an object, not {_q(obj)}")
        return None
    if "command" not in obj and "languages" not in obj:
        return None
    c = _Ctx(problems, warnings, private_env=False)
    rest = {k: v for k, v in obj.items() if k not in ("install_hint", "name")}
    return _formatter(where, {"name": name, **rest}, c)


# == the pack ==================================================================================
def starter_fragment_problem(text: str) -> str | None:
    """Why ``text`` is not a ``starter_file`` (a fragment of the ``configurations`` list of
    ``launch.json``: objects separated by commas, JSONC), or None."""
    from untitled3000.core import jsonc

    try:
        items = jsonc.loads("[" + text + "\n]")
    except jsonc.JsoncError as e:
        return f"not a list of configurations (JSONC): {e}"
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        return "must hold launch configurations (objects) separated by commas"
    return None


def read_starter_file(path: Path) -> str:
    """A ``starter_file``'s text, checked (size, UTF-8, shape); ``ValueError`` /
    ``OSError`` say why not. Blocking."""
    if path.stat().st_size > MAX_STARTER_BYTES:
        raise ValueError(f"larger than {MAX_STARTER_BYTES} bytes")
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("not UTF-8") from None
    problem = starter_fragment_problem(text)
    if problem is not None:
        raise ValueError(problem)
    return text


def starter_file_problems(pack: LanguagePack, plugin_dir: Path) -> list[str]:
    """The ``starter_file`` of each debugger read and checked (when the manifest is read)."""
    out: list[str] = []
    for i, d in enumerate(pack.debuggers):
        if not d.starter_file:
            continue
        try:
            read_starter_file(plugin_dir / d.starter_file)
        except (OSError, ValueError) as e:
            out.append(f"debuggers[{i}]: starter_file {_q(d.starter_file)}: {e}")
    return out


def has_pack_keys(contrib: Mapping[str, Any]) -> bool:
    return any(k in contrib for k in CONTRIB_KEYS)


def parse_pack(
    contrib: Mapping[str, Any], problems: list[str], warnings: list[str], *, private_env: bool
) -> LanguagePack:
    """The language-pack keys of ``contributes`` (problems / warnings appended)."""
    c = _Ctx(problems, warnings, private_env)
    languages = [
        d for w, o in _list_of_objects(contrib, "languages", c) if (d := _language(w, o, c))
    ]
    lexers = [x for w, o in _list_of_objects(contrib, "lexers", c) if (x := _lexer(w, o, c))]
    servers = [x for w, o in _list_of_objects(contrib, "lsp_servers", c) if (x := _server(w, o, c))]
    debuggers = [
        x for w, o in _list_of_objects(contrib, "debuggers", c) if (x := _debugger(w, o, c))
    ]
    formatters = [
        x for w, o in _list_of_objects(contrib, "formatters", c) if (x := _formatter(w, o, c))
    ]
    _twice(c, "languages", "language id", [d.id for d in languages])
    _twice(c, "lexers", "lexer for the language", [x.language for x in lexers])
    _twice(c, "lsp_servers", "server name", [x.name for x in servers])
    _twice(c, "debuggers", "debugger type", [x.type for x in debuggers])
    _twice(c, "formatters", "formatter name", [x.name for x in formatters])
    _twice(c, "languages", "extension", [e.lower() for d in languages for e in d.extensions])
    _twice(c, "languages", "file name", [f for d in languages for f in d.filenames])
    return LanguagePack(
        tuple(languages), tuple(lexers), tuple(servers), tuple(debuggers), tuple(formatters)
    )


def _twice(c: _Ctx, key: str, what: str, values: list[str]) -> None:
    seen: set[str] = set()
    for v in values:
        if v in seen:
            c.bad(f"{key}: the {what} {_q(v)} is defined twice")
        seen.add(v)


# == placeholders ==============================================================================
@dataclass(frozen=True, slots=True)
class ToolPaths:
    """Values of the pack-level placeholders (None: not available, e.g. no environment)."""

    node: str  # the bundled Node, else "node"
    python: str  # the bundled Python, else the editor's interpreter
    plugin_dir: str
    plugin_python: str | None = None
    plugin_bin: str | None = None


def pack_rank(name: str, pack_order: Any) -> tuple[int, str]:
    """Where a pack stands in a conflict (smaller wins): the plugins named in the setting
    ``plugins.pack_order`` first, in that order, then the others by plugin name. A value
    that is not a list (or its non-string entries) is ignored."""
    names = [n for n in pack_order if isinstance(n, str)] if isinstance(pack_order, list) else []
    return (names.index(name), name) if name in names else (len(names), name)


class ToolUnavailable(Exception):
    """The tool cannot run here (no argv for this OS, the pack's environment not ready)."""


def substitute_tool(
    command: ToolCommand, os_key: OsKey, paths: ToolPaths, *, keep: frozenset[str] = frozenset()
) -> tuple[str, ...]:
    """The argv of ``os_key`` with the pack-level placeholders filled in; placeholders in
    ``keep`` (``port``, the formatters' file variables) stay for the run to fill."""
    argv = command.for_os(os_key)
    if argv is None:
        raise ToolUnavailable(f"not available on {_OS_NAMES[os_key]}")
    values: dict[str, str | None] = {
        "node": paths.node,
        "python": paths.python,
        "plugin_dir": paths.plugin_dir,
        "plugin_python": paths.plugin_python,
        "plugin_bin": paths.plugin_bin,
    }

    def one(m: re.Match[str]) -> str:
        name = m.group(1)
        if name in keep:
            return m.group(0)
        value = values.get(name)
        if value is None:
            raise ToolUnavailable("the pack's Python environment is not ready yet")
        return value

    return tuple(_PLACEHOLDER_RE.sub(one, s) for s in argv)


_OS_NAMES: dict[str, str] = {"windows": "Windows", "macos": "macOS", "linux": "Linux"}


def fill_run_variables(argv: tuple[str, ...], values: Mapping[str, str]) -> tuple[str, ...]:
    """Fill the run-time placeholders (``${file}`` …, ``${port}``) of an argv. A whole
    argument made of one such variable must not start with ``-`` (a file named ``-x.php``
    would be read as an option): :class:`ValueError`."""
    out: list[str] = []
    for s in argv:
        m = _PLACEHOLDER_RE.fullmatch(s)
        new = _PLACEHOLDER_RE.sub(lambda m: values.get(m.group(1), m.group(0)), s)
        if m is not None and m.group(1) in values and new.startswith("-"):
            raise ValueError(f"the argument {new!r} would be read as an option")
        out.append(new)
    return tuple(out)
