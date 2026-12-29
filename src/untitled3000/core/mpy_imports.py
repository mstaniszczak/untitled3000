"""Import check for MicroPython files: which imports the board (or the project) cannot satisfy
(pure, wx-free, ``ast`` only - no code runs).

* :func:`collect_imports` ``(text)`` -> :class:`ImportScan`: the absolute imports of a file
  (``import a.b``, ``from a import b``, and ``__import__("a")`` with a literal) with their
  positions. Relative imports are local and left out. Imports that are *allowed to fail* are
  left out too: inside the ``try`` body of a ``try`` whose handlers catch ``ImportError`` /
  ``ModuleNotFoundError`` / ``Exception`` / ``BaseException`` / everything (the fallback
  idiom), and under ``if TYPE_CHECKING:`` / ``if False:``.
* :func:`check_imports` ``(scan, env)`` -> :class:`ImportDiagnostic` list: a module is known
  when it is one of the board's modules (:attr:`ImportEnv.modules`, ``help('modules')``; else
  the built-in list of the port, ``approximate``), a name under ``lib/`` / the sync root / the
  project (:attr:`ImportEnv.local`), a name MicroPython never lists (:data:`ALWAYS_THERE`) or a
  ``u``-prefixed alias (``utime`` for ``time``) of a known module.
* Positions follow the diagnostics model: 0-based line, **UTF-8 byte** columns (what ``ast``
  reports, Scintilla and :class:`~untitled3000.core.diagnostics.Diagnostic` use).
* Parsing is not incremental: texts over :data:`MAX_CHARS` are not parsed; callers run this
  off the GUI thread.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final, NamedTuple

from untitled3000.core.diagnostics import Diagnostic
from untitled3000.core.diagnostics import Severity as DiagSeverity
from untitled3000.core.textpos import Pos, Span

SOURCE: Final = "micropython"
CODE: Final = "unknown-import"
MAX_CHARS: Final = 1_000_000  # bigger texts are not parsed at all

#: Names a board always has although ``help('modules')`` may leave them out.
ALWAYS_THERE: Final = frozenset({"micropython", "builtins", "sys", "__main__"})

#: Exceptions whose ``except`` makes a failed import in the ``try`` body harmless.
_IMPORT_CATCHERS: Final = frozenset(
    {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
)

_COMMON: Final = [
    "__main__",
    "_asyncio",
    "_thread",
    "array",
    "asyncio",
    "binascii",
    "bluetooth",
    "builtins",
    "cmath",
    "collections",
    "cryptolib",
    "deflate",
    "errno",
    "framebuf",
    "gc",
    "hashlib",
    "heapq",
    "io",
    "json",
    "machine",
    "math",
    "micropython",
    "neopixel",
    "network",
    "os",
    "platform",
    "random",
    "re",
    "select",
    "socket",
    "ssl",
    "struct",
    "sys",
    "time",
    "uctypes",
    "vfs",
    "onewire",
    "ds18x20",
    "dht",
]

#: Per port: what the stock firmware offers beyond the common modules (approximate - the
#: real list is the board's own ``help('modules')``). The keys are the port names of the board
#: ids (``esp32``, ``esp8266``, ``rp2``).
_EXTRA: Final = {
    "rp2": "rp2 _rp2 _onewire",
    # frozen modules of the stock builds (``ntptime`` ... ``inisetup`` ship in the ESP ports'
    # manifests; ``upysh`` / ``webrepl*`` are on both ESP ports in the usual builds but a
    # custom build may drop them - hints only, never errors)
    "esp32": (
        "esp esp32 espnow btree _onewire lwip ntptime webrepl webrepl_setup upysh "
        "flashbdev inisetup _boot"
    ),
    "esp8266": (
        "esp espnow btree _onewire upip ntptime webrepl webrepl_setup upysh "
        "flashbdev inisetup _boot port_diag"
    ),
}
_REMOVE: Final = {"esp8266": {"_thread", "bluetooth", "deflate", "cryptolib", "heapq"}}


def port_of(board_id: str) -> str:
    """``rp2`` / ``esp32`` / ``esp8266`` for a board id of :mod:`untitled3000.core.mpy_boards`
    (``rp2040w`` -> ``rp2``, ``esp32c6`` -> ``esp32``); "" when unknown."""
    low = board_id.lower()
    if low.startswith("rp2"):
        return "rp2"
    if low.startswith("esp8266"):
        return "esp8266"
    if low.startswith("esp32"):
        return "esp32"
    return ""


def builtin_modules(port: str) -> frozenset[str]:
    """The approximate module names of a port's stock firmware (the common ones for a port
    this module does not know)."""
    names = set(_COMMON) | set(_EXTRA.get(port, "").split())
    names -= _REMOVE.get(port, set())
    return frozenset(names)


class BoardModules(NamedTuple):
    """The module list of a board that was read: how to name it, the names, and its port
    (``rp2`` / ``esp32`` / ``esp8266``; "" when unknown) so a file for another port is not
    judged by it."""

    label: str
    names: frozenset[str]
    port: str = ""


@dataclass(frozen=True, slots=True)
class ImportRef:
    module: str  # absolute dotted name as written: "a.b"
    range: Span  # UTF-8 byte columns
    kind: str = "import"  # import | from | call (__import__)

    @property
    def top(self) -> str:
        return self.module.split(".", 1)[0]


@dataclass(frozen=True, slots=True)
class ImportScan:
    refs: tuple[ImportRef, ...] = ()
    stale: bool = False  # the text does not parse (or is over the cap): no refs


@dataclass(frozen=True, slots=True)
class ImportEnv:
    """What imports are checked against.

    ``modules``: the board's own list (``None``: use ``port``'s built-in list and mark the
    result approximate). ``local``: module names found under ``lib/``, the sync root and the
    project. ``label``: how the board is named in a message ("ESP32_GENERIC v1.29.0")."""

    modules: frozenset[str] | None = None
    local: frozenset[str] = frozenset()
    label: str = ""
    port: str = ""

    @property
    def approximate(self) -> bool:
        return self.modules is None


@dataclass(frozen=True, slots=True)
class ImportDiagnostic:
    ref: ImportRef
    name: str  # the missing top-level module
    approximate: bool
    message: str

    def to_diagnostic(self) -> Diagnostic:
        sev = DiagSeverity.HINT if self.approximate else DiagSeverity.WARNING
        return Diagnostic(
            self.ref.range,
            self.message,
            sev,
            source=SOURCE,
            code=CODE,
            raw={"module": self.ref.module, "top": self.name},
        )


# == collecting ===============================================================================
def _catches_import_error(node: ast.Try | ast.TryStar) -> bool:
    for h in node.handlers:
        t = h.type
        if t is None:
            return True
        elts = t.elts if isinstance(t, ast.Tuple) else [t]
        for e in elts:
            name = e.attr if isinstance(e, ast.Attribute) else getattr(e, "id", "")
            if name in _IMPORT_CATCHERS:
                return True
    return False


def _never_runs(test: ast.expr) -> bool:
    """``if TYPE_CHECKING:`` / ``if typing.TYPE_CHECKING:`` / ``if False:``."""
    if isinstance(test, ast.Constant):
        return not test.value
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _mentions_platform(test: ast.expr) -> bool:
    """The test reads ``sys.platform`` / ``sys.implementation`` (``if sys.platform == "rp2":``)."""
    for n in ast.walk(test):
        if (
            isinstance(n, ast.Attribute)
            and n.attr in ("platform", "implementation")
            and isinstance(n.value, ast.Name)
            and n.value.id == "sys"
        ):
            return True
    return False


def _span(node: ast.AST) -> Span:
    line = getattr(node, "lineno", 1) - 1
    col = getattr(node, "col_offset", 0)
    end_line = (getattr(node, "end_lineno", None) or line + 1) - 1
    end_col = getattr(node, "end_col_offset", None)
    return Span(Pos(line, col), Pos(end_line, col if end_col is None else end_col))


class _Collector(ast.NodeVisitor):
    def __init__(self) -> None:
        self.refs: list[ImportRef] = []

    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            self.refs.append(ImportRef(a.name, _span(a), "import"))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level or not node.module:  # relative: local by definition
            return
        self.refs.append(ImportRef(node.module, _span(node), "from"))

    def visit_Call(self, node: ast.Call) -> None:
        f = node.func
        if isinstance(f, ast.Name) and f.id == "__import__" and node.args:
            a = node.args[0]
            if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value:
                self.refs.append(ImportRef(a.value, _span(a), "call"))
        self.generic_visit(node)

    def _try(self, node: ast.Try | ast.TryStar) -> None:
        if not _catches_import_error(node):
            for stmt in node.body:
                self.visit(stmt)
        for h in node.handlers:
            for stmt in h.body:
                self.visit(stmt)
        for stmt in (*node.orelse, *node.finalbody):
            self.visit(stmt)

    def visit_Try(self, node: ast.Try) -> None:
        self._try(node)

    def visit_TryStar(self, node: ast.TryStar) -> None:
        self._try(node)

    def visit_If(self, node: ast.If) -> None:
        if _mentions_platform(node.test):  # cross-board code: every branch is for some board
            return
        if not _never_runs(node.test):
            for stmt in node.body:
                self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)


def collect_imports(text: str) -> ImportScan:
    """The checkable imports of ``text`` (see the module doc)."""
    if len(text) > MAX_CHARS:
        return ImportScan(stale=True)
    try:
        tree = ast.parse(text)
    except SyntaxError, ValueError, MemoryError, RecursionError:
        return ImportScan(stale=True)
    c = _Collector()
    try:
        c.visit(tree)
    except RecursionError:
        return ImportScan(stale=True)
    return ImportScan(tuple(c.refs))


# == resolving ================================================================================
def is_known(top: str, env: ImportEnv) -> bool:
    """``top`` (a top-level module name) is satisfied by the board, the project or an alias:
    the name itself, its ``u``-less form (``utime`` -> ``time``) or its ``u`` form
    (``requests`` -> ``urequests``) - the alias counts only when that base name is known."""
    modules = env.modules if env.modules is not None else builtin_modules(env.port)

    def have(name: str) -> bool:
        return name in ALWAYS_THERE or name in modules or name in env.local

    if have(top):
        return True
    if top.startswith("u") and len(top) > 1 and have(top[1:]):
        return True
    return have(f"u{top}")


def message_for(name: str, env: ImportEnv) -> str:
    if env.approximate:
        port = {"rp2": "RP2", "esp32": "ESP32", "esp8266": "ESP8266"}.get(env.port, "")
        where = f"the usual {port} firmware" if port else "the usual MicroPython firmware"
        return (
            f'Module "{name}" is not in {where} and not in lib/ or the project '
            "(approximate: no board has been read yet)"
        )
    board = f" ({env.label})" if env.label else ""
    return f'Module "{name}" is not in the board\'s firmware{board} and not in lib/ or the project'


def check_imports(scan: ImportScan | Iterable[ImportRef], env: ImportEnv) -> list[ImportDiagnostic]:
    """The imports of ``scan`` that nothing satisfies, in file order."""
    refs = scan.refs if isinstance(scan, ImportScan) else tuple(scan)
    out: list[ImportDiagnostic] = []
    for ref in refs:
        top = ref.top
        if not top or is_known(top, env):
            continue
        out.append(ImportDiagnostic(ref, top, env.approximate, message_for(top, env)))
    return out


def local_names(entries: Iterable[tuple[str, bool]]) -> frozenset[str]:
    """Module names from directory entries ``(name, is_dir)``: ``x.py`` / ``x.mpy`` -> ``x``,
    a folder ``pkg`` -> ``pkg`` (hidden folders and names that are not identifiers are
    skipped)."""
    names: set[str] = set()
    for name, is_dir in entries:
        if is_dir:
            stem = name
        elif name.endswith(".py"):
            stem = name[:-3]
        elif name.endswith(".mpy"):
            stem = name[:-4]
        else:
            continue
        if stem.isidentifier():
            names.add(stem)
    return frozenset(names)


__all__ = [
    "ALWAYS_THERE",
    "CODE",
    "SOURCE",
    "BoardModules",
    "ImportDiagnostic",
    "ImportEnv",
    "ImportRef",
    "ImportScan",
    "builtin_modules",
    "check_imports",
    "collect_imports",
    "is_known",
    "local_names",
    "message_for",
    "port_of",
]
