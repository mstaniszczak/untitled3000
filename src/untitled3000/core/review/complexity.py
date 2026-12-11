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

A function is named by its path, ``Class.method`` / ``outer.inner``. A path that occurs
the same number of times on both sides is paired in source order (a property's getter and
setter, ``@overload`` variants); when the count differs the path is skipped (which one was
added or removed is a guess), except a path that exists only on the new side: one function
is new, several are reported as the worst one. A renamed function is therefore a new one.

The walk is iterative (no recursion limit) and checks ``cancel`` now and then.
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass

from untitled3000.core.review.annotations import (
    MAX_TOOLTIP,
    Badge,
    HunkAnnotation,
    HunkFacts,
    imitates_reviewed,
    utf16_len,
)
from untitled3000.core.semantic_diff.model import CancelCheck, check
from untitled3000.core.semantic_diff.python import MAX_AST_CHARS, PARSE_NAME, normalise_newlines

BADGE_KIND = "complexity"
#: defaults of ``review.complexity_min_increase`` / ``review.complexity_warn``
DEFAULT_MIN_INCREASE = 3
DEFAULT_WARN = 10
#: the longest function name in a badge's text; functions listed in a tooltip
NAME_CHARS = 24
MAX_LISTED = 8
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

    def text(self, name: str | None = None) -> str:
        return f"{name or self.name}: {'new' if self.old is None else self.old} → {self.new}"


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
    never reported. A path occurring equally often on both sides is paired in order; one
    occurring a different number of times on both is skipped; one only on the new side is
    new (several definitions: the most complex one)."""
    if min_increase <= 0:
        return ()
    before: dict[str, list[FunctionInfo]] = {}
    for f in old:
        before.setdefault(f.name, []).append(f)
    after: dict[str, list[FunctionInfo]] = {}
    for f in new:
        after.setdefault(f.name, []).append(f)
    out: list[Change] = []
    for name, now in after.items():
        was = before.get(name)
        if was is None:
            best = max(now, key=lambda f: f.complexity)
            if warn > 0 and best.complexity >= warn:
                out.append(Change(name, None, best.complexity, None, (best.first, best.last)))
        elif len(was) == len(now):
            for w, f in zip(was, now, strict=True):
                if f.complexity - w.complexity >= min_increase:
                    out.append(
                        Change(
                            name, w.complexity, f.complexity, (w.first, w.last), (f.first, f.last)
                        )
                    )
    return tuple(out)


def _owners(lines: Sequence[int], funcs: Sequence[FunctionInfo]) -> set[tuple[int, int]]:
    """The spans of the innermost function holding each of ``lines`` (none for a line outside
    every function)."""
    spans = sorted(((f.first, f.last) for f in funcs), key=lambda r: r[1] - r[0])
    owners: set[tuple[int, int]] = set()
    for line in lines:
        for span in spans:  # smallest first: the innermost
            if span[0] <= line <= span[1]:
                owners.add(span)
                break
    return owners


def _inside(lines: Sequence[int], span: tuple[int, int] | None) -> bool:
    return span is not None and any(span[0] <= n <= span[1] for n in lines)


def first_hunks(
    found: Sequence[Change],
    hunks: Sequence[HunkFacts],
    old: Sequence[FunctionInfo],
    new: Sequence[FunctionInfo],
) -> dict[int, list[Change]]:
    """Each change under the first hunk that touches the function. Only the lines a hunk
    really changed count (``added_at`` on the new side, ``removed_at`` on the old), never its
    context; a changed line belongs to the innermost function holding it, so a change inside
    a nested function does not touch the outer one. When no hunk owns a function that way,
    the first with a changed line anywhere in its span (nested functions included) gets it;
    a change no hunk touches is dropped."""
    owned = [(h, _owners(h.added_at, new), _owners(h.removed_at, old)) for h in hunks]
    by_hunk: dict[int, list[Change]] = {}
    for ch in found:
        hit = next(
            (
                h
                for h, on, oo in owned
                if ch.new_span in on or (ch.old_span is not None and ch.old_span in oo)
            ),
            None,
        )
        if hit is None:
            hit = next(
                (
                    h
                    for h in hunks
                    if _inside(h.added_at, ch.new_span) or _inside(h.removed_at, ch.old_span)
                ),
                None,
            )
        if hit is not None:
            by_hunk.setdefault(hit.index, []).append(ch)
    return by_hunk


def _short(name: str, limit: int = NAME_CHARS) -> str:
    return name if len(name) <= limit else "…" + name[-(limit - 1) :]


_TIP_HEAD = "Cyclomatic complexity: "
_TIP_TAIL = ". A heuristic; a renamed function counts as new."


def tooltip(group: Sequence[Change]) -> str:
    """The functions as many as fit in ``MAX_TOOLTIP`` (the closing sentence stays), then
    "+N more"."""
    room = MAX_TOOLTIP - utf16_len(_TIP_HEAD) - utf16_len(_TIP_TAIL) - 12  # "; +NN more"
    parts: list[str] = []
    used = 0
    for c in group[:MAX_LISTED]:
        text = c.text(_short(c.name, 40))
        cost = utf16_len(text) + (2 if parts else 0)
        if used + cost > room:
            break
        parts.append(text)
        used += cost
    rest = len(group) - len(parts)
    more = f"; +{rest} more" if rest else ""
    return f"{_TIP_HEAD}{'; '.join(parts)}{more}{_TIP_TAIL}"


def hunk_annotations(
    found: Sequence[Change],
    hunks: Sequence[HunkFacts],
    old: Sequence[FunctionInfo],
    new: Sequence[FunctionInfo],
) -> list[HunkAnnotation]:
    """One badge per hunk that is the first to touch a function in ``found``: the worst one
    (largest rise, then the largest value, then the name) as the text, all in the tooltip."""
    result: list[HunkAnnotation] = []
    for index, group in sorted(first_hunks(found, hunks, old, new).items()):
        ordered = sorted(group, key=lambda c: (-c.delta, -c.new, c.name))
        worst = ordered[0]
        text = f"{_short(worst.name)}: {'new' if worst.old is None else worst.old} → {worst.new}"
        if imitates_reviewed(text):  # a function named ``mark_reviewed``: the page drops it
            text = f"complexity: {'new' if worst.old is None else worst.old} → {worst.new}"
        if len(ordered) > 1:
            text += f" (+{len(ordered) - 1})"
        result.append(HunkAnnotation(index, badges=(Badge(BADGE_KIND, text, tooltip(ordered)),)))
    return result
