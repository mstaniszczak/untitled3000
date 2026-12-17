"""The complexity provider (order 60; no wx): a badge on the first hunk that touches a Python
function whose cyclomatic complexity rose clearly (``docs/dev/review-assist.md``,
"Complexity").

The rule is :mod:`untitled3000.core.review.complexity` (pure). This module runs it:
``annotate`` works in ``asyncio.to_thread`` and a cancelled run sets a flag the walk checks;
each side's functions are cached by a digest of its text (an LRU), so an unchanged side is
never parsed twice — a refresh of the same diff parses nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from untitled3000.core.review.annotations import DiffFacts, HunkAnnotation
from untitled3000.core.review.complexity import (
    DEFAULT_MIN_INCREASE,
    DEFAULT_WARN,
    FunctionInfo,
    changes,
    functions_of,
    hunk_annotations,
)
from untitled3000.core.semantic_diff.model import Cancelled
from untitled3000.core.semantic_diff.python import MAX_AST_CHARS

PROVIDER_ID = "complexity"
#: where it sits in the merge (``ui/review_assist.py``): after the other providers
ORDER = 60
#: sides kept (any text, keyed by its digest)
CACHE_SIZE = 64
PYTHON = (".py", ".pyi", ".pyw")
MIN_INCREASE_SETTING = "review.complexity_min_increase"
WARN_SETTING = "review.complexity_warn"
#: the settings whose change makes the provider run again
SETTINGS = (MIN_INCREASE_SETTING, WARN_SETTING)


@dataclass(frozen=True, slots=True)
class ComplexitySettings:
    """An immutable snapshot of the settings (taken on the GUI thread)."""

    min_increase: int = DEFAULT_MIN_INCREASE
    warn: int = DEFAULT_WARN


def _count(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(0, value)


def settings_of(get: Callable[[str, Any], Any]) -> ComplexitySettings:
    """The snapshot from ``settings.get`` (GUI thread); a wrong type means the default, a
    negative number 0."""
    return ComplexitySettings(
        _count(get(MIN_INCREASE_SETTING, DEFAULT_MIN_INCREASE), DEFAULT_MIN_INCREASE),
        _count(get(WARN_SETTING, DEFAULT_WARN), DEFAULT_WARN),
    )


def _digest(text: str | None) -> str:
    if text is None:
        return "-"
    return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()


class _Sides:
    """A bounded LRU of measured sides by the digest of their text (any thread)."""

    def __init__(self, size: int) -> None:
        self.size = size
        self._data: OrderedDict[str, tuple[FunctionInfo, ...] | None] = OrderedDict()
        self._lock = threading.Lock()
        self.parses = 0  # texts actually parsed (tests)

    def get(self, text: str | None, stop: threading.Event) -> tuple[FunctionInfo, ...] | None:
        if text is not None and len(text) > MAX_AST_CHARS:
            return None  # too large to parse: no need to hash it
        key = _digest(text)
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                return self._data[key]
        self.parses += 1
        side = functions_of(text, cancel=stop.is_set)  # a cancelled run is not cached
        with self._lock:
            self._data[key] = side
            while len(self._data) > self.size:
                self._data.popitem(last=False)
        return side


class ComplexityProvider:
    """The ``complexity`` annotation provider."""

    def __init__(self, settings: ComplexitySettings | None = None) -> None:
        #: replaced by the GUI thread (``ui/review_assist.install_complexity``)
        self.settings = settings or ComplexitySettings()
        self.sides = _Sides(CACHE_SIZE)

    @property
    def id(self) -> str:
        return PROVIDER_ID

    async def annotate(self, facts: DiffFacts) -> Sequence[HunkAnnotation]:
        settings = self.settings
        if settings.min_increase <= 0 or not facts.hunks or not facts.complete:
            return []
        if not facts.path.lower().endswith(PYTHON) or facts.new_text is None:
            return []
        stop = threading.Event()
        try:
            return await asyncio.to_thread(self.compute, facts, settings, stop)
        except asyncio.CancelledError:
            stop.set()  # the thread gives up at its next check
            raise
        except Cancelled:
            return []

    def compute(
        self, facts: DiffFacts, settings: ComplexitySettings, stop: threading.Event
    ) -> list[HunkAnnotation]:
        """Blocking: any thread but the GUI's. Raises ``Cancelled`` when ``stop`` is set."""
        new = self.sides.get(facts.new_text, stop)
        if new is None:
            return []
        old = self.sides.get(facts.old_text, stop)
        if old is None:
            return []
        found = changes(old, new, min_increase=settings.min_increase, warn=settings.warn)
        return hunk_annotations(found, facts.hunks, old, new) if found else []
