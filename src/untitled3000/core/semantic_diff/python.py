"""The Python analyzer of the semantic diff: equal syntax trees, not similar ones.

Both sides are parsed with :func:`ast.parse`. Each side is cut into **units**: the module and
every ``def`` / ``async def`` / ``class`` at any depth, named by their path of
``(kind, name, occurrence)`` (``occurrence`` tells apart two definitions of one name in one
scope — a property's getter and setter). A unit's code is

* its **header** (a definition's decorators, name, arguments, bases, return annotation …),
* its **elements**: the statements of its body in order, each in a normalised form —
  positions dropped, a nested definition replaced by a placeholder (it is a unit of its
  own), a run of consecutive imports compared as a sorted set when the order cannot matter
  (no name bound twice from different places, no ``*``), a docstring dropped only when
  docstrings are cosmetic. Constants keep their type (``1`` is not ``True`` nor ``1.0``).

Comments, blank lines and the layout of the code are not in the tree.

**Cosmetic.** A hunk spans a range of lines on each side (from its first to its last
changed line). On each side every line of that span *touches* its innermost unit (the
header or the elements on that line) and, in every enclosing unit, the element that holds
it. The hunk is cosmetic when every touched unit has a counterpart of the same path on the
other side and, per unit, the touched headers are equal and the runs of touched elements
(first to last) are equal, element by element — so the code the hunk replaces equals the
code it puts in. A pure insertion / deletion touches, on its empty side, the elements that
span the insertion point. Never cosmetic: an added or deleted file, a changed shebang or
encoding line, a directive comment added, removed or changed (``# type:``, ``# noqa``,
``# pragma``, ``# pylint:``, ``# fmt:``, ``# isort:``, ``# mypy:``, ``# pyright:``,
``# ruff:``), and — unless ``Options.comments`` — any changed comment.

**Rename.** For a hunk that is not cosmetic, the identifiers that only its removed lines or
only its added lines contain give candidate pairs ``X → Y``. A candidate holds for a hunk
when, with ``X`` replaced by ``Y`` on the old side, every definition the hunk changes is
equal as a whole (nested definitions included), ``Y`` was not used in it before (no
capture), and the touched module-level code is equal — when that code uses ``X`` (a global
name), with no ``X`` left anywhere in the new file and no ``Y`` anywhere in the old one.

**Moved.** A definition that a hunk removes whole (every line of it) and that a hunk adds
whole elsewhere — or that another file of the diff adds / removes — with an equal
normalised tree (placeholders expanded, its name included). A hunk is labelled *moved*
when everything else it changes is blank lines and comments. The move *kept its context*
(``Move.context_kept``) only when the parent scope is the same, the definition is a
statement of that scope on both sides, and no statement it moved across binds or reads
its name at that level (a same-name redefinition, ``x = f()`` above its new place);
moves across files never do.

A side that does not parse (a syntax error, Python 2, a template), a side over
:data:`MAX_AST_CHARS`, an unknown side and hunks that do not match the texts (a hunks-only
document) fall back to :mod:`.whitespace` with the indentation kept.
"""

from __future__ import annotations

import ast
import builtins
import io
import keyword
import re
import tokenize
import warnings
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import cast

from untitled3000.core.lines import split_lines
from untitled3000.core.review.annotations import DiffFacts, FileTexts, HunkFacts
from untitled3000.core.semantic_diff.model import (
    COSMETIC,
    IMPORTS,
    MOVED,
    RENAME,
    CancelCheck,
    Move,
    Options,
    Verdict,
    check,
)
from untitled3000.core.semantic_diff.whitespace import file_added_or_deleted, whitespace_verdicts

#: a side longer than this (characters) is not parsed: the whitespace rule runs instead.
#: ``ast.parse`` holds the GIL for its whole run (the GUI thread waits): about 0.15 ms per
#: 1000 characters of typical code, so this keeps one side at roughly 20 ms
MAX_AST_CHARS = 120_000
#: other files of the diff parsed for moved definitions (the first ones), and their size
MAX_OTHER_FILES = 50
MAX_OTHER_CHARS = 4_000_000
#: rename candidates tried per file
MAX_CANDIDATES = 8

# the parser's warnings about the analysed code (invalid escapes …) are not the editor's
PARSE_NAME = "<semantic-diff>"
warnings.filterwarnings("ignore", category=SyntaxWarning, module=re.escape(PARSE_NAME) + r"\Z")
warnings.filterwarnings("ignore", category=DeprecationWarning, module=re.escape(PARSE_NAME) + r"\Z")

_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_SCOPES = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_IMPORTS = (ast.Import, ast.ImportFrom)
_WORD = re.compile(r"[^\W\d]\w*")
#: builtin names: replacing one (int → str, len → max) is never a rename
_BUILTINS = frozenset(dir(builtins))
_COOKIE = re.compile(r"^[ \t\f]*#.*?coding[:=]")
# a comment that tools read (type checkers, linters, formatters, coverage): never cosmetic
_DIRECTIVE = re.compile(
    r"(?:^|[#\s;,(])(?:type:|noqa\b|pragma\b|pylint:|fmt:|isort:|mypy:|pyright:|ruff:)",
    re.IGNORECASE,
)

# identifier fields of the tree: "one" name, "many" names, a "dotted" name
_IDENT: dict[tuple[str, str], str] = {
    ("FunctionDef", "name"): "one",
    ("AsyncFunctionDef", "name"): "one",
    ("ClassDef", "name"): "one",
    ("Name", "id"): "one",
    ("Attribute", "attr"): "one",
    ("arg", "arg"): "one",
    ("keyword", "arg"): "one",
    ("alias", "name"): "dotted",
    ("alias", "asname"): "one",
    ("ImportFrom", "module"): "dotted",
    ("Global", "names"): "many",
    ("Nonlocal", "names"): "many",
    ("ExceptHandler", "name"): "one",
    ("MatchAs", "name"): "one",
    ("MatchStar", "name"): "one",
    ("MatchMapping", "rest"): "one",
    ("MatchClass", "kwd_attrs"): "many",
    ("TypeVar", "name"): "one",
    ("ParamSpec", "name"): "one",
    ("TypeVarTuple", "name"): "one",
}

type Rename = tuple[str, str] | None
type Tokens = tuple[object, ...]
type Qual = tuple[tuple[str, str, int], ...]


class _Subst:
    """Identifier substitution ``X → Y`` (None: none)."""

    __slots__ = ("dst", "src")

    def __init__(self, rename: Rename) -> None:
        self.src, self.dst = rename if rename is not None else ("", "")

    def one(self, name: str) -> str:
        return self.dst if self.src and name == self.src else name

    def dotted(self, name: str) -> str:
        if not self.src or self.src not in name:
            return name
        return ".".join(self.one(p) for p in name.split("."))


def _is_docstring(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _body(owner: ast.AST, stmts: list[ast.stmt], options: Options) -> list[ast.stmt]:
    """``owner``'s body without its docstring when docstrings are cosmetic."""
    if options.docstrings and isinstance(owner, _SCOPES) and stmts and _is_docstring(stmts[0]):
        return stmts[1:]
    return stmts


def _from_key(st: ast.ImportFrom, sub: _Subst) -> Tokens:
    """One ``from m import a, b``: the names as a sorted set (the module is imported once,
    then the names are bound) unless one name is bound twice or there is a ``*``."""
    module = sub.dotted(st.module) if st.module else None
    names = [(sub.one(a.name), sub.one(a.asname) if a.asname else None) for a in st.names]
    bound = [asname or name for name, asname in names]
    if "*" in bound or len(set(bound)) != len(bound):
        return ("from", st.level, module, "in-order", tuple(names))
    return ("from", st.level, module, "set", tuple(sorted(names, key=repr)))


def _import_key(run: Sequence[ast.stmt], sub: _Subst, as_set: bool = False) -> Tokens:
    """One import statement (``as_set`` False: ``import a, b`` keeps its order — modules run
    in that order —, ``from m import ...`` its names as a set, :func:`_from_key`), or a run
    of consecutive imports (``as_set``: a sorted set when their order cannot change which
    object a name is bound to, else in order — the *imports reordered* check)."""
    if not as_set:
        (st,) = run
        if isinstance(st, ast.ImportFrom):
            return _from_key(st, sub)
        assert isinstance(st, ast.Import)
        return (
            "import",
            tuple((sub.dotted(a.name), sub.one(a.asname) if a.asname else None) for a in st.names),
        )
    entries: list[tuple[object, ...]] = []
    sources: dict[str, set[tuple[object, ...]]] = {}
    ordered = False
    for st in run:
        if isinstance(st, ast.Import):
            for a in st.names:
                name = sub.dotted(a.name)
                asname = sub.one(a.asname) if a.asname else None
                entries.append(("import", name, asname))
                top = name.split(".")[0]
                bound, src = (asname, ("module", name)) if asname else (top, ("module", top))
                sources.setdefault(bound, set()).add(src)
        elif isinstance(st, ast.ImportFrom):
            module = sub.dotted(st.module) if st.module else None
            for a in st.names:
                if a.name == "*":
                    ordered = True
                name = sub.one(a.name)
                asname = sub.one(a.asname) if a.asname else None
                entries.append(("from", st.level, module, name, asname))
                sources.setdefault(asname or name, set()).add(("from", st.level, module, name))
    if ordered or any(len(s) > 1 for s in sources.values()):
        return ("imports-in-order", tuple(entries))
    return ("imports", tuple(sorted(set(entries), key=repr)))


def _is_future(st: ast.stmt) -> bool:
    return isinstance(st, ast.ImportFrom) and st.module == "__future__" and st.level == 0


def _groups(owner: ast.AST, stmts: list[ast.stmt], options: Options) -> list[list[ast.stmt]]:
    """``owner``'s statements (docstring rule applied), each a group of its own — with
    ``options.import_runs`` a run of consecutive imports (``__future__`` ones apart) is one
    group."""
    out: list[list[ast.stmt]] = []
    for st in _body(owner, stmts, options):
        if (
            options.import_runs
            and isinstance(st, _IMPORTS)
            and not _is_future(st)
            and out
            and isinstance(out[-1][-1], _IMPORTS)
            and not _is_future(out[-1][-1])
        ):
            out[-1].append(st)
        else:
            out.append([st])
    return out


def _def_kind(node: ast.AST) -> str:
    return "class" if isinstance(node, ast.ClassDef) else "def"


def _placeholder(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, sub: _Subst
) -> Tokens:
    return ("unit", _def_kind(node), sub.one(node.name))


def flatten(
    root: ast.AST,
    options: Options,
    *,
    rename: Rename = None,
    placeholders: bool = True,
    header: bool = False,
) -> Tokens:
    """The normalised form of ``root`` as a flat tuple of tokens (equal tuples ⇔ equal
    trees under the module's rules). ``placeholders``: nested definitions become
    placeholders; ``header``: ``root``'s body is left out. Iterative (no recursion limit)."""
    sub = _Subst(rename)
    out: list[object] = []
    stack: list[object] = [root]
    while stack:
        item = stack.pop()
        if type(item) is tuple:
            out.append(item)
            continue
        if isinstance(item, list):
            group: list[ast.stmt] = item  # pyright: ignore[reportUnknownVariableType]
            out.append(_import_key(group, sub, options.import_runs))
            continue
        if not isinstance(item, ast.AST):
            out.append(("value", item))
            continue
        node = item
        name = type(node).__name__
        if placeholders and node is not root and isinstance(node, _DEFS):
            out.append(_placeholder(node, sub))
            continue
        out.append(name)
        todo: list[object] = []
        for f in node._fields:
            if header and node is root and f == "body":
                continue
            v = getattr(node, f, None)
            ident = _IDENT.get((name, f))
            if ident is not None:
                if isinstance(v, list):
                    names: list[str] = v  # pyright: ignore[reportUnknownVariableType]
                    todo.append(("names", tuple(sub.one(x) for x in names)))
                elif isinstance(v, str):
                    todo.append(("id", sub.dotted(v) if ident == "dotted" else sub.one(v)))
                else:
                    todo.append(("id", v))
            elif isinstance(v, list):
                values: list[object] = v  # pyright: ignore[reportUnknownVariableType]
                if values and isinstance(values[0], ast.stmt):
                    groups = _groups(node, values, options)  # pyright: ignore[reportArgumentType]
                    todo.append(("[", len(groups)))
                    todo.extend(g if isinstance(g[0], _IMPORTS) else g[0] for g in groups)
                else:
                    todo.append(("[", len(values)))
                    todo.extend(x if isinstance(x, ast.AST) else ("value", x) for x in values)
            elif isinstance(v, ast.AST):
                todo.append(v)
            elif name == "Constant" and f == "value":
                todo.append(("const", type(v).__name__, v))
            else:
                todo.append(("value", v))
        stack.extend(reversed(todo))
    return tuple(out)


def identifiers(tokens: Iterable[object]) -> set[str]:
    """Every identifier in ``tokens`` (names, attributes, arguments, imports, placeholders)."""
    out: set[str] = set()
    for t in tokens:
        if not isinstance(t, tuple) or not t:
            continue
        tag = t[0]
        if tag == "id" and isinstance(t[1], str):
            out.update(t[1].split("."))
        elif tag == "names":
            out.update(t[1])
        elif tag == "unit":
            out.add(t[2])
        elif tag in ("imports", "imports-in-order"):
            for e in t[1]:
                for x in e[1:]:
                    if isinstance(x, str):
                        out.update(x.split("."))
    return out


# -- one side ----------------------------------------------------------------------------------
@dataclass(eq=False, slots=True)
class _Element:
    first: int
    last: int
    stmts: list[ast.stmt]


@dataclass(eq=False, slots=True)
class _Unit:
    node: ast.AST
    parent: int  # -1: the module
    depth: int
    qual: Qual = ()
    start: int = 1
    end: int = 1
    header: tuple[int, int] | None = None
    children: list[int] = field(default_factory=list)
    elements: list[_Element] | None = None
    at_line: dict[int, list[int]] | None = None


def _start(node: ast.AST) -> int:
    first: int = getattr(node, "lineno", 1)
    for d in getattr(node, "decorator_list", ()):
        first = min(first, d.lineno)
    return first


def _parse(text: str) -> ast.Module:
    return ast.parse(text, filename=PARSE_NAME)


def normalise_newlines(text: str) -> str:
    """``text`` with CR LF and CR as LF and no BOM (the lines the diff numbers)."""
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n")


class Side:
    """One parsed side: its units, which unit each line belongs to, element forms."""

    def __init__(self, text: str, options: Options, tree: ast.Module | None = None) -> None:
        self.text = normalise_newlines(text)
        self.options = options
        self.tree = tree if tree is not None else _parse(self.text)
        self.lines = self.text.count("\n") + (0 if self.text.endswith("\n") or not self.text else 1)
        self.units: list[_Unit] = [_Unit(self.tree, -1, 0, (), 1, max(self.lines, 1))]
        self._collect()
        self.by_qual: dict[Qual, int] = {u.qual: i for i, u in enumerate(self.units)}
        self.innermost = [0] * (self.lines + 2)
        for i in sorted(range(1, len(self.units)), key=lambda k: self.units[k].depth):
            u = self.units[i]
            for line in range(max(u.start, 1), min(u.end, self.lines) + 1):
                self.innermost[line] = i
        self._forms: dict[tuple[int, int, Rename], Tokens] = {}
        self._headers: dict[tuple[int, Rename], Tokens] = {}
        self._comments: dict[int, list[str]] | None = None
        self._ids: set[str] | None = None

    # -- structure -----------------------------------------------------------------------------
    def _collect(self) -> None:
        stack: list[tuple[ast.AST, int]] = [(self.tree, 0)]
        while stack:
            node, owner = stack.pop()
            for child in ast.iter_child_nodes(node):
                if isinstance(child, _DEFS):
                    u = _Unit(child, owner, self.units[owner].depth + 1)
                    u.start, u.end = _start(child), child.end_lineno or child.lineno
                    body = child.body
                    head_end = max(child.lineno, body[0].lineno - 1) if body else child.lineno
                    u.header = (u.start, head_end)
                    self.units.append(u)
                    self.units[owner].children.append(len(self.units) - 1)
                    stack.append((child, len(self.units) - 1))
                else:
                    stack.append((child, owner))
        # paths in source order: (kind, name, occurrence of that kind + name in the scope)
        order = [0]
        while order:
            i = order.pop()
            u = self.units[i]
            u.children.sort(key=lambda k: (self.units[k].start, self.units[k].node.col_offset))  # pyright: ignore[reportAttributeAccessIssue]
            seen: dict[tuple[str, str], int] = {}
            for k in u.children:
                c = self.units[k]
                node = c.node
                assert isinstance(node, _DEFS)
                key = (_def_kind(node), node.name)
                n = seen.get(key, 0)
                seen[key] = n + 1
                c.qual = (*u.qual, (key[0], key[1], n))
                order.append(k)

    def elements(self, u: int) -> list[_Element]:
        unit = self.units[u]
        if unit.elements is None:
            node = unit.node
            body: list[ast.stmt] = getattr(node, "body", [])
            els: list[_Element] = []
            for g in _groups(node, body, self.options):
                last = g[-1]
                els.append(_Element(_start(g[0]), last.end_lineno or last.lineno, g))
            at: dict[int, list[int]] = {}
            for k, e in enumerate(els):
                for line in range(e.first, e.last + 1):
                    at.setdefault(line, []).append(k)
            unit.elements, unit.at_line = els, at
        return unit.elements

    def at_line(self, u: int, line: int) -> list[int]:
        self.elements(u)
        at = self.units[u].at_line
        assert at is not None
        return at.get(line, [])

    def chain(self, line: int) -> list[int]:
        """The units holding ``line``, innermost first (the module last)."""
        out: list[int] = []
        u = self.innermost[line] if 0 <= line < len(self.innermost) else 0
        while u >= 0:
            out.append(u)
            u = self.units[u].parent
        return out

    # -- forms ---------------------------------------------------------------------------------
    def form(self, u: int, k: int, rename: Rename = None) -> Tokens:
        key = (u, k, rename)
        got = self._forms.get(key)
        if got is None:
            stmts = self.elements(u)[k].stmts
            first = stmts[0]
            if isinstance(first, _IMPORTS):
                got = (_import_key(stmts, _Subst(rename), self.options.import_runs),)
            elif isinstance(first, _DEFS):
                got = (_placeholder(first, _Subst(rename)),)
            else:
                got = flatten(first, self.options, rename=rename)
            self._forms[key] = got
        return got

    def header(self, u: int, rename: Rename = None) -> Tokens:
        key = (u, rename)
        got = self._headers.get(key)
        if got is None:
            node = self.units[u].node
            got = (
                ()
                if isinstance(node, ast.Module)
                else flatten(node, self.options, rename=rename, header=True)
            )
            self._headers[key] = got
        return got

    def run(self, u: int, ks: set[int], rename: Rename = None) -> tuple[Tokens, ...]:
        if not ks:
            return ()
        return tuple(self.form(u, k, rename) for k in range(min(ks), max(ks) + 1))

    def full(self, u: int, rename: Rename = None) -> Tokens:
        """The whole unit, nested definitions included (moves, renames)."""
        return flatten(self.units[u].node, self.options, rename=rename, placeholders=False)

    def all_identifiers(self) -> set[str]:
        """Every identifier of the side (cached)."""
        if self._ids is None:
            self._ids = identifiers(self.full(0))
        return self._ids

    def name(self, u: int) -> str:
        return ".".join(n for _k, n, _o in self.units[u].qual)

    # -- comments ------------------------------------------------------------------------------
    def comments(self, line: int) -> list[str]:
        if self._comments is None:
            found: dict[int, list[str]] = {}
            try:
                for tok in tokenize.generate_tokens(io.StringIO(self.text).readline):
                    if tok.type == tokenize.COMMENT:
                        found.setdefault(tok.start[0], []).append(tok.string.rstrip())
            except tokenize.TokenError, SyntaxError, ValueError:
                found = {0: ["?"]}  # unknown: never equal to the other side's
            self._comments = found
        if 0 in self._comments:
            return ["?"]
        return self._comments.get(line, [])


# -- touching ------------------------------------------------------------------------------------
@dataclass(slots=True)
class _Touch:
    header: bool = False
    direct: bool = False  # the innermost unit of a touched line (not only an enclosing one)
    elements: set[int] = field(default_factory=set)


type Touches = dict[int, _Touch]


def _touch_lines(side: Side, lines: Iterable[int]) -> Touches:
    out: Touches = {}
    for line in lines:
        if not 1 <= line <= side.lines:
            continue
        for depth, u in enumerate(side.chain(line)):
            t = out.setdefault(u, _Touch())
            if depth == 0:
                t.direct = True
            head = side.units[u].header
            if head is not None and head[0] <= line <= head[1]:
                t.header = True
            t.elements.update(side.at_line(u, line))
    return out


def _touch_between(side: Side, after: int) -> Touches:
    """What spans the point between lines ``after`` and ``after + 1``."""
    out: Touches = {}
    if after < 1 or after >= side.lines:
        return out
    inner = set(side.chain(after + 1))
    for u in side.chain(after):
        if u not in inner:
            continue
        t = out.setdefault(u, _Touch())
        head = side.units[u].header
        if head is not None and head[0] <= after and after + 1 <= head[1]:
            t.header = True
        t.elements.update(set(side.at_line(u, after)) & set(side.at_line(u, after + 1)))
    return out


def spans(h: HunkFacts) -> tuple[list[int], int | None, list[int], int | None]:
    """The lines a hunk spans on each side, from its first to its last change (the context
    between included), or — a side without changed lines — the line after which the other
    side's lines go in: ``(old lines, old insertion point, new lines, new insertion point)``."""
    rem, add = set(h.removed_at), set(h.added_at)
    o1, o2 = h.old_lines or (0, -1)
    n1, n2 = h.new_lines or (0, -1)
    ctx_old = [x for x in range(o1, o2 + 1) if x not in rem]
    ctx_new = [x for x in range(n1, n2 + 1) if x not in add]
    if len(ctx_old) != len(ctx_new):  # not a well-formed hunk: the whole of it
        return list(range(o1, o2 + 1)), None, list(range(n1, n2 + 1)), None
    pairs = list(zip(ctx_old, ctx_new, strict=True))
    first_o, first_n = min(rem, default=None), min(add, default=None)
    last_o, last_n = max(rem, default=None), max(add, default=None)

    def before(p: tuple[int, int]) -> bool:
        return (first_o is None or p[0] < first_o) and (first_n is None or p[1] < first_n)

    def after(p: tuple[int, int]) -> bool:
        return (last_o is None or p[0] > last_o) and (last_n is None or p[1] > last_n)

    inside = [p for p in pairs if not before(p) and not after(p)]
    olds = sorted(rem | {p[0] for p in inside})
    news = sorted(add | {p[1] for p in inside})
    lead = [p for p in pairs if before(p)]
    old_at = new_at = None
    if not olds:
        old_at = lead[-1][0] if lead else (o1 - 1 if h.old_lines else _point(h.header, old=True))
    if not news:
        new_at = lead[-1][1] if lead else (n1 - 1 if h.new_lines else _point(h.header, old=False))
    return olds, old_at, news, new_at


_HEADER = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _point(header: str, *, old: bool) -> int:
    """The insertion point of a side without lines, from the hunk header (``-a,0``: after
    line ``a``)."""
    m = _HEADER.match(header)
    if m is None:
        return 0
    return int(m.group(1) if old else m.group(3))


def _touches(side: Side, lines: list[int], at: int | None) -> Touches:
    return _touch_lines(side, lines) if lines else _touch_between(side, at or 0)


# -- the analysis --------------------------------------------------------------------------------
@dataclass(slots=True)
class _Hunk:
    facts: HunkFacts
    old: Touches
    new: Touches
    old_lines: list[int]
    new_lines: list[int]


def _qual_map(side: Side, rename: Rename) -> dict[Qual, int] | None:
    """``side``'s units by path with ``rename`` applied (None: two units collide)."""
    if rename is None:
        return side.by_qual
    sub = _Subst(rename)
    out: dict[Qual, int] = {}
    for q, u in side.by_qual.items():
        q2 = tuple((k, sub.one(n), o) for k, n, o in q)
        if q2 in out:
            return None
        out[q2] = u
    return out


def _equal(old: Side, new: Side, h: _Hunk, rename: Rename = None) -> bool:
    """The code ``h`` touches is equal on both sides (``rename`` applied to the old side;
    with a rename the stricter rules of the module docstring apply)."""
    old_quals = _qual_map(old, rename)
    if old_quals is None:
        return False
    sub = _Subst(rename)
    pairs: dict[Qual, tuple[int | None, int | None]] = {}
    for u in h.old:
        q = tuple((k, sub.one(n), o) for k, n, o in old.units[u].qual)
        pairs[q] = (u, new.by_qual.get(q))
    for u in h.new:
        q = new.units[u].qual
        if q not in pairs:
            pairs[q] = (old_quals.get(q), u)
    empty = _Touch()
    for ou, nu in pairs.values():
        if ou is None or nu is None:
            return False
        ot, nt = h.old.get(ou, empty), h.new.get(nu, empty)
        if rename is not None and (ot.direct or nt.direct) and nu != 0:
            # a definition the hunk changes: equal as a whole (nested definitions too: they
            # may use the name), the new name not used in it before
            if old.full(ou, rename) != new.full(nu):
                return False
            if rename[1] in identifiers(old.full(ou)):
                return False
            x_uses = _uses(old.units[ou].node, rename[0])
            y_uses = _uses(new.units[nu].node, rename[1])
            local = _bound_here(x_uses) and _bound_here(y_uses)
            if not local and not _global_rename(old, new, rename):
                return False
            if "attr" in x_uses or "attr" in y_uses:
                return False
            continue
        if (ot.header or nt.header) and old.header(ou, rename) != new.header(nu):
            return False
        if old.run(ou, ot.elements, rename) != new.run(nu, nt.elements):
            return False
        if rename is not None and nu == 0:
            # module level: a global name
            touched = identifiers(t for f in old.run(ou, ot.elements) for t in f)
            if rename[0] in touched and not _global_rename(old, new, rename):
                return False
    return True


def _uses(node: ast.AST, name: str) -> set[str]:
    """How ``name`` occurs in ``node`` (nested code included): ``attr`` — an attribute, a
    keyword-argument or class-pattern name, a module or imported name (renaming one is
    never a rename: it names another object); ``bind`` — bound there (a target, a
    parameter, a nested definition, an ``except`` / ``match`` capture, an import alias);
    ``outer`` — ``node``'s own name (bound in the enclosing scope); ``global`` — declared
    ``global`` / ``nonlocal``; ``load`` — read."""
    out: set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            if n.id == name:
                out.add("load" if isinstance(n.ctx, ast.Load) else "bind")
        elif isinstance(n, ast.Attribute):
            if n.attr == name:
                out.add("attr")
        elif isinstance(n, ast.keyword):
            if n.arg == name:
                out.add("attr")
        elif isinstance(n, ast.MatchClass):
            if name in n.kwd_attrs:
                out.add("attr")
        elif isinstance(n, ast.alias):
            if name in n.name.split("."):
                out.add("attr")
            if n.asname == name:
                out.add("bind")
        elif isinstance(n, ast.ImportFrom):
            if n.module and name in n.module.split("."):
                out.add("attr")
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            if name in n.names:
                out.add("global")
        elif isinstance(n, ast.arg):
            if n.arg == name:
                out.add("bind")
        elif isinstance(n, _DEFS):
            if n.name == name:
                out.add("outer" if n is node else "bind")
        elif isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
            if n.name == name:
                out.add("bind")
        elif isinstance(n, ast.MatchMapping):
            if n.rest == name:
                out.add("bind")
        elif isinstance(n, (ast.TypeVar, ast.ParamSpec, ast.TypeVarTuple)) and n.name == name:
            out.add("bind")
    return out


def _bound_here(uses: set[str]) -> bool:
    """A name local to the definition: bound in it, not declared global / nonlocal."""
    return "bind" in uses and "global" not in uses


def _global_rename(old: Side, new: Side, rename: tuple[str, str]) -> bool:
    """``X → Y`` may be the rename of a name of the file (not bound inside the changed
    definition): ``X`` is defined in the old file and ``Y`` in the new one (by a
    definition, an assignment or an import alias — not a builtin, not an imported or
    unknown name), never as an attribute, keyword or imported name, and no ``X`` is left
    in the new file, no ``Y`` was in the old one."""
    x, y = rename
    if x in _BUILTINS or y in _BUILTINS:
        return False
    if y in old.all_identifiers() or x in new.all_identifiers():
        return False
    x_uses, y_uses = _uses(old.tree, x), _uses(new.tree, y)
    if "attr" in x_uses or "attr" in y_uses:
        return False
    return ("bind" in x_uses or "outer" in x_uses) and ("bind" in y_uses or "outer" in y_uses)


def _comments_equal(old: Side, new: Side, h: HunkFacts, *, directives: bool = False) -> bool:
    """The comments of the hunk's removed and added lines are the same, in order (only the
    directive comments with ``directives``); never when a side's comments are unknown."""
    a = [c for line in h.removed_at for c in old.comments(line)]
    b = [c for line in h.added_at for c in new.comments(line)]
    if "?" in a or "?" in b:
        return False
    if directives:
        a = [c for c in a if _DIRECTIVE.search(c)]
        b = [c for c in b if _DIRECTIVE.search(c)]
    return a == b


def _special_first_lines(h: HunkFacts) -> bool:
    """The hunk changes a shebang or an encoding declaration (lines 1-2)."""
    for at, texts in ((h.removed_at, h.removed), (h.added_at, h.added)):
        for line, text in zip(at, texts, strict=False):
            if line == 1 and text.startswith("#!"):
                return True
            if line <= 2 and _COOKIE.match(text):
                return True
    return False


def _candidates(hunks: Sequence[HunkFacts]) -> list[tuple[str, str]]:
    """Rename candidates ``(X, Y)``: identifiers only in a hunk's removed / added lines."""
    counts: dict[tuple[str, str], int] = {}
    for h in hunks:
        gone = {w for line in h.removed for w in _WORD.findall(line)}
        came = {w for line in h.added for w in _WORD.findall(line)}
        only_old = {w for w in gone - came if not keyword.iskeyword(w)}
        only_new = {w for w in came - gone if not keyword.iskeyword(w)}
        if not 1 <= len(only_old) <= 3 or not 1 <= len(only_new) <= 3:
            continue
        for x in only_old:
            for y in only_new:
                counts[(x, y)] = counts.get((x, y), 0) + 1
    ranked = sorted(counts, key=lambda p: (-counts[p], p))
    return ranked[:MAX_CANDIDATES]


@dataclass(slots=True)
class _Whole:
    """A definition a hunk removes / adds whole."""

    hunk: int
    unit: int
    form: Tokens


def _whole(side: Side, lines: set[int], hunk: int) -> list[_Whole]:
    """The outermost definitions of ``side`` whose every line is in ``lines``."""
    out: list[_Whole] = []
    for i, u in enumerate(side.units):
        if i == 0 or u.start not in lines:
            continue
        if not all(line in lines for line in range(u.start, u.end + 1)):
            continue
        p = u.parent
        if p > 0 and all(
            line in lines for line in range(side.units[p].start, side.units[p].end + 1)
        ):
            continue
        out.append(_Whole(hunk, i, side.full(i)))
    return out


def _only_trivia(side: Side, lines: Iterable[int], covered: set[int]) -> bool:
    """Every line of ``lines`` outside ``covered`` is a blank or comment line between
    statements (no element, no header of its unit)."""
    for line in lines:
        if line in covered:
            continue
        u = side.innermost[line] if 0 <= line < len(side.innermost) else 0
        head = side.units[u].header
        if side.at_line(u, line) or (head is not None and head[0] <= line <= head[1]):
            return False
    return True


@dataclass(slots=True)
class _OtherDefs:
    path: str
    removed: dict[Tokens, list[tuple[str, int]]]  # form → (name, old line)
    added: dict[Tokens, list[tuple[str, int]]]


def _defs(side: Side | None) -> dict[Tokens, list[tuple[str, int]]]:
    out: dict[Tokens, list[tuple[str, int]]] = {}
    if side is None:
        return out
    for i in range(1, len(side.units)):
        out.setdefault(side.full(i), []).append((side.name(i), side.units[i].start))
    return out


def _other_defs(
    others: Sequence[FileTexts], options: Options, cancel: CancelCheck | None
) -> list[_OtherDefs]:
    out: list[_OtherDefs] = []
    budget = MAX_OTHER_CHARS
    for f in others[:MAX_OTHER_FILES]:
        check(cancel)
        if not f.path.endswith((".py", ".pyi", ".pyw")):
            continue
        size = len(f.old_text or "") + len(f.new_text or "")
        if size > budget:
            break
        budget -= size
        try:
            old = Side(f.old_text, options) if f.old_text is not None else None
            new = Side(f.new_text, options) if f.new_text is not None else None
        except SyntaxError, ValueError, RecursionError, MemoryError:
            continue
        a, b = _defs(old), _defs(new)
        removed = {k: v for k, v in a.items() if len(v) > len(b.get(k, ()))}
        added = {k: v for k, v in b.items() if len(v) > len(a.get(k, ()))}
        if removed or added:
            out.append(_OtherDefs(f.path, removed, added))
    return out


def hunks_match(hunks: Sequence[HunkFacts], old_text: str, new_text: str) -> bool:
    """Every hunk's removed / added lines are the texts' lines at their line numbers (else
    the hunks do not describe these texts: a hunks-only document of other texts)."""
    old_lines = split_lines(old_text)
    new_lines = split_lines(new_text)
    for h in hunks:
        for at, texts, lines in (
            (h.removed_at, h.removed, old_lines),
            (h.added_at, h.added, new_lines),
        ):
            for line, text in zip(at, texts, strict=False):
                if not 1 <= line <= len(lines) or lines[line - 1] != text:
                    return False
    return True


class PythonAnalyzer:
    """The analyzer of ``python`` (see the module docstring)."""

    def analyze(
        self,
        facts: DiffFacts,
        options: Options,
        *,
        cancel: CancelCheck | None = None,
    ) -> tuple[Verdict, ...]:
        """The verdicts of ``facts``' hunks; ``facts.others``: files for moved code."""
        old_text, new_text = facts.old_text, facts.new_text
        if file_added_or_deleted(facts):
            old_text, new_text = old_text or "", new_text or ""
            added_or_deleted = True
        else:
            added_or_deleted = False
        if (
            old_text is None
            or new_text is None
            or len(old_text) > MAX_AST_CHARS
            or len(new_text) > MAX_AST_CHARS
            or not hunks_match(facts.hunks, old_text, new_text)
        ):
            return whitespace_verdicts(facts, keep_indent=True, language="python", cancel=cancel)
        try:
            old = Side(old_text, options)
            check(cancel)
            new = Side(new_text, options)
        except SyntaxError, ValueError, RecursionError, MemoryError:
            return whitespace_verdicts(facts, keep_indent=True, language="python", cancel=cancel)
        check(cancel)
        return _analyze(facts, options, old, new, added_or_deleted, facts.others, cancel)


def _analyze(
    facts: DiffFacts,
    options: Options,
    old: Side,
    new: Side,
    added_or_deleted: bool,
    others: Sequence[FileTexts],
    cancel: CancelCheck | None,
) -> tuple[Verdict, ...]:
    hunks: list[_Hunk] = []
    for h in facts.hunks:
        check(cancel)
        olds, old_at, news, new_at = spans(h)
        hunks.append(_Hunk(h, _touches(old, olds, old_at), _touches(new, news, new_at), olds, news))
    verdicts: dict[int, Verdict] = {}
    plain: list[_Hunk] = []  # not cosmetic, may be a rename or a move
    for hk in hunks:
        h = hk.facts
        if not h.removed and not h.added:
            continue
        blocked = (
            _special_first_lines(h)
            or not _comments_equal(old, new, h, directives=True)
            or (not options.comments and not _comments_equal(old, new, h))
        )
        if blocked:
            continue
        if not added_or_deleted and _equal(old, new, hk):
            verdicts[h.index] = Verdict(h.index, COSMETIC)
        else:
            plain.append(hk)
    check(cancel)
    if not added_or_deleted:
        _reordered_imports(old, new, plain, verdicts, cancel)
    plain = [hk for hk in plain if hk.facts.index not in verdicts]
    _moves(facts, options, old, new, plain, verdicts, others, cancel)
    if not added_or_deleted:
        _renames(old, new, [hk for hk in plain if hk.facts.index not in verdicts], verdicts, cancel)
    return tuple(verdicts[i] for i in sorted(verdicts))


def _reordered_imports(
    old: Side,
    new: Side,
    plain: list[_Hunk],
    verdicts: dict[int, Verdict],
    cancel: CancelCheck | None,
) -> None:
    """Hunks equal once runs of import statements are compared as sets: *imports
    reordered* (not cosmetic — modules run in another order)."""
    hunks = [
        hk
        for hk in plain
        if any(
            t.lstrip().startswith(("import ", "from "))
            for t in (*hk.facts.removed, *hk.facts.added)
        )
    ]
    if not hunks:
        return
    loose = replace(old.options, import_runs=True)
    old2 = Side(old.text, loose, old.tree)
    new2 = Side(new.text, loose, new.tree)
    for hk in hunks:
        check(cancel)
        h = hk.facts
        olds, old_at, news, new_at = spans(h)
        hk2 = _Hunk(h, _touches(old2, olds, old_at), _touches(new2, news, new_at), olds, news)
        if _equal(old2, new2, hk2):
            verdicts[h.index] = Verdict(h.index, IMPORTS)


def _renames(
    old: Side,
    new: Side,
    plain: list[_Hunk],
    verdicts: dict[int, Verdict],
    cancel: CancelCheck | None,
) -> None:
    found: dict[tuple[str, str], list[int]] = {}
    for cand in _candidates([hk.facts for hk in plain]):
        x, y = cand
        if not x.isidentifier() or not y.isidentifier() or x == y:
            continue
        if x not in old.all_identifiers():
            continue
        for hk in plain:
            check(cancel)
            i = hk.facts.index
            if i in verdicts or any(i in v for v in found.values()):
                continue
            if _equal(old, new, hk, cand):
                found.setdefault(cand, []).append(i)
    for cand, idx in found.items():
        for i in idx:
            verdicts[i] = Verdict(i, RENAME, rename=cand, places=len(idx))


def _moves(
    facts: DiffFacts,
    options: Options,
    old: Side,
    new: Side,
    plain: list[_Hunk],
    verdicts: dict[int, Verdict],
    others: Sequence[FileTexts],
    cancel: CancelCheck | None,
) -> None:
    gone: list[_Whole] = []
    came: list[_Whole] = []
    for hk in plain:
        check(cancel)
        h = hk.facts
        gone.extend(_whole(old, set(h.removed_at), h.index))
        came.extend(_whole(new, set(h.added_at), h.index))
    if not gone and not came:
        return
    moves: dict[int, list[Move]] = {}
    covered_old: dict[int, set[int]] = {}
    covered_new: dict[int, set[int]] = {}
    paired_new: set[int] = set()

    def same_comments(a: Side, au: int, b: Side, bu: int) -> bool:
        if options.comments:
            return True
        ua, ub = a.units[au], b.units[bu]
        ca = [c for line in range(ua.start, ua.end + 1) for c in a.comments(line)]
        cb = [c for line in range(ub.start, ub.end + 1) for c in b.comments(line)]
        return ca == cb

    def cover(cov: dict[int, set[int]], side: Side, w: _Whole) -> None:
        u = side.units[w.unit]
        cov.setdefault(w.hunk, set()).update(range(u.start, u.end + 1))

    rest_gone: list[_Whole] = []
    for g in gone:
        match = next(
            (
                k
                for k, c in enumerate(came)
                if k not in paired_new
                and c.form == g.form
                and same_comments(old, g.unit, new, c.unit)
            ),
            None,
        )
        if match is None:
            rest_gone.append(g)
            continue
        c = came[match]
        paired_new.add(match)
        name = old.name(g.unit)
        kept = _context_kept(old, g.unit, new, c.unit)
        moves.setdefault(g.hunk, []).append(
            Move(name, True, new.units[c.unit].start, None, c.hunk, kept)
        )
        moves.setdefault(c.hunk, []).append(
            Move(new.name(c.unit), False, old.units[g.unit].start, None, g.hunk, kept)
        )
        cover(covered_old, old, g)
        cover(covered_new, new, c)
    rest_came = [c for k, c in enumerate(came) if k not in paired_new]
    if (rest_gone or rest_came) and others and options.comments:
        # across files: equal trees (comments of the other file are not compared, so only
        # when comments are cosmetic)
        for od in _other_defs(others, options, cancel):
            for g in list(rest_gone):
                hit = od.added.get(g.form)
                if hit:
                    _n, line = hit.pop(0)
                    rest_gone.remove(g)
                    # another module: other globals around it
                    moves.setdefault(g.hunk, []).append(
                        Move(old.name(g.unit), True, line, od.path, None, False)
                    )
                    cover(covered_old, old, g)
            for c in list(rest_came):
                hit = od.removed.get(c.form)
                if hit:
                    _n, line = hit.pop(0)
                    rest_came.remove(c)
                    moves.setdefault(c.hunk, []).append(
                        Move(new.name(c.unit), False, line, od.path, None, False)
                    )
                    cover(covered_new, new, c)
    for hk in plain:
        i = hk.facts.index
        ms = moves.get(i)
        if not ms or i in verdicts:
            continue
        if _only_trivia(old, hk.facts.removed_at, covered_old.get(i, set())) and _only_trivia(
            new, hk.facts.added_at, covered_new.get(i, set())
        ):
            verdicts[i] = Verdict(i, MOVED, moves=tuple(ms))


def _element_of(side: Side, unit: int) -> tuple[int, int] | None:
    """``(parent unit, element index)`` of a definition that is a statement of its parent's
    body itself (None: inside an ``if`` / ``try`` … of it)."""
    u = side.units[unit]
    for k, e in enumerate(side.elements(u.parent)):
        if e.stmts[0] is u.node:
            return u.parent, k
    return None


def _mentions(stmt: ast.AST, name: str) -> bool:
    """``stmt`` binds or reads ``name`` when it runs (function and lambda bodies run later
    and are left out; decorators, defaults, annotations and class bodies are not)."""
    stack: list[ast.AST] = [stmt]
    while stack:
        n = stack.pop()
        if isinstance(n, ast.Name) and n.id == name:
            return True
        if isinstance(n, _DEFS) and n.name == name:
            return True
        if isinstance(n, ast.alias) and (n.asname or n.name.split(".")[0]) == name:
            return True
        if isinstance(n, (ast.Global, ast.Nonlocal)) and name in n.names:
            return True
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            stack.extend(n.decorator_list)
            stack.append(n.args)
            if n.returns is not None:
                stack.append(n.returns)
            continue
        if isinstance(n, ast.Lambda):
            stack.append(n.args)
            continue
        stack.extend(ast.iter_child_nodes(n))
    return False


def _context_kept(old: Side, gu: int, new: Side, cu: int) -> bool:
    """A definition moved within one file kept its context: the same parent scope (and a
    statement of its body on both sides), and no statement it moved across binds or reads
    its name at that level (a same-name redefinition, a call before the new place …).
    When the statements it crossed cannot be told, False."""
    if old.units[old.units[gu].parent].qual != new.units[new.units[cu].parent].qual:
        return False
    o, n = _element_of(old, gu), _element_of(new, cu)
    if o is None or n is None:
        return False
    (op, i), (np_, j) = o, n
    olds, news = old.elements(op), new.elements(np_)
    rest = [k for k in range(len(news)) if k != j]
    if len(olds) == 1:
        return True
    # where the old neighbour is now: the slot the definition left (in ``rest``)
    if i + 1 < len(olds):
        neighbour, after = i + 1, False
    else:
        neighbour, after = i - 1, True
    form = old.form(op, neighbour)
    hits = [r for r, k in enumerate(rest) if new.form(np_, k) == form]
    if len(hits) != 1:
        return False
    slot = hits[0] + (1 if after else 0)
    here = sum(1 for k in rest if k < j)  # the definition's place in ``rest``
    name = cast("ast.FunctionDef", new.units[cu].node).name
    for r in range(min(slot, here), max(slot, here)):
        if any(_mentions(st, name) for st in news[rest[r]].stmts):
            return False
    return True
