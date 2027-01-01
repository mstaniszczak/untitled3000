"""Board operations as small MicroPython scripts executed in the raw REPL (blocking; the
session runs them on its device thread).

Scripts avoid f-strings and walrus (minimal builds), use ``_u3k_`` names (the raw REPL
shares globals with the user's REPL session) and print one ``repr(...)`` per line, parsed
with ``ast.literal_eval``. ``os`` falls back to ``uos`` (firmware before 1.20).
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Sequence

from untitled3000.core import mpy_paths
from untitled3000.core.mpy_probe import BoardFacts, parse_probe, probe_code
from untitled3000.services.micropython.errors import (
    OperationCancelled,
    RemoteError,
    RemoteOSError,
)
from untitled3000.services.micropython.models import DeviceInfo, RemoteEntry
from untitled3000.services.micropython.rawrepl import RawRepl, literal_lines

READ_CHUNK = 512  # bytes per line when downloading
WRITE_CHUNK = 512  # bytes per exec when uploading (mpremote: 256)
HASH_BATCH = 32  # files hashed per exec

type Progress = Callable[[int, int], None]  # (done bytes, total bytes)

_OS = "try:\n import os as _u3k_os\nexcept ImportError:\n import uos as _u3k_os\n"
PART_SUFFIX = ".u3k-part"  # an upload in progress (renamed over the target when complete)

PROBE = (
    "import sys as _u3k_sys\n"
    + _OS
    + """try:
 _u3k_u=_u3k_os.uname()
 _u3k_u=(_u3k_u.sysname,_u3k_u.nodename,_u3k_u.release,_u3k_u.version,_u3k_u.machine)
except Exception:
 _u3k_u=None
try:
 import hashlib as _u3k_hl
 _u3k_hl.sha256
 _u3k_h=1
except Exception:
 try:
  import uhashlib as _u3k_hl
  _u3k_hl.sha256
  _u3k_h=1
 except Exception:
  _u3k_h=0
try:
 import machine as _u3k_m
 _u3k_id=''.join('%02x'%_u3k_b for _u3k_b in _u3k_m.unique_id())
except Exception:
 _u3k_id=''
_u3k_i=_u3k_sys.implementation
print(repr((_u3k_i.name,tuple(_u3k_i.version),getattr(_u3k_i,'_machine',''),_u3k_sys.platform,_u3k_sys.version,_u3k_u,_u3k_h,getattr(_u3k_i,'_mpy',None),_u3k_id)))
"""
)


def board_facts(repl: RawRepl) -> BoardFacts | None:
    """The device probe without the module listing (file system size, memory ...) on the
    worker thread of the session; ``None`` when the board could not run it."""
    try:
        out = repl.exec(probe_code(modules=False), context="probe")
    except RemoteError:
        return None
    return parse_probe(out, modules_asked=False)


def probe(repl: RawRepl) -> DeviceInfo:
    """``sys.implementation``, ``os.uname()``, whether ``hashlib.sha256`` exists and
    ``machine.unique_id()`` (hex; "" without one)."""
    out = repl.exec(PROBE, context="probe")
    name, version, machine, platform, sys_version, uname, has_hash, mpy, *rest = ast.literal_eval(
        out.decode("utf-8", "replace").strip()
    )
    uid = rest[0] if rest and isinstance(rest[0], str) else ""
    v = tuple(int(x) for x in list(version)[:3] if isinstance(x, int))
    v3 = (*v, 0, 0, 0)[:3]
    un = tuple(uname) if uname else ("", "", "", "", "")
    return DeviceInfo(
        implementation=str(name),
        version=(v3[0], v3[1], v3[2]),
        machine=str(machine or un[4] or ""),
        platform=str(platform),
        sys_version=str(sys_version),
        sysname=str(un[0]),
        nodename=str(un[1]),
        release=str(un[2]),
        uname_version=str(un[3]),
        has_hashlib=bool(has_hash),
        mpy=mpy if isinstance(mpy, int) else None,
        unique_id=uid,
    )


def _prefix(path: str) -> str:
    return mpy_paths.normpath(path).rstrip("/") + "/"


def listdir(repl: RawRepl, path: str = "/") -> list[RemoteEntry]:
    p = mpy_paths.normpath(path)
    code = (
        _OS
        + f"for _u3k_f in _u3k_os.ilistdir({p!r}):\n"
        + " _u3k_d=_u3k_f[1]&0x4000\n"
        + " print(repr((_u3k_f[0],1 if _u3k_d else 0,_u3k_f[3] if len(_u3k_f)>3 else "
        + f"(0 if _u3k_d else _u3k_os.stat({_prefix(p)!r}+_u3k_f[0])[6]))))\n"
    )
    out = repl.exec(code, context=f"ls {p}")
    entries = [
        RemoteEntry(_prefix(p) + str(name), bool(is_dir), int(size) if not is_dir else 0)
        for name, is_dir, size in literal_lines(out)
    ]
    entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
    return entries


def walk(repl: RawRepl, root: str = "/", *, skip: str | None = None) -> list[RemoteEntry]:
    """Every file and directory below ``root`` (not ``root`` itself), one exec. ``skip``: a
    board path that is neither listed nor entered (the mount point of a mounted folder)."""
    r = mpy_paths.normpath(root)
    code = (
        _OS
        + f"_u3k_st=[{r!r}]\n_u3k_skip={skip!r}\n"
        + """while _u3k_st:
 _u3k_d=_u3k_st.pop()
 _u3k_p=_u3k_d.rstrip('/')+'/'
 for _u3k_f in _u3k_os.ilistdir(_u3k_d):
  _u3k_n=_u3k_p+_u3k_f[0]
  if _u3k_n==_u3k_skip:
   continue
  if _u3k_f[1]&0x4000:
   _u3k_st.append(_u3k_n)
   print(repr((_u3k_n,1,0)))
  else:
   print(repr((_u3k_n,0,_u3k_f[3] if len(_u3k_f)>3 else _u3k_os.stat(_u3k_n)[6])))
"""
    )
    out = repl.exec(code, context=f"walk {r}", timeout=30.0)
    return sorted(
        (RemoteEntry(str(p), bool(d), int(s)) for p, d, s in literal_lines(out)),
        key=lambda e: e.path,
    )


def stat(repl: RawRepl, path: str) -> RemoteEntry | None:
    p = mpy_paths.normpath(path)
    try:
        out = repl.exec(_OS + f"print(repr(tuple(_u3k_os.stat({p!r}))))", context=f"stat {p}")
    except RemoteOSError as e:
        if e.not_found:
            return None
        raise
    st = ast.literal_eval(out.decode().strip())
    is_dir = bool(st[0] & 0x4000)
    mtime = int(st[8]) if len(st) > 8 else None
    return RemoteEntry(p, is_dir, 0 if is_dir else int(st[6]), mtime)


def hash_files(
    repl: RawRepl, paths: Sequence[str], *, cancel_check: Callable[[], None] | None = None
) -> dict[str, bytes | None]:
    """SHA-256 of board files (None for files that could not be read). Requires
    ``hashlib`` on the board."""
    result: dict[str, bytes | None] = {}
    for i in range(0, len(paths), HASH_BATCH):
        if cancel_check is not None:
            cancel_check()
        batch = [mpy_paths.normpath(p) for p in paths[i : i + HASH_BATCH]]
        code = f"""try:
 import hashlib as _u3k_hl
except ImportError:
 import uhashlib as _u3k_hl
_u3k_b=bytearray({READ_CHUNK})
_u3k_m=memoryview(_u3k_b)
for _u3k_p in {batch!r}:
 try:
  _u3k_h=_u3k_hl.sha256()
  with open(_u3k_p,'rb') as _u3k_fh:
   while True:
    _u3k_n=_u3k_fh.readinto(_u3k_b)
    if not _u3k_n:
     break
    _u3k_h.update(_u3k_m[:_u3k_n])
  print(repr((_u3k_p,_u3k_h.digest())))
 except OSError:
  print(repr((_u3k_p,None)))
"""
        out = repl.exec(code, context="hash", timeout=30.0)
        for p, digest in literal_lines(out):
            result[str(p)] = bytes(digest) if digest is not None else None
    return result


def read_file(repl: RawRepl, path: str, *, progress: Progress | None = None) -> bytes:
    """Download a file (one exec, streamed: ``repr`` of each chunk per line)."""
    p = mpy_paths.normpath(path)
    total = 0
    if progress is not None:
        st = stat(repl, p)
        total = st.size if st is not None else 0
    data = bytearray()
    pending = bytearray()

    def consume(chunk: bytes) -> None:
        pending.extend(chunk)
        while True:
            nl = pending.find(b"\n")
            if nl < 0:
                return
            line = bytes(pending[:nl]).strip()
            del pending[: nl + 1]
            if line:
                data.extend(ast.literal_eval(line.decode("utf-8")))
                if progress is not None:
                    progress(len(data), max(total, len(data)))

    code = f"""with open({p!r},'rb') as _u3k_fh:
 while True:
  _u3k_c=_u3k_fh.read({READ_CHUNK})
  if not _u3k_c:
   break
  print(repr(_u3k_c))
"""
    repl.exec(code, context=f"read {p}", on_stdout=consume, timeout=30.0)
    consume(b"\n")
    return bytes(data)


def write_file(
    repl: RawRepl,
    path: str,
    data: bytes,
    *,
    progress: Progress | None = None,
    cancel_check: Callable[[], None] | None = None,
) -> None:
    """Upload ``data`` to ``path`` (overwrites). The data goes to ``<path>`` +
    :data:`PART_SUFFIX` first and replaces ``path`` only when complete: a cancelled or
    broken upload leaves the old file as it was (the partial copy is removed)."""
    p = mpy_paths.normpath(path)
    part = p + PART_SUFFIX
    total = len(data)
    repl.exec(f"_u3k_fh=open({part!r},'wb')\n_u3k_w=_u3k_fh.write", context=f"write {p}")
    try:
        done = 0
        if progress is not None:
            progress(0, total)
        while done < total:
            if cancel_check is not None:
                cancel_check()
            chunk = data[done : done + WRITE_CHUNK]
            repl.exec(f"_u3k_w({chunk!r})", context=f"write {p}")
            done += len(chunk)
            if progress is not None:
                progress(done, total)
    except Exception:
        _close_quietly(repl, part)
        raise
    # FAT's rename does not replace an existing file; littlefs' does
    repl.exec(
        f"_u3k_fh.close()\ndel _u3k_fh,_u3k_w\n{_OS}"
        f"try:\n _u3k_os.rename({part!r},{p!r})\nexcept OSError:\n"
        f" _u3k_os.remove({p!r})\n _u3k_os.rename({part!r},{p!r})",
        context=f"write {p}",
    )


def _close_quietly(repl: RawRepl, part: str) -> None:
    """After a failed / cancelled upload: interrupt, re-enter the raw REPL, close and remove
    the partial copy (the target file is untouched)."""
    saved, repl.cancel = repl.cancel, None
    try:
        repl.enter()
        repl.exec(
            f"try:\n _u3k_fh.close()\nexcept Exception:\n pass\n{_OS}"
            f"try:\n _u3k_os.remove({part!r})\nexcept OSError:\n pass"
        )
    except Exception:
        pass
    finally:
        repl.cancel = saved


def mkdir(repl: RawRepl, path: str, *, parents: bool = False) -> None:
    p = mpy_paths.normpath(path)
    if not parents:
        repl.exec(_OS + f"_u3k_os.mkdir({p!r})", context=f"mkdir {p}")
        return
    chain: list[str] = []
    cur = p
    while cur != "/":
        chain.append(cur)
        cur = mpy_paths.parent(cur)
    chain.reverse()
    code = (
        _OS
        + f"for _u3k_d in {chain!r}:\n"
        + " try:\n  _u3k_os.mkdir(_u3k_d)\n except OSError as _u3k_e:\n"
        + "  if _u3k_e.args[0]!=17:\n   raise\n"
        + f"if not _u3k_os.stat({p!r})[0]&0x4000:\n raise OSError(17)\n"
    )
    repl.exec(code, context=f"mkdir {p}")


def remove(repl: RawRepl, path: str, *, recursive: bool = False, skip: str | None = None) -> None:
    """Delete a file or (empty, or with ``recursive``) directory. ``skip``: a board path a
    recursive delete never enters (the mount point of a mounted folder)."""
    p = mpy_paths.normpath(path)
    if p == "/":
        raise RemoteError("OSError: refusing to delete the root directory", context="rm /")
    if recursive:
        code = (
            _OS
            + f"_u3k_skip={skip!r}\n"
            + """def _u3k_rm(p):
 if p==_u3k_skip:
  return
 if _u3k_os.stat(p)[0]&0x4000:
  for _u3k_f in list(_u3k_os.ilistdir(p)):
   _u3k_rm(p.rstrip('/')+'/'+_u3k_f[0])
  _u3k_os.rmdir(p)
 else:
  _u3k_os.remove(p)
"""
            + f"try:\n _u3k_rm({p!r})\nfinally:\n del _u3k_rm\n"
        )
    else:
        code = (
            _OS
            + f"if _u3k_os.stat({p!r})[0]&0x4000:\n _u3k_os.rmdir({p!r})\n"
            + f"else:\n _u3k_os.remove({p!r})\n"
        )
    repl.exec(code, context=f"rm {p}", timeout=30.0)


def rename(repl: RawRepl, src: str, dst: str) -> None:
    a, b = mpy_paths.normpath(src), mpy_paths.normpath(dst)
    repl.exec(_OS + f"_u3k_os.rename({a!r},{b!r})", context=f"rename {a}")


HARD_RESET = (
    "import machine as _u3k_m\nimport time as _u3k_t\n_u3k_t.sleep_ms(100)\n_u3k_m.reset()\n"
)


def check_cancel(repl: RawRepl) -> Callable[[], None]:
    def check() -> None:
        c = repl.cancel
        if c is not None and c.is_set():
            raise OperationCancelled("cancelled")

    return check
