"""tools/release_check.py: tag vs pyproject version, the changelog section, stamping."""

from __future__ import annotations

import datetime as dt
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def rc() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "release_check", ROOT / "tools" / "release_check.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look the module up
    spec.loader.exec_module(mod)
    return mod


PYPROJECT = '[project]\nname = "x"\nversion = "0.2.0"\n'
RELEASED = """# Changelog

## [Unreleased]

## [0.2.0] - 2027-01-15

### Added
- Two.

## [0.1.0] - 2026-12-01

- One.
"""
PENDING = """# Changelog

## [Unreleased]

### Added
- Two.

## [0.1.0] - 2026-12-01

- One.

[unreleased]: https://github.com/o/r/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/o/r/releases/tag/v0.1.0
"""


def test_ready_release_prints_its_notes(rc: ModuleType) -> None:
    report = rc.check("v0.2.0", PYPROJECT, RELEASED)
    assert report.ok, report.problems
    assert report.notes == "### Added\n- Two.\n"


def test_tag_mismatch(rc: ModuleType) -> None:
    report = rc.check("v0.3.0", PYPROJECT, RELEASED)
    assert report.problems == ["tag v0.3.0 does not match pyproject.toml version 0.2.0"]
    report = rc.check("0.2.0", PYPROJECT, RELEASED)
    assert "must start with 'v'" in report.problems[0]


def test_missing_section_or_changelog(rc: ModuleType) -> None:
    report = rc.check("v0.2.0", PYPROJECT, PENDING)
    assert len(report.problems) == 1 and "no '## [0.2.0] - YYYY-MM-DD'" in report.problems[0]
    assert "--stamp" in report.problems[0]
    assert rc.check("v0.2.0", PYPROJECT, None).problems == ["CHANGELOG.md is missing"]


def test_undated_or_empty_section(rc: ModuleType) -> None:
    undated = RELEASED.replace("## [0.2.0] - 2027-01-15", "## [0.2.0]")
    assert "has no date" in rc.check("v0.2.0", PYPROJECT, undated).problems[0]
    bad_date = RELEASED.replace("2027-01-15", "2027-02-31")
    assert "invalid date" in rc.check("v0.2.0", PYPROJECT, bad_date).problems[0]
    empty = RELEASED.replace("### Added\n- Two.\n", "")
    assert "is empty" in rc.check("v0.2.0", PYPROJECT, empty).problems[0]


def test_stamp_then_check(rc: ModuleType) -> None:
    out = rc.stamp("v0.2.0", PYPROJECT, PENDING, dt.date(2027, 1, 15))
    assert "## [Unreleased]\n\n## [0.2.0] - 2027-01-15\n\n### Added" in out
    assert "[unreleased]: https://github.com/o/r/compare/v0.2.0...HEAD" in out
    assert "[0.2.0]: https://github.com/o/r/compare/v0.1.0...v0.2.0" in out
    assert rc.check("v0.2.0", PYPROJECT, out).ok
    with pytest.raises(ValueError, match="does not match"):
        rc.stamp("v9.0.0", PYPROJECT, PENDING, dt.date(2027, 1, 15))
    with pytest.raises(ValueError, match="already has a section"):
        rc.stamp("v0.2.0", PYPROJECT, out, dt.date(2027, 1, 16))


def test_main_stamps_writes_notes_and_exit_codes(
    rc: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    log = tmp_path / "CHANGELOG.md"
    log.write_bytes(PENDING.replace("\n", "\r\n").encode())
    today = dt.date(2027, 1, 15)
    assert rc.main(["v0.2.0"], root=tmp_path, today=today) == 1
    assert "no '## [0.2.0]" in capsys.readouterr().err
    notes = tmp_path / "out" / "notes.md"
    code = rc.main(["v0.2.0", "--stamp", "--notes-file", str(notes)], root=tmp_path, today=today)
    assert code == 0
    captured = capsys.readouterr()
    expected = "### Added\n- Two.\n\n" + rc.INSTALL_FOOTER.format(tag="v0.2.0")
    assert captured.out == expected and "ready to tag" in captured.err
    assert notes.read_text(encoding="utf-8") == expected
    stamped = log.read_bytes().decode()
    assert "## [0.2.0] - 2027-01-15\r\n" in stamped and "\r\n\n" not in stamped  # CRLF kept
    assert rc.main(["v0.2.0", "--stamp"], root=tmp_path, today=today) == 1  # twice: refused
    assert rc.main(["v0.2.0"], root=tmp_path, today=today) == 0


def test_release_notes_end_with_the_installing_footer(rc: ModuleType) -> None:
    notes = rc.release_notes("### Fixed\n- One.\n\n", "v0.2.2")
    section, footer = notes.split("\n\n### Installing\n", 1)
    assert section == "### Fixed\n- One." and notes.endswith("install.md).\n")
    assert "{" not in notes  # every placeholder filled in
    # one entry per OS: Windows SmartScreen, Linux chmod, the macOS steps
    assert "**Windows**" in footer and "More info → Run anyway" in footer
    assert "**Linux**" in footer and "chmod +x" in footer
    assert "**macOS**" in footer and "Apple silicon only" in footer
    assert "notarised" in footer and "Developer ID" in footer  # a normal drag to Applications
    assert "up to 0.9.0" in footer  # the one sentence for the older, ad-hoc signed packages
    assert 'xattr -dr com.apple.quarantine "/Applications/Untitled 3000.app"' in footer
    assert "Privacy & Security → Open Anyway" in footer
    assert "right-click" not in footer.lower() and "control-click" not in footer.lower()
    assert "/blob/v0.2.2/docs/user/install.md)" in footer
    assert (ROOT / "docs" / "user" / "install.md").is_file()


def test_the_install_guide_has_the_same_macos_steps(rc: ModuleType) -> None:
    guide = (ROOT / "docs" / "user" / "install.md").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    command = 'xattr -dr com.apple.quarantine "/Applications/Untitled 3000.app"'
    for text in (guide, readme, rc.INSTALL_FOOTER):
        assert command in text
        assert "Open Anyway" in text
        assert "Control-click" not in text  # does not open unnotarised apps since macOS 15


def test_package_version_comes_from_pyproject() -> None:
    import tomllib
    from pathlib import Path

    import untitled3000

    data = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert untitled3000.__version__ == data["project"]["version"]


# -- development versions between releases --------------------------------------------------------
DEV_PYPROJECT = '[project]\nname = "x"\nversion = "0.2.0.dev0"\n'
LOCK = (
    'version = 1\n\n[[package]]\nname = "other"\nversion = "0.2.0.dev0"\n\n'
    '[[package]]\nname = "x"\nversion = "0.2.0.dev0"\nsource = { editable = "." }\n'
)


def test_a_development_version_is_never_tagged(rc: ModuleType) -> None:
    for tag in ("v0.2.0", "v0.2.0.dev0", "v0.2.0-dev.0"):
        report = rc.check(tag, DEV_PYPROJECT, RELEASED)
        assert len(report.problems) == 1, tag
        assert "development version 0.2.0.dev0" in report.problems[0]
        assert "release_check.py v0.2.0 --stamp" in report.problems[0]


def test_stamp_releases_a_development_version(
    rc: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "pyproject.toml").write_text(DEV_PYPROJECT, encoding="utf-8")
    (tmp_path / "uv.lock").write_text(LOCK, encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text(PENDING, encoding="utf-8")
    today = dt.date(2027, 1, 15)
    with pytest.raises(ValueError, match="does not match"):
        rc.stamp("v0.2.1", DEV_PYPROJECT, PENDING, today)
    assert rc.main(["v0.2.1", "--stamp"], root=tmp_path, today=today) == 1
    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == DEV_PYPROJECT  # untouched
    assert rc.main(["v0.2.0", "--stamp"], root=tmp_path, today=today) == 0
    err = capsys.readouterr().err
    assert "0.2.0.dev0 -> 0.2.0 in pyproject.toml and uv.lock" in err and "ready to tag" in err
    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == DEV_PYPROJECT.replace(
        "0.2.0.dev0", "0.2.0"
    )
    lock = (tmp_path / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "x"\nversion = "0.2.0"\n' in lock
    assert 'name = "other"\nversion = "0.2.0.dev0"' in lock  # only the project's entry
    assert "## [0.2.0] - 2027-01-15" in (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8")
    assert rc.main(["v0.2.0"], root=tmp_path, today=today) == 0


def test_this_repository_version_is_a_release_or_a_development_version(rc: ModuleType) -> None:
    from untitled3000.core import semver

    version = rc.project_version((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    parsed = semver.parse_tag(version)  # what the update check compares
    assert parsed is not None, version
    assert parsed.is_development == (rc.dev_release(version) is not None)


def _git(cwd: Path, *args: str) -> str:
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath="]
    out = subprocess.run(
        ["git", *ident, *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return out.stdout.strip()


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_require_on_refuses_a_tag_off_the_branch(rc: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text(RELEASED, encoding="utf-8")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "one")
    _git(tmp_path, "tag", "v0.2.0")
    assert rc.ancestor_problem("v0.2.0", "main", tmp_path) is None
    assert rc.main(["v0.2.0", "--require-on", "main"], root=tmp_path) == 0
    _git(tmp_path, "switch", "-q", "-c", "side")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "side")
    _git(tmp_path, "tag", "-f", "v0.2.0")
    problem = rc.ancestor_problem("v0.2.0", "main", tmp_path)
    assert problem is not None and "not on main" in problem
    assert rc.main(["v0.2.0", "--require-on", "main"], root=tmp_path) == 1
    assert rc.main(["v0.2.0"], root=tmp_path) == 0  # only with --require-on
    missing = rc.ancestor_problem("v9.9.9", "main", tmp_path)
    assert missing is not None and "not found" in missing
