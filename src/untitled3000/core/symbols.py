"""Document / workspace symbols: models, Python outline fallback, Goto ``@`` / ``#`` matcher.

Models (UTF-8 ``(line, byte col)`` :class:`~core.textpos.Span`):

* :class:`Symbol` — a node of the document outline (``children`` nested, ``container`` is the
  parent's qualified path, ``qualified`` = ``"Outer.Inner.method"``).
* :func:`from_document_symbols` — the result of ``textDocument/documentSymbol``: either
  hierarchical ``DocumentSymbol[]`` or flat ``SymbolInformation[]``; for the flat form the
  tree is rebuilt by range containment (symbols not contained in another stay top-level and
  keep the server's ``containerName``).
* :func:`flatten` — pre-order :class:`FlatSymbol` rows (document order) for Goto ``@``.
* :func:`symbol_at` / :func:`symbol_path_at` — innermost symbol / breadcrumb at a position
  (Outline pane following the caret).
* :func:`from_workspace_symbols` — ``workspace/symbol`` (``SymbolInformation[]`` or
  ``WorkspaceSymbol[]`` whose location may lack a range → ``range is None``, resolve later
  with ``workspaceSymbol/resolve`` using ``raw``) → :class:`WorkspaceSymbolRow`.

Python outline without a server, :func:`python_outline`: ``ast`` (classes, functions, async
functions, methods — ``@property`` & co. as Property —, nested definitions, module- and
class-level assignments as Variable, UPPER_CASE names as Constant; imports skipped; compound
statements such as ``if TYPE_CHECKING:`` / ``try:`` are looked into). ``ast`` column offsets
are UTF-8 byte offsets, matching our positions. A decorated definition's range starts at its
first decorator; ``selection_range`` is the name. On ``SyntaxError`` a regex line scan finds
``class`` / ``def`` / ``async def`` and nests them by indentation. Cost is dominated by
``ast.parse`` (≈ 35 ms per 5000 lines on the dev machine; the walk only visits statement
bodies) — run it off the GUI thread for big files.

Goto Anything: :class:`SymbolMatcher` (fuzzy over names via :mod:`core.fuzzy`, the qualified
path as a lower-weight fallback; empty query → document order) returns
:class:`SymbolMatch` rows with highlight positions. :func:`kind_label` maps LSP
``SymbolKind`` to a short label / icon key.
"""

from __future__ import annotations

import ast
import heapq
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Protocol

from untitled3000.core.fuzzy import Prepared, fold_case, match_prepared, prepare
from untitled3000.core.textpos import LineIndex, Pos, Span, span_from_lsp


class SymbolKind(IntEnum):
    FILE = 1
    MODULE = 2
    NAMESPACE = 3
    PACKAGE = 4
    CLASS = 5
    METHOD = 6
    PROPERTY = 7
    FIELD = 8
    CONSTRUCTOR = 9
    ENUM = 10
    INTERFACE = 11
    FUNCTION = 12
    VARIABLE = 13
    CONSTANT = 14
    STRING = 15
    NUMBER = 16
    BOOLEAN = 17
    ARRAY = 18
    OBJECT = 19
    KEY = 20
    NULL = 21
    ENUM_MEMBER = 22
    STRUCT = 23
    EVENT = 24
    OPERATOR = 25
    TYPE_PARAMETER = 26


_KIND_LABELS: dict[int, str] = {
    k.value: k.name.lower() for k in SymbolKind
}  # "class", "method", "enum_member", "type_parameter", ...


def kind_label(kind: int) -> str:
    """Short label / icon key for an LSP ``SymbolKind`` (``"symbol"`` when unknown)."""
    return _KIND_LABELS.get(kind, "symbol")


SYMBOL_TAG_DEPRECATED = 1


@dataclass(frozen=True, slots=True)
class Symbol:
    name: str
    kind: int  # LSP SymbolKind 1-26
    range: Span  # whole definition (body included)
    selection_range: Span  # the name; navigate here
    detail: str = ""
    container: str = ""  # qualified path of the parent ("" at top level)
    children: tuple[Symbol, ...] = ()
    deprecated: bool = False
    # "public" / "protected" / "private" when the outline knows it (a plugin's outline,
    # API 1.9.0; LSP ``documentSymbol`` has no field for it), "" otherwise
    visibility: str = ""

    @property
    def qualified(self) -> str:
        return f"{self.container}.{self.name}" if self.container else self.name

    @property
    def kind_label(self) -> str:
        return kind_label(self.kind)


@dataclass(frozen=True, slots=True)
class FlatSymbol:
    symbol: Symbol
    qualified: str  # "Class.method"
    depth: int  # 0 = top level

    @property
    def name(self) -> str:
        return self.symbol.name


@dataclass(frozen=True, slots=True)
class WorkspaceSymbolRow:
    name: str
    kind: int
    uri: str
    range: Span | None  # None: WorkspaceSymbol without range (resolve with ``raw``)
    container: str = ""
    deprecated: bool = False
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False, hash=False, repr=False)

    @property
    def qualified(self) -> str:
        return f"{self.container}.{self.name}" if self.container else self.name

    @property
    def kind_label(self) -> str:
        return kind_label(self.kind)


def _deprecated(d: Mapping[str, Any]) -> bool:
    return SYMBOL_TAG_DEPRECATED in (d.get("tags") or ()) or bool(d.get("deprecated", False))


def _kind(d: Mapping[str, Any]) -> int:
    try:
        return int(d.get("kind", SymbolKind.VARIABLE))
    except TypeError, ValueError:
        return SymbolKind.VARIABLE


# -- building trees --------------------------------------------------------------------------


class _Node:
    __slots__ = (
        "children",
        "container",
        "deprecated",
        "detail",
        "kind",
        "name",
        "rng",
        "sel",
        "visibility",
    )

    def __init__(
        self,
        name: str,
        kind: int,
        rng: Span,
        sel: Span,
        detail: str = "",
        container: str = "",
        deprecated: bool = False,
        visibility: str = "",
    ) -> None:
        self.name = name
        self.kind = kind
        self.rng = rng
        self.sel = sel
        self.detail = detail
        self.container = container
        self.deprecated = deprecated
        self.visibility = visibility
        self.children: list[_Node] = []

    def freeze(self, container: str | None = None) -> Symbol:
        cont = self.container if container is None else container
        qual = f"{cont}.{self.name}" if cont else self.name
        kids = sorted(self.children, key=lambda n: n.rng.start)
        return Symbol(
            self.name,
            self.kind,
            self.rng,
            self.sel,
            self.detail,
            cont,
            tuple(k.freeze(qual) for k in kids),
            self.deprecated,
            self.visibility,
        )


def _from_document_symbol(d: Mapping[str, Any]) -> _Node:
    rng = span_from_lsp(d.get("range"))
    sel = span_from_lsp(d.get("selectionRange")) if d.get("selectionRange") else rng
    n = _Node(str(d.get("name", "")), _kind(d), rng, sel, str(d.get("detail") or ""), "")
    n.deprecated = _deprecated(d)
    n.children = [_from_document_symbol(c) for c in d.get("children") or ()]
    return n


def from_document_symbols(result: Sequence[Mapping[str, Any]] | None) -> list[Symbol]:
    """``DocumentSymbol[]`` or ``SymbolInformation[]`` → outline tree (sorted by position)."""
    if not result:
        return []
    if "location" not in result[0]:
        nodes = sorted((_from_document_symbol(d) for d in result), key=lambda n: n.rng.start)
        return [n.freeze("") for n in nodes]
    flat: list[_Node] = []
    for d in result:
        loc = d.get("location") or {}
        rng = span_from_lsp(loc.get("range"))
        flat.append(
            _Node(
                str(d.get("name", "")),
                _kind(d),
                rng,
                rng,
                "",
                str(d.get("containerName") or ""),
                _deprecated(d),
            )
        )
    return [n.freeze(None) for n in _nest_by_containment(flat)]


def _nest_by_containment(nodes: list[_Node]) -> list[_Node]:
    order = sorted(
        nodes, key=lambda n: (n.rng.start, -n.rng.end.line, -n.rng.end.col)
    )  # containers first when starting at the same place
    roots: list[_Node] = []
    stack: list[_Node] = []
    for n in order:
        while stack and not (stack[-1].rng.contains_span(n.rng) and stack[-1].rng != n.rng):
            stack.pop()
        if stack:
            stack[-1].children.append(n)  # its container is recomputed on freeze
        else:
            roots.append(n)
        stack.append(n)
    return roots


def flatten(symbols: Iterable[Symbol]) -> list[FlatSymbol]:
    """Pre-order (document order) rows with qualified paths, for Goto ``@``."""
    out: list[FlatSymbol] = []

    def walk(syms: Iterable[Symbol], depth: int) -> None:
        for s in syms:
            out.append(FlatSymbol(s, s.qualified, depth))
            if s.children:
                walk(s.children, depth + 1)

    walk(symbols, 0)
    return out


def symbol_path_at(symbols: Sequence[Symbol], pos: Pos) -> list[Symbol]:
    """Symbols containing ``pos`` from outermost to innermost (end inclusive; when two
    siblings touch, the later one wins)."""
    path: list[Symbol] = []
    level: Sequence[Symbol] = symbols
    while True:
        hit = None
        for s in level:
            if s.range.start > pos:
                break
            if pos <= s.range.end:
                hit = s
        if hit is None:
            return path
        path.append(hit)
        level = hit.children


def symbol_at(symbols: Sequence[Symbol], pos: Pos) -> Symbol | None:
    """Innermost symbol containing ``pos``."""
    path = symbol_path_at(symbols, pos)
    return path[-1] if path else None


def from_workspace_symbols(result: Sequence[Mapping[str, Any]] | None) -> list[WorkspaceSymbolRow]:
    """``SymbolInformation[]`` / ``WorkspaceSymbol[]`` → rows (server order kept)."""
    rows: list[WorkspaceSymbolRow] = []
    for d in result or ():
        loc = d.get("location") or {}
        rng = loc.get("range")
        rows.append(
            WorkspaceSymbolRow(
                str(d.get("name", "")),
                _kind(d),
                str(loc.get("uri", "")),
                span_from_lsp(rng) if rng is not None else None,
                str(d.get("containerName") or ""),
                _deprecated(d),
                d,
            )
        )
    return rows


# -- Python outline --------------------------------------------------------------------------

_PROPERTY_DECORATORS = frozenset({"property", "cached_property", "abstractproperty"})
_PROPERTY_SUFFIXES = (".setter", ".getter", ".deleter")
_COMPOUND = (
    ast.If,
    ast.Try,
    ast.TryStar,
    ast.With,
    ast.AsyncWith,
    ast.For,
    ast.AsyncFor,
    ast.While,
)


def _is_constant_name(name: str) -> bool:
    return name.isupper() and any(c.isalpha() for c in name)


def _dec_name(d: ast.expr) -> str:
    if isinstance(d, ast.Call):
        d = d.func
    parts: list[str] = []
    while isinstance(d, ast.Attribute):
        parts.append(d.attr)
        d = d.value
    if isinstance(d, ast.Name):
        parts.append(d.id)
    return ".".join(reversed(parts))


def _params(a: ast.arguments) -> str:
    names = [p.arg for p in a.posonlyargs]
    if a.posonlyargs:
        names.append("/")
    names += [p.arg for p in a.args]
    if a.vararg is not None:
        names.append("*" + a.vararg.arg)
    elif a.kwonlyargs:
        names.append("*")
    names += [p.arg for p in a.kwonlyargs]
    if a.kwarg is not None:
        names.append("**" + a.kwarg.arg)
    return "(" + ", ".join(names) + ")"


class _Outline:
    def __init__(self, text: str) -> None:
        self.lines = LineIndex(text)

    def _line(self, lineno: int) -> bytes:
        i = lineno - 1
        return self.lines.line_bytes(i) if 0 <= i < self.lines.line_count else b""

    def _name_span(self, node: ast.stmt, name: str, keyword_len: int) -> Span:
        line = self._line(node.lineno)
        nb = name.encode("utf-8")
        i = line.find(nb, node.col_offset + keyword_len)
        if i < 0:  # name on a continuation line: point at the keyword
            i = node.col_offset
            nb = b""
        return Span(Pos(node.lineno - 1, i), Pos(node.lineno - 1, i + len(nb)))

    @staticmethod
    def _span(node: ast.stmt | ast.expr) -> Span:
        end_line = node.end_lineno or node.lineno
        end_col = node.col_offset if node.end_col_offset is None else node.end_col_offset
        return Span(Pos(node.lineno - 1, node.col_offset), Pos(end_line - 1, end_col))

    def body(self, stmts: list[ast.stmt], scope: str) -> list[_Node]:
        """``scope``: "module", "class" or "function" (functions: definitions only)."""
        out: list[_Node] = []
        for st in stmts:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append(self._func(st, scope))
            elif isinstance(st, ast.ClassDef):
                out.append(self._class(st))
            elif isinstance(st, _COMPOUND):
                for sub in ("body", "orelse", "finalbody"):
                    out += self.body(getattr(st, sub, None) or [], scope)
                for h in getattr(st, "handlers", None) or ():
                    out += self.body(h.body, scope)
            elif isinstance(st, ast.Match):
                for case in st.cases:
                    out += self.body(case.body, scope)
            elif scope != "function":
                out += self._assign(st)
        return out

    def _start_with_decorators(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
    ) -> Span:
        rng = self._span(node)
        if node.decorator_list:
            first = min(d.lineno for d in node.decorator_list)
            rng = Span(Pos(first - 1, node.col_offset), rng.end)
        return rng

    def _func(self, node: ast.FunctionDef | ast.AsyncFunctionDef, scope: str) -> _Node:
        kind: int = SymbolKind.FUNCTION
        if scope == "class":
            kind = SymbolKind.METHOD
            for d in node.decorator_list:
                dn = _dec_name(d)
                if dn.rsplit(".", 1)[-1] in _PROPERTY_DECORATORS or dn.endswith(_PROPERTY_SUFFIXES):
                    kind = SymbolKind.PROPERTY
                    break
        kw = 3 if isinstance(node, ast.FunctionDef) else 9  # "def" / "async def"
        n = _Node(
            node.name,
            kind,
            self._start_with_decorators(node),
            self._name_span(node, node.name, kw),
            _params(node.args),
        )
        n.children = self.body(node.body, "function")
        return n

    def _class(self, node: ast.ClassDef) -> _Node:
        n = _Node(
            node.name,
            SymbolKind.CLASS,
            self._start_with_decorators(node),
            self._name_span(node, node.name, 5),
        )
        n.children = self.body(node.body, "class")
        return n

    def _assign(self, st: ast.stmt) -> list[_Node]:
        targets: list[ast.expr]
        if isinstance(st, ast.Assign):
            targets = []
            for t in st.targets:
                targets += t.elts if isinstance(t, (ast.Tuple, ast.List)) else [t]
        elif isinstance(st, ast.AnnAssign):
            targets = [st.target]
        elif isinstance(st, ast.TypeAlias):
            targets = [st.name]
        else:
            return []
        rng = self._span(st)
        out: list[_Node] = []
        for t in targets:
            if isinstance(t, ast.Starred):
                t = t.value
            if not isinstance(t, ast.Name):
                continue
            kind = SymbolKind.CONSTANT if _is_constant_name(t.id) else SymbolKind.VARIABLE
            out.append(_Node(t.id, kind, rng, self._span(t)))
        return out


_DEF_LINE = re.compile(r"^([ \t]*)(?:async[ \t]+)?(def|class)[ \t]+([^\W\d]\w*)")


def _regex_outline(text: str) -> list[_Node]:
    li = LineIndex(text)
    roots: list[_Node] = []
    stack: list[tuple[int, _Node]] = []  # (indent, node)
    last_line = 0  # last non-blank, non-comment line

    def close(upto_indent: int) -> None:
        while stack and stack[-1][0] >= upto_indent:
            _, node = stack.pop()
            end = Pos(last_line, li.line_end(last_line) - li.line_start(last_line))
            node.rng = Span(node.rng.start, max(end, node.sel.end))

    for i in range(li.line_count):
        line = li.line_text(i)
        stripped = line.lstrip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)  # ASCII whitespace: chars == bytes
        m = _DEF_LINE.match(line)
        close(indent)
        if m is not None:
            name = m.group(3)
            col = len(line[: m.start(3)].encode("utf-8"))
            sel = Span(Pos(i, col), Pos(i, col + len(name.encode("utf-8"))))
            parent = stack[-1][1] if stack else None
            if m.group(2) == "class":
                kind: int = SymbolKind.CLASS
            elif parent is not None and parent.kind == SymbolKind.CLASS:
                kind = SymbolKind.METHOD
            else:
                kind = SymbolKind.FUNCTION
            node = _Node(name, kind, Span(Pos(i, indent), sel.end), sel)
            (parent.children if parent is not None else roots).append(node)
            stack.append((indent, node))
        last_line = i
    close(0)
    return roots


def python_outline(text: str) -> list[Symbol]:
    """Outline of Python source (``ast``; regex scan when the source does not parse)."""
    try:
        tree = ast.parse(text)
        nodes = _Outline(text).body(tree.body, "module")
    except SyntaxError, ValueError, RecursionError, MemoryError:
        # ValueError: null bytes; RecursionError / MemoryError: nested too deeply for ast
        nodes = _regex_outline(text)
    return [n.freeze("") for n in nodes]


def outline_label(sym: Symbol) -> str:
    """What the Outline pane shows for ``sym``: the name, followed by its detail when that
    is a signature ``(a, b): T``, a type ``: T`` or a value `` = 1`` (other details, such
    as a server's free text, are left out)."""
    if sym.detail.startswith(("(", ": ", " = ")):
        return sym.name + sym.detail
    return sym.name


def outline_shape(symbols: Sequence[Symbol]) -> tuple[Any, ...]:
    """What an outline tree shows of ``symbols``: names, kinds, details and nesting, without
    positions. Equal shapes = the same tree (only the ranges moved): the Outline pane then
    keeps its items and swaps their data instead of rebuilding."""
    return tuple(
        (s.name, s.kind, s.detail, s.visibility, outline_shape(s.children)) for s in symbols
    )


# -- Goto @ / # matcher ----------------------------------------------------------------------


class Matchable(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def qualified(self) -> str: ...


@dataclass(frozen=True, slots=True)
class SymbolMatch[T]:
    item: T
    score: int
    positions: tuple[int, ...] = ()  # indexes into item.name
    qualified_positions: tuple[int, ...] = ()  # into item.qualified (name did not match)


QUALIFIED_PENALTY = 40  # a match only via the container path ranks below name matches
SYMBOL_SCORE_LIMIT = 800  # max candidates fully scored per keystroke


class SymbolMatcher[T: Matchable]:
    """Fuzzy matcher over :class:`FlatSymbol` (Goto ``@``) or :class:`WorkspaceSymbolRow`
    (Goto ``#``) — anything with ``name`` and ``qualified``. API like ``GotoMatcher``.

    ``limit <= 0`` means no limit. Ranking: score, then shorter name, then input order.
    Not thread-safe; reuse one instance per symbol list (prepared candidates are cached and
    a query extending the previous one only rescans the previous survivors).
    """

    def __init__(
        self,
        items: Sequence[T] = (),
        *,
        limit: int = 50,
        score_limit: int = SYMBOL_SCORE_LIMIT,
    ) -> None:
        self.limit = limit
        self.score_limit = score_limit
        self.set_items(items)

    def set_items(self, items: Sequence[T]) -> None:
        self._items = items
        self._names = [it.name for it in items]
        self._name_lows = [fold_case(n) for n in self._names]
        self._qual_lows = [fold_case(it.qualified) for it in items]
        self._prep_name: dict[int, Prepared] = {}
        self._prep_qual: dict[int, Prepared] = {}
        self._last_q = ""
        self._last_survivors: list[int] | None = None

    def __len__(self) -> int:
        return len(self._items)

    def match(self, query: str, limit: int | None = None) -> list[SymbolMatch[T]]:
        """Ranked matches; ``limit`` None → the instance's limit, ``<= 0`` → unlimited."""
        n = self.limit if limit is None else limit
        lim = n if n > 0 else None
        q = query.replace(" ", "")
        if not q:
            self._last_q, self._last_survivors = "", None
            items = self._items if lim is None else self._items[:lim]
            return [SymbolMatch(it, 0) for it in items]
        ql = fold_case(q)
        survivors = self._filter(ql)
        self._last_q, self._last_survivors = ql, survivors
        scored: list[tuple[int, int, int, SymbolMatch[T]]] = []
        for i in self._cut(ql, survivors):
            m = match_prepared(q, self._pn(i), ql)
            if m is not None:
                sm = SymbolMatch(self._items[i], m.score, m.positions)
            else:
                mq = match_prepared(q, self._pq(i), ql)
                if mq is None:  # pragma: no cover - survivors match the qualified path
                    continue
                sm = SymbolMatch(self._items[i], mq.score - QUALIFIED_PENALTY, (), mq.positions)
            scored.append((-sm.score, len(self._names[i]), i, sm))
        if lim is None:
            scored.sort(key=lambda t: (t[0], t[1], t[2]))
            best = scored
        else:
            best = heapq.nsmallest(lim, scored, key=lambda t: (t[0], t[1], t[2]))
        return [t[3] for t in best]

    def _pn(self, i: int) -> Prepared:
        p = self._prep_name.get(i)
        if p is None:
            p = self._prep_name[i] = prepare(self._names[i])
        return p

    def _pq(self, i: int) -> Prepared:
        p = self._prep_qual.get(i)
        if p is None:
            p = self._prep_qual[i] = prepare(self._items[i].qualified)
        return p

    def _filter(self, ql: str) -> list[int]:
        prev = self._last_survivors
        lows = self._qual_lows
        pool: Iterable[int]
        if prev is not None and self._last_q and ql.startswith(self._last_q):
            pool = prev
        else:
            pool = range(len(lows))
        if len(ql) == 1:
            return [i for i in pool if ql in lows[i]]
        search = _subseq_regex(ql)
        return [i for i in pool if search(lows[i])]

    def _cut(self, ql: str, survivors: list[int]) -> list[int]:
        limit = self.score_limit
        if len(survivors) <= limit:
            return survivors
        names = self._name_lows
        chosen: dict[int, None] = {}

        def take(items: Iterable[int]) -> bool:
            items = list(items)
            room = limit - len(chosen)
            if len(items) > room:
                items = heapq.nsmallest(room, items, key=lambda i: len(names[i]))
            chosen.update(dict.fromkeys(items))
            return len(chosen) >= limit

        if take(i for i in survivors if names[i].startswith(ql)):
            return list(chosen)
        if take(i for i in survivors if ql in names[i] and i not in chosen):
            return list(chosen)
        if len(ql) > 1:
            search = _subseq_regex(ql)
            if take(i for i in survivors if i not in chosen and search(names[i])):
                return list(chosen)
        take(i for i in survivors if i not in chosen)
        return list(chosen)


def _subseq_regex(q: str) -> Callable[[str], re.Match[str] | None]:
    """Backtracking-free subsequence test (see ``core.goto._subseq_regex``)."""
    return re.compile("".join(f"[^{e}]*+{e}" for e in map(re.escape, q)), re.DOTALL).match
