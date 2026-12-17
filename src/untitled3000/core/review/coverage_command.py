"""The test command of a Docker project turned into a coverage command, and the small Python
programs that start the tests inside a container so that a cancel can end them there.

Pure (no I/O). Used by ``services/review/coverage_docker.py``.

* :func:`coverage_args` — ``pytest -q`` / ``python -m pytest -q`` / ``python manage.py test``
  -> the arguments after the interpreter of ``python -m coverage run …``. Anything else (``make``,
  ``tox``, ``uv run``, a shell line) is a :class:`UnsupportedCommand` that says what is possible.
* :data:`LAUNCHER` / :data:`KILLER` — run through ``python -c`` (base64, so no quoting of a
  program text with quotes and newlines can go wrong through ``docker`` / ``wsl.exe``): the
  launcher makes its own session, writes the process group id at a file name only this run knows
  and runs the command; the killer reads that file and ends the group (or leaves a stop mark when
  the launcher did not get that far, which makes the launcher exit at once).
"""

from __future__ import annotations

import base64
import re
from collections.abc import Sequence
from dataclasses import dataclass

#: tokens of a shell line: no shell runs the command, so they would be plain arguments
SHELL_TOKENS = frozenset({"&&", "||", "|", ";", "&", ">", ">>", "<", "2>&1"})
_PYTHON = re.compile(r"(?:.*/)?(python(?:3(?:\.\d+)?)?)$")
_PYTEST = frozenset({"pytest", "py.test"})

POSSIBLE = (
    "Possible: pytest ..., python -m pytest ..., python <script> ... (python manage.py test), "
    "python -m <module> ... - or run coverage yourself inside the container."
)


class UnsupportedCommand(ValueError):
    """The test command cannot be run under coverage; ``str(e)`` says why and what works."""


@dataclass(frozen=True, slots=True)
class CoverageCommand:
    python: str  # the interpreter inside the container
    args: tuple[str, ...]  # after it: ``-m coverage run …``
    pytest: bool  # pytest is what runs (the probe checks that it can be imported)


def coverage_args(command: Sequence[str], extra: Sequence[str] = ()) -> CoverageCommand:
    """The coverage command of the test command ``command`` (an argument vector).
    ``extra`` (the setting ``review.coverage_command``) is added to a pytest command only."""
    if not command:
        raise UnsupportedCommand("The test command is empty. " + POSSIBLE)
    if any(t in SHELL_TOKENS for t in command) or "=" in command[0].split("/")[-1]:
        raise UnsupportedCommand(
            f"The test command {' '.join(command)!r} is a shell line (no shell runs it). "
            + POSSIBLE
        )
    head, rest = command[0], list(command[1:])
    head_name = head.rsplit("/", 1)[-1]
    run = ("-m", "coverage", "run")
    if head_name in _PYTEST:
        # ``/opt/venv/bin/pytest``: the Python next to it (``pip install --user`` puts none there)
        folder = head[: -len(head_name)]
        python = "python" if folder.endswith("/.local/bin/") else folder + "python"
        return CoverageCommand(python, (*run, "-m", "pytest", *rest, *extra), True)
    m = _PYTHON.match(head)
    if m is None:
        raise UnsupportedCommand(
            f"Running {head_name!r} under coverage is not supported (only a Python test command). "
            + POSSIBLE
        )
    python = head
    if not rest:
        raise UnsupportedCommand(
            "python without a script or module has no tests to run. " + POSSIBLE
        )
    if rest[0] == "-m":
        if len(rest) < 2:
            raise UnsupportedCommand("python -m needs a module name. " + POSSIBLE)
        if rest[1] == "pytest":
            return CoverageCommand(python, (*run, "-m", "pytest", *rest[2:], *extra), True)
        if rest[1] == "coverage":
            raise UnsupportedCommand("The test command already runs coverage. " + POSSIBLE)
        return CoverageCommand(python, (*run, "-m", rest[1], *rest[2:]), False)
    if rest[0].startswith("-"):
        raise UnsupportedCommand(
            f"python option {rest[0]!r} before the script is not supported. " + POSSIBLE
        )
    return CoverageCommand(python, (*run, *rest), False)


#: starts the command in a session of its own; argv: <pid file> <command...>
_LAUNCHER = """\
import os, subprocess, sys
p = sys.argv[1]
try:
    os.setsid()
except OSError:
    pass
if os.getpgrp() != os.getpid():
    try:
        os.setpgid(0, 0)
    except OSError:
        pass
with open(p, "w") as f:
    f.write(str(os.getpgrp()))
if os.path.exists(p + ".stop"):
    for q in (p, p + ".stop"):
        try:
            os.remove(q)
        except OSError:
            pass
    sys.exit(130)
try:
    rc = subprocess.call(sys.argv[2:])
finally:
    try:
        os.remove(p)
    except OSError:
        pass
sys.exit(rc if rc >= 0 else 128 - rc)
"""

#: ends the process group the launcher wrote; argv: <pid file>. No file yet: it leaves the stop
#: mark and looks again (the launcher writes its file, then looks for the mark: one sees the other)
_KILLER = """\
import os, signal, sys
p = sys.argv[1]
def group():
    try:
        with open(p) as f:
            return int(f.read())
    except (OSError, ValueError):
        return 0
g = group()
if not g:
    open(p + ".stop", "w").close()
    g = group()
if g > 1:
    try:
        if g == os.getpgid(g):
            os.killpg(g, signal.SIGKILL)
    except OSError:
        pass
    try:
        os.remove(p)
    except OSError:
        pass
"""


def _program(source: str) -> str:
    packed = base64.b64encode(source.encode("ascii")).decode("ascii")
    return f"import base64;exec(base64.b64decode('{packed}'))"


LAUNCHER = _program(_LAUNCHER)
KILLER = _program(_KILLER)


def launch_args(python: str, pidfile: str, args: Sequence[str]) -> list[str]:
    """``python -c <launcher> <pid file> python <args>``: the command the container runs."""
    return [python, "-c", LAUNCHER, pidfile, python, *args]


def kill_args(python: str, pidfile: str) -> list[str]:
    return [python, "-c", KILLER, pidfile]
