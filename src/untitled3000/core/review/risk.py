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
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from untitled3000.core.globs import glob_match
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


def path_matches(pattern: str, rel: str) -> bool:
    """``rel`` (project-relative, ``/``) matches the glob ``pattern``: a pattern without ``/``
    matches a file or folder name at any depth, one ending in ``/`` a folder, and a folder
    matches everything below it."""
    pat = pattern.replace("\\", "/").strip()
    if not pat:
        return False
    pat = pat.removeprefix("./").removeprefix("/").rstrip("/")
    if not pat:
        return False
    if "/" not in pat:
        pat = "**/" + pat
    path = rel.replace("\\", "/")
    return glob_match(pat, path) or glob_match(pat + "/**", path)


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
_SQL = re.compile(
    r"\b(SELECT\b.+?\bFROM|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|DROP\s+(?:TABLE|DATABASE)"
    r"|CREATE\s+TABLE|ALTER\s+TABLE)\b",
    re.DOTALL,
)
#: plain-text patterns for files that are not parsed: (regex, what the reason names)
_TEXT_SENSITIVE: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(p), label)
    for p, label in (
        (r"\bsubprocess\b|\bPopen\b|\bos\.system\b|\bchild_process\b|\bexecSync\b", "a subprocess"),
        (r"\b(?:eval|exec)\s*\(", "eval / exec"),
        (
            r"\b(?:SELECT\b.+?\bFROM|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|DROP\s+TABLE)",
            "SQL",
        ),
        (
            r"\b(?:requests|httpx|urllib|axios)\b|\bfetch\s*\(|\bXMLHttpRequest\b|https?://",
            "network access",
        ),
        (r"\b(?:readFile|writeFile|unlink|rmSync|rmtree|chmod)\w*\s*\(", "file access"),
        (r"\bopen\s*\(", "file access"),
        (
            r"passw(?:or)?d|secret|api[_-]?key|private[_-]?key|\btoken\b|-----BEGIN [A-Z ]*KEY",
            "a secret",
        ),
        (
            r"\b(?:authenticate|authorize|login_required|check_password|jwt|oauth)\b",
            "authentication",
        ),
    )
)
_PY_SUFFIXES = (".py", ".pyi", ".pyw")
#: prose and data files: their text is never scanned for sensitive words
_PROSE = (".md", ".rst", ".txt", ".adoc", ".csv", ".svg", ".html", ".htm", ".tex", ".po", ".lock")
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
_DEP_SECTION_FILES = frozenset({"pyproject.toml", "cargo.toml", "package.json", "composer.json"})
_REQ_FILE = re.compile(r"^(?:requirements|constraints)[\w.-]*\.(?:txt|in)$", re.IGNORECASE)
_TOML_HEADER = re.compile(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(?:#.*)?$")
_TOML_ARRAY_KEY = re.compile(r"^\s*([A-Za-z_][\w.-]*|\"[^\"]+\")\s*=\s*\[")
_TOML_KEY = re.compile(r"^\s*([A-Za-z_][\w.-]*)\s*=")
_DEP_WORDS = re.compile(r"dependenc|requires|install_requires", re.IGNORECASE)
_JSON_OPEN = re.compile(r'^(\s*)"([^"]+)"\s*:\s*[{\[]\s*$')
_JSON_DEP = re.compile(r"ependencies$|^require(?:-dev)?$")

_TEST_DIRS = frozenset({"test", "tests", "__tests__", "spec", "specs", "testing", "e2e", "cypress"})
_TEST_NAME = re.compile(
    r"^(?:test_.*|.*_test\.\w+|conftest\.py|.*\.(?:test|spec)\.\w+|.*(?:Test|Tests|Spec)\.\w+|"
    r"test\.\w+)$"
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
    """``rel`` looks like a test file (a test folder, ``test_*.py``, ``*_test.go``,
    ``*.spec.ts`` …)."""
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
    / ``sql`` / ``secret`` / ``all`` (``__all__``)."""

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


def _collect_defs(tree: ast.Module) -> dict[str, Def]:
    """The public module-level definitions and the methods of public classes (iteratively)."""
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
            elif isinstance(st, ast.If | ast.Try | ast.With):
                # definitions under ``if TYPE_CHECKING`` / ``try`` are still the module's
                stack.append((st.body, prefix, in_class))
                orelse = getattr(st, "orelse", None)
                if isinstance(orelse, list) and orelse:
                    stack.append((orelse, prefix, in_class))  # pyright: ignore[reportUnknownArgumentType]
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
                and _SQL.search(node.value)
            ):
                events.append(Event(node.lineno, end, "sql", "SQL text"))
        elif isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if id(node) in module_body and any(_is_all(t) for t in targets):
                events.append(Event(node.lineno, end, "all", "__all__"))
            _secret_assign((_target_name(t) for t in targets), node.value, events)
        elif isinstance(node, ast.keyword):
            if node.arg:
                _secret_assign([node.arg], node.value, events)
        elif isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=False):
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    _secret_assign([k.value], v, events)
    check(cancel)
    events.sort(key=lambda e: (e.start, e.end))
    return Side(_collect_defs(tree), tuple(events), frozenset(imported))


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
            rx = "^" + re.escape(pat).replace(r"\*", ".*").replace(r"\?", ".") + "$"
            if re.match(rx, bare):
                return pat
        elif bare == pat or bare.endswith("." + pat) or bare.startswith(pat + "."):
            return pat
    return None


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


def _in_toml_dependencies(lines: Sequence[str], at: int) -> bool:
    """Line ``at`` (1-based) of a TOML file belongs to a dependency list or table."""
    for i in range(min(at, len(lines)) - 1, max(-1, at - 3000), -1):
        line = lines[i]
        m = _TOML_HEADER.match(line)
        if m is not None and not line.lstrip().startswith(('"', "'")):
            return bool(_DEP_WORDS.search(m.group(1)))
        a = _TOML_ARRAY_KEY.match(line)
        if a is not None and _DEP_WORDS.search(a.group(1)):
            return True
        if a is None and _TOML_KEY.match(line) is not None and i != at - 1:
            continue
    return False


def _in_json_dependencies(lines: Sequence[str], at: int) -> bool:
    """Line ``at`` (1-based) of a JSON file lies inside a dependencies object."""
    if not 1 <= at <= len(lines):
        return False
    want = _indent(lines[at - 1])
    for i in range(at - 2, max(-1, at - 3000), -1):
        m = _JSON_OPEN.match(lines[i])
        if m is not None and len(m.group(1)) < want:
            if _JSON_DEP.search(m.group(2)):
                return True
            want = len(m.group(1))
            if want == 0:
                return False
    return False


def _text_lines(text: str | None) -> list[str]:
    return normalise_newlines(text).split("\n") if text else []


def _dependency_reasons(rel: str, facts: DiffFacts, h: HunkFacts) -> list[str]:
    name = rel.rsplit("/", 1)[-1]
    if is_dependency_file(rel):
        return [f"changes dependency file `{name}`"]
    low = name.lower()
    if low not in _DEP_SECTION_FILES:
        return []
    probe = _in_toml_dependencies if low.endswith(".toml") else _in_json_dependencies
    new_lines = _text_lines(facts.new_text)
    old_lines = _text_lines(facts.old_text)
    for ln in h.added_at:
        if probe(new_lines, ln):
            return [f"changes the dependencies in `{name}`"]
    for ln in h.removed_at:
        if probe(old_lines, ln):
            return [f"changes the dependencies in `{name}`"]
    return []


def _text_reasons(h: HunkFacts, rules: Rules) -> tuple[list[str], list[str]]:
    """``(api reasons, sensitive reasons)`` of a hunk by plain text (files not parsed)."""
    api: list[str] = []
    sens: list[str] = []
    for line in h.removed:
        m = _PY_TOP_DEF.match(line) or _JS_EXPORT.match(line)
        if m is not None:
            api.append(f"changes or removes `{m.group(1)}` (read as text)")
        elif line.lstrip().startswith("__all__"):
            api.append("changes `__all__`")
    labels: dict[str, None] = {}
    for line in (*h.removed, *h.added):
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "//")):
            continue
        for rx, label in _TEXT_SENSITIVE:
            if rx.search(line):
                labels.setdefault(label, None)
        for pat in rules.sensitive_calls:
            core = pat.replace("*", "").replace("?", "")
            if core and re.search(r"(?<![\w.])" + re.escape(core) + r"(?!\w)", line):
                sens.append(f"uses `{pat}` (project rule)")
    sens = [f"mentions {label} (read as text)" for label in labels] + sens
    return api, sens


def _new_third_party_text(h: HunkFacts, old_text: str | None) -> list[str]:
    out: list[str] = []
    for line in h.added:
        m = _JS_IMPORT.search(line)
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
    old_side: Side | None = None,
    new_side: Side | None = None,
    cancel: CancelCheck | None = None,
) -> tuple[Risk, ...]:
    """The :class:`Risk` of every hunk of ``facts`` that changes a line.

    ``path``: the file's project-relative path with ``/`` (default ``facts.path``) — the path
    rules use it; ``verdicts``: the semantic diff's, a ``cosmetic`` one makes the hunk
    cosmetic; ``rules``: the project's; ``first_party``: top-level module names that are the
    project's own (an import of one is not a new dependency); ``old_side`` / ``new_side``: the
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
    test_rule = next((p for p in rules.test_paths if path_matches(p, rel)), None)
    known = frozenset(first_party) | {
        part.removesuffix(".py").removesuffix(".pyi") for part in rel.split("/")
    }
    api_hits: dict[int, list[str]] = {}
    sens_hits: dict[int, list[str]] = {}
    dep_hits: dict[int, list[str]] = {}
    if sides is not None:
        _python_signals(facts, sides, rel, rules, known, api_hits, sens_hits, dep_hits, test_path)
    out: list[Risk] = []
    for h in facts.hunks:
        check(cancel)
        if not (h.removed or h.added):
            continue
        reasons: dict[str, list[str]] = {k: [] for k in KINDS}
        reasons[DEPENDENCY].extend(_dependency_reasons(rel, facts, h))
        reasons[DEPENDENCY].extend(dep_hits.get(h.index, ()))
        if sides is not None:
            reasons[API].extend(api_hits.get(h.index, ()))
            reasons[SENSITIVE].extend(sens_hits.get(h.index, ()))
        else:
            text_api, text_sens = _text_reasons(h, rules)
            if rel.lower().endswith(_PROSE):
                text_api, text_sens = [], []
            reasons[API].extend(text_api)
            reasons[SENSITIVE].extend(text_sens)
            if not is_py:
                reasons[DEPENDENCY].extend(_new_third_party_text(h, facts.old_text))
        if test_path:
            reasons[API] = []
            # a test file only counts as sensitive through the project's own names
            reasons[SENSITIVE] = [r for r in reasons[SENSITIVE] if "project rule" in r]
        if critical is not None:
            reasons[SENSITIVE].insert(0, f"in critical path `{critical}` (project rule)")
        verdict = cosmetic.get(h.index)
        kind, why = _pick(reasons, test_path, verdict, bool(critical))
        if test_rule is not None and kind in (LOGIC, TEST):
            why = [*why, f"also matches the project's test_paths `{test_rule}` (not lowered)"]
        out.append(Risk(h.index, kind, _cap(why)))
    return tuple(out)


def _pick(
    reasons: dict[str, list[str]], test_path: bool, verdict: Verdict | None, critical: bool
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
        return TEST, ["in a test file"]
    return LOGIC, ["no api, dependency or sensitive signal found"]


def _python_signals(
    facts: DiffFacts,
    sides: tuple[Side, Side],
    rel: str,
    rules: Rules,
    known: frozenset[str],
    api: dict[int, list[str]],
    sens: dict[int, list[str]],
    dep: dict[int, list[str]],
    test_path: bool,
) -> None:
    """Fill the per-hunk reasons from the two parsed sides."""
    old, new = sides
    added = _Lines(facts.hunks, removed=False)
    removed = _Lines(facts.hunks, removed=True)
    by_index = {h.index: h for h in facts.hunks}
    private = _private_path(rel) or test_path
    # public API
    if not private:
        _api_signals(old, new, by_index, api)
    # events on the new side (added lines) and the old side (removed lines)
    new_names: dict[int, set[str]] = {}
    for ev in new.events:
        for hi in added.hunks_in(ev.start, ev.end):
            why = _event_reason(ev, rules, known, old, rel)
            if why is None:
                continue
            target, text = why
            if target == API and private:
                continue
            (dep if target == DEPENDENCY else api if target == API else sens).setdefault(
                hi, []
            ).append(text)
            new_names.setdefault(hi, set()).add(ev.name)
    for ev in old.events:
        for hi in removed.hunks_in(ev.start, ev.end):
            if ev.kind not in ("call", "import") or ev.name in new_names.get(hi, ()):
                if ev.kind == "all" and not private:
                    api.setdefault(hi, []).append("changes `__all__`")
                continue
            why = _event_reason(ev, rules, known, new, rel, removal=True)
            if why is None or why[0] != SENSITIVE:
                continue
            sens.setdefault(hi, []).append(why[1])


def _api_signals(
    old: Side, new: Side, hunks: dict[int, HunkFacts], api: dict[int, list[str]]
) -> None:
    for d in old.defs.values():
        for h in hunks.values():
            if not _overlaps(h.removed_at, *d.header):
                continue
            other = new.defs.get(d.qual)
            noun = "public " + d.kind
            if other is None:
                api.setdefault(h.index, []).append(f"removes {noun} `{d.qual}`")
            elif other.sig != d.sig:
                api.setdefault(h.index, []).append(f"changes the signature of {noun} `{d.qual}`")
    for d in new.defs.values():
        other = old.defs.get(d.qual)
        if other is None or other.sig == d.sig:
            continue
        for h in hunks.values():
            if _overlaps(h.added_at, *d.header):
                text = f"changes the signature of public {d.kind} `{d.qual}`"
                if text not in api.get(h.index, ()):
                    api.setdefault(h.index, []).append(text)


def _event_reason(
    ev: Event, rules: Rules, known: frozenset[str], other: Side, rel: str, *, removal: bool = False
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
        if not removal and _is_third_party(top, known) and top not in other.imported:
            return DEPENDENCY, f"imports the new third-party package `{top}`"
        return None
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
