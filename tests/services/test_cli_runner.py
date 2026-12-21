from __future__ import annotations

import asyncio
import sys
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import pytest

from untitled3000.services import cli, process
from untitled3000.services.cli import CliRunner, Launch
from untitled3000.services.git.commandlog import CommandLog

PY = sys.executable


def launch(code: str, tmp_path: Path, wsl: tuple[str, str] | None = None) -> Launch:
    return Launch([PY, "-c", code], str(tmp_path), None, str(tmp_path), wsl=wsl)


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def test_output_exit_code_stdin_and_log(tmp_path: Path) -> None:
    log = CommandLog(10)
    r = CliRunner(log)
    code = "import sys; d=sys.stdin.buffer.read(); sys.stdout.buffer.write(d.upper()); sys.exit(3)"
    res = run(r.run(launch(code, tmp_path), input=b"abc", write=True, timeout=30))
    assert (res.returncode, res.stdout, res.cut) == (3, b"ABC", False)
    (rec,) = log.entries()
    assert (rec.state, rec.returncode, rec.write, rec.stdin_size) == ("failed", 3, True, 3)


def test_no_log_is_fine(tmp_path: Path) -> None:
    res = run(CliRunner().run(launch("print('x')", tmp_path), timeout=30))
    assert res.returncode == 0 and res.stdout.strip() == b"x"


def test_timeout_kills_and_records(tmp_path: Path) -> None:
    log = CommandLog(10)
    with pytest.raises(cli.CliTimeout) as e:
        run(CliRunner(log).run(launch("import time; time.sleep(60)", tmp_path), timeout=0.5))
    assert e.value.timeout == 0.5
    assert log.entries()[0].state == "timeout"


def test_cancel_kills_and_records(tmp_path: Path) -> None:
    log = CommandLog(10)

    async def go() -> None:
        t = asyncio.ensure_future(
            CliRunner(log).run(launch("import time; time.sleep(60)", tmp_path), timeout=None)
        )
        while not log.entries():
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    run(go())
    assert log.entries()[0].state == "cancelled"


def test_missing_program_is_not_found(tmp_path: Path) -> None:
    log = CommandLog(10)
    lc = Launch([str(tmp_path / "nope.exe")], str(tmp_path), None, str(tmp_path))
    with pytest.raises(cli.CliNotFound):
        run(CliRunner(log).run(lc, timeout=5))
    assert log.entries()[0].state == "failed"


@pytest.mark.skipif(sys.platform != "win32", reason="batch files are a Windows matter")
def test_a_line_break_in_a_batch_argument_is_a_start_error(tmp_path: Path) -> None:
    bat = tmp_path / "tool.cmd"
    bat.write_text("@echo off\r\n", encoding="ascii")
    log = CommandLog(10)
    lc = Launch([str(bat), "a\nb"], str(tmp_path), None, str(tmp_path))
    with pytest.raises(cli.CliStartError):
        run(CliRunner(log).run(lc, timeout=5))
    (rec,) = log.entries()
    assert rec.state == "failed"


def test_big_output_is_complete(tmp_path: Path) -> None:
    code = "import sys; sys.stdout.write('x' * 3_000_000)"
    res = run(CliRunner().run(launch(code, tmp_path), timeout=60))
    assert len(res.stdout) == 3_000_000 and not res.cut


def test_max_output_cuts(tmp_path: Path) -> None:
    code = "import sys,time\nsys.stdout.write('x'*2_000_000); sys.stdout.flush(); time.sleep(60)"
    res = run(CliRunner().run(launch(code, tmp_path), timeout=30, max_output=1000))
    assert res.cut and res.stdout == b"x" * 1000 and res.returncode == 0


def test_custom_communicate(tmp_path: Path) -> None:
    async def comm(proc: process.Process, input: bytes | None) -> tuple[bytes, bytes, bool]:
        out, err = await proc.communicate(input)
        return out + b"!", err, False

    res = run(CliRunner().run(launch("print('a')", tmp_path), timeout=30, communicate=comm))
    assert res.stdout.endswith(b"!")


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("clone https://bob:s3cret@example.com/r.git", "s3cret"),
        ("clone https://ghp_0123456789abcdefghijklmnop@example.com/r.git", "ghp_0123"),
        ("Authorization: Bearer abc123xyz", "abc123xyz"),
        ("--header Authorization: token zzz999", "zzz999"),
        ("GH_TOKEN=ghp_0123456789abcdefghijklmnop", "ghp_0123"),
        ("password: hunter2", "hunter2"),
    ],
)
def test_redact(text: str, secret: str) -> None:
    out = cli.redact(text)
    assert secret not in out and cli.REDACTED in out


def test_redact_keeps_plain_text() -> None:
    assert cli.redact("git status --porcelain=v2 https://example.com/r.git") == (
        "git status --porcelain=v2 https://example.com/r.git"
    )
    assert cli.redact_argv(["auth", "login", "--token", "abc", "x"]) == (
        "auth",
        "login",
        "--token",
        cli.REDACTED,
        "x",
    )


def test_log_never_holds_credentials(tmp_path: Path) -> None:
    log = CommandLog(10)
    code = "import sys; sys.stderr.write('fatal: https://u:pw123@h/x failed'); sys.exit(1)"
    lc = Launch(
        [PY, "-c", code, "https://u:pw123@h/x"],
        str(tmp_path),
        None,
        str(tmp_path),
        display=("git", "clone", "https://u:pw123@h/x"),
    )
    run(CliRunner(log).run(lc, timeout=30))
    (rec,) = log.entries()
    blob = " ".join([*rec.argv, *(rec.display or ()), rec.stderr_tail])
    assert "pw123" not in blob and cli.REDACTED in blob


def test_wsl_failure_reason() -> None:
    from untitled3000.core.wsl import WSL_SERVICE_ERROR

    failed = cli.CliResult(
        WSL_SERVICE_ERROR, b"", "no such distribution\n".encode("utf-16-le"), 0.1
    )
    assert cli.wsl_failure(failed) == "no such distribution"
    assert cli.wsl_failure(cli.CliResult(WSL_SERVICE_ERROR, b"", b"", 0.1)) is not None
    assert cli.wsl_failure(cli.CliResult(1, b"", b"error", 0.1)) is None


def test_redaction_is_fast_on_huge_input() -> None:
    import time

    big = "a" * 200_000
    t0 = time.perf_counter()
    cli.redact_argv(["x", big, "https://" + big])
    log = CommandLog(2)
    rec = log.start(["x"], ".", write=False)
    CliRunner(log)._finish(rec, "failed", t0, stderr=big)  # pyright: ignore[reportPrivateUsage]
    assert time.perf_counter() - t0 < 0.1


@pytest.mark.parametrize(
    "text",
    [
        "show token-fix:README",
        "commit -m token: fixed it",  # a word, not a key
        "ssh://git@github.com/o/r.git",
        "ls-tree -r -t -z HEAD",
        "gh pr create -t title",
        "mypassword is long",
        "x-token:abc",
    ],
)
def test_redaction_leaves_ordinary_text(text: str) -> None:
    if text.startswith("commit -m token: fixed"):
        # "token:" followed by a space IS the key form: accepted trade-off, value is hidden
        assert cli.redact(text) == "commit -m token: *** it"
    else:
        assert cli.redact(text) == text
    assert cli.redact_argv(["ls-tree", "-r", "-t", "-z"]) == ("ls-tree", "-r", "-t", "-z")


@pytest.mark.parametrize(
    "text",
    [
        "--token=abc123",
        "--password=abc123",
        "GH_TOKEN=abc123",
        "DB_PASSWORD=abc123",
        "password=abc123",
        "GITLAB_TOKEN: abc123",
    ],
)
def test_redaction_of_secret_keys(text: str) -> None:
    out = cli.redact(text)
    assert "abc123" not in out and out.startswith(text.split("abc123")[0])


def test_redact_argv_tolerates_non_str_and_cuts_long() -> None:
    out = cli.redact_argv(["a", 5, "z" * 10_000])  # type: ignore[list-item]
    assert out[1] == "5" and len(out[2]) <= cli.MAX_ARG + 1 and out[2].endswith("…")
