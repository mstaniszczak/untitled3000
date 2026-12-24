"""Where the import check looks for modules besides the board's own list: the folders of the
project (blocking I/O - run it through ``AsyncRuntime``), and the cached module list of a
board (``probe.py``'s cache; the board is never asked here).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from pathlib import Path

from untitled3000.core.mpy_imports import local_names
from untitled3000.services.micropython.models import DeviceInfo
from untitled3000.services.micropython.probe import load_cache

log = logging.getLogger(__name__)

MAX_ENTRIES = 5000  # per folder; a bigger one is looked at up to this many names


def _scan(folder: Path) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []
    try:
        with os.scandir(folder) as it:
            for e in it:
                if len(out) >= MAX_ENTRIES:
                    break
                try:
                    out.append((e.name, e.is_dir()))
                except OSError:
                    continue
    except OSError:
        pass
    return out


def local_module_names(
    sync_root: Path, project_root: Path | None = None, extra: Iterable[Path] = ()
) -> frozenset[str]:
    """Module names under ``lib/`` of the sync root, the sync root, the project root and the
    ``extra`` folders (the file's own folder): ``x.py`` / ``x.mpy`` and package folders."""
    names: set[str] = set()
    folders = [sync_root / "lib", sync_root]
    if project_root is not None:
        folders.append(project_root)
    folders.extend(extra)
    for folder in folders:
        names |= local_names(_scan(folder))
    return frozenset(names)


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
