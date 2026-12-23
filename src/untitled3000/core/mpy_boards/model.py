"""Board data model: what each GPIO can do, and the builder that turns a plain spec into it.

A board is described by a JSON-like *spec* (see :func:`board_from_spec`), so another board is
a data entry, not code. Pin lists are strings such as ``"0-19,21-23,32-39"``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

type Severity = Literal["error", "warning", "info"]

SEVERITIES: tuple[Severity, ...] = ("error", "warning", "info")

# Note tags with a meaning of their own (anything else is allowed, just a badge)
TAG_FLASH = "flash"  # wired to the module's SPI flash
TAG_PSRAM = "psram"
TAG_STRAP = "strap"  # strapping pin: sampled at reset
TAG_UART0 = "uart0"  # the boot log / REPL UART
TAG_USB = "usb"  # native USB (D-, D+)
TAG_WIFI = "wifi"  # CYW43 wireless chip (Pico W)


@dataclass(frozen=True, slots=True)
class Note:
    severity: Severity
    text: str
    tag: str  # short badge: "flash", "strap", "uart0" ...


@dataclass(frozen=True, slots=True)
class PinInfo:
    gpio: int
    adc: str | None = None  # "ADC1_CH4"; rp2: "ADC0"
    touch: str | None = None  # "T9"
    dac: str | None = None  # "DAC1"
    rtc: bool = False  # an RTC GPIO: wakes from deep sleep, keeps its state there
    input_only: bool = False
    no_pull: bool = False  # no internal pull-up / pull-down
    notes: tuple[Note, ...] = ()

    @property
    def adc2(self) -> bool:
        return bool(self.adc and self.adc.startswith("ADC2"))

    def has_tag(self, tag: str) -> bool:
        return any(n.tag == tag for n in self.notes)

    @property
    def flash(self) -> bool:
        return self.has_tag(TAG_FLASH)

    @property
    def psram(self) -> bool:
        return self.has_tag(TAG_PSRAM)

    @property
    def strapping(self) -> bool:
        return self.has_tag(TAG_STRAP)

    @property
    def uart0(self) -> bool:
        return self.has_tag(TAG_UART0)

    @property
    def usb(self) -> bool:
        return self.has_tag(TAG_USB)

    @property
    def cyw43(self) -> bool:
        return self.has_tag(TAG_WIFI)

    def worst(self) -> Severity | None:
        found = [n.severity for n in self.notes]
        for severity in SEVERITIES:
            if severity in found:
                return severity
        return None


@dataclass(frozen=True, slots=True)
class Board:
    id: str
    name: str
    chip: str
    pins: Mapping[int, PinInfo]
    # Pin("LED") and other names MicroPython accepts (None: a name that is not a GPIO)
    named: Mapping[str, int | None] = field(default_factory=dict)
    adc2_needs_wifi_off: bool = False
    adc_channels: Mapping[int, int] = field(default_factory=dict)  # rp2: ADC(n) -> GPIO
    adc_internal: Mapping[int, str] = field(default_factory=dict)  # rp2: ADC(4) -> sensor
    esptool_chip: str | None = None  # None: not flashed with esptool (UF2 instead)
    firmware_offset: int = 0
    write_flash_args: tuple[str, ...] = ()  # extra esptool write-flash options (ESP8266)
    firmware_board: str | None = None  # the board's name on micropython.org/download/
    aliases: tuple[str, ...] = ()

    def pin(self, gpio: int) -> PinInfo | None:
        return self.pins.get(gpio)


def parse_pins(spec: str | int | list[int]) -> list[int]:
    """``"0-3,5"`` -> ``[0, 1, 2, 3, 5]`` (also a single int or a list)."""
    if isinstance(spec, int):
        return [spec]
    if isinstance(spec, list):
        return list(spec)
    out: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        lo, sep, hi = part.partition("-")
        out.extend(range(int(lo), int(hi) + 1) if sep else [int(lo)])
    return out


def board_from_spec(spec: Mapping[str, Any]) -> Board:
    """Build a :class:`Board` from a spec dict.

    Keys: ``id``, ``name``, ``chip``, ``gpios`` (pin list), optional ``adc`` / ``touch`` /
    ``dac`` (``{gpio: label}``), ``rtc`` / ``input_only`` / ``no_pull`` (pin lists), ``notes``
    (list of ``{"pins", "severity", "tag", "text"}``), ``named``, ``adc2_needs_wifi_off``,
    ``adc_channels``, ``adc_internal``, ``esptool_chip``, ``firmware_offset``,
    ``write_flash_args``, ``firmware_board``, ``aliases``.
    Raises ``ValueError`` for a label or note on a GPIO the board does not have.
    """
    gpios = parse_pins(spec["gpios"])
    known = set(gpios)

    def labels(key: str) -> dict[int, str]:
        table = {int(k): str(v) for k, v in spec.get(key, {}).items()}
        _check(key, table, known)
        return table

    def flags(key: str) -> set[int]:
        pins = set(parse_pins(spec.get(key, "")))
        _check(key, pins, known)
        return pins

    adc, touch, dac = labels("adc"), labels("touch"), labels("dac")
    rtc, input_only, no_pull = flags("rtc"), flags("input_only"), flags("no_pull")
    notes: dict[int, list[Note]] = {}
    for n in spec.get("notes", ()):
        severity = n["severity"]
        if severity not in SEVERITIES:
            raise ValueError(f"bad note severity {severity!r}")
        pins = parse_pins(n["pins"])
        _check("notes", pins, known)
        for g in pins:
            notes.setdefault(g, []).append(Note(severity, n["text"], n["tag"]))
    pins_out = {
        g: PinInfo(
            g,
            adc=adc.get(g),
            touch=touch.get(g),
            dac=dac.get(g),
            rtc=g in rtc,
            input_only=g in input_only,
            no_pull=g in no_pull,
            notes=tuple(notes.get(g, ())),
        )
        for g in gpios
    }
    return Board(
        id=spec["id"],
        name=spec["name"],
        chip=spec["chip"],
        pins=pins_out,
        named=dict(spec.get("named", {})),
        adc2_needs_wifi_off=bool(spec.get("adc2_needs_wifi_off", False)),
        adc_channels={int(k): v for k, v in spec.get("adc_channels", {}).items()},
        adc_internal={int(k): v for k, v in spec.get("adc_internal", {}).items()},
        esptool_chip=spec.get("esptool_chip"),
        firmware_offset=int(spec.get("firmware_offset", 0)),
        write_flash_args=tuple(spec.get("write_flash_args", ())),
        firmware_board=spec.get("firmware_board"),
        aliases=tuple(spec.get("aliases", ())),
    )


def _check(key: str, pins: Any, known: set[int]) -> None:
    unknown = sorted(set(pins) - known)
    if unknown:
        raise ValueError(f"{key}: GPIO {unknown} is not in the board's gpios")
