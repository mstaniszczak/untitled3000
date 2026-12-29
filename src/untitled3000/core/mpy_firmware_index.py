"""The official MicroPython download page of a board, as data (pure, wx-free, no I/O).

``https://micropython.org/download/<BOARD>/`` lists the firmware files of a board. There is no
machine-readable index and no published checksum, so the only source is that page's links:
:func:`parse_download_page` takes the HTML and keeps only hrefs of exactly the shape

    /resources/firmware/{BOARD}[-{VARIANT}]-{YYYYMMDD}-v{X.Y.Z}[-preview.{N}.g{sha}].{uf2|bin}

(``VARIANT``: ``RISCV``, ``OTA``, ``FLASH_1M`` ... one or two upper/lower-case tokens). Anything
else on the page is ignored; a page without a single match means the layout changed — the
caller then sends the user to the page itself (:func:`page_url`) instead of guessing URLs.

The host is fixed (:data:`HOST`), never a setting.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from untitled3000.core.mpy_boards import Board
from untitled3000.core.mpy_flash import expected_extension

HOST = "micropython.org"
DOWNLOAD_BASE = f"https://{HOST}/download/"
FIRMWARE_PATH = "/resources/firmware/"
MAX_PAGE_BYTES = 2 * 1024 * 1024  # a board page is some tens of kB

_BOARD_NAME = re.compile(r"^[A-Z0-9][A-Z0-9_]{1,63}$")
_VARIANT_LABELS = {
    "RISCV": "RISC-V",
    "OTA": "OTA (over-the-air updates)",
    "FLASH_1M": "1 MiB flash",
    "FLASH_512K": "512 KiB flash",
    "SPIRAM": "with PSRAM",
    "D2WD": "ESP32-D2WD",
    "UNICORE": "single core",
}


class BadBoardName(ValueError):
    """The micropython.org board name is not of the plain ``UPPER_CASE_1`` shape."""


def page_url(firmware_board: str) -> str:
    """``https://micropython.org/download/RPI_PICO2/`` for a micropython.org board name."""
    if not _BOARD_NAME.match(firmware_board):
        raise BadBoardName(f"not a micropython.org board name: {firmware_board!r}")
    return f"{DOWNLOAD_BASE}{firmware_board}/"


@dataclass(frozen=True, slots=True)
class FirmwareFile:
    """One downloadable file of a board's page."""

    board: str  # the micropython.org board name (RPI_PICO2)
    variant: str  # "" = the standard build; "RISCV", "OTA", "FLASH_1M" ...
    date: str  # "20260824"
    version: str  # "1.29.0"
    preview: str  # "" for a release, else "preview.524.g2a26d8e3d7"
    ext: str  # "uf2" or "bin"

    @property
    def filename(self) -> str:
        variant = f"-{self.variant}" if self.variant else ""
        preview = f"-{self.preview}" if self.preview else ""
        return f"{self.board}{variant}-{self.date}-v{self.version}{preview}.{self.ext}"

    @property
    def url(self) -> str:
        return f"https://{HOST}{FIRMWARE_PATH}{self.filename}"

    @property
    def is_preview(self) -> bool:
        return bool(self.preview)

    @property
    def release_key(self) -> str:
        """What the version list groups by: ``v1.29.0`` or ``v1.30.0-preview.524.g2a26d8e3d7``."""
        return f"v{self.version}" + (f"-{self.preview}" if self.preview else "")

    @property
    def release_label(self) -> str:
        d = self.date
        kind = "preview" if self.preview else "stable"
        return f"{self.release_key}  ({kind}, {d[:4]}-{d[4:6]}-{d[6:]})"

    @property
    def variant_label(self) -> str:
        return variant_label(self.variant)


def variant_label(variant: str) -> str:
    """A readable name of a variant token (``RISCV`` → ``RISC-V``; "" → ``Standard``)."""
    if not variant:
        return "Standard"
    return _VARIANT_LABELS.get(variant, variant.replace("-", " ").replace("_", " "))


def _href_pattern(board: str) -> re.Pattern[str]:
    name = re.escape(board)
    return re.compile(
        r"href=\"(?:https://" + re.escape(HOST) + r")?" + re.escape(FIRMWARE_PATH) + name
        + r"(?P<variant>(?:-[A-Za-z0-9_]{1,24}){0,2})"
        + r"-(?P<date>\d{8})-v(?P<version>\d{1,3}\.\d{1,3}\.\d{1,3})"
        + r"(?:-(?P<preview>preview(?:\.\d{1,6})?(?:\.g[0-9a-f]{6,12})?))?"
        + r"\.(?P<ext>uf2|bin)\""
    )  # fmt: skip


def parse_download_page(html: str, firmware_board: str) -> list[FirmwareFile]:
    """The files of ``firmware_board``'s download page, newest first (releases before
    previews of the same date), without duplicates. Raises :class:`BadBoardName`."""
    page_url(firmware_board)  # validates the name
    found: dict[str, FirmwareFile] = {}
    for m in _href_pattern(firmware_board).finditer(html):
        date = m["date"]
        if not _plausible_date(date):
            continue
        file = FirmwareFile(
            board=firmware_board,
            variant=m["variant"].lstrip("-"),
            date=date,
            version=m["version"],
            preview=m["preview"] or "",
            ext=m["ext"],
        )
        found.setdefault(file.filename, file)
    by_variant = sorted(found.values(), key=lambda f: f.variant)
    return sorted(by_variant, key=lambda f: (f.date, not f.is_preview), reverse=True)


def _plausible_date(date: str) -> bool:
    year, month, day = int(date[:4]), int(date[4:6]), int(date[6:])
    return 2015 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31


def for_board(files: list[FirmwareFile], board: Board) -> list[FirmwareFile]:
    """Only the files this board is flashed with (a ``.uf2`` for the Pico, a ``.bin`` for ESP)."""
    ext = expected_extension(board).lstrip(".")
    return [f for f in files if f.ext == ext]


def releases(files: list[FirmwareFile], *, previews: bool = True) -> list[FirmwareFile]:
    """One file per release (the first, i.e. the standard variant when there is one), in the
    page's order; ``previews=False`` leaves out the previews."""
    out: dict[str, FirmwareFile] = {}
    for f in files:
        if f.is_preview and not previews:
            continue
        have = out.get(f.release_key)
        if have is None or (have.variant and not f.variant):
            out[f.release_key] = f
    return list(out.values())


def variants_of(files: list[FirmwareFile], release_key: str) -> list[FirmwareFile]:
    """The files of one release: the standard build first, then the variants by name."""
    return sorted(
        (f for f in files if f.release_key == release_key),
        key=lambda f: (f.variant != "", f.variant),
    )


ALLOWED_PATHS = ("/download/", FIRMWARE_PATH)


def is_official_url(url: str) -> bool:
    """``url`` is ``https://micropython.org/download/...`` or ``/resources/firmware/...``: the
    whole network location must be the host (no port, no user info, no trailing dot, no
    backslash tricks), nothing else is ever fetched or followed."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.netloc.lower() == HOST
        and "\\" not in url
        and parts.path.startswith(ALLOWED_PATHS)
    )


def is_official_firmware_url(url: str) -> bool:
    """``url`` is an https address of the fixed host's firmware folder (nothing else is ever
    downloaded)."""
    parts = urlsplit(url)
    return (
        is_official_url(url)
        and not parts.query
        and not parts.fragment
        and parts.path.startswith(FIRMWARE_PATH)
    )
