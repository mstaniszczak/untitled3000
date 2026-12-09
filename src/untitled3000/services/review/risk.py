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
* the built-in critical paths come from the user's setting ``review.default_critical_paths``
  (a snapshot kept in :attr:`RiskProvider.default_critical`; machine-scoped, so a folder that
  is not trusted cannot empty it);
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
import re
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
    parse_declared,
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
#: first-party module names listed per project, directory entries looked at
MAX_FIRST_PARTY = 500
MAX_VISITED = 2000
#: dependency files read per project, bytes per file
MAX_DEP_FILES = 12
MAX_DEP_BYTES = 1_000_000
PYTHON = (".py", ".pyi", ".pyw")
_REQ_DIR_FILE = re.compile(r"^[\w.-]+\.(?:txt|in)$", re.IGNORECASE)
_REQ_FILE = re.compile(r"^(?:requirements|constraints)[\w.-]*\.(?:txt|in)$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Context:
    """What the rules know about the project of a file."""

    root: Path | None = None
    rules: Rules = field(default_factory=Rules)
    #: top-level module names of the project itself (an import of one is not a dependency)
    first_party: frozenset[str] = frozenset()
    #: the distributions its pyproject.toml / requirements files declare (None: no such file)
    declared: frozenset[str] | None = None


def first_party_names(root: Path) -> frozenset[str]:
    """The top-level folders and ``.py`` files of ``root`` and of ``root/src`` (names a
    project's own imports use); at most :data:`MAX_VISITED` entries are looked at."""
    names: set[str] = set()
    visited = 0
    for base in (root, root / "src"):
        try:
            for entry in base.iterdir():
                visited += 1
                if visited > MAX_VISITED or len(names) >= MAX_FIRST_PARTY:
                    return frozenset(names)
                name = entry.name
                if name.startswith((".", "_")) and name != "__init__.py":
                    continue
                if entry.suffix.lower() in PYTHON:
                    names.add(entry.stem)
                elif "." not in name:
                    names.add(name)
        except OSError:
            continue
    return frozenset(names)


def dependency_files(root: Path) -> list[Path]:
    """The project's ``pyproject.toml`` and ``requirements*.txt`` (also in ``requirements/``)
    that exist, at most :data:`MAX_DEP_FILES`."""
    found: list[Path] = []
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        found.append(pyproject)
    for base, pattern in ((root, _REQ_FILE), (root / "requirements", _REQ_DIR_FILE)):
        try:
            names = sorted(e.name for e in base.iterdir() if pattern.match(e.name))
        except OSError:
            continue
        found.extend(base / n for n in names[:MAX_DEP_FILES] if (base / n).is_file())
    return found[:MAX_DEP_FILES]


def read_declared(root: Path) -> frozenset[str] | None:
    """What the project declares (:func:`~untitled3000.core.review.risk.parse_declared`)."""
    texts: list[tuple[str, str]] = []
    for path in dependency_files(root):
        try:
            with path.open("rb") as fh:
                data = fh.read(MAX_DEP_BYTES)
            texts.append((path.name, data.decode("utf-8", "replace")))
        except OSError:
            continue
    return parse_declared(texts)


def _stat_stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


class ContextSource:
    """The project rules, first-party names and declared dependencies of a file, cached per
    project root (blocking file reads: call off the GUI thread)."""

    def __init__(self, service: ReviewService, clock: Callable[[], float] = time.monotonic) -> None:
        self.service = service
        self.clock = clock
        self._lock = threading.Lock()
        #: root -> (project.json stat, context, time read)
        self._cache: dict[str, tuple[tuple[int, int] | None, Context, float]] = {}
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

    def invalidate(self) -> None:
        """Forget everything read (a rules or dependency file was saved)."""
        with self._lock:
            self._cache.clear()

    def stamp(self, root: Path) -> tuple[object, ...]:
        """What changes when the project's rules or dependency files change (cheap stats):
        for the "by risk" list to know its answer is stale."""
        files = [root / CONFIG_DIR / CONFIG_FILE, *dependency_files(root)]
        return tuple((f.name, _stat_stamp(f)) for f in files)

    def context(self, root: Path) -> Context:
        path = root / CONFIG_DIR / CONFIG_FILE
        stamp = _stat_stamp(path)
        key = str(root)
        now = self.clock()
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and hit[0] == stamp and now - hit[2] < CONTEXT_TTL:
                return hit[1]
            kept = hit[1].rules if hit is not None and hit[0] == stamp else None
        rules = kept if kept is not None else Rules()
        if kept is None and stamp is not None:
            self.loads += 1
            config, error = load_project_config(path)
            if error is None:
                rules = rules_from(config.review)
            else:
                log.info("risk triage: %s: %s (no project rules)", path, error)
        ctx = Context(root, rules, first_party_names(root), read_declared(root))
        with self._lock:
            self._cache[key] = (stamp, ctx, now)
        return ctx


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
        #: the user's ``review.default_critical_paths`` (None: the built-in list); a snapshot
        #: the GUI thread sets (``ui/review_assist.install_risk``)
        self.default_critical: tuple[str, ...] | None = None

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
            declared=ctx.declared,
            default_critical=self.default_critical,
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
