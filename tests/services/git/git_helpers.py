"""Helpers for the git service tests: isolated git config, temp repositories, sync git."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

GIT = shutil.which("git")


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def sh(cwd: Path, *args: str, input: bytes | None = None, check: bool = True) -> bytes:
    """Synchronous git for test setup (inherits the isolated environment)."""
    assert GIT is not None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    r = subprocess.run(
        [GIT, *args], cwd=cwd, input=input, capture_output=True, check=False, creationflags=flags
    )
    if check and r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {r.stderr.decode(errors='replace')}")
    return r.stdout


def init_repo(path: Path, *, bare: bool = False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    sh(path, "init", "-q", "--bare" if bare else "-q", "-b", "main")
    if not bare:
        for k, v in (
            ("user.name", "Test User"),
            ("user.email", "test@example.com"),
            ("core.autocrlf", "false"),
            ("commit.gpgsign", "false"),
        ):
            sh(path, "config", k, v)
    return path


def write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    return path


def commit_all(repo: Path, message: str) -> str:
    sh(repo, "add", "-A")
    sh(repo, "commit", "-q", "-m", message)
    return sh(repo, "rev-parse", "HEAD").decode().strip()


def isolated_env(tmp: Path) -> dict[str, str]:
    """Environment overrides that keep the user's git config (signing, hooks, credential
    helpers, aliases) out of the tests."""
    empty = tmp / "empty-gitconfig"
    empty.write_text("")
    return {
        "GIT_CONFIG_GLOBAL": str(empty),
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }


def py_apply(old: bytes, patch: bytes) -> bytes | None:
    """Apply a forward patch in Python (strict context check). None = the file is deleted."""
    from untitled3000.core.gitdiff import parse_diff

    (fd,) = parse_diff(patch)
    src = old.split(b"\n")
    has_final = old.endswith(b"\n")
    if has_final or src == [b""]:
        src.pop()
    lines = [(s, True) for s in src]
    if lines and not has_final:
        lines[-1] = (lines[-1][0], False)
    out: list[tuple[bytes, bool]] = []
    pos = 0
    for h in fd.hunks:
        start = h.old_start - 1 if h.old_count else h.old_start
        out += lines[pos:start]
        pos = start
        for ln in h.lines:
            if ln.kind != "+":
                assert lines[pos] == (ln.content, not ln.no_newline), (lines[pos], ln)
                pos += 1
            if ln.kind != "-":
                out.append((ln.content, not ln.no_newline))
    out += lines[pos:]
    if fd.new_path is None:
        return None
    return b"".join(c + (b"\n" if eol else b"") for c, eol in out)


TEXT_V1 = "".join(f"line {i}\n" for i in range(1, 21))


def make_history(root: Path, spec: list[tuple[str, list[str], list[str]]]) -> dict[str, str]:
    """Commits without files: ``spec`` = ``[(name, parent names, branch names)]`` in creation
    order (parents first). Dates are fixed (one minute apart, so ``--date-order`` is stable);
    the subject is the name. Returns ``name -> oid``. Two git processes (``fast-import``)."""
    marks = root / ".git" / "history.marks"
    lines: list[str] = []
    for i, (name, parents, _) in enumerate(spec):
        lines += [
            f"commit refs/tmp/{name}",
            f"mark :{i + 1}",
            f"committer T <t@example.com> {1_700_000_000 + 60 * i} +0000",
            f"data {len(name)}",
            name,
        ]
        names = [n for n, _, _ in spec]
        if parents:
            lines.append(f"from :{names.index(parents[0]) + 1}")
            lines += [f"merge :{names.index(p) + 1}" for p in parents[1:]]
        lines.append("")
    sh(root, "fast-import", "--quiet", f"--export-marks={marks}", input="\n".join(lines).encode())
    by_mark = dict(ln.split() for ln in marks.read_text().splitlines())
    marks.unlink()
    oids = {name: by_mark[f":{i + 1}"] for i, (name, _, _) in enumerate(spec)}
    updates = [f"delete refs/tmp/{name}" for name, _, _ in spec]
    updates += [f"update refs/heads/{b} {oids[n]}" for n, _, branches in spec for b in branches]
    sh(root, "update-ref", "--stdin", input="\n".join(updates).encode() + b"\n")
    return oids
