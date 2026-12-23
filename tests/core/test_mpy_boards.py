"""Board data against datasheet facts (spot checks) and the spec builder."""

from __future__ import annotations

import pytest

from untitled3000.core.mpy_boards import (
    BOARDS,
    Board,
    board_from_spec,
    find_board,
    parse_pins,
    register,
)


def b(name: str) -> Board:
    board = find_board(name)
    assert board is not None
    return board


def test_all_boards_present() -> None:
    assert set(BOARDS) == {
        "esp32",
        "esp32-wrover",
        "esp32s2",
        "esp32s3",
        "esp32c3",
        "esp32c6",
        "esp32c5",
        "esp8266",
        "rp2040",
        "rp2040w",
        "rp2350",
        "rp2350w",
    }


def test_find_board_aliases() -> None:
    assert b("S3").id == "esp32s3"
    assert b(" ESP32-C3 ").id == "esp32c3"
    assert b("pico").id == "rp2040"
    assert b("Pico W").id == "rp2040w"
    assert b("pico_w").id == "rp2040w"
    assert b("wrover").id == "esp32-wrover"
    assert b("ESP32 SPIRAM").id == "esp32-wrover"
    assert b("wroom").id == "esp32"
    assert find_board("nope") is None
    assert find_board(None) is None


def test_esp32_facts() -> None:
    e = b("esp32")
    assert e.pin(24) is None and e.pin(20) is None and e.pin(40) is None
    assert all(e.pins[g].flash for g in range(6, 12))
    assert not e.pins[5].flash
    # input only, no internal pull: GPIO 34-39
    assert all(e.pins[g].input_only and e.pins[g].no_pull for g in range(34, 40))
    assert not e.pins[33].input_only
    # DAC on 25 / 26 only
    assert [g for g, p in e.pins.items() if p.dac] == [25, 26]
    assert e.pins[25].dac == "DAC1" and e.pins[26].dac == "DAC2"
    # ADC1 / ADC2 split
    assert e.pins[36].adc == "ADC1_CH0" and not e.pins[36].adc2
    assert e.pins[32].adc == "ADC1_CH4"
    assert e.pins[4].adc == "ADC2_CH0" and e.pins[4].adc2
    assert e.pins[26].adc == "ADC2_CH9"
    assert e.pins[21].adc is None
    # touch: T0 = GPIO4 ... T9 = GPIO32
    assert e.pins[4].touch == "T0" and e.pins[32].touch == "T9" and e.pins[33].touch == "T8"
    assert sum(1 for p in e.pins.values() if p.touch) == 10
    # strapping + UART0 + PSRAM
    assert all(e.pins[g].strapping for g in (0, 2, 5, 12, 15))
    assert e.pins[1].uart0 and e.pins[3].uart0
    assert not e.pins[16].psram and not e.pins[17].psram  # WROOM: free
    w = b("esp32-wrover")
    assert w.pins[16].psram and w.pins[17].psram and w.pins[16].worst() == "warning"
    assert w.pins[12].adc == e.pins[12].adc and w.pins[6].flash
    assert e.pins[12].worst() == "info" and e.pins[12].strapping
    assert e.pins[0].rtc and not e.pins[21].rtc
    assert e.adc2_needs_wifi_off
    assert e.esptool_chip == "esp32" and e.firmware_offset == 0x1000


def test_esp32s2_facts() -> None:
    s = b("esp32s2")
    assert all(s.pin(g) is None for g in (22, 23, 24, 25, 47))
    assert s.pins[46].input_only and s.pins[46].strapping
    assert s.pins[17].dac == "DAC1" and s.pins[18].dac == "DAC2"
    assert s.pins[1].adc == "ADC1_CH0" and s.pins[10].adc == "ADC1_CH9"
    assert s.pins[11].adc == "ADC2_CH0" and s.pins[20].adc == "ADC2_CH9"
    assert s.pins[14].touch == "T14" and s.pins[15].touch is None
    assert s.pins[19].usb and s.pins[20].usb
    assert s.pins[43].uart0 and s.pins[44].uart0
    assert all(s.pins[g].flash for g in range(26, 33))
    assert s.pins[0].strapping and s.pins[45].strapping
    assert s.firmware_offset == 0x1000


def test_esp32s3_facts() -> None:
    s = b("esp32s3")
    assert all(s.pin(g) is None for g in (22, 25, 49))
    assert not any(p.dac for p in s.pins.values())
    assert s.pins[1].adc == "ADC1_CH0" and s.pins[11].adc == "ADC2_CH0"
    assert s.pins[14].touch == "T14"
    assert s.pins[19].usb and s.pins[20].usb
    assert s.pins[43].uart0 and s.pins[44].uart0
    assert all(s.pins[g].flash for g in range(26, 33))
    assert all(s.pins[g].psram for g in range(33, 38))
    assert all(s.pins[g].strapping for g in (0, 3, 45, 46))
    assert s.firmware_offset == 0 and s.esptool_chip == "esp32s3"


def test_esp32c3_facts() -> None:
    c = b("esp32c3")
    assert sorted(c.pins) == list(range(22))
    assert all(c.pins[g].flash for g in range(12, 18))
    assert c.pins[0].adc == "ADC1_CH0" and c.pins[4].adc == "ADC1_CH4"
    assert c.pins[5].adc == "ADC2_CH0"
    assert not any(p.touch or p.dac for p in c.pins.values())
    assert all(c.pins[g].strapping for g in (2, 8, 9))
    assert c.pins[18].usb and c.pins[19].usb
    assert c.pins[20].uart0 and c.pins[21].uart0
    assert c.firmware_offset == 0


def test_pico_facts() -> None:
    p = b("pico")
    assert sorted(p.pins) == list(range(30))
    assert [g for g, i in p.pins.items() if i.adc] == [26, 27, 28, 29]
    assert p.pins[26].adc == "ADC0"
    assert p.adc_channels == {0: 26, 1: 27, 2: 28, 3: 29}
    assert 4 in p.adc_internal
    assert p.named["LED"] == 25 and p.named["GP15"] == 15
    assert not any(i.cyw43 for i in p.pins.values())
    assert p.pins[29].worst() == "info"
    assert p.esptool_chip is None and not p.adc2_needs_wifi_off


def test_pico_w_facts() -> None:
    p = b("picow")
    assert all(p.pins[g].cyw43 and p.pins[g].worst() == "error" for g in (23, 24, 25))
    assert p.pins[29].cyw43 and p.pins[29].worst() == "warning"  # VSYS ADC, radio idle only
    assert p.named["WL_GPIO0"] is None and p.named["WL_GPIO2"] is None
    assert "WL_GPIO0" not in b("pico").named
    assert not p.pins[22].cyw43
    assert p.named["LED"] is None


def test_pico2_facts() -> None:
    p = b("pico2")
    assert p.id == "rp2350" and p.chip == "RP2350" and sorted(p.pins) == list(range(30))
    assert [g for g, i in p.pins.items() if i.adc] == [26, 27, 28, 29]
    assert p.adc_channels == {0: 26, 1: 27, 2: 28, 3: 29} and 4 in p.adc_internal
    assert p.named["LED"] == 25 and p.esptool_chip is None
    assert not any(i.cyw43 for i in p.pins.values())
    w = b("Pico 2 W")
    assert w.id == "rp2350w" and b("pico2_w") is w and b("pico-2-w") is w
    assert all(w.pins[g].cyw43 and w.pins[g].worst() == "error" for g in (23, 24, 25))
    assert w.named["LED"] is None and "WL_GPIO0" in w.named
    assert "Pico 2 W" in w.name and "Pico 2" in p.name
    assert b("pico").id == "rp2040"  # "pico" stays the first Pico


def test_esp32c6_facts() -> None:
    c = b("c6")
    assert c.id == "esp32c6" and sorted(c.pins) == list(range(31))
    assert all(c.pins[g].flash for g in range(24, 31))
    assert c.pins[0].adc == "ADC1_CH0" and c.pins[6].adc == "ADC1_CH6" and c.pins[7].adc is None
    assert not any(p.touch or p.dac for p in c.pins.values())
    assert all(c.pins[g].strapping for g in (4, 5, 8, 9, 15))
    assert c.pins[12].usb and c.pins[13].usb
    assert c.pins[16].uart0 and c.pins[17].uart0
    assert c.esptool_chip == "esp32c6" and c.firmware_offset == 0


def test_esp32c5_facts() -> None:
    c = b("esp32-c5")
    assert c.id == "esp32c5" and sorted(c.pins) == list(range(29))
    assert all(c.pins[g].flash for g in range(16, 23))
    assert c.pins[1].adc == "ADC1_CH0" and c.pins[6].adc == "ADC1_CH5" and c.pins[0].adc is None
    assert c.pins[13].usb and c.pins[14].usb
    assert c.pins[11].uart0 and c.pins[12].uart0
    assert c.esptool_chip == "esp32c5" and c.firmware_offset == 0x2000


def test_esp8266_facts() -> None:
    e = b("ESP8266")
    assert b("nodemcu") is e and sorted(e.pins) == list(range(17))
    assert all(e.pins[g].flash and e.pins[g].worst() == "error" for g in range(6, 12))
    assert not any(e.pins[g].flash for g in (0, 5, 12, 16))
    assert not any(p.adc or p.touch or p.dac for p in e.pins.values())  # only A0, not a GPIO
    assert 0 in e.adc_internal  # ADC(0) is A0
    assert all(e.pins[g].strapping for g in (0, 2, 15))
    assert e.pins[1].uart0 and e.pins[3].uart0
    assert e.pins[16].worst() == "info" and "no interrupts" in e.pins[16].notes[0].text
    assert e.esptool_chip == "esp8266" and e.firmware_offset == 0
    assert e.write_flash_args == ("--flash-size", "detect")


def test_firmware_board_names() -> None:
    names = {i: b.firmware_board for i, b in BOARDS.items()}
    assert names == {
        "esp32": "ESP32_GENERIC",
        "esp32-wrover": "ESP32_GENERIC",
        "esp32s2": "ESP32_GENERIC_S2",
        "esp32s3": "ESP32_GENERIC_S3",
        "esp32c3": "ESP32_GENERIC_C3",
        "esp32c6": "ESP32_GENERIC_C6",
        "esp32c5": "ESP32_GENERIC_C5",
        "esp8266": "ESP8266_GENERIC",
        "rp2040": "RPI_PICO",
        "rp2040w": "RPI_PICO_W",
        "rp2350": "RPI_PICO2",
        "rp2350w": "RPI_PICO2_W",
    }


def test_notes_are_consistent() -> None:
    for board in BOARDS.values():
        for gpio, info in board.pins.items():
            assert info.gpio == gpio
            assert info.worst() in (None, "error", "warning", "info")
            if info.flash:
                assert info.worst() == "error"
            if info.input_only and board.id.startswith("esp32") and board.id != "esp32s2":
                assert info.no_pull


def test_parse_pins() -> None:
    assert parse_pins("0-3, 5,7-8") == [0, 1, 2, 3, 5, 7, 8]
    assert parse_pins("") == []
    assert parse_pins(4) == [4]


def test_board_from_spec_adds_a_board() -> None:
    spec = {
        "id": "testboard",
        "name": "Test",
        "chip": "X",
        "aliases": ("tb",),
        "gpios": "0-3",
        "adc": {1: "ADC1_CH0"},
        "input_only": "3",
        "notes": [{"pins": "0-1", "severity": "warning", "tag": "strap", "text": "t"}],
    }
    try:
        board = register(spec)
        assert find_board("TB") is board
        assert board.pins[1].adc == "ADC1_CH0" and board.pins[1].strapping
        assert board.pins[3].input_only and board.pin(4) is None
    finally:
        BOARDS.pop("testboard", None)


def test_board_from_spec_rejects_unknown_gpio() -> None:
    base = {"id": "x", "name": "x", "chip": "x", "gpios": "0-1"}
    with pytest.raises(ValueError):
        board_from_spec({**base, "adc": {5: "ADC1_CH0"}})
    with pytest.raises(ValueError):
        board_from_spec({**base, "input_only": "9"})
    with pytest.raises(ValueError):
        board_from_spec(
            {**base, "notes": [{"pins": "7", "severity": "info", "tag": "t", "text": "t"}]}
        )
    with pytest.raises(ValueError):
        board_from_spec(
            {**base, "notes": [{"pins": "1", "severity": "bad", "tag": "t", "text": "t"}]}
        )
