"""The semantic diff provider (order 20): cosmetic / rename / moved labels on the hunks.

Runs :func:`untitled3000.core.semantic_diff.analyze` for every document a diff tab shows, in
``asyncio.to_thread`` (never on the loop or the GUI thread), and turns its verdicts into
:class:`~untitled3000.core.review.annotations.HunkAnnotation` objects:

* **cosmetic** — a ``cosmetic`` badge; with ``review.collapse_cosmetic`` the hunk is
  collapsed behind "cosmetic: N lines" (the page keeps it one click away and never folds the
  hunk under the cursor);
* **rename** — "looks like rename X → Y (N places)" (a hint: no type information);
* **moved** — "moved from …" / "moved to …" naming the other place; "moved (scope or order
  changed)" when the definition is equal but its scope or its order relative to code that
  uses it is not;
* **imports reordered** — only the order of import statements changed (never folded).

Results are cached by the content of the two sides (and of the other files of the diff),
the hunks and the options — a refresh of the same diff costs a lookup. A run is cancelled
with its document: the analysis checks a flag between its steps and stops. Sides over
``core.semantic_diff.python.MAX_AST_CHARS`` characters (a constant) get only the whitespace
rule.

Settings (read on the GUI thread into :class:`SemanticSettings`; the provider holds an
immutable snapshot, replaced as a whole): ``review.comments_are_cosmetic``,
``review.docstrings_are_cosmetic``, ``review.collapse_cosmetic`` and ``files.associations``
(which language a file is).
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from untitled3000.core.review.annotations import (
    MAX_SHORT,
    Badge,
    DiffFacts,
    HunkAnnotation,
    HunkFacts,
    cut,
    utf16_len,
)
from untitled3000.core.semantic_diff import (
    BASIS_WHITESPACE,
    COSMETIC,
    IMPORTS,
    MOVED,
    RENAME,
    Cancelled,
    Move,
    Options,
    Verdict,
    analyze,
)

PROVIDER_ID = "semantic"
#: the merge order of the semantic diff (``ui/review_assist.py``)
ORDER = 20
#: analyses kept (each a handful of verdicts)
CACHE_SIZE = 64
#: settings that change what the provider says
SETTINGS = (
    "review.comments_are_cosmetic",
    "review.docstrings_are_cosmetic",
    "review.collapse_cosmetic",
    "files.associations",
)


@dataclass(frozen=True, slots=True)
class SemanticSettings:
    """What the provider reads from the settings (an immutable snapshot)."""

    options: Options = field(default_factory=Options)
    collapse: bool = True
    associations: tuple[tuple[str, str], ...] = ()


def settings_of(get: Callable[[str, Any], Any]) -> SemanticSettings:
    """The snapshot from ``settings.get`` (GUI thread)."""
    assoc = get("files.associations", {})
    pairs = (
        tuple(sorted((str(k), str(v)) for k, v in assoc.items()))  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        if isinstance(assoc, Mapping)
        else ()
    )
    return SemanticSettings(
        Options(
            comments=bool(get("review.comments_are_cosmetic", True)),
            docstrings=bool(get("review.docstrings_are_cosmetic", False)),
        ),
        collapse=bool(get("review.collapse_cosmetic", True)),
        associations=pairs,
    )


def _digest(text: str | None) -> str:
    if text is None:
        return "-"
    return hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()


def cache_key(facts: DiffFacts, settings: SemanticSettings) -> tuple[object, ...]:
    """What an analysis depends on: both sides' content, the other files', the hunks (their
    lines and line numbers), the path (the language) and the options."""
    hunks = hashlib.blake2b(digest_size=16)
    for h in facts.hunks:
        hunks.update(repr((h.old_lines, h.new_lines, h.removed_at, h.added_at)).encode())
        for line in (*h.removed, "\x00", *h.added, "\x01"):
            hunks.update(line.encode("utf-8", "surrogatepass") + b"\n")
    others = tuple((o.path, _digest(o.old_text), _digest(o.new_text)) for o in facts.others)
    return (
        facts.path,
        _digest(facts.old_text),
        _digest(facts.new_text),
        hunks.hexdigest(),
        others,
        settings.options,
        settings.associations,
    )


class _Cache:
    """A bounded LRU of analyses (any thread)."""

    def __init__(self, size: int) -> None:
        self.size = size
        self._data: OrderedDict[tuple[object, ...], tuple[Verdict, ...]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0

    def get(self, key: tuple[object, ...]) -> tuple[Verdict, ...] | None:
        with self._lock:
            got = self._data.get(key)
            if got is not None:
                self._data.move_to_end(key)
                self.hits += 1
            return got

    def put(self, key: tuple[object, ...], value: tuple[Verdict, ...]) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self.size:
                self._data.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


class SemanticProvider:
    """The ``semantic`` annotation provider (see the module docstring)."""

    def __init__(self, settings: SemanticSettings | None = None) -> None:
        #: replaced as a whole on the GUI thread; read once per run on the loop thread
        self.settings = settings or SemanticSettings()
        self.cache = _Cache(CACHE_SIZE)
        self.runs = 0  # analyses actually run (tests)
        #: one analysis at a time: the risk triage asks for the same verdicts at the same
        #: moment, and the second asker must find them cached, not parse the files again
        self._compute = threading.Lock()

    @property
    def id(self) -> str:
        return PROVIDER_ID

    async def annotate(self, facts: DiffFacts) -> Sequence[HunkAnnotation]:
        if not facts.hunks:
            return []
        settings = self.settings
        stop = threading.Event()
        try:
            verdicts = await asyncio.to_thread(self._verdicts, facts, settings, stop)
        except asyncio.CancelledError:
            stop.set()  # the thread gives up at its next check
            raise
        return to_annotations(verdicts, facts, collapse=settings.collapse)

    def verdicts_for(
        self, facts: DiffFacts, stop: threading.Event | None = None
    ) -> tuple[Verdict, ...]:
        """The verdicts of ``facts`` (cached; computed here when missing) — blocking, any
        thread but the GUI's. The risk triage (``services/review/risk.py``) reads the exact
        ``cosmetic`` verdicts through this, so a diff is analysed once for both providers."""
        return self._verdicts(facts, self.settings, stop or threading.Event())

    def _verdicts(
        self, facts: DiffFacts, settings: SemanticSettings, stop: threading.Event
    ) -> tuple[Verdict, ...]:
        key = cache_key(facts, settings)
        got = self.cache.get(key)
        if got is not None:
            return got
        with self._compute:
            got = self.cache.get(key)  # the other asker finished while this one waited
            if got is not None:
                return got
            self.runs += 1
            try:
                verdicts = analyze(
                    facts,
                    settings.options,
                    associations=dict(settings.associations),
                    cancel=stop.is_set,
                )
            except Cancelled:
                return ()
            self.cache.put(key, verdicts)
            return verdicts


# -- verdicts → annotations ------------------------------------------------------------------------
def _rows(h: HunkFacts) -> int:
    return h.last_row - h.first_row + 1


def fit(prefix: str, x: str, y: str, suffix: str, limit: int = MAX_SHORT) -> str:
    """``prefix + x + " → " + y + suffix`` within ``limit`` UTF-16 units: the two names are
    shortened (with "…"), not the count at the end."""
    text = f"{prefix}{x} → {y}{suffix}"
    if utf16_len(text) <= limit:
        return text
    room = max(limit - utf16_len(f"{prefix} → {suffix}"), 4)
    lx = min(utf16_len(x), max(room - utf16_len(y), room // 2))
    return f"{prefix}{cut(x, lx)} → {cut(y, room - lx)}{suffix}"


def _place(m: Move) -> str:
    where = m.path.rsplit("/", 1)[-1] if m.path else None
    if where is None:
        return f"line {m.line}"
    return f"{where}:{m.line}"


def _move_badge(moves: Sequence[Move]) -> Badge:
    first = moves[0]
    kept = all(m.context_kept for m in moves)
    if kept:
        text = f"moved {'to' if first.outgoing else 'from'} {_place(first)}"
        if len(moves) > 1:
            text += f" (+{len(moves) - 1})"
    else:
        text = "moved (scope or order changed)"
    lines: list[str] = []
    for m in moves:
        where = f"{m.path}, line {m.line}" if m.path else f"line {m.line}"
        if m.hunk is not None:
            where += f" (hunk {m.hunk + 1})"
        verb = "moved to" if m.outgoing else "moved here from"
        lines.append(f"{m.name} {verb} {where}")
    if kept:
        tail = (
            ". The code is equal and stays in the same scope, nothing it moved past uses its "
            "name. A hint, not a review."
        )
    else:
        tail = (
            ". The code is equal, but its scope or its order relative to code that uses the "
            "name changed (another class, function or file, a same-name definition or a use "
            "it moved past): check that it still behaves the same."
        )
    return Badge(MOVED, text, "; ".join(lines) + tail)


def to_annotations(
    verdicts: Sequence[Verdict], facts: DiffFacts, *, collapse: bool
) -> list[HunkAnnotation]:
    """The annotations of ``verdicts`` (see the module docstring)."""
    out: list[HunkAnnotation] = []
    for v in verdicts:
        h = facts.hunk(v.hunk)
        if h is None:
            continue
        if v.kind == COSMETIC:
            tip = (
                "Only whitespace changed (the lines are equal ignoring whitespace; "
                "this file is not read as code)."
                if v.basis == BASIS_WHITESPACE
                else "The code is unchanged: only formatting, comments or the order of "
                "imports differ (equal syntax trees)."
            )
            out.append(
                HunkAnnotation(
                    v.hunk,
                    badges=(Badge(COSMETIC, "cosmetic", tip),),
                    collapsed=f"cosmetic: {_rows(h)} lines" if collapse else None,
                )
            )
        elif v.kind == RENAME and v.rename is not None:
            x, y = v.rename
            n = v.places
            text = fit("looks like rename ", x, y, f" ({n} place{'s' if n != 1 else ''})")
            tip = (
                f"The code is the same after renaming {x} to {y} ({n} "
                f"hunk{'s' if n != 1 else ''} of this file). A hint without type information: "
                "other files are not checked."
            )
            out.append(HunkAnnotation(v.hunk, badges=(Badge(RENAME, text, tip),)))
        elif v.kind == MOVED and v.moves:
            out.append(HunkAnnotation(v.hunk, badges=(_move_badge(v.moves),)))
        elif v.kind == IMPORTS:
            tip = (
                "Only the order of import statements changed (and formatting). Not cosmetic: "
                "modules run when imported, so their side effects now run in another order."
            )
            out.append(HunkAnnotation(v.hunk, badges=(Badge(IMPORTS, "imports reordered", tip),)))
    return out
