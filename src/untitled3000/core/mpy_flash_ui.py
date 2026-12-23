"""The decisions behind "MicroPython: Flash Firmware…" (pure, wx-free, no I/O): what the dialog
allows (:func:`can_flash`), which board it preselects, the texts of the progress, the
confirmations and the failure hints, and the one-flash-at-a-time lock.
"""

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass

from untitled3000.core.mpy_boards import find_board
from untitled3000.core.mpy_flash import DEFAULT_BAUD, Phase, flash_method

#: Baud rates offered for esptool boards (the first is the default; 115200 is the slow, safe one).
BAUDS: tuple[int, ...] = (DEFAULT_BAUD, 115200)
DOWNLOAD_URL = "https://micropython.org/download/"
DOWNLOAD_NOTE = (
    "The file comes from https://micropython.org and is kept in the editor's cache. The site "
    "publishes no checksums, so the editor checks the connection (https to micropython.org "
    "only), the size and the image itself, and pins the file's sha256 at the first download "
    "(shown after it)."
)
PREPARING_TEXT = "Preparing esptool… (first time only, needs internet)"

CANCEL_CONFIRM = (
    "Stop flashing?\n\nIf the firmware is being written, the board may be left without "
    "working firmware until you flash it again."
)
CLOSE_WARNING = (
    "Firmware is being flashed to the board. Closing now stops the write and may leave the "
    "board without working firmware."
)
BUSY_TEXT = "A firmware flash is already running."
TROUBLESHOOTING = (
    "Check that the cable carries data (not only power), close other programs that use the "
    "serial port (a terminal, Thonny), and hold the BOOT button while pressing RESET "
    "(or while plugging the cable in), then try again."
)

_PHASE_WORDS: dict[str, str] = {
    "connecting": "connecting",
    "erasing": "erasing",
    "writing": "writing",
    "verifying": "verifying",
    "resetting": "restarting the board",
}


@dataclass(frozen=True, slots=True)
class FlashForm:
    """What the dialog shows right now. ``firmware_errors`` is None until the file was
    checked (in the background), ``()`` when it is fine."""

    board: str = ""  # a board id, "" = nothing chosen
    firmware: str = ""
    firmware_errors: tuple[str, ...] | None = None
    port: str = ""
    drive: str = ""
    baud: int = DEFAULT_BAUD
    busy: bool = False  # another flash is running in the application


def can_flash(form: FlashForm) -> list[str]:
    """Why the Flash button is disabled (empty = flashing is allowed)."""
    if form.busy:
        return [BUSY_TEXT]
    board = find_board(form.board) if form.board else None
    if board is None:
        return ["Choose the board you are flashing."]
    reasons: list[str] = []
    if not form.firmware.strip():
        reasons.append("Choose a firmware file.")
    elif form.firmware_errors is None:
        reasons.append("Checking the firmware file…")
    else:
        reasons.extend(form.firmware_errors)
    if flash_method(board) == "esptool":
        if not form.port.strip():
            reasons.append("Choose the serial port of the board.")
        if form.baud <= 0:
            reasons.append("Choose a baud rate.")
    elif not form.drive.strip():
        reasons.append("Put the board into BOOTSEL mode and choose its drive (Refresh).")
    return reasons


def preselect_board(source: str, board_id: str) -> str:
    """The board id the dialog starts with: a board that comes from the file comment, the
    setting or the connected device; nothing when the resolution is only the default fallback
    (flashing the wrong chip family has to be a deliberate choice)."""
    if source == "default" or not board_id or find_board(board_id) is None:
        return ""
    return board_id


def progress_text(board_name: str, phase: Phase, percent: float | None) -> str:
    """The status-bar text: ``Flashing ESP32-S3: writing 43 %``."""
    if phase == "preparing":
        return PREPARING_TEXT
    word = _PHASE_WORDS.get(phase, phase)
    tail = f" {int(percent)} %" if percent is not None and phase in ("writing", "erasing") else ""
    return f"Flashing {board_name}: {word}{tail}"


def confirm_text(board_name: str, target: str, *, erase: bool, uf2: bool = False) -> str:
    """The question before the flash. ``target``: the port (esptool) or the drive (UF2)."""
    where = f"on {board_name} (drive {target})" if uf2 else f"on {board_name} at {target}"
    if erase:
        text = f"This replaces the firmware {where} and erases all files on the board."
    else:
        text = f"This replaces the firmware {where}."
    return text + "\n\nDo not unplug the board while it is being written."


def troubleshooting_hint(message: str) -> str:
    """Extra advice for a failure message about talking to the chip / the port ('' = none)."""
    low = message.lower()
    if any(
        s in low for s in ("could not talk", "serial port could not", "connection to the board")
    ):
        return TROUBLESHOOTING
    return ""


class FlashLock:
    """One flash at a time in the whole application (``owner``: any hashable, e.g. a window)."""

    def __init__(self) -> None:
        self._owner: Hashable | None = None

    @property
    def active(self) -> bool:
        return self._owner is not None

    def held_by(self, owner: Hashable) -> bool:
        return self._owner is not None and self._owner == owner

    def acquire(self, owner: Hashable) -> bool:
        if self._owner is not None:
            return False
        self._owner = owner
        return True

    def release(self, owner: Hashable) -> None:
        if self._owner == owner:
            self._owner = None


#: The application's lock (a process has one).
LOCK = FlashLock()
