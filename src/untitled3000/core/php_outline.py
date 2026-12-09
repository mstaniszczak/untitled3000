"""PHP outline without a language server (Outline pane, Goto Anything ``@``).

What a JetBrains "Structure" view shows of a PHP file: classes, interfaces, traits and
enums with their constants, properties (promoted constructor parameters included), enum
cases and methods, plus top-level functions and constants. Members carry their
visibility (:attr:`Symbol.visibility`; no modifier = ``public``) and a JetBrains-style
detail that the Outline pane appends to the name:

* methods / functions: ``(request: Request, id: int): Response``
* properties: ``: ?Foo``, constants: ``: string = 'value'`` (long values cut), enum cases
  ``= 'value'``

Used instead of the server's ``documentSymbol`` for PHP (``ui/symbol_source.py``): the
servers (intelephense, phpactor) report neither visibility nor signatures, and this works
before a server is installed or has indexed the project.

How: a small tokenizer (HTML outside ``<?php … ?>`` skipped; comments, strings,
heredoc / nowdoc and attributes ``#[…]`` handled) and a recursive scan of declarations;
function bodies are skipped by brace matching, so nothing inside a method shows up. Broken
code (an unclosed brace while typing) still gives an outline: whatever was found so far,
ranges running to the end of the text. Positions are UTF-8 ``(line, byte column)``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TypeIs

from untitled3000.core.symbols import Symbol, SymbolKind
from untitled3000.core.textpos import LineIndex, Span

VALUE_MAX = 30  # characters of a constant's value shown in its detail

# token kinds
_ID, _VAR, _STR, _NUM, _OP = range(5)

_NAME = rb"[A-Za-z_\x80-\xff][\w\x80-\xff]*"
_TOKEN = re.compile(
    rb"""
    (?P<ws>\s+)
  | (?P<lc>(?://|\#(?!\[))[^\r\n?]*(?:\?(?!>)[^\r\n?]*)*)
  | (?P<bc>/\*.*?(?:\*/|\Z))
  | (?P<close>\?>)
  | (?P<quote>['"`])
  | (?P<heredoc><<<[ \t]*(?P<hq>['"]?)(?P<hid>"""
    + _NAME
    + rb""")(?P=hq)[ \t]*\r?\n)
  | (?P<var>\$"""
    + _NAME
    + rb""")
  | (?P<id>\\?"""
    + _NAME
    + rb"""(?:\\"""
    + _NAME
    + rb""")*)
  | (?P<num>\d[\w.]*)
  | (?P<attr>\#\[)
  | (?P<op>::|\?->|->|=>|\.\.\.|.)
    """,
    re.X | re.S,
)

_CLASS_KINDS = {
    b"class": SymbolKind.CLASS,
    b"interface": SymbolKind.INTERFACE,
    b"trait": SymbolKind.CLASS,
    b"enum": SymbolKind.ENUM,
}
_CLASS_MODIFIERS = {b"abstract", b"final", b"readonly"}
_MEMBER_MODIFIERS = {
    b"public",
    b"protected",
    b"private",
    b"static",
    b"readonly",
    b"abstract",
    b"final",
    b"var",
}
_VISIBILITY = {b"public": "public", b"protected": "protected", b"private": "private"}
_OPEN = {b"(": b")", b"[": b"]", b"{": b"}", b"#[": b"]"}


@dataclass(slots=True)
class _Tok:
    kind: int
    text: bytes
    start: int
    end: int


def _string_end(src: bytes, i: int, quote: int) -> int:
    """End of a quoted string whose opening quote is at ``i - 1``. Double quotes and
    backticks interpolate: quotes inside ``{$…}`` do not end the string."""
    n = len(src)
    depth = 0
    interpolates = quote != 39  # '
    while i < n:
        c = src[i]
        if c == 92:  # backslash
            i += 2
            continue
        if depth == 0:
            if c == quote:
                return i + 1
            if interpolates and c == 123 and i + 1 < n and src[i + 1] == 36:  # {$
                depth = 1
                i += 2
                continue
        elif c == 123:
            depth += 1
        elif c == 125:
            depth -= 1
        elif c in (34, 39):  # a string inside the interpolation
            i = _string_end(src, i + 1, c)
            continue
        i += 1
    return n


def _tokens(src: bytes) -> list[_Tok]:
    toks: list[_Tok] = []
    n = len(src)
    i = 0
    while i < n:
        j = src.find(b"<?", i)  # HTML until the next PHP tag
        if j < 0:
            break
        if src[j : j + 5].lower() == b"<?php":
            i = j + 5
        elif src.startswith(b"<?=", j):
            i = j + 3
        else:
            i = j + 2
        i = _php_tokens(src, i, toks)
    return toks


def _php_tokens(src: bytes, i: int, toks: list[_Tok]) -> int:
    """Tokens from ``i`` to the closing ``?>`` (or the end); returns where HTML resumes."""
    n = len(src)
    match = _TOKEN.match
    while i < n:
        m = match(src, i)
        if m is None:  # pragma: no cover - the last alternative matches any byte
            i += 1
            continue
        kind = m.lastgroup
        end = m.end()
        if kind in ("ws", "lc", "bc"):
            pass
        elif kind == "close":
            toks.append(_Tok(_OP, b";", i, end))  # ?> ends a statement
            return end
        elif kind == "quote":
            end = _string_end(src, end, src[i])
            toks.append(_Tok(_STR, src[i:end], i, end))
        elif kind == "heredoc":
            ident = re.escape(m.group("hid"))
            close = re.compile(rb"^[ \t]*" + ident + rb"(?![\w\x80-\xff])", re.M).search(src, end)
            end = close.end() if close is not None else n
            toks.append(_Tok(_STR, src[i:end], i, end))
        elif kind == "var":
            toks.append(_Tok(_VAR, m.group(), i, end))
        elif kind == "id":
            toks.append(_Tok(_ID, m.group(), i, end))
        elif kind == "num":
            toks.append(_Tok(_NUM, m.group(), i, end))
        else:  # attr, op
            toks.append(_Tok(_OP, m.group(), i, end))
        i = end
    return n


@dataclass
class _Node:
    name: str
    kind: int
    start: int
    end: int
    sel_start: int
    sel_end: int
    detail: str = ""
    visibility: str = ""
    children: list[_Node] = field(default_factory=list)


class _Parser:
    def __init__(self, src: bytes) -> None:
        self.src = src
        self.toks = _tokens(src)
        self.p = 0

    # -- token helpers --------------------------------------------------------------------
    def peek(self, ahead: int = 0) -> _Tok | None:
        i = self.p + ahead
        return self.toks[i] if i < len(self.toks) else None

    def is_op(self, t: _Tok | None, text: bytes) -> TypeIs[_Tok]:
        return t is not None and t.kind == _OP and t.text == text

    def word(self, t: _Tok | None) -> bytes:
        return t.text.lower() if t is not None and t.kind == _ID else b""

    def prev_text(self) -> bytes:
        return self.toks[self.p - 1].text.lower() if self.p > 0 else b""

    def end_of_text(self) -> int:
        return len(self.src)

    def skip_group(self) -> int:
        """At an opening bracket: skip past its match; returns the end offset."""
        closing: list[bytes] = []
        end = self.end_of_text()
        while (t := self.peek()) is not None:
            self.p += 1
            if t.kind == _OP:
                if t.text in _OPEN:
                    closing.append(_OPEN[t.text])
                elif closing and t.text == closing[-1]:
                    closing.pop()
                    if not closing:
                        return t.end
                elif t.text == b"}" and b"}" in closing:  # unbalanced: resynchronise
                    while closing and closing[-1] != b"}":
                        closing.pop()
                    closing.pop()
                    if not closing:
                        return t.end
        return end

    def skip_expression(self) -> tuple[int, int]:
        """Up to (not past) a ``,`` / ``;`` / closing bracket at depth 0: the text span."""
        first = self.peek()
        start = first.start if first is not None else self.end_of_text()
        end = start
        while (t := self.peek()) is not None:
            if t.kind == _OP and t.text in (b",", b";", b")", b"]", b"}"):
                break
            if t.kind == _OP and t.text in _OPEN:
                end = self.skip_group()
                continue
            self.p += 1
            end = t.end
        return start, end

    def skip_statement(self) -> int:
        """Past the next ``;`` at depth 0, or past a ``{…}`` group that ends the statement
        (``use A, B { … }``); returns the end offset."""
        while (t := self.peek()) is not None:
            if t.kind == _OP and t.text in _OPEN:
                end = self.skip_group()
                if t.text == b"{":
                    nxt = self.peek()
                    if self.is_op(nxt, b";"):
                        self.p += 1
                        return nxt.end
                    if nxt is None or nxt.text != b",":
                        return end
                continue
            if t.kind == _OP and t.text == b"}":
                return t.start  # the enclosing block ends: leave it to the caller
            self.p += 1
            if t.kind == _OP and t.text == b";":
                return t.end
        return self.end_of_text()

    def type_text(self, stop: set[bytes]) -> str:
        """Tokens of a type until one of ``stop`` (op texts) or a variable: ``?int``,
        ``int|null``, ``(A&B)|null``."""
        parts: list[bytes] = []
        while (t := self.peek()) is not None:
            if t.kind == _VAR or (t.kind == _OP and t.text in stop):
                break
            if t.kind == _OP and t.text == b"&" and self._by_ref_ahead():
                break
            parts.append(t.text)
            self.p += 1
        return b"".join(parts).decode("utf-8", "replace")

    def _by_ref_ahead(self) -> bool:
        """``&`` followed by ``$x`` or ``...$x``: a by-reference parameter, not ``A&B``."""
        nxt = self.peek(1)
        return nxt is not None and (nxt.kind == _VAR or self.is_op(nxt, b"..."))

    # -- declarations ---------------------------------------------------------------------
    def parse(self) -> list[_Node]:
        return self.scope(nested=False)

    def scope(self, *, nested: bool) -> list[_Node]:
        """Top level, namespace blocks and other blocks outside classes and functions."""
        out: list[_Node] = []
        start: int | None = None  # first attribute / modifier of the coming declaration
        while (t := self.peek()) is not None:
            w = self.word(t)
            if t.kind == _OP and t.text == b"}":
                self.p += 1
                if nested:
                    return out
                start = None
                continue
            if t.kind == _OP and t.text == b"{":
                self.p += 1
                out += self.scope(nested=True)
                start = None
                continue
            if t.kind == _OP and t.text == b"#[":
                start = t.start if start is None else start
                self.skip_group()
                continue
            if w in _CLASS_MODIFIERS:
                start = t.start if start is None else start
                self.p += 1
                continue
            if w in _CLASS_KINDS and self._class_ahead():
                out.append(self.class_like(t.start if start is None else start))
                start = None
                continue
            if w == b"function" and self._named_function_ahead():
                node, _ = self.function(t.start if start is None else start, "", in_class=False)
                out.append(node)
                start = None
                continue
            if w == b"const" and self.prev_text() not in (b"::", b"->"):
                out += self.constants(t.start if start is None else start, "")
                start = None
                continue
            if w == b"use" and self.prev_text() in (b"", b";", b"{", b"}"):
                self.p += 1
                self.skip_statement()
                start = None
                continue
            self.p += 1
            start = None
        return out

    def _class_ahead(self) -> bool:
        if self.prev_text() in (b"::", b"->", b"?->", b"new", b"$"):
            return False
        name = self.peek(1)
        if name is None or name.kind != _ID:
            return False
        after = self.peek(2)
        if self.word(self.peek()) == b"enum":  # also a plain identifier: enum(…)
            return after is not None and (
                self.is_op(after, b"{")
                or self.is_op(after, b":")
                or self.word(after) == b"implements"
            )
        return True

    def _named_function_ahead(self) -> bool:
        if self.prev_text() in (b"::", b"->", b"?->"):
            return False
        i = 1
        if self.is_op(self.peek(i), b"&"):
            i += 1
        name = self.peek(i)
        return name is not None and name.kind == _ID and self.is_op(self.peek(i + 1), b"(")

    def class_like(self, start: int) -> _Node:
        kw = self.peek()
        assert kw is not None
        kind = _CLASS_KINDS[kw.text.lower()]
        self.p += 1
        name = self.peek()
        assert name is not None  # _class_ahead saw it
        self.p += 1
        node = _Node(
            name.text.decode("utf-8", "replace"), kind, start, name.end, name.start, name.end
        )
        while (t := self.peek()) is not None and not (
            t.kind == _OP and t.text in (b"{", b";", b"}")
        ):
            self.p += 1
            node.end = t.end
        t = self.peek()
        if self.is_op(t, b"{"):
            self.p += 1
            node.children, node.end = self.class_body(kind)
        elif self.is_op(t, b";"):
            self.p += 1
            node.end = t.end
        return node

    def class_body(self, kind: int) -> tuple[list[_Node], int]:
        out: list[_Node] = []
        mods: list[bytes] = []
        start: int | None = None

        def reset() -> None:
            nonlocal start
            mods.clear()
            start = None

        while (t := self.peek()) is not None:
            w = self.word(t)
            if t.kind == _OP and t.text == b"}":
                self.p += 1
                return out, t.end
            if t.kind == _OP and t.text == b"#[":
                start = t.start if start is None else start
                self.skip_group()
                continue
            if w in _MEMBER_MODIFIERS:
                start = t.start if start is None else start
                mods.append(w)
                self.p += 1
                continue
            begin = t.start if start is None else start
            visibility = next((_VISIBILITY[m] for m in mods if m in _VISIBILITY), "public")
            if w == b"use":
                self.p += 1
                self.skip_statement()
            elif w == b"case" and kind == SymbolKind.ENUM:
                out.append(self.enum_case(begin))
            elif w == b"const":
                out += self.constants(begin, visibility)
            elif w == b"function":
                node, promoted = self.function(begin, visibility, in_class=True)
                out += promoted
                out.append(node)
            elif t.kind == _VAR or t.kind == _ID or (t.kind == _OP and t.text in (b"?", b"(")):
                out += self.properties(begin, visibility)
            elif t.kind == _OP and t.text == b"{":
                self.skip_group()
            else:
                self.p += 1
            reset()
        return out, self.end_of_text()

    def enum_case(self, start: int) -> _Node:
        self.p += 1  # case
        name = self.peek()
        if name is None or name.kind != _ID:
            return _Node("", SymbolKind.ENUM_MEMBER, start, start, start, start)
        self.p += 1
        node = _Node(
            name.text.decode("utf-8", "replace"),
            SymbolKind.ENUM_MEMBER,
            start,
            name.end,
            name.start,
            name.end,
        )
        if self.is_op(self.peek(), b"="):
            self.p += 1
            a, b = self.skip_expression()
            node.detail = " = " + self._value(a, b)
            node.end = b
        node.end = self._end_statement(node.end)
        return node

    def constants(self, start: int, visibility: str) -> list[_Node]:
        """``const [type] A = 1, B = 2;`` (typed class constants: PHP 8.3)."""
        self.p += 1  # const
        out: list[_Node] = []
        while True:
            before: list[_Tok] = []
            while (t := self.peek()) is not None and not (
                t.kind == _OP and t.text in (b"=", b";", b",", b"}")
            ):
                before.append(t)
                self.p += 1
            if not before:
                break
            name = before[-1]
            ctype = b"".join(x.text for x in before[:-1]).decode("utf-8", "replace")
            node = _Node(
                name.text.decode("utf-8", "replace"),
                SymbolKind.CONSTANT,
                start,
                name.end,
                name.start,
                name.end,
                visibility=visibility,
            )
            detail = f": {ctype}" if ctype else ""
            if self.is_op(self.peek(), b"="):
                self.p += 1
                a, b = self.skip_expression()
                detail += " = " + self._value(a, b)
                node.end = b
            node.detail = detail
            out.append(node)
            if self.is_op(self.peek(), b","):
                self.p += 1
                nxt = self.peek()
                start = nxt.start if nxt is not None else node.end
                continue
            break
        end = self._end_statement(out[-1].end if out else start)
        if out:
            out[-1].end = end
        return out

    def properties(self, start: int, visibility: str) -> list[_Node]:
        """``[type] $a [= 1], $b;`` or one with property hooks ``$a { get => …; }``."""
        ptype = self.type_text({b";", b"=", b",", b"{", b"}"})
        out: list[_Node] = []
        while (t := self.peek()) is not None and t.kind == _VAR:
            self.p += 1
            node = _Node(
                t.text[1:].decode("utf-8", "replace"),
                SymbolKind.PROPERTY,
                start,
                t.end,
                t.start,
                t.end,
                f": {ptype}" if ptype else "",
                visibility,
            )
            out.append(node)
            if self.is_op(self.peek(), b"="):
                self.p += 1
                _, node.end = self.skip_expression()
            if self.is_op(self.peek(), b"{"):  # property hooks
                node.end = self.skip_group()
                return out
            if self.is_op(self.peek(), b","):
                self.p += 1
                nxt = self.peek()
                start = nxt.start if nxt is not None else node.end
                continue
            break
        if out:
            out[-1].end = self._end_statement(out[-1].end)
        elif self.peek() is not None and not self.is_op(self.peek(), b"}"):
            self.p += 1  # not a property after all: never stall
        return out

    def function(self, start: int, visibility: str, *, in_class: bool) -> tuple[_Node, list[_Node]]:
        """``function [&]name(params)[: type] {…}`` or ``…;`` (abstract / interface).
        Returns the node and the properties its parameters promote (``__construct``)."""
        self.p += 1  # function
        if self.is_op(self.peek(), b"&"):
            self.p += 1
        name = self.peek()
        if name is None or name.kind != _ID:
            # ``function`` with no name yet (being typed, or a closure in a class body):
            # nothing to list; the name is empty, so the outline leaves it out
            for opener in (b"(", b"{"):  # … and its parameters / body are not members
                if self.is_op(self.peek(), opener):
                    self.skip_group()
            return _Node("", SymbolKind.FUNCTION, start, start, start, start), []
        self.p += 1
        text = name.text.decode("utf-8", "replace")
        kind = SymbolKind.METHOD if in_class else SymbolKind.FUNCTION
        if in_class and text.lower() == "__construct":
            kind = SymbolKind.CONSTRUCTOR
        node = _Node(text, kind, start, name.end, name.start, name.end, visibility=visibility)
        params: list[str] = []
        promoted: list[_Node] = []
        if self.is_op(self.peek(), b"("):
            self.p += 1
            params, promoted, node.end = self.parameters(in_class)
        ret = ""
        if self.is_op(self.peek(), b":"):
            self.p += 1
            ret = self.type_text({b"{", b";", b"}"})
        node.detail = "(" + ", ".join(params) + ")" + (f": {ret}" if ret else "")
        t = self.peek()
        if self.is_op(t, b"{"):
            node.end = self.skip_group()
        elif self.is_op(t, b";"):
            self.p += 1
            node.end = t.end
        if kind != SymbolKind.CONSTRUCTOR:
            promoted = []
        return node, promoted

    def parameters(self, in_class: bool) -> tuple[list[str], list[_Node], int]:
        """After ``(``: the parameters up to the matching ``)``."""
        out: list[str] = []
        promoted: list[_Node] = []
        end = self.end_of_text()
        while (t := self.peek()) is not None:
            if self.is_op(t, b")"):
                self.p += 1
                return out, promoted, t.end
            if t.kind == _OP and t.text in (b"{", b";", b"}"):
                return out, promoted, t.start  # broken signature: stop at the body
            begin = t.start
            visibility = ""
            while (t := self.peek()) is not None:
                if self.is_op(t, b"#["):
                    self.skip_group()
                elif self.word(t) in (b"public", b"protected", b"private", b"readonly"):
                    visibility = _VISIBILITY.get(self.word(t), visibility or "public")
                    self.p += 1
                else:
                    break
            ptype = self.type_text({b",", b")", b"=", b"...", b"{", b";", b"}"})
            prefix = ""
            if self.is_op(self.peek(), b"&"):
                self.p += 1
            if self.is_op(self.peek(), b"..."):
                prefix = "..."
                self.p += 1
            var = self.peek()
            if var is not None and var.kind == _VAR:
                self.p += 1
                pname = var.text[1:].decode("utf-8", "replace")
                out.append(f"{prefix}{pname}: {ptype}" if ptype else prefix + pname)
                if visibility and in_class:
                    promoted.append(
                        _Node(
                            pname,
                            SymbolKind.PROPERTY,
                            begin,
                            var.end,
                            var.start,
                            var.end,
                            f": {ptype}" if ptype else "",
                            visibility,
                        )
                    )
            if self.is_op(self.peek(), b"="):
                self.p += 1
                self.skip_expression()
            if self.is_op(self.peek(), b","):
                self.p += 1
            elif not self.is_op(self.peek(), b")") and self.peek() is not None:
                nxt = self.peek()
                if nxt is not None and nxt.kind == _OP and nxt.text in (b"{", b";", b"}"):
                    continue
                self.p += 1  # unexpected token: never stall
        return out, promoted, end

    def _end_statement(self, end: int) -> int:
        t = self.peek()
        if self.is_op(t, b";"):
            self.p += 1
            return t.end
        return end

    def _value(self, a: int, b: int) -> str:
        text = " ".join(self.src[a:b].decode("utf-8", "replace").split())
        return text if len(text) <= VALUE_MAX else text[: VALUE_MAX - 1] + "…"


def php_outline(text: str) -> list[Symbol]:
    """Outline of a PHP file (see the module docstring)."""
    src = text.encode("utf-8", "surrogatepass")
    nodes = _Parser(src).parse()
    lines = LineIndex(src)

    def freeze(n: _Node, container: str) -> Symbol:
        qual = f"{container}.{n.name}" if container else n.name
        kids = sorted(n.children, key=lambda c: c.start)
        return Symbol(
            n.name,
            n.kind,
            Span(lines.position(n.start), lines.position(max(n.end, n.sel_end))),
            Span(lines.position(n.sel_start), lines.position(n.sel_end)),
            n.detail,
            container,
            tuple(freeze(k, qual) for k in kids if k.name),
            False,
            n.visibility,
        )

    return [freeze(n, "") for n in nodes if n.name]
