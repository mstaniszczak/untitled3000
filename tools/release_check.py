"""Release check: run by hand before tagging a release (docs/dev/packaging.md → Releases).

    uv run python tools/release_check.py v0.2.0            # check; print the release notes
    uv run python tools/release_check.py v0.2.0 --stamp    # first: Unreleased → [0.2.0] - today
    uv run python tools/release_check.py v0.2.0 --notes-file build/notes.md
    uv run python tools/release_check.py v0.2.0 --require-on origin/main   # (CI, tag pushed)

Checks that

* the tag is ``v`` + ``[project] version`` of ``pyproject.toml`` (a semantic version);
* ``CHANGELOG.md`` has a ``## [X.Y.Z] - YYYY-MM-DD`` section that is not empty;

with ``--require-on REF`` also that the tag's commit is on ``REF`` (``git merge-base
--is-ancestor <tag> REF``: the release workflow refuses a tag pushed on a commit that is not
on ``main``); and prints that section followed by the fixed *Installing* footer
(:data:`INSTALL_FOOTER`: how to start the packages the first time, per OS) — the GitHub
Release notes
(``gh release create vX.Y.Z --notes-file <file> …``). ``--stamp`` first renames
``## [Unreleased]`` to ``## [X.Y.Z] - <today>`` and adds a fresh, empty ``Unreleased``
above it (commit that before tagging). Exit code 0 = ready, 1 = a problem (printed).

Between releases the version is a PEP 440 development release, ``X.Y.Z.devN``: the check
reports it (never tagged — on a branch that is fine, the dry run of the release workflow
only warns), and ``vX.Y.Z --stamp`` releases it: ``pyproject.toml`` and the project's
entry in ``uv.lock`` become ``X.Y.Z`` (then ``uv sync`` updates the installed version).
After the release the version goes to the next ``.dev0`` (docs/dev/packaging.md).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from untitled3000.core import changelog, semver  # noqa: E402

_DATED = re.compile(r"^\d{4}-\d{2}-\d{2}$")
#: a PEP 440 development release of a release core: ``0.2.0.dev0``
_DEV = re.compile(r"^(?P<base>\d+\.\d+\.\d+)\.dev\d+$")

#: The end of every release's notes: how to start the packages the first time.
#: Keep it in line with docs/user/install.md (``{tag}``: the release's tag).
INSTALL_FOOTER = """\
### Installing

The first start may need one extra step:

- **Windows** (`…-win-x64-setup.exe` or `…-win-x64-portable.zip`): the editor and its setup \
are code-signed, but the certificate is new; if SmartScreen says \
"Windows protected your PC", choose **More info → Run anyway**.
- **Linux** (`…-linux-x86_64.AppImage`): make it executable, \
`chmod +x untitled3000-*-linux-x86_64.AppImage`, then run it.
- **macOS** (`…-macos-arm64.dmg`, Apple silicon only; Intel Macs are not supported): the app \
is ad-hoc signed, not notarised, so macOS refuses to open a downloaded copy (it may call it \
"damaged") until the download's quarantine flag is removed:
  1. Open the dmg and drag **Untitled 3000** to **Applications**.
  2. Remove the quarantine flag (Terminal, one line):
     `xattr -dr com.apple.quarantine "/Applications/Untitled 3000.app"`
  3. If macOS still blocks it: **System Settings → Privacy & Security → Open Anyway**.

Checksums: `SHA256SUMS.txt`. Details, updating and uninstalling: \
[Installing and updating](https://github.com/mstaniszczak/untitled3000/blob/{tag}/docs/user/install.md).
"""


def release_notes(section: str, tag: str) -> str:
    """The GitHub Release notes: the changelog section, then :data:`INSTALL_FOOTER`."""
    return section.rstrip("\n") + "\n\n" + INSTALL_FOOTER.format(tag=tag)


@dataclass(slots=True)
class Report:
    version: str = ""
    notes: str = ""
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def project_version(pyproject_text: str) -> str:
    return str(tomllib.loads(pyproject_text)["project"]["version"])


def project_name(pyproject_text: str) -> str:
    return str(tomllib.loads(pyproject_text)["project"]["name"])


def dev_release(version: str) -> str | None:
    """``X.Y.Z`` for the development version ``X.Y.Z.devN``, else ``None``."""
    m = _DEV.match(version)
    return m["base"] if m else None


def release_version(tag: str, pyproject_text: str) -> str:
    """The version ``tag`` releases: the pyproject version, or ``X.Y.Z`` of a development
    version ``X.Y.Z.devN``. :class:`changelog.StampError` when the tag does not match."""
    version = project_version(pyproject_text)
    release = dev_release(version) or version
    if tag != f"v{release}":
        raise changelog.StampError(f"tag {tag} does not match pyproject.toml version {version}")
    return release


def set_project_version(pyproject_text: str, version: str) -> str:
    """``pyproject.toml`` with ``[project] version`` set to ``version`` (only that line
    changes)."""
    old = project_version(pyproject_text)
    pattern = re.compile(r'(?m)^(version\s*=\s*)"' + re.escape(old) + '"')
    out, n = pattern.subn(lambda m: f'{m.group(1)}"{version}"', pyproject_text, count=1)
    if n != 1:
        raise changelog.StampError("pyproject.toml: no 'version = ...' line in [project]")
    return out


def set_lock_version(lock_text: str, name: str, version: str) -> str:
    """``uv.lock`` with the project's own package entry at ``version`` (what ``uv lock``
    writes after the pyproject change)."""
    pattern = re.compile(
        r'(?m)^(\[\[package\]\]\r?\nname = "' + re.escape(name) + r'"\r?\nversion = )"[^"]*"'
    )
    out, n = pattern.subn(lambda m: f'{m.group(1)}"{version}"', lock_text, count=1)
    if n != 1:
        raise changelog.StampError(f"uv.lock: no package entry for {name!r}")
    return out


def check(tag: str, pyproject_text: str, changelog_text: str | None) -> Report:
    """All the checks, as data (no file access, no printing)."""
    report = Report()
    version = project_version(pyproject_text)
    report.version = version
    base = dev_release(version)
    if base is not None:
        report.problems.append(
            f"pyproject.toml has the development version {version}, which is never tagged — "
            f"release it with: tools/release_check.py v{base} --stamp"
        )
        return report
    if semver.parse_tag(version) is None:
        report.problems.append(f"pyproject.toml version {version!r} is not a semantic version")
    if not tag.startswith("v"):
        report.problems.append(f"the tag must start with 'v' (v{version}), not {tag!r}")
    elif tag != f"v{version}":
        report.problems.append(f"tag {tag} does not match pyproject.toml version {version}")
    if changelog_text is None:
        report.problems.append("CHANGELOG.md is missing")
        return report
    log = changelog.parse(changelog_text)
    section = log.find(version)
    if section is None:
        hint = ""
        unreleased = log.unreleased
        if unreleased is not None and not unreleased.is_empty:
            hint = " (run with --stamp to release the Unreleased section)"
        report.problems.append(f"CHANGELOG.md has no '## [{version}] - YYYY-MM-DD' section{hint}")
        return report
    if section.date is None or not _DATED.match(section.date):
        report.problems.append(f"the {version} heading has no date: {section.heading!r}")
    else:
        try:
            dt.date.fromisoformat(section.date)
        except ValueError:
            report.problems.append(f"the {version} heading has an invalid date: {section.date}")
    if section.is_empty:
        report.problems.append(f"the {version} section of CHANGELOG.md is empty")
    report.notes = section.body.strip() + "\n"
    return report


def stamp(tag: str, pyproject_text: str, changelog_text: str, today: dt.date) -> str:
    """The changelog with ``Unreleased`` released as the pyproject version, or ``X.Y.Z`` of
    a development version ``X.Y.Z.devN`` (``tag`` must match it)."""
    version = release_version(tag, pyproject_text)
    return changelog.stamp(changelog_text, version, today.isoformat())


def ancestor_problem(tag: str, ref: str, root: Path) -> str | None:
    """Why the commit of ``tag`` is not on ``ref`` (``None``: it is), asked of git in
    ``root``."""
    git = shutil.which("git")
    if git is None:
        return "git is not on PATH: cannot check that the tag is on " + ref

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [git, *args], cwd=root, capture_output=True, text=True, check=False, timeout=60
        )

    for name in (f"refs/tags/{tag}^{{commit}}", f"{ref}^{{commit}}"):
        if run("rev-parse", "--verify", "--quiet", name).returncode != 0:
            return f"{name.split('^')[0]} not found (fetch the full history and the tags)"
    res = run("merge-base", "--is-ancestor", f"refs/tags/{tag}^{{commit}}", ref)
    if res.returncode == 1:
        return f"the commit of {tag} is not on {ref}: release only commits that are on it"
    if res.returncode != 0:
        return f"git merge-base failed: {res.stderr.strip()}"
    return None


def _write(path: Path, text: str) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:  # line endings kept as read
        f.write(text)


def _read(path: Path) -> str | None:
    try:
        with path.open(encoding="utf-8", newline="") as f:
            return f.read()
    except FileNotFoundError:
        return None


def main(argv: list[str] | None = None, *, root: Path = ROOT, today: dt.date | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("tag", help="the release tag, e.g. v0.2.0")
    ap.add_argument(
        "--stamp",
        action="store_true",
        help="rename '## [Unreleased]' to '## [X.Y.Z] - <today>' first (and add a new one)",
    )
    ap.add_argument("--notes-file", type=Path, help="also write the release notes to this file")
    ap.add_argument(
        "--require-on",
        metavar="REF",
        help="also require the tag's commit to be on REF (e.g. origin/main; the tag must exist)",
    )
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):  # the notes are UTF-8 even when redirected
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(ValueError, OSError):
                reconfigure(encoding="utf-8")

    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    changelog_path = root / "CHANGELOG.md"
    text = _read(changelog_path)
    if args.stamp:
        if text is None:
            print("error: CHANGELOG.md is missing", file=sys.stderr)
            return 1
        lock_path = root / "uv.lock"
        lock = _read(lock_path)
        dev: str | None = None
        release = ""
        try:
            text = stamp(args.tag, pyproject, text, today or dt.date.today())
            release = release_version(args.tag, pyproject)
            dev = project_version(pyproject) if dev_release(project_version(pyproject)) else None
            if dev is not None:  # X.Y.Z.devN → X.Y.Z (computed first: all or nothing)
                pyproject = set_project_version(pyproject, release)
                if lock is not None:
                    lock = set_lock_version(lock, project_name(pyproject), release)
        except changelog.StampError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        if dev is not None:
            _write(root / "pyproject.toml", pyproject)
            if lock is not None:
                _write(lock_path, lock)
            print(
                f"set the version {dev} -> {release} in pyproject.toml"
                + (" and uv.lock" if lock is not None else "")
                + " (run uv sync)",
                file=sys.stderr,
            )
        _write(changelog_path, text)
        print(f"stamped CHANGELOG.md: [Unreleased] -> [{release}]", file=sys.stderr)

    report = check(args.tag, pyproject, text)
    if args.require_on:
        problem = ancestor_problem(args.tag, args.require_on, root)
        if problem is not None:
            report.problems.append(problem)
    for p in report.problems:
        print(f"error: {p}", file=sys.stderr)
    if not report.ok:
        return 1
    notes = release_notes(report.notes, args.tag)
    if args.notes_file is not None:
        args.notes_file.parent.mkdir(parents=True, exist_ok=True)
        args.notes_file.write_text(notes, encoding="utf-8")
    sys.stdout.write(notes)
    print(f"ok: {args.tag} is ready to tag", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
