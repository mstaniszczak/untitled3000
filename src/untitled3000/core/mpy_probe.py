"""What a MicroPython board tells about itself in one raw-REPL round trip (pure, wx-free).

:func:`probe_code` is the script sent to the board; :func:`parse_probe` turns the answer
into :class:`BoardFacts`. The script is short and works on every port (ESP8266 and old
firmware included): every fact is read in its own ``try``, so a board that cannot answer
one simply leaves it out, and the parser maps a missing or garbled fact to ``None``.

Wire format (``stdout``): one ``repr((key, value))`` line per fact, then optionally
``#modules`` + the raw output of ``help('modules')`` + ``#end``. The parser ignores every
line it does not understand (a program that prints something else meanwhile).
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

#: Native architecture names by index (``sys.implementation._mpy`` bits 10..15; index 0 = a
#: build without a native emitter). Same enum as ``mpy-cross -march``.
ARCH_NAMES: tuple[str, ...] = (
    "none",
    "x86",
    "x64",
    "armv6",
    "armv6m",
    "armv7m",
    "armv7em",
    "armv7emsp",
    "armv7emdp",
    "xtensa",
    "xtensawin",
    "rv32imc",
    "rv64imc",
)

MODULES_MARK = "#modules"
END_MARK = "#end"  # printed only when help('modules') completed
FAIL_MARK = "#fail"  # help('modules') raised: the listing is partial

_BASE = """import sys as _u3k_s
try:
 import os as _u3k_o
except ImportError:
 import uos as _u3k_o
def _u3k_p(k,f):
 try:
  print(repr((k,f())))
 except Exception:
  pass
def _u3k_g():
 import gc
 gc.collect()
 return (gc.mem_free(),gc.mem_alloc())
_u3k_p('version',lambda:tuple(_u3k_s.implementation.version))
_u3k_p('release',lambda:_u3k_o.uname().release)
_u3k_p('build',lambda:_u3k_o.uname().version)
_u3k_p('machine',lambda:getattr(_u3k_s.implementation,'_machine',None) or _u3k_o.uname().machine)
_u3k_p('platform',lambda:_u3k_s.platform)
_u3k_p('mpy',lambda:_u3k_s.implementation._mpy)
_u3k_p('fs',lambda:(lambda v:(lambda b:(b*v[2],b*v[3],b))(v[1] or v[0]))(_u3k_o.statvfs('/')))
_u3k_p('freq',lambda:__import__('machine').freq())
_u3k_p('mem',_u3k_g)
"""

_MODULES = """print('#modules')
try:
 help('modules')
 print('#end')
except Exception:
 print('#fail')
"""

_CLEANUP = "del _u3k_s,_u3k_o,_u3k_p,_u3k_g\n"


def probe_code(*, modules: bool = True) -> str:
    """The script to execute in the raw REPL. ``modules=False`` leaves out the (slowest and
    longest) ``help('modules')`` listing."""
    return _BASE + (_MODULES if modules else "") + _CLEANUP


@dataclass(frozen=True, slots=True)
class BoardFacts:
    """Facts about a board; ``None`` = the board could not answer (or was not asked)."""

    version: tuple[int, ...] | None = None  # sys.implementation.version[:3]: (1, 24, 0)
    release: str | None = None  # os.uname().release: "1.24.0"
    build: str | None = None  # os.uname().version: "v1.24.0 on 2024-10-25 (GNU 13.2.1)"
    machine: str | None = None  # "Raspberry Pi Pico with RP2040"
    platform: str | None = None  # sys.platform: "rp2", "esp32", "esp8266"
    mpy: int | None = None  # raw sys.implementation._mpy
    mpy_version: int | None = None  # bits 0-7: .mpy format version (6)
    mpy_sub: int | None = None  # bits 8-9: sub-version
    arch_index: int | None = None  # bits 10-15: native architecture index
    arch: str | None = None  # name from ARCH_NAMES; None = no native emitter (index 0)
    arch_flags: int | None = None  # bits 16+: architecture flags (``-march-flags``)
    modules: frozenset[str] | None = None  # None = not asked, unanswered or truncated
    fs_total: int | None = None  # bytes, os.statvfs('/')
    fs_free: int | None = None
    fs_block: int | None = None  # bytes, fragment size of the file system (allocation unit)
    mem_free: int | None = None  # bytes, after gc.collect()
    mem_alloc: int | None = None
    freq: int | None = None  # machine.freq() in Hz

    @property
    def version_str(self) -> str | None:
        if self.version is not None:
            return ".".join(str(v) for v in self.version)
        return self.release


def decode_mpy(
    mpy: int | None,
) -> tuple[int | None, int | None, int | None, str | None, int | None]:
    """``_mpy`` -> ``(mpy_version, mpy_sub, arch_index, arch, arch_flags)``; all ``None``
    for ``None``. An index beyond :data:`ARCH_NAMES` is named ``"unknown<N>"``."""
    if mpy is None:
        return None, None, None, None, None
    index = (mpy >> 10) & 0x3F
    if index == 0:
        arch = None
    elif index < len(ARCH_NAMES):
        arch = ARCH_NAMES[index]
    else:
        arch = f"unknown{index}"
    return mpy & 0xFF, (mpy >> 8) & 0x3, index, arch, mpy >> 16


def parse_modules(listing: str) -> frozenset[str]:
    """Module names from the output of ``help('modules')``.

    The listing is columns of names (frozen packages as ``asyncio/__init__``,
    ``asyncio/core``) and a footer ``Plus any modules on the filesystem``. ``pkg/__init__``
    is the package ``pkg``; ``pkg/sub`` gives ``pkg`` and ``pkg.sub``."""
    names: set[str] = set()
    for line in listing.splitlines():
        line = line.strip()
        if not line or line.startswith("Plus any modules"):
            continue
        for word in line.split():
            parts = [p for p in word.replace("\\", "/").split("/") if p]
            if not parts or not all(p.replace("_", "a").isalnum() for p in parts):
                continue
            if parts[-1] == "__init__":
                parts.pop()
            if parts:
                names.add(".".join(parts))
                names.add(parts[0])
    return frozenset(names)


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def parse_probe(output: bytes | str, *, modules_asked: bool = True) -> BoardFacts:
    """Parse the answer of :func:`probe_code`. Never raises: what cannot be read is ``None``.
    ``modules`` stays ``None`` when the listing is missing, empty or not closed by the end
    marker (a truncated listing would report modules as absent that are present)."""
    text = output.decode("utf-8", "replace") if isinstance(output, bytes) else output
    values: dict[str, object] = {}
    listing: list[str] = []
    state = 0  # 0 facts, 1 listing, 2 done
    closed = False
    for raw in text.splitlines():
        line = raw.strip()
        if state == 0:
            if line == MODULES_MARK:
                state = 1
                continue
            if not line.startswith("("):
                continue
            try:
                item = ast.literal_eval(line)
            except ValueError, SyntaxError, MemoryError, RecursionError:
                continue
            if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str):
                values.setdefault(item[0], item[1])
        elif state == 1:
            if line == END_MARK:
                closed = True
                state = 2
            elif line == FAIL_MARK:
                state = 2
            else:
                listing.append(raw)

    version = values.get("version")
    ver: tuple[int, ...] | None = None
    if isinstance(version, tuple):
        nums: list[int] = []
        for x in version[:3]:
            if _int(x) is None:
                break
            nums.append(x)  # pyright: ignore[reportArgumentType]
        ver = tuple(nums) or None

    mpy = _int(values.get("mpy"))
    mpy_version, mpy_sub, arch_index, arch, arch_flags = decode_mpy(mpy)

    fs_total = fs_free = fs_block = None
    fs = values.get("fs")
    if isinstance(fs, tuple) and len(fs) in (2, 3):
        fs_total, fs_free = _int(fs[0]), _int(fs[1])
        if len(fs) == 3:
            fs_block = _int(fs[2])
    mem_free = mem_alloc = None
    mem = values.get("mem")
    if isinstance(mem, tuple) and len(mem) == 2:
        mem_free, mem_alloc = _int(mem[0]), _int(mem[1])
    freq = values.get("freq")
    if isinstance(freq, tuple | list) and freq:
        freq = freq[0]

    modules: frozenset[str] | None = None
    if modules_asked and closed:
        found = parse_modules("\n".join(listing))
        modules = found or None

    return BoardFacts(
        version=ver,
        release=_str(values.get("release")),
        build=_str(values.get("build")),
        machine=_str(values.get("machine")),
        platform=_str(values.get("platform")),
        mpy=mpy,
        mpy_version=mpy_version,
        mpy_sub=mpy_sub,
        arch_index=arch_index,
        arch=arch,
        arch_flags=arch_flags,
        modules=modules,
        fs_total=fs_total,
        fs_free=fs_free,
        fs_block=fs_block,
        mem_free=mem_free,
        mem_alloc=mem_alloc,
        freq=_int(freq),
    )
