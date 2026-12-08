"""Annotation providers: the registry and how one provider runs (no wx).

A provider (the protocol :class:`AnnotationProvider`) has an ``id`` (a token, e.g.
``reviewed``, ``semantic``, ``guide``) and ``async annotate(facts)`` returning
:class:`~untitled3000.core.review.annotations.HunkAnnotation` objects for the hunks of one
diff. It may also offer actions on a hunk (:class:`ActionProvider`: ``async on_action``).

Threads: the registry is used on the **GUI thread** (register, ``changed``, listeners).
``annotate`` / ``on_action`` run on the ``AsyncRuntime``'s loop (never on the GUI thread);
CPU work inside them belongs in ``asyncio.to_thread``, and state a provider shares with the
GUI thread must be safe to read from there. A run is cancelled (``CancelledError`` at an
``await``) when its diff tab closes or shows another document.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from untitled3000.core.disposable import Disposable
from untitled3000.core.review.annotations import (
    MAX_STATUS,
    DiffFacts,
    HunkAnnotation,
    HunkFacts,
    clean_text,
    is_token,
)

log = logging.getLogger(__name__)

#: seconds one ``annotate`` may take before its result is given up (the hunks stay plain)
ANNOTATE_TIMEOUT = 30.0
#: seconds one ``on_action`` may take
ACTION_TIMEOUT = 30.0
#: the order of a provider registered without one (lower runs and merges first)
DEFAULT_ORDER = 100


@runtime_checkable
class AnnotationProvider(Protocol):
    """Annotates the hunks of a diff (see the module docstring)."""

    @property
    def id(self) -> str: ...

    async def annotate(self, facts: DiffFacts) -> Sequence[HunkAnnotation]:
        """The annotations of ``facts``' hunks (``HunkAnnotation.hunk`` = ``HunkFacts.index``);
        ``[]``: nothing to say about this diff. An exception is logged; the diff tab then
        keeps the provider's earlier answer for the same document (none: nothing)."""
        ...


@runtime_checkable
class ActionProvider(AnnotationProvider, Protocol):
    """A provider whose annotations offer actions (``HunkAnnotation.actions``)."""

    async def on_action(
        self, action: str, hunk: HunkFacts, key: str | None, facts: DiffFacts
    ) -> str | None:
        """The user clicked ``action`` on ``hunk`` (``key``: the content key the merged
        annotation carried, see ``core.review.annotations``). Returns a status bar message
        (None: none); raise ``ValueError`` with a readable text to refuse. Afterwards the
        diff tab runs :meth:`annotate` of this provider again."""
        ...


@dataclass(slots=True)
class _Entry:
    order: int
    seq: int
    provider: AnnotationProvider


class ProviderRegistry:
    """The annotation providers of the application, in a fixed order: ``order``, then the
    order of registration. GUI thread only."""

    def __init__(self) -> None:
        self._entries: list[_Entry] = []
        self._seq = 0
        self._listeners: list[Callable[[str | None], None]] = []

    def register(self, provider: AnnotationProvider, *, order: int = DEFAULT_ORDER) -> Disposable:
        """Add ``provider``; the open diff tabs run it at once. Disposing removes it (and its
        annotations from the open tabs). Raises ``ValueError`` for an invalid or taken id."""
        pid = provider.id
        if not is_token(pid):
            raise ValueError(f"invalid annotation provider id: {pid!r}")
        if self.get(pid) is not None:
            raise ValueError(f"annotation provider {pid!r} is already registered")
        self._seq += 1
        entry = _Entry(order, self._seq, provider)
        self._entries.append(entry)
        self._entries.sort(key=lambda e: (e.order, e.seq))

        def remove() -> None:
            if entry in self._entries:
                self._entries.remove(entry)
                self.changed(pid)

        self.changed(pid)
        return Disposable(remove)

    def providers(self) -> list[AnnotationProvider]:
        """Every provider, in merge order."""
        return [e.provider for e in self._entries]

    def get(self, pid: str) -> AnnotationProvider | None:
        return next((e.provider for e in self._entries if e.provider.id == pid), None)

    def subscribe(self, fn: Callable[[str | None], None]) -> Disposable:
        """``fn(provider id | None)`` after :meth:`changed` (the diff tabs listen)."""
        self._listeners.append(fn)
        return Disposable(lambda: self._listeners.remove(fn) if fn in self._listeners else None)

    def changed(self, pid: str | None = None) -> None:
        """The annotations of provider ``pid`` (None: of every provider) may differ now —
        e.g. a hunk was marked reviewed in another tab: every open diff tab runs it again."""
        for fn in list(self._listeners):
            try:
                fn(pid)
            except Exception:
                log.exception("review annotations: a listener failed")


async def run_provider(
    provider: AnnotationProvider, facts: DiffFacts, *, timeout: float = ANNOTATE_TIMEOUT
) -> tuple[HunkAnnotation, ...] | None:
    """``provider.annotate(facts)`` isolated: a failure, a timeout or a result that is not a
    sequence gives **None** (logged; the diff tab keeps what the provider said before about
    this document); ``None`` / ``[]`` from the provider is ``()``; items that are not
    ``HunkAnnotation`` are dropped. Cancellation goes through."""
    pid = getattr(provider, "id", "?")
    try:
        result = await asyncio.wait_for(provider.annotate(facts), timeout)
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        log.warning("review annotations: %s took longer than %.0f s", pid, timeout)
        return None
    except Exception:
        log.exception("review annotations: %s failed on %s", pid, facts.path)
        return None
    if result is None:
        return ()
    try:
        items = tuple(result)
    except TypeError:
        log.warning("review annotations: %s returned %s", pid, type(result).__name__)
        return None
    good = tuple(a for a in items if isinstance(a, HunkAnnotation))
    if len(good) != len(items):
        log.warning(
            "review annotations: %s returned %d objects of a wrong type",
            pid,
            len(items) - len(good),
        )
    return good


async def run_action(
    provider: AnnotationProvider,
    action: str,
    hunk: HunkFacts,
    key: str | None,
    facts: DiffFacts,
    *,
    timeout: float = ACTION_TIMEOUT,
) -> str | None:
    """``provider.on_action(...)`` with a timeout; the status message cleaned. Raises
    ``ValueError`` (readable) when the provider has no actions, refuses or times out."""
    handler = getattr(provider, "on_action", None)
    if handler is None:
        raise ValueError(f"{provider.id} offers no actions")
    try:
        message = await asyncio.wait_for(handler(action, hunk, key, facts), timeout)
    except TimeoutError:
        raise ValueError(f"{provider.id}: {action} took too long") from None
    return clean_text(message, MAX_STATUS) or None if isinstance(message, str) else None
