"""A plugin's outline (``ctx.outline_provider``, API 1.9.0) → :class:`~core.symbols.Symbol`.

Plugins give *character* offsets into the text; our symbols carry UTF-8 ``(line, byte
column)`` positions (:mod:`core.textpos`). :func:`outline_symbols` converts a whole tree in
one linear pass over the text: the offsets of all items are sorted once, then a single
sweep walks the text line by line (CRLF, CR and LF end lines, as in the editor) and counts
bytes between consecutive offsets — never a scan per item. The tree is walked iteratively
(a hostile outline cannot hit the recursion limit); its size and depth are capped.

Items are read by attribute (``api.OutlineItem``); wx-free and without importing the API.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from untitled3000.core.symbols import Symbol, SymbolKind, _Node
from untitled3000.core.textpos import Pos, Span

log = logging.getLogger(__name__)

MAX_OUTLINE_ITEMS = 20_000  # items used from one answer; the rest is dropped
MAX_OUTLINE_DEPTH = 64  # levels of nesting used; deeper items are dropped

# ``api.OUTLINE_KINDS`` → LSP SymbolKind (a test keeps the two lists equal)
OUTLINE_KIND_MAP: dict[str, SymbolKind] = {
    "module": SymbolKind.MODULE,
    "namespace": SymbolKind.NAMESPACE,
    "package": SymbolKind.PACKAGE,
    "class": SymbolKind.CLASS,
    "interface": SymbolKind.INTERFACE,
    "trait": SymbolKind.INTERFACE,
    "enum": SymbolKind.ENUM,
    "enum_member": SymbolKind.ENUM_MEMBER,
    "struct": SymbolKind.STRUCT,
    "method": SymbolKind.METHOD,
    "constructor": SymbolKind.CONSTRUCTOR,
    "function": SymbolKind.FUNCTION,
    "property": SymbolKind.PROPERTY,
    "field": SymbolKind.FIELD,
    "variable": SymbolKind.VARIABLE,
    "constant": SymbolKind.CONSTANT,
    "event": SymbolKind.EVENT,
    "type_parameter": SymbolKind.TYPE_PARAMETER,
    "key": SymbolKind.KEY,
    "string": SymbolKind.STRING,
    "array": SymbolKind.ARRAY,
    "object": SymbolKind.OBJECT,
}
VISIBILITIES = frozenset({"", "public", "protected", "private"})

_LINE_BREAK = re.compile(r"\r\n|\r|\n")


@dataclass(frozen=True, slots=True)
class OutlineResult:
    symbols: list[Symbol]
    capped: str = ""  # why items were dropped ("" when none were)


def _int(what: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"OutlineItem.{what} must be an int, not {value!r}")
    return value


def _str(what: str, value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"OutlineItem.{what} must be a str, not {type(value).__name__}")
    return value


class _Positions:
    """``(line, byte column)`` of character offsets, asked in ascending order (one sweep)."""

    def __init__(self, text: str) -> None:
        self.text = text
        starts = [0]
        ends: list[int] = []
        for m in _LINE_BREAK.finditer(text):
            ends.append(m.start())
            starts.append(m.end())
        ends.append(len(text))
        self.starts, self.ends = starts, ends

    def resolve(self, offsets: Sequence[int]) -> dict[int, Pos]:
        """``offsets`` (any order, clamped into the text) → their positions."""
        text, starts, ends = self.text, self.starts, self.ends
        out: dict[int, Pos] = {}
        size = len(text)
        line = 0
        anchor = 0  # char offset whose byte column is ``col`` on line ``line``
        col = 0
        for off in sorted({min(max(o, 0), size) for o in offsets}):
            moved = False
            while line + 1 < len(starts) and starts[line + 1] <= off:
                line += 1
                moved = True
            if moved:
                anchor, col = starts[line], 0
            here = min(off, ends[line])  # inside a CRLF: the end of the line
            if here > anchor:
                col += len(text[anchor:here].encode("utf-8", "surrogatepass"))
                anchor = here
            out[off] = Pos(line, col)
        return out


def outline_symbols(
    text: str,
    items: Sequence[Any],
    *,
    max_items: int = MAX_OUTLINE_ITEMS,
    max_depth: int = MAX_OUTLINE_DEPTH,
) -> OutlineResult:
    """Convert a plugin's outline ``items`` (``api.OutlineItem`` tree) of ``text`` into a
    symbol tree sorted by position. ``TypeError`` (the reason) when an item has a wrong
    type; offsets out of range are clamped; more than ``max_items`` items or levels deeper
    than ``max_depth`` are dropped (``OutlineResult.capped`` says so)."""
    # 1. walk the tree (pre-order, iterative), checking and capping
    flat: list[tuple[Any, int]] = []  # (item, index of the parent in ``flat`` or -1)
    capped = ""
    pending: list[tuple[Any, int, int]] = [(it, -1, 0) for it in reversed(items)]  # + depth
    while pending:
        item, parent, depth = pending.pop()
        if depth >= max_depth:
            capped = f"nesting deeper than {max_depth} levels"
            continue
        if len(flat) >= max_items:
            capped = f"more than {max_items} items"
            break
        _check_item(item)
        flat.append((item, parent))
        kids = getattr(item, "children", ())
        if kids:
            if isinstance(kids, str | bytes) or not isinstance(kids, Sequence):
                raise TypeError(f"OutlineItem.children must be a list, not {type(kids).__name__}")
            here = len(flat) - 1
            room = max(0, max_items - len(flat) - len(pending))  # never queue more than fits
            if len(kids) > room:
                capped = f"more than {max_items} items"
                kids = kids[:room]
            pending.extend((k, here, depth + 1) for k in reversed(kids))
    # 2. positions: one sorted sweep over all the offsets
    offsets: list[int] = []
    for it, _ in flat:
        offsets += (it.start, it.end, it.name_start, it.name_end)
    pos = _Positions(text).resolve(offsets)
    size = len(text)

    def clamp(o: int) -> int:
        return min(max(o, 0), size)

    # 3. nodes, linked to their parents
    nodes: list[_Node] = []
    roots: list[_Node] = []
    for it, parent in flat:
        a, b = clamp(it.start), clamp(it.end)
        na, nb = clamp(it.name_start), clamp(it.name_end)
        b, nb = max(a, b), max(na, nb)
        node = _Node(
            it.name,
            int(OUTLINE_KIND_MAP[it.kind]),
            Span(pos[a], pos[b]),
            Span(pos[na], pos[nb]),
            it.detail,
            "",
            False,
            it.visibility,
        )
        nodes.append(node)
        (roots if parent < 0 else nodes[parent].children).append(node)
    roots.sort(key=lambda n: n.rng.start)
    if capped:
        log.info("plugin outline capped: %s", capped)
    return OutlineResult([n.freeze("") for n in roots], capped)


def _check_item(item: Any) -> None:
    _str("name", getattr(item, "name", None))
    kind = getattr(item, "kind", None)
    if kind not in OUTLINE_KIND_MAP:
        raise TypeError(f"OutlineItem.kind {kind!r} is not one of api.OUTLINE_KINDS")
    for what in ("start", "end", "name_start", "name_end"):
        _int(what, getattr(item, what, None))
    _str("detail", getattr(item, "detail", None))
    if getattr(item, "visibility", None) not in VISIBILITIES:
        raise TypeError(f"OutlineItem.visibility {item.visibility!r} is not a visibility")
