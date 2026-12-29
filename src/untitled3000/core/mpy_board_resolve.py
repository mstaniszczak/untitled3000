"""Which MicroPython board a file is checked against (wx-free).

One answer from four sources, highest first:

1. a file comment ``# board: esp32s3`` in the first :data:`COMMENT_LINES` lines;
2. the setting ``micropython.board`` (project file over user settings; ``""`` = not set);
3. the connected device (``DeviceInfo.machine``, mapped by :func:`board_from_machine`);
4. nothing known: :data:`~untitled3000.core.mpy_boards.DEFAULT_BOARD`, flagged ``default``.

A name that :func:`~untitled3000.core.mpy_boards.find_board` does not know (comment or
setting) never falls through silently: the :class:`Resolution` carries a ``problem`` text and
the next source decides.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from untitled3000.core.lines import content_lines
from untitled3000.core.mpy_boards import BOARDS, DEFAULT_BOARD, find_board

COMMENT_LINES = 30  # the board comment must be in the first lines of the file
HEAD_LINES = 200  # how far "does this file import machine" looks
HEAD_CHARS = 16_000

Source = Literal["comment", "setting", "device", "default"]

_COMMENT = re.compile(r"^[ \t]*#[ \t]*board[ \t]*[:=][ \t]*([A-Za-z0-9_-]+)[ \t]*$", re.IGNORECASE)
_IMPORT_MACHINE = re.compile(
    r"^[ \t]*(?:import[ \t]+(?:[\w., \t]*,[ \t]*)?u?machine\b|from[ \t]+u?machine\b)", re.MULTILINE
)
# "esp32", then an optional chip suffix (S3, C61, H4, P4 ...; letters of the chip families only:
# D0WD / PICO-D4 / WROOM-32 / WROVER are packages and modules of the plain ESP32)
_CHIP = re.compile(r"esp32(?:[-_ ]?([schp]\d+))?")
_PICO_W = re.compile(r"\bpico[ _-]?wh?\b")
_PICO2_W = re.compile(r"\bpico(?:[ _-]?[a-z]+)*[ _-]?2[ _-]?wh?\b")  # Pico 2 W, Pico Plus 2 W


@dataclass(frozen=True, slots=True)
class Resolution:
    """The board of a file: ``board`` (an id of ``BOARDS``), where it came from, and a
    ``problem`` (empty when none: e.g. ``unknown board 'xyz' in the file comment``)."""

    board: str
    source: Source
    problem: str = ""

    @property
    def is_fallback(self) -> bool:
        return self.source == "default"


def board_comment(text: str, max_lines: int = COMMENT_LINES) -> tuple[str, int] | None:
    """``(name, line)`` of the first ``# board: <name>`` comment in the first ``max_lines``
    lines of ``text`` (``line`` is 1-based; the name is returned as written). The name is one
    token (letters, digits, ``_``, ``-``) and nothing but whitespace follows it, so a remark
    like ``# Board: this is the demo`` is no board comment."""
    for n, line in enumerate(content_lines(text)[:max_lines], 1):
        m = _COMMENT.match(line)
        if m:
            return m.group(1), n
    return None


def imports_machine(text: str) -> bool:
    """The file imports ``machine`` (the cheap sign of a MicroPython file); only the head
    (:data:`HEAD_LINES` lines / :data:`HEAD_CHARS` characters) is looked at."""
    head = "\n".join(text[:HEAD_CHARS].splitlines()[:HEAD_LINES])
    return _IMPORT_MACHINE.search(head) is not None


def board_from_machine(machine: str) -> str | None:
    """The board id for a ``sys.implementation._machine`` / ``os.uname().machine`` string
    (``"ESP32S3 module (spiram octal) with ESP32S3"`` → ``esp32s3``), None when the data has
    no such board (an ESP32-H2, STM32 ...).

    The chip after the last `` with `` decides; an ESP32 with ``spiram`` in its name is
    ``esp32-wrover``; ``Pico W`` is ``rp2040w``, any other RP2040 board ``rp2040``; ``Pico 2 W``
    / ``Pico2 W`` is ``rp2350w``, any other RP2350 board ``rp2350``; an ESP8266 (MicroPython
    says ``ESP module with ESP8266``) is ``esp8266``."""
    low = (machine or "").strip().lower()
    if not low:
        return None
    found: str | None = None
    # the chip after "with" first, then the whole string ("Raspberry Pi Pico", "ESP32 module")
    for part in (low.rsplit(" with ", 1)[-1], low):
        norm = re.sub(r"[-_ ]", "", part)
        m = _CHIP.search(part)
        if m is not None:
            sub = m.group(1)
            if sub is None:
                found = "esp32-wrover" if "spiram" in low else "esp32"
            elif sub in ("s2", "s3", "c3", "c5", "c6"):
                found = f"esp32{sub}"
            break
        if "esp8266" in norm:
            found = "esp8266"
            break
        if "rp2350" in norm or "pico2" in norm:
            wireless = _PICO2_W.search(low.rsplit(" with ", 1)[0]) is not None
            found = "rp2350w" if wireless else "rp2350"
            break
        if "rp2040" in norm or ("pico" in norm and not re.search(r"pico2|rp2350", norm)):
            wireless = _PICO_W.search(low.rsplit(" with ", 1)[0]) is not None
            found = "rp2040w" if wireless else "rp2040"
            break
    return found if found in BOARDS else None


def resolve_board(
    *, comment: str | None = None, setting: str | None = None, machine: str | None = None
) -> Resolution:
    """Apply the precedence (see the module doc) to the three optional inputs: the name from
    the file comment, the ``micropython.board`` value, the connected device's machine string."""
    problems: list[str] = []
    for source, name, where in (
        ("comment", comment, "the file comment"),
        ("setting", setting, "the micropython.board setting"),
    ):
        name = (name or "").strip()
        if not name:
            continue
        board = find_board(name)
        if board is not None:
            return Resolution(board.id, source, "; ".join(problems))  # type: ignore[arg-type]
        problems.append(f"unknown board '{name}' in {where}")
    problem = "; ".join(problems)
    from_device = board_from_machine(machine or "")
    if from_device is not None:
        return Resolution(from_device, "device", problem)
    if machine and machine.strip():
        extra = f"no data for the connected board ({machine.strip()})"
        problem = f"{problem}; {extra}" if problem else extra
    return Resolution(DEFAULT_BOARD, "default", problem)


_SHORT = {
    "esp32-wrover": "ESP32-WROVER",
    "rp2040": "Pico",
    "rp2040w": "Pico W",
    "rp2350": "Pico 2",
    "rp2350w": "Pico 2 W",
}


def short_name(board_id: str) -> str:
    """A short label for the status bar: ``ESP32-S3``, ``Pico W`` ..."""
    if board_id in _SHORT:
        return _SHORT[board_id]
    board = BOARDS.get(board_id)
    return board.chip if board is not None else board_id


def field_text(res: Resolution) -> str:
    """The status-bar text: ``board: ESP32-S3``; ``?`` marks the fallback, ``⚠`` a problem."""
    mark = " ?" if res.is_fallback else ""
    return f"board: {short_name(res.board)}{mark}{' ⚠' if res.problem else ''}"


def describe(res: Resolution) -> str:
    """The tooltip text: where the board came from and the problem, if any."""
    origin = {
        "comment": "from the '# board:' comment of this file",
        "setting": "from the micropython.board setting",
        "device": "detected from the connected board",
        "default": f"fallback: no board set or connected, assuming {DEFAULT_BOARD}",
    }[res.source]
    name = BOARDS[res.board].name if res.board in BOARDS else res.board
    text = f"{name} ({res.board}) — {origin}"
    return f"{text}\n{res.problem}" if res.problem else text
