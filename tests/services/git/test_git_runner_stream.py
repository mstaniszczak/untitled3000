"""``GitRunner.stream``: git's output while it runs, the command log, errors, untrusted folders."""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest
from git_helpers import run

from untitled3000.services.git import GitError, GitRunner


def test_runner_stream_yields_chunks_and_logs(repo_path: Path) -> None:
    runner = GitRunner()

    async def go() -> bytes:
        got = b""
        async with contextlib.aclosing(runner.stream(["log", "--format=%s"], cwd=repo_path)) as it:
            async for chunk in it:
                got += chunk
        return got

    assert run(go()).decode().split() == ["second", "first"]
    rec = runner.log.entries()[-1]
    assert rec.state == "ok" and rec.returncode == 0 and not rec.write
    assert rec.command_line.startswith("git log --format=%s")


def test_runner_stream_error_after_output_raises_giterror(repo_path: Path) -> None:
    runner = GitRunner()
    alias = "alias.boom=!echo hi; echo oops >&2; exit 3"

    async def go() -> tuple[bytes, GitError]:
        got = b""
        try:
            async with contextlib.aclosing(
                runner.stream(["-c", alias, "boom"], cwd=repo_path)
            ) as it:
                async for chunk in it:
                    got += chunk
        except GitError as e:
            return got, e
        raise AssertionError("no error")

    got, err = run(go())
    assert got.strip() == b"hi" and err.returncode == 3 and "oops" in err.stderr
    rec = runner.log.entries()[-1]
    assert rec.state == "failed" and rec.returncode == 3 and "oops" in rec.stderr_tail


def test_runner_stream_works_in_an_untrusted_folder(repo_path: Path) -> None:
    runner = GitRunner(trust=lambda path: None)  # nothing is trusted: read-only is allowed

    async def go() -> int:
        n = 0
        async with contextlib.aclosing(runner.stream(["log", "--format=%H"], cwd=repo_path)) as it:
            async for chunk in it:
                n += len(chunk)
        return n

    assert run(go()) == 2 * 41


def test_runner_stream_missing_directory_is_a_giterror(tmp_path: Path) -> None:
    runner = GitRunner()

    async def go() -> None:
        async with contextlib.aclosing(
            runner.stream(["log"], cwd=tmp_path / "does-not-exist")
        ) as it:
            async for _ in it:
                pass

    with pytest.raises(GitError):
        run(go())
