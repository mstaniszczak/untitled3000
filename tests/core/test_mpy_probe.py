"""The device probe's pure part: the script and the parser of its answer."""

from __future__ import annotations

import ast

from untitled3000.core import mpy_probe
from untitled3000.core.mpy_probe import BoardFacts, decode_mpy, parse_modules, parse_probe

RP2_LISTING = """__main__          _asyncio          _boot             _boot_fat
_onewire          _rp2              _thread           aioble/__init__
aioble/central    array             asyncio/__init__  asyncio/core
binascii          bluetooth         builtins          cmath
collections       errno             framebuf          gc
hashlib           io                json              machine
math              micropython       neopixel          network
os                platform          random            rp2
select            socket            struct            sys
time              uasyncio
Plus any modules on the filesystem
"""

ESP32_LISTING = """__main__          _boot             _espnow           _onewire
_thread           _webrepl          apa106            argparse
asyncio/__init__  asyncio/core      binascii          bluetooth
btree             builtins          cmath             collections
cryptolib         deflate           dht               ds18x20
errno             esp               esp32             espnow
flashbdev         framebuf          gc                hashlib
inisetup          io                json              machine
math              micropython       mip/__init__      mip/__main__
neopixel          network           ntptime           onewire
os                platform          random            re
requests/__init__ select            socket            ssl
struct            sys               time              tls
uctypes           umqtt/robust      umqtt/simple      upysh
urequests         vfs               webrepl           websocket
Plus any modules on the filesystem
"""

ESP8266_LISTING = """__main__     _boot        _onewire     _webrepl     apa102
array        binascii     btree        builtins     collections
dht          ds18x20      errno        esp          flashbdev
framebuf     gc           hashlib      inisetup     io
json         machine      math         micropython  neopixel
network      ntptime      onewire      os           random
select       socket       struct       sys          time
uasyncio     ucryptolib   uctypes      upip         upip_utarfile
urequests    websocket    webrepl      webrepl_setup
Plus any modules on the filesystem
"""


def answer(*lines: str, listing: str | None = None) -> str:
    out = "\n".join(lines) + "\n"
    if listing is not None:
        out += f"{mpy_probe.MODULES_MARK}\n{listing}{mpy_probe.END_MARK}\n"
    return out


FULL = answer(
    "('version', (1, 24, 0, ''))",
    "('release', '1.24.0')",
    "('machine', 'Raspberry Pi Pico with RP2040')",
    "('platform', 'rp2')",
    "('mpy', 4870)",
    "('fs', (1441792, 1400832, 4096))",
    "('freq', 125000000)",
    "('mem', (180000, 20000))",
    listing=RP2_LISTING,
)


def test_probe_code_is_valid_python_and_cleans_up() -> None:
    for modules in (True, False):
        code = mpy_probe.probe_code(modules=modules)
        ast.parse(code)
        assert ("help('modules')" in code) is modules
        assert code.rstrip().endswith("del _u3k_s,_u3k_o,_u3k_p,_u3k_g")
        assert "f'" not in code and ":=" not in code  # minimal builds
    assert len(mpy_probe.probe_code().encode()) < 1600  # ESP8266 has little RAM


def test_parse_full_answer() -> None:
    f = parse_probe(FULL)
    assert f.version == (1, 24, 0) and f.version_str == "1.24.0"
    assert f.release == "1.24.0"
    assert f.machine == "Raspberry Pi Pico with RP2040" and f.platform == "rp2"
    assert f.mpy == 4870
    assert (f.mpy_version, f.mpy_sub, f.arch_index, f.arch) == (6, 3, 4, "armv6m")
    assert (f.fs_total, f.fs_free, f.fs_block) == (1441792, 1400832, 4096)
    assert (f.mem_free, f.mem_alloc) == (180000, 20000)
    assert f.freq == 125_000_000
    assert f.modules is not None and {"machine", "asyncio", "asyncio.core", "aioble"} <= f.modules
    assert "Plus" not in f.modules and "any" not in f.modules and "filesystem" not in f.modules
    assert isinstance(f, BoardFacts)


def test_old_two_item_fs_answer_has_no_block_size() -> None:
    f = parse_probe(answer("('fs', (1441792, 1400832))"))
    assert (f.fs_total, f.fs_free, f.fs_block) == (1441792, 1400832, None)


def test_decode_mpy() -> None:
    # (version 6, sub-version 3, arch xtensawin = 10, flags 5)
    mpy = 6 | (3 << 8) | (10 << 10) | (5 << 16)
    assert decode_mpy(mpy) == (6, 3, 10, "xtensawin", 5)
    assert decode_mpy(6) == (6, 0, 0, None, 0)
    assert decode_mpy(6 | (63 << 10))[3] == "unknown63"
    assert decode_mpy(None) == (None, None, None, None, None)
    names = mpy_probe.ARCH_NAMES
    assert names[4] == "armv6m" and names[11] == "rv32imc" and names[9] == "xtensa"


def test_every_field_is_optional() -> None:
    f = parse_probe(answer("('platform', 'esp8266')"))
    assert f == BoardFacts(platform="esp8266")
    assert parse_probe("") == BoardFacts()
    assert parse_probe(b"\xff\xfe garbage \x00\n(((\n") == BoardFacts()


def test_garbage_and_wrong_types_are_ignored() -> None:
    out = answer(
        "hello from main.py",
        "('version', 'x')",
        "('release', 5)",
        "('mpy', 'six')",
        "('fs', (1, 2, 3, 4))",
        "('mem', None)",
        "('freq', (240000000, 80000000))",
        "('machine', 'ESP32 module')",
        "('bad'",
        "(1, 2)",
        "[1, 2]",
        "('platform', 'esp32') trailing",
    )
    f = parse_probe(out)
    assert f.version is None and f.release is None and f.mpy is None
    assert f.fs_total is None and f.mem_free is None
    assert f.freq == 240_000_000  # first item of the tuple
    assert f.machine == "ESP32 module"
    assert f.platform is None


def test_version_keeps_leading_ints_only() -> None:
    assert parse_probe(answer("('version', (1, 25, 0, 'preview'))")).version == (1, 25, 0)
    assert parse_probe(answer("('version', ('a', 1))")).version is None


def test_no_mpy_old_firmware() -> None:
    f = parse_probe(answer("('version', (1, 9, 4))", "('machine', 'ESP module with ESP8266')"))
    assert f.mpy is None and f.mpy_version is None and f.arch is None and f.arch_flags is None


def test_modules_missing_empty_or_truncated_are_none() -> None:
    assert parse_probe(answer("('platform', 'rp2')")).modules is None
    assert parse_probe(answer("('platform', 'rp2')", listing="")).modules is None
    # truncated: the end marker never came
    cut = answer("('platform', 'rp2')") + mpy_probe.MODULES_MARK + "\n" + RP2_LISTING[:200]
    assert parse_probe(cut).modules is None
    # not asked: the listing is ignored
    assert parse_probe(FULL, modules_asked=False).modules is None


def test_listing_formats() -> None:
    rp2 = parse_modules(RP2_LISTING)
    assert {"machine", "rp2", "uasyncio", "aioble", "aioble.central", "asyncio.core"} <= rp2
    assert "asyncio/__init__" not in rp2 and "asyncio.__init__" not in rp2
    esp32 = parse_modules(ESP32_LISTING)
    assert {"esp32", "espnow", "mip", "mip.__main__", "umqtt", "umqtt.simple", "requests"} <= esp32
    esp8266 = parse_modules(ESP8266_LISTING)
    assert {"upip", "urequests", "esp", "uasyncio", "webrepl_setup"} <= esp8266
    assert "esp32" not in esp8266
    assert parse_modules("") == frozenset()
    assert parse_modules("Plus any modules on the filesystem\n") == frozenset()


def test_listing_crlf_and_noise() -> None:
    crlf = RP2_LISTING.replace("\n", "\r\n")
    assert parse_modules(crlf) == parse_modules(RP2_LISTING)
    assert parse_modules("os   sys   <weird>   a-b   \x00x") == frozenset({"os", "sys"})


def test_first_value_of_a_key_wins() -> None:
    f = parse_probe(answer("('platform', 'rp2')", "('platform', 'spoofed')"))
    assert f.platform == "rp2"


def test_build_string_and_fail_marker() -> None:
    f = parse_probe(answer("('build', 'v1.24.0 on 2024-10-25 (GNU 13.2.1)')"))
    assert f.build == "v1.24.0 on 2024-10-25 (GNU 13.2.1)"
    # help('modules') raised halfway: the partial listing is not trusted
    out = (
        answer("('platform', 'rp2')")
        + f"{mpy_probe.MODULES_MARK}\nos  sys\n{mpy_probe.FAIL_MARK}\n"
    )
    assert parse_probe(out).modules is None
    assert parse_probe(out).platform == "rp2"


def test_script_prints_end_only_after_the_listing_completed() -> None:
    code = mpy_probe.probe_code()
    tail = code.split("print('#modules')")[1]
    assert (
        tail.index("help('modules')") < tail.index("print('#end')") < tail.index("print('#fail')")
    )
    assert "pass" not in tail  # no silent except around the listing
