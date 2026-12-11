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
import posixpath
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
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
MAX_BYTES = 20_000_000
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
    #: project folder -> the mapping :func:`lookup` found (cut ``P`` from the report's paths,
    #: put ``Q`` in front), as component tuples; filled while the report is used
    mappings: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = field(
        default_factory=dict, init=False, compare=False, repr=False
    )

    def __post_init__(self) -> None:
        index: dict[str, list[str]] = {}
        for p in self.files:
            index.setdefault(p.rsplit("/", 1)[-1].casefold(), []).append(p)
        object.__setattr__(self, "names", {k: tuple(v) for k, v in index.items()})


# -- reading -------------------------------------------------------------------------------------
def normal_path(path: str) -> str:
    """A report's path with ``/``, ``.`` and ``..`` folded (``posixpath.normpath``: a leading
    ``..`` stays, UNC ``//host`` kept); ``""`` for an empty one."""
    p = path.replace("\\", "/")
    out = posixpath.normpath(p) if p else ""
    return "" if out == "." else out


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
        when = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if when.tzinfo is None:  # naive local time of the machine that made it: not comparable
        return None
    try:
        return sane(when.timestamp())
    except OverflowError, OSError:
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
        raw = (entry.get("executed_lines", []), entry.get("missing_lines", []))  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        # count before building the sets: a hostile file must not make a gigabyte of them
        entries += sum(len(v) for v in raw if isinstance(v, list))  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
        if entries > MAX_ENTRIES:
            return None
        executed = _lines(entry.get("executed_lines", []))  # pyright: ignore[reportUnknownMemberType]
        missing = _lines(entry.get("missing_lines", []))  # pyright: ignore[reportUnknownMemberType]
        if executed is None or missing is None:
            continue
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


def _parts(path: str, folded: bool) -> tuple[str, ...]:
    out = tuple(s for s in path.split("/") if s)
    return tuple(s.casefold() for s in out) if folded else out


#: other report entries looked at when a mapping has to be vouched for
VOUCHERS = 20
#: entries of one file name that may give a mapping; more (``__init__.py``): no answer
MAX_CANDIDATES = 50
#: ``exists(rel)``: a regular file of the project at that clean relative path (the caller
#: refuses anything with ``..``, a drive, ``:`` or a leading slash)
type Exists = Callable[[str], bool]


def _mapped(
    report: Report,
    rparts: tuple[str, ...],
    mapping: tuple[tuple[str, ...], tuple[str, ...]],
    folded: bool,
) -> tuple[Status, FileData | None]:
    p, q = mapping
    if rparts[: len(q)] != q:
        return "absent", None  # not below Q: the mapping says nothing (caller goes on)
    want = p + rparts[len(q) :]
    for path in report.names.get(rparts[-1].casefold(), ()):
        if _parts(path, folded) == want:
            return "found", report.files[path]
    return "absent", None


def lookup(
    report: Report, rel: str, root: str, exists: Exists | None = None
) -> tuple[Status, FileData | None]:
    """The data of the file ``rel`` (relative to the project folder ``root``, ``/``): "found"
    with it, "absent" (the report knows no file of that name) or "ambiguous" (no answer: do not
    guess, show nothing).

    *Exact*: the report's path is ``rel`` or an absolute path that is that file under ``root``
    (Windows paths ignore case). Otherwise the report's paths *start elsewhere* than the
    project — Docker's ``/app``, a sub-project of a monorepo — and a candidate with the same
    file name gives a **mapping**: its report prefix ``P`` is cut and ``Q``, the diff file's
    own prefix, put in front. A mapping counts only when **other** report entries vouch for it:
    among up to :data:`VOUCHERS` other entries under ``P``, ``Q + the rest`` is an existing file
    (``exists``). The mapping with the most vouchers wins; a tie or none is "ambiguous". The one
    exception: no other entry under ``P`` at all, then a common tail of two or more components
    is enough. A mapping once chosen is kept with the report (it also tells that a file the
    mapped report lacks is "absent").

    A candidate that is **another file of the project** gives no mapping: ``app1/models.py``
    of the report says nothing about a new ``app2/models.py``, whatever else the two folders
    have in common."""
    folded = is_windows_path(root)
    rel = normal_path(rel)
    key = rel.casefold() if folded else rel
    name = rel.rsplit("/", 1)[-1].casefold()
    cands = report.names.get(name, ())
    exact = []
    for path in cands:
        if _is_absolute(path):
            inside = rel_under(path, root)
            if inside is not None and (inside.casefold() if folded else inside) == key:
                exact.append(path)
        elif (path.casefold() if folded else path) == key:
            exact.append(path)
    if len(exact) == 1:
        return "found", report.files[exact[0]]
    if exact:
        return "ambiguous", None
    rparts = _parts(rel, folded)
    known = report.mappings.get(root)
    if known is not None and rparts[: len(known[1])] == known[1]:
        return _mapped(report, rparts, known, folded)
    if not cands:
        return "absent", None
    if exists is None:
        return "ambiguous", None
    if len(cands) > MAX_CANDIDATES:
        return "ambiguous", None
    entries = [(other, "/".join(_parts(other, folded))) for other in report.files]
    best: list[tuple[str, tuple[tuple[str, ...], tuple[str, ...]]]] = []
    top = -1
    for path in cands:
        if _is_absolute(path) and rel_under(path, root) is not None:
            continue  # a file of this project, and not this one
        cparts = _parts(path, folded)
        k = 0
        while k < min(len(cparts), len(rparts)) and cparts[-1 - k] == rparts[-1 - k]:
            k += 1
        p, q = cparts[: len(cparts) - k], rparts[: len(rparts) - k]
        if not p and not q:
            continue
        if not _is_absolute(path) and exists(path):
            continue  # relative to the project, and another file of it
        if any(
            exists("/".join((*q[:i], *cparts[j:])))
            for i in range(len(q) + 1)
            for j in range(len(p))  # a longer tail than the one in common with rel
        ):
            continue
        prefix = "/".join(p) + "/" if p else ""
        others = 0
        vouched = 0
        for other, o in entries:
            if other == path:
                continue
            if p and not o.startswith(prefix):
                continue
            others += 1
            rest = o[len(prefix) :]
            if exists("/".join((*q, rest)) if q else rest):
                vouched += 1
            if others >= VOUCHERS:
                break
        if vouched == 0 and not (others == 0 and k >= 2):
            continue
        if vouched > top:
            best, top = [], vouched
        if vouched == top:
            best.append((path, (p, q)))
    if len(best) != 1:
        return "ambiguous", None
    path, mapping = best[0]
    if top > 0:
        report.mappings[root] = mapping
    return "found", report.files[path]


def is_test_path(rel: str) -> bool:
    """A test file by its path: ``test_*.py``, ``*_test.py``, ``conftest.py`` or anything under
    a folder named ``tests`` / ``test`` — files no report is expected to list."""
    parts = rel.casefold().split("/")
    base = parts[-1]
    return (
        any(d in ("tests", "test") for d in parts[:-1])
        or base == "conftest.py"
        or (base.startswith("test_") and base.endswith(".py"))
        or base.endswith("_test.py")
    )


def covers_siblings(report: Report, rel: str, root: str, exists: Exists) -> bool:
    """The report covers another file below the same top-level folder of the project as ``rel``
    (for a file in the project root: another file in the root) — so a file it lacks is a real
    gap, not a place the report never looks at."""
    folded = is_windows_path(root)
    rparts = _parts(normal_path(rel), folded)
    if not rparts:
        return False
    top = rparts[0] if len(rparts) > 1 else None
    mapping = report.mappings.get(root)
    checked = 0
    for path in report.files:
        mine: tuple[str, ...] | None = None
        if _is_absolute(path):
            inside = rel_under(path, root)
            mine = _parts(inside, folded) if inside else None
        elif not path.startswith(".."):
            mine = _parts(path, folded)
        if mine is None and mapping is not None:
            parts = _parts(path, folded)
            if parts[: len(mapping[0])] == mapping[0]:
                mine = mapping[1] + parts[len(mapping[0]) :]
        if (
            mine is not None
            and mine != rparts
            and ((len(mine) == 1) if top is None else (len(mine) > 1 and mine[0] == top))
        ):
            return True
        if mine is None and top is not None and checked < VOUCHERS:
            # a Docker or sub-project path: does its tail from the folder's name exist?
            parts = _parts(path, folded)
            if top in parts[:-1]:
                checked += 1
                tail = parts[parts.index(top) :]
                if tail != rparts and exists("/".join(tail)):
                    return True
    return False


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
    tip = "The coverage data has no entry for this file, so its changed lines are not marked."
    return [
        HunkAnnotation(hunks[0].index, badges=(Badge(BADGE_KIND, "not in the coverage data", tip),))
    ]


def is_python(path: str) -> bool:
    return path.lower().endswith(PYTHON)
