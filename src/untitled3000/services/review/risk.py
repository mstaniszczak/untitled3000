"""The risk triage provider (order 40; no wx): a badge per hunk with its risk class, the
reasons in the tooltip (``docs/dev/review-assist.md``, "Risk triage").

The rules are :mod:`untitled3000.core.review.risk` (pure); this module is what runs them:

* ``annotate`` works off the loop in ``asyncio.to_thread``; the Agent changes pane calls the
  same :meth:`RiskProvider.risks` for every file it lists (no second protocol, same answer);
* the exact ``cosmetic`` verdicts come from the semantic diff provider's cache
  (:meth:`~untitled3000.services.review.semantic.SemanticProvider.verdicts_for`), so a diff is
  analysed once for both;
* Python sides are scanned once per text (:class:`_Sides`, an LRU keyed by a digest of the
  text), so a refresh of an unchanged diff parses nothing;
* the project's own rules (``.untitled/project.json`` ``"review"``) are read per project and
  cached until the file changes (:class:`ContextSource`): they only raise a hunk, so a folder
  that is not trusted is read like any other.

A badge is **never** a reason to collapse or hide a hunk: only the semantic diff's exact
cosmetic verdict folds.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from untitled3000.core.paths import rel_under
from untitled3000.core.project import CONFIG_DIR, CONFIG_FILE, load_project_config
from untitled3000.core.review.annotations import Badge, DiffFacts, HunkAnnotation
from untitled3000.core.review.risk import (
    BADGE_TEXT,
    COSMETIC_KIND,
    TITLES,
    Risk,
    Rules,
    Side,
    classify,
    rules_from,
    scan_python,
)
from untitled3000.core.semantic_diff.model import Cancelled
from untitled3000.services.review.semantic import SemanticProvider
from untitled3000.services.review.state_store import ReviewService

log = logging.getLogger(__name__)

PROVIDER_ID = "risk"
#: where it sits in the merge (``ui/review_assist.py``): after the agent's notes
ORDER = 40
#: parsed sides kept (any text, keyed by its digest)
CACHE_SIZE = 64
#: seconds a project's first-party names stay cached
CONTEXT_TTL = 30.0
#: first-party module names listed per project
MAX_FIRST_PARTY = 500
PYTHON = (".py", ".pyi", ".pyw")


@dataclass(frozen=True, slots=True)
class Context:
    """What the rules know about the project of a file."""

    root: Path | None = None
    rules: Rules = field(default_factory=Rules)
    #: top-level module names of the project itself (an import of one is not a dependency)
    first_party: frozenset[str] = frozenset()


def first_party_names(root: Path) -> frozenset[str]:
    """The top-level folders and ``.py`` files of ``root`` and of ``root/src`` (names a
    project's own imports use)."""
    names: set[str] = set()
    for base in (root, root / "src"):
        try:
            for entry in base.iterdir():
                name = entry.name
                if name.startswith((".", "_")) and name != "__init__.py":
                    continue
                if entry.suffix.lower() in PYTHON:
                    names.add(entry.stem)
                elif "." not in name:
                    names.add(name)
                if len(names) >= MAX_FIRST_PARTY:
                    return frozenset(names)
        except OSError:
            continue
    return frozenset(names)


class ContextSource:
    """The project rules and first-party names of a file, cached per project root (blocking
    file reads: call off the GUI thread)."""

    def __init__(self, service: ReviewService, clock: Callable[[], float] = time.monotonic) -> None:
        self.service = service
        self.clock = clock
        self._lock = threading.Lock()
        #: root -> (project.json stat, rules, first-party names, time read)
        self._cache: dict[str, tuple[tuple[int, int] | None, Rules, frozenset[str], float]] = {}
        self.loads = 0  # project.json reads (tests)

    def of(self, worktree: Path | None, fallback: str) -> tuple[str, Context]:
        """``(the file's path relative to its project, the project's context)``."""
        root = self.service.open_root(worktree)
        if root is None or worktree is None:
            return self.service.locate(worktree, fallback)[1], Context()
        rel = rel_under(str(worktree), str(root))
        if rel is None:
            rel = self.service.locate(worktree, fallback)[1]
        return rel or fallback, self.context(root)

    def context(self, root: Path) -> Context:
        path = root / CONFIG_DIR / CONFIG_FILE
        try:
            st = path.stat()
            stamp: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = None
        key = str(root)
        now = self.clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and hit[0] == stamp and now - hit[3] < CONTEXT_TTL:
                return Context(root, hit[1], hit[2])
            kept = hit[1] if hit is not None and hit[0] == stamp else None
        rules = kept if kept is not None else Rules()
        if kept is None and stamp is not None:
            self.loads += 1
            config, error = load_project_config(path)
            if error is None:
                rules = rules_from(config.review)
            else:
                log.info("risk triage: %s: %s (no project rules)", path, error)
        names = first_party_names(root)
        with self._lock:
            self._cache[key] = (stamp, rules, names, now)
        return Context(root, rules, names)


def _digest(text: str | None) -> str:
    if text is None:
        return "-"
    return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()


class _Sides:
    """A bounded LRU of scanned Python sides by the digest of their text (any thread)."""

    def __init__(self, size: int) -> None:
        self.size = size
        self._data: OrderedDict[str, Side | None] = OrderedDict()
        self._lock = threading.Lock()
        self.scans = 0  # texts actually parsed (tests)

    def get(self, text: str | None, stop: threading.Event | None) -> Side | None:
        key = _digest(text)
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                return self._data[key]
        self.scans += 1
        side = scan_python(text, cancel=stop.is_set if stop is not None else None)
        with self._lock:
            self._data[key] = side
            while len(self._data) > self.size:
                self._data.popitem(last=False)
        return side


class RiskProvider:
    """The ``risk`` annotation provider (see the module docstring)."""

    def __init__(self, service: ReviewService, semantic: SemanticProvider | None = None) -> None:
        self.service = service
        self.semantic = semantic
        self.context = ContextSource(service)
        self.sides = _Sides(CACHE_SIZE)

    @property
    def id(self) -> str:
        return PROVIDER_ID

    async def annotate(self, facts: DiffFacts) -> Sequence[HunkAnnotation]:
        if not facts.hunks:
            return []
        stop = threading.Event()
        try:
            risks = await asyncio.to_thread(self.risks, facts, stop)
        except asyncio.CancelledError:
            stop.set()  # the thread gives up at its next check
            raise
        except Cancelled:
            return []
        return to_annotations(risks)

    def risks(self, facts: DiffFacts, stop: threading.Event | None = None) -> tuple[Risk, ...]:
        """The class and reasons of every changed hunk of ``facts`` — blocking (a parse, the
        project's files): any thread but the GUI's. Raises
        :class:`~untitled3000.core.semantic_diff.model.Cancelled` when ``stop`` is set."""
        rel, ctx = self.context.of(facts.worktree, facts.path)
        verdicts = self.semantic.verdicts_for(facts, stop) if self.semantic is not None else ()
        old_side = new_side = None
        if rel.lower().endswith(PYTHON):
            old_side = self.sides.get(facts.old_text, stop)
            new_side = self.sides.get(facts.new_text, stop)
        return classify(
            facts,
            path=rel,
            verdicts=verdicts,
            rules=ctx.rules,
            first_party=ctx.first_party,
            old_side=old_side,
            new_side=new_side,
            cancel=stop.is_set if stop is not None else None,
        )


def tooltip(risk: Risk) -> str:
    """The badge's tooltip: the class, the reasons, and what kind of statement this is."""
    reasons = "; ".join(risk.reasons)
    return f"{TITLES[risk.kind]}: {reasons}. A heuristic: it never hides a hunk."


def to_annotations(risks: Sequence[Risk]) -> list[HunkAnnotation]:
    """One badge per hunk. A cosmetic hunk gets none: the semantic diff's own badge says it
    (and it is the only part that folds)."""
    return [
        HunkAnnotation(
            r.hunk,
            badges=(Badge(f"risk-{r.kind}", f"risk: {BADGE_TEXT[r.kind]}", tooltip(r)),),
        )
        for r in risks
        if r.kind != COSMETIC_KIND
    ]


def risks_or_none(
    provider: RiskProvider, facts: DiffFacts, stop: threading.Event | None = None
) -> tuple[Risk, ...] | None:
    """:meth:`RiskProvider.risks` that gives None instead of raising: a cancelled run or a
    failure (logged) — what the pane wants."""
    try:
        return provider.risks(facts, stop)
    except Cancelled:
        return None
    except Exception:
        log.exception("risk triage failed on %s", facts.path)
        return None
