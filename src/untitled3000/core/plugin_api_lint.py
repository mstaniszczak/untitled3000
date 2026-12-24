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
import os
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

_SKIP_DIRS = frozenset(
    {"tests", "test", "venv", ".venv", "node_modules", "build", "dist", "site-packages"}
)
_CTX, _VIEW, _WINDOW = "ctx", "view", "window"
_KIND_OF_TYPE = {"PluginContext": _CTX, "View": _VIEW, "Window": _WINDOW}
_KIND_OF_OWNER = {"PluginContext": _CTX, "View": _VIEW, "Window": _WINDOW}
# what an expression of a kind gives when read through an attribute / a call of that name
_ATTR_KIND = {
    (_CTX, "window"): _WINDOW,
    (_VIEW, "window"): _WINDOW,
    (_WINDOW, "active_view"): _VIEW,
}
_CALL_KIND = {(_WINDOW, "active_view"): _VIEW, (_WINDOW, "new_file"): _VIEW}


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


type _Scope = dict[str, str | None]  # a name -> its kind (None: known to be something else)


class _Walker:
    """Walks a module in source order and follows where a context, a view and a window come
    from. A name has a kind only when its origin is proven: the module-level ``activate``
    parameter, an ``api.PluginContext`` / ``api.View`` / ``api.Window`` annotation, or an
    assignment from such a name (``ctx.window``, ``window.active_view``). A name assigned
    from anything else loses its kind. Two passes: the first learns what ``self.x`` holds."""

    def __init__(self, tree: ast.Module, ctx_attrs: frozenset[str] = frozenset()) -> None:
        self.tree = tree
        self.ctx_attrs = ctx_attrs  # attribute names that hold the context all over the plugin
        self.attr_kinds: dict[str, set[str | None]] = {}  # attr name -> kinds assigned to it
        self.api_modules: set[str] = set()
        self.api_names: dict[str, str] = {}  # local name -> name in untitled3000.api
        self.ctx_api = _public_names(api.PluginContext)
        self.keyword_rows = [d for d in DEPRECATIONS if d.kind == "keyword"]
        self.ctx_row = _row("plugin_context.internals")
        self.view_row, self.window_row = _row("view.editor"), _row("window.frame")
        self.self_attrs: dict[tuple[str, str], set[str | None]] = {}  # (class, attr) -> kinds
        self.hits: list[tuple[Deprecation, int, str]] = []
        self.report = False
        self.scopes: list[_Scope] = [{}]
        self.cls: str | None = None
        self.self_name: str | None = None
        self._imports()

    def run(self) -> list[tuple[Deprecation, int, str]]:
        for report in (False, True):
            self.report = report
            self.scopes, self.cls, self.self_name = [{}], None, None
            self.body(self.tree.body)
        return self.hits

    # -- imports and annotations ---------------------------------------------------------------
    def _imports(self) -> None:
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for al in node.names:
                    if al.name == "untitled3000.api":
                        self.api_modules.add(al.asname or "untitled3000")
                    elif al.name == "untitled3000" and not al.asname:
                        self.api_modules.add("untitled3000")
            elif isinstance(node, ast.ImportFrom) and not node.level:
                if node.module == "untitled3000":
                    for al in node.names:
                        if al.name == "api":
                            self.api_modules.add(al.asname or "api")
                elif node.module == "untitled3000.api":
                    for al in node.names:
                        self.api_names[al.asname or al.name] = al.name

    def _api_type(self, ann: ast.expr | None) -> str | None:
        """The api type an annotation names (``api.View``, ``View`` imported from the api)."""
        if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
            try:
                ann = ast.parse(ann.value, mode="eval").body
            except SyntaxError, ValueError:
                return None
        if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):  # View | None
            return self._api_type(ann.left) or self._api_type(ann.right)
        if isinstance(ann, ast.Name):
            return self.api_names.get(ann.id)
        if isinstance(ann, ast.Attribute):
            base = ann.value
            if isinstance(base, ast.Name) and base.id in self.api_modules:
                return ann.attr
            if (
                isinstance(base, ast.Attribute)
                and base.attr == "api"
                and isinstance(base.value, ast.Name)
                and base.value.id in self.api_modules
            ):
                return ann.attr
        return None

    def _kind_of_annotation(self, ann: ast.expr | None) -> str | None:
        return _KIND_OF_TYPE.get(self._api_type(ann) or "")

    # -- names ---------------------------------------------------------------------------------
    def lookup(self, name: str) -> str | None:
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        return None

    def kind(self, node: ast.expr | None) -> str | None:
        """The kind of an expression, or None when its origin is not proven."""
        if isinstance(node, ast.Name):
            return self.lookup(node.id)
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == self.self_name and self.cls:
                kinds = self.self_attrs.get((self.cls, node.attr), set())
                if len(kinds) == 1:
                    return next(iter(kinds))
            if node.attr in self.ctx_attrs:
                return _CTX
            return _ATTR_KIND.get((self.kind(node.value) or "", node.attr))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            return _CALL_KIND.get((self.kind(node.func.value) or "", node.func.attr))
        if isinstance(node, ast.IfExp):
            a, b = self.kind(node.body), self.kind(node.orelse)
            return a if a == b else None
        return None

    def bind(self, target: ast.expr, kind: str | None, *, neutral: bool = False) -> None:
        if isinstance(target, ast.Name):
            self.scopes[-1][target.id] = kind
        elif (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == self.self_name
            and self.cls
        ):
            if not self.report and not neutral:
                self.self_attrs.setdefault((self.cls, target.attr), set()).add(kind)
                self.attr_kinds.setdefault(target.attr, set()).add(kind)
        elif isinstance(target, ast.Tuple | ast.List | ast.Starred):
            for sub in target.elts if not isinstance(target, ast.Starred) else [target.value]:
                self.bind(sub, None)

    # -- statements ----------------------------------------------------------------------------
    def body(self, stmts: list[ast.stmt]) -> None:
        for st in stmts:
            self.stmt(st)

    def stmt(self, st: ast.stmt) -> None:
        if isinstance(st, ast.FunctionDef | ast.AsyncFunctionDef):
            for d in st.decorator_list:
                self.expr(d)
            self.function(st)
        elif isinstance(st, ast.ClassDef):
            for e in [*st.decorator_list, *st.bases, *[k.value for k in st.keywords]]:
                self.expr(e)
            saved = self.cls, self.self_name
            self.cls, self.self_name = st.name, None
            self.scopes.append({})
            self.body(st.body)
            self.scopes.pop()
            self.cls, self.self_name = saved
        elif isinstance(st, ast.Assign):
            self.expr(st.value)
            kind = self.kind(st.value)
            for t in st.targets:
                self.expr(t)
                # ``self.ctx = other.ctx`` copies whatever ``ctx`` holds: it says nothing new
                copy = (
                    isinstance(t, ast.Attribute)
                    and isinstance(st.value, ast.Attribute)
                    and t.attr == st.value.attr
                )
                self.bind(t, kind, neutral=copy and kind is None)
        elif isinstance(st, ast.AnnAssign):
            if st.value is not None:
                self.expr(st.value)
            self.expr(st.target)
            self.bind(st.target, self._kind_of_annotation(st.annotation) or self.kind(st.value))
        elif isinstance(st, ast.AugAssign):
            self.expr(st.value)
            self.expr(st.target)
            self.bind(st.target, None)
        elif isinstance(st, ast.For | ast.AsyncFor):
            self.expr(st.iter)
            self.bind(st.target, None)
            self.body(st.body)
            self.body(st.orelse)
        elif isinstance(st, ast.With | ast.AsyncWith):
            for item in st.items:
                self.expr(item.context_expr)
                if item.optional_vars is not None:
                    self.bind(item.optional_vars, None)
            self.body(st.body)
        elif isinstance(st, ast.Try | ast.TryStar):
            self.body(st.body)
            for h in st.handlers:
                if h.type is not None:
                    self.expr(h.type)
                if h.name:
                    self.scopes[-1][h.name] = None
                self.body(h.body)
            self.body(st.orelse)
            self.body(st.finalbody)
        elif isinstance(st, ast.Import | ast.ImportFrom):
            for al in st.names:
                self.scopes[-1][(al.asname or al.name).split(".")[0]] = None
        else:
            for child in ast.iter_child_nodes(st):
                if isinstance(child, ast.expr):
                    self.expr(child)
                elif isinstance(child, ast.stmt):
                    self.stmt(child)
                elif isinstance(child, ast.match_case):
                    self.body(child.body)

    def function(self, fn: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda) -> None:
        a = fn.args
        for default in [*a.defaults, *[d for d in a.kw_defaults if d is not None]]:
            self.expr(default)
        params = [*a.posonlyargs, *a.args, *a.kwonlyargs]
        scope: _Scope = {}
        method = self.cls is not None and len(self.scopes) >= 1 and self._in_class_body()
        module_activate = (
            isinstance(fn, ast.FunctionDef)
            and fn.name == "activate"
            and len(self.scopes) == 1
            and self.cls is None
        )
        for i, p in enumerate(params):
            scope[p.arg] = self._kind_of_annotation(p.annotation) or (
                _CTX if module_activate and i == 0 else None
            )
        for p in (a.vararg, a.kwarg):
            if p is not None:
                scope[p.arg] = None
        saved = self.cls, self.self_name
        if method and params:
            self.self_name = params[0].arg
        self.scopes.append(scope)
        if isinstance(fn, ast.Lambda):
            self.expr(fn.body)
        else:
            self.body(fn.body)
        self.scopes.pop()
        self.cls, self.self_name = saved

    def _in_class_body(self) -> bool:
        return self.self_name is None  # directly in a class body (a method)

    # -- expressions ---------------------------------------------------------------------------
    def expr(self, node: ast.expr | None) -> None:
        if node is None:
            return
        if isinstance(node, ast.Lambda):
            self.function(node)
            return
        if isinstance(node, ast.NamedExpr):
            self.expr(node.value)
            self.bind(node.target, self.kind(node.value))
            return
        if isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp):
            self.scopes.append({})
            for g in node.generators:
                self.expr(g.iter)
                self.bind(g.target, None)
                for cond in g.ifs:
                    self.expr(cond)
            for e in (node.key, node.value) if isinstance(node, ast.DictComp) else (node.elt,):
                self.expr(e)
            self.scopes.pop()
            return
        if self.report:
            self.check(node)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self.expr(child)
            elif isinstance(child, ast.keyword):
                self.expr(child.value)

    def check(self, node: ast.expr) -> None:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            for dep in self.keyword_rows:
                if (
                    node.func.attr == dep.name
                    and any(k.arg == dep.keyword for k in node.keywords)
                    and self.kind(node.func.value) == _KIND_OF_OWNER.get(dep.owner)
                ):
                    self.hits.append((dep, node.lineno, ""))
        elif isinstance(node, ast.Attribute):
            owner, attr = self.kind(node.value), node.attr
            if owner == _CTX and not (attr in self.ctx_api or attr.startswith("__")):
                self.hits.append((self.ctx_row, node.lineno, attr))
            elif owner == _VIEW and attr == self.view_row.name:
                self.hits.append((self.view_row, node.lineno, attr))
            elif owner == _WINDOW and attr == self.window_row.name:
                self.hits.append((self.window_row, node.lineno, attr))


def _analyze(trees: dict[str, ast.Module]) -> list[LintHit]:
    """Walk the parsed files of one plugin. ``self.ctx = ctx`` in one class makes ``other.ctx``
    a context in the others (``self.ctx = c64.ctx``), as long as every assignment to an
    attribute of that name in the plugin is a context: learned in a few rounds."""
    ctx_attrs: frozenset[str] = frozenset()
    found: list[tuple[str, list[tuple[Deprecation, int, str]]]] = []
    for _ in range(4):
        kinds: dict[str, set[str | None]] = {}
        walkers = [(f, _Walker(t, ctx_attrs)) for f, t in trees.items()]
        found = [(f, w.run()) for f, w in walkers]
        for _, w in walkers:
            for name, ks in w.attr_kinds.items():
                kinds.setdefault(name, set()).update(ks)
        learned = frozenset(n for n, ks in kinds.items() if ks == {_CTX})
        if learned == ctx_attrs:
            break
        ctx_attrs = learned
    out = [LintHit(dep, f, line, d) for f, hits in found for dep, line, d in hits]
    out.sort(key=lambda h: (h.file, h.line, h.dep.id, h.detail))
    return out


def scan_source(source: str, file: str = "<source>") -> list[LintHit]:
    """The retired spellings in ``source`` (empty for a file that does not parse)."""
    return _analyze_sources({file: source})


def _analyze_sources(sources: dict[str, str]) -> list[LintHit]:
    trees: dict[str, ast.Module] = {}
    for file, text in sources.items():
        try:
            trees[file] = ast.parse(text, filename=file)
        except SyntaxError, ValueError, RecursionError:
            continue
    try:
        return _analyze(trees)
    except RecursionError:
        return []


def scan_plugin(plugin_dir: Path, skip: Iterable[str] = ()) -> list[LintHit]:
    """The retired spellings in the ``*.py`` files of a plugin folder (blocking file I/O).
    ``skip``: top-level packages / modules that never run in the editor (``backends``).
    Dot folders, ``tests``, environments, ``node_modules`` and build output are not read."""
    skipped = frozenset(skip)
    sources: dict[str, str] = {}
    files = 0
    for root, dirs, names in os.walk(plugin_dir):
        at_top = Path(root) == plugin_dir
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".")
            and d != "__pycache__"
            and d not in _SKIP_DIRS
            and not (at_top and d in skipped)
        )
        for name in sorted(names):
            if not name.endswith(".py") or (at_top and Path(name).stem in skipped):
                continue
            f = Path(root) / name
            files += 1
            if files > MAX_FILES:
                return _analyze_sources(sources)[:MAX_HITS]
            try:
                if f.stat().st_size > MAX_FILE_BYTES:
                    continue
                text = f.read_text(encoding="utf-8-sig")
            except OSError, UnicodeDecodeError:
                continue
            sources[f.relative_to(plugin_dir).as_posix()] = text
    return _analyze_sources(sources)[:MAX_HITS]


def _backend_packages(folder: Path) -> list[str]:
    from untitled3000.core.plugin_manifest import load_manifest

    try:
        return [b.package for b in load_manifest(folder).backends]
    except Exception:
        return []  # no readable manifest: scan everything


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
        for hit in scan_plugin(folder, _backend_packages(folder)):
            print(f"{folder.name}/{hit}")
            found += 1
    print(f"{found} retired name(s) {HEURISTIC_NOTE}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
