"""Which board a MicroPython file is checked against: the comment, the machine string
mapping and the precedence (``core/mpy_board_resolve.py``)."""

from __future__ import annotations

import pytest

from untitled3000.core.mpy_board_resolve import (
    Resolution,
    board_comment,
    board_from_machine,
    describe,
    field_text,
    imports_machine,
    resolve_board,
    short_name,
)
from untitled3000.core.mpy_boards import BOARDS, DEFAULT_BOARD


@pytest.mark.parametrize(
    ("machine", "board"),
    [
        ("ESP32 module with ESP32", "esp32"),
        ("ESP32 module (spiram) with ESP32", "esp32-wrover"),
        ("Generic ESP32 module with ESP32", "esp32"),
        ("ESP32 module with ESP32-D0WD-V3", "esp32"),
        ("ESP32S2 module with ESP32S2", "esp32s2"),
        ("Generic ESP32S2 module with ESP32S2", "esp32s2"),
        ("LOLIN_S2_MINI with ESP32-S2FN4R2", "esp32s2"),
        ("ESP32S3 module (spiram octal) with ESP32S3", "esp32s3"),
        ("Generic ESP32S3 module with ESP32S3", "esp32s3"),
        ("Arduino Nano ESP32 with ESP32S3", "esp32s3"),
        ("ESP32-S3-DevKitC-1-N8 with ESP32-S3", "esp32s3"),
        ("ESP32C3 module with ESP32C3", "esp32c3"),
        ("Generic ESP32C3 module with ESP32-C3", "esp32c3"),
        ("Raspberry Pi Pico with RP2040", "rp2040"),
        ("Raspberry Pi Pico W with RP2040", "rp2040w"),
        ("Pimoroni Tiny 2040 with RP2040", "rp2040"),
        ("Adafruit Feather RP2040 with RP2040", "rp2040"),
        ("Raspberry Pi Pico", "rp2040"),
        ("esp32s3", "esp32s3"),
        ("ESP32-PICO-D4 module with ESP32-PICO-D4", "esp32"),
        ("ESP32 module with ESP32-WROOM-32", "esp32"),
        ("ESP32 module with ESP32-WROVER", "esp32"),
        ("Board with ESP32-D0WDQ6", "esp32"),
        ("Board with ESP32 S3 8MB", "esp32s3"),
        ("Raspberry Pi Pico WH with RP2040", "rp2040w"),
        ("Raspberry Pi Pico W with RP2040", "rp2040w"),
        ("Raspberry Pi Pico2 with RP2350", "rp2350"),
        ("Raspberry Pi Pico 2 with RP2350", "rp2350"),
        ("Raspberry Pi Pico2 W with RP2350", "rp2350w"),
        ("Raspberry Pi Pico 2 W with RP2350", "rp2350w"),
        ("Raspberry Pi Pico 2 WH with RP2350", "rp2350w"),
        ("Adafruit Feather RP2350 with RP2350", "rp2350"),
        ("Pimoroni Pico Plus 2 W with RP2350", "rp2350w"),
        ("Pimoroni Pico Plus 2 with RP2350", "rp2350"),
        ("Pimoroni Pico Plus 2W with RP2350", "rp2350w"),
        ("Some Pico Wifi 2 board with RP2350", "rp2350"),
        ("ESP32C6 module with ESP32C6", "esp32c6"),
        ("Generic ESP32C6 module with ESP32-C6", "esp32c6"),
        ("ESP32C5 module with ESP32C5", "esp32c5"),
        ("Generic ESP32C5 module with ESP32C5", "esp32c5"),
        ("ESP module with ESP8266", "esp8266"),
        ("ESP module (1M) with ESP8266", "esp8266"),
        ("NodeMCU with ESP8266", "esp8266"),
    ],
)
def test_board_from_machine(machine: str, board: str) -> None:
    assert board_from_machine(machine) == board
    assert board in BOARDS


@pytest.mark.parametrize(
    "machine",
    [
        "",
        "   ",
        "ESP32H2 module with ESP32H2",
        "ESP32C2 module with ESP32-C2",
        "ESP32C61 module with ESP32C61",
        "ESP32H4 module with ESP32H4",
        "ESP32S31 module with ESP32S31",
        "ESP32-P4 board",
        "ESP32-P4 board with ESP32P4",
        "PYBv1.1 with STM32F405RG",
        "Generic board",
    ],
)
def test_board_from_machine_unknown(machine: str) -> None:
    assert board_from_machine(machine) is None


def test_board_comment() -> None:
    assert board_comment("# board: esp32s3\nimport machine\n") == ("esp32s3", 1)
    assert board_comment("import machine\n\n#board=Pico_W  \n") == ("Pico_W", 3)
    assert board_comment("  #  BOARD :  S3\n") == ("S3", 1)
    assert board_comment("# board: a\n# board: b\n") == ("a", 1)  # the first one
    # the line number is the editor's: \x0c and U+2028 do not break a line
    assert board_comment("a\x0cb\u2028c\n# board: s3\n") == ("s3", 2)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "x = 1  # board: esp32\n",  # a trailing comment is not a board comment
        '"""# board: esp32 not at the start of a line is fine"""\nprint("# boards: esp32")\n',
        "# dashboard: esp32\n",
        "# board:\n",
        "# board esp32\n",
        "# Board: this is the demo\n",
        "# board: esp32 # my board\n",
        "# board: esp32s3, not s2\n",
    ],
)
def test_board_comment_absent(text: str) -> None:
    assert board_comment(text) is None


def test_board_comment_only_in_the_first_lines() -> None:
    text = "\n" * 29 + "# board: esp32\n"
    assert board_comment(text) == ("esp32", 30)
    assert board_comment("\n" * 30 + "# board: esp32\n") is None
    assert board_comment("\n" * 40 + "# board: esp32\n", max_lines=50) == ("esp32", 41)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("import machine\n", True),
        ("import os, machine\n", True),
        ("import machine as m\n", True),
        ("from machine import Pin\n", True),
        ("import umachine\n", True),
        ("def f():\n    import machine\n", True),
        ("import machinery\n", False),
        ("# import machine\n", False),
        ("x = 'import machine'\n", False),
        ("", False),
    ],
)
def test_imports_machine(text: str, expected: bool) -> None:
    assert imports_machine(text) is expected


def test_imports_machine_only_looks_at_the_head() -> None:
    assert not imports_machine("\n" * 500 + "import machine\n")


PICO_W = "Raspberry Pi Pico W with RP2040"


def test_precedence_comment_beats_setting_and_device() -> None:
    r = resolve_board(comment="esp32s3", setting="rp2040", machine=PICO_W)
    assert r == Resolution("esp32s3", "comment")


def test_precedence_setting_beats_device() -> None:
    assert resolve_board(setting="esp32c3", machine=PICO_W) == Resolution("esp32c3", "setting")


def test_device_when_nothing_else_is_set() -> None:
    assert resolve_board(machine=PICO_W) == Resolution("rp2040w", "device")
    assert resolve_board(comment="", setting="", machine=PICO_W) == Resolution("rp2040w", "device")


def test_default_is_flagged_as_a_fallback() -> None:
    r = resolve_board()
    assert r == Resolution(DEFAULT_BOARD, "default")
    assert r.is_fallback
    assert not resolve_board(setting="s3").is_fallback


def test_aliases_and_case() -> None:
    assert resolve_board(comment="S3").board == "esp32s3"
    assert resolve_board(setting=" Pico W ").board == "rp2040w"
    assert resolve_board(comment="pico").board == "rp2040"
    assert resolve_board(setting="ESP32-WROVER").board == "esp32-wrover"


def test_unknown_comment_reports_a_problem_and_continues() -> None:
    r = resolve_board(comment="xyz", setting="s2", machine=PICO_W)
    assert (r.board, r.source) == ("esp32s2", "setting")
    assert "unknown board 'xyz'" in r.problem
    assert "comment" in r.problem


def test_unknown_setting_continues_with_the_device() -> None:
    r = resolve_board(setting="nope", machine=PICO_W)
    assert (r.board, r.source) == ("rp2040w", "device")
    assert "unknown board 'nope'" in r.problem
    assert "setting" in r.problem


def test_unknown_everywhere_falls_back_with_every_problem() -> None:
    r = resolve_board(comment="a", setting="b")
    assert (r.board, r.source) == (DEFAULT_BOARD, "default")
    assert "unknown board 'a'" in r.problem and "unknown board 'b'" in r.problem


def test_unmapped_device_is_a_fallback_that_says_so() -> None:
    r = resolve_board(machine="PYBv1.1 with STM32F405RG")
    assert (r.board, r.source) == (DEFAULT_BOARD, "default")
    assert "STM32F405RG" in r.problem
    r = resolve_board(machine="Raspberry Pi Pico 2 with RP2350")
    assert (r.board, r.source) == ("rp2350", "device") and not r.problem


def test_a_valid_comment_hides_the_other_sources_problems() -> None:
    r = resolve_board(comment="esp32", setting="bogus")
    assert r == Resolution("esp32", "comment")


def test_describe() -> None:
    assert "comment" in describe(Resolution("esp32s3", "comment"))
    assert "setting" in describe(Resolution("esp32s3", "setting"))
    assert "connected" in describe(Resolution("rp2040w", "device"))
    d = describe(Resolution(DEFAULT_BOARD, "default", "unknown board 'x' in the file comment"))
    assert "fallback" in d and "unknown board 'x'" in d


def test_short_names_and_field_text() -> None:
    assert [short_name(b) for b in BOARDS] and all(short_name(b) for b in BOARDS)
    assert short_name("esp32s3") == "ESP32-S3"
    assert short_name("rp2040w") == "Pico W"
    assert short_name("rp2350w") == "Pico 2 W" and short_name("esp8266") == "ESP8266"
    assert short_name("unknown") == "unknown"
    assert field_text(Resolution("esp32s3", "comment")) == "board: ESP32-S3"
    assert field_text(Resolution("esp32", "default")) == "board: ESP32 ?"
    assert field_text(Resolution("esp32", "default", "p")) == "board: ESP32 ? ⚠"
