"""Arguments for a command line cmd.exe parses (core/cmd_quote.py): the pure rules, and on
Windows the real cmd.exe — directly and through a batch file that hands ``%*`` on, the
way an npm shim such as ``claude.cmd`` does."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from untitled3000.core.cmd_quote import (
    BatchFolderError,
    batch_program,
    cmd_arg,
    cmd_line,
    cmd_program,
    cmd_segment,
)

WINDOWS = sys.platform == "win32"

#: Arguments that must arrive unchanged (none of them may start a second command).
NASTY = [
    "x&echo INJECTED",
    "a|echo INJECTED",
    "a && echo INJECTED",
    "%PATH%",
    "%1 %* %~dp0",
    "50%",
    "%",
    "!PATH!",
    'say "hi"',
    '"',
    '""',
    'quote" & echo INJECTED & "',
    'back\\"slash',
    "^caret^ ^& ^^",
    "(paren) <in >out",
    "with space",
    "tail\\",
    "tail\\\\",
    "C:\\Program Files\\x\\",
    "",
    "zażółć ☃ 日本",
]


def test_pure_rules() -> None:
    assert cmd_arg("plain") == '"plain"'
    assert cmd_arg("") == '""'
    assert cmd_arg("a%b") == '"a"^%"b"'
    assert cmd_arg("%PATH%") == '""^%"PATH"^%""'
    assert cmd_arg('say "hi"') == '"say ""hi"""'
    assert cmd_arg('a\\"b') == '"a\\\\""b"'
    assert cmd_arg("C:\\") == '"C:\\\\"'
    assert cmd_arg("a\\b") == '"a\\b"'
    assert cmd_line(["C:\\x\\claude.cmd", "a b"]) == '"C:\\x\\claude.cmd" "a b"'
    assert cmd_segment("x\\", before_quote=True) == "x\\\\"
    assert cmd_segment("x\\", before_quote=False) == "x\\"
    for bad in ("two\nlines", "cr\r", "nul\0"):
        with pytest.raises(ValueError):
            cmd_arg(bad)


def test_cmd_never_sees_an_unquoted_special_character() -> None:
    # cmd.exe toggles its quoting at every '"': outside quotes only "^%" may appear
    for value in NASTY:
        quoted = False
        outside = []
        for c in cmd_arg(value):
            if c == '"':
                quoted = not quoted
            elif not quoted:
                outside.append(c)
        assert not quoted, value
        assert set("".join(outside).replace("^%", "")) == set(), (value, outside)


@pytest.fixture(scope="module")
def echo(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """``(script, batch)``: a Python script printing its arguments as ASCII JSON, and a
    batch file in a folder with a space and an ampersand that runs it with ``%*``."""
    d = tmp_path_factory.mktemp("cmd quote") / "a & b"
    d.mkdir()
    script = d / "echo_args.py"
    script.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    batch = d / "echo_args.cmd"
    batch.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="ascii")
    return script, batch


def _run(command_line: str) -> tuple[list[str], str]:
    comspec = os.environ.get("COMSPEC") or r"C:\Windows\System32\cmd.exe"
    proc = subprocess.run(
        f'"{comspec}" /d /v:off /s /c "{command_line}"',
        executable=comspec,
        capture_output=True,
        timeout=30,
        check=False,
    )
    out = proc.stdout.decode("utf-8", "replace")
    lines = [line for line in out.splitlines() if line.strip()]
    assert lines, (out, proc.stderr)
    return json.loads(lines[-1]), out


@pytest.mark.skipif(not WINDOWS, reason="cmd.exe")
def test_real_cmd_passes_every_argument_unchanged(echo: tuple[Path, Path]) -> None:
    script, _batch = echo
    got, out = _run(cmd_line([sys.executable, str(script), *NASTY]))
    assert got == NASTY
    assert "INJECTED" not in out.replace("echo INJECTED", "")


@pytest.mark.skipif(not WINDOWS, reason="cmd.exe")
def test_real_cmd_through_a_batch_file(echo: tuple[Path, Path]) -> None:
    _script, batch = echo
    got, out = _run(cmd_line([str(batch), *NASTY]))
    assert got == NASTY
    assert "INJECTED" not in out.replace("echo INJECTED", "")


def test_cmd_program_escapes_instead_of_quoting() -> None:
    assert cmd_program(r"C:\p\t.cmd") == r"C:\p\t.cmd"
    assert cmd_program(r"C:\100% (x)\a,b;c=d!\t.cmd") == r"C:\100^%^ ^(x^)\a^,b^;c^=d^!\t.cmd"


@pytest.mark.parametrize("bad", ["a\nb.cmd", "a\0b.cmd", 'a"b.cmd'])
def test_cmd_program_refuses_what_no_path_holds(bad: str) -> None:
    with pytest.raises(ValueError):
        cmd_program(bad)


def test_cmd_program_escapes_every_kind_of_space_but_not_letters() -> None:
    assert cmd_program("a\tb\u00a0c\u3000d\u2028e") == "a^\tb^\u00a0c^\u3000d^\u2028e"
    assert cmd_program("zażółć\\x-1.cmd") == "zażółć\\x-1.cmd"
    assert cmd_program("a$b'c[d]{e}~f+g@h#i") == "a$b'c[d]{e}~f+g@h#i"


def test_batch_program_checks_the_path_before_asking_for_a_short_one() -> None:
    def never(_p: str) -> str | None:
        raise AssertionError("asked")

    with pytest.raises(ValueError):
        batch_program("a&b\nc.cmd", never)
    with pytest.raises(BatchFolderError):
        batch_program("a&b.cmd", None)
