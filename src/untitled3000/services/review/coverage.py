"""The coverage provider (order 70; no wx): marks on the changed lines no test ran and a badge
per hunk with the counts (``docs/dev/review-assist.md``, "Coverage").

The rules (parsing, matching the report's paths, counting) are
:mod:`untitled3000.core.review.coverage` (pure); this module finds the report, reads it off the
loop thread (cached by path, modification time and size) and decides whether the data still
fits the file.

**Which report**: the ``review.coverage_file`` setting (relative: to the project), else the
newest of ``<project>/.untitled/local/coverage/coverage.json`` (written by *Review: Run Tests
with Coverage*), ``<project>/coverage.json`` and ``<project>/coverage.xml``. A report that is a
link or junction, or sits behind one inside the project, is not used. Without a report the cost
is a few ``stat`` calls.

**Stale**: the file was saved after the tests started — ``started`` of ``run.json`` next to the
report, else the report's own time stamp, else its modification time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from untitled3000 import platform
from untitled3000.core.paths import rel_under
from untitled3000.core.project_state import LOCAL_REL
from untitled3000.core.review import coverage as cov
from untitled3000.core.review.annotations import DiffFacts, HunkAnnotation
from untitled3000.services.review.current import new_side_is_file

log = logging.getLogger(__name__)

PROVIDER_ID = "coverage"
#: where it sits in the merge (``ui/review_assist.py``): after complexity
ORDER = 70
FILE_SETTING = "review.coverage_file"
SETTINGS = (FILE_SETTING,)
#: reports kept parsed (by path)
CACHE_SIZE = 4
#: folder of the report that *Review: Run Tests with Coverage* makes, and its files
RUN_DIR = f"{LOCAL_REL}/coverage"
RUN_REPORT = "coverage.json"
RUN_INFO = "run.json"
#: the reports a project may keep in its root
ROOT_REPORTS = ("coverage.json", "coverage.xml")
MAX_INFO = 65_536
MAX_SETTING = 4096


@dataclass(frozen=True, slots=True)
class CoverageSettings:
    """An immutable snapshot of the settings (taken on the GUI thread)."""

    file: str = ""


def settings_of(get: Callable[[str, Any], Any]) -> CoverageSettings:
    """The snapshot from ``settings.get`` (GUI thread); anything but a string is ``""``."""
    value = get(FILE_SETTING, "")
    if not isinstance(value, str) or len(value) > MAX_SETTING:
        return CoverageSettings()
    return CoverageSettings(value.strip())


def _regular(path: Path) -> os.stat_result | None:
    """``path``'s stat when it is a regular file that is not a link or junction."""
    try:
        if platform.is_redirected(path):
            return None
        st = path.stat()
    except OSError, ValueError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _clear(root: Path, rel: str) -> Path | None:
    """``root / rel`` when no folder on the way (below ``root``) is a link or junction."""
    here = root
    for part in rel.split("/")[:-1]:
        here = here / part
        if platform.is_redirected(here):
            return None
    return root / rel


def find_report(root: Path, setting: str = "") -> tuple[Path, os.stat_result] | None:
    """The report to read: the one ``setting`` names (relative to ``root``) when that is a
    regular file, else the newest of the standard places. Blocking (a few ``stat``)."""
    if setting:
        try:
            named = Path(setting) if Path(setting).is_absolute() else root / setting
        except ValueError, OSError:
            named = None
        st = _regular(named) if named is not None else None
        if named is not None and st is not None:
            return named, st
    best: tuple[Path, os.stat_result] | None = None
    for rel in (f"{RUN_DIR}/{RUN_REPORT}", *ROOT_REPORTS):
        path = _clear(root, rel)
        st = _regular(path) if path is not None else None
        if (
            path is not None
            and st is not None
            and (best is None or st.st_mtime_ns > best[1].st_mtime_ns)
        ):
            best = (path, st)
    return best


def started_of(report: Path, st: os.stat_result, stamp: float | None) -> float:
    """When the tests that made ``report`` started (epoch seconds): ``started`` of the
    ``run.json`` next to it, else the report's own time stamp, else its modification time."""
    info = report.with_name(RUN_INFO)
    if _regular(info) is not None:
        try:
            with open(info, "rb") as f:
                doc = json.loads(f.read(MAX_INFO))
            value = doc.get("started") if isinstance(doc, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                t = cov.sane(float(value))
                if t is not None:
                    return t
        except OSError, ValueError, RecursionError:
            pass
    return stamp if stamp is not None else st.st_mtime


class _Reports:
    """A small LRU of parsed reports by path; an entry holds while the modification time and
    size are the same (any thread)."""

    def __init__(self, size: int) -> None:
        self.size = size
        self._data: OrderedDict[str, tuple[int, int, cov.Report | None]] = OrderedDict()
        self._lock = threading.Lock()
        self.parses = 0  # reports actually parsed (tests)

    def get(self, path: Path, st: os.stat_result) -> tuple[cov.Report | None, bool]:
        """``(report, parsed now)``; the report is None when the file is not a usable one."""
        key = os.path.normcase(str(path))
        stamp = (st.st_mtime_ns, st.st_size)
        with self._lock:
            hit = self._data.get(key)
            if hit is not None and hit[:2] == stamp:
                self._data.move_to_end(key)
                return hit[2], False
        report: cov.Report | None = None
        if st.st_size <= cov.MAX_BYTES:
            try:
                with open(path, "rb") as f:
                    report = cov.parse(f.read(cov.MAX_BYTES + 1), path.name)
            except OSError:
                report = None
        self.parses += 1
        with self._lock:
            self._data[key] = (*stamp, report)
            while len(self._data) > self.size:
                self._data.popitem(last=False)
        return report, True


class CoverageProvider:
    """The ``coverage`` annotation provider."""

    def __init__(
        self,
        root_of: Callable[[Path | None], Path | None],
        settings: CoverageSettings | None = None,
        on_root: Callable[[Path], None] | None = None,
    ) -> None:
        #: the project folder of a file (``ReviewService.open_root``)
        self.root_of = root_of
        #: replaced by the GUI thread (``ui/review_assist.install_coverage``)
        self.settings = settings or CoverageSettings()
        #: told (any thread) which project a diff was for: the UI watches its reports
        self.on_root = on_root
        self.reports = _Reports(CACHE_SIZE)
        #: report files the UI watches (``path_key``s; GUI thread and ``on_root``)
        self.watched: set[str] = set()

    @property
    def id(self) -> str:
        return PROVIDER_ID

    async def annotate(self, facts: DiffFacts) -> list[HunkAnnotation]:
        if not facts.hunks or not facts.complete or facts.worktree is None or not facts.new_text:
            return []
        settings = self.settings
        found = await asyncio.to_thread(self.locate, facts, settings)
        if found is None:  # no report: the whole cost is a few stat calls
            return []
        root, rel, path, st = found
        if not await new_side_is_file(facts):
            return []
        result, parsed = await asyncio.to_thread(self.compute, facts, root, rel, path, st)
        if result and parsed and not await new_side_is_file(facts):
            return []  # the file changed while the report was read
        return result

    def locate(
        self, facts: DiffFacts, settings: CoverageSettings
    ) -> tuple[Path, str, Path, os.stat_result] | None:
        """Blocking: ``(project, the file's path in it, report, its stat)``; None: no report."""
        root = self.root_of(facts.worktree)
        if root is None or facts.worktree is None:
            return None
        if self.on_root is not None:
            try:
                self.on_root(root)
            except Exception:
                log.debug("coverage: watching the reports of %s failed", root, exc_info=True)
        rel = rel_under(str(facts.worktree), str(root))
        if not rel:
            return None
        report = find_report(root, settings.file)
        return None if report is None else (root, rel, report[0], report[1])

    def compute(
        self, facts: DiffFacts, root: Path, rel: str, path: Path, st: os.stat_result
    ) -> tuple[list[HunkAnnotation], bool]:
        """Blocking: any thread but the GUI's. ``(annotations, the report was parsed now)``."""
        report, parsed = self.reports.get(path, st)
        if report is None:
            return [], parsed
        status, data = cov.lookup(report, rel, str(root))
        if status == "ambiguous":
            return [], parsed
        if data is None:
            return (cov.not_in_data(facts.hunks) if cov.is_python(facts.path) else []), parsed
        stale = False
        try:
            file_time = facts.worktree.stat().st_mtime if facts.worktree else None
        except OSError:
            file_time = None
        if file_time is not None:
            stale = file_time > started_of(path, st, report.stamp)
        return cov.annotate(facts.hunks, data, stale=stale), parsed
