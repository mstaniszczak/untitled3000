"""Risk triage (pure, no wx, no I/O): which class of risk each hunk of a diff belongs to, and why.

Every hunk gets **one class** and the **reasons** (short plain text such as "calls
``subprocess.run``"). The classes, from the one that needs the most attention:

1. ``api`` — a signature change or removal of a public (non-underscore) function, method or
   class, a change of ``__all__``;
2. ``dependency`` — a dependency file (``pyproject.toml`` dependencies, ``requirements*.txt``,
   lock files …) or a new third-party import;
3. ``sensitive`` — subprocess, SQL, file I/O, network, authentication, ``eval`` / ``exec``,
   secrets (a built-in list of call and import names) and the project's own rules;
4. ``logic`` — any other change of code;
5. ``test`` — a change inside a test file;
6. ``cosmetic`` — only from the semantic diff's exact verdict (``core.semantic_diff``).

A hunk matching several classes gets the first one (the order above); a cosmetic verdict
wins over the content rules (the code is equal, so the lines it mentions did not change) and
a test file's hunk is ``test`` unless it changes a dependency. These are **heuristics**: the
reasons are always kept and shown, and nothing is ever hidden because of a class.

Python is read with :mod:`ast` (both sides of the diff, :func:`scan_python`, cached by the
caller); other languages and Python that cannot be parsed fall back to path rules and plain
text patterns on the changed lines. Nothing here raises for odd input.

**Built-in critical paths** (:data:`DEFAULT_CRITICAL_PATHS`, the setting
``review.default_critical_paths``, which the user may change or empty): CI workflows, Dockerfiles,
shell / PowerShell / batch scripts, ``.env`` files, ``setup.py`` / ``package.json`` and the like.
A hunk with a code line (not only comments) in one is at least ``sensitive``; a ``!`` entry
excludes a name (``.env.example``). The setting is machine-scoped, so a project file in a folder
the user has not trusted cannot empty it (``core.settings_scope``).

**Project rules** (:class:`Rules`, ``.untitled/project.json`` ``"review"``) only ever
*raise* a hunk: ``critical_paths`` lift a hunk to at least ``sensitive``, ``sensitive_calls``
add names to the sensitive list. ``test_paths`` can only add a note: moving a hunk down to
``test`` would lower it, which a rule from a folder the user may not have checked must never
do. (A folder's rules run nothing, so they apply in an untrusted folder too.)
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from untitled3000.core.review.annotations import DiffFacts, HunkFacts
from untitled3000.core.semantic_diff import COSMETIC, Verdict
from untitled3000.core.semantic_diff.model import BASIS_WHITESPACE, CancelCheck, check
from untitled3000.core.semantic_diff.python import MAX_AST_CHARS, PARSE_NAME, normalise_newlines

#: the classes in priority order (the first matching one wins)
API = "api"
DEPENDENCY = "dependency"
SENSITIVE = "sensitive"
LOGIC = "logic"
TEST = "test"
COSMETIC_KIND = "cosmetic"
KINDS = (API, DEPENDENCY, SENSITIVE, LOGIC, TEST, COSMETIC_KIND)
#: headings of the classes (the pane, the badge)
TITLES = {
    API: "Public API",
    DEPENDENCY: "Dependencies",
    SENSITIVE: "Sensitive code",
    LOGIC: "Logic",
    TEST: "Tests",
    COSMETIC_KIND: "Cosmetic",
}
#: what the badge of a class says (short)
BADGE_TEXT = {
    API: "api change",
    DEPENDENCY: "dependency",
    SENSITIVE: "sensitive",
    LOGIC: "logic",
    TEST: "test",
    COSMETIC_KIND: "cosmetic",
}

#: reasons kept per hunk (the rest is "+N more")
MAX_REASONS = 5
#: one reason's length (characters)
MAX_REASON = 120
#: the project rules: entries per list, characters per entry
MAX_RULE_ITEMS = 100
MAX_RULE_CHARS = 200
#: ``*`` / ``?`` wildcards in one rule entry (more: the entry is ignored)
MAX_WILDCARDS = 8
#: a call name longer than this is not matched against the project's patterns
MAX_NAME_CHARS = 300

#: files whose change is at least ``sensitive`` unless the user's setting
#: ``review.default_critical_paths`` says otherwise (it must hold the same list: a test
#: compares them). Globs as in the project rules; ``!pattern`` excludes a name; matched without
#: regard to case. ``pyproject.toml`` is not here: its dependency sections are the dependency
#: class and its index / build keys are found by text (``_INDEX_URL``)
DEFAULT_CRITICAL_PATHS: tuple[str, ...] = (
    ".github/workflows/**",
    ".gitlab-ci.yml",
    "Dockerfile*",
    "docker-compose*.yml",
    "docker-compose*.yaml",
    "compose*.yml",
    "compose*.yaml",
    "*.sh",
    "*.bash",
    "*.ps1",
    "*.psm1",
    "*.bat",
    "*.cmd",
    ".env*",
    "!.env.example",
    "!.env.sample",
    "!.env.template",
    "setup.py",
    "setup.cfg",
    "package.json",
    ".npmrc",
)

# -- project rules -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Rules:
    """The project's additions to the built-in rules (``.untitled/project.json``)."""

    #: glob patterns (``/`` separators, project-relative): a hunk in such a file is at least
    #: ``sensitive``
    critical_paths: tuple[str, ...] = ()
    #: call / import names (``name``, ``pkg.name``, ``pkg.*``): a hunk using one is
    #: ``sensitive``
    sensitive_calls: tuple[str, ...] = ()
    #: glob patterns of test files: only a note (a project rule never lowers a hunk)
    test_paths: tuple[str, ...] = ()

    @property
    def empty(self) -> bool:
        return not (self.critical_paths or self.sensitive_calls or self.test_paths)


RULE_KEYS = ("critical_paths", "sensitive_calls", "test_paths")


def _strings(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return ()
    out: list[str] = []
    for item in value:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(item, str) and item.strip() and len(out) < MAX_RULE_ITEMS:
            text = item.strip()[:MAX_RULE_CHARS]
            if text.count("*") + text.count("?") > MAX_WILDCARDS:
                continue
            if text not in out:
                out.append(text)
    return tuple(out)


def rules_from(raw: Any) -> Rules:
    """The rules of a project's ``"review"`` value; anything that is not a list of strings is
    ignored (the settings check reports it)."""
    if not isinstance(raw, dict):
        return Rules()
    obj: dict[str, Any] = raw  # pyright: ignore[reportUnknownVariableType]
    return Rules(
        critical_paths=_strings(obj.get("critical_paths")),
        sensitive_calls=_strings(obj.get("sensitive_calls")),
        test_paths=_strings(obj.get("test_paths")),
    )


def paths_from(value: Any) -> tuple[str, ...] | None:
    """The value of ``review.default_critical_paths`` as patterns (an empty list: none, the
    user's choice); None for anything that is not a list of strings — the built-ins then
    stay, so a wrong value never switches the safety net off."""
    if not isinstance(value, list):
        return None
    return _strings(value)


def wild_match(pattern: str, text: str) -> bool:
    """``text`` matches ``pattern`` as a whole, ``*`` any characters and ``?`` one: a loop
    over the two strings (never a regular expression, so no pattern can make it explode)."""
    p = t = 0
    star, mark = -1, 0
    while t < len(text):
        if p < len(pattern) and pattern[p] != "*" and (pattern[p] == "?" or pattern[p] == text[t]):
            p += 1
            t += 1
        elif p < len(pattern) and pattern[p] == "*":
            star, mark = p, t
            p += 1
        elif star != -1:
            p = star + 1
            mark += 1
            t = mark
        else:
            return False
    while p < len(pattern) and pattern[p] == "*":
        p += 1
    return p == len(pattern)


def _segments_match(pattern: Sequence[str], path: Sequence[str]) -> bool:
    """Path segments against pattern segments, a ``**`` segment standing for any number of
    segments; each segment with :func:`wild_match`."""
    p = t = 0
    star, mark = -1, 0
    while t < len(path):
        if p < len(pattern) and pattern[p] == "**":
            star, mark = p, t
            p += 1
        elif p < len(pattern) and wild_match(pattern[p], path[t]):
            p += 1
            t += 1
        elif star != -1:
            p = star + 1
            mark += 1
            t = mark
        else:
            return False
    while p < len(pattern) and pattern[p] == "**":
        p += 1
    return p == len(pattern)


def path_matches(pattern: str, rel: str) -> bool:
    """``rel`` (project-relative, ``/``) matches the glob ``pattern`` (``*``, ``?``, ``**``
    per segment): a pattern without ``/`` matches a file or folder name at any depth, one
    ending in ``/`` a folder, and a folder matches everything below it."""
    pat = pattern.replace("\\", "/").strip()
    pat = pat.removeprefix("./").removeprefix("/").rstrip("/")
    if not pat:
        return False
    segs = [x for x in pat.split("/") if x]
    if len(segs) == 1:
        segs.insert(0, "**")
    path = [x for x in rel.replace("\\", "/").split("/") if x]
    return _segments_match(segs, path) or _segments_match([*segs, "**"], path)


# -- the built-in lists --------------------------------------------------------------------------

#: modules whose use is sensitive (their calls, and importing them)
SENSITIVE_MODULES = frozenset(
    {
        "subprocess",
        "socket",
        "ssl",
        "requests",
        "httpx",
        "aiohttp",
        "urllib3",
        "urllib.request",
        "http.client",
        "ftplib",
        "smtplib",
        "telnetlib",
        "paramiko",
        "websockets",
        "sqlite3",
        "psycopg",
        "psycopg2",
        "pymysql",
        "mysql",
        "pymongo",
        "sqlalchemy",
        "pickle",
        "marshal",
        "shelve",
        "ctypes",
        "jwt",
        "hmac",
        "secrets",
        "keyring",
        "cryptography",
        "bcrypt",
        "passlib",
        "shutil",
    }
)
#: a module that is only "sensitive" for some of its names (the rest is harmless)
_OS_CALLS = frozenset(
    {
        "system",
        "popen",
        "remove",
        "unlink",
        "rmdir",
        "removedirs",
        "rename",
        "replace",
        "chmod",
        "chown",
        "kill",
        "killpg",
        "setuid",
        "setgid",
        "symlink",
        "link",
        "putenv",
        "unsetenv",
    }
)
_OS_PREFIXES = ("exec", "spawn", "posix_spawn")
_BARE_CALLS = frozenset({"open", "eval", "exec", "compile", "__import__"})
#: a method of any receiver: ``cursor.execute(...)``, ``path.write_text(...)``
_METHODS = frozenset(
    {
        "execute",
        "executemany",
        "executescript",
        "write_text",
        "write_bytes",
        "read_text",
        "read_bytes",
        "unlink",
        "rmdir",
        "rmtree",
        "urlopen",
        "Popen",
        "check_output",
        "check_call",
        "create_subprocess_exec",
        "create_subprocess_shell",
    }
)
_AUTH = re.compile(
    r"^(authenticate|authorize|authorise|login|logout|login_required|check_password|"
    r"verify_password|set_password|has_permission|has_perm|require_login|require_auth|"
    r"permission_required|create_token|verify_token|decode_token|encode_token)$",
    re.IGNORECASE,
)
_SECRET_NAME = re.compile(
    r"(passw(or)?d|passwd|secret|token|api[_-]?key|apikey|private[_-]?key|credential|auth[_-]?key"
    r"|access[_-]?key)",
    re.IGNORECASE,
)
_SQL_SIMPLE = re.compile(
    r"\b(?:INSERT\s{1,8}INTO|UPDATE\s{1,8}\w{1,64}\s{1,8}SET|DELETE\s{1,8}FROM"
    r"|DROP\s{1,8}(?:TABLE|DATABASE)|CREATE\s{1,8}TABLE|ALTER\s{1,8}TABLE)\b"
)
_SQL_SELECT = re.compile(r"\bSELECT\b")
_SQL_FROM = re.compile(r"\bFROM\b")
#: text longer than this is cut before the patterns look at it
MAX_SCAN_CHARS = 2000


def looks_like_sql(text: str) -> bool:
    """SQL statement words in ``text`` (upper case): each pattern is a linear scan."""
    text = text[:MAX_SCAN_CHARS]
    if _SQL_SIMPLE.search(text):
        return True
    m = _SQL_SELECT.search(text)
    return m is not None and _SQL_FROM.search(text, m.end()) is not None


#: plain-text patterns for files that are not parsed: (regex, what the reason names)
_TEXT_SENSITIVE: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(p), label)
    for p, label in (
        (r"\bsubprocess\b|\bPopen\b|\bos\.system\b|\bchild_process\b|\bexecSync\b", "a subprocess"),
        (r"\b(?:eval|exec)\s*\(", "eval / exec"),
        (
            r"\b(?:requests|httpx|urllib|axios)\b|\bfetch\s*\(|\bXMLHttpRequest\b"
            r"|\b(?:get|post|put|delete|request|open|urlopen|curl|wget)\s*\(\s*[\"'`]https?://",
            "network access",
        ),
        (r"\b(?:readFile|writeFile|unlink|rmSync|rmtree|chmod)\w*\s*\(", "file access"),
        (r"\bopen\s*\(", "file access"),
        (
            r"(?i)\b(?:passw(?:or)?d|secret|api[_-]?key|private[_-]?key|token)\w{0,20}[\"']?\s*[:=]"
            r"\s*[\"'`][^\"'`\s]{3,}|-----BEGIN [A-Z ]{0,20}KEY",
            "a secret",
        ),
        (
            r"\b(?:authenticate|authorize|login_required|check_password|jwt|oauth)\b",
            "authentication",
        ),
    )
)
#: patterns for scripts and CI / container files, run on top of ``_TEXT_SENSITIVE`` (every
#: quantifier is bounded and the line is cut at ``MAX_SCAN_CHARS`` first, so they are cheap)
_PIPE_TO = (
    r"\|\s{0,8}(?:sudo\s{1,8})?"
    r"(?:(?:ba|z|k|da|a)?sh|python3?|node|perl|ruby|iex|Invoke-Expression)\b"
)
_TEXT_ANYWHERE: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(p), label)
    for p, label in (
        (
            r"(?i)\b(?:curl|wget|iwr|irm|Invoke-WebRequest|Invoke-RestMethod)\b[^|\n]{0,1000}"
            + _PIPE_TO,
            "a download piped into a shell or interpreter",
        ),
        (
            r"\b(?:ba|z|k|da)?sh\b[^\n]{0,200}\$?\(\s{0,8}(?:curl|wget)\b",
            "a download run in a shell",
        ),
        (r"(?i)\bInvoke-Expression\b", "PowerShell Invoke-Expression"),
        (
            r"(?i)\b(?:powershell|pwsh)(?:\.exe)?\b[^\n]{0,200}?\s-(?:e|ec|enc)\b|\s-encodedcommand\b",
            "an encoded PowerShell command",
        ),
        (r"(?i)\b(?:extra[-_])?index[-_]url\b|\[\[tool\.uv\.index\]\]", "a package index URL"),
    )
)
#: scripts only (shell, PowerShell, batch, CI yaml, Dockerfile, Makefile): words that are
#: ordinary elsewhere
_TEXT_SHELL: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(p), label)
    for p, label in (
        (
            r"(?i)\b(?:curl|wget)\s{1,8}(?:-|[\"']?(?:https?|ftp)://)",
            "a network download (curl / wget)",
        ),
        (r"(?i)\biex\s{1,8}[(\$\"'\w]", "PowerShell iex"),
    )
)
_RM = re.compile(r"\brm\s{1,8}([^;&|\n]{1,200})")
_CMAKE: re.Pattern[str] = re.compile(
    r"(?i)\b(?:execute_process|FetchContent_Declare|ExternalProject_Add)\b|\bfile\s{0,4}\(\s{0,4}DOWNLOAD\b"
)
_HTML_SENSITIVE: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(p), label)
    for p, label in (
        (
            r"(?i)<script\b[^>]{0,300}?\bsrc\s{0,4}=\s{0,4}[\"']?(?:https?:)?//",
            "a script loaded from a remote URL",
        ),
        (r"\beval\s{0,4}\(", "eval()"),
    )
)
_ENV_LINE = re.compile(
    r"^\s{0,20}(?:export\s{1,8})?([A-Za-z_][\w.]{0,80})\s{0,8}=\s{0,8}(.{0,300})$"
)
_ENV_SECRET_NAME = re.compile(r"(?i)token|secret|passw|key|api")
_NPM_LIFECYCLE = re.compile(r'^\s{0,40}"(?:preinstall|install|postinstall|prepare)"\s{0,4}:')
_PY_SUFFIXES = (".py", ".pyi", ".pyw")
#: lines starting like this are comments in the common syntaxes
_COMMENT_STARTS = ("#", "//", "/*", "* ", "*/", "--", "<!--")
#: prose and data files: their text is never scanned for sensitive words
_PROSE = (".md", ".rst", ".txt", ".adoc", ".csv", ".svg", ".tex", ".po", ".lock")
_HTML = (".html", ".htm", ".xhtml")
_SHELL_SUFFIXES = (
    ".sh", ".bash", ".zsh", ".ksh", ".ps1", ".psm1", ".bat", ".cmd", ".yml", ".yaml", ".mk",
    ".dockerfile",
)  # fmt: skip
_SHELL_NAMES = ("dockerfile", "containerfile", "makefile", "gnumakefile")
_STDLIB = frozenset(sys.stdlib_module_names)
#: Node's own modules: importing one is not a new dependency
_NODE_BUILTINS = frozenset(
    {
        "assert",
        "buffer",
        "child_process",
        "cluster",
        "crypto",
        "dgram",
        "dns",
        "events",
        "fs",
        "http",
        "http2",
        "https",
        "module",
        "net",
        "os",
        "path",
        "perf_hooks",
        "process",
        "querystring",
        "readline",
        "stream",
        "string_decoder",
        "timers",
        "tls",
        "url",
        "util",
        "v8",
        "vm",
        "worker_threads",
        "zlib",
    }
)

#: dependency files by name: every hunk of them counts
_DEP_FILES = frozenset(
    {
        "uv.lock",
        "poetry.lock",
        "pipfile",
        "pipfile.lock",
        "pdm.lock",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "npm-shrinkwrap.json",
        "cargo.lock",
        "go.mod",
        "go.sum",
        "gemfile",
        "gemfile.lock",
        "composer.lock",
        "packages.lock.json",
        "mix.lock",
        "pubspec.lock",
        "environment.yml",
        "conda-lock.yml",
    }
)
#: files whose dependency sections count (the rest of the file does not)
_DEP_SECTION_FILES = frozenset(
    {"pyproject.toml", "cargo.toml", "package.json", "composer.json", "setup.cfg"}
)
_REQ_FILE = re.compile(r"^(?:requirements|constraints)[\w.-]*\.(?:txt|in)$", re.IGNORECASE)
_TOML_HEADER = re.compile(r"^\s*\[\[?([^\]]*)\]\]?\s*(?:#.*)?$")
#: longer lines are not looked at for a TOML header / array key (no real one is that long)
_TOML_MAX_LINE = 2000
_TOML_ARRAY_KEY = re.compile(r"^\s*([A-Za-z_][\w.-]*|\"[^\"]+\")\s*=\s*\[")
_TOML_KEY = re.compile(r"^\s*([A-Za-z_][\w.-]*)\s*=")
_DEP_WORDS = re.compile(r"dependenc|requires|install_requires", re.IGNORECASE)
_JSON_OPEN = re.compile(r'^(\s*)"([^"]+)"\s*:\s*[{\[]\s*$')
_INI_DEP_KEY = re.compile(
    r"^(?:install_requires|setup_requires|tests?_requires|extras_require|dependency_links)\s{0,8}[=:]"
)
_INI_DEP_SECTION = re.compile(r"^\[options\.(?:extras_require|install_requires)\]")
_DEP_KEYWORDS = frozenset(
    {"install_requires", "setup_requires", "tests_require", "extras_require", "dependency_links"}
)
_JSON_DEP = re.compile(r"ependencies$|^require(?:-dev)?$")

_TEST_DIRS = frozenset({"test", "tests", "__tests__", "spec", "specs"})
_TEST_NAME = re.compile(
    r"^(?:test_.+\.py|.+_test\.(?:py|go|rb)|conftest\.py|.+_spec\.rb"
    r"|.+\.(?:test|spec)\.(?:js|jsx|ts|tsx|mjs|cjs)"
    r"|.+(?:Test|Tests)\.(?:java|kt|cs))$"
)
_JS_IMPORT = re.compile(
    r"""(?:\bimport\b[^'"]*?\bfrom\s*|\bimport\s*|\brequire\s*\(\s*)['"]([^'"./][^'"]*)['"]"""
)
_JS_EXPORT = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function\*?|class|const|let|var|interface|type|"
    r"enum)\s+([A-Za-z_$][\w$]*)"
)
_PY_TOP_DEF = re.compile(r"^(?:async\s+)?(?:def|class)\s+([A-Za-z][\w]*)")


def is_test_path(rel: str) -> bool:
    """``rel`` looks like a test file: a file in a folder named ``test`` / ``tests`` /
    ``__tests__`` / ``spec`` / ``specs``, or named ``test_*.py``, ``*_test.py`` / ``.go`` /
    ``.rb``, ``conftest.py``, ``*.test.ts`` / ``*.spec.js`` …, ``*Test.java`` — not a script
    called ``test.sh`` nor a folder ``testing``."""
    parts = rel.replace("\\", "/").split("/")
    return any(p.lower() in _TEST_DIRS for p in parts[:-1]) or bool(_TEST_NAME.match(parts[-1]))


def _private_path(rel: str) -> bool:
    parts = rel.replace("\\", "/").split("/")
    return any(p.startswith("_") and p not in ("__init__.py", "__main__.py") for p in parts)


def is_dependency_file(rel: str) -> bool:
    """``rel`` is a file that declares or locks dependencies as a whole (a lock file,
    ``requirements*.txt``); files with dependency *sections* are decided per hunk."""
    name = rel.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name in _DEP_FILES or bool(_REQ_FILE.match(name)):
        return True
    return rel.replace("\\", "/").lower().endswith(".txt") and "/requirements/" in "/" + rel.lower()


# -- one parsed side -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Def:
    """A public-looking definition: ``qual`` ``Class.method``, ``kind`` function / method /
    class, ``sig`` what a signature change changes, ``header`` its first and last header
    line."""

    qual: str
    kind: str
    sig: str
    header: tuple[int, int]


@dataclass(frozen=True, slots=True)
class Event:
    """Something sensitive-looking on lines ``start``..``end``: ``kind`` ``call`` / ``import``
    / ``sql`` / ``secret`` / ``all`` (``__all__``) / ``dep-kw`` (``install_requires=`` …)."""

    start: int
    end: int
    kind: str
    name: str


@dataclass(frozen=True, slots=True)
class Side:
    """What :func:`scan_python` found in one side's text (immutable: the caller caches it)."""

    defs: dict[str, Def] = field(default_factory=lambda: {})
    events: tuple[Event, ...] = ()
    #: the top-level names of every module imported anywhere in the file
    imported: frozenset[str] = frozenset()


EMPTY_SIDE = Side()


def _dotted(node: ast.expr, aliases: dict[str, str]) -> str:
    """``a.b.c`` of a name / attribute chain (the first name resolved through the file's import
    aliases); ``?`` stands for anything else (a call, a subscript)."""
    attrs: list[str] = []
    while isinstance(node, ast.Attribute):
        attrs.append(node.attr)
        node = node.value
    head = aliases.get(node.id, node.id) if isinstance(node, ast.Name) else "?"
    attrs.append(head)
    return ".".join(reversed(attrs))


def _public(name: str) -> bool:
    return not name.startswith("_") or (name.startswith("__") and name.endswith("__"))


def _header(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> tuple[int, int]:
    first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
    body = node.body[0].lineno if node.body else node.lineno
    return first, max(node.lineno, body - 1)


def _def_sig(node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> str:
    deco = "|".join(ast.dump(d) for d in node.decorator_list)
    if isinstance(node, ast.ClassDef):
        bases = "|".join(ast.dump(b) for b in (*node.bases, *node.keywords))
        return f"class:{bases}:{deco}"
    returns = ast.dump(node.returns) if node.returns is not None else ""
    return f"{type(node).__name__}:{ast.dump(node.args)}:{returns}:{deco}"


def _children(st: ast.stmt) -> list[Sequence[ast.stmt]]:
    """The statement lists nested in ``st`` (if / try / with / for / while / match …)."""
    out: list[Sequence[ast.stmt]] = []
    for attr in ("body", "orelse", "finalbody"):
        part = getattr(st, attr, None)
        if isinstance(part, list):
            out.append(part)  # pyright: ignore[reportUnknownArgumentType]
    for h in getattr(st, "handlers", ()) or ():  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        out.append(h.body)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    for case in getattr(st, "cases", ()) or ():  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        out.append(case.body)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    return out


def _main_guard(st: ast.stmt) -> bool:
    """``if __name__ == "__main__":`` — a script's entry, not the module's API."""
    return (
        isinstance(st, ast.If)
        and isinstance(st.test, ast.Compare)
        and isinstance(st.test.left, ast.Name)
        and st.test.left.id == "__name__"
    )


def _collect_defs(tree: ast.Module) -> dict[str, Def]:
    """The public module-level definitions and the methods of public classes, also inside
    ``if`` / ``try`` / ``with`` / ``for`` / ``while`` / ``match`` blocks (iteratively); not
    under a script's ``__main__`` guard."""
    out: dict[str, Def] = {}
    stack: list[tuple[Sequence[ast.stmt], str, bool]] = [(tree.body, "", False)]
    while stack:
        body, prefix, in_class = stack.pop()
        for st in body:
            if isinstance(st, ast.FunctionDef | ast.AsyncFunctionDef):
                if _public(st.name):
                    qual = prefix + st.name
                    kind = "method" if in_class else "function"
                    out.setdefault(qual, Def(qual, kind, _def_sig(st), _header(st)))
            elif isinstance(st, ast.ClassDef):
                if _public(st.name):
                    qual = prefix + st.name
                    out.setdefault(qual, Def(qual, "class", _def_sig(st), _header(st)))
                    stack.append((st.body, qual + ".", True))
            elif not _main_guard(st):
                for part in _children(st):
                    stack.append((part, prefix, in_class))
    return out


def _import_aliases(tree: ast.Module) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    aliases[a.asname] = a.name
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for a in node.names:
                if a.name != "*":
                    aliases[a.asname or a.name] = f"{node.module}.{a.name}"
    return aliases


def _is_all(target: ast.expr) -> bool:
    return isinstance(target, ast.Name) and target.id == "__all__"


def scan_python(text: str | None, *, cancel: CancelCheck | None = None) -> Side | None:
    """The :class:`Side` of Python source ``text`` (None for a text over ``MAX_AST_CHARS`` or
    one that does not parse; an absent side is :data:`EMPTY_SIDE`). The line numbers are those
    of the diff (CR LF and CR are line breaks like LF)."""
    if text is None:
        return EMPTY_SIDE
    if len(text) > MAX_AST_CHARS:
        return None
    try:
        tree = ast.parse(normalise_newlines(text), filename=PARSE_NAME)
    except SyntaxError, ValueError, RecursionError, MemoryError:
        return None
    check(cancel)
    aliases = _import_aliases(tree)
    events: list[Event] = []
    imported: set[str] = set()
    module_body = {id(st) for st in tree.body}
    for node in ast.walk(tree):
        end = getattr(node, "end_lineno", None) or getattr(node, "lineno", 0)
        if isinstance(node, ast.Call):
            events.append(Event(node.lineno, end, "call", _dotted(node.func, aliases)))
            _secret_reads(node, events, aliases)
        elif isinstance(node, ast.Import):
            for a in node.names:
                imported.add(a.name.split(".")[0])
                events.append(Event(node.lineno, end, "import", a.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
                events.append(Event(node.lineno, end, "import", node.module))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            for d in node.decorator_list:
                if not isinstance(d, ast.Call):
                    events.append(
                        Event(d.lineno, d.end_lineno or d.lineno, "call", "@" + _dotted(d, aliases))
                    )
        elif isinstance(node, ast.Constant):
            if (
                isinstance(node.value, str)
                and 12 <= len(node.value) <= 4000
                and looks_like_sql(node.value)
            ):
                events.append(Event(node.lineno, end, "sql", "SQL text"))
        elif isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if id(node) in module_body and any(_is_all(t) for t in targets):
                events.append(Event(node.lineno, end, "all", "__all__"))
            _secret_assign((_target_name(t) for t in targets), node.value, events)
        elif (
            isinstance(node, ast.Expr)
            and id(node) in module_body
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and _is_all(node.value.func.value)
        ):
            events.append(Event(node.lineno, end, "all", "__all__"))
        elif isinstance(node, ast.keyword):
            if node.arg:
                _secret_assign([node.arg], node.value, events)
                if node.arg in _DEP_KEYWORDS:  # setup(install_requires=[...])
                    events.append(
                        Event(
                            node.value.lineno,
                            node.value.end_lineno or node.lineno,
                            "dep-kw",
                            node.arg,
                        )
                    )
        elif isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=False):
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    _secret_assign([k.value], v, events)
    check(cancel)
    events.sort(key=lambda e: (e.start, e.end))
    try:
        defs = _collect_defs(tree)
    except RecursionError, MemoryError:  # ast.dump of an absurdly nested signature
        return None
    return Side(defs, tuple(events), frozenset(imported))


def _secret_assign(names: Iterable[str], value: ast.expr | None, events: list[Event]) -> None:
    """``password = "..."``: a non-empty string literal given to a secret-looking name."""
    if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
        return
    if len(value.value) < 3:
        return
    for name in names:
        if name and _SECRET_NAME.search(name):
            events.append(Event(value.lineno, value.end_lineno or value.lineno, "secret", name))


def _target_name(t: ast.expr) -> str:
    return t.id if isinstance(t, ast.Name) else t.attr if isinstance(t, ast.Attribute) else ""


def _secret_reads(node: ast.Call, events: list[Event], aliases: dict[str, str]) -> None:
    """``os.getenv("API_KEY")`` / ``os.environ.get("TOKEN")``: reading a secret-looking
    environment variable."""
    name = _dotted(node.func, aliases)
    if name not in ("os.getenv", "os.environ.get") or not node.args:
        return
    arg = node.args[0]
    if (
        isinstance(arg, ast.Constant)
        and isinstance(arg.value, str)
        and _SECRET_NAME.search(arg.value)
    ):
        events.append(Event(node.lineno, node.end_lineno or node.lineno, "secret-read", arg.value))


# -- matching names ------------------------------------------------------------------------------


def builtin_call_reason(name: str) -> str | None:
    """Why the call ``name`` (a dotted name) is sensitive, else None."""
    if name.startswith("@"):
        last = name.rsplit(".", 1)[-1]
        return name if _AUTH.match(last) else None
    head = name.split(".", 1)[0]
    last = name.rsplit(".", 1)[-1]
    if name in _BARE_CALLS:
        return name
    if head in SENSITIVE_MODULES or any(name.startswith(m + ".") for m in SENSITIVE_MODULES):
        return name
    if head == "os" and "." in name:
        rest = name.split(".", 1)[1]
        if rest in _OS_CALLS or rest.startswith(_OS_PREFIXES):
            return name
    if name == "yaml.load":
        return name
    if "." in name and last in _METHODS:
        return name
    if "." in name and _AUTH.match(last):
        return name
    if "." not in name and _AUTH.match(name):
        return name
    return None


def project_call_reason(name: str, patterns: Sequence[str]) -> str | None:
    """The project rule (a pattern of ``sensitive_calls``) that ``name`` matches, else None.
    ``send_email`` matches that name anywhere (``mail.send_email`` too), ``billing.*`` the
    names below ``billing``, ``a.b`` that exact dotted name."""
    bare = name.removeprefix("@")
    for pat in patterns:
        if "*" in pat or "?" in pat:
            if wild_match(pat, bare[:MAX_NAME_CHARS]):
                return pat
        elif bare == pat or bare.endswith("." + pat) or bare.startswith(pat + "."):
            return pat
    return None


#: a dotted name in text (linear: a name char run, then dot + name char run, repeated)
_DOTTED_NAME = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")


def _is_third_party(top: str, first_party: frozenset[str]) -> bool:
    return bool(top) and top not in _STDLIB and top not in first_party and not top.startswith("_")


# -- the classification --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Risk:
    """One hunk's class and the reasons behind it (``hunk`` = ``HunkFacts.index``)."""

    hunk: int
    kind: str
    reasons: tuple[str, ...]


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_REASON else text[: MAX_REASON - 1] + "…"


def _cap(reasons: Iterable[str]) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for r in reasons:
        seen.setdefault(_short(r), None)
    items = list(seen)
    if len(items) > MAX_REASONS:
        extra = len(items) - MAX_REASONS
        items = [*items[:MAX_REASONS], f"+{extra} more"]
    return tuple(items)


class _Lines:
    """The changed lines of every hunk of one side, sorted, to find the hunks an event touches."""

    def __init__(self, hunks: Sequence[HunkFacts], removed: bool) -> None:
        pairs = sorted(
            (ln, h.index) for h in hunks for ln in (h.removed_at if removed else h.added_at)
        )
        self.keys = [p[0] for p in pairs]
        self.owners = [p[1] for p in pairs]

    def hunks_in(self, start: int, end: int) -> set[int]:
        lo, hi = bisect_left(self.keys, start), bisect_right(self.keys, end)
        return set(self.owners[lo:hi])


def _overlaps(lines: Sequence[int], start: int, end: int) -> bool:
    i = bisect_left(lines, start)
    return i < len(lines) and lines[i] <= end


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


_QUOTED = re.compile(r"\"[^\"\n]*\"|'[^'\n]*'")


def _bracket_delta(line: str) -> int:
    plain = _QUOTED.sub("", line)
    return plain.count("[") - plain.count("]")


def _toml_dependency_lines(lines: Sequence[str], cancel: CancelCheck | None) -> frozenset[int]:
    """The 1-based lines of a TOML file that belong to a dependency table or list — one
    forward pass."""
    out: set[int] = set()
    header_dep = False
    depth = 0
    array_dep = False
    for n, line in enumerate(lines, 1):
        if n % 2000 == 0:
            check(cancel)
        if depth > 0:  # inside a list that spans lines
            if array_dep or header_dep:
                out.add(n)
            depth = max(depth + _bracket_delta(line), 0)
            continue
        if len(line) > _TOML_MAX_LINE:
            continue
        m = _TOML_HEADER.match(line)
        if m is not None and m.group(1).strip() and not line.lstrip().startswith(('"', "'")):
            header_dep = bool(_DEP_WORDS.search(m.group(1)))
            if header_dep:
                out.add(n)
            continue
        a = _TOML_ARRAY_KEY.match(line)
        if a is not None:
            array_dep = bool(_DEP_WORDS.search(a.group(1)))
            if array_dep or header_dep:
                out.add(n)
            depth = max(_bracket_delta(line[line.index("[") :]), 0)
            continue
        if header_dep:
            out.add(n)
    return frozenset(out)


def _json_dependency_lines(lines: Sequence[str], cancel: CancelCheck | None) -> frozenset[int]:
    """The 1-based lines of a JSON file inside a dependencies object (by indentation) — one
    forward pass."""
    out: set[int] = set()
    stack: list[tuple[int, str]] = []
    for n, line in enumerate(lines, 1):
        if n % 2000 == 0:
            check(cancel)
        if not line.strip():
            continue
        ind = _indent(line)
        while stack and ind <= stack[-1][0]:
            stack.pop()
        m = _JSON_OPEN.match(line)
        if m is not None:
            stack.append((len(m.group(1)), m.group(2)))
        if any(_JSON_DEP.search(key) for _, key in stack):
            out.add(n)
    return frozenset(out)


def _ini_dependency_lines(lines: Sequence[str], cancel: CancelCheck | None) -> frozenset[int]:
    """The 1-based lines of a ``setup.cfg`` that declare dependencies: the ``install_requires``
    -like keys with their indented continuation lines, and the ``[options.extras_require]``
    section — one forward pass."""
    out: set[int] = set()
    in_section = in_key = False
    for n, line in enumerate(lines, 1):
        if n % 2000 == 0:
            check(cancel)
        head = line[:_TOML_MAX_LINE]
        if head.startswith("["):
            in_section = _INI_DEP_SECTION.match(head) is not None
            in_key = False
            if in_section:
                out.add(n)
            continue
        if head[:1] in (" ", "\t") and in_key:
            out.add(n)
            continue
        in_key = _INI_DEP_KEY.match(head.lstrip()) is not None if head.strip() else in_key
        if in_key or in_section:
            out.add(n)
    return frozenset(out)


def _text_lines(text: str | None) -> list[str]:
    return normalise_newlines(text).split("\n") if text else []


def _dependency_sections(
    rel: str, facts: DiffFacts, cancel: CancelCheck | None
) -> tuple[frozenset[int], frozenset[int]] | None:
    """For a file with dependency *sections*: the dependency lines of its new and old text
    (None: not such a file)."""
    low = rel.rsplit("/", 1)[-1].lower()
    if low not in _DEP_SECTION_FILES or is_dependency_file(rel):
        return None
    probe = (
        _toml_dependency_lines
        if low.endswith(".toml")
        else _ini_dependency_lines
        if low.endswith(".cfg")
        else _json_dependency_lines
    )
    return (
        probe(_text_lines(facts.new_text), cancel),
        probe(_text_lines(facts.old_text), cancel),
    )


def _dependency_reasons(
    rel: str, h: HunkFacts, sections: tuple[frozenset[int], frozenset[int]] | None
) -> list[str]:
    name = rel.rsplit("/", 1)[-1]
    if is_dependency_file(rel):
        return [f"changes dependency file `{name}`"]
    if sections is None:
        return []
    new_dep, old_dep = sections
    if any(ln in new_dep for ln in h.added_at) or any(ln in old_dep for ln in h.removed_at):
        return [f"changes the dependencies in `{name}`"]
    return []


# -- declared dependencies -----------------------------------------------------------------------
#: import name -> the distribution that provides it, where they differ (normalised names)
_DIST_OF_IMPORT = {
    "yaml": "pyyaml",
    "pil": "pillow",
    "cv2": "opencv-python",
    "sklearn": "scikit-learn",
    "bs4": "beautifulsoup4",
    "dateutil": "python-dateutil",
    "attr": "attrs",
    "jwt": "pyjwt",
    "dotenv": "python-dotenv",
    "serial": "pyserial",
    "wx": "wxpython",
    "git": "gitpython",
    "openssl": "pyopenssl",
    "crypto": "pycryptodome",
    "magic": "python-magic",
    "docx": "python-docx",
    "skimage": "scikit-image",
    "mpl_toolkits": "matplotlib",
    "google": "protobuf",
    "msgpack": "msgpack-python",
    "psycopg2": "psycopg2-binary",
    "usb": "pyusb",
    "zmq": "pyzmq",
    "markdown": "markdown",
}
_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def norm_dist(name: str) -> str:
    """A distribution or import name in comparable form (lower case, ``-`` for ``_`` / ``.``)."""
    return re.sub(r"[-_.]+", "-", name.strip().lower())


def _req_names(items: Iterable[object]) -> set[str]:
    out: set[str] = set()
    for item in items:
        if isinstance(item, str):
            m = _REQ_NAME.match(item)
            if m is not None:
                out.add(norm_dist(m.group(1)))
    return out


def parse_declared(files: Iterable[tuple[str, str]]) -> frozenset[str] | None:
    """The distributions a project declares, from ``(file name, text)`` pairs of its
    ``pyproject.toml`` and ``requirements*.txt`` (normalised names; None: no such file was
    given, so there is nothing to compare with). A file that does not parse declares nothing."""
    names: set[str] = set()
    seen = False
    for name, text in files:
        seen = True
        low = name.rsplit("/", 1)[-1].lower()
        if low.endswith(".toml"):
            try:
                data = tomllib.loads(text)
            except tomllib.TOMLDecodeError, ValueError, RecursionError:
                continue
            names |= _pyproject_names(data)
        else:
            names |= _req_names(
                line.split("#", 1)[0]
                for line in text.splitlines()
                if not line.lstrip().startswith("-")
            )
    return frozenset(names) if seen else None


def _pyproject_names(data: dict[str, object]) -> set[str]:
    out: set[str] = set()

    def table(value: object) -> dict[str, object]:
        return value if isinstance(value, dict) else {}  # pyright: ignore[reportUnknownVariableType]

    def lst(value: object) -> list[object]:
        return value if isinstance(value, list) else []  # pyright: ignore[reportUnknownVariableType]

    project = table(data.get("project"))
    out |= _req_names(lst(project.get("dependencies")))
    for group in table(project.get("optional-dependencies")).values():
        out |= _req_names(lst(group))
    for group in table(data.get("dependency-groups")).values():
        out |= _req_names(lst(group))
    out |= _req_names(lst(table(data.get("build-system")).get("requires")))
    tool = table(data.get("tool"))
    poetry = table(tool.get("poetry"))
    out |= {norm_dist(k) for k in table(poetry.get("dependencies"))}
    for g in table(table(poetry.get("group")) or {}).values():
        out |= {norm_dist(k) for k in table(table(g).get("dependencies"))}
    out |= _req_names(lst(table(tool.get("uv")).get("dev-dependencies")))
    out.discard("python")
    return out


def is_declared(top: str, declared: frozenset[str]) -> bool:
    """The import ``top`` is provided by a declared distribution."""
    low = norm_dist(top)
    return low in declared or _DIST_OF_IMPORT.get(top.lower(), "\0") in declared


def _name_of(rel: str) -> str:
    return rel.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _is_prose(rel: str) -> bool:
    """A prose or data file: its text is never scanned (``CMakeLists.txt`` is code)."""
    low = rel.lower()
    return low.endswith(_PROSE) and _name_of(rel) != "cmakelists.txt"


def _is_script(rel: str) -> bool:
    """A shell, PowerShell, batch, CI yaml, Dockerfile or Makefile file."""
    name = _name_of(rel)
    return name.endswith(_SHELL_SUFFIXES) or name.startswith(_SHELL_NAMES)


def _is_env_file(rel: str) -> bool:
    name = _name_of(rel)
    return name.startswith(".env") or name.endswith(".env")


def _is_comment(stripped: str, script: bool) -> bool:
    if stripped.startswith(_COMMENT_STARTS):
        return True
    return script and (stripped[:4].lower() == "rem " or stripped.startswith("::"))


def _risky_rm(line: str) -> bool:
    """``rm`` with a recursive flag on an absolute or home path (``rm -rf /``, ``rm -r ~/x``)."""
    for m in _RM.finditer(line):
        recursive = target = False
        for tok in m.group(1).split():
            if tok.startswith("-"):
                recursive = (
                    recursive
                    or tok == "--recursive"
                    or (not tok.startswith("--") and ("r" in tok or "R" in tok))
                )
            elif tok.strip("\"'").startswith(("/", "~", "$HOME", "${HOME}")):
                target = True
        if recursive and target:
            return True
    return False


def _env_secret(line: str) -> bool:
    """``API_TOKEN=abcdefgh`` in an env file: a secret-named key with a value of three or more
    characters (as the quoted-literal rule); ``KEY=`` and ``KEY=${OTHER}`` are not."""
    m = _ENV_LINE.match(line)
    if m is None or _ENV_SECRET_NAME.search(m.group(1)) is None:
        return False
    value = m.group(2).strip()
    if value[:1] in ("'", '"'):
        end = value.find(value[0], 1)
        value = value[1:end] if end > 0 else value[1:]
    else:
        value = value.split(" #", 1)[0].strip()
    return len(value) >= 3 and not value.startswith("$")


def _text_reasons(h: HunkFacts, rules: Rules, rel: str = "") -> tuple[list[str], list[str]]:
    """``(api reasons, sensitive reasons)`` of a hunk by plain text (files not parsed)."""
    api: list[str] = []
    sens: list[str] = []
    html = rel.lower().endswith(_HTML)
    script = _is_script(rel)
    env = _is_env_file(rel)
    name = _name_of(rel)
    cmake = name == "cmakelists.txt" or name.endswith(".cmake")
    npm = name == "package.json"
    if not html:
        for line in h.removed:
            m = _PY_TOP_DEF.match(line) or _JS_EXPORT.match(line)
            if m is not None:
                api.append(f"changes or removes `{m.group(1)}` (read as text)")
            elif line.lstrip().startswith("__all__"):
                api.append("changes `__all__`")
    labels: dict[str, None] = {}
    for line in (*h.removed, *h.added):
        stripped = line.strip()
        if not stripped or _is_comment(stripped, script):
            continue
        line = line[:MAX_SCAN_CHARS]
        if html:
            for rx, label in _HTML_SENSITIVE:
                if rx.search(line):
                    labels.setdefault(label, None)
            continue
        for rx, label in (*_TEXT_SENSITIVE, *_TEXT_ANYWHERE, *(_TEXT_SHELL if script else ())):
            if rx.search(line):
                labels.setdefault(label, None)
        if script and _risky_rm(line):
            labels.setdefault("a recursive delete of an absolute or home path", None)
        if env and _env_secret(line):
            labels.setdefault("an unquoted secret value", None)
        if npm and _NPM_LIFECYCLE.match(line):
            labels.setdefault("an npm lifecycle script (runs on install)", None)
        if cmake and _CMAKE.search(line):
            labels.setdefault("a CMake command that runs or downloads something", None)
        if looks_like_sql(line):
            labels.setdefault("SQL", None)
        if rules.sensitive_calls:
            hit: dict[str, None] = {}
            for token in _DOTTED_NAME.findall(line):
                pat = project_call_reason(token, rules.sensitive_calls)
                if pat is not None:
                    hit.setdefault(pat, None)
            sens.extend(f"uses `{pat}` (project rule)" for pat in hit)
    sens = [f"mentions {label} (read as text)" for label in labels] + sens
    return api, sens


def _new_third_party_text(h: HunkFacts, old_text: str | None) -> list[str]:
    out: list[str] = []
    for line in h.added:
        m = _JS_IMPORT.search(line[:MAX_SCAN_CHARS])
        if m is not None:
            pkg = m.group(1).removeprefix("node:")
            if pkg.split("/")[0] not in _NODE_BUILTINS and pkg not in (old_text or ""):
                out.append(f"imports the new package `{pkg}`")
    return out


def classify(
    facts: DiffFacts,
    *,
    path: str | None = None,
    verdicts: Sequence[Verdict] = (),
    rules: Rules | None = None,
    first_party: Iterable[str] = (),
    declared: frozenset[str] | None = None,
    default_critical: Sequence[str] | None = None,
    old_side: Side | None = None,
    new_side: Side | None = None,
    cancel: CancelCheck | None = None,
) -> tuple[Risk, ...]:
    """The :class:`Risk` of every hunk of ``facts`` that changes a line.

    ``path``: the file's project-relative path with ``/`` (default ``facts.path``) — the path
    rules use it; ``verdicts``: the semantic diff's, a ``cosmetic`` one makes the hunk
    cosmetic; ``rules``: the project's; ``first_party``: top-level module names that are the
    project's own (an import of one is not a new dependency); ``declared``: the distributions
    its ``pyproject.toml`` / ``requirements*.txt`` declare (:func:`parse_declared`; None: none
    known — a third-party import then counts when the file did not import it before);
    ``default_critical``: the built-in critical path patterns (the user's setting
    ``review.default_critical_paths``; None: :data:`DEFAULT_CRITICAL_PATHS`, empty: none);
    ``old_side`` / ``new_side``: the
    :func:`scan_python` results when the caller cached them (None: scanned here — Python
    files only)."""
    rules = rules or Rules()
    rel = (path if path is not None else facts.path).replace("\\", "/")
    cosmetic = {v.hunk: v for v in verdicts if v.kind == COSMETIC}
    is_py = rel.lower().endswith(_PY_SUFFIXES)
    sides: tuple[Side, Side] | None = None
    if is_py and any(h.removed or h.added for h in facts.hunks):
        old = old_side if old_side is not None else scan_python(facts.old_text, cancel=cancel)
        new = new_side if new_side is not None else scan_python(facts.new_text, cancel=cancel)
        if old is not None and new is not None:
            sides = (old, new)
    check(cancel)
    test_path = is_test_path(rel)
    critical = next((p for p in rules.critical_paths if path_matches(p, rel)), None)
    default_hit = _default_critical(
        DEFAULT_CRITICAL_PATHS if default_critical is None else default_critical, rel
    )
    script = _is_script(rel)
    test_rule = next((p for p in rules.test_paths if path_matches(p, rel)), None)
    known = frozenset(first_party) | {
        part.removesuffix(".py").removesuffix(".pyi") for part in rel.split("/")
    }
    api_hits: dict[int, list[str]] = {}
    sens_hits: dict[int, list[str]] = {}
    dep_hits: dict[int, list[str]] = {}
    if sides is not None:
        _python_signals(
            facts,
            sides,
            rel,
            rules,
            known,
            declared,
            api_hits,
            sens_hits,
            dep_hits,
            test_path,
            cancel,
        )
    sections = _dependency_sections(rel, facts, cancel)
    conftest = rel.rsplit("/", 1)[-1] == "conftest.py"
    out: list[Risk] = []
    for h in facts.hunks:
        check(cancel)
        if not (h.removed or h.added):
            continue
        reasons: dict[str, list[str]] = {k: [] for k in KINDS}
        reasons[DEPENDENCY].extend(_dependency_reasons(rel, h, sections))
        reasons[DEPENDENCY].extend(dep_hits.get(h.index, ()))
        if sides is not None:
            reasons[API].extend(api_hits.get(h.index, ()))
            reasons[SENSITIVE].extend(sens_hits.get(h.index, ()))
        else:
            text_api, text_sens = _text_reasons(h, rules, rel)
            if _is_prose(rel):
                text_api, text_sens = [], []
            reasons[API].extend(text_api)
            reasons[SENSITIVE].extend(text_sens)
            if not is_py:
                reasons[DEPENDENCY].extend(_new_third_party_text(h, facts.old_text))
        if default_hit is not None and _has_code_line(h, script):
            reasons[SENSITIVE].insert(0, f"in critical path `{default_hit}` (built-in default)")
        notes: list[str] = []
        if test_path:
            reasons[API] = []
            # the built-in findings stay in the reasons ("in a test file; calls …") and do not
            # raise the hunk — except in conftest.py, which pytest runs by itself; the project's
            # own names always raise
            own = [r for r in reasons[SENSITIVE] if "project rule" in r]
            builtin = [r for r in reasons[SENSITIVE] if "project rule" not in r]
            if conftest:
                reasons[SENSITIVE] = [*builtin, *own]
            else:
                reasons[SENSITIVE] = own
                notes = builtin
        if critical is not None:
            reasons[SENSITIVE].insert(0, f"in critical path `{critical}` (project rule)")
        verdict = cosmetic.get(h.index)
        kind, why = _pick(reasons, test_path, verdict, bool(critical), notes)
        if test_rule is not None and kind in (LOGIC, TEST):
            why = [*why, f"also matches the project's test_paths `{test_rule}` (not lowered)"]
        out.append(Risk(h.index, kind, _cap(why)))
    return tuple(out)


def _default_critical(patterns: Sequence[str], rel: str) -> str | None:
    """The built-in pattern that makes ``rel`` critical, else None. A ``!pattern`` excludes a
    name wherever it stands in the list; matching ignores case."""
    low = rel.lower()
    hit: str | None = None
    for pat in patterns:
        if pat.startswith("!"):
            if path_matches(pat[1:].lower(), low):
                return None
        elif hit is None and path_matches(pat.lower(), low):
            hit = pat
    return hit


def _has_code_line(h: HunkFacts, script: bool) -> bool:
    """A changed line that is neither blank nor a comment (a comment-only edit of a script
    is not lifted by a built-in path)."""
    for line in (*h.removed, *h.added):
        stripped = line.strip()
        if stripped and not _is_comment(stripped, script):
            return True
    return False


def _pick(
    reasons: dict[str, list[str]],
    test_path: bool,
    verdict: Verdict | None,
    critical: bool,
    notes: Sequence[str] = (),
) -> tuple[str, list[str]]:
    """The class and reasons of a hunk from the reasons found per class."""
    cosmetic_why: list[str] = []
    if verdict is not None:
        cosmetic_why = [
            "only whitespace changed (equal ignoring whitespace)"
            if verdict.basis == BASIS_WHITESPACE
            else "only formatting changed (equal syntax trees)"
        ]
        # equal code: what the lines mention did not change; only a critical path (a rule
        # that raises) still lifts the hunk
        if not critical:
            return COSMETIC_KIND, cosmetic_why
        return SENSITIVE, [*reasons[SENSITIVE][:1], *cosmetic_why]
    for kind in (API, DEPENDENCY, SENSITIVE):
        if reasons[kind]:
            return kind, reasons[kind]
    if test_path:
        return TEST, ["in a test file", *notes]
    return LOGIC, ["no api, dependency or sensitive signal found"]


def _python_signals(
    facts: DiffFacts,
    sides: tuple[Side, Side],
    rel: str,
    rules: Rules,
    known: frozenset[str],
    declared: frozenset[str] | None,
    api: dict[int, list[str]],
    sens: dict[int, list[str]],
    dep: dict[int, list[str]],
    test_path: bool,
    cancel: CancelCheck | None,
) -> None:
    """Fill the per-hunk reasons from the two parsed sides."""
    old, new = sides
    added = _Lines(facts.hunks, removed=False)
    removed = _Lines(facts.hunks, removed=True)
    by_index = {h.index: h for h in facts.hunks}
    private = _private_path(rel) or test_path
    # public API
    if not private:
        _api_signals(old, new, by_index, api, cancel)
    # events on the new side (added lines) and the old side (removed lines)
    new_names: dict[int, set[str]] = {}
    for n, ev in enumerate(new.events):
        if n % 512 == 0:
            check(cancel)
        for hi in added.hunks_in(ev.start, ev.end):
            why = _event_reason(ev, rules, known, declared, old)
            if why is None:
                continue
            target, text = why
            if target == API and private:
                continue
            (dep if target == DEPENDENCY else api if target == API else sens).setdefault(
                hi, []
            ).append(text)
            new_names.setdefault(hi, set()).add(ev.name)
    for n, ev in enumerate(old.events):
        if n % 512 == 0:
            check(cancel)
        for hi in removed.hunks_in(ev.start, ev.end):
            if ev.kind == "dep-kw":
                dep.setdefault(hi, []).append(f"changes `{ev.name}` (the declared dependencies)")
                continue
            if ev.kind not in ("call", "import") or ev.name in new_names.get(hi, ()):
                if ev.kind == "all" and not private:
                    api.setdefault(hi, []).append("changes `__all__`")
                continue
            why = _event_reason(ev, rules, known, declared, new, removal=True)
            if why is None or why[0] != SENSITIVE:
                continue
            sens.setdefault(hi, []).append(why[1])


def _api_signals(
    old: Side,
    new: Side,
    hunks: dict[int, HunkFacts],
    api: dict[int, list[str]],
    cancel: CancelCheck | None,
) -> None:
    for n, d in enumerate(old.defs.values()):
        if n % 256 == 0:
            check(cancel)
        for h in hunks.values():
            if not _overlaps(h.removed_at, *d.header):
                continue
            other = new.defs.get(d.qual)
            noun = "public " + d.kind
            if other is None:
                api.setdefault(h.index, []).append(f"removes {noun} `{d.qual}`")
            elif other.sig != d.sig:
                api.setdefault(h.index, []).append(f"changes the signature of {noun} `{d.qual}`")
    for n, d in enumerate(new.defs.values()):
        if n % 256 == 0:
            check(cancel)
        other = old.defs.get(d.qual)
        if other is None or other.sig == d.sig:
            continue
        for h in hunks.values():
            if _overlaps(h.added_at, *d.header):
                text = f"changes the signature of public {d.kind} `{d.qual}`"
                if text not in api.get(h.index, ()):
                    api.setdefault(h.index, []).append(text)


def _event_reason(
    ev: Event,
    rules: Rules,
    known: frozenset[str],
    declared: frozenset[str] | None,
    other: Side,
    *,
    removal: bool = False,
) -> tuple[str, str] | None:
    """``(class, reason)`` of one call / import / literal event, else None."""
    if ev.kind == "call":
        project = project_call_reason(ev.name, rules.sensitive_calls)
        builtin = builtin_call_reason(ev.name)
        if project is not None:
            verb = "removes the call to" if removal else "calls"
            return SENSITIVE, f"{verb} `{ev.name}` (project rule `{project}`)"
        if builtin is not None:
            return SENSITIVE, f"{'removes the call to' if removal else 'calls'} `{builtin}`"
        return None
    if ev.kind == "import":
        top = ev.name.split(".")[0]
        project = project_call_reason(ev.name, rules.sensitive_calls)
        verb = "removes the import of" if removal else "imports"
        if project is not None:
            return SENSITIVE, f"{verb} `{ev.name}` (project rule `{project}`)"
        if ev.name in SENSITIVE_MODULES or top in SENSITIVE_MODULES:
            return SENSITIVE, f"{verb} `{ev.name}`"
        if not removal and _is_third_party(top, known):
            if declared is None:
                if top not in other.imported:
                    return DEPENDENCY, (
                        f"imports the third-party package `{top}`, new to this file "
                        "(no pyproject.toml / requirements file to compare with)"
                    )
            elif not is_declared(top, declared):
                return DEPENDENCY, (
                    f"imports `{top}`, which no pyproject.toml / requirements file declares "
                    "and the project does not contain"
                )
        return None
    if ev.kind == "dep-kw":
        return DEPENDENCY, f"changes `{ev.name}` (the declared dependencies)"
    if removal:
        return None
    if ev.kind == "sql":
        return SENSITIVE, "contains SQL text"
    if ev.kind == "secret":
        return SENSITIVE, f"sets a literal for `{ev.name}`"
    if ev.kind == "secret-read":
        return SENSITIVE, f"reads `{ev.name}` from the environment"
    if ev.kind == "all":
        return API, "changes `__all__`"
    return None


def risk_by_hunk(risks: Iterable[Risk]) -> dict[int, Risk]:
    return {r.hunk: r for r in risks}
