"""core/mpy_unittest: recorded runner output (a traceback, an ImportError, a syntax error) ->
results mapped to the local project, the pane text, JUnit XML."""

from __future__ import annotations

from pathlib import Path
from xml.etree import ElementTree

from untitled3000.core import mpy_unittest as ut
from untitled3000.core.mpy_paths import DevicePathMapper

RECORDED = (
    Path(__file__).resolve().parents[1] / "fixtures" / "mpy_unix" / "run_output.txt"
).read_text(encoding="utf-8")
ROOT = Path("C:/work/demo") if Path("C:/").anchor == "C:\\" else Path("/work/demo")
MAPPERS = (DevicePathMapper(ROOT, "/proj"),)


def parsed(exit_code: int | None = 1) -> ut.RunReport:
    return ut.parse_output(RECORDED, MAPPERS, exit_code)


def test_results_summary_and_plain_output() -> None:
    r = parsed()
    assert [x.outcome for x in r.results] == ["passed", "failed", "skipped", "error", "error"]
    assert r.summary == ut.Summary(5, 1, 2, 1, 3)
    assert r.output == ("Preparing noise", "hello from a test")
    assert not r.ok and len(r.failures) == 3


def test_failure_line_is_the_innermost_project_frame() -> None:
    wrong = parsed().results[1]
    # the unittest frame (/u3k/lib) is not a project file: the test's own line is shown
    assert wrong.path == ROOT / "tests" / "test_math.py"
    assert wrong.line == 12
    assert wrong.message == "AssertionError: 4 != 5"


def test_import_error_and_syntax_error_name_their_file_and_line() -> None:
    imp, syn = parsed().results[3:]
    assert (imp.path, imp.line) == (ROOT / "tests" / "test_pins.py", 1)
    assert (syn.path, syn.line) == (ROOT / "tests" / "test_syntax.py", 3)


def test_unmapped_file_keeps_the_container_path() -> None:
    r = ut.parse_output(RECORDED, (), 1)
    assert r.results[1].path is None and r.results[1].line == 0
    assert r.results[1].file == "/proj/tests/test_math.py"


def test_markers_need_the_line_start_and_the_token() -> None:
    ok = 'U3K-RESULT tk {"id": "a.b.c", "outcome": "passed"}'
    p = ut.parse_line(ok, token="tk")
    assert p.kind == "result" and p.result is not None and p.result.id == "a.b.c"
    assert ut.parse_line("text " + ok, token="tk").kind == "text"  # not at the line start
    assert ut.parse_line(ok, token="other").kind == "text"  # another token
    assert ut.parse_line(ok.replace("tk ", ""), token="tk").kind == "text"  # none
    assert ut.parse_line("U3K-RESULT tk {not json", token="tk").kind == "text"
    assert ut.parse_line("U3K-RESULT tk [1]", token="tk").kind == "text"
    odd = ut.parse_line('U3K-RESULT {"id": "x", "outcome": "weird"}').result
    assert odd is not None and odd.outcome == ut.ERROR


def test_plain_output_is_bounded_and_blank_lines_are_dropped() -> None:
    parser = ut.RunParser()
    for i in range(ut.MAX_PLAIN_LINES + 5):
        parser.feed(f"line {i}")
        parser.feed("")
    report = parser.finish(0)
    assert len(report.output) == ut.MAX_PLAIN_LINES and report.dropped == 5
    assert report.output[-1] == f"line {ut.MAX_PLAIN_LINES + 4}"


def test_exit_code_without_failures_is_said() -> None:
    r = ut.parse_output('U3K-SUMMARY {"ran": 1, "files": 1}\n', (), 7)
    assert "exit code 7" in ut.format_summary(r) and not r.ok


def test_fatal_and_crash_text() -> None:
    r = ut.parse_output("U3K-FATAL unittest is not available: x\n", (), 3)
    assert r.fatal and r.summary is None and not r.ok
    assert ut.crash_text(r).startswith("unittest is not available")
    r2 = ut.parse_output("Traceback (most recent call last):\nOSError: boom\n", (), 1)
    assert "OSError: boom" in ut.crash_text(r2)


def test_pane_text() -> None:
    r = parsed()
    assert ut.format_result(r.results[0]) == "ok    test_math.MathTests.test_add"
    assert ut.format_result(r.results[1]).startswith("FAIL  test_math.MathTests.test_wrong - ")
    assert (
        ut.format_summary(r) == "Ran 5 tests in 3 files: FAILED (failures=1, errors=2, skipped=1)"
    )
    assert ut.format_summary(ut.RunReport()) == "The tests did not finish."


def test_junit_xml() -> None:
    xml = ut.junit_xml(parsed().results)
    suite = ElementTree.fromstring(xml).find("testsuite")
    assert suite is not None
    assert suite.attrib["tests"] == "5" and suite.attrib["failures"] == "1"
    assert suite.attrib["errors"] == "2" and suite.attrib["skipped"] == "1"
    case = suite.findall("testcase")[1]
    assert case.attrib["classname"] == "test_math.MathTests" and case.attrib["name"] == "test_wrong"
    assert case.attrib["line"] == "12"
    failure = case.find("failure")
    assert failure is not None and "4 != 5" in (failure.text or "")
    assert suite.findall("testcase")[2].find("skipped") is not None


def test_junit_drops_characters_xml_cannot_hold() -> None:
    r = ut.MpyTestResult("m.T.t", "f.py", 1, ut.FAILED, "bad \x00 char", 0.0, "tb \x0b")
    ElementTree.fromstring(ut.junit_xml([r]))  # parses


def test_unittests_own_progress_lines_are_not_shown_twice() -> None:
    parser = ut.RunParser()
    lines = [
        "test_a (T) ... ok",
        "test_b (T) ...hello",
        " ok",
        "test_c (T) ... FAIL",
        " skipped: x",
        "real output",
        "test_d (T) ...",
    ]
    for ln in lines:
        parser.feed(ln)
    assert list(parser.finish(0).output) == ["hello", "real output"]


def test_a_long_traceback_keeps_its_header_and_its_end() -> None:
    frames = "".join(f'  File "/proj/m{i}.py", line {i}, in f\n' for i in range(1, 2000))
    tb = "Traceback (most recent call last):\n" + frames + "ValueError: bad\n"
    out = ut.clip_traceback(tb, 1000)
    assert len(out) <= 1100 and out.startswith("Traceback (most recent call last):\n")
    assert out.rstrip().endswith("ValueError: bad") and "m1999.py" in out and "m1.py" not in out
    assert ut.clip_traceback("short") == "short"
    # the clipped text still parses: the failing frame is the innermost one
    rec = {"id": "m.T.t", "file": "/proj/m.py", "outcome": "error", "traceback": tb}
    r = ut.resolve_result(rec, (DevicePathMapper(ROOT, "/proj"),))
    assert r.line == 1999 and r.path == ROOT / "m1999.py"
