"""Pure tests of the MicroPython import check (``core/mpy_imports.py``)."""

from __future__ import annotations

from untitled3000.core.diagnostics import Severity
from untitled3000.core.mpy_imports import (
    ImportEnv,
    builtin_modules,
    check_imports,
    collect_imports,
    local_names,
    port_of,
)

BOARD = frozenset({"machine", "time", "json", "asyncio", "os", "sys"})


def mods(text: str) -> list[str]:
    return [r.module for r in collect_imports(text).refs]


def missing(text: str, env: ImportEnv) -> list[str]:
    return [d.name for d in check_imports(collect_imports(text), env)]


def test_collects_import_forms() -> None:
    text = (
        "import a.b, c as d\nfrom e.f import g\nfrom . import h\nfrom .i import j\n"
        "x = __import__('k')\n"
    )
    assert mods(text) == ["a.b", "c", "e.f", "k"]
    first = collect_imports(text).refs[0]
    assert first.top == "a" and first.range.start.line == 0 and first.range.start.col == 7


def test_fallback_idioms_are_skipped() -> None:
    text = (
        "try:\n    import ujson\nexcept ImportError:\n    import json\n"
        "try:\n    import a\nexcept (ValueError, ModuleNotFoundError):\n    pass\n"
        "try:\n    import b\nexcept Exception:\n    pass\n"
        "try:\n    import c\nexcept:\n    pass\n"
        "try:\n    import d\nexcept OSError:\n    pass\n"
        "try:\n    pass\nexcept ImportError:\n    import e\n"
        "try:\n    pass\nfinally:\n    import f\n"
    )
    # the fallback body is skipped, the handler body and an unrelated except are checked
    assert mods(text) == ["json", "d", "e", "f"]


def test_never_running_branches_are_skipped() -> None:
    text = (
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import a\nelse:\n    import b\n"
        "import typing\nif typing.TYPE_CHECKING:\n    import c\nif False:\n    import d\n"
        "if 0:\n    import e\nif x:\n    import f\n"
    )
    assert mods(text) == ["typing", "b", "typing", "f"]


def test_unparsable_text_is_stale() -> None:
    scan = collect_imports("import a\ndef broken(:\n")
    assert scan.stale and scan.refs == ()


def test_known_unknown_and_local() -> None:
    env = ImportEnv(modules=BOARD, local=frozenset({"mylib", "helpers"}), label="X v1")
    text = (
        "import machine\nimport mylib\nimport requests\nfrom helpers.sub import f\nimport numpy\n"
    )
    assert missing(text, env) == ["requests", "numpy"]


def test_always_there_and_aliases() -> None:
    env = ImportEnv(modules=BOARD)
    assert missing("import micropython, builtins, sys, utime, ujson\n", env) == []
    # a board that only knows the old names accepts the new ones
    old = ImportEnv(modules=frozenset({"utime", "ujson"}))
    assert missing("import time, json\n", old) == []
    assert missing("import uos\n", ImportEnv(modules=frozenset({"x"}))) == ["uos"]


def test_message_names_module_and_reason() -> None:
    env = ImportEnv(modules=BOARD, label="ESP32_GENERIC v1.29.0")
    (d,) = check_imports(collect_imports("import requests\n"), env)
    assert "requests" in d.message and "ESP32_GENERIC v1.29.0" in d.message
    diag = d.to_diagnostic()
    assert diag.severity == Severity.WARNING and diag.source == "micropython"
    assert diag.raw["top"] == "requests" and diag.code == "unknown-import"


def test_approximate_without_a_board_is_a_hint() -> None:
    env = ImportEnv(modules=None, port="rp2")
    (d,) = check_imports(collect_imports("import rp2\nimport esp32\n"), env)
    assert d.name == "esp32" and d.approximate
    assert "approximate" in d.message and "RP2" in d.message
    assert d.to_diagnostic().severity == Severity.HINT


def test_builtin_lists_per_port() -> None:
    assert "rp2" in builtin_modules("rp2") and "rp2" not in builtin_modules("esp32")
    assert "esp32" in builtin_modules("esp32") and "_thread" not in builtin_modules("esp8266")
    assert "machine" in builtin_modules("")
    assert [port_of(b) for b in ("rp2040w", "rp2350", "esp32c6", "esp32", "esp8266", "x")] == [
        "rp2",
        "rp2",
        "esp32",
        "esp32",
        "esp8266",
        "",
    ]


def test_local_names() -> None:
    entries = [("a.py", False), ("b.mpy", False), ("pkg", True), ("c.txt", False), ("1x.py", False)]
    assert local_names(entries) == {"a", "b", "pkg"}


def test_unicode_columns_are_bytes() -> None:
    (ref,) = collect_imports("x = 'żółw'; import zzz\n").refs
    assert ref.range.start.col == len("x = 'żółw'; import ".encode())


def test_platform_branches_are_cross_board_code() -> None:
    text = (
        "import sys\n"
        "if sys.platform == 'rp2':\n    import rp2\n"
        "elif sys.platform == 'esp32':\n    import esp32\n"
        "else:\n    import other\n"
        "if sys.implementation.name == 'micropython':\n    import mp_only\n"
        "if sys.version_info[0] == 3:\n    import three\n"
    )
    assert mods(text) == ["sys", "three"]


def test_alias_rule_consults_always_there_and_needs_a_known_base() -> None:
    env = ImportEnv(modules=frozenset({"requests", "time"}))
    assert missing("import usys, ubuiltins, urequests, utime, uzzz\n", env) == ["uzzz"]
    only_u = ImportEnv(modules=frozenset({"urequests"}))
    assert missing("import requests\n", only_u) == []
    assert missing("import requests\n", ImportEnv(modules=frozenset({"x"}))) == ["requests"]


def test_frozen_modules_of_the_esp_ports_are_known() -> None:
    for port in ("esp32", "esp8266"):
        assert {"ntptime", "webrepl", "upysh", "flashbdev", "inisetup"} <= builtin_modules(port)
    assert "ntptime" not in builtin_modules("rp2")
