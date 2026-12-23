"""Ask a connected board for its facts (:class:`~untitled3000.core.mpy_probe.BoardFacts`)
in one raw-REPL round trip, and remember what does not change between runs.

The cache (``<data>/micropython/boards/<machine>-<version>-mpy<N>.json``) is keyed by
``machine`` + firmware version + ``_mpy`` and keeps only ``modules`` and ``mpy``; the
filesystem and memory figures change and are always read from the board. A cache hit
leaves ``help('modules')`` out of the script (the slowest part of the answer). A corrupt,
foreign or mismatching file is ignored and rewritten.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from untitled3000.core.jsonstore import atomic_write_json
from untitled3000.core.mpy_probe import BoardFacts, parse_probe, probe_code
from untitled3000.core.paths import default_paths
from untitled3000.services.micropython.session import DeviceSession

log = logging.getLogger(__name__)

CACHE_FORMAT = 1
CACHE_KIND = "u3k-mpy-board-facts"
MAX_ANSWER = 256 * 1024  # bytes of stdout read; a board that prints more is stopped
PROBE_TIMEOUT = 20.0  # s without a byte (help('modules') on a slow link)
PROBE_DEADLINE = 60.0  # s, absolute


def boards_dir() -> Path:
    """``<data>/micropython/boards``."""
    return default_paths().data_dir / "micropython" / "boards"


type CacheKey = tuple[str, tuple[int, ...], int | None]


def cache_key(facts: BoardFacts) -> CacheKey | None:
    """``(machine, version, mpy)``; ``None`` when the board did not tell machine or version."""
    if not facts.machine or not facts.version:
        return None
    return facts.machine, facts.version, facts.mpy


def cache_path(key: CacheKey, root: Path | None = None) -> Path:
    machine, version, mpy = key
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", machine).strip("_")[:60] or "board"
    ver = ".".join(map(str, version))
    mpy_part = "none" if mpy is None else str(mpy)
    return (root or boards_dir()) / f"{slug}-{ver}-mpy{mpy_part}.json"


def load_cache(key: CacheKey, root: Path | None = None) -> frozenset[str] | None:
    """The cached module names for ``key``, or ``None`` (missing, corrupt, foreign file or a
    different key inside — a file renamed or truncated by hand)."""
    path = cache_path(key, root)
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
        machine, version, mpy = key
        if (
            not isinstance(data, dict)
            or data.get("kind") != CACHE_KIND
            or data.get("format") != CACHE_FORMAT
            or data.get("machine") != machine
            or data.get("version") != list(version)
            or data.get("mpy") != mpy
        ):
            return None
        modules = data.get("modules")
        if not isinstance(modules, list) or not modules:
            return None
        if not all(isinstance(m, str) for m in modules):
            return None
        return frozenset(modules)
    except OSError, ValueError, RecursionError:
        return None


def store_cache(facts: BoardFacts, root: Path | None = None) -> bool:
    """Write the cache for ``facts`` (needs machine, version and modules). Best effort:
    ``False`` when nothing was written (no key, no modules, disk error)."""
    key = cache_key(facts)
    if key is None or not facts.modules:
        return False
    machine, version, mpy = key
    doc = {
        "kind": CACHE_KIND,
        "format": CACHE_FORMAT,
        "machine": machine,
        "version": list(version),
        "mpy": mpy,
        "modules": sorted(facts.modules),
    }
    try:
        atomic_write_json(cache_path(key, root), doc)
    except OSError:
        log.debug("could not write the board cache", exc_info=True)
        return False
    return True


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Outcome of :func:`probe`. ``facts`` is ``None`` only when ``refused`` is set.

    ``refused``: ``"busy"`` (an operation holds the board) or ``"program"`` (the board may
    be running a program: the session attached without interrupting it) — pass
    ``interrupt=True`` to probe anyway. ``from_cache``: ``modules`` came from the cache.
    ``truncated``: the board kept printing and was stopped; ``modules`` is then ``None``."""

    facts: BoardFacts | None
    refused: str | None = None
    from_cache: bool = False
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.facts is not None


def _session_key(session: DeviceSession) -> CacheKey | None:
    info = session.info
    if info is None:
        return None
    return info.machine, tuple(info.version), info.mpy


async def probe(
    session: DeviceSession,
    *,
    modules: bool = True,
    interrupt: bool = False,
    cache_root: Path | None = None,
) -> ProbeResult:
    """Read the facts of the board behind ``session``.

    One exec on the board's raw REPL. ``modules=False`` skips ``help('modules')``
    (``facts.modules`` is then ``None`` unless the cache has it). The session's machine /
    firmware (known after connect) is the cache key: a hit leaves the listing out of the
    script; without it the listing is asked and the cache written afterwards.

    Without ``interrupt`` the probe refuses (``ProbeResult.refused``) while an operation
    holds the board or when the board may be running a program (attached with
    ``interrupt_on_connect=False`` and not probed yet): entering the raw REPL stops a
    running program. With ``interrupt=True`` a running :meth:`DeviceSession.run` is
    stopped first. Connection errors are raised like for every session operation."""
    if not interrupt:
        if session.busy:
            return ProbeResult(None, refused="busy")
        if session.info is None and not session.interrupt_on_connect:
            return ProbeResult(None, refused="program")
    elif session.busy:
        session.interrupt()

    cached: frozenset[str] | None = None
    key = _session_key(session)
    if modules and key is not None:
        cached = load_cache(key, cache_root)
    ask_modules = modules and cached is None

    result = await session.exec(
        probe_code(modules=ask_modules),
        timeout=PROBE_TIMEOUT,
        max_output=MAX_ANSWER,
        total_timeout=PROBE_DEADLINE,
    )
    facts = parse_probe(result.stdout, modules_asked=ask_modules)
    truncated = result.interrupted
    from_cache = False
    # trust the cache only when the board answered with the same identity
    if modules and cached is not None and key is not None and cache_key(facts) in (None, key):
        facts = replace(facts, modules=cached)
        from_cache = True
    if ask_modules and facts.modules is not None and not truncated:
        store_cache(facts, cache_root)
    log.debug("probe %s: %s (cache %s)", session.port, facts.machine, from_cache)
    return ProbeResult(facts, from_cache=from_cache, truncated=truncated)
