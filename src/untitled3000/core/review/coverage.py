"""Coverage of the changed lines of a diff: reading a report, matching its paths, counting
(pure, no wx, no I/O).

User side: ``docs/user/review-assist.md`` ("Test coverage of the changed lines"); layers and
the file contract: ``docs/dev/review-assist.md``.

**Input** is the standard output of coverage.py and nothing else: ``coverage json``
(:func:`parse_json`) or the Cobertura ``coverage.xml`` (:func:`parse_xml`). The content is
**untrusted** (a project may bring its own report): both parsers cap the size, accept only
well-formed numbers, never expand an entity (a document with a DTD is refused outright) and
answer ``None`` for anything they cannot read. A path in a report is only ever *compared*
with the diff's file (:func:`lookup`), never opened.

**Matching.** A report names its files relative to the project, as absolute paths, with ``\\``
(Windows) or as Linux paths (a WSL or Docker project, whose tests ran elsewhere). Two tiers:
the *exact* one (the same path relative to the project, or an absolute path that is that file
under the project folder) and, only when nothing matched exactly, the *suffix* one (the report's
path ends with the diff's, or the other way round, at a ``/``). A tier that matches more than
one report file gives **no answer** — never a guess.

**Counting** (:func:`annotate`). Per hunk, among its *added* lines: those the report lists
(executed or missing) are the changed lines that count; of those the missing ones are not
covered. A line the report does not list (a comment, a blank line, a continuation of a
statement) counts nowhere. A hunk with nothing uncovered gets no badge. The counts come from
the full lists; the marks (one per block of consecutive lines, capped by ``clean``) are only
the picture.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, NoReturn
from xml.parsers import expat

from untitled3000.core.paths import is_windows_path, rel_under
from untitled3000.core.review.annotations import (
    MAX_SHORT,
    Badge,
    HunkAnnotation,
    HunkFacts,
    LineMark,
    cut,
)

#: bytes of a report that are read; a bigger file is not a report we use
MAX_BYTES = 50_000_000
#: files / line entries a report may hold (more: not used)
MAX_FILES = 100_000
MAX_ENTRIES = 5_000_000
#: the badge kind (a token) and its two tooltips' length stays within ``MAX_TOOLTIP`` (clean cuts)
BADGE_KIND = "coverage"
MARK_KIND = "uncovered"
STALE_KIND = "uncovered-stale"
PYTHON = (".py", ".pyi", ".pyw")

#: ``lookup`` answers
type Status = Literal["found", "absent", "ambiguous"]

_DRIVE = re.compile(r"[A-Za-z]:/")


@dataclass(frozen=True, slots=True)
class FileData:
    """What a report says about one file: the lines that ran and the lines that did not."""

    executed: frozenset[int] = frozenset()
    missing: frozenset[int] = frozenset()


@dataclass(frozen=True, slots=True)
class Report:
    """A parsed report. ``files``: normalised path (``/``, no leading ``./``) -> data;
    ``stamp``: the time the report says it was made (epoch seconds) or None. ``names``:
    case-folded file name -> the report paths with it (the matching only looks at paths with
    the diff file's own name); made once."""

    files: Mapping[str, FileData]
    stamp: float | None = None
    names: Mapping[str, tuple[str, ...]] = field(init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        index: dict[str, list[str]] = {}
        for p in self.files:
            index.setdefault(p.rsplit("/", 1)[-1].casefold(), []).append(p)
        object.__setattr__(self, "names", {k: tuple(v) for k, v in index.items()})


# -- reading -------------------------------------------------------------------------------------
def normal_path(path: str) -> str:
    """A report's path with ``/``, no leading ``./`` and no ``/./`` or ``//`` inside (UNC
    ``//host`` kept)."""
    p = path.replace("\\", "/")
    lead = "//" if p.startswith("//") and not p.startswith("///") else ""
    parts = [s for s in p.split("/") if s not in ("", ".")]
    out = "/".join(parts)
    if lead:
        return lead + out
    return ("/" + out) if p.startswith("/") else out


def _lines(value: object) -> frozenset[int] | None:
    """A list of line numbers (whole numbers >= 1; anything else makes it None)."""
    if not isinstance(value, list):
        return None
    out: set[int] = set()
    for n in value:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            return None
        out.add(n)
    return frozenset(out)


def _iso_time(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return sane(datetime.fromisoformat(value.strip()).timestamp())
    except ValueError, OverflowError, OSError:
        return None


def sane(t: float) -> float | None:
    """``t`` as epoch seconds when it is a time between 1970 and the year 2200."""
    return t if math.isfinite(t) and 0 <= t < 7_258_118_400 else None


def parse_json(data: bytes | str) -> Report | None:
    """A ``coverage json`` report (``meta.timestamp``, ``files.<path>.executed_lines`` /
    ``missing_lines``); None: too big, not JSON or not that shape. A file entry that is
    malformed is skipped, the others are used."""
    if len(data) > MAX_BYTES:
        return None
    try:
        doc = json.loads(data)
    except ValueError, RecursionError:
        return None
    if not isinstance(doc, dict):
        return None
    files = doc.get("files")  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
    if not isinstance(files, dict) or len(files) > MAX_FILES:  # pyright: ignore[reportUnknownArgumentType]
        return None
    meta = doc.get("meta")  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
    stamp = _iso_time(meta.get("timestamp")) if isinstance(meta, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
    out: dict[str, FileData] = {}
    entries = 0
    for name, entry in files.items():  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(name, str) or not isinstance(entry, dict):
            continue
        executed = _lines(entry.get("executed_lines", []))  # pyright: ignore[reportUnknownMemberType]
        missing = _lines(entry.get("missing_lines", []))  # pyright: ignore[reportUnknownMemberType]
        if executed is None or missing is None:
            continue
        entries += len(executed) + len(missing)
        if entries > MAX_ENTRIES:
            return None
        key = normal_path(name)
        if key:
            old = out.get(key)
            out[key] = FileData(
                executed | (old.executed if old else frozenset()),
                missing | (old.missing if old else frozenset()),
            )
    return Report(out, stamp)


class _Refused(Exception):
    """The XML has a DTD or is too big."""


def parse_xml(data: bytes) -> Report | None:
    """A Cobertura ``coverage.xml``: ``<class filename=…>`` with ``<line number hits>``; None:
    too big, malformed or with a DTD (a document type declaration is how entities are
    declared, so none is read: no expansion, no external reference). A line is *missing* when
    its hits add up to 0 over every ``<line>`` the file has."""
    if len(data) > MAX_BYTES:
        return None
    hits: dict[str, dict[int, int]] = {}
    current: list[dict[int, int] | None] = [None]
    entries = [0]
    stamp: list[float | None] = [None]

    def refuse(*_args: object) -> NoReturn:
        raise _Refused

    def start(name: str, attrs: dict[str, str]) -> None:
        if name == "coverage":
            raw = attrs.get("timestamp", "")
            if raw.isdigit() and len(raw) <= 15:
                t = int(raw)
                stamp[0] = sane(t / 1000 if t > 100_000_000_000 else float(t))
        elif name == "class":
            filename = normal_path(attrs.get("filename", ""))
            current[0] = hits.setdefault(filename, {}) if filename else None
            if len(hits) > MAX_FILES:
                raise _Refused
        elif name == "line" and current[0] is not None:
            number, count = attrs.get("number", ""), attrs.get("hits", "")
            if number.isdigit() and count.isdigit() and len(number) <= 9 and len(count) <= 18:
                n = int(number)
                if n >= 1:
                    entries[0] += 1
                    if entries[0] > MAX_ENTRIES:
                        raise _Refused
                    current[0][n] = current[0].get(n, 0) + int(count)

    def end(name: str) -> None:
        if name == "class":
            current[0] = None

    parser = expat.ParserCreate()
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.ExternalEntityRefHandler = refuse
    parser.SkippedEntityHandler = refuse
    parser.UseForeignDTD(False)
    try:
        parser.Parse(data, True)
    except _Refused, expat.ExpatError, RecursionError:
        return None
    files = {
        path: FileData(
            frozenset(n for n, c in lines.items() if c > 0),
            frozenset(n for n, c in lines.items() if c == 0),
        )
        for path, lines in hits.items()
    }
    return Report(files, stamp[0])


def parse(data: bytes, name: str) -> Report | None:
    """A report by the kind of its file name: ``.xml`` is Cobertura, anything else JSON."""
    return parse_xml(data) if name.lower().endswith(".xml") else parse_json(data)


# -- matching ------------------------------------------------------------------------------------
def _is_absolute(path: str) -> bool:
    return path.startswith("/") or _DRIVE.match(path) is not None


def lookup(report: Report, rel: str, root: str) -> tuple[Status, FileData | None]:
    """The data of the file ``rel`` (relative to the project folder ``root``, ``/``): "found"
    with it, "absent" (the report has no such file) or "ambiguous" (several do: no answer)."""
    folded = is_windows_path(root)
    rel = normal_path(rel)
    key = rel.casefold() if folded else rel
    name = rel.rsplit("/", 1)[-1].casefold()
    exact: list[str] = []
    suffix: list[str] = []
    for path in report.names.get(name, ()):
        if _is_absolute(path):
            inside = rel_under(path, root)
            if inside is not None:
                if (inside.casefold() if folded else inside) == key:
                    exact.append(path)
                continue  # another file of this project
            tail = "/" + key
            hay = path.casefold() if folded else path
            if hay.endswith(tail):
                suffix.append(path)
        else:
            hay = path.casefold() if folded else path
            if hay == key:
                exact.append(path)
            elif key.endswith("/" + hay) or hay.endswith("/" + key):
                suffix.append(path)
    for found in (exact, suffix):
        if len(found) == 1:
            return "found", report.files[found[0]]
        if found:
            return "ambiguous", None
    return "absent", None


# -- counting ------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class HunkCount:
    """The numbers of one hunk: ``counted`` changed lines the report lists, ``uncovered`` of
    them missing, and the blocks of consecutive missing lines (first, last)."""

    hunk: int
    counted: int
    uncovered: int
    blocks: tuple[tuple[int, int], ...]


def blocks_of(lines: Iterable[int]) -> tuple[tuple[int, int], ...]:
    """Runs of consecutive numbers as (first, last), in order."""
    out: list[tuple[int, int]] = []
    for n in sorted(set(lines)):
        if out and out[-1][1] + 1 == n:
            out[-1] = (out[-1][0], n)
        else:
            out.append((n, n))
    return tuple(out)


def count(hunks: Sequence[HunkFacts], data: FileData) -> list[HunkCount]:
    """:class:`HunkCount` of every hunk that has an uncovered added line (the others are
    all covered or have nothing the report lists)."""
    out: list[HunkCount] = []
    for h in hunks:
        added = {n for n in h.added_at if n in data.executed or n in data.missing}
        miss = sorted(n for n in added if n in data.missing)
        if miss:
            out.append(HunkCount(h.index, len(added), len(miss), blocks_of(miss)))
    return out


def badge_text(c: HunkCount, *, stale: bool) -> str:
    """``3 of 12 changed lines not covered`` (stale: ``3 of 12 not covered, data older than
    file``), within the badge's cap."""
    text = f"{c.uncovered} of {c.counted} " + (
        "not covered, data older than file" if stale else "changed lines not covered"
    )
    return cut(text, MAX_SHORT)


def annotate(
    hunks: Sequence[HunkFacts], data: FileData, *, stale: bool = False
) -> list[HunkAnnotation]:
    """Badge and marks of every hunk with uncovered changed lines. ``stale``: the file was
    saved after the tests started (marks ``uncovered-stale``, the badge says so)."""
    kind = STALE_KIND if stale else MARK_KIND
    tip = (
        "Changed lines that no test ran, by the coverage data. The data is older than the "
        "file: it was saved after the tests started, so line numbers may not fit. Run the "
        "tests again."
        if stale
        else "Changed lines that no test ran, by the coverage data. Lines the data does not "
        "list (comments, blank lines) are not counted."
    )
    return [
        HunkAnnotation(
            c.hunk,
            badges=(Badge(BADGE_KIND, badge_text(c, stale=stale), tip),),
            marks=tuple(LineMark("new", a, b, kind) for a, b in c.blocks),
        )
        for c in count(hunks, data)
    ]


def not_in_data(hunks: Sequence[HunkFacts]) -> list[HunkAnnotation]:
    """A Python file the report does not list: one badge on its first hunk (a new file no test
    imports is the case that matters most)."""
    if not hunks:
        return []
    tip = (
        "The coverage data has no entry for this file: no test imported it, or the data "
        "comes from before the file existed. Its changed lines are not marked."
    )
    return [
        HunkAnnotation(hunks[0].index, badges=(Badge(BADGE_KIND, "not in the coverage data", tip),))
    ]


def is_python(path: str) -> bool:
    return path.lower().endswith(PYTHON)
