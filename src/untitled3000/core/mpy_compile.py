"""Compile ``.py`` to ``.mpy`` at sync: the pure part (wx-free, no processes).

Which files are compiled (:class:`MpyCompileOptions`), what the compiled file is called,
how a produced ``.mpy`` is checked against the board (:func:`check_header`), how an
mpy-cross error becomes a line and a message (:func:`parse_error`), the cache file name
(:func:`cache_name`) and how compiled files take the place of their sources in the list of
local files (:func:`graft`). Running mpy-cross is ``services/micropython/mpycross.py``.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from untitled3000.core.globs import glob_match
from untitled3000.core.mpy_sync import LocalFile

DEFAULT_EXCLUDE: tuple[str, ...] = ("main.py", "boot.py")
ALWAYS_SOURCE = frozenset(DEFAULT_EXCLUDE)  # never compiled (the board starts them as .py)
SERVER = "mpy-cross"  # the diagnostics source of compile errors
MAX_OPT_LEVEL = 3


@dataclass(frozen=True, slots=True)
class MpyCompileOptions:
    """``micropython.mpy_compile`` / ``mpy_exclude`` / ``mpy_opt_level`` (one place to read
    them, so that per-target settings can nest them later)."""

    enabled: bool = False
    exclude: tuple[str, ...] = DEFAULT_EXCLUDE  # globs relative to the sync root
    opt_level: int | None = None  # mpy-cross -O<n>; None = its default

    def wants(self, rel: str) -> bool:
        """``rel`` is a ``.py`` file that is not excluded. The board runs the root ``main.py``
        and ``boot.py`` as source files, so those are never compiled, whatever ``exclude``
        says."""
        if not rel.endswith(".py") or rel in ALWAYS_SOURCE:
            return False
        return not any(glob_match(p, rel) for p in self.exclude)


def mpy_rel(rel: str) -> str:
    """``lib/x.py`` -> ``lib/x.mpy``."""
    return rel[:-3] + ".mpy" if rel.endswith(".py") else rel + ".mpy"


def select_sources(
    local: Mapping[str, LocalFile],
    options: MpyCompileOptions,
    is_excluded: Callable[[str], bool] | None = None,
) -> list[str]:
    """The files to compile: wanted by ``options``, without an ``.mpy`` of their own beside
    them (that one is the user's choice) and whose ``.mpy`` the sync excludes / ignore rules
    (``is_excluded``) would not drop."""
    return [
        r
        for r in local
        if options.wants(r)
        and mpy_rel(r) not in local
        and not (is_excluded is not None and is_excluded(mpy_rel(r)))
    ]


def cache_name(data: bytes, tool_version: str, opt_level: int | None, name: str = "") -> str:
    """``<sha256 of the source>-<hash of tool version + source name>-O<n>.mpy``. The source
    name (the board path given to ``-s``) is inside the file, so it is part of the key."""
    sha = hashlib.sha256(data).hexdigest()
    tool = hashlib.sha256(f"{tool_version}\0{name}".encode()).hexdigest()[:10]
    return f"{sha}-{tool}-O{'x' if opt_level is None else opt_level}.mpy"


@dataclass(frozen=True, slots=True)
class MpyHeader:
    version: int
    sub_version: int
    arch_index: int


def parse_header(data: bytes) -> MpyHeader | None:
    """The first bytes of a ``.mpy`` (``M``, format version, feature flags: sub-version in
    bits 0-1, native architecture index in bits 2-7); ``None`` when it is not one."""
    if len(data) < 3 or data[0:1] != b"M":
        return None
    return MpyHeader(data[1], data[2] & 3, data[2] >> 2)


def check_header(
    data: bytes, board_version: int | None, board_sub: int | None = None
) -> str | None:
    """``None`` when ``data`` loads on a board of ``.mpy`` format ``board_version`` (and
    sub-version ``board_sub``), else a sentence naming both. The editor compiles plain
    bytecode (no ``-march``): a file with native code, or a sub-version newer than the
    board's, is refused."""
    head = parse_header(data)
    if head is None:
        return "mpy-cross did not produce a .mpy file"
    if board_version is None:
        return "the board does not tell which .mpy format it loads"
    if head.version != board_version:
        return (
            f"mpy-cross writes .mpy format {head.version} but the board loads format "
            f"{board_version}"
        )
    if board_sub is not None and head.sub_version > board_sub:
        return (
            f"mpy-cross writes .mpy format {head.version}.{head.sub_version} but the board "
            f"loads up to {board_version}.{board_sub}"
        )
    if head.arch_index != 0:
        return "mpy-cross wrote native code (the editor compiles plain bytecode only)"
    return None


_ERR_FILE = re.compile(r'File "(?P<file>[^"]*)", line (?P<line>\d+)')


def parse_error(stderr: str) -> tuple[int | None, str]:
    """``(line, message)`` from mpy-cross's output (``File "x.py", line 3`` then
    ``SyntaxError: invalid syntax``); ``line`` is 1-based or ``None``."""
    line: int | None = None
    message = ""
    for raw in stderr.splitlines():
        text = raw.strip()
        if not text:
            continue
        m = _ERR_FILE.search(text)
        if m and line is None:
            line = int(m.group("line"))
        elif not text.startswith("Traceback"):
            message = text
    return line, message or "mpy-cross failed"


def graft(
    local: Mapping[str, LocalFile], built: Mapping[str, Path]
) -> tuple[dict[str, LocalFile], dict[str, str]]:
    """Replace the sources in ``built`` (rel ``.py`` -> the compiled file) by ``.mpy`` entries
    of the same module. Returns the new listing (sorted) and ``superseded``: source rel ->
    ``.mpy`` rel, the files that become stale on the board."""
    out = dict(local)
    superseded: dict[str, str] = {}
    for rel, path in built.items():
        src = out.pop(rel, None)
        if src is None:
            continue
        target = mpy_rel(rel)
        out[target] = LocalFile(target, path, path.stat().st_size, source=rel)
        superseded[rel] = target
    return dict(sorted(out.items())), superseded
