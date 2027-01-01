"""Mount a local folder on the board (like ``mpremote mount``): the host side.

The board side is mpremote's own **hook** (a small VFS class injected over the raw REPL,
mounted at :data:`MOUNT_POINT`); it is read from the installed mpremote at runtime
(``mpremote.transport_serial``, MIT) and never copied into this tree, so a protocol change
upstream fails ``tests/services/micropython/test_mpy_mount.py`` instead of drifting. What is
ours is this server. It answers the hook's requests from a local folder.

Protocol (mpremote 1.29, ``PyboardCommand``): the board writes ``0x18`` + a command byte into
its stdout (mixed with the program's own output), the host answers ``0x18``, then the board
sends the parameters and reads the reply. All numbers are little endian: ``s8`` / ``s32`` /
``u32``; a string or bytes = ``s32`` length + data. The server is plugged into the session's
reader (:meth:`RawRepl.fill`): :meth:`MountServer.filter` removes the requests from the
stream, answers them on the spot (blocking, on the device thread: the board waits for each
answer) and returns what is left, the program's output.

Safety: the board can reach only the mounted folder. A path with ``..`` or one that resolves
(symlinks, junctions) outside the folder is refused with ``EPERM`` (logged once per path
through ``notify``); the mount is read-only unless ``writable`` (then the board may create,
change, rename and delete files inside the folder only); file and path sizes are capped.
"""

from __future__ import annotations

import contextlib
import errno as _errno
import logging
import os
import stat as statlib
import struct
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from untitled3000.core.ignore import IGNORE_FILES

log = logging.getLogger(__name__)

SYNC = 0x18  # the byte that starts a request and acknowledges it
MAX_FILE_BYTES = 16 * 1024 * 1024  # a larger file is not opened for reading / not grown by writes
MAX_PATH_CHARS = 1024
MAX_OPEN_FILES = 32
MAX_NAME_BYTES = 4096  # a string parameter longer than this is a broken stream
READ_TIMEOUT = 2.0  # s without a byte from the board in the middle of a request
REPLY_CHUNK = 4096
MAX_WRITE_TOTAL = 64 * 1024 * 1024  # bytes the board may write per mount (writable mode)
MAX_NOTES = 20  # distinct refusals reported per server

#: Names the board never sees or changes, at any depth (case-insensitive, trailing dots and
#: spaces ignored): version control, editor and project settings, local secrets.
DENY_NAMES = frozenset(
    {".git", ".hg", ".svn", ".githooks", ".untitled", ".vscode", ".idea", ".env"}
)
_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in [*range(10), "¹", "²", "³"]}
    | {f"LPT{i}" for i in [*range(10), "¹", "²", "³"]}
)
#: Files that steer what the sync (and so the mount) hides: the board may read them, never
#: change them (a board that could write ``!*`` into ``.gitignore`` would unhide everything
#: at the next mount).
_IGNORE_NAMES = frozenset(n.casefold() for n in IGNORE_FILES)
_WINDOWS = sys.platform == "win32"  # (tests switch it to check the names anywhere)


def reserved_name(component: str) -> bool:
    """A Windows device name (``CON``, ``nul.txt``, ``COM3``, ``AUX.``) or a name with ``:``
    (a drive or an alternate data stream): never a file of the mounted folder."""
    if ":" in component:
        return True
    return component.split(".", 1)[0].rstrip(" ").upper() in _RESERVED


def complete_prefix(data: bytes) -> int:
    """How many leading bytes of ``data`` end on a UTF-8 character boundary (an incomplete
    sequence at the end is left out; invalid bytes are not waited for)."""
    n = len(data)
    for back in range(1, min(4, n) + 1):
        b = data[n - back]
        if b < 0x80:
            return n
        if b >= 0xC0:  # a lead byte: how long is its sequence
            if b >= 0xF8:
                return n  # not UTF-8
            need = 2 if b < 0xE0 else 3 if b < 0xF0 else 4
            return n if back >= need else n - back
    return n


# The board's errno values (MicroPython uses the Linux numbers; the host's differ on Windows).
_BOARD_ERRNO = {
    "EPERM": 1,
    "ENOENT": 2,
    "EIO": 5,
    "EACCES": 13,
    "EEXIST": 17,
    "ENOTDIR": 20,
    "EISDIR": 21,
    "EINVAL": 22,
    "EMFILE": 24,
    "EFBIG": 27,
    "ENOSPC": 28,
    "EROFS": 30,
    "ENAMETOOLONG": 36,
    "ENOTEMPTY": 39,
}
EPERM, EIO, EINVAL, EMFILE, EFBIG, EROFS, ENAMETOOLONG = (
    _BOARD_ERRNO[n] for n in ("EPERM", "EIO", "EINVAL", "EMFILE", "EFBIG", "EROFS", "ENAMETOOLONG")
)
ENOENT = _BOARD_ERRNO["ENOENT"]
EISDIR = _BOARD_ERRNO["EISDIR"]
_HOST_TO_BOARD = {
    getattr(_errno, name): num for name, num in _BOARD_ERRNO.items() if hasattr(_errno, name)
}


def board_errno(e: OSError) -> int:
    """The number the board's ``OSError`` gets for the host error ``e``."""
    if isinstance(e, FileNotFoundError):
        return ENOENT
    if isinstance(e, PermissionError):
        return _BOARD_ERRNO["EACCES"]
    if isinstance(e, FileExistsError):
        return _BOARD_ERRNO["EEXIST"]
    return _HOST_TO_BOARD.get(e.errno or 0, EIO)


# ---------------------------------------------------------------------------- mpremote's hook


@dataclass(frozen=True, slots=True)
class HookProtocol:
    """What the server relies on in mpremote (read at runtime)."""

    code: str  # the source executed on the board
    commands: dict[str, int]  # "CMD_OPEN" -> 4, ...
    mount_point: str  # where the hook mounts the VFS ("/remote")


def hook_protocol() -> HookProtocol:
    """mpremote's hook code, command numbers and mount point from the installed package."""
    from mpremote import transport_serial as ts

    return HookProtocol(
        ts.fs_hook_code,
        dict(ts.fs_hook_cmds),
        ts.SerialTransport.fs_hook_mount,
    )


def mount_point() -> str:
    return hook_protocol().mount_point


class _Abort(Exception):
    """The board stopped answering in the middle of a request (or the server was stopped)."""


@dataclass(slots=True)
class _Open:
    f: Any
    text: bool = False  # opened without "b": replies end on a character boundary


class MountServer:
    """Serves ``root`` to the board. Not thread-safe: used by the one device thread.

    ``pull(timeout)``: bytes from the board (``Link.read_some``); ``send(data)``: bytes to it.
    ``notify(text)``: a line for the user (first refusal of a path outside the folder, a
    file beyond the size cap, a request the server does not know). ``stopped()``: true when
    the session is closing (a request in the middle is abandoned).
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        writable: bool = False,
        pull: Callable[[float], bytes],
        send: Callable[[bytes], Any],
        notify: Callable[[str], None] | None = None,
        stopped: Callable[[], bool] | None = None,
        max_file_bytes: int = MAX_FILE_BYTES,
        max_write_bytes: int = MAX_WRITE_TOTAL,
        read_timeout: float = READ_TIMEOUT,
        secrets: Iterable[str] = (),
        excluded: Callable[[str, bool], bool] | None = None,
    ) -> None:
        self.root = Path(root)
        self.writable = writable
        self._pull = pull
        self._send = send
        self._notify = notify
        self._stopped = stopped
        self.max_file_bytes = max_file_bytes
        self.max_write_bytes = max_write_bytes
        self.bytes_written = 0
        # root-relative files that are never served (the board secrets file); ``excluded``:
        # the sync's ignore rules, ``(relative path, is_dir) -> bool``
        self._secrets = {x.strip("/").casefold() for x in secrets}
        self._excluded = excluded
        self.read_timeout = read_timeout
        self._real_root = Path(os.path.realpath(self.root))
        self._in = bytearray()  # bytes of the board not consumed yet
        self._files: list[_Open | None] = []
        self._listing: tuple[Path, list[str]] | None = None
        self._said: set[str] = set()
        # True while the host interrupts the board (Ctrl+C): a board that sits in a loop of
        # requests never sees the interrupt (it is off during a request), so new requests are
        # answered with an error until the program has stopped
        self.interrupting = False
        self.requests = 0  # answered requests (tests, diagnostics)
        self.bytes_served = 0
        self.denied: list[str] = []  # refused paths (first MAX_NOTES)
        cmds = hook_protocol().commands
        self._table: dict[int, Callable[[], None]] = {
            cmds["CMD_STAT"]: self._do_stat,
            cmds["CMD_ILISTDIR_START"]: self._do_ilistdir_start,
            cmds["CMD_ILISTDIR_NEXT"]: self._do_ilistdir_next,
            cmds["CMD_OPEN"]: self._do_open,
            cmds["CMD_CLOSE"]: self._do_close,
            cmds["CMD_READ"]: self._do_read,
            cmds["CMD_READLINE"]: self._do_readline,
            cmds["CMD_WRITE"]: self._do_write,
            cmds["CMD_SEEK"]: self._do_seek,
            cmds["CMD_REMOVE"]: self._do_remove,
            cmds["CMD_RENAME"]: self._do_rename,
            cmds["CMD_MKDIR"]: self._do_mkdir,
            cmds["CMD_RMDIR"]: self._do_rmdir,
        }

    # ------------------------------------------------------------------ the stream

    def filter(self, data: bytes) -> bytes:
        """``data`` just read from the board: answer the requests in it and return the rest
        (the program's output). A request may be split over reads: the missing bytes are
        read here, blocking (the board waits for the answer)."""
        self._in += data
        out = bytearray()
        while True:
            i = self._in.find(SYNC)
            if i < 0:
                out += self._in
                self._in.clear()
                return bytes(out)
            out += self._in[:i]
            del self._in[: i + 1]
            try:
                cmd = self._take(1)[0]
                self._send(bytes([SYNC]))  # acknowledge
                fn = self._table.get(cmd)
                if fn is None:
                    self._say(f"unknown request {cmd} from the board (is mpremote newer?)")
                    continue
                fn()
                self.requests += 1
            except _Abort as e:
                log.debug("mount request abandoned: %s", e)
                self._in.clear()
                self._drop_stale()

    def _drop_stale(self) -> None:
        self._listing = None

    def close(self) -> None:
        """Close every file the board left open."""
        for i, of in enumerate(self._files):
            if of is not None:
                with contextlib.suppress(OSError):
                    of.f.close()
                self._files[i] = None

    # ------------------------------------------------------------------ wire helpers

    def _take(self, n: int) -> bytes:
        deadline = time.monotonic() + self.read_timeout
        while len(self._in) < n:
            if self._stopped is not None and self._stopped():
                raise _Abort("stopped")
            left = deadline - time.monotonic()
            if left <= 0:
                raise _Abort(f"the board did not send {n} bytes within {self.read_timeout:g} s")
            try:
                more = self._pull(min(0.05, left))
            except OSError as e:
                raise _Abort(str(e)) from e
            if more:
                self._in += more
                deadline = time.monotonic() + self.read_timeout
        out = bytes(self._in[:n])
        del self._in[:n]
        return out

    def _s8(self) -> int:
        return struct.unpack("<b", self._take(1))[0]

    def _s32(self) -> int:
        return struct.unpack("<i", self._take(4))[0]

    def _bytes(self) -> bytes:
        n = self._s32()
        if n < 0 or n > self.max_file_bytes + MAX_NAME_BYTES:
            raise _Abort(f"a parameter of {n} bytes")
        return self._take(n)

    def _str(self) -> str:
        n = self._s32()
        if n == 0:
            return ""
        if n < 0 or n > MAX_NAME_BYTES:
            raise _Abort(f"a string of {n} bytes")
        return self._take(n).decode("utf-8", "backslashreplace")

    def _w_s8(self, v: int) -> None:
        self._send(struct.pack("<b", v))

    def _w_s32(self, v: int) -> None:
        self._send(struct.pack("<i", v))

    def _w_u32(self, v: int) -> None:
        self._send(struct.pack("<I", max(0, min(int(v), 0xFFFFFFFF))))

    def _w_str(self, s: str) -> None:
        b = s.encode("utf-8")
        self._send(struct.pack("<i", len(b)) + b)

    def _w_bytes(self, b: bytes) -> None:
        self._send(struct.pack("<i", len(b)))
        for i in range(0, len(b), REPLY_CHUNK):
            if self._stopped is not None and self._stopped():
                raise _Abort("stopped")
            self._send(b[i : i + REPLY_CHUNK])
        self.bytes_served += len(b)

    def _say(self, text: str, key: str | None = None) -> None:
        key = key or text
        if key in self._said or len(self._said) >= MAX_NOTES:
            return
        self._said.add(key)
        log.info("mount: %s", text)
        if self._notify is not None:
            self._notify(text)

    # ------------------------------------------------------------------ paths

    def _resolve(self, board_path: str, *, for_write: bool = False) -> Path | int:
        """The local path for ``board_path`` (relative to the mount, ``/`` separated) or the
        negative errno to answer."""
        if self.interrupting:
            return -EIO
        if for_write and not self.writable:
            self._refuse(board_path, "the mount is read-only (micropython.mount_writable)")
            return -EROFS
        if len(board_path) > MAX_PATH_CHARS:
            return -ENAMETOOLONG
        if "\0" in board_path:
            return -EINVAL
        parts = [p for p in board_path.replace("\\", "/").split("/") if p not in ("", ".")]
        if ".." in parts:
            self._refuse(board_path, "outside the mounted folder ('..')")
            return -EPERM
        if _WINDOWS and any(reserved_name(p) for p in parts):
            self._refuse(board_path, "not a valid file name here (a device name or ':')")
            return -EINVAL
        local = self.root.joinpath(*parts)
        if for_write and any(c.rstrip(". ").casefold() in _IGNORE_NAMES for c in parts):
            self._refuse(board_path, "ignore files cannot be changed from the board", quiet=True)
            return -EPERM
        if self._denied(parts):
            self._refuse(board_path, "this file is not shared with the board", quiet=True)
            return -EPERM if for_write else -ENOENT
        try:
            real = Path(os.path.realpath(local))
        except OSError, ValueError:
            return -EINVAL
        if real != self._real_root and not real.is_relative_to(self._real_root):
            self._refuse(board_path, "outside the mounted folder (a link leads out of it)")
            return -EPERM
        if real != self._real_root and self._denied(real.relative_to(self._real_root).parts):
            return -EPERM if for_write else -ENOENT
        return local

    def _denied(self, parts: Iterable[str]) -> bool:
        """Never shared: :data:`DENY_NAMES` at any depth, the secrets file, what the sync's
        ignore rules exclude."""
        parts = list(parts)
        if any(c.rstrip(". ").casefold() in DENY_NAMES for c in parts):
            return True
        rel = "/".join(parts)
        if not rel:
            return False
        if rel.casefold() in self._secrets:
            return True
        if self._excluded is not None:
            return self._excluded(rel, self.root.joinpath(*parts).is_dir())
        return False

    def _listable(self, parent: Path, name: str) -> int | None:
        """The type bits of a directory entry (``lstat``, like mpremote: the type of a link
        is never taken from its target), or None when the board must not see it."""
        try:
            parts = parent.relative_to(self.root).parts
        except ValueError:
            return None
        if _WINDOWS and reserved_name(name):
            return None
        if self._denied((*parts, name)):
            return None
        try:  # a link to a folder: what it holds is judged by where it really is
            real = Path(os.path.realpath(parent))
            if real != self._real_root and not real.is_relative_to(self._real_root):
                return None
            if self._denied((*real.relative_to(self._real_root).parts, name)):
                return None
        except OSError, ValueError:
            return None
        try:
            mode = os.lstat(parent / name).st_mode
        except OSError:
            return None
        if not (statlib.S_ISREG(mode) or statlib.S_ISDIR(mode) or statlib.S_ISLNK(mode)):
            return None  # a device, a pipe, a socket
        return mode & 0xC000

    def _refuse(self, board_path: str, why: str, *, quiet: bool = False) -> None:
        if len(self.denied) < MAX_NOTES:
            self.denied.append(board_path)
        if quiet:  # a hidden file asked for by name: not worth a line in the REPL
            log.info("mount: refused %r: %s", board_path, why)
            return
        self._say(f"refused {board_path!r}: {why}", key=board_path)

    # ------------------------------------------------------------------ requests

    def _do_stat(self) -> None:
        p = self._resolve(self._str())
        if isinstance(p, int):
            self._w_s8(p)
            return
        try:
            st = os.stat(p)
        except OSError as e:
            self._w_s8(-board_errno(e))
            return
        if not (statlib.S_ISREG(st.st_mode) or statlib.S_ISDIR(st.st_mode)):
            self._w_s8(-ENOENT)  # a device, a pipe: not a file of the folder
            return
        self._w_s8(0)
        self._w_u32(st.st_mode)
        self._w_u32(st.st_size)
        self._w_u32(int(st.st_atime))
        self._w_u32(int(st.st_mtime))
        self._w_u32(int(st.st_ctime))

    def _do_ilistdir_start(self) -> None:
        p = self._resolve(self._str())
        if isinstance(p, int):
            self._w_s8(p)
            return
        try:
            names = sorted(os.listdir(p))
        except OSError as e:
            self._w_s8(-board_errno(e))
            return
        self._listing = (p, [n for n in names if self._listable(p, n) is not None])
        self._w_s8(0)

    def _do_ilistdir_next(self) -> None:
        if self._listing is None or not self._listing[1]:
            self._w_str("")
            return
        base, names = self._listing
        name = names.pop(0)
        self._w_str(name)
        self._w_u32(self._listable(base, name) or 0)

    def _slot(self, of: _Open) -> int:
        for i, cur in enumerate(self._files):
            if cur is None:
                self._files[i] = of
                return i
        self._files.append(of)
        return len(self._files) - 1

    def _do_open(self) -> None:
        board_path = self._str()
        mode = self._str()
        chars = set(mode)
        if not chars <= set("rwaxb+t") or not chars & set("rwax"):
            self._w_s8(-EINVAL)
            return
        writing = bool(chars & set("wax+"))
        p = self._resolve(board_path, for_write=writing)
        if isinstance(p, int):
            self._w_s8(p)
            return
        if sum(1 for f in self._files if f is not None) >= MAX_OPEN_FILES:
            self._w_s8(-EMFILE)
            return
        try:
            if not writing and p.is_file() and p.stat().st_size > self.max_file_bytes:
                self._say(
                    f"{board_path!r} is larger than {self.max_file_bytes // (1024 * 1024)} MiB: "
                    "not served",
                    key=board_path,
                )
                self._w_s8(-EFBIG)
                return
            try:
                st = os.stat(p)  # before open(): a pipe would block it
            except FileNotFoundError:
                st = None
            if st is not None and not statlib.S_ISREG(st.st_mode):
                self._w_s8(-EISDIR if statlib.S_ISDIR(st.st_mode) else -EPERM)
                return
            f = open(p, mode.replace("t", "").replace("b", "") + "b")  # noqa: SIM115
            if not statlib.S_ISREG(os.fstat(f.fileno()).st_mode):
                f.close()
                self._w_s8(-EPERM)
                return
        except OSError as e:
            self._w_s8(-board_errno(e))
            return
        self._w_s8(self._slot(_Open(f, "b" not in mode)))

    def _file(self, fd: int) -> _Open | None:
        if 0 <= fd < len(self._files):
            return self._files[fd]
        return None

    def _do_close(self) -> None:
        fd = self._s8()
        of = self._file(fd)
        if of is not None:
            with contextlib.suppress(OSError):
                of.f.close()
            self._files[fd] = None

    def _do_read(self) -> None:
        fd = self._s8()
        n = self._s32()
        if self.interrupting:
            return  # no answer: the board's request times out and raises (see ``interrupting``)
        of = self._file(fd)
        if of is None:
            self._w_bytes(b"")
            return
        if n < 0 or n > self.max_file_bytes:
            n = self.max_file_bytes
        try:
            data = of.f.read(n)
            if of.text and data:
                data = self._whole_characters(of, data)
        except OSError:
            data = b""
        self._w_bytes(data)

    @staticmethod
    def _whole_characters(of: _Open, data: bytes) -> bytes:
        """A reply to a text-mode read ends on a character boundary: the incomplete tail
        goes back to the file; when that leaves nothing (``read(1)`` on a 2-byte letter) the
        rest of the first character is read."""
        keep = complete_prefix(data)
        if keep == len(data):
            return data
        if keep == 0:  # less than one character was asked for: hand out exactly one
            lead = data[0]
            need = 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
            data += of.f.read(need - len(data))
            keep = min(need, len(data))
        of.f.seek(keep - len(data), 1)
        return data[:keep]

    def _do_readline(self) -> None:
        fd = self._s8()
        if self.interrupting:
            return
        of = self._file(fd)
        try:
            data = of.f.readline(self.max_file_bytes) if of is not None else b""
        except OSError:
            data = b""
        self._w_bytes(data)

    def _do_seek(self) -> None:
        fd = self._s8()
        n = self._s32()
        whence = self._s8()
        of = self._file(fd)
        if of is None:
            self._w_s32(-1)
            return
        try:
            self._w_s32(of.f.seek(n, whence))
        except OSError, ValueError:
            self._w_s32(-1)

    def _do_write(self) -> None:
        fd = self._s8()
        data = self._bytes()
        if self.interrupting:
            return
        of = self._file(fd)
        if of is None or not self.writable:
            self._w_s32(0)
            return
        try:
            end = of.f.tell() + len(data)
            if end > self.max_file_bytes:
                self._say("a write beyond the size cap of the mount was refused")
                self._w_s32(0)
                return
            if self.bytes_written + len(data) > self.max_write_bytes:
                self._say(
                    f"the board wrote more than {self.max_write_bytes // (1024 * 1024)} MiB "
                    "to the mount: further writes are refused (unmount and mount again)"
                )
                self._w_s32(0)
                return
            n = of.f.write(data)
            self.bytes_written += n
            self._w_s32(n)
        except OSError:
            self._w_s32(0)

    def _path_op(self, action: Callable[[Path], None]) -> None:
        p = self._resolve(self._str(), for_write=True)
        if isinstance(p, int):
            self._w_s32(p)
            return
        if p == self.root:
            self._w_s32(-EPERM)
            return
        try:
            action(p)
        except OSError as e:
            self._w_s32(-board_errno(e))
            return
        self._w_s32(0)

    def _do_remove(self) -> None:
        self._path_op(os.remove)

    def _do_rmdir(self) -> None:
        self._path_op(os.rmdir)

    def _do_mkdir(self) -> None:
        self._path_op(os.mkdir)

    def _do_rename(self) -> None:
        old = self._resolve(self._str(), for_write=True)
        new = self._resolve(self._str(), for_write=True)
        if isinstance(old, int):
            self._w_s32(old)
            return
        if isinstance(new, int):
            self._w_s32(new)
            return
        if old == self.root or new == self.root:
            self._w_s32(-EPERM)
            return
        if old.is_dir() or new.is_dir():
            # renaming a folder would move files out from under the path-based deny list
            # (secrets file, anchored sync excludes): files only
            self._say("folders cannot be renamed on a mounted folder (rename files only)")
            self._w_s32(-EPERM)
            return
        try:
            os.rename(old, new)
        except OSError as e:
            self._w_s32(-board_errno(e))
            return
        self._w_s32(0)
