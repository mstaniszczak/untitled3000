"""GitRunner: environment, command log, errors, timeouts, cancellation, settings."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
from git_helpers import run, write

from untitled3000.core.async_bridge import AsyncRuntime, ManualDispatcher, run_async
from untitled3000.services.git import (
    CommandRecord,
    GitError,
    GitNotFound,
    GitRepo,
    GitRunner,
    GitTimeout,
    format_command,
    settings_from,
)
from untitled3000.services.git.commandlog import CommandLog, display_args


def test_env_for_read_and_write(repo_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_DIR", "C:/somewhere/else")  # must not leak into our commands
    r = GitRunner()
    out = run(r.run(["var", "GIT_EDITOR"], cwd=repo_path))
    assert out.text.strip() == ":"
    # GIT_OPTIONAL_LOCKS is visible to hooks / aliases; check via a shell alias
    alias = ["-c", "alias.envdump=!env"]
    ro = run(r.run([*alias, "envdump"], cwd=repo_path)).text
    rw = run(r.run([*alias, "envdump"], cwd=repo_path, write=True)).text
    assert "GIT_OPTIONAL_LOCKS=0" in ro and "GIT_OPTIONAL_LOCKS" not in rw
    for text in (ro, rw):
        assert "GIT_TERMINAL_PROMPT=0" in text and "LC_ALL=C" in text
        assert "GIT_DIR=C:/somewhere/else" not in text


def test_command_log_records_and_subscribers(repo_path: Path) -> None:
    r = GitRunner(log_size=3)
    seen: list[CommandRecord] = []
    sub = r.log.subscribe(seen.append)
    run(r.run(["status", "--porcelain=v2"], cwd=repo_path))
    assert [s.state for s in seen] == ["running", "ok"]
    done = seen[-1]
    assert done.id == seen[0].id and done.returncode == 0 and done.duration is not None
    assert done.command_line == "git status --porcelain=v2"
    assert not done.write and done.cwd == str(repo_path)
    with pytest.raises(GitError):
        run(r.run(["rev-parse", "--verify", "no-such-ref"], cwd=repo_path))
    failed = seen[-1]
    assert failed.state == "failed" and failed.returncode == 128
    assert "fatal" in failed.stderr_tail or "Needed a single revision" in failed.stderr_tail
    run(r.run(["hash-object", "--stdin"], cwd=repo_path, input=b"abc"))
    assert seen[-1].stdin_size == 3
    run(r.run(["status"], cwd=repo_path, write=True))
    assert seen[-1].write
    assert len(r.log.entries()) == 3  # ring buffer
    assert r.log.entries()[-1].id == seen[-1].id
    sub.dispose()
    run(r.run(["status"], cwd=repo_path))
    assert len(seen) == 8  # 4 commands x (start, end) before dispose()


def test_command_log_subscriber_errors_are_isolated(repo_path: Path) -> None:
    r = GitRunner()

    def boom(_rec: CommandRecord) -> None:
        raise RuntimeError("ui bug")

    r.log.subscribe(boom)
    assert run(r.run(["status"], cwd=repo_path)).returncode == 0


def test_display_and_format_command() -> None:
    from untitled3000.services.git.commandlog import BASE_ARGS

    argv = ["C:/Program Files/Git/cmd/git.exe", *BASE_ARGS, "commit", "-F", "-", "--amend"]
    assert display_args(argv) == ["git", "commit", "-F", "-", "--amend"]
    assert format_command(["/usr/bin/git", *BASE_ARGS, "add", "--", "my file.txt"]) == (
        "git add -- 'my file.txt'"
    )
    log = CommandLog(0)
    assert log.maxlen == 1


def test_error_message(repo_path: Path) -> None:
    r = GitRunner()
    with pytest.raises(GitError) as ei:
        run(r.run(["checkout", "no-such-branch"], cwd=repo_path, write=True))
    e = ei.value
    assert e.returncode == 1
    assert e.command == "git checkout no-such-branch"
    assert "no-such-branch" in e.summary and not e.summary.startswith("error:")
    assert str(e).startswith("git checkout failed (exit code 1)")


def test_git_not_found(repo_path: Path, tmp_path: Path) -> None:
    r = GitRunner(str(tmp_path / "no" / "git.exe"))
    with pytest.raises(GitNotFound) as ei:
        run(r.run(["status"], cwd=repo_path))
    assert "git.path" in str(ei.value)
    with pytest.raises(GitNotFound):
        r.executable()
    r.set_git_path(None)
    assert os.path.isfile(r.executable())
    assert run(r.version()) >= (2, 30)


def test_timeout_kills_and_is_logged(repo_path: Path) -> None:
    r = GitRunner()
    # an alias that sleeps (git for Windows ships sh); stdin stays open → would block
    alias = f"alias.slow=!{Path(sys.executable).as_posix()} -c 'import time; time.sleep(30)'"
    t0 = time.perf_counter()
    with pytest.raises(GitTimeout) as ei:
        run(r.run(["-c", alias, "slow"], cwd=repo_path, timeout=0.5))
    assert time.perf_counter() - t0 < 10
    assert "timed out" in str(ei.value)
    assert r.log.entries()[-1].state == "timeout"


def test_cancellation_kills_and_is_logged(repo_path: Path) -> None:
    r = GitRunner()
    alias = f"alias.slow=!{Path(sys.executable).as_posix()} -c 'import time; time.sleep(30)'"

    async def main() -> None:
        task = asyncio.create_task(r.run(["-c", alias, "slow"], cwd=repo_path))
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    t0 = time.perf_counter()
    run(main())
    assert time.perf_counter() - t0 < 10
    assert r.log.entries()[-1].state == "cancelled"


def test_lock_retry(repo_path: Path) -> None:
    lock = repo_path / ".git" / "index.lock"
    write(lock, b"")
    write(repo_path / "a.txt", "x\n")
    r = GitRunner()

    async def main() -> None:
        async def unlock() -> None:
            # only after the first attempt failed on the lock: on a busy machine git may
            # start later than any fixed delay
            for _ in range(500):
                if any(e.state == "failed" for e in r.log.entries()):
                    break
                await asyncio.sleep(0.01)
            lock.unlink()

        t = asyncio.create_task(unlock())
        await r.run(["add", "a.txt"], cwd=repo_path, write=True)
        await t

    run(main())
    states = [e.state for e in r.log.entries()]
    assert states[0] == "failed" and states[-1] == "ok"
    # a read-only command is never retried
    write(lock, b"")
    with pytest.raises(GitError):
        run(r.run(["add", "a.txt"], cwd=repo_path))
    lock.unlink()


def test_writes_are_serialised(repo: GitRepo, repo_path: Path) -> None:
    for i in range(6):
        write(repo_path / f"n{i}.txt", f"{i}\n")

    async def main() -> None:
        await asyncio.gather(*(repo.stage(f"n{i}.txt") for i in range(6)))

    run(main())
    assert {e.path for e in run(repo.status()).staged} == {f"n{i}.txt" for i in range(6)}


def test_through_async_runtime(repo: GitRepo) -> None:
    rt = AsyncRuntime("git-test").start()
    try:
        disp = ManualDispatcher()
        results: list[object] = []
        fut = run_async(rt, disp, repo.status(), on_done=results.append)
        fut.result(10)
        disp.run_pending()
        assert len(results) == 1 and results[0].branch.head == "main"  # type: ignore[attr-defined]
    finally:
        rt.shutdown()


def test_settings_from() -> None:
    values = {"git.path": "C:/git/bin/git.exe", "git.status_debounce_ms": True, "git.gutter": 0}
    s = settings_from(lambda k, d: values.get(k, d))
    assert s.path == "C:/git/bin/git.exe"
    assert s.status_debounce_ms == 300  # bool is not a number here
    assert s.gutter is True  # 0 is not a bool
    assert s.enabled and s.blame_inline and s.fetch_interval_minutes == 0
    s = settings_from(lambda k, d: {"git.fetch_interval_minutes": -5}.get(k, d))
    assert s.fetch_interval_minutes == 0
