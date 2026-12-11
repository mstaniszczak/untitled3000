"""In-buffer find/replace (pure). Searches the decoded text (full Unicode semantics for
``\\w``, ``\\b`` and case folding — Polish letters included) and reports UTF-8 *byte* offsets,
which is what Scintilla uses.

* **Line ends:** regex mode searches an LF view of the text — every ``\\r\\n`` reads as one
  ``\\n`` — so ``$``, ``^``, ``.`` and ``\\s`` behave on CRLF text exactly as on LF text, and
  positions are mapped back to the real text: a match ending at a line end stops before the
  ``\\r``, a match taking the line break takes the whole ``\\r\\n``. Groups and
  :attr:`Match.text` hold the real text (CRLF kept).
* **Replacements:** a line break the *template* produces (``\\n``) becomes the buffer's line
  end (``eol``); text copied from the match by a group reference keeps its own line ends.
* **Time budget:** the pattern runs in the ``regex`` engine (``regex.V0`` = Python's ``re``
  syntax and behaviour) with a timeout, so a pattern that backtracks catastrophically raises
  :class:`FindTimeout` instead of freezing the caller. The timeout bounds one search step,
  not the whole run: thousands of quick matches are fine.
"""

from __future__ import annotations

import re
import time
from bisect import bisect_left
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

MAX_MATCHES = 100_000  # find / highlight; Replace All has no limit
STEP_TIMEOUT = 1.0  # seconds one search step may take before the pattern counts as too slow
_CHUNK = 2000  # matches per regex run before it is restarted with a fresh timeout


class FindError(ValueError):
    pass


class FindTimeout(FindError):
    """The pattern took too long (catastrophic backtracking, or the time budget ran out)."""


def _regex() -> Any:
    import regex  # third-party ``regex``: timeouts (imported on the first search)

    return regex


@dataclass(frozen=True, slots=True)
class FindQuery:
    pattern: str
    regex: bool = False
    case_sensitive: bool = False
    whole_word: bool = False

    def compile(self) -> Any:
        """The query as a compiled ``regex`` pattern (Python ``re`` syntax)."""
        if not self.pattern:
            raise FindError("empty pattern")
        rx = _regex()
        body = self.pattern if self.regex else rx.escape(self.pattern)
        if self.whole_word:
            body = rf"(?<!\w)(?:{body})(?!\w)"
        flags = rx.MULTILINE | rx.V0
        if not self.case_sensitive:
            flags |= rx.IGNORECASE
        try:
            return rx.compile(body, flags)
        except (rx.error, ValueError, OverflowError, RecursionError) as e:
            raise FindError(f"invalid regular expression: {e}") from None


@dataclass(frozen=True, slots=True)
class Match:
    start: int  # byte offsets
    end: int
    groups: tuple[str | None, ...] = ()  # the real text of each group (None: did not take part)
    text: str = ""  # the real matched text
    re_match: Any = field(default=None, compare=False, repr=False)  # the engine's match


class _LfView:
    """``text`` with every CRLF read as LF, and the position maps between the two."""

    __slots__ = ("cr", "nl", "text")

    def __init__(self, text: str) -> None:
        cr: list[int] = []  # positions of the "\r" of each CRLF in the real text
        i = text.find("\r\n")
        while i >= 0:
            cr.append(i)
            i = text.find("\r\n", i + 2)
        self.cr = cr
        self.nl = [c - k for k, c in enumerate(cr)]  # the same line ends in the LF text
        self.text = text.replace("\r\n", "\n") if cr else text

    def to_real(self, n: int) -> int:
        return n + bisect_left(self.nl, n)

    def to_lf(self, r: int) -> int:
        return r - bisect_left(self.cr, r)


def _matches(
    rx: Any, text: str, pos: int, endpos: int, *, timeout: float, deadline: float | None
) -> Iterator[Any]:
    """``rx.finditer`` with a time budget: each run gets ``timeout`` seconds (and never more
    than is left until ``deadline``) and is restarted after a chunk of matches — at the end
    of a non-empty match, where a fresh run continues exactly like the old one would."""
    while True:
        budget = timeout
        if deadline is not None:
            budget = min(budget, deadline - time.monotonic())
            if budget <= 0:
                raise FindTimeout("search took too long")
        started = time.monotonic()
        restart = None
        try:
            for n, m in enumerate(rx.finditer(text, pos, endpos, timeout=budget), 1):
                yield m
                if m.end() > m.start() and (n >= _CHUNK or time.monotonic() - started > budget / 4):
                    restart = m.end()
                    break
        except TimeoutError:
            raise FindTimeout("regular expression took too long") from None
        if restart is None:
            return
        pos = restart


def find_all(
    text: str,
    query: FindQuery,
    *,
    start: int = 0,
    end: int | None = None,
    limit: int | None = MAX_MATCHES,
    timeout: float = STEP_TIMEOUT,
    budget: float | None = None,
) -> list[Match]:
    """All matches in ``text``; ``start``/``end`` are *byte* offsets restricting the range.

    ``limit``: stop after that many matches (``None``: all of them). ``budget``: seconds
    after which the search gives up with :class:`FindTimeout`. They start once the query is
    compiled: the first search also imports the ``regex`` engine (on a cold disk longer
    than a search as you type may take), which says nothing about the pattern.
    """
    rx = query.compile()
    deadline = time.monotonic() + budget if budget is not None else None
    ascii_text = text.isascii()
    if ascii_text:
        c_start = min(start, len(text))
        c_end = len(text) if end is None else min(end, len(text))
        start = c_start
    else:
        data = text.encode("utf-8")
        end_b = len(data) if end is None else min(end, len(data))
        # translate the byte range to a character range
        c_start = len(data[:start].decode("utf-8", errors="ignore")) if start else 0
        c_end = len(data[:end_b].decode("utf-8", errors="ignore")) if end is not None else len(text)
    lf = _LfView(text) if query.regex and "\r\n" in text else None
    hay = lf.text if lf is not None else text
    pos = lf.to_lf(c_start) if lf is not None else c_start
    endpos = lf.to_lf(c_end) if lf is not None else c_end
    out: list[Match] = []
    prev_n = pos  # end of the previous match (searched text)
    prev_c, prev_b = c_start, start  # the same spot in the real text, chars and bytes
    for m in _matches(rx, hay, pos, endpos, timeout=timeout, deadline=deadline):
        ms, me = m.span()
        if ms == me and query.regex and ms == prev_n and out:
            continue  # skip repeated empty matches at the same spot
        if lf is None:
            s_c, e_c = ms, me
            mtext = m.group(0)
            groups = m.groups()
        else:
            s_c, e_c = lf.to_real(ms), lf.to_real(me)
            mtext = text[s_c:e_c]
            if e_c - s_c == me - ms:  # no line break inside: the searched text is the real one
                groups = m.groups()
            else:
                groups = tuple(
                    None if a < 0 else text[lf.to_real(a) : lf.to_real(b)]
                    for a, b in (m.span(g) for g in range(1, rx.groups + 1))
                )
        if ascii_text:
            s_b, e_b = s_c, e_c
        else:
            s_b = prev_b + len(text[prev_c:s_c].encode("utf-8"))
            e_b = s_b + len(mtext.encode("utf-8"))
        out.append(Match(s_b, e_b, groups, mtext, m))
        prev_n, prev_c, prev_b = me, e_c, e_b
        if limit is not None and len(out) >= limit:
            break
    return out


def next_match(
    matches: list[Match], pos: int, *, forward: bool = True, wrap: bool = True
) -> Match | None:
    """The first match starting after ``pos`` (forward) / ending before ``pos`` (backward)."""
    if not matches:
        return None
    if forward:
        for m in matches:
            if (m.start >= pos and m.end > pos) or m.start > pos:
                return m
        return matches[0] if wrap else None
    for m in reversed(matches):
        if m.end <= pos and m.start < pos:
            return m
    return matches[-1] if wrap else None


_DOLLAR_GROUP = re.compile(r"\$(\d+|\{\w+\})")  # $1 / ${name} → \g<1> / \g<name>


def _dollar_groups(template: str) -> str:
    return _DOLLAR_GROUP.sub(lambda g: r"\g<" + g.group(1).strip("{}") + ">", template)


_SENTINEL = 0x100000  # Supplementary Private Use Area-B: never typed into a template


class Template:
    """A replacement template prepared once for many matches.

    Regex mode supports ``\\1`` / ``\\g<name>`` (Python) and ``$1`` / ``${name}``; literal mode
    inserts the template as-is. In regex mode, line breaks the template makes become ``eol``.

    The template is expanded once by the engine itself, against a stand-in match whose groups
    are unique private-use characters; that splits it into literal text and group references,
    so every escape means exactly what it means in Python and the groups can be filled with
    the *real* text of each match (CRLF kept, see the module docstring).
    """

    def __init__(self, query: FindQuery, template: str, *, eol: str = "\n") -> None:
        self.literal: str | None = None
        self.parts: list[str | int] = []
        if not query.regex:
            self.literal = template
            return
        rx = query.compile()
        names = {i: n for n, i in rx.groupindex.items()}
        n = rx.groups
        if any(_SENTINEL <= ord(ch) <= _SENTINEL + n for ch in template):
            raise FindError("bad replacement: unsupported character in the template")
        body = chr(_SENTINEL) + "".join(
            f"(?P<{names[i]}>{chr(_SENTINEL + i)})" if i in names else f"({chr(_SENTINEL + i)})"
            for i in range(1, n + 1)
        )
        stand_in = _regex().compile(body, _regex().V0)
        m = stand_in.match("".join(chr(_SENTINEL + i) for i in range(n + 1)))
        assert m is not None
        try:
            expanded = m.expand(_dollar_groups(template))
        except (IndexError, ValueError, _regex().error) as e:
            raise FindError(f"bad replacement: {e}") from None
        lit: list[str] = []
        i = 0
        while i < len(expanded):
            k = ord(expanded[i]) - _SENTINEL
            if 0 <= k <= n:
                if lit:
                    self.parts.append(_eol("".join(lit), eol))
                    lit = []
                self.parts.append(k)
                i += n + 1 if k == 0 else 1  # group 0 = every stand-in character
            else:
                lit.append(expanded[i])
                i += 1
        if lit:
            self.parts.append(_eol("".join(lit), eol))

    def expand(self, m: Match) -> str:
        if self.literal is not None:
            return self.literal
        return "".join(
            p if isinstance(p, str) else (m.text if p == 0 else m.groups[p - 1] or "")
            for p in self.parts
        )


def _eol(s: str, eol: str) -> str:
    if "\n" not in s or eol == "\n":
        return s
    return s.replace("\r\n", "\n").replace("\n", eol)


def expand_replacement(query: FindQuery, m: Match, template: str, *, eol: str = "\n") -> str:
    """Replacement text for one match (see :class:`Template`)."""
    return Template(query, template, eol=eol).expand(m)


def detect_eol(text: str) -> str:
    """The line end of the first line break in ``text`` (``"\\n"`` without one)."""
    i = text.find("\n")
    if i > 0 and text[i - 1] == "\r":
        return "\r\n"
    if i < 0 and "\r" in text:
        return "\r"
    return "\n"


def replace_all(
    text: str,
    query: FindQuery,
    template: str,
    *,
    start: int = 0,
    end: int | None = None,
    eol: str | None = None,
    timeout: float = STEP_TIMEOUT,
) -> list[tuple[Match, str]]:
    """``(match, replacement)`` pairs for *every* match (apply them in reverse order).

    ``eol``: the buffer's line end, for line breaks the template produces (default: the
    text's first one)."""
    tpl = Template(query, template, eol=detect_eol(text) if eol is None else eol)
    return [
        (m, tpl.expand(m))
        for m in find_all(text, query, start=start, end=end, limit=None, timeout=timeout)
    ]
