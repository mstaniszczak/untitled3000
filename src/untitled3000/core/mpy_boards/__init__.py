"""MicroPython boards: per-GPIO capabilities and notes, as data (wx-free).

``BOARDS`` maps a board id (``esp32``, ``esp32-wrover``, ``esp32s2``, ``esp32s3``, ``esp32c3``,
``esp32c6``, ``esp32c5``, ``esp8266``, ``rp2040``, ``rp2040w``, ``rp2350``, ``rp2350w``) to a
:class:`Board`; :func:`find_board` also accepts the aliases (``s3``, ``pico``, ``pico_w``,
``pico2`` ...). Another board is a spec dict (see
:func:`~untitled3000.core.mpy_boards.model.board_from_spec`) passed to :func:`register`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from untitled3000.core.mpy_boards.data import SPECS
from untitled3000.core.mpy_boards.model import (
    TAG_FLASH,
    TAG_PSRAM,
    TAG_STRAP,
    TAG_UART0,
    TAG_USB,
    TAG_WIFI,
    Board,
    Note,
    PinInfo,
    Severity,
    board_from_spec,
    parse_pins,
)

__all__ = [
    "BOARDS",
    "DEFAULT_BOARD",
    "TAG_FLASH",
    "TAG_PSRAM",
    "TAG_STRAP",
    "TAG_UART0",
    "TAG_USB",
    "TAG_WIFI",
    "Board",
    "Note",
    "PinInfo",
    "Severity",
    "board_from_spec",
    "find_board",
    "parse_pins",
    "register",
]

DEFAULT_BOARD = "esp32"

BOARDS: dict[str, Board] = {}
_ALIASES: dict[str, str] = {}


def register(spec: Mapping[str, Any]) -> Board:
    """Add (or replace) a board built from ``spec``."""
    b = board_from_spec(spec)
    for old in [a for a, target in _ALIASES.items() if target == b.id]:
        del _ALIASES[old]  # a replaced board's old aliases must not linger
    BOARDS[b.id] = b
    for alias in (b.id, *b.aliases):
        _ALIASES[alias.lower()] = b.id
    return b


for _spec in SPECS:
    register(_spec)


def find_board(name: str | None) -> Board | None:
    """The board for an id or alias (case and spaces ignored); None when unknown."""
    if not name:
        return None
    key = _ALIASES.get(name.strip().lower().replace(" ", ""))
    return BOARDS.get(key) if key else None
