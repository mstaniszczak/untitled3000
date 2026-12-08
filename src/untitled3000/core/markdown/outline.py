"""Markdown headings as an outline (Outline pane, Goto Anything ``@``).

Headings nest by level (an ``###`` under the previous ``##``); a heading's range runs to the
line before the next heading of the same or a higher level. Positions are UTF-8
``(line, byte column)`` like every other symbol (``core.symbols``).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from untitled3000.core.lines import content_lines
from untitled3000.core.markdown.render import Heading, headings
from untitled3000.core.symbols import Symbol, SymbolKind
from untitled3000.core.textpos import Pos, Span

KIND = int(SymbolKind.STRING)  # what VS Code shows for Markdown headings


@dataclass
class _Node:
    heading: Heading
    end_line: int
    children: list[_Node] = field(default_factory=list)


def markdown_outline(text: str) -> list[Symbol]:
    found = headings(text)
    lines = content_lines(text) or [""]
    widths = [len(line.encode("utf-8")) for line in lines]
    last = len(lines) - 1

    def width(line: int) -> int:
        return widths[line] if 0 <= line < len(widths) else 0

    roots: list[_Node] = []
    stack: list[_Node] = []
    for h in found:
        while stack and stack[-1].heading.level >= h.level:
            stack.pop().end_line = max(0, h.line - 1)
        node = _Node(h, last)
        (stack[-1].children if stack else roots).append(node)
        stack.append(node)

    def freeze(node: _Node, container: str) -> Symbol:
        h = node.heading
        sel = Span(Pos(h.line, 0), Pos(h.line, width(h.line)))
        end = max(h.line, node.end_line)
        name = h.text or "(empty heading)"
        qualified = f"{container}.{name}" if container else name
        return Symbol(
            name=name,
            kind=KIND,
            range=Span(Pos(h.line, 0), Pos(end, width(end))),
            selection_range=sel,
            detail="#" * h.level,
            container=container,
            children=tuple(freeze(c, qualified) for c in node.children),
        )

    return [freeze(n, "") for n in roots]
