"""MicroPython firmware flashing: the pure parts (wx-free, no I/O).

* :func:`flash_method` / :func:`plan_esptool` — what to run for a board: an ESP32-family
  board (``Board.esptool_chip`` set) is flashed with esptool (optional ``erase-flash``, then
  ``write-flash [options] <offset> <file>``); any other board (the RP2040 / RP2350:
  ``esptool_chip is None``) by copying a ``.uf2`` file to its BOOTSEL drive;
* :func:`check_firmware` — is this file plausible firmware for that board (extension, size,
  UF2 structure and family, ESP image magic byte and chip id): errors block flashing,
  warnings do not;
* :class:`EsptoolProgress` — esptool's output (it rewrites a line with ``\\r``) as
  :class:`ProgressEvent` s, and :func:`classify_failure` — its common failures as short
  messages for the user;
* :func:`find_uf2_drives` — which mounted drives are BOOTSEL drives (``INFO_UF2.TXT``).

The CLI spelling is esptool 5's (``erase-flash`` / ``write-flash``, global options before the
command); the old underscore spellings are deprecated aliases there.
"""

from __future__ import annotations

import codecs
import re
import struct
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from untitled3000.core.mpy_boards import Board

type FlashMethod = Literal["esptool", "uf2"]
type Phase = Literal["preparing", "connecting", "erasing", "writing", "verifying", "resetting"]

DEFAULT_BAUD = 460800
MAX_FIRMWARE_BYTES = 32 * 1024 * 1024
ESP_IMAGE_MAGIC = 0xE9
#: ESP image header, bytes 12-13 (little endian): the chip the image is for (esptool's
#: ``IMAGE_CHIP_ID``). Only the chips with a board entry; the ESP8266's header has no such field.
ESP_CHIP_IDS: dict[str, int] = {
    "esp32": 0,
    "esp32s2": 2,
    "esp32c3": 5,
    "esp32s3": 9,
    "esp32c6": 13,
    "esp32c5": 23,
}
_ESP_CHIP_LABELS = {
    0: "ESP32",
    2: "ESP32-S2",
    5: "ESP32-C3",
    9: "ESP32-S3",
    13: "ESP32-C6",
    23: "ESP32-C5",
}
INFO_FILE = "INFO_UF2.TXT"

# UF2 (https://github.com/microsoft/uf2): 512-byte blocks
UF2_BLOCK = 512
UF2_MAGIC_START0 = 0x0A324655
UF2_MAGIC_START1 = 0x9E5D5157
UF2_MAGIC_END = 0x0AB16F30
UF2_FLAG_FAMILY = 0x00002000
UF2_FLAG_NOT_MAIN = 0x00000001

#: UF2 family id → name (the ones a MicroPython user may meet).
UF2_FAMILIES: dict[int, str] = {
    0xE48BFF56: "RP2040",
    0xE48BFF57: "RP2 (absolute)",
    0xE48BFF58: "RP2 (data)",
    0xE48BFF59: "RP2350 (ARM)",
    0xE48BFF5A: "RP2350 (RISC-V)",
    0xE48BFF5B: "RP2350 (ARM, non-secure)",
    0x1C5F21B0: "ESP32",
    0xBFDD4EEE: "ESP32-S2",
    0xC47E5767: "ESP32-S3",
    0xD42BA06C: "ESP32-C3",
    0x57755A57: "STM32F4",
    0x68ED2B88: "SAMD21",
    0x55114460: "SAMD51",
    0xADA52840: "nRF52840",
}
UF2_RP2_ABSOLUTE = 0xE48BFF57
UF2_RP2_DATA = 0xE48BFF58
#: Family ids that go with an image, never alone: an RP2350 MicroPython file starts with one
#: "absolute" block (a flash-layout hint) before the real image.
_RP2_EXTRA = frozenset({UF2_RP2_ABSOLUTE, UF2_RP2_DATA})
#: Board chip (``Board.chip``) → the UF2 family ids of its image (one of them per file).
_CHIP_FAMILIES: dict[str, tuple[int, ...]] = {
    "RP2040": (0xE48BFF56,),
    "RP2350": (0xE48BFF59, 0xE48BFF5A, 0xE48BFF5B),
}
_CHIPS_WITH_EXTRA = frozenset({"RP2350"})  # chips whose files carry the absolute / data blocks


# -- what to run --------------------------------------------------------------------------------
def flash_method(board: Board) -> FlashMethod:
    """``"esptool"`` for the ESP32 family, ``"uf2"`` (copy to the BOOTSEL drive) otherwise."""
    return "esptool" if board.esptool_chip else "uf2"


@dataclass(frozen=True, slots=True)
class FlashStep:
    """One esptool run: ``args`` follow ``python -m esptool``; ``phase`` is what it does."""

    label: str
    args: tuple[str, ...]
    phase: Phase


def plan_esptool(
    board: Board, port: str, firmware_path: str, *, erase: bool, baud: int = DEFAULT_BAUD
) -> list[FlashStep]:
    """The esptool runs that flash ``firmware_path`` to ``board`` on ``port``: ``erase-flash``
    first when ``erase``, then ``write-flash [board.write_flash_args] <board.firmware_offset>
    <file>`` (the ESP8266 adds ``--flash-size detect``). Raises
    ``ValueError`` for a board esptool does not flash, a bad port (empty, starting with ``-`` or
    ``@`` — esptool would read it as an option / argument file —, or with control characters:
    ``micropython.port`` may come from an untrusted project file) or a bad baud rate. The
    firmware is always passed as an absolute resolved path (never mistaken for an option)."""
    if not board.esptool_chip:
        raise ValueError(f"{board.name} is not flashed with esptool")
    if not port.strip():
        raise ValueError("no serial port")
    if any(ord(c) < 32 or ord(c) == 127 for c in port) or port.lstrip()[0] in "-@":
        raise ValueError(f"not a valid serial port name: {port!r}")
    port = port.strip()
    if baud <= 0:
        raise ValueError(f"bad baud rate: {baud}")
    firmware_path = str(Path(firmware_path).resolve())
    common = ("--chip", board.esptool_chip, "--port", port, "--baud", str(baud))
    write_extra = board.write_flash_args
    steps: list[FlashStep] = []
    if erase:
        steps.append(FlashStep("Erasing the flash", (*common, "erase-flash"), "erasing"))
    steps.append(
        FlashStep(
            "Writing the firmware",
            (
                *common,
                "write-flash",
                *write_extra,
                f"0x{board.firmware_offset:x}",
                firmware_path,
            ),
            "writing",
        )
    )
    return steps


# -- firmware file checks ------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class FirmwareCheck:
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.errors


def expected_extension(board: Board) -> str:
    return ".bin" if flash_method(board) == "esptool" else ".uf2"


def uf2_families(data: bytes) -> set[int]:
    """The family ids of the blocks of a UF2 file (0 for a block without one)."""
    out: set[int] = set()
    for off in range(0, len(data) - UF2_BLOCK + 1, UF2_BLOCK):
        (flags,) = struct.unpack_from("<I", data, off + 8)
        (family,) = struct.unpack_from("<I", data, off + 28)
        out.add(family if flags & UF2_FLAG_FAMILY else 0)
    return out


def _uf2_count_error(data: bytes) -> str:
    """ "" when every run of blocks (same family flag / id) is as long as its blocks'
    ``numBlocks`` says — or as long as the whole file, for files that count the absolute block
    in; else a message (a block-aligned cut file, a file with blocks missing)."""
    total = len(data) // UF2_BLOCK
    runs: list[tuple[int, int, int]] = []  # (family key, numBlocks, length)
    for index in range(total):
        off = index * UF2_BLOCK
        flags, _addr, _size, _no, num, fam = struct.unpack_from("<IIIIII", data, off + 8)
        key = fam if flags & UF2_FLAG_FAMILY else 0
        if runs and runs[-1][0] == key and runs[-1][1] == num:
            runs[-1] = (key, num, runs[-1][2] + 1)
        else:
            runs.append((key, num, 1))
    for _key, num, length in runs:
        if num not in (length, total):
            return (
                f"The UF2 file is incomplete or damaged: its blocks say {num} blocks, "
                f"{length} are there (was the download cut short?)."
            )
    return ""


def check_uf2(data: bytes, board: Board) -> FirmwareCheck:
    """Structure and family of a UF2 file (the whole file's bytes)."""
    if len(data) % UF2_BLOCK:
        return FirmwareCheck(("Not a UF2 file: its size is not a multiple of 512 bytes.",))
    for index in range(len(data) // UF2_BLOCK):
        off = index * UF2_BLOCK
        start0, start1 = struct.unpack_from("<II", data, off)
        (end,) = struct.unpack_from("<I", data, off + UF2_BLOCK - 4)
        if start0 != UF2_MAGIC_START0 or start1 != UF2_MAGIC_START1 or end != UF2_MAGIC_END:
            return FirmwareCheck((f"Not a valid UF2 file: block {index} has wrong magic numbers.",))
    cut = _uf2_count_error(data)
    if cut:
        return FirmwareCheck((cut,))
    families = uf2_families(data) - {0}
    if not families:
        return FirmwareCheck(
            warnings=(
                "The UF2 file does not say which chip it is for; make sure it is for "
                f"{board.chip}.",
            )
        )
    accepted = set(_CHIP_FAMILIES.get(board.chip, ()))
    real = families - _RP2_EXTRA  # the image's own families (an RP2350 file: absolute + one)
    if not real:
        return FirmwareCheck((f"This UF2 file has no {board.chip} image (no firmware blocks).",))
    # every family-flagged block must be for this board; mixed families are never right
    foreign = real - accepted if accepted else (real if len(real) > 1 else set())
    if len(real) > 1:
        names = ", ".join(sorted(UF2_FAMILIES.get(f, f"0x{f:08X}") for f in foreign or real))
        return FirmwareCheck(
            (f"This UF2 file mixes chip families ({names} do not fit {board.chip}).",)
        )
    if foreign:
        names = ", ".join(sorted(UF2_FAMILIES.get(f, f"0x{f:08X}") for f in foreign))
        return FirmwareCheck(
            (f"This UF2 file is for {names}, not for {board.chip} ({board.name}).",)
        )
    if families & _RP2_EXTRA and board.chip not in _CHIPS_WITH_EXTRA:
        return FirmwareCheck(
            (
                f"This UF2 file has RP2 absolute / data blocks, which the {board.chip} "
                f"({board.name}) does not use: it is probably for another chip.",
            )
        )
    return FirmwareCheck()


def check_firmware(board: Board, filename: str, size: int, data: bytes) -> FirmwareCheck:
    """Check a firmware file for ``board``. ``size``: its size in bytes; ``data``: its first
    bytes — for a ``.uf2`` the whole file (it is checked block by block), for a ``.bin`` the
    first 16 bytes are enough."""
    ext = expected_extension(board)
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    errors: list[str] = []
    if size <= 0:
        errors.append("The firmware file is empty.")
    elif size > MAX_FIRMWARE_BYTES:
        errors.append(
            f"The firmware file is too big ({size // (1024 * 1024)} MB, the limit is 32 MB)."
        )
    if not name.lower().endswith(ext):
        other = ".uf2" if ext == ".bin" else ".bin"
        hint = (
            f" ({other} is for the other family of boards)" if name.lower().endswith(other) else ""
        )
        errors.append(f"{board.name} needs a {ext} file, not '{name}'{hint}.")
    if errors:
        return FirmwareCheck(tuple(errors))
    if ext == ".uf2":
        return check_uf2(data, board)
    if data[:1] != bytes([ESP_IMAGE_MAGIC]):
        return FirmwareCheck(
            warnings=(
                f"'{name}' does not start with the ESP image marker (0xE9): "
                "it may not be a firmware image for this chip.",
            )
        )
    return _check_esp_chip(board, name, data)


def _check_esp_chip(board: Board, name: str, data: bytes) -> FirmwareCheck:
    """The chip id of the image header (bytes 12-13) against the board's chip. The ESP8266's
    header has no such field; a short ``data`` or a chip without an entry is not checked."""
    expected = ESP_CHIP_IDS.get(board.esptool_chip or "")
    if expected is None or len(data) < 14:
        return FirmwareCheck()
    (found,) = struct.unpack_from("<H", data, 12)
    if found == expected:
        return FirmwareCheck()
    which = _ESP_CHIP_LABELS.get(found, f"chip id {found}")
    return FirmwareCheck(
        (f"'{name}' is an image for the {which}, not for the {board.chip} ({board.name}).",)
    )


# -- esptool output ------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ProgressEvent:
    """``percent`` is None while a phase has no measure (connecting, erasing)."""

    phase: Phase
    percent: float | None = None
    text: str = ""


_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_PERCENT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_WRITING = re.compile(r"Writing at 0x[0-9a-fA-F]+")


class _Stream:
    """The line assembler of one output stream (its own decoder and partial line)."""

    def __init__(self) -> None:
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.buf = ""


class EsptoolProgress:
    """Feed output chunks (bytes or str, split anywhere) to :meth:`feed`; get the
    :class:`ProgressEvent` s they complete. Unknown lines are only kept for the log
    (:attr:`tail`). A line is complete at ``\\n`` or ``\\r`` (esptool redraws in place).
    Every ``stream`` (stdout, stderr …) has its own partial line, so two streams fed
    concurrently cannot interleave inside one line."""

    def __init__(self, tail_lines: int = 60) -> None:
        self._streams: dict[str, _Stream] = {}
        self._lines: deque[str] = deque(maxlen=tail_lines)
        self._last: tuple[str, int | None] | None = None
        self.connecting_seen = False

    @property
    def tail(self) -> str:
        """The last lines (without progress redraws), for a log."""
        return "\n".join(self._lines)

    def next_step(self) -> None:
        """A new esptool run starts (erase, then write): "Connecting" is reported again."""
        self.connecting_seen = False
        self._last = None

    def feed(self, chunk: bytes | str, stream: str = "stdout") -> list[ProgressEvent]:
        st = self._streams.setdefault(stream, _Stream())
        text = st.decoder.decode(chunk) if isinstance(chunk, bytes) else chunk
        events: list[ProgressEvent] = []
        st.buf += _ANSI.sub("", text)
        parts = re.split(r"[\r\n]", st.buf)
        st.buf = parts.pop()
        for line in parts:
            if line.strip():
                self._emit(events, self._line(line.strip()))
        # "Connecting......" has no line end for seconds: report it from the partial line
        if not self.connecting_seen and st.buf.lstrip().startswith("Connecting"):
            self._emit(events, ProgressEvent("connecting", None, "Connecting"))
        return events

    def finish(self) -> list[ProgressEvent]:
        """The end of the output: the unfinished last line of each stream, if any."""
        events: list[ProgressEvent] = []
        for st in self._streams.values():
            rest = (st.buf + st.decoder.decode(b"", final=True)).strip()
            st.buf = ""
            if rest:
                self._emit(events, self._line(rest))
        return events

    def _emit(self, events: list[ProgressEvent], event: ProgressEvent | None) -> None:
        if event is None:
            return
        if event.phase == "connecting":
            self.connecting_seen = True
        key = (event.phase, None if event.percent is None else int(event.percent))
        if key == self._last:
            return
        self._last = key
        events.append(event)

    def _line(self, line: str) -> ProgressEvent | None:
        m = _PERCENT.search(line)
        if _WRITING.search(line):
            # progress redraws would flood the log tail: keep only non-progress lines
            return ProgressEvent("writing", min(100.0, float(m[1])) if m else None, "Writing")
        self._lines.append(line)
        low = line.lower()
        if low.startswith(("connecting", "detecting chip", "uploading stub", "running stub")):
            return ProgressEvent("connecting", None, "Connecting")
        if low.startswith(("configuring flash", "changing baud", "chip is", "chip type")):
            return ProgressEvent("connecting", None, "Connecting")
        if "erasing flash" in low:
            return ProgressEvent("erasing", None, "Erasing")
        if "chip erase completed" in low or "erase completed" in low:
            return ProgressEvent("erasing", 100.0, "Erasing")
        if low.startswith(("compressed ", "flash will be erased")):
            return ProgressEvent("writing", 0.0, "Writing")
        if low.startswith("wrote "):
            return ProgressEvent("writing", 100.0, "Writing")
        if low.startswith("verifying") or "hash of data verified" in low:
            done = "hash of data verified" in low
            return ProgressEvent("verifying", 100.0 if done else None, "Verifying")
        if low.startswith("hard resetting") or low.startswith("soft resetting"):
            return ProgressEvent("resetting", None, "Resetting")
        return None


@dataclass(frozen=True, slots=True)
class FlashProblem:
    code: Literal["connect", "port", "chip", "link", "other"]
    message: str  # short, for the user


def classify_failure(output: str, returncode: int | None = None) -> FlashProblem:
    """A short, readable reason for a failed esptool run from its output (the raw tail
    stays available for a log). Order matters: the most specific cause first."""
    low = output.lower()
    wrong = re.search(r"this chip is ([^\s,]+), not ([^\s.,]+)", output, re.IGNORECASE)
    if wrong or "wrong chip" in low:
        found = f" (it is an {wrong[1]})" if wrong else ""
        return FlashProblem(
            "chip",
            f"This is not the chip the board entry says{found}: pick the matching board "
            "and firmware.",
        )
    if any(
        s in low
        for s in (
            "could not open",
            "port is busy",
            "access is denied",
            "permission denied",
            "permissionerror",
            "resource busy",
            "could not configure port",
        )
    ):
        return FlashProblem(
            "port",
            "The serial port could not be opened: another program uses it (a terminal, "
            "Thonny, the REPL?), or the board was unplugged.",
        )
    if "failed to connect" in low or "no serial data received" in low or "timed out waiting" in low:
        return FlashProblem(
            "connect",
            "Could not talk to the chip. Hold the BOOT button while pressing RESET (or "
            "while plugging the cable in), then try again; check that the cable carries data.",
        )
    if "lost connection" in low or "serialexception" in low or "device reports readiness" in low:
        return FlashProblem(
            "link",
            "The connection to the board broke while flashing. Try a lower baud rate "
            "or another cable / USB port.",
        )
    fatal = next(
        (ln.strip() for ln in reversed(output.splitlines()) if "fatal error" in ln.lower()), ""
    )
    code = f" (exit code {returncode})" if returncode else ""
    return FlashProblem("other", f"esptool failed{code}: {fatal or 'see the log'}")


# -- BOOTSEL (UF2) drives -------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Uf2Drive:
    path: str
    model: str = ""
    board_id: str = ""
    version: str = ""

    @property
    def is_rp2350(self) -> bool:
        return "RP2350" in self.board_id.upper() or "RP2350" in self.model.upper()

    @property
    def is_rp2040(self) -> bool:
        return (
            self.board_id.upper().startswith("RPI-RP2")
            or "RP2040" in self.model.upper()
            or (self.model.strip().lower() == "raspberry pi rp2")
        )

    @property
    def label(self) -> str:
        return f"{self.model or 'UF2 drive'} ({self.path})"


def parse_uf2_info(path: str, text: str) -> Uf2Drive:
    """``INFO_UF2.TXT`` (``UF2 Bootloader v3.0`` / ``Model: Raspberry Pi RP2`` / ``Board-ID:
    RPI-RP2``) as a :class:`Uf2Drive`."""
    model = board_id = version = ""
    for raw in text.splitlines():
        line = raw.strip()
        key, sep, value = line.partition(":")
        key = key.strip().lower()
        if sep and key == "model":
            model = value.strip()
        elif sep and key == "board-id":
            board_id = value.strip()
        elif line.lower().startswith("uf2 bootloader") and not version:
            version = line[len("uf2 bootloader") :].strip()
    return Uf2Drive(path, model, board_id, version)


def find_uf2_drives(candidates: Iterable[tuple[str, str | None]]) -> list[Uf2Drive]:
    """The BOOTSEL drives among ``candidates`` — ``(path, text of INFO_UF2.TXT or None when
    the drive has no such file)`` pairs; in the order given."""
    return [parse_uf2_info(path, text) for path, text in candidates if text is not None]


def drives_for_board(board: Board, drives: Iterable[Uf2Drive]) -> list[Uf2Drive]:
    """The drives that can take ``board``'s firmware: for the RP2040 / RP2350 the drives of
    that chip's ROM bootloader (a SAMD or nRF UF2 drive is not one, nor is the other RP2);
    other boards: every UF2 drive."""
    chip = board.chip.upper()
    if chip == "RP2350":
        return [d for d in drives if d.is_rp2350]
    if chip.startswith("RP2"):
        return [d for d in drives if d.is_rp2040]
    return list(drives)
