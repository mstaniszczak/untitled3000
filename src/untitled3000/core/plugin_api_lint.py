"""A static, heuristic check of a plugin's source for retired Plugin API names (API 1.11.0).

The runtime (``api/_deprecation.py``) only warns about code that runs. This reads the source
instead (:mod:`ast`; nothing is imported or run) and finds, in code that may never run:

* **keyword** rows of the table: ``<anything>.open_file(..., then=...)``,
  ``<anything>.on_will_save(..., languages=...)``;
* **attribute** rows: a name that is not part of ``api.PluginContext`` on a name bound to the
  plugin context (``ctx``, a parameter annotated ``PluginContext``, the parameter
  of ``activate``, and plain aliases of those), ``.editor`` on names that look like views
  (``view``, ``*_view``, parameters annotated ``View``) and ``.frame`` on names that look like
  windows (``window``, ``*_window``, ``ctx.window``, parameters annotated ``Window``).

**Heuristic**: it follows names, not values. A use through an alias it cannot see
(``c = make(); c.host``, ``getattr(ctx, "host")``, a ``**kwargs`` call) is missed, and a name
that merely looks like a view is trusted. The names come from the table
(:data:`untitled3000.api._deprecation.DEPRECATIONS`); there is no second list. Bounded like
:mod:`untitled3000.core.plugin_imports`: file count, file size, hits; a file that does not
parse is skipped. Pure logic, no ``wx``.

Command line (for a plugin repository's own tests)::

    python -m untitled3000.core.plugin_api_lint <plugin folder> [...]

exits 1 when something was found.
"""

from __future__ import annotations

import ast
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from untitled3000 import api
from untitled3000.api._deprecation import DEPRECATIONS, Deprecation, format_message

HEURISTIC_NOTE = "found by reading the code (heuristic: it may miss aliased uses)"
MAX_FILES = 400
MAX_FILE_BYTES = 1_000_000
MAX_HITS = 200

_CTX_NAMES = frozenset({"ctx", "plugin_ctx"})
_VIEW_NAME = re.compile(r"(?:^|_)view$")
_WINDOW_NAME = re.compile(r"(?:^|_)(?:window|win)$")


@dataclass(frozen=True, slots=True)
class LintHit:
    """One retired spelling found in the source. ``file`` is relative to the plugin folder
    (POSIX separators), ``line`` is 1-based, ``detail`` the name used (an attribute row)."""

    dep: Deprecation
    file: str
    line: int
    detail: str = ""

    @property
    def label(self) -> str:
        if self.dep.kind == "attribute" and self.detail:
            return f"{self.dep.owner}.{self.detail}"
        return self.dep.label

    def __str__(self) -> str:
        return f"{self.file}:{self.line}: " + format_message(
            self.dep, f"{self.file}:{self.line}", self.label
        )


def _public_names(cls: type) -> frozenset[str]:
    names = {n for n in dir(cls) if not n.startswith("_")}
    for klass in cls.__mro__:
        if klass is not object:
            names.update(n for n in getattr(klass, "__annotations__", {}) if not n.startswith("_"))
    return frozenset(names)


def _row(dep_id: str) -> Deprecation:
    return next(d for d in DEPRECATIONS if d.id == dep_id)


def _annotation_mentions(node: ast.expr | None, type_name: str) -> bool:
    if node is None:
        return False
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return re.search(rf"\b{type_name}\b", node.value) is not None
    return any(
        (isinstance(n, ast.Name) and n.id == type_name)
        or (isinstance(n, ast.Attribute) and n.attr == type_name)
        for n in ast.walk(node)
    )


def _tail(node: ast.expr) -> str | None:
    """The last name of ``x`` / ``self.x`` / ``a.b.x`` (what the code calls the object)."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


class _Names:
    """The names a file binds to a context, a view and a window (file-wide, by name)."""

    def __init__(self, tree: ast.AST) -> None:
        self.ctx: set[str] = set(_CTX_NAMES)
        self.view: set[str] = set()
        self.window: set[str] = {"window"}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
                self._params(node)
        for _ in range(2):  # aliases of aliases (two steps are plenty for a heuristic)
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign | ast.AnnAssign):
                    self._assign(node)

    def _params(self, fn: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        args = fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs
        for i, a in enumerate(args):
            note = a.annotation
            if _annotation_mentions(note, "PluginContext") or (
                isinstance(fn, ast.FunctionDef) and fn.name == "activate" and i == 0
            ):
                self.ctx.add(a.arg)
            if _annotation_mentions(note, "View") or _annotation_mentions(note, "EditorView"):
                self.view.add(a.arg)
            if _annotation_mentions(note, "Window"):
                self.window.add(a.arg)

    def _assign(self, node: ast.Assign | ast.AnnAssign) -> None:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        names = {t for target in targets if (t := _tail(target)) is not None}
        if isinstance(node, ast.AnnAssign):
            for text, bucket in (
                ("PluginContext", self.ctx),
                ("View", self.view),
                ("Window", self.window),
            ):
                if _annotation_mentions(node.annotation, text):
                    bucket.update(names)
        value = node.value
        if value is None:
            return
        if isinstance(value, ast.Call):  # x = something.active_view()
            value = value.func
        src = _tail(value)
        if src is None:
            return
        if src in self.ctx and isinstance(node.value, ast.Name | ast.Attribute):
            self.ctx.update(names)
        if src in self.window and isinstance(node.value, ast.Name | ast.Attribute):
            self.window.update(names)
        if src == "active_view":
            self.view.update(names)

    def is_view(self, name: str | None) -> bool:
        return name is not None and (name in self.view or _VIEW_NAME.search(name) is not None)

    def is_window(self, name: str | None) -> bool:
        return name is not None and (name in self.window or _WINDOW_NAME.search(name) is not None)


def scan_source(source: str, file: str = "<source>") -> list[LintHit]:
    """The retired spellings in ``source`` (empty for a file that does not parse)."""
    try:
        tree = ast.parse(source, filename=file)
    except SyntaxError, ValueError, RecursionError:
        return []
    names = _Names(tree)
    ctx_api = _public_names(api.PluginContext)
    ctx_row = _row("plugin_context.internals")
    view_row, window_row = _row("view.editor"), _row("window.frame")
    keyword_rows = [d for d in DEPRECATIONS if d.kind == "keyword"]
    out: list[LintHit] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            for dep in keyword_rows:
                if node.func.attr == dep.name and any(k.arg == dep.keyword for k in node.keywords):
                    out.append(LintHit(dep, file, node.lineno))
        elif isinstance(node, ast.Attribute):
            owner = _tail(node.value)
            attr = node.attr
            if owner in names.ctx and not (attr in ctx_api or attr.startswith("__")):
                out.append(LintHit(ctx_row, file, node.lineno, attr))
            elif attr == view_row.name and names.is_view(owner):
                out.append(LintHit(view_row, file, node.lineno, attr))
            elif attr == window_row.name and names.is_window(owner):
                out.append(LintHit(window_row, file, node.lineno, attr))
    out.sort(key=lambda h: (h.line, h.dep.id, h.detail))
    return out


def scan_plugin(plugin_dir: Path, skip: Iterable[str] = ()) -> list[LintHit]:
    """The retired spellings in every ``*.py`` of a plugin folder (blocking file I/O).
    ``skip``: top-level packages / modules that never run in the editor (``backends``)."""
    skipped = frozenset(skip)
    out: list[LintHit] = []
    files = 0
    for f in sorted(plugin_dir.rglob("*.py")):
        rel = f.relative_to(plugin_dir).parts
        if any(part.startswith(".") or part == "__pycache__" for part in rel):
            continue
        top = rel[0] if len(rel) > 1 else f.stem
        if top in skipped:
            continue
        files += 1
        if files > MAX_FILES or len(out) >= MAX_HITS:
            break
        try:
            if f.stat().st_size > MAX_FILE_BYTES:
                continue
            text = f.read_text(encoding="utf-8")
        except OSError, UnicodeDecodeError:
            continue
        out.extend(scan_source(text, "/".join(rel)))
    return out[:MAX_HITS]


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or any(a in ("-h", "--help") for a in args):
        print("usage: python -m untitled3000.core.plugin_api_lint <plugin folder> [...]")
        return 2
    found = 0
    for arg in args:
        folder = Path(arg)
        if not folder.is_dir():
            print(f"{arg}: not a folder", file=sys.stderr)
            return 2
        for hit in scan_plugin(folder):
            print(f"{folder.name}/{hit}")
            found += 1
    print(f"{found} retired name(s) {HEURISTIC_NOTE}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
