"""Diagnostics model and store (squiggles, status-bar counts, Problems pane, F8 navigation).

* :class:`Diagnostic` — immutable, UTF-8 ``(line, byte col)`` :class:`~core.textpos.Span`;
  :func:`from_lsp` converts an LSP ``Diagnostic`` dict (missing severity → Error, per the
  client's choice the spec leaves open) and keeps the dict in ``raw`` for
  ``textDocument/codeAction`` requests (``raw`` is excluded from equality and hashing).
* :class:`DiagnosticStore` — ``set(uri, server, diagnostics, version)`` replaces that server's
  list for the URI (``textDocument/publishDiagnostics`` semantics: the server may publish for
  any URI, an empty list clears). Per URI it offers a merged view sorted by position then
  severity, :class:`SeverityCounts`, :meth:`~DiagnosticStore.at` (hover on a squiggle),
  :meth:`~DiagnosticStore.next_after` / :meth:`~DiagnosticStore.prev_before` (F8 /
  Shift+F8, wrap-around), and workspace-wide :meth:`~DiagnosticStore.next_in_workspace` /
  :meth:`~DiagnosticStore.prev_in_workspace` (next file in path order). ``problems()``
  gives rows for the Problems pane sorted by path then position.
* Change notification: every mutating method returns the ``frozenset`` of URIs whose merged
  view changed, and subscribers (:meth:`~DiagnosticStore.subscribe`) receive the same set —
  the UI repaints only those editors. No wx; call it from one thread (the GUI thread, via the
  Dispatcher).
* :meth:`DiagnosticStore.merged` — one store over several (the language servers' and the
  extra stores: settings problems, plugins' diagnostics), for F8 navigation.
* :meth:`~DiagnosticStore.shift` moves ranges after a local edit so squiggles stay on their
  text until the server republishes (positions inside deleted text collapse to the edit
  start; a range starting exactly at an insertion point moves with the inserted text, one
  ending there does not grow). ``raw`` is not rewritten — servers republish quickly and
  code-action requests should use a fresh publish anyway.

URIs are compared through ``key`` (default :func:`core.uris.uri_key`: ``file:///c%3A/x`` and
``file:///C:/X`` are the same file on Windows); the URI most recently passed to ``set`` is the
one reported back.
"""

from __future__ import annotations

import bisect
from collections.abc import Callable, Container, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import IntEnum
from typing import Any

from untitled3000.core.disposable import Disposable
from untitled3000.core.textpos import Pos, Span, advance, span_from_lsp
from untitled3000.core.uris import is_file_uri, uri_key, uri_to_path


class Severity(IntEnum):
    ERROR = 1
    WARNING = 2
    INFORMATION = 3
    HINT = 4


class DiagnosticTag(IntEnum):
    UNNECESSARY = 1  # render faded
    DEPRECATED = 2  # render struck through


@dataclass(frozen=True, slots=True)
class RelatedInformation:
    uri: str
    range: Span
    message: str


@dataclass(frozen=True, slots=True)
class Diagnostic:
    range: Span
    message: str
    severity: Severity = Severity.ERROR
    source: str = ""
    code: str | int | None = None
    code_href: str | None = None
    tags: tuple[int, ...] = ()
    related: tuple[RelatedInformation, ...] = ()
    server: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False, hash=False, repr=False)

    @property
    def start(self) -> Pos:
        return self.range.start

    @property
    def end(self) -> Pos:
        return self.range.end

    @property
    def unnecessary(self) -> bool:
        return DiagnosticTag.UNNECESSARY in self.tags

    @property
    def deprecated(self) -> bool:
        return DiagnosticTag.DEPRECATED in self.tags

    @property
    def code_text(self) -> str:
        return "" if self.code is None else str(self.code)


def _severity(v: Any) -> Severity:
    try:
        return Severity(int(v))
    except TypeError, ValueError:
        return Severity.ERROR


def from_lsp(d: Mapping[str, Any], server: str = "") -> Diagnostic:
    """LSP ``Diagnostic`` dict (UTF-8 columns) → :class:`Diagnostic`."""
    code = d.get("code")
    if code is not None and not isinstance(code, (str, int)):
        code = str(code)
    desc = d.get("codeDescription") or {}
    related = tuple(
        RelatedInformation(
            str((ri.get("location") or {}).get("uri", "")),
            span_from_lsp((ri.get("location") or {}).get("range")),
            str(ri.get("message", "")),
        )
        for ri in d.get("relatedInformation") or ()
    )
    return Diagnostic(
        range=span_from_lsp(d.get("range")),
        message=str(d.get("message", "")),
        severity=_severity(d.get("severity")),
        source=str(d.get("source") or ""),
        code=code,
        code_href=desc.get("href") or None,
        tags=tuple(int(t) for t in d.get("tags") or ()),
        related=related,
        server=server,
        raw=d,
    )


@dataclass(frozen=True, slots=True)
class SeverityCounts:
    errors: int = 0
    warnings: int = 0
    infos: int = 0
    hints: int = 0

    @property
    def total(self) -> int:
        return self.errors + self.warnings + self.infos + self.hints

    def __add__(self, other: SeverityCounts) -> SeverityCounts:
        return SeverityCounts(
            self.errors + other.errors,
            self.warnings + other.warnings,
            self.infos + other.infos,
            self.hints + other.hints,
        )

    @staticmethod
    def of(diags: Iterable[Diagnostic]) -> SeverityCounts:
        c = [0, 0, 0, 0]
        for d in diags:
            c[d.severity - 1] += 1
        return SeverityCounts(*c)


@dataclass(frozen=True, slots=True)
class ProblemRow:
    uri: str
    path: str  # local path for file URIs, else the URI
    line: int  # 0-based
    col: int  # UTF-8 byte column
    severity: Severity
    message: str
    source: str
    code: str
    diagnostic: Diagnostic


def _minus(a: SeverityCounts, b: SeverityCounts) -> SeverityCounts:
    return SeverityCounts(
        a.errors - b.errors, a.warnings - b.warnings, a.infos - b.infos, a.hints - b.hints
    )


def _sort_key(d: Diagnostic) -> tuple[Pos, int, Pos]:
    return (d.range.start, d.severity, d.range.end)


def _display_path(uri: str) -> str:
    if is_file_uri(uri):
        try:
            return uri_to_path(uri)
        except ValueError, UnicodeDecodeError:
            return uri
    return uri


type ChangeListener = Callable[[frozenset[str]], None]


class _Entry:
    __slots__ = ("by_server", "counts", "merged", "path", "starts", "uri", "versions")

    def __init__(self, uri: str) -> None:
        self.uri = uri
        self.path = _display_path(uri)
        self.by_server: dict[str, tuple[Diagnostic, ...]] = {}
        self.versions: dict[str, int | None] = {}
        self.merged: tuple[Diagnostic, ...] = ()
        self.starts: list[Pos] = []
        self.counts = SeverityCounts()

    def rebuild(self) -> None:
        merged = sorted((d for ds in self.by_server.values() for d in ds), key=_sort_key)
        self.merged = tuple(merged)
        self.starts = [d.range.start for d in merged]
        self.counts = SeverityCounts.of(merged)


class DiagnosticStore:
    def __init__(self, *, key: Callable[[str], str] = uri_key) -> None:
        self._key = key
        self._entries: dict[str, _Entry] = {}
        self._listeners: list[ChangeListener] = []
        # workspace totals kept up to date (review W-10: the status field asks after every
        # publishDiagnostics; summing every file each time was O(files) per notification)
        self._total = SeverityCounts()
        # key -> server -> document version of its last publish, an empty one too (``set``
        # drops an empty list's entry, so "published nothing" would be lost): "a server
        # looked at this file, for that version"
        self._published: dict[str, dict[str, int | None]] = {}

    # -- notification ----------------------------------------------------------------------

    def subscribe(self, listener: ChangeListener) -> Disposable:
        self._listeners.append(listener)
        return Disposable(lambda: self._listeners.remove(listener))

    def _emit(self, changed: set[str]) -> frozenset[str]:
        fs = frozenset(changed)
        if fs:
            for cb in list(self._listeners):
                cb(fs)
        return fs

    # -- mutation --------------------------------------------------------------------------

    def set(
        self,
        uri: str,
        server: str,
        diagnostics: Iterable[Diagnostic | Mapping[str, Any]],
        version: int | None = None,
    ) -> frozenset[str]:
        """Replace ``server``'s diagnostics for ``uri`` (empty → clear)."""
        diags = tuple(d if isinstance(d, Diagnostic) else from_lsp(d, server) for d in diagnostics)
        k = self._key(uri)
        self._published.setdefault(k, {})[server] = version
        e = self._entries.get(k)
        if e is None:
            if not diags:
                return frozenset()
            e = self._entries[k] = _Entry(uri)
        elif e.uri != uri:
            e.uri = uri
            e.path = _display_path(uri)
        old = e.by_server.get(server, ())
        if diags:
            e.by_server[server] = diags
            e.versions[server] = version
        else:
            e.by_server.pop(server, None)
            e.versions.pop(server, None)
        if old == diags:
            return frozenset()
        self._rebuild(e)
        if not e.by_server:
            del self._entries[k]
        return self._emit({e.uri})

    def clear_server(self, server: str) -> frozenset[str]:
        """Drop everything ``server`` published (it crashed or was stopped)."""
        for k in list(self._published):
            self._published[k].pop(server, None)
            if not self._published[k]:
                del self._published[k]
        changed: set[str] = set()
        for k, e in list(self._entries.items()):
            if e.by_server.pop(server, None) is not None:
                e.versions.pop(server, None)
                changed.add(e.uri)
                self._rebuild(e)
                if not e.by_server:
                    del self._entries[k]
        return self._emit(changed)

    def clear_uri(self, uri: str) -> frozenset[str]:
        """Drop every server's diagnostics for ``uri``."""
        self._published.pop(self._key(uri), None)
        e = self._entries.pop(self._key(uri), None)
        if e is not None:
            self._total = _minus(self._total, e.counts)
        return self._emit({e.uri} if e else set())

    def clear(self) -> frozenset[str]:
        changed = {e.uri for e in self._entries.values()}
        self._entries.clear()
        self._published.clear()
        self._total = SeverityCounts()
        return self._emit(changed)

    def _rebuild(self, e: _Entry) -> None:
        old = e.counts
        e.rebuild()
        if e.counts != old:
            self._total = _minus(self._total, old) + e.counts

    def shift(self, uri: str, start: Pos, deleted_text: str, inserted_text: str) -> frozenset[str]:
        """Move ranges after the local edit "``deleted_text`` at ``start`` replaced by
        ``inserted_text``" (UTF-8 columns)."""
        return self.shift_edit(
            uri, start, advance(start, deleted_text), advance(start, inserted_text)
        )

    def shift_edit(self, uri: str, start: Pos, old_end: Pos, new_end: Pos) -> frozenset[str]:
        """Like :meth:`shift` with the edit given as ``start``, ``old_end`` (end of the deleted
        text before the edit) and ``new_end`` (end of the inserted text after it)."""
        e = self._entries.get(self._key(uri))
        if e is None or (old_end == start and new_end == start):
            return frozenset()
        changed = False
        for server, diags in e.by_server.items():
            out: list[Diagnostic] = []
            for d in diags:
                rng = shift_span(d.range, start, old_end, new_end)
                if rng != d.range:
                    changed = True
                    d = replace(d, range=rng)
                out.append(d)
            e.by_server[server] = tuple(out)
        if not changed:
            return frozenset()
        self._rebuild(e)
        return self._emit({e.uri})

    # -- queries ---------------------------------------------------------------------------

    def get(self, uri: str) -> tuple[Diagnostic, ...]:
        """Merged diagnostics of ``uri`` sorted by start, severity, end."""
        e = self._entries.get(self._key(uri))
        return e.merged if e else ()

    def version(self, uri: str, server: str) -> int | None:
        e = self._entries.get(self._key(uri))
        return e.versions.get(server) if e else None

    def servers(self, uri: str) -> list[str]:
        e = self._entries.get(self._key(uri))
        return sorted(e.by_server) if e else []

    def snapshot(self) -> dict[str, tuple[Diagnostic, ...]]:
        """Every file's merged diagnostics by the store's key of its URI: references to the
        immutable tuples (O(files); a later change replaces a file's tuple, never edits it)."""
        return {k: e.merged for k, e in self._entries.items()}

    def published(self, uri: str) -> dict[str, int | None]:
        """The servers that published for ``uri`` (an empty list too) and the document version
        each published for (None: it sent none)."""
        return dict(self._published.get(self._key(uri), {}))

    def published_all(self) -> dict[str, dict[str, int | None]]:
        """:meth:`published` of every file, by the store's key."""
        return {k: dict(v) for k, v in self._published.items()}

    def uris(self) -> list[str]:
        """URIs with diagnostics, sorted by display path (case-insensitive)."""
        return [e.uri for e in self._sorted_entries()]

    def _sorted_entries(self) -> list[_Entry]:
        return sorted(self._entries.values(), key=lambda e: (e.path.casefold(), e.path))

    def counts(self, uri: str | None = None) -> SeverityCounts:
        """Counts for one URI, or for the whole workspace when ``uri`` is None."""
        if uri is not None:
            e = self._entries.get(self._key(uri))
            return e.counts if e else SeverityCounts()
        return self._total

    def problems(self, severities: Container[int] | None = None) -> list[ProblemRow]:
        """Rows for the Problems pane: by path, then position; optional severity filter."""
        rows: list[ProblemRow] = []
        for e in self._sorted_entries():
            for d in e.merged:
                if severities is not None and d.severity not in severities:
                    continue
                rows.append(
                    ProblemRow(
                        e.uri,
                        e.path,
                        d.range.start.line,
                        d.range.start.col,
                        d.severity,
                        d.message,
                        d.source,
                        d.code_text,
                        d,
                    )
                )
        return rows

    def at(self, uri: str, pos: Pos) -> list[Diagnostic]:
        """Diagnostics whose range contains ``pos`` (end inclusive; empty ranges match their
        position), most severe first."""
        found = [d for d in self.get(uri) if d.range.start <= pos <= d.range.end]
        return sorted(found, key=lambda d: (d.severity, d.range.start))

    def next_after(self, uri: str, pos: Pos, *, wrap: bool = True) -> Diagnostic | None:
        """First diagnostic starting after ``pos`` (F8); wraps to the first one."""
        e = self._entries.get(self._key(uri))
        if e is None or not e.merged:
            return None
        i = bisect.bisect_right(e.starts, pos)
        if i < len(e.merged):
            return e.merged[i]
        return e.merged[0] if wrap else None

    def prev_before(self, uri: str, pos: Pos, *, wrap: bool = True) -> Diagnostic | None:
        """Last diagnostic starting before ``pos`` (Shift+F8); wraps to the last one."""
        e = self._entries.get(self._key(uri))
        if e is None or not e.merged:
            return None
        i = bisect.bisect_left(e.starts, pos)
        if i > 0:
            return e.merged[i - 1]
        return e.merged[-1] if wrap else None

    def next_in_workspace(self, uri: str, pos: Pos) -> tuple[str, Diagnostic] | None:
        """Next diagnostic after ``pos`` in ``uri``, else the first one of the next file (path
        order, wrapping around to ``uri``'s own first diagnostic)."""
        d = self.next_after(uri, pos, wrap=False)
        if d is not None:
            return self._entries[self._key(uri)].uri, d
        order = self._sorted_entries()
        if not order:
            return None
        nxt = self._neighbour(order, uri, +1)
        return nxt.uri, nxt.merged[0]

    def prev_in_workspace(self, uri: str, pos: Pos) -> tuple[str, Diagnostic] | None:
        """Mirror of :meth:`next_in_workspace` (last diagnostic of the previous file)."""
        d = self.prev_before(uri, pos, wrap=False)
        if d is not None:
            return self._entries[self._key(uri)].uri, d
        order = self._sorted_entries()
        if not order:
            return None
        prv = self._neighbour(order, uri, -1)
        return prv.uri, prv.merged[-1]

    def _neighbour(self, order: list[_Entry], uri: str, step: int) -> _Entry:
        k = self._key(uri)
        e = self._entries.get(k)
        if e is not None:
            i = order.index(e)
            return order[(i + step) % len(order)]
        # current file has no diagnostics: place it among the others by path
        path = _display_path(uri)
        keys = [(x.path.casefold(), x.path) for x in order]
        i = bisect.bisect_left(keys, (path.casefold(), path))
        return order[i % len(order)] if step > 0 else order[(i - 1) % len(order)]

    def __len__(self) -> int:
        return len(self._entries)

    @classmethod
    def merged(cls, stores: Iterable[DiagnosticStore]) -> DiagnosticStore:
        """A snapshot of several stores as one (F8 / Shift+F8 over the language servers'
        and the plugins' diagnostics): every store's servers are kept apart (their names
        get the store's index as a prefix); nobody is subscribed to it."""
        out = cls()
        for i, store in enumerate(stores):
            if i == 0:
                out._key = store._key
            for e in store._entries.values():
                for server, diags in e.by_server.items():
                    out.set(e.uri, f"{i}:{server}", diags, e.versions.get(server))
        return out


def _shift_pos(p: Pos, start: Pos, old_end: Pos, new_end: Pos) -> Pos:
    if p < old_end:
        return start if p > start else p
    if p.line == old_end.line:
        return Pos(new_end.line, new_end.col + p.col - old_end.col)
    return Pos(p.line + new_end.line - old_end.line, p.col)


def shift_span(span: Span, start: Pos, old_end: Pos, new_end: Pos) -> Span:
    """``span`` after replacing ``[start, old_end)`` with text ending at ``new_end``.

    A span starting at ``start`` moves with an insertion there; a span ending at ``start``
    does not grow. Positions inside the deleted text collapse to ``start``.
    """
    s, e = span
    ns = _shift_pos(s, start, old_end, new_end)
    ne = e if e <= start else _shift_pos(e, start, old_end, new_end)
    return Span(ns, max(ne, ns))
