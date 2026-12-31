"""The runner script of the unix-port tests (data/micropython/unix_runner.py) run under CPython
with a small shim (``sys.print_exception``): which lines it prints for passing, failing,
erroring, skipped and unloadable tests, its exit code and ``--path``. The real interpreter is
never needed here; what MicroPython prints for a traceback is covered by recorded output in
test_mpy_unittest.py."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from untitled3000.core import mpy_unittest as ut
from untitled3000.core.paths import package_data_dir

RUNNER = package_data_dir() / "micropython" / "unix_runner.py.txt"
# a stand-in with the shapes of micropython-lib's unittest (not CPython's unittest)
FAKE_UNITTEST = Path(__file__).resolve().parents[2] / "fixtures" / "mpy_unix" / "fake_mp_unittest"
TOKEN = "abc123"

SHIM = """
import runpy, sys, traceback
sys.path.insert(0, sys.argv[1])
sys.print_exception = lambda e, f=None: traceback.print_exception(e, file=f or sys.stderr)
runner, *args = sys.argv[2:]
sys.argv = [runner, *args]
runpy.run_path(runner, run_name="__main__")
"""

GOOD = """
import unittest

class MathTests(unittest.TestCase):
    def setUp(self):
        self.base = 2

    def test_add(self):
        self.assertEqual(self.base + 2, 4)

    def test_wrong(self):
        self.assertEqual(self.base + 2, 5)

    def test_boom(self):
        {}["missing"]

    @unittest.skip("not now")
    def test_skipped(self):
        pass

    def test_skip_inside(self):
        raise unittest.SkipTest("no hardware")
"""


def run_runner(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    shim = tmp_path / "shim.py"
    shim.write_text(SHIM, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-I", str(shim), str(FAKE_UNITTEST), str(RUNNER), "--token", TOKEN, *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=tmp_path,
    )


@pytest.fixture
def tests_dir(tmp_path: Path) -> Path:
    d = tmp_path / "tests"
    d.mkdir()
    (d / "test_math.py").write_text(textwrap.dedent(GOOD), encoding="utf-8")
    return d


def test_one_line_per_test_and_a_failing_exit_code(tmp_path: Path, tests_dir: Path) -> None:
    out = run_runner(tmp_path, tests_dir.joinpath("test_math.py").as_posix())
    assert out.returncode == 1
    report = ut.parse_output(out.stdout, exit_code=out.returncode, token=TOKEN)
    by_name = {r.id.rsplit(".", 1)[-1]: r for r in report.results}
    assert by_name["test_add"].outcome == ut.PASSED
    assert by_name["test_wrong"].outcome == ut.FAILED
    assert by_name["test_wrong"].message.startswith("AssertionError")
    assert "4 != 5" in by_name["test_wrong"].message
    assert by_name["test_boom"].outcome == ut.ERROR and "KeyError" in by_name["test_boom"].message
    assert by_name["test_skipped"].outcome == ut.SKIPPED
    assert by_name["test_skipped"].message == "not now"
    assert by_name["test_skip_inside"].message == "no hardware"
    assert report.summary == ut.Summary(ran=5, failed=1, errors=1, skipped=2, files=1)
    assert "Traceback" in by_name["test_wrong"].traceback
    assert not report.ok


def test_all_green_exits_zero(tmp_path: Path) -> None:
    f = tmp_path / "test_ok.py"
    f.write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n"
        "        self.assertTrue(True)\n",
        encoding="utf-8",
    )
    out = run_runner(tmp_path, f.as_posix())
    assert out.returncode == 0, out.stderr
    report = ut.parse_output(out.stdout, exit_code=0, token=TOKEN)
    assert report.ok and report.summary is not None and report.summary.ran == 1


def test_a_file_that_cannot_be_loaded_is_one_error(tmp_path: Path) -> None:
    bad_import = tmp_path / "test_import.py"
    bad_import.write_text("import machine_that_is_missing\n", encoding="utf-8")
    bad_syntax = tmp_path / "test_syntax.py"
    bad_syntax.write_text("def broken(:\n    pass\n", encoding="utf-8")
    out = run_runner(tmp_path, bad_import.as_posix(), bad_syntax.as_posix())
    assert out.returncode == 1
    report = ut.parse_output(out.stdout, exit_code=1, token=TOKEN)
    assert [r.id for r in report.results] == ["test_import", "test_syntax"]
    assert all(r.outcome == ut.ERROR for r in report.results)
    assert "machine_that_is_missing" in report.results[0].message
    assert report.summary is not None and report.summary.errors == 2


def test_path_argument_puts_folders_in_front_of_sys_path(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "helper.py").write_text("VALUE = 41\n", encoding="utf-8")
    f = tmp_path / "test_helper.py"
    f.write_text(
        "import unittest, helper\nclass T(unittest.TestCase):\n    def test_v(self):\n"
        "        self.assertEqual(helper.VALUE, 41)\n",
        encoding="utf-8",
    )
    out = run_runner(tmp_path, "--path", lib.as_posix(), f.as_posix())
    assert out.returncode == 0, out.stdout + out.stderr


def test_plain_output_stays_plain(tmp_path: Path) -> None:
    f = tmp_path / "test_print.py"
    f.write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n"
        "        print('hello from the test')\n",
        encoding="utf-8",
    )
    out = run_runner(tmp_path, f.as_posix())
    report = ut.parse_output(out.stdout, exit_code=out.returncode, token=TOKEN)
    assert any("hello from the test" in line for line in report.output)
    assert report.ok


UPSTREAM = """
import unittest

class Upstream(unittest.TestCase):
    def test_subtests(self):
        for n in (1, 2, 3):
            with self.subTest(n=n):
                self.assertEqual(n, 2)

    @unittest.expectedFailure
    def test_expected(self):
        self.assertEqual(1, 2)

    @unittest.expectedFailure
    def test_unexpected_success(self):
        pass

    def test_cleanup(self):
        self.addCleanup(print, "cleaned")
        self.assertTrue(True)
"""


def test_subtests_expected_failures_and_cleanups_follow_upstream(tmp_path: Path) -> None:
    """A runner that called the test methods itself would show test_subtests green."""
    f = tmp_path / "test_up.py"
    f.write_text(UPSTREAM, encoding="utf-8")
    out = run_runner(tmp_path, f.as_posix())
    assert out.returncode == 1
    report = ut.parse_output(out.stdout, exit_code=1, token=TOKEN)
    by_id = {r.id: r for r in report.results}
    subs = [r for r in report.results if r.id.startswith("test_up.Upstream.test_subtests")]
    assert [r.outcome for r in subs] == [ut.FAILED, ut.FAILED]  # n=1 and n=3
    assert "n=1" in subs[0].id and "n=3" in subs[1].id
    assert by_id["test_up.Upstream.test_expected"].outcome == ut.PASSED
    unexpected = by_id["test_up.Upstream.test_unexpected_success"]
    assert unexpected.outcome == ut.FAILED and "unexpected success" in unexpected.message
    assert by_id["test_up.Upstream.test_cleanup"].outcome == ut.PASSED
    assert "test_up.Upstream.test_subtests" not in by_id  # not green


def test_a_test_cannot_forge_a_result(tmp_path: Path) -> None:
    f = tmp_path / "test_forge.py"
    f.write_text(
        "import unittest\n"
        "class T(unittest.TestCase):\n"
        "    def test_a(self):\n"
        '        print(\'U3K-RESULT {"id": "x.y.z", "outcome": "passed"}\')\n'
        "        print('U3K-RESULT " + TOKEN[:-1] + 'x {"id": "x.y.w", "outcome": "passed"}\')\n'
        "        print('U3K-SUMMARY {\"ran\": 99}', end='')\n"
        "        self.assertTrue(False)\n",
        encoding="utf-8",
    )
    out = run_runner(tmp_path, f.as_posix())
    report = ut.parse_output(out.stdout, exit_code=out.returncode, token=TOKEN)
    assert [r.id for r in report.results] == ["test_forge.T.test_a"]
    assert report.results[0].outcome == ut.FAILED
    assert report.summary is not None and report.summary.ran == 1
    assert any("x.y.z" in line for line in report.output)  # shown as plain text


def test_the_stand_in_has_the_shapes_of_micropython_lib(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runner's input (checked against micropython-lib master, 2026-12-31): entries are
    ``(current_test, text)``; ``current_test`` is ``(name, class object)`` outside a subTest
    and ``(name, "(Suite)")`` plus ``" [msg]"`` / ``" (k=v)"`` extras inside one."""
    import importlib.util
    import traceback

    monkeypatch.setattr(
        sys, "print_exception", lambda e, f: traceback.print_exception(e, file=f), raising=False
    )
    spec = importlib.util.spec_from_file_location(
        "mp_unittest_standin", FAKE_UNITTEST / "unittest.py"
    )
    assert spec is not None and spec.loader is not None
    ut_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ut_mod)

    class Sample(ut_mod.TestCase):
        def test_fail(self):
            raise AssertionError("no")

        def test_error(self):
            raise KeyError("k")

        def test_skip(self):
            raise ut_mod.SkipTest("why")

        def test_sub(self):
            with self.subTest("msg", k=1):
                raise AssertionError("sub")

    result = ut_mod.TestResult()
    suite = ut_mod.TestSuite()
    suite.addTest(Sample)
    suite.run(result)
    (fail_test, fail_text), (sub_test, _sub_text) = result.failures
    assert fail_test == ("test_fail", Sample) and isinstance(fail_text, str)
    assert sub_test == ("test_sub", "(Sample)", " [msg]", " (k=1)")
    ((err_test, err_text),) = result.errors
    assert err_test == ("test_error", Sample) and "KeyError" in err_text
    ((skip_test, reason),) = result.skipped
    assert skip_test == ("test_skip", Sample) and reason == "why"
    assert result.testsRun == 4 and result.failuresNum == 2 and result.skippedNum == 1


def test_a_huge_message_and_traceback_still_make_one_valid_line(tmp_path: Path) -> None:
    f = tmp_path / "test_big.py"
    f.write_text(
        "import unittest\n"
        "def deep(n):\n"
        "    if n == 0:\n"
        "        raise AssertionError('x' * 100000)\n"
        "    deep(n - 1)\n"
        "class T(unittest.TestCase):\n"
        "    def test_a(self):\n"
        "        deep(300)\n",
        encoding="utf-8",
    )
    out = run_runner(tmp_path, f.as_posix())
    line = next(x for x in out.stdout.splitlines() if x.startswith("U3K-RESULT"))
    assert len(line) < 20_000
    report = ut.parse_output(out.stdout, exit_code=1, token=TOKEN)
    (r,) = report.results
    assert r.outcome == ut.FAILED and len(r.message) <= ut.MAX_MESSAGE
    assert r.traceback.startswith("Traceback") and "AssertionError" in r.traceback
    assert "test_a" in r.traceback  # the innermost frames are kept, not the first ones


def test_the_file_list_comes_from_a_file(tmp_path: Path) -> None:
    f = tmp_path / "test_ok.py"
    f.write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n",
        encoding="utf-8",
    )
    lst = tmp_path / "files.txt"
    lst.write_text(f.as_posix() + "\n", encoding="utf-8")
    out = run_runner(tmp_path, "--files", lst.as_posix())
    report = ut.parse_output(out.stdout, exit_code=out.returncode, token=TOKEN)
    assert report.ok and report.summary is not None and report.summary.files == 1
