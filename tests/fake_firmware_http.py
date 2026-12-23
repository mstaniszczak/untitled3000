"""A fake of the HTTP layer of the firmware download (``services/micropython/flash/download``):
pages and files come from dicts / the recorded-shape fixtures under ``tests/fixtures/
micropython_org``; nothing here touches the network. Also builders of small, valid firmware
files (a UF2 of the real RP2350 shape, an ESP image)."""

from __future__ import annotations

import struct
from collections.abc import Callable
from pathlib import Path

from untitled3000.core import mpy_flash as f
from untitled3000.services.micropython.flash.download import DownloadError
from untitled3000.services.micropython.flash.models import FlashCancel

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "micropython_org"
BASE = "https://micropython.org"


def page(name: str) -> bytes:
    return (FIXTURES / f"{name}.html").read_bytes()


def uf2_blocks(blocks: int, family: int, addr: int = 0x10000000) -> bytes:
    out = b""
    for i in range(blocks):
        head = struct.pack(
            "<IIIIIIII",
            f.UF2_MAGIC_START0,
            f.UF2_MAGIC_START1,
            f.UF2_FLAG_FAMILY,
            addr + i * 256,
            256,
            i,
            blocks,
            family,
        )
        out += head + bytes(476) + struct.pack("<I", f.UF2_MAGIC_END)
    return out


def rp2350_uf2(riscv: bool = False, blocks: int = 4) -> bytes:
    """The shape of the real v1.29.0 files: one absolute block, then the image."""
    family = 0xE48BFF5A if riscv else 0xE48BFF59
    return uf2_blocks(1, 0xE48BFF57, 0x10FFFF00) + uf2_blocks(blocks, family)


def esp_image(chip_id: int, size: int = 4096) -> bytes:
    head = bytes([0xE9, 4, 2, 0x40]) + bytes(8) + chip_id.to_bytes(2, "little")
    return (head + bytes(size))[:size]


class FakeHttp:
    """``get(url)`` answers from ``responses`` (url → bytes, or an exception to raise);
    an unknown url is a 404. ``log`` records every url asked for."""

    def __init__(self, responses: dict[str, bytes | Exception] | None = None) -> None:
        self.responses: dict[str, bytes | Exception] = dict(responses or {})
        self.log: list[str] = []
        self.on_get: Callable[[str], None] | None = None

    def get(
        self,
        url: str,
        *,
        max_bytes: int,
        on_chunk: Callable[[int, int | None], None] | None = None,
        cancel: FlashCancel | None = None,
    ) -> bytes:
        self.log.append(url)
        if self.on_get is not None:
            self.on_get(url)
        if not url.startswith("https://micropython.org/"):
            raise DownloadError(f"fake: refused {url}")
        answer = self.responses.get(url)
        if answer is None:
            raise DownloadError("micropython.org answered 404 Not Found")
        if isinstance(answer, Exception):
            raise answer
        if len(answer) > max_bytes:
            raise DownloadError("the file is too big")
        if on_chunk is not None:
            half = len(answer) // 2
            on_chunk(half, len(answer))
            on_chunk(len(answer), len(answer))
        return answer
