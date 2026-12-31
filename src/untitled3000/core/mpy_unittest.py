"""Results of MicroPython tests run on the unix port (pure; no I/O except in
:func:`write_junit`'s callers).

The runner script (``data/micropython/unix_runner.py.txt``) runs the ``unittest.TestCase`` classes
of the test files itself and prints, one line each::

    U3K-RESULT <token> {"id": "test_math.MathTests.test_add", "file": "/proj/tests/test_math.py",
                "outcome": "failed", "message": "AssertionError: 3 != 4",
                "traceback": "Traceback (most recent call last):\\n  File ...", "duration": 0.01}
    U3K-SUMMARY <token> {"ran": 4, "failed": 1, "errors": 0, "skipped": 1, "files": 2}
    U3K-FATAL <token> <text>          # the interpreter cannot run tests at all (no unittest / json)

``<token>`` is a random per-run string the host passes to the runner (``--token``); a marker
must start its line and carry it, so a test that prints something that looks like a marker
cannot forge a result (the runner writes a newline before every marker; empty plain lines are
dropped for that reason). Anything else the tests print is plain output.

This module turns the lines into :class:`MpyTestResult` values: the file is mapped from the
container path (``/proj/...``) back to the local file and the **line** is the innermost frame
of the traceback that lies in the project (the failing line; frames in the ``unittest`` library
are skipped because they are not project files). :func:`junit_xml` writes the same results as
JUnit XML (``<project>/.untitled/local/mpy-tests.xml``); the record shape is a contract (see
``docs/dev/micropython.md``).
"""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from untitled3000.core.mpy_paths import DevicePathMapper
from untitled3000.core.mpy_traceback import parse_tracebacks

RESULT_MARK = "U3K-RESULT "
SUMMARY_MARK = "U3K-SUMMARY "
FATAL_MARK = "U3K-FATAL "

PASSED = "passed"
FAILED = "failed"
ERROR = "error"
SKIPPED = "skipped"
OUTCOMES = (PASSED, FAILED, ERROR, SKIPPED)

MAX_PLAIN_LINES = 2000  # plain output lines kept per run (the last ones)
MAX_MESSAGE = 2000  # characters of a message / traceback kept per result
_BAD_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


@dataclass(frozen=True, slots=True)
class MpyTestResult:
    """One test (or one test file that could not be loaded)."""

    id: str  # "test_math.MathTests.test_add"; a file that failed to load: its module name
    file: str  # the local test file; the container path when it has no local copy
    line: int  # 1-based line to show (the failing line); 0 = unknown
    outcome: str  # PASSED / FAILED / ERROR / SKIPPED
    message: str = ""  # "AssertionError: 3 != 4", the skip reason, ...
    duration: float = 0.0  # seconds
    traceback: str = ""  # the board-style traceback text ("" for a pass / skip)
    path: Path | None = None  # local file of ``file`` (None: no local copy)

    @property
    def ok(self) -> bool:
        return self.outcome in (PASSED, SKIPPED)

    @property
    def failing(self) -> bool:
        return self.outcome in (FAILED, ERROR)

    def to_json(self) -> dict[str, Any]:
        """The record shape of the contract (``docs/dev/micropython.md``)."""
        return {
            "id": self.id,
            "file": self.file,
            "line": self.line,
            "outcome": self.outcome,
            "message": self.message,
            "duration": self.duration,
        }


@dataclass(frozen=True, slots=True)
class Summary:
    ran: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    files: int = 0


@dataclass(frozen=True, slots=True)
class ParsedLine:
    """One output line: a result, the summary, a fatal message or plain text."""

    kind: str  # "result" | "summary" | "fatal" | "text"
    text: str = ""
    result: MpyTestResult | None = None
    summary: Summary | None = None


@dataclass(frozen=True, slots=True)
class RunReport:
    results: tuple[MpyTestResult, ...] = ()
    summary: Summary | None = None
    fatal: str = ""
    exit_code: int | None = None
    output: tuple[str, ...] = ()  # the last plain lines (what the tests printed)
    dropped: int = 0  # plain lines before those that were not kept

    @property
    def failures(self) -> tuple[MpyTestResult, ...]:
        return tuple(r for r in self.results if r.failing)

    @property
    def ok(self) -> bool:
        """The run finished (summary seen), nothing failed and the exit code is 0."""
        return (
            self.summary is not None
            and not self.fatal
            and not self.failures
            and self.exit_code in (0, None)
        )


def clip(text: str, limit: int = MAX_MESSAGE) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def clip_traceback(text: str, limit: int = 8000) -> str:
    """A traceback cut to ``limit`` characters keeping its header and its **end** (the
    innermost frames and the exception line: the part that names the failing line)."""
    if len(text) <= limit:
        return text
    lines = [ln[:500] for ln in text.split("\n")]  # a huge message must not push the rest out
    kept: list[str] = []
    size = len(lines[0])
    for line in reversed(lines[1:]):
        size += len(line) + 1
        if size > limit and kept:
            break
        kept.append(line)
    return lines[0] + "\n" + "\n".join(reversed(kept))


_CHATTER_START = re.compile(r"^\w+ \([^)]*\) \.\.\.(?P<rest>.*)$")
_CHATTER_END = re.compile(r"^ ?(ok|FAIL|ERROR|skipped.*|expected failure.*|unexpected success.*)$")


def strip_chatter(line: str) -> str:
    """micropython-lib's unittest prints ``name (Class) ... ok`` itself; the editor shows
    its own result line for every test instead, so that part of a plain line is removed
    (what a test printed in between stays). Display only: nothing is parsed from it."""
    m = _CHATTER_START.match(line)
    if m is not None:
        line = m.group("rest")
    return "" if _CHATTER_END.match(line) else line


def _decode(line: str, mark: str) -> Any | None:
    if not line.startswith(mark):
        return None
    try:
        return json.loads(line[len(mark) :])
    except ValueError, RecursionError:
        return None


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _str(v: Any) -> str:
    return v if isinstance(v, str) else ""


def parse_line(line: str, mappers: Sequence[DevicePathMapper] = (), token: str = "") -> ParsedLine:
    """Classify one output line (without its line end). ``mappers``: container ↔ local
    folders (``/proj`` → the project folder, ...); ``token``: the run's token."""
    line = line.rstrip("\r\n")
    tok = f"{token} " if token else ""
    result_mark, summary_mark, fatal_mark = (
        m + tok for m in (RESULT_MARK, SUMMARY_MARK, FATAL_MARK)
    )
    data = _decode(line, result_mark)
    if isinstance(data, dict):
        return ParsedLine("result", result=resolve_result(data, mappers))
    data = _decode(line, summary_mark)
    if isinstance(data, dict):
        return ParsedLine(
            "summary",
            summary=Summary(
                _int(data.get("ran")),
                _int(data.get("failed")),
                _int(data.get("errors")),
                _int(data.get("skipped")),
                _int(data.get("files")),
            ),
        )
    if line.startswith(fatal_mark):
        return ParsedLine("fatal", text=line[len(fatal_mark) :].strip())
    return ParsedLine("text", text=line)


def local_file(container_path: str, mappers: Sequence[DevicePathMapper]) -> Path | None:
    for m in mappers:
        p = m.to_local(container_path)
        if p is not None:
            return p
    return None


def resolve_result(data: dict[str, Any], mappers: Sequence[DevicePathMapper]) -> MpyTestResult:
    """A ``U3K-RESULT`` record with its file mapped to the local project and its line taken
    from the traceback."""
    outcome = _str(data.get("outcome"))
    if outcome not in OUTCOMES:
        outcome = ERROR
    tb = clip_traceback(_str(data.get("traceback")))
    file = _str(data.get("file"))
    path = local_file(file, mappers) if file else None
    line = 0
    for t in reversed(parse_tracebacks(tb)):
        for frame in reversed(t.frames):
            p = local_file(frame.file, mappers)
            if p is not None:  # the innermost frame in the project: the failing line
                path, line = p, frame.line
                break
        if line:
            break
    duration = data.get("duration")
    return MpyTestResult(
        id=_str(data.get("id")) or "?",
        file=str(path) if path is not None else file,
        line=line,
        outcome=outcome,
        message=clip(_str(data.get("message"))),
        duration=float(duration) if isinstance(duration, (int, float)) else 0.0,
        traceback=tb,
        path=path,
    )


@dataclass(slots=True)
class RunParser:
    """Collects the lines of one run (``feed`` each line, then ``finish``)."""

    mappers: Sequence[DevicePathMapper] = ()
    token: str = ""
    results: list[MpyTestResult] = field(default_factory=list)
    summary: Summary | None = None
    fatal: str = ""
    output: deque[str] = field(default_factory=lambda: deque(maxlen=MAX_PLAIN_LINES))
    dropped: int = 0

    def feed(self, line: str) -> ParsedLine:
        p = parse_line(line, self.mappers, self.token)
        if p.kind == "text":
            p = ParsedLine("text", strip_chatter(p.text))
        if p.kind == "result" and p.result is not None:
            self.results.append(p.result)
        elif p.kind == "summary":
            self.summary = p.summary
        elif p.kind == "fatal":
            self.fatal = p.text
        elif p.text.strip():  # the runner's newline before a marker leaves empty lines
            if len(self.output) == MAX_PLAIN_LINES:
                self.dropped += 1
            self.output.append(p.text)
        return p

    def finish(self, exit_code: int | None) -> RunReport:
        return RunReport(
            tuple(self.results),
            self.summary,
            self.fatal,
            exit_code,
            tuple(self.output),
            self.dropped,
        )


def parse_output(
    text: str,
    mappers: Sequence[DevicePathMapper] = (),
    exit_code: int | None = None,
    token: str = "",
) -> RunReport:
    """All of a run's output at once (tests, recorded output)."""
    parser = RunParser(mappers, token)
    for line in text.splitlines():
        parser.feed(line)
    return parser.finish(exit_code)


def crash_text(report: RunReport, limit: int = 12) -> str:
    """Why a run produced no summary: the fatal message, else the tail of what it printed
    (the interpreter's own traceback of the runner or of a test file at top level)."""
    if report.fatal:
        return report.fatal
    tail = [x for x in report.output if x.strip()][-limit:]
    return "\n".join(tail)


# -- display ---------------------------------------------------------------------------------
def format_result(r: MpyTestResult) -> str:
    """The pane line of one result: ``ok`` / ``FAIL`` / ``ERROR`` / ``skip`` + the id."""
    tag = {PASSED: "ok   ", FAILED: "FAIL ", ERROR: "ERROR", SKIPPED: "skip "}[r.outcome]
    text = f"{tag} {r.id}"
    if r.outcome != PASSED and r.message:
        text += f" - {r.message.splitlines()[0]}"
    return text


def format_summary(report: RunReport) -> str:
    s = report.summary
    if s is None:
        return "The tests did not finish."
    bad = s.failed + s.errors
    state = "FAILED" if bad else "OK"
    if not bad and report.exit_code not in (0, None):
        state = f"exit code {report.exit_code} (the tests reported no failure)"
    tests = f"{s.ran} test{'s' if s.ran != 1 else ''}"
    files = f"{s.files} file{'s' if s.files != 1 else ''}"
    text = f"Ran {tests} in {files}: {state}"
    parts = []
    if s.failed:
        parts.append(f"failures={s.failed}")
    if s.errors:
        parts.append(f"errors={s.errors}")
    if s.skipped:
        parts.append(f"skipped={s.skipped}")
    return f"{text} ({', '.join(parts)})" if parts else text


# -- JUnit XML -------------------------------------------------------------------------------
def _xml_text(text: str) -> str:
    return _BAD_XML.sub("", text)


def junit_xml(results: Iterable[MpyTestResult], *, name: str = "micropython-unix") -> bytes:
    """The results as JUnit XML (one ``testsuite``; ``classname`` = the id without its last
    part, ``name`` = the last part, ``file`` / ``line`` attributes as pytest writes them)."""
    items = list(results)
    failures = sum(1 for r in items if r.outcome == FAILED)
    errors = sum(1 for r in items if r.outcome == ERROR)
    skipped = sum(1 for r in items if r.outcome == SKIPPED)
    total = sum(r.duration for r in items)
    suites = ElementTree.Element("testsuites")
    suite = ElementTree.SubElement(
        suites,
        "testsuite",
        name=name,
        tests=str(len(items)),
        failures=str(failures),
        errors=str(errors),
        skipped=str(skipped),
        time=f"{total:.3f}",
    )
    for r in items:
        classname, _, short = r.id.rpartition(".")
        case = ElementTree.SubElement(
            suite,
            "testcase",
            classname=_xml_text(classname),
            name=_xml_text(short or r.id),
            file=_xml_text(r.file),
            line=str(r.line),
            time=f"{r.duration:.3f}",
        )
        if r.outcome == FAILED or r.outcome == ERROR:
            tag = "failure" if r.outcome == FAILED else "error"
            kind = r.message.split(":", 1)[0] if r.message else ""
            el = ElementTree.SubElement(
                case, tag, message=_xml_text(r.message), type=_xml_text(kind)
            )
            el.text = _xml_text(r.traceback or r.message)
        elif r.outcome == SKIPPED:
            ElementTree.SubElement(case, "skipped", message=_xml_text(r.message))
    ElementTree.indent(suites)
    return ElementTree.tostring(suites, encoding="utf-8", xml_declaration=True)
