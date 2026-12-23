"""Pin analysis: uses, diagnostics, positions, stale results, bounds."""

from __future__ import annotations

import pytest

from untitled3000.core import mpy_pins
from untitled3000.core.diagnostics import Severity
from untitled3000.core.mpy_boards import Board, find_board
from untitled3000.core.mpy_pins import PinAnalysis, analyze_pins
from untitled3000.core.textpos import Pos

HEAD = "import machine\nfrom machine import Pin, ADC, PWM, I2C, UART, SPI, DAC, TouchPad, Signal\n"


def board(name: str) -> Board:
    b = find_board(name)
    assert b is not None
    return b


def run(body: str, name: str = "esp32", head: str = HEAD) -> PinAnalysis:
    return analyze_pins(head + body, board(name))


def codes(result: PinAnalysis) -> list[tuple[str, int | str]]:
    return [(d.code, d.pin) for d in result.diagnostics]


def test_clean_file() -> None:
    r = run("led = Pin(21, Pin.OUT)\nbtn = Pin(23, Pin.IN, Pin.PULL_UP)\n")
    assert r.micropython and r.diagnostics == ()
    assert [u.pin for u in r.uses] == [21, 23]
    assert r.uses[0].output is True and r.uses[1].pull is True


def test_not_micropython_is_ignored() -> None:
    r = analyze_pins("def Pin(x): ...\nPin(6)\n", board("esp32"))
    assert not r.micropython and r.uses == () and r.diagnostics == ()


def test_flash_pins_error() -> None:
    r = run("Pin(6, Pin.OUT)\n")
    assert codes(r) == [("flash", 6)]
    assert r.diagnostics[0].severity == Severity.ERROR


def test_nonexistent_gpio() -> None:
    assert codes(run("Pin(24)\n")) == [("no-gpio", 24)]
    assert codes(run("Pin(30)\n", "pico")) == [("no-gpio", 30)]


def test_input_only_as_output_and_pull() -> None:
    r = run("Pin(34, Pin.OUT)\nPin(35, Pin.IN, Pin.PULL_UP)\nPin(36, Pin.IN)\n")
    assert codes(r) == [("input-only", 34), ("no-pull", 35)]
    assert r.diagnostics[1].severity == Severity.WARNING
    assert codes(run("PWM(Pin(34))\n")) == [("input-only", 34)]


def test_missing_adc_touch_dac() -> None:
    r = run("ADC(Pin(21))\nTouchPad(Pin(22))\nDAC(Pin(23))\n")
    assert [c for c, _ in codes(r)] == ["no-adc", "no-touch", "no-dac"]
    assert "(these do:" in r.diagnostics[0].message
    ok = run("ADC(Pin(36))\nTouchPad(Pin(32))\nDAC(Pin(25))\n")
    assert ok.diagnostics == ()
    s3 = run("DAC(Pin(5))\n", "esp32s3")
    assert "has none" in s3.diagnostics[0].message


def test_warnings_strapping_uart_usb_psram() -> None:
    assert codes(run("Pin(45)\n", "esp32s2")) == [("strap", 45)]
    assert run("Pin(12, Pin.IN)\n").diagnostics == ()  # info: default SPI(1) MISO
    assert run("Pin(8)\n", "esp32c3").diagnostics == ()  # info: the on-board LED
    assert codes(run("Pin(1)\n")) == [("uart0", 1)]
    assert run("Pin(16)\n").diagnostics == ()  # WROOM: free
    assert codes(run("Pin(16)\n", "esp32-wrover")) == [("psram", 16)]
    assert codes(run("Pin(19)\n", "esp32s3")) == [("usb", 19)]
    assert run("Pin(0)\n").diagnostics == ()  # info-level strapping: not a diagnostic


def test_cyw43_pins_on_pico_w_only() -> None:
    assert codes(run("Pin(25)\n", "picow")) == [("wifi", 25)]
    assert run("Pin(25)\n", "pico").diagnostics == ()
    assert run('Pin("LED")\n', "picow").diagnostics == ()
    assert run('Pin("LED")\n', "pico").diagnostics == ()
    assert codes(run('Pin("LED")\n')) == [("unknown-name", "LED")]


def test_adc2_with_network() -> None:
    body = "ADC(Pin(4))\n"
    assert run(body).diagnostics == ()
    r = run(body, head=HEAD + "import network\n")
    assert codes(r) == [("adc2-wifi", 4)]
    assert run("ADC(Pin(32))\n", head=HEAD + "import network\n").diagnostics == ()
    assert r.wifi


def test_pin_used_twice_in_different_peripherals() -> None:
    r = run("I2C(0, scl=Pin(22), sda=Pin(21))\nUART(1, tx=Pin(22))\n")
    assert codes(r) == [("duplicate", 22)]
    assert "line 3" in r.diagnostics[0].message
    # the same role again, or plain Pin(...) uses, are not a clash
    assert run("Pin(21, Pin.OUT)\nPin(21, Pin.OUT)\nPWM(Pin(21))\n").diagnostics == ()


def test_constants_and_named_pins() -> None:
    r = run("LED = 6\nA: int = 34\nPin(LED, Pin.OUT)\nPin(A, Pin.OUT)\n")
    assert codes(r) == [("flash", 6), ("input-only", 34)]
    # a constant assigned twice with different values is not trusted
    assert run("P = 6\nP = 21\nPin(P)\n").uses == ()
    assert run("P = 6\nP += 1\nPin(P)\n").uses == ()
    assert run("def f(p):\n    Pin(p)\n").uses == ()


def test_keyword_arguments_and_buses() -> None:
    r = run("Pin(id=6, mode=Pin.OUT)\nSPI(1, sck=Pin(18), mosi=Pin(23), miso=Pin(34))\n")
    assert codes(r) == [("flash", 6)]
    roles = {u.role for u in r.uses}
    assert {"pin", "spi.sck", "spi.mosi", "spi.miso"} <= roles
    r2 = run("SPI(1, miso=Pin(34), mosi=Pin(35))\n")
    assert codes(r2) == [("input-only", 35)]


def test_other_wrappers() -> None:
    body = (
        "import neopixel, onewire, dht\n"
        "neopixel.NeoPixel(Pin(6), 8)\nonewire.OneWire(Pin(7))\ndht.DHT22(Pin(8))\n"
        "Signal(Pin(9), invert=True)\nmachine.Pin(10)\n"
    )
    r = run(body)
    assert [u.pin for u in r.uses] == [6, 7, 8, 9, 10]
    assert {u.role for u in r.uses} == {"neopixel", "onewire", "dht", "pin"}
    assert all(c == "flash" for c, _ in codes(r))


def test_pico_adc_channels() -> None:
    assert run("ADC(0)\nADC(26)\nADC(4)\n", "pico").diagnostics == ()
    assert codes(run("ADC(9)\n", "pico")) == [("no-adc", 9)]
    assert codes(run("ADC(Pin(5))\n", "pico")) == [("no-adc", 5)]
    assert run("ADC(Pin(26))\n", "pico").diagnostics == ()


def test_positions_bytes_and_chars() -> None:
    r = analyze_pins('import machine\ns = "zażółć"; machine.Pin(6)\n', board("esp32"))
    (d,) = r.diagnostics
    line = 's = "zażółć"; machine.Pin(6)'
    char = line.index("6")
    byte = len(line[:char].encode("utf-8"))
    assert byte > char
    assert d.range.start == Pos(1, byte) and d.range.end == Pos(1, byte + 1)
    assert d.char_range.start == Pos(1, char) and d.char_range.end == Pos(1, char + 1)
    diag = d.to_diagnostic()
    assert diag.range == d.range and diag.severity == Severity.ERROR
    assert diag.source == "micropython" and diag.code == "flash"


def test_multiline_call_position() -> None:
    r = run("Pin(\n    6,\n    Pin.OUT)\n")
    assert r.diagnostics[0].range.start == Pos(3, 4)


def test_crlf_lines() -> None:
    r = analyze_pins("import machine\r\nmachine.Pin(6)\r\n", board("esp32"))
    assert r.diagnostics[0].range.start == Pos(1, 12)


def test_stale_result_kept_on_syntax_error() -> None:
    good = run("Pin(6)\n")
    assert codes(good) == [("flash", 6)]
    broken = analyze_pins(HEAD + "Pin(6\n", board("esp32"), good)
    assert broken.stale and broken.diagnostics == good.diagnostics
    assert broken.uses == good.uses
    # parse fixed: fresh again
    fresh = analyze_pins(HEAD + "Pin(21)\n", board("esp32"), broken)
    assert not fresh.stale and fresh.diagnostics == ()
    # no previous result: empty
    assert analyze_pins("def (", board("esp32")).diagnostics == ()


def test_stale_result_rechecked_when_board_changes() -> None:
    good = run("Pin(6)\n")
    other = analyze_pins(HEAD + "Pin(6\n", board("esp32c3"), good)
    assert other.stale and other.board_id == "esp32c3"
    assert codes(other) == []  # GPIO 6 is a normal pin on the C3
    again = analyze_pins(HEAD + "Pin(\n", board("esp32"), other)
    assert again.stale and codes(again) == [("flash", 6)]


def test_node_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mpy_pins, "MAX_NODES", 60)
    body = "".join(f"Pin({n})\n" for n in range(6, 12)) * 20
    r = run(body)
    assert r.truncated and r.micropython
    assert len(r.uses) == 10  # the start of the file, in source order
    assert [u.pin for u in r.uses] == [6, 7, 8, 9, 10, 11, 6, 7, 8, 9]
    assert r.diagnostics and r.diagnostics[0].code == "flash"


def test_huge_text_is_not_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mpy_pins, "MAX_CHARS", 10)
    r = run("Pin(6)\n")
    assert r.stale and r.uses == ()


def test_deeply_nested_source_does_not_raise() -> None:
    r = analyze_pins("import machine\nx = " + "(" * 2000 + "1" + ")" * 2000 + "\n", board("esp32"))
    assert r.diagnostics == ()


def test_text_over_max_chars_is_stale_not_parsed() -> None:
    text = "import machine\nmachine.Pin(6)\n" + "#" * mpy_pins.MAX_CHARS
    r = analyze_pins(text, board("esp32"))
    assert r.stale and r.uses == ()
    good = run("Pin(6)\n")
    kept = analyze_pins(text, board("esp32"), good)
    assert kept.stale and kept.diagnostics == good.diagnostics


def test_bluetooth_does_not_trigger_adc2_warning() -> None:
    r = run("ADC(Pin(4))\n", head=HEAD + "import bluetooth\nimport aioble\n")
    assert r.diagnostics == () and not r.wifi


def test_stale_on_board_change_keeps_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mpy_pins, "MAX_NODES", 30)
    good = run("Pin(6)\n" * 20)
    assert good.truncated
    other = analyze_pins("def (", board("esp32c3"), good)
    assert other.stale and other.truncated


def test_default_buses_on_esp32_have_no_false_positives() -> None:
    assert run("UART(2, tx=17, rx=16)\n").diagnostics == ()
    assert run("SPI(1, sck=14, mosi=13, miso=12)\n").diagnostics == ()


def test_pico_vsys_adc() -> None:
    assert run("ADC(3)\n", "pico").diagnostics == ()
    assert run("ADC(Pin(29))\n", "pico").diagnostics == ()
    w = run("ADC(3)\n", "picow")
    assert codes(w) == [("wifi", 3)]  # the pin is as written: ADC channel 3
    assert w.diagnostics[0].severity == Severity.WARNING
    assert "VSYS" in w.diagnostics[0].message
    assert codes(run("ADC(Pin(29))\n", "picow")) == [("wifi", 29)]


def test_wl_gpio_names_on_pico_w() -> None:
    assert run('Pin("WL_GPIO0", Pin.OUT)\n', "picow").diagnostics == ()
    assert codes(run('Pin("WL_GPIO0")\n', "pico")) == [("unknown-name", "WL_GPIO0")]


def test_esp8266_pins() -> None:
    r = run("a = ADC(0)\nb = ADC(Pin(0))\nc = Pin(9, Pin.OUT)\nd = Pin(16, Pin.IN)\n", "esp8266")
    assert codes(r) == [("no-adc", 0), ("flash", 9)]  # ADC(0) is A0: fine; a GPIO has no ADC


def test_rp2350_pins() -> None:
    r = run("a = ADC(4)\nb = ADC(26)\nc = Pin(25, Pin.OUT)\nd = Pin(30)\n", "pico2")
    assert codes(r) == [("no-gpio", 30)]
    w = run('a = Pin("LED", Pin.OUT)\nb = Pin(23)\n', "pico2_w")
    assert codes(w) == [("wifi", 23)]


def test_esp32c6_c5_pins() -> None:
    r = run("a = Pin(26, Pin.OUT)\nb = ADC(Pin(3))\nc = ADC(Pin(7))\n", "c6")
    assert codes(r) == [("flash", 26), ("no-adc", 7)]
    r5 = run("a = Pin(17)\nb = Pin(29)\nc = ADC(Pin(0))\n", "c5")
    assert codes(r5) == [("flash", 17), ("no-gpio", 29), ("no-adc", 0)]
