"""core/mpy_firmware_index.py: the strict reading of a micropython.org board page."""

from __future__ import annotations

import pytest
from tests.fake_firmware_http import page

from untitled3000.core import mpy_firmware_index as ix
from untitled3000.core.mpy_boards import BOARDS


def names(files: list[ix.FirmwareFile]) -> list[str]:
    return [f.filename for f in files]


def test_page_url_is_the_fixed_host() -> None:
    assert ix.page_url("RPI_PICO2") == "https://micropython.org/download/RPI_PICO2/"
    for bad in ("", "rpi", "A/B", "A B", "../x", "X?y=1", "A\n"):
        with pytest.raises(ix.BadBoardName):
            ix.page_url(bad)


def test_pico2_page_gives_only_the_exact_links() -> None:
    html = page("RPI_PICO2").decode()
    got = ix.parse_download_page(html, "RPI_PICO2")
    assert names(got) == [
        "RPI_PICO2-20261222-v1.30.0-preview.524.g2a26d8e3d7.uf2",
        "RPI_PICO2-RISCV-20261222-v1.30.0-preview.524.g2a26d8e3d7.uf2",
        "RPI_PICO2-20261220-v1.30.0-preview.519.g0f1e2d3c4b.uf2",
        "RPI_PICO2-20260824-v1.29.0.uf2",
        "RPI_PICO2-RISCV-20260824-v1.29.0.uf2",
        "RPI_PICO2-20260406-v1.28.0.uf2",
        "RPI_PICO2-20251209-v1.27.0.uf2",
    ]
    # the W / Pico files, a foreign host, a .sha256, an impossible date, ".." never get in
    assert all(f.board == "RPI_PICO2" for f in got)
    assert all(ix.is_official_firmware_url(f.url) for f in got)


def test_releases_variants_and_labels() -> None:
    files = ix.parse_download_page(page("RPI_PICO2").decode(), "RPI_PICO2")
    stable = ix.releases(files, previews=False)
    assert [f.release_key for f in stable] == ["v1.29.0", "v1.28.0", "v1.27.0"]
    assert all(f.variant == "" for f in stable)  # the standard build represents a release
    every = ix.releases(files)
    assert every[0].release_key == "v1.30.0-preview.524.g2a26d8e3d7" and every[0].is_preview
    assert "preview" in every[0].release_label and "2026-12-22" in every[0].release_label
    assert "stable" in stable[0].release_label and "2026-08-24" in stable[0].release_label
    variants = ix.variants_of(files, "v1.29.0")
    assert [v.variant for v in variants] == ["", "RISCV"]
    assert [v.variant_label for v in variants] == ["Standard", "RISC-V"]


def test_esp8266_page_variants_and_extension() -> None:
    files = ix.parse_download_page(page("ESP8266_GENERIC").decode(), "ESP8266_GENERIC")
    assert "ESP8266_GENERIC-OTA-20260824-v1.29.0.img" not in names(files)  # not .uf2 / .bin
    variants = ix.variants_of(files, "v1.29.0")
    assert [v.variant for v in variants] == ["", "FLASH_1M", "FLASH_512K", "OTA"]
    assert [v.variant_label for v in variants][1:3] == ["1 MiB flash", "512 KiB flash"]
    assert ix.variant_label("WEIRD_ONE") == "WEIRD ONE"
    board = BOARDS["esp8266"]
    assert ix.for_board(files, board) == files  # .bin for an esptool board
    assert ix.for_board(files, BOARDS["rp2350"]) == []  # a .uf2 board wants other files


def test_for_board_filters_the_extension() -> None:
    mixed = ix.parse_download_page(
        '<a href="/resources/firmware/RPI_PICO-20260824-v1.29.0.uf2">a</a>'
        '<a href="/resources/firmware/RPI_PICO-20260824-v1.29.0.bin">b</a>',
        "RPI_PICO",
    )
    assert [f.ext for f in ix.for_board(mixed, BOARDS["rp2040"])] == ["uf2"]


def test_a_changed_layout_yields_nothing() -> None:
    assert ix.parse_download_page(page("CHANGED_LAYOUT").decode(), "RPI_PICO2") == []
    assert ix.parse_download_page("", "RPI_PICO2") == []


def test_absolute_host_links_and_duplicates() -> None:
    link = "https://micropython.org/resources/firmware/RPI_PICO-20260824-v1.29.0.uf2"
    html = (
        f'<a href="{link}">x</a> <a href="/resources/firmware/RPI_PICO-20260824-v1.29.0.uf2">y</a>'
    )
    got = ix.parse_download_page(html, "RPI_PICO")
    assert names(got) == ["RPI_PICO-20260824-v1.29.0.uf2"]
    other = f'<a href="{link.replace("micropython.org", "evil.example")}">x</a>'
    assert ix.parse_download_page(other, "RPI_PICO") == []
    single = "<a href='/resources/firmware/RPI_PICO-20260824-v1.29.0.uf2'>x</a>"
    assert ix.parse_download_page(single, "RPI_PICO") == []  # only the known quoting


@pytest.mark.parametrize(
    "url",
    [
        "http://micropython.org/resources/firmware/a.uf2",
        "https://evil.example/resources/firmware/a.uf2",
        "https://micropython.org.evil.example/resources/firmware/a.uf2",
        "https://user@micropython.org/resources/firmware/a.uf2",
        "https://micropython.org:8443/resources/firmware/a.uf2",
        "https://micropython.org/other/a.uf2",
        "https://micropython.org/resources/firmware/a.uf2?x=1",
        "https://micropython.org./resources/firmware/a.uf2",
        "https://evil.example\\@micropython.org/resources/firmware/a.uf2",
        "https://MICROPYTHON.ORG:443/resources/firmware/a.uf2",
        "file:///etc/passwd",
    ],
)
def test_only_official_urls(url: str) -> None:
    assert not ix.is_official_firmware_url(url)
    assert ix.is_official_firmware_url("https://micropython.org/resources/firmware/a.uf2")


def test_every_board_has_a_page_name() -> None:
    for board in BOARDS.values():
        assert board.firmware_board and ix.page_url(board.firmware_board)
