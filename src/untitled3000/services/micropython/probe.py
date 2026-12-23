"""Ask a connected board for its facts (:class:`~untitled3000.core.mpy_probe.BoardFacts`)
in one raw-REPL round trip, and remember what does not change between runs.

The cache (``<data>/micropython/boards/<machine>-<version>-<hash>.json``) is keyed by
``machine`` + firmware version + ``_mpy`` + build string (``os.uname().version``) and
keeps only ``modules`` (and the key); the filesystem and memory figures change and are
always read from the board. A cache hit
leaves ``help('modules')`` out of the script (the slowest part of the answer). A corrupt,
foreign or mismatching file is ignored and rewritten.
"""

from __future__ import annotations

import hashlib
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
MAX_CACHE_FILE = 1 << 20  # bytes; a bigger cache file is not ours
ERROR_TAIL = 600  # characters of a board traceback kept in ProbeResult.error


def boards_dir() -> Path:
    """``<data>/micropython/boards``."""
    return default_paths().data_dir / "micropython" / "boards"


type CacheKey = tuple[str, tuple[int, ...], int | None, str]


def cache_key(facts: BoardFacts) -> CacheKey | None:
    """``(machine, version, mpy, build)`` (``build`` = ``os.uname().version``, which carries
    the build date and a preview tag); ``None`` when the board did not tell machine or
    version."""
    if not facts.machine or not facts.version:
        return None
    return facts.machine, facts.version, facts.mpy, facts.build or ""


def cache_path(key: CacheKey, root: Path | None = None) -> Path:
    """``<machine>-<version>-<hash of the whole key>.json`` (the slug is for humans only)."""
    machine, version, _mpy, _build = key
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", machine).strip("_")[:40] or "board"
    ver = ".".join(map(str, version))
    digest = hashlib.sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()[:12]
    return (root or boards_dir()) / f"{slug}-{ver}-{digest}.json"


def load_cache(key: CacheKey, root: Path | None = None) -> frozenset[str] | None:
    """The cached module names for ``key``, or ``None`` (missing, corrupt, oversized,
    foreign file or a different key inside)."""
    path = cache_path(key, root)
    try:
        with path.open("rb") as fh:
            raw = fh.read(MAX_CACHE_FILE + 1)
        if len(raw) > MAX_CACHE_FILE:
            return None
        data: Any = json.loads(raw.decode("utf-8"))
        machine, version, mpy, build = key
        if (
            not isinstance(data, dict)
            or data.get("kind") != CACHE_KIND
            or data.get("format") != CACHE_FORMAT
            or data.get("machine") != machine
            or data.get("version") != list(version)
            or data.get("mpy") != mpy
            or data.get("build") != build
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
    machine, version, mpy, build = key
    doc = {
        "kind": CACHE_KIND,
        "format": CACHE_FORMAT,
        "machine": machine,
        "version": list(version),
        "mpy": mpy,
        "build": build,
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
    be running a program: the session attached without interrupting it and has not entered
    the raw REPL yet) - pass ``interrupt=True`` to probe anyway. ``from_cache``:
    ``modules`` came from the cache. ``truncated``: the board kept printing (output cap) or
    ran past the total timeout and was stopped; ``modules`` is then ``None``. ``cancelled``:
    the operation was cancelled. ``timed_out``: the total timeout. ``error``: the tail of
    the traceback when the script died on the board (SyntaxError, MemoryError ...); the
    facts parsed before it are still in ``facts``."""

    facts: BoardFacts | None
    refused: str | None = None
    from_cache: bool = False
    truncated: bool = False
    cancelled: bool = False
    timed_out: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.facts is not None and self.error is None and not self.cancelled


def _session_key(session: DeviceSession) -> CacheKey | None:
    info = session.info
    if info is None or not info.machine:
        return None
    return info.machine, tuple(info.version), info.mpy, info.uname_version


async def _ask(session: DeviceSession, modules: bool) -> tuple[BoardFacts, ProbeResult]:
    result = await session.exec(
        probe_code(modules=modules),
        timeout=PROBE_TIMEOUT,
        max_output=MAX_ANSWER,
        total_timeout=PROBE_DEADLINE,
    )
    facts = parse_probe(result.stdout, modules_asked=modules)
    truncated = result.timed_out or (result.interrupted and len(result.stdout) >= MAX_ANSWER)
    cancelled = result.interrupted and not truncated
    error = None
    if result.stderr and not result.interrupted:
        error = result.stderr.decode("utf-8", "replace").strip()[-ERROR_TAIL:] or "error"
    return facts, ProbeResult(
        facts,
        truncated=truncated,
        cancelled=cancelled,
        timed_out=result.timed_out,
        error=error,
    )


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
    script; without it the listing is asked and the cache written afterwards. When the
    board answers with another identity than the session knew (re-flashed after connect)
    the cached modules are dropped and the listing is asked in a second round trip.

    Without ``interrupt`` the probe refuses (``ProbeResult.refused``) while an operation
    holds the board or while the session attached with ``interrupt_on_connect=False`` and
    has not entered the raw REPL yet (entering it stops a running program). With
    ``interrupt=True`` a running :meth:`DeviceSession.run` is stopped first. Connection
    errors are raised like for every session operation."""
    if not interrupt:
        if session.busy:
            return ProbeResult(None, refused="busy")
        if not session.interrupt_on_connect and not session.raw_entered:
            return ProbeResult(None, refused="program")
    elif session.busy:
        session.interrupt()

    cached: frozenset[str] | None = None
    key = _session_key(session)
    if modules and key is not None:
        cached = load_cache(key, cache_root)
    facts, res = await _ask(session, modules and cached is None)
    from_cache = False
    if modules and cached is not None and res.error is None and not res.cancelled:
        if cache_key(facts) == key:
            facts = replace(facts, modules=cached)
            from_cache = True
        else:  # another firmware than the session knew: the cache is not for this board
            facts, res = await _ask(session, True)
    if (
        modules
        and not from_cache
        and facts.modules is not None
        and res.error is None
        and not res.truncated
        and not res.cancelled
    ):
        store_cache(facts, cache_root)
    log.debug("probe %s: %s (cache %s)", session.port, facts.machine, from_cache)
    return replace(res, facts=facts, from_cache=from_cache)
