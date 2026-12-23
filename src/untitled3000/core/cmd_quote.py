r"""Quoting arguments for a command line that ``cmd.exe`` parses (pure, any OS).

Two parsers read such a line one after the other: ``cmd.exe`` itself (``&``, ``|``, ``<``,
``>``, ``^``, ``(`` / ``)`` and ``%NAME%`` outside double quotes; a ``"`` toggles quoting)
and then the started program's own argument parser (the Microsoft C runtime rules:
``\"``, backslashes before a quote). A batch file (``.cmd`` / ``.bat``, e.g. an npm shim
such as ``claude.cmd``) hands its arguments on with ``%*`` as the same text, which ``cmd``
parses once more — so every argument must stay inside double quotes for ``cmd``, every
time:

* each argument is wrapped in ``"…"``;
* ``%`` expands even inside quotes, so the quotes are closed around it and it is written
  as ``^%`` (``a%b`` → ``"a"^%"b"``): ``cmd`` never sees a ``%NAME%`` it knows;
* a ``"`` inside the argument becomes ``""``: for ``cmd`` the quoting toggles twice and
  stays on, the C runtime reads ``""`` inside quotes as one literal ``"``;
* backslashes right before a ``"`` (also the closing one) are doubled.

Line breaks and NUL cannot be carried at all (:class:`ValueError`).

The *program* of a batch file is the exception (:func:`cmd_program`): the batch file reads
its own path back as ``%0`` / ``%~dp0``, so quoting tricks that are invisible to a normal
program (``"a"^%"b"``) would show up in it. Its path is written bare, every special
character escaped with ``^``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

#: What no argument for cmd.exe can contain.
CMD_IMPOSSIBLE = "\r\n\0"


def cmd_segment(seg: str, *, before_quote: bool) -> str:
    """``seg`` inside a cmd.exe double-quoted string: backslashes right before a ``"`` are
    doubled (the program's argument parser would read ``\\"`` as a quote); with
    ``before_quote`` the end of ``seg`` is such a place (a closing quote follows)."""
    if before_quote:
        stripped = seg.rstrip("\\")
        seg = stripped + "\\" * (2 * (len(seg) - len(stripped)))
    return seg


def _quoted(seg: str) -> str:
    """``seg`` (no ``%``) between double quotes, each inner ``"`` as ``""``."""
    out: list[str] = []
    backslashes = 0
    for c in seg:
        if c == "\\":
            backslashes += 1
            continue
        if c == '"':
            out.append("\\" * (2 * backslashes) + '""')
        else:
            out.append("\\" * backslashes + c)
        backslashes = 0
    out.append("\\" * (2 * backslashes))
    return '"' + "".join(out) + '"'


def cmd_arg(value: str) -> str:
    """``value`` as one argument on a cmd.exe command line (see the module docstring);
    ``ValueError`` for a line break or NUL."""
    if any(c in value for c in CMD_IMPOSSIBLE):
        raise ValueError(f"{value!r} cannot be passed through cmd.exe (a line break or NUL)")
    return "^%".join(_quoted(part) for part in value.split("%"))


#: What stays bare in a batch file's path; every other character gets a ``^`` before it, except
#: non-ASCII non-whitespace (cmd splits words on Unicode whitespace too: U+00A0, U+3000 …).
_PROGRAM_PLAIN = re.compile(r"[A-Za-z0-9_\-.:\\/~+@#$'\[\]{}]")
#: What a batch file that reads its own folder (``SET dp0=%~dp0`` in every npm shim) cannot
#: survive: ``cmd`` parses the folder text again, so ``&`` starts a second command and ``^``
#: is eaten. Nothing in the command line can prevent that.
BATCH_FOLDER_UNSAFE = "&^|<>"


class BatchFolderError(ValueError):
    """A batch file that cannot be run: its folder name would be read as commands (and has no
    usable short name). The same every time — retrying is pointless."""


def _check_program(path: str) -> None:
    if any(c in path for c in CMD_IMPOSSIBLE + '"'):
        raise ValueError(f"{path!r} cannot be run through cmd.exe (a line break, NUL or quote)")


def cmd_program(path: str) -> str:
    """``path`` of a batch file as the program of a cmd.exe command line: written bare with
    ``^`` before every character outside a small safe set (``%``, ``&``, ``(``, any space …), so the
    batch file sees its real path in ``%0`` / ``%~dp0``. ``ValueError`` for a line break,
    NUL or ``"`` (no Windows path has one)."""
    _check_program(path)
    return "".join(
        c if _PROGRAM_PLAIN.fullmatch(c) or (not c.isascii() and not c.isspace()) else "^" + c
        for c in path
    )


def batch_program(path: str, short_path: Callable[[str], str | None] | None = None) -> str:
    """``path`` of a batch file for the command line (:func:`cmd_program`). A path with a
    character of :data:`BATCH_FOLDER_UNSAFE` is replaced by its 8.3 short form
    (``short_path``, e.g. ``platform.winshort.short_path``) when that has none; without one
    :class:`BatchFolderError` names the folder and the characters. The short form changes what
    the batch file sees in ``%~dp0`` (the short folder name)."""
    _check_program(path)
    bad = sorted({c for c in path if c in BATCH_FOLDER_UNSAFE})
    if bad:
        short = short_path(path) if short_path is not None else None
        if short is None or any(c in short for c in BATCH_FOLDER_UNSAFE):
            chars = " ".join(f"'{c}'" for c in bad)
            raise BatchFolderError(
                f"Cannot run the batch file {path}: its folder name contains {chars}, which "
                "cmd.exe would read as a command (batch files parse their own folder again), "
                "and the folder has no short (8.3) name. Rename or move the folder."
            )
        path = short
    return cmd_program(path)


def cmd_line(argv: Sequence[str]) -> str:
    """``argv`` (program first) as a cmd.exe command line, every element :func:`cmd_arg`."""
    return " ".join(cmd_arg(a) for a in argv)
