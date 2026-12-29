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

SHIM = """
import runpy, sys, traceback
sys.print_exception = lambda e, f=None: traceback.print_exception(e, file=f or sys.stderr)
runner, *args = sys.argv[1:]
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
        [sys.executable, "-I", str(shim), str(RUNNER), *args],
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
    report = ut.parse_output(out.stdout, exit_code=out.returncode)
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
    report = ut.parse_output(out.stdout, exit_code=0)
    assert report.ok and report.summary is not None and report.summary.ran == 1


def test_a_file_that_cannot_be_loaded_is_one_error(tmp_path: Path) -> None:
    bad_import = tmp_path / "test_import.py"
    bad_import.write_text("import machine_that_is_missing\n", encoding="utf-8")
    bad_syntax = tmp_path / "test_syntax.py"
    bad_syntax.write_text("def broken(:\n    pass\n", encoding="utf-8")
    out = run_runner(tmp_path, bad_import.as_posix(), bad_syntax.as_posix())
    assert out.returncode == 1
    report = ut.parse_output(out.stdout, exit_code=1)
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
    report = ut.parse_output(out.stdout, exit_code=out.returncode)
    assert "hello from the test" in report.output
    assert report.ok
