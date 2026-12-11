"""Cyclomatic complexity per Python function, and its change in a diff (pure, no wx).

User side: ``docs/user/review-assist.md`` ("Complexity"); layers: ``docs/dev/review-assist.md``.

**The counting rule** (McCabe, on the ``ast``): a function starts at 1 and every decision
point of *its own body* adds 1:

* ``if`` / ``elif`` (an ``elif`` is an ``if`` in the ``else``), ``while``, ``for`` / ``async
  for``, one per ``except`` / ``except*`` handler;
* a conditional expression (``a if c else b``);
* each extra operand of ``and`` / ``or`` (``a and b and c`` adds 2);
* each ``for`` clause of a comprehension or generator expression and each ``if`` of one;
* each ``case`` of a ``match``.

Not counted: ``try`` / ``finally`` / ``else`` / ``with`` / ``assert`` / ``return``, the
``else`` of a loop, ``await``. A lambda belongs to the function that contains it. **A nested
function (and a method of a class defined inside a function) counts on its own** and adds
nothing to its parent; the decorators and the default values of a nested function belong to
the parent. A class body is not a function: only its methods are measured.

A function is named by its path, ``Class.method`` / ``outer.inner``; a second definition of
the same path (``@overload``, a definition in both branches of an ``if``) is ``name#2``,
``name#3`` ... in source order. A renamed function is therefore a new one.

The walk is iterative (no recursion limit) and checks ``cancel`` now and then.
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass

from untitled3000.core.review.annotations import Badge, HunkAnnotation, HunkFacts, imitates_reviewed
from untitled3000.core.semantic_diff.model import CancelCheck, check
from untitled3000.core.semantic_diff.python import MAX_AST_CHARS, PARSE_NAME, normalise_newlines

BADGE_KIND = "complexity"
#: defaults of ``review.complexity_min_increase`` / ``review.complexity_warn``
DEFAULT_MIN_INCREASE = 3
DEFAULT_WARN = 10
#: the longest function name in a badge's text; functions listed in a tooltip
NAME_CHARS = 24
MAX_LISTED = 6
_CHECK_EVERY = 2000
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass(frozen=True, slots=True)
class FunctionInfo:
    """One function of a side: its path, complexity and the lines it spans (decorators
    included)."""

    name: str
    complexity: int
    first: int
    last: int


@dataclass(frozen=True, slots=True)
class Change:
    """A function whose complexity rose enough (``old`` None: a new function)."""

    name: str
    old: int | None
    new: int
    old_span: tuple[int, int] | None
    new_span: tuple[int, int]

    @property
    def delta(self) -> int:
        return self.new - (self.old or 0)

    def text(self) -> str:
        return f"{self.name}: {'new' if self.old is None else self.old} → {self.new}"


def _own_cost(node: ast.AST) -> int:
    if isinstance(node, ast.If | ast.While | ast.For | ast.AsyncFor | ast.IfExp):
        return 1
    if isinstance(node, ast.ExceptHandler | ast.match_case):
        return 1
    if isinstance(node, ast.BoolOp):
        return len(node.values) - 1
    if isinstance(node, ast.comprehension):
        return 1 + len(node.ifs)
    return 0


def parse(text: str) -> ast.Module | None:
    """The tree of ``text`` (None: over ``MAX_AST_CHARS`` or it does not parse)."""
    if len(text) > MAX_AST_CHARS:
        return None
    try:
        return ast.parse(normalise_newlines(text), filename=PARSE_NAME)
    except SyntaxError, ValueError, RecursionError, MemoryError:
        return None


def functions_of(
    text: str | None, *, cancel: CancelCheck | None = None
) -> tuple[FunctionInfo, ...] | None:
    """The functions of Python source ``text`` in source order with their complexity (None
    for a text that does not parse or is over ``MAX_AST_CHARS``; no text: no functions).
    Raises :class:`~untitled3000.core.semantic_diff.model.Cancelled` when ``cancel`` says so."""
    if text is None:
        return ()
    tree = parse(text)
    if tree is None:
        return None
    check(cancel)
    seen: dict[str, int] = {}
    # (node, path prefix, the cost cell of the function the node is in; None: none)
    stack: list[tuple[ast.AST, str, list[int] | None]] = [(tree, "", None)]
    found: list[tuple[str, list[int], int, int]] = []
    steps = 0
    while stack:
        node, prefix, cell = stack.pop()
        steps += 1
        if steps % _CHECK_EVERY == 0:
            check(cancel)
        children: list[tuple[ast.AST, str, list[int] | None]]
        if isinstance(node, _FUNCTION):
            path = prefix + node.name
            seen[path] = seen.get(path, 0) + 1
            if seen[path] > 1:
                path = f"{path}#{seen[path]}"
            own = [1]
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            found.append((path, own, first, node.end_lineno or node.lineno))
            # decorators and defaults run in the parent's scope; the signature's
            # annotations are not decisions
            outer: list[ast.AST] = [*node.decorator_list, *node.args.defaults]
            outer += [d for d in node.args.kw_defaults if d is not None]
            children = [(c, prefix, cell) for c in outer]
            children += [(s, path + ".", own) for s in node.body]
        elif isinstance(node, ast.ClassDef):
            path = prefix + node.name
            outer = [*node.decorator_list, *node.bases, *(k.value for k in node.keywords)]
            children = [(c, prefix, cell) for c in outer]
            # a class body is no function; its (and its methods') path keeps the class name
            children += [(s, path + ".", None) for s in node.body]
        else:
            if cell is not None:
                cell[0] += _own_cost(node)
            children = [(c, prefix, cell) for c in ast.iter_child_nodes(node)]
        stack.extend(reversed(children))
    return tuple(FunctionInfo(p, c[0], a, b) for p, c, a, b in found)


def changes(
    old: Sequence[FunctionInfo],
    new: Sequence[FunctionInfo],
    *,
    min_increase: int,
    warn: int,
) -> tuple[Change, ...]:
    """The functions of ``new`` worth a badge: paired with ``old`` by path, the complexity
    rose by at least ``min_increase``; or without a counterpart, at least ``warn`` (0: new
    functions are never reported). ``min_increase`` 0 switches everything off; a fall is
    never reported."""
    if min_increase <= 0:
        return ()
    before = {f.name: f for f in old}
    out: list[Change] = []
    for f in new:
        was = before.get(f.name)
        span = (f.first, f.last)
        if was is None:
            if warn > 0 and f.complexity >= warn:
                out.append(Change(f.name, None, f.complexity, None, span))
        elif f.complexity - was.complexity >= min_increase:
            out.append(Change(f.name, was.complexity, f.complexity, (was.first, was.last), span))
    return tuple(out)


def _overlaps(rng: tuple[int, int] | None, span: tuple[int, int] | None) -> bool:
    return rng is not None and span is not None and rng[0] <= span[1] and span[0] <= rng[1]


def first_hunks(found: Sequence[Change], hunks: Sequence[HunkFacts]) -> dict[int, list[Change]]:
    """Each change under the first hunk that touches the function (by the new side's lines
    and, for a paired function, the old side's); a change no hunk touches is dropped."""
    by_hunk: dict[int, list[Change]] = {}
    for ch in found:
        for h in hunks:
            if _overlaps(h.new_lines, ch.new_span) or _overlaps(h.old_lines, ch.old_span):
                by_hunk.setdefault(h.index, []).append(ch)
                break
    return by_hunk


def _short(name: str) -> str:
    return name if len(name) <= NAME_CHARS else "…" + name[-(NAME_CHARS - 1) :]


def tooltip(group: Sequence[Change]) -> str:
    listed = "; ".join(c.text() for c in group[:MAX_LISTED])
    more = f"; +{len(group) - MAX_LISTED} more" if len(group) > MAX_LISTED else ""
    return f"Cyclomatic complexity: {listed}{more}. A heuristic; a renamed function counts as new."


def hunk_annotations(found: Sequence[Change], hunks: Sequence[HunkFacts]) -> list[HunkAnnotation]:
    """One badge per hunk that is the first to touch a function in ``found``: the worst one
    (largest rise, then the largest value, then the name) as the text, all in the tooltip."""
    result: list[HunkAnnotation] = []
    for index, group in sorted(first_hunks(found, hunks).items()):
        ordered = sorted(group, key=lambda c: (-c.delta, -c.new, c.name))
        worst = ordered[0]
        text = f"{_short(worst.name)}: {'new' if worst.old is None else worst.old} → {worst.new}"
        if imitates_reviewed(text):  # a function named ``mark_reviewed``: the page drops it
            text = f"complexity: {'new' if worst.old is None else worst.old} → {worst.new}"
        if len(ordered) > 1:
            text += f" (+{len(ordered) - 1})"
        result.append(HunkAnnotation(index, badges=(Badge(BADGE_KIND, text, tooltip(ordered)),)))
    return result
