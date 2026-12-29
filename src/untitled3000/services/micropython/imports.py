"""Where the import check looks for modules besides the board's own list: the folders of the
project (blocking I/O - run it through ``AsyncRuntime``), and the cached module list of a
board (``probe.py``'s cache; the board is never asked here).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from untitled3000.core.mpy_imports import local_names
from untitled3000.services.micropython.models import DeviceInfo
from untitled3000.services.micropython.probe import load_cache

log = logging.getLogger(__name__)

MAX_ENTRIES = 5000  # per folder; a bigger one is looked at up to this many names
MAX_DIRS = 300  # sub folders opened per folder to see whether they are packages


def _is_package(folder: Path) -> bool:
    """A folder is a module when it holds ``__init__.py`` / ``.mpy`` or any ``.py`` /
    ``.mpy`` file (a namespace package), looked at one level only."""
    try:
        with os.scandir(folder) as it:
            for n, e in enumerate(it):
                if n >= MAX_ENTRIES:
                    break
                if e.name.endswith((".py", ".mpy")):
                    return True
    except OSError:
        pass
    return False


def _scan(folder: Path) -> list[tuple[str, bool]]:
    """``(name, is_dir)`` of the module candidates in ``folder``: files, and folders that are
    packages (dot folders, ``__pycache__`` and folders without Python files are not)."""
    out: list[tuple[str, bool]] = []
    dirs = 0
    try:
        with os.scandir(folder) as it:
            for e in it:
                if len(out) >= MAX_ENTRIES:
                    break
                try:
                    if not e.is_dir():
                        out.append((e.name, False))
                    elif not e.name.startswith(".") and e.name != "__pycache__":
                        dirs += 1
                        if dirs <= MAX_DIRS and _is_package(Path(e.path)):
                            out.append((e.name, True))
                except OSError:
                    continue
    except OSError:
        pass
    return out


def local_module_names(sync_root: Path) -> frozenset[str]:
    """Module names that reach the board: ``lib/`` of the sync root and the sync root itself
    (``x.py`` / ``x.mpy``, package folders). Nothing else counts - a module next to the
    project or the file is not on the board's path."""
    top = {n for n in local_names(_scan(sync_root)) if n != "lib"}  # lib/ is the search path
    return frozenset(top | local_names(_scan(sync_root / "lib")))


def cached_modules(info: DeviceInfo | None) -> frozenset[str] | None:
    """The module list stored for the board behind ``info`` (``None``: no board, or its list
    was never read)."""
    if info is None or not info.machine:
        return None
    return load_cache((info.machine, tuple(info.version), info.mpy, info.uname_version))


def board_label(info: DeviceInfo | None) -> str:
    """``ESP32 module with ESP32 v1.29.0`` - how a message names the board."""
    if info is None:
        return ""
    return f"{info.machine} v{info.version_str}".strip()
