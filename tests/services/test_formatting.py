"""External formatters (services/formatting.py, API 1.8.0): stdin and temp_file modes,
exit codes, empty / non-UTF-8 results, timeouts, missing programs, option-like names."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from untitled3000.core.language_packs import parse_formatter_setting
from untitled3000.services.formatting import FormatFailed, FormatterMissing, run_formatter

UPPER = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read().decode().upper().encode())"
IN_PLACE = (
    "import sys, pathlib; p = pathlib.Path(sys.argv[1]); "
    "p.write_bytes(p.read_bytes().decode().upper().encode())"
)


def _fmt(obj: dict[str, object]) -> object:
    problems: list[str] = []
    f = parse_formatter_setting("toyfmt", {"languages": ["toy"], **obj}, problems, [])
    assert not problems and f is not None
    return f


def _run(fmt: object, text: str, tmp_path: Path, **kw: object) -> str:
    argv = fmt.command.for_os("windows" if sys.platform == "win32" else "linux")  # type: ignore[attr-defined]
    kw.setdefault("timeout_s", 30.0)
    return asyncio.run(
        run_formatter(
            fmt,  # type: ignore[arg-type]
            argv,
            text,
            path=tmp_path / "a.toy",
            project_root=tmp_path,
            trusted=True,
            **kw,  # type: ignore[arg-type]
        )
    )


def test_stdin_mode(tmp_path: Path) -> None:
    fmt = _fmt({"command": [sys.executable, "-c", UPPER]})
    assert _run(fmt, "let x = 1\n", tmp_path) == "LET X = 1\n"


def test_temp_file_mode_formats_a_copy_and_removes_it(tmp_path: Path) -> None:
    fmt = _fmt({"command": [sys.executable, "-c", IN_PLACE, "${file}"], "mode": "temp_file"})
    assert _run(fmt, "let ż\r\n", tmp_path) == "LET Ż\r\n"
    assert not (tmp_path / "a.toy").exists()  # never the real file


def test_exit_codes_and_failures(tmp_path: Path) -> None:
    changed = "import sys; sys.stdout.write(sys.stdin.read()); sys.exit(1)"
    assert (
        _run(
            _fmt({"command": [sys.executable, "-c", changed], "exit_codes": [0, 1]}), "x", tmp_path
        )
        == "x"
    )
    with pytest.raises(FormatFailed, match="exit code 1"):
        _run(_fmt({"command": [sys.executable, "-c", changed]}), "x", tmp_path)
    empty = "import sys; sys.stdin.read()"
    with pytest.raises(FormatFailed, match="returned no text"):
        _run(_fmt({"command": [sys.executable, "-c", empty]}), "x", tmp_path)
    assert _run(_fmt({"command": [sys.executable, "-c", empty]}), "", tmp_path) == ""
    latin = "import sys; sys.stdin.read(); sys.stdout.buffer.write(b'\\xff')"
    with pytest.raises(FormatFailed, match="not UTF-8"):
        _run(_fmt({"command": [sys.executable, "-c", latin]}), "x", tmp_path)


def test_a_timeout_kills_the_formatter(tmp_path: Path) -> None:
    slow = "import time; time.sleep(30)"
    with pytest.raises(FormatFailed, match="timed out"):
        _run(_fmt({"command": [sys.executable, "-c", slow]}), "x", tmp_path, timeout_s=0.5)


def test_a_missing_program_and_an_option_like_file_name(tmp_path: Path) -> None:
    fmt = _fmt({"command": ["no-such-toyfmt-xyz"]})
    with pytest.raises(FormatterMissing, match="toyup add fmt") as e:
        _run(fmt, "x", tmp_path, install_hint="toyup add fmt", search_path=str(tmp_path))
    assert e.value.program == "no-such-toyfmt-xyz"
    fmt = _fmt({"command": [sys.executable, "-c", UPPER, "${fileBasename}"]})
    with pytest.raises(FormatFailed, match="read as an option"):
        asyncio.run(
            run_formatter(
                fmt,  # type: ignore[arg-type]
                fmt.command.for_os("linux") or (),  # type: ignore[attr-defined]
                "x",
                path=tmp_path / "-x.toy",
                project_root=tmp_path,
                trusted=True,
                timeout_s=30.0,
            )
        )


def test_settings_entries() -> None:
    problems: list[str] = []
    assert parse_formatter_setting("toyfmt", {"on_save": False}, problems, []) is None
    assert parse_formatter_setting("x", 3, problems, []) is None
    assert problems == ["format.formatters.x: must be an object, not 3"]
    problems.clear()
    assert parse_formatter_setting("x", {"languages": ["toy"]}, problems, []) is None
    assert problems  # a command is required
