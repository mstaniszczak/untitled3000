r"""Lock files that announce a bridge to Claude Code (blocking file I/O — run in the
AsyncRuntime's executor, never on the GUI thread).

``<lock dir>/<port>.lock`` holds the JSON of :func:`untitled3000.core.claude_target.
lock_file_content` (``pid``, ``workspaceFolders``, ``ideName``, ``transport``, ``authToken``)
plus any fields the target's placement adds. It contains the session's auth token, so it is
written atomically (temporary file + rename) with owner-only permissions on Linux / macOS
(directory 0700, file 0600; on Windows the user profile is already private).

Crash safety: :func:`remove_stale` deletes lock files *we* wrote (``ideName`` is ours) whose
editor process is gone — run when a bridge starts; :func:`register_exit_cleanup` removes
the live ones at interpreter exit if the window could not.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import logging
import os
import secrets
import threading
from collections.abc import Callable
from pathlib import Path

from untitled3000.core.claude_target import IDE_NAME

log = logging.getLogger(__name__)

LOCK_SUFFIX = ".lock"


def write_lock(path: Path, text: str) -> None:
    """Create / replace ``path`` atomically with ``text`` (directories created as needed)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            path.parent.chmod(0o700)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(text.encode("utf-8"))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def remove_lock(path: Path) -> bool:
    """Delete ``path``; False when it was not there (or could not be removed)."""
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError as e:
        log.warning("cannot remove the Claude Code lock file %s: %s", path, e)
        return False
    return True


def read_lock(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError, RecursionError:
        return None
    return data if isinstance(data, dict) else None


def remove_stale(
    lock_dir: Path,
    alive: Callable[[int], bool],
    *,
    ide_name: str = IDE_NAME,
    keep: frozenset[Path] = frozenset(),
) -> list[Path]:
    """Delete our own lock files in ``lock_dir`` whose editor process is gone (``ideName ==
    ide_name`` and ``alive(pid)`` false); other editors' lock files are never touched.
    Returns the removed paths."""
    removed: list[Path] = []
    try:
        entries = list(lock_dir.glob("*" + LOCK_SUFFIX))
    except OSError:
        return removed
    for p in entries:
        if p in keep:
            continue
        data = read_lock(p)
        if data is None or data.get("ideName") != ide_name:
            continue
        pid = data.get("pid")
        if isinstance(pid, int) and not isinstance(pid, bool) and alive(pid):
            continue
        if remove_lock(p):
            removed.append(p)
    return removed


# -- removal at interpreter exit (a window that crashed before its on_close) ----------------
_live: set[Path] = set()
_live_lock = threading.Lock()
_registered = False


def track(path: Path) -> None:
    """Remember a written lock file for :func:`register_exit_cleanup`."""
    global _registered
    with _live_lock:
        _live.add(path)
        if not _registered:
            atexit.register(_remove_all)
            _registered = True


def untrack(path: Path) -> None:
    with _live_lock:
        _live.discard(path)


def _remove_all() -> None:
    with _live_lock:
        paths = list(_live)
        _live.clear()
    for p in paths:
        remove_lock(p)


def register_exit_cleanup() -> None:
    """Make sure :func:`track`-ed lock files go away at interpreter exit (idempotent)."""
    global _registered
    with _live_lock:
        if not _registered:
            atexit.register(_remove_all)
            _registered = True
