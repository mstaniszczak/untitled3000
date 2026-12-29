"""The built-in boards, as specs (see :func:`~untitled3000.core.mpy_boards.model.board_from_spec`).

Pin tables based on ESP Pin Doctor by Piotr Stankiewicz (pstankiewicz), used with permission.

Sources: the Espressif datasheets and technical reference manuals (ESP32, ESP32-S2, ESP32-S3,
ESP32-C3: "Pin Overview", "Strapping Pins", "ADC", "Touch Sensor", "DAC", "RTC GPIO") and the
RP2040 / RP2350 and Raspberry Pi Pico (W) / Pico 2 (W) datasheets, and the ESP32-C6 /
ESP32-C5 / ESP8266 datasheets. Board-level facts (the on-board LED, PSRAM on a
module) are marked as such in the notes.

Severities: ``error`` - using the pin this way does not work or crashes the board;
``warning`` - it works only under conditions that often bite (boot, REPL, PSRAM, WiFi);
``info`` - worth knowing (strapping pin, JTAG), never a diagnostic by itself.
"""

from __future__ import annotations

from typing import Any

_FLASH_MODULE = "Connected to the module's SPI flash: using it crashes the board."
_FLASH_PSRAM = "Connected to the SPI flash / PSRAM: using it crashes the board."
_S_HIGH_FLASH = "Strapping pin VDD_SPI: high at reset selects 1.8 V flash."
_USB_NATIVE = "Native USB (D- / D+): the REPL of boards that use it; using it cuts it."
_UART_TX = "UART0 TX: the boot log and a UART REPL."
_UART_RX = "UART0 RX: a UART REPL."
_S_LOW_BOOT = "Strapping pin: low at reset enters the bootloader."


def _n(pins: str, severity: str, tag: str, text: str) -> dict[str, str]:
    return {"pins": pins, "severity": severity, "tag": tag, "text": text}


ESP32: dict[str, Any] = {
    "id": "esp32",
    "name": "ESP32 (WROOM, DevKitC)",
    "chip": "ESP32",
    "aliases": ("esp32", "wroom", "esp32-wroom"),
    "gpios": "0-19,21-23,25-27,32-39",
    "adc": {
        36: "ADC1_CH0", 37: "ADC1_CH1", 38: "ADC1_CH2", 39: "ADC1_CH3", 32: "ADC1_CH4",
        33: "ADC1_CH5", 34: "ADC1_CH6", 35: "ADC1_CH7",
        4: "ADC2_CH0", 0: "ADC2_CH1", 2: "ADC2_CH2", 15: "ADC2_CH3", 13: "ADC2_CH4",
        12: "ADC2_CH5", 14: "ADC2_CH6", 27: "ADC2_CH7", 25: "ADC2_CH8", 26: "ADC2_CH9",
    },
    "touch": {
        4: "T0", 0: "T1", 2: "T2", 15: "T3", 13: "T4", 12: "T5", 14: "T6", 27: "T7",
        33: "T8", 32: "T9",
    },
    "dac": {25: "DAC1", 26: "DAC2"},
    "rtc": "0,2,4,12-15,25-27,32-39",
    "input_only": "34-39",
    "no_pull": "34-39",
    "adc2_needs_wifi_off": True,
    "esptool_chip": "esp32",
    "firmware_offset": 0x1000,
    "firmware_board": "ESP32_GENERIC",
    "notes": [
        _n("6-11", "error", "flash", _FLASH_MODULE),
        _n("0", "info", "strap",
           "Strapping pin: low at reset enters the bootloader (the BOOT button)."),
        _n("2", "info", "strap",
           "Strapping pin: must be low or floating at reset to enter the bootloader. "
           "The on-board LED of many DevKit boards."),
        _n("5", "info", "strap", "Strapping pin (SDIO timing): high at reset."),
        _n("12", "info", "strap",
           "Strapping pin MTDI (also the default SPI(1) MISO): high at reset selects 1.8 V "
           "flash and the board does not boot if something pulls it high at reset."),
        _n("15", "info", "strap", "Strapping pin MTDO: low at reset silences the boot log."),
        _n("1", "warning", "uart0",
           "UART0 TX: the REPL and the boot log; using it cuts the editor's REPL."),
        _n("3", "warning", "uart0", "UART0 RX: the REPL; using it cuts the editor's REPL."),
        _n("16-17", "info", "gpio",
           "Free on WROOM modules; used by the PSRAM on WROVER modules (see esp32-wrover)."),
        _n("12-15", "info", "jtag", "JTAG (MTDI, MTCK, MTMS, MTDO)."),
        _n("34-39", "info", "in", "Input only, no internal pull-up or pull-down."),
        _n("37-38", "info", "nc", "Not on the pin header of most modules (SENSOR_CAPP / CAPN)."),
    ],
}  # fmt: skip

ESP32_WROVER: dict[str, Any] = {
    **ESP32,
    "id": "esp32-wrover",
    "name": "ESP32 (WROVER, SPIRAM)",
    "aliases": ("esp32-wrover", "wrover", "esp32spiram", "esp32-spiram", "spiram"),
    "notes": [
        *ESP32["notes"],
        _n("16-17", "warning", "psram", "Used by the PSRAM of WROVER modules (SPIRAM firmware)."),
    ],
}

ESP32_S2: dict[str, Any] = {
    "id": "esp32s2",
    "name": "ESP32-S2 (Saola, S2 Mini)",
    "chip": "ESP32-S2",
    "aliases": ("esp32s2", "esp32-s2", "s2"),
    "gpios": "0-21,26-46",
    "adc": {g: f"ADC1_CH{g - 1}" for g in range(1, 11)}
    | {g: f"ADC2_CH{g - 11}" for g in range(11, 21)},
    "touch": {g: f"T{g}" for g in range(1, 15)},
    "dac": {17: "DAC1", 18: "DAC2"},
    "rtc": "0-21",
    "input_only": "46",
    "adc2_needs_wifi_off": True,
    "esptool_chip": "esp32s2",
    "firmware_offset": 0x1000,
    "firmware_board": "ESP32_GENERIC_S2",
    "notes": [
        _n("26-32", "error", "flash", _FLASH_PSRAM),
        _n("0", "info", "strap", _S_LOW_BOOT),
        _n("45", "warning", "strap", _S_HIGH_FLASH),
        _n("46", "info", "strap", "Strapping pin (boot mode), input only."),
        _n("19-20", "warning", "usb", _USB_NATIVE),
        _n("43", "warning", "uart0", _UART_TX),
        _n("44", "warning", "uart0", _UART_RX),
        _n("39-42", "info", "jtag", "JTAG (MTCK, MTDO, MTDI, MTMS)."),
    ],
}

ESP32_S3: dict[str, Any] = {
    "id": "esp32s3",
    "name": "ESP32-S3 (DevKitC-1, WROOM-1)",
    "chip": "ESP32-S3",
    "aliases": ("esp32s3", "esp32-s3", "s3"),
    "gpios": "0-21,26-48",
    "adc": {g: f"ADC1_CH{g - 1}" for g in range(1, 11)}
    | {g: f"ADC2_CH{g - 11}" for g in range(11, 21)},
    "touch": {g: f"T{g}" for g in range(1, 15)},
    "rtc": "0-21",
    "adc2_needs_wifi_off": True,
    "esptool_chip": "esp32s3",
    "firmware_offset": 0x0,
    "firmware_board": "ESP32_GENERIC_S3",
    "notes": [
        _n("26-32", "error", "flash", _FLASH_PSRAM),
        _n(
            "33-37",
            "warning",
            "psram",
            "Used by octal PSRAM / flash on N...R8 modules (e.g. ESP32-S3-WROOM-1-N16R8).",
        ),
        _n("0", "info", "strap", _S_LOW_BOOT),
        _n("3", "info", "strap", "Strapping pin (JTAG source)."),
        _n("45", "warning", "strap", _S_HIGH_FLASH),
        _n("46", "info", "strap", "Strapping pin (boot mode / ROM log)."),
        _n("19-20", "warning", "usb", _USB_NATIVE),
        _n("43", "warning", "uart0", _UART_TX),
        _n("44", "warning", "uart0", _UART_RX),
        _n("39-42", "info", "jtag", "JTAG (MTCK, MTDO, MTDI, MTMS)."),
        _n("48", "info", "led", "The RGB LED (WS2812) of the DevKitC-1 v1.1."),
    ],
}

ESP32_C3: dict[str, Any] = {
    "id": "esp32c3",
    "name": "ESP32-C3 (DevKitM-1, C3 Mini)",
    "chip": "ESP32-C3",
    "aliases": ("esp32c3", "esp32-c3", "c3"),
    "gpios": "0-21",
    "adc": {g: f"ADC1_CH{g}" for g in range(0, 5)} | {5: "ADC2_CH0"},
    "rtc": "0-5",
    "adc2_needs_wifi_off": True,
    "esptool_chip": "esp32c3",
    "firmware_offset": 0x0,
    "firmware_board": "ESP32_GENERIC_C3",
    "notes": [
        _n("12-17", "error", "flash", "Connected to the SPI flash: using it crashes the board."),
        _n("2", "info", "strap", "Strapping pin: must be high at reset to boot."),
        _n(
            "8",
            "info",
            "strap",
            "Strapping pin: must be high at reset to enter the bootloader; the RGB LED of "
            "the DevKitM-1 and the blue LED of many C3 boards (also the default SPI MISO).",
        ),
        _n(
            "9",
            "info",
            "strap",
            "Strapping pin: low at reset enters the bootloader (the BOOT button).",
        ),
        _n(
            "18-19",
            "warning",
            "usb",
            "USB Serial/JTAG (D- / D+): the REPL of boards without a USB-UART chip.",
        ),
        _n("20", "warning", "uart0", _UART_RX),
        _n("21", "warning", "uart0", _UART_TX),
        _n(
            "5",
            "warning",
            "adc2",
            "ADC2 on the C3 gives wrong readings (Espressif: do not use it).",
        ),
        _n("4-7", "info", "jtag", "JTAG (MTMS, MTDI, MTCK, MTDO)."),
    ],
}


ESP32_C6: dict[str, Any] = {
    "id": "esp32c6",
    "name": "ESP32-C6 (DevKitC-1, DevKitM-1)",
    "chip": "ESP32-C6",
    "aliases": ("esp32c6", "esp32-c6", "c6"),
    "gpios": "0-30",
    "adc": {g: f"ADC1_CH{g}" for g in range(0, 7)},
    "rtc": "0-7",  # the LP GPIOs
    "esptool_chip": "esp32c6",
    "firmware_offset": 0x0,
    "firmware_board": "ESP32_GENERIC_C6",
    "notes": [
        _n("24-30", "error", "flash", "Connected to the SPI flash: using it crashes the board."),
        _n("4-5", "info", "strap", "Strapping pin (MTMS / MTDI): sampled at reset."),
        _n(
            "8",
            "info",
            "strap",
            "Strapping pin (boot log); the RGB LED (WS2812) of the DevKitC-1.",
        ),
        _n(
            "9",
            "info",
            "strap",
            "Strapping pin: low at reset enters the bootloader (the BOOT button).",
        ),
        _n("15", "info", "strap", "Strapping pin (JTAG source)."),
        _n(
            "12-13",
            "warning",
            "usb",
            "USB Serial/JTAG (D- / D+): the REPL of boards without a USB-UART chip.",
        ),
        _n("16", "warning", "uart0", _UART_TX),
        _n("17", "warning", "uart0", _UART_RX),
        _n("4-7", "info", "jtag", "JTAG (MTMS, MTDI, MTCK, MTDO)."),
    ],
}

ESP32_C5: dict[str, Any] = {
    "id": "esp32c5",
    "name": "ESP32-C5 (DevKitC-1)",
    "chip": "ESP32-C5",
    "aliases": ("esp32c5", "esp32-c5", "c5"),
    "gpios": "0-28",
    "adc": {g: f"ADC1_CH{g - 1}" for g in range(1, 7)},
    "rtc": "0-6",  # the LP GPIOs
    "esptool_chip": "esp32c5",
    "firmware_offset": 0x2000,  # not 0: the C5's firmware image starts at 0x2000
    "firmware_board": "ESP32_GENERIC_C5",
    "notes": [
        _n("16-22", "error", "flash", "Connected to the SPI flash: using it crashes the board."),
        _n("2", "info", "strap", "Strapping pin (MTMS): sampled at reset."),
        _n("7", "info", "strap", "Strapping pin (MTDO): sampled at reset."),
        _n("25-28", "info", "strap", "Strapping pin (boot mode / SPI boot): sampled at reset."),
        _n(
            "13-14",
            "warning",
            "usb",
            "USB Serial/JTAG (D- / D+): the REPL of boards without a USB-UART chip.",
        ),
        _n("11", "warning", "uart0", _UART_TX),
        _n("12", "warning", "uart0", _UART_RX),
    ],
}

ESP8266: dict[str, Any] = {
    "id": "esp8266",
    "name": "ESP8266 (NodeMCU, Wemos D1 mini)",
    "chip": "ESP8266",
    "aliases": ("esp8266", "esp-8266", "nodemcu", "8266"),
    "gpios": "0-16",
    # ADC(0) is the one analog input A0 (not a GPIO): the checker skips it
    "adc_internal": {0: "the analog input A0"},
    "esptool_chip": "esp8266",
    "firmware_offset": 0x0,
    "write_flash_args": ("--flash-size", "detect"),
    "firmware_board": "ESP8266_GENERIC",
    "notes": [
        _n("6-11", "error", "flash", _FLASH_MODULE),
        _n("0", "info", "strap", "Strapping pin: low at reset enters the bootloader (FLASH)."),
        _n(
            "2",
            "info",
            "strap",
            "Strapping pin: must be high at reset. The on-board LED of most modules (active low).",
        ),
        _n("15", "info", "strap", "Strapping pin: must be low at reset."),
        _n("1", "warning", "uart0", _UART_TX),
        _n("3", "warning", "uart0", _UART_RX),
        _n(
            "16",
            "info",
            "gpio16",
            "GPIO16 has no interrupts and no PWM, and only a pull-down; it wakes the chip "
            "from deep sleep (wire it to RST).",
        ),
        _n("12-15", "info", "spi", "Hardware SPI(1): MISO 12, MOSI 13, SCK 14 (CS 15)."),
    ],
}


def _rp2(chip: str, wireless: bool) -> dict[str, Any]:
    two = chip == "RP2350"
    pico = "Pico 2" if two else "Pico"
    if wireless:
        notes = [
            _n(
                "23-25",
                "error",
                "wifi",
                f"Used by the CYW43 wireless chip on the {pico} W (not on the header); "
                'the LED is Pin("LED").',
            ),
            _n(
                "29",
                "warning",
                "wifi",
                "ADC(3) reads VSYS only while the radio is idle (CYW43 shares GP29).",
            ),
        ]
    else:
        notes = [
            _n(
                "23",
                "warning",
                "power",
                f"{pico}: the regulator's power-save mode (not on the header).",
            ),
            _n("24", "warning", "power", f"{pico}: VBUS sense (not on the header)."),
            _n("25", "info", "led", f'{pico}: the on-board LED (also Pin("LED")).'),
            _n(
                "29",
                "info",
                "power",
                f"{pico}: VSYS / 3 through a divider, for ADC(3) (not on the header).",
            ),
        ]
    named: dict[str, int | None] = {f"GP{g}": g for g in range(29)}
    named["LED"] = None if wireless else 25
    if wireless:  # GPIOs of the radio chip, not of the RP2040 / RP2350
        named.update({"WL_GPIO0": None, "WL_GPIO1": None, "WL_GPIO2": None})
    if two:
        ident = "rp2350w" if wireless else "rp2350"
        aliases = (
            ("rp2350w", "pico2w", "pico2_w", "pico-2-w", "pico2wh")
            if wireless
            else ("rp2350", "pico2", "pico-2")
        )
        firmware_board = "RPI_PICO2_W" if wireless else "RPI_PICO2"
    else:
        ident = "rp2040w" if wireless else "rp2040"
        aliases = (
            ("rp2040w", "picow", "pico_w", "pico-w") if wireless else ("rp2040", "rp2", "pico")
        )
        firmware_board = "RPI_PICO_W" if wireless else "RPI_PICO"
    return {
        "id": ident,
        "name": f"Raspberry Pi {pico}{' W' if wireless else ''} ({chip})",
        "chip": chip,
        "aliases": aliases,
        "gpios": "0-29",
        "adc": {26: "ADC0", 27: "ADC1", 28: "ADC2", 29: "ADC3"},
        "named": named,
        "adc_channels": {0: 26, 1: 27, 2: 28, 3: 29},
        "adc_internal": {4: "the internal temperature sensor"},
        "firmware_board": firmware_board,
        "notes": notes,
    }


RP2040 = _rp2("RP2040", False)
RP2040_W = _rp2("RP2040", True)
RP2350 = _rp2("RP2350", False)
RP2350_W = _rp2("RP2350", True)

SPECS: tuple[dict[str, Any], ...] = (
    ESP32,
    ESP32_WROVER,
    ESP32_S2,
    ESP32_S3,
    ESP32_C3,
    ESP32_C6,
    ESP32_C5,
    ESP8266,
    RP2040,
    RP2040_W,
    RP2350,
    RP2350_W,
)
