"""Requests to open a file that arrive while the file is still being read (no wx).

``MainFrame.open_file`` reads a file in the background. A second request for the same path
before the read ends (Enter in Goto Anything while its preview is still loading, a
double-click and a "go to line" in a row) used to be dropped, losing its caret jump and
leaving the transient preview tab. :class:`PendingOpens` keeps every request per path; when
the read ends, :meth:`PendingOpens.pop` merges them into one :class:`MergedOpen`:

* ``focus`` / ``select`` — if any request asked for it;
* ``preview`` — only if *every* request was a preview (a real open wins);
* ``then`` — every request's callback, in the order the requests came;
* ``on_error`` — every request's failure callback (a plugin's ``open_file`` result), likewise.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

type Then = Callable[[Any], None]
type OnError = Callable[[BaseException], None]


def _run_all(callbacks: tuple[Callable[[Any], None], ...], arg: Any, what: str) -> None:
    for fn in callbacks:
        try:
            fn(arg)
        except Exception:
            log.exception("%s callback failed", what)


@dataclass(frozen=True, slots=True)
class OpenRequest:
    focus: bool = True
    select: bool = True
    preview: bool = False
    then: Then | None = None
    on_error: OnError | None = None


@dataclass(frozen=True, slots=True)
class MergedOpen:
    focus: bool
    select: bool
    preview: bool
    thens: tuple[Then, ...] = ()
    on_errors: tuple[OnError, ...] = ()

    @property
    def then(self) -> Then | None:
        """One callback running every request's ``then`` (each guarded: one failing does
        not stop the others), or None when no request had one."""
        thens = self.thens
        if not thens:
            return None

        def run(view: Any) -> None:
            _run_all(thens, view, "open_file")

        return run

    @property
    def on_error(self) -> OnError | None:
        """One callback running every request's ``on_error``, or None when none had one."""
        return self.fail if self.on_errors else None

    def fail(self, exc: BaseException) -> None:
        """The file could not be opened: tell every request that wants to know (each
        guarded, like :attr:`then`)."""
        _run_all(self.on_errors, exc, "open_file error")


def merge(requests: list[OpenRequest]) -> MergedOpen:
    return MergedOpen(
        focus=any(r.focus for r in requests),
        select=any(r.select for r in requests),
        preview=bool(requests) and all(r.preview for r in requests),
        thens=tuple(r.then for r in requests if r.then is not None),
        on_errors=tuple(r.on_error for r in requests if r.on_error is not None),
    )


class PendingOpens:
    """The open requests per path key while that path is being read."""

    def __init__(self) -> None:
        self._by_key: dict[Hashable, list[OpenRequest]] = {}

    def add(self, key: Hashable, request: OpenRequest) -> bool:
        """Record ``request``; True if it is the first for ``key`` (start reading the file),
        False if a read is already running (it will serve this request too)."""
        waiting = self._by_key.get(key)
        if waiting is not None:
            waiting.append(request)
            return False
        self._by_key[key] = [request]
        return True

    def __contains__(self, key: Hashable) -> bool:
        return key in self._by_key

    def pop(self, key: Hashable) -> MergedOpen | None:
        """The read of ``key`` ended: every request for it, merged (None if none)."""
        requests = self._by_key.pop(key, None)
        return merge(requests) if requests else None
