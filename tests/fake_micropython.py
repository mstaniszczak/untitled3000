"""A fake MicroPython board for tests (and for trying the UI without hardware).

:class:`FakeBoard` emulates the firmware side of a board connected over USB serial:

* the **friendly REPL** (banner, ``>>> `` / ``... `` prompts, echo, backspace, Ctrl+C,
  Ctrl+D soft reboot, Ctrl+E paste mode, Ctrl+A / Ctrl+B mode switches),
* the **raw REPL** exactly as ``pyexec.c`` speaks it (``raw REPL; CTRL-B to exit``, ``>``,
  ``OK``, output ``\\x04`` error ``\\x04``, empty exec = soft reset) including **raw-paste
  mode** (``\\x05A\\x01`` → ``R\\x01`` + window size, ``\\x01`` window increments) — or an
  old firmware without it (``raw_paste=False``),
* code execution with real CPython ``exec`` in a sandbox namespace that fakes ``os``/``uos``
  (an in-memory :class:`FakeFS`), ``sys`` (``implementation``, ``platform``), ``machine``
  (``reset()`` drops the USB connection like a native-USB board), ``time`` (interruptible
  sleeps), ``micropython``, ``gc``, ``hashlib`` (optional: ``has_hashlib=False``) and
  ``open``/``print``/``input``/``import`` (modules from the fake filesystem, ``sys.path``
  ``['', '/lib']``). Ctrl+C interrupts running code (``KeyboardInterrupt`` with a
  MicroPython-style traceback), also ``while True: pass``.

It is **not** a security sandbox: the executed code is trusted test code.

Connecting:

* in-process: ``board.open()`` returns a :class:`FakeSerial` (the host end of the "USB
  cable", a :class:`~untitled3000.services.micropython.rawrepl.Link`);
  ``ports.register_fake("demo", board)`` makes port ``"fake:demo"`` usable everywhere a
  port name is (settings, ``DeviceSession``, port list),
* over TCP: :class:`FakeDeviceServer` serves it at ``socket://127.0.0.1:<port>`` (works for
  mpremote too: ``mpremote connect socket://127.0.0.1:<port> ls``),
* from a shell (source checkout): ``uv run python tools/fake_mpy_board.py --port 7777
  --seed path/to/files`` and set ``"micropython.port": "socket://127.0.0.1:7777"``.

``unplug()`` / ``plug()`` simulate pulling the cable (the board loses power; files stay).
"""

from __future__ import annotations

import builtins
import codecs
import codeop
import collections
import contextlib
import hashlib
import importlib
import io
import itertools
import os
import posixpath
import socket
import struct
import sys
import threading
import time
import traceback
import types
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

from serial import SerialException

# What ``help('modules')`` prints on an rp2 build: columns of names, a footer.
DEFAULT_MODULES_LISTING = """__main__          _asyncio          _onewire          _thread
_webrepl          array             asyncio/__init__  asyncio/core
binascii          builtins          collections       errno
gc                hashlib           json              machine
math              micropython       os                rp2
select            struct            sys               time
Plus any modules on the filesystem
"""

ENOENT, EIO, EACCES, EEXIST, ENODEV, ENOTDIR, EISDIR, EINVAL = 2, 5, 13, 17, 19, 20, 21, 22
_ERRNO_NAMES = {
    ENOENT: "ENOENT",
    EIO: "EIO",
    EACCES: "EACCES",
    EEXIST: "EEXIST",
    ENODEV: "ENODEV",
    ENOTDIR: "ENOTDIR",
    EISDIR: "EISDIR",
    EINVAL: "EINVAL",
}
S_IFDIR, S_IFREG = 0x4000, 0x8000
RAW_PASTE_WINDOW = 128

# Real stdlib modules the fake lets device code import (MicroPython "u" names as aliases).
_REAL_MODULES = {
    "json": "json",
    "ujson": "json",
    "struct": "struct",
    "ustruct": "struct",
    "re": "re",
    "ure": "re",
    "math": "math",
    "cmath": "cmath",
    "random": "random",
    "urandom": "random",
    "collections": "collections",
    "ucollections": "collections",
    "binascii": "binascii",
    "ubinascii": "binascii",
    "errno": "errno",
    "uerrno": "errno",
    "io": "io",
    "uio": "io",
    "array": "array",
    "uarray": "array",
    "heapq": "heapq",
    "uheapq": "heapq",
}


def _oserror(code: int) -> OSError:
    return OSError(code, _ERRNO_NAMES.get(code, str(code)))


class _PowerOff(BaseException):
    """The board lost power (unplugged / closed): unwinds the firmware thread."""


class _HardReset(BaseException):
    """``machine.reset()``."""


class _SoftReset(BaseException):
    """``machine.soft_reset()``."""


# ---------------------------------------------------------------------------- filesystem


class FakeFS:
    """In-memory filesystem: absolute ``/`` paths → bytes, plus a set of directories."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = {"/"}
        self.lock = threading.RLock()
        # ``os.mount(vfs, path)``: mount point -> the VFS object (mpremote's hook class, run
        # for real by the fake); calls below a mount point go to it (and block on the host)
        self.mounts: dict[str, Any] = {}

    def _mounted(self, p: str) -> tuple[Any, str] | None:
        for mp, vfs in list(self.mounts.items()):
            if p == mp or p.startswith(mp + "/"):
                return vfs, p[len(mp) :] or "/"
        return None

    @staticmethod
    def abspath(path: str, cwd: str = "/") -> str:
        if not isinstance(path, str):
            raise TypeError("path must be str")
        p = path if path.startswith("/") else posixpath.join(cwd, path)
        p = posixpath.normpath(p)
        return "/" + p.lstrip("/")

    # helpers for tests -----------------------------------------------------------------

    def put(self, path: str, data: bytes | str) -> None:
        """Create a file (and its parent directories)."""
        p = self.abspath(path)
        with self.lock:
            d = posixpath.dirname(p)
            while d not in self.dirs:
                self.dirs.add(d)
                d = posixpath.dirname(d)
            self.files[p] = data.encode() if isinstance(data, str) else bytes(data)

    def get(self, path: str) -> bytes | None:
        p = self.abspath(path)
        m = self._mounted(p)
        if m is not None:  # an import through a mount: the VFS reader's 249-byte reads
            try:
                f = m[0].open(m[1], "rb")
            except OSError:
                return None
            out = bytearray()
            buf = bytearray(249)
            while True:
                n = f.readinto(buf)
                if not n:
                    break
                out += buf[:n]
            f.close()
            return bytes(out)
        with self.lock:
            return self.files.get(p)

    def snapshot(self) -> dict[str, bytes]:
        with self.lock:
            return dict(self.files)

    def seed_from(self, local_root: str | os.PathLike[str], device_root: str = "/") -> None:
        root = Path(local_root)
        for p in root.rglob("*"):
            if p.is_file():
                rel = p.relative_to(root).as_posix()
                self.put(posixpath.join(device_root, rel), p.read_bytes())

    # os-like API -------------------------------------------------------------------------

    def is_dir(self, p: str) -> bool:
        m = self._mounted(p)
        if m is not None:
            try:
                return bool(m[0].stat(m[1])[0] & S_IFDIR)
            except OSError:
                return False
        return p in self.dirs

    def listdir(self, p: str) -> list[str]:
        m = self._mounted(p)
        if m is not None:
            return sorted(str(e[0]) for e in m[0].ilistdir(m[1]))
        with self.lock:
            if p in self.files:
                raise _oserror(ENOTDIR)
            if p not in self.dirs:
                raise _oserror(ENOENT)
            prefix = p.rstrip("/") + "/"
            names = {
                x[len(prefix) :].split("/", 1)[0]
                for x in itertools.chain(self.files, self.dirs)
                if x.startswith(prefix) and x != p
            }
            names |= {
                mp[len(prefix) :]
                for mp in self.mounts
                if mp.startswith(prefix) and "/" not in mp[len(prefix) :]
            }
            return sorted(names)

    def stat(self, p: str) -> tuple[int, ...]:
        if p in self.mounts:  # a mount point itself is a directory (the VFS is not asked)
            return (S_IFDIR, 0, 0, 0, 0, 0, 0, 0, 0, 0)
        m = self._mounted(p)
        if m is not None:
            return tuple(m[0].stat(m[1]))
        with self.lock:
            if p in self.dirs:
                return (S_IFDIR, 0, 0, 0, 0, 0, 0, 0, 0, 0)
            if p in self.files:
                n = len(self.files[p])
                return (S_IFREG, 0, 0, 0, 0, 0, n, 0, 0, 0)
            raise _oserror(ENOENT)

    def mkdir(self, p: str) -> None:
        m = self._mounted(p)
        if m is not None:
            m[0].mkdir(m[1])
            return
        with self.lock:
            if p in self.dirs or p in self.files:
                raise _oserror(EEXIST)
            if posixpath.dirname(p) not in self.dirs:
                raise _oserror(ENOENT)
            self.dirs.add(p)

    def rmdir(self, p: str) -> None:
        m = self._mounted(p)
        if m is not None:
            m[0].rmdir(m[1])
            return
        with self.lock:
            if p == "/":
                raise _oserror(EACCES)
            if p in self.files:
                raise _oserror(ENOTDIR)
            if p not in self.dirs:
                raise _oserror(ENOENT)
            if self.listdir(p):
                raise _oserror(EACCES)
            self.dirs.discard(p)

    def remove(self, p: str) -> None:
        m = self._mounted(p)
        if m is not None:
            m[0].remove(m[1])
            return
        with self.lock:
            if p in self.dirs:
                raise _oserror(EISDIR)
            if p not in self.files:
                raise _oserror(ENOENT)
            del self.files[p]

    def rename(self, a: str, b: str) -> None:
        ma, mb = self._mounted(a), self._mounted(b)
        if ma is not None and mb is not None and ma[0] is mb[0]:
            ma[0].rename(ma[1], mb[1])
            return
        if ma is not None or mb is not None:
            raise _oserror(EINVAL)
        with self.lock:
            if posixpath.dirname(b) not in self.dirs:
                raise _oserror(ENOENT)
            if a in self.files:
                if b in self.dirs:
                    raise _oserror(EISDIR)
                self.files[b] = self.files.pop(a)
                return
            if a not in self.dirs or a == "/":
                raise _oserror(ENOENT if a not in self.dirs else EINVAL)
            if b in self.dirs or b in self.files:
                raise _oserror(EEXIST)
            if b.startswith(a.rstrip("/") + "/"):
                raise _oserror(EINVAL)
            pa = a.rstrip("/") + "/"
            for d in [d for d in self.dirs if d == a or d.startswith(pa)]:
                self.dirs.discard(d)
                self.dirs.add(b + d[len(a) :])
            for f in [f for f in self.files if f.startswith(pa)]:
                self.files[b + f[len(a) :]] = self.files.pop(f)

    def open(self, p: str, mode: str) -> io.IOBase:
        mounted = self._mounted(p)
        if mounted is not None:
            return mounted[0].open(mounted[1], mode)  # type: ignore[no-any-return]
        m = mode.replace("t", "")
        binary = "b" in m
        m = m.replace("b", "")
        with self.lock:
            if p in self.dirs:
                raise _oserror(EISDIR)
            if m.startswith("r"):
                if p not in self.files:
                    raise _oserror(ENOENT)
                initial = self.files[p]
            elif m.startswith(("w", "a", "x")):
                if posixpath.dirname(p) not in self.dirs:
                    raise _oserror(ENOENT)
                initial = self.files.get(p, b"") if m.startswith("a") else b""
                self.files[p] = initial
            else:
                raise ValueError("invalid mode")
        writable = m[0] in "wax" or "+" in m
        f = _FakeFile(self, p, initial, writable=writable, readable=m[0] == "r" or "+" in m)
        if m.startswith("a"):
            f.seek(0, 2)
        if binary:
            return f
        return io.TextIOWrapper(f, encoding="utf-8", newline="", write_through=True)


class _FakeFile(io.BytesIO):
    def __init__(
        self, fs: FakeFS, path: str, initial: bytes, *, writable: bool, readable: bool
    ) -> None:
        super().__init__(initial)
        self._fs = fs
        self._path = path
        self._can_write = writable
        self._can_read = readable

    def readable(self) -> bool:
        return self._can_read

    def writable(self) -> bool:
        return self._can_write

    def write(self, b: Any) -> int:
        if not self._can_write:
            raise _oserror(EINVAL)
        return super().write(b)

    def flush(self) -> None:
        super().flush()
        if self._can_write and not self.closed:
            with self._fs.lock:
                self._fs.files[self._path] = self.getvalue()

    def close(self) -> None:
        if not self.closed:
            self.flush()
        super().close()


# ---------------------------------------------------------------------------- host end


class FakeSerial:
    """The host end of the fake USB cable (a ``Link``; also has the pyserial subset
    mpremote's ``SerialTransport`` uses: ``read``/``inWaiting``/``in_waiting``)."""

    def __init__(self, board: FakeBoard, name: str = "fake") -> None:
        self.port = name
        self.timeout: float | None = None
        self._board = board
        self._rx = bytearray()
        self._cond = threading.Condition()
        self._open = True
        self._dead: str | None = None
        self.bytes_written = 0

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def alive(self) -> bool:
        return self._open and self._dead is None

    # Link API --------------------------------------------------------------------------

    def read_some(self, timeout: float) -> bytes:
        with self._cond:
            if not self._rx and self._dead is None and self._open and timeout > 0:
                self._cond.wait_for(
                    lambda: self._rx or self._dead is not None or not self._open, timeout
                )
            if not self._rx:
                if not self._open:
                    raise SerialException("port is closed")
                if self._dead is not None:
                    raise SerialException(self._dead)
                return b""
            data = bytes(self._rx)
            self._rx.clear()
            return data

    def write(self, data: bytes) -> int:
        if not self._open:
            raise SerialException("port is closed")
        if self._dead is not None:
            raise SerialException(f"write failed: {self._dead}")
        data = bytes(data)
        self.bytes_written += len(data)
        self._board._rx_host(self, data)  # pyright: ignore[reportPrivateUsage]
        return len(data)

    def close(self) -> None:
        with self._cond:
            self._open = False
            self._cond.notify_all()
        self._board._detach(self)  # pyright: ignore[reportPrivateUsage]

    # pyserial subset -----------------------------------------------------------------------

    @property
    def in_waiting(self) -> int:
        with self._cond:
            if self._dead is not None and not self._rx:
                raise SerialException(self._dead)
            return len(self._rx)

    def inWaiting(self) -> int:
        return self.in_waiting

    def read(self, size: int = 1) -> bytes:
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        with self._cond:
            while len(self._rx) < size:
                if self._dead is not None or not self._open:
                    break
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    break
                self._cond.wait(left)
            if not self._rx and (self._dead is not None or not self._open):
                raise SerialException(self._dead or "port is closed")
            data = bytes(self._rx[:size])
            del self._rx[:size]
            return data

    def isOpen(self) -> bool:
        return self._open

    # board side ------------------------------------------------------------------------

    def _feed(self, data: bytes) -> None:
        with self._cond:
            self._rx += data
            self._cond.notify_all()

    def _kill(self, reason: str) -> None:
        with self._cond:
            if self._dead is None:
                self._dead = reason
            self._cond.notify_all()


# ---------------------------------------------------------------------------- the board


class _Stdout:
    def __init__(self, board: FakeBoard) -> None:
        self._board = board
        self.buffer = _StdoutBuffer(board)

    def write(self, s: Any) -> int:
        if isinstance(s, (bytes, bytearray)):
            self._board._tx(bytes(s))  # pyright: ignore[reportPrivateUsage]
            return len(s)
        s = str(s)
        self._board._tx_cooked(s)  # pyright: ignore[reportPrivateUsage]
        return len(s)

    def flush(self) -> None:
        pass


class _StdoutBuffer:
    def __init__(self, board: FakeBoard) -> None:
        self._board = board

    def write(self, b: Any, n: int | None = None) -> int:
        data = bytes(b) if n is None else bytes(b)[:n]
        self._board._tx(data)  # pyright: ignore[reportPrivateUsage]
        return len(data)

    def flush(self) -> None:
        pass


class _Stdin:
    def __init__(self, board: FakeBoard) -> None:
        self._board = board
        self.buffer = self

    def read(self, n: int = 1) -> str:
        return bytes(self._board._getc() for _ in range(n)).decode("utf-8", "replace")  # pyright: ignore[reportPrivateUsage]

    def readline(self) -> str:
        return self._board._input_line(echo=False) + "\n"  # pyright: ignore[reportPrivateUsage]

    def readinto(self, buf: Any, n: int | None = None) -> int:
        """``sys.stdin.buffer.readinto``: waits for a byte, then takes what is there."""
        return self._board._stdin_readinto(buf, len(buf) if n is None else n)  # pyright: ignore[reportPrivateUsage]


class _Sha:
    """MicroPython's hashlib objects have only update() and digest()."""

    def __init__(self, algo: str, data: bytes = b"") -> None:
        self._h = hashlib.new(algo)
        if data:
            self._h.update(data)

    def update(self, data: Any) -> None:
        self._h.update(bytes(data))

    def digest(self) -> bytes:
        return self._h.digest()


class FakeBoard:
    """A MicroPython board in a thread. See the module docstring.

    ``files``: initial filesystem (``{"/main.py": "print(1)"}``).
    ``platform`` / ``machine`` / ``version``: what ``sys`` and ``os.uname()`` report.
    ``has_hashlib``: False = a minimal build without ``hashlib``.
    ``raw_paste``: False = an old firmware without raw-paste mode.
    ``run_main``: run ``/boot.py`` and ``/main.py`` on (soft) reboot like a real board.
    ``mpy``: ``sys.implementation._mpy`` (None = the attribute does not exist, old firmware);
    ``has_statvfs``: False = ``os.statvfs`` is missing; ``help_modules``: what
    ``help('modules')`` prints (a string, the default is a recorded-shaped rp2 listing; None =
    ``help`` does not exist); ``help_flood``: ``help('modules')`` never stops printing.
    ``reset_keeps_port``: True = the board sits behind a USB-UART bridge (CP210x, CH340):
    ``machine.reset()`` keeps the connection; False (default) = native USB, the port
    disappears for ``reset_delay`` seconds.
    """

    def __init__(
        self,
        *,
        files: Mapping[str, bytes | str] | None = None,
        platform: str = "rp2",
        machine: str = "Raspberry Pi Pico with RP2040",
        version: tuple[int, int, int] = (1, 24, 0),
        build_date: str = "2024-10-25",
        has_hashlib: bool = True,
        raw_paste: bool = True,
        run_main: bool = True,
        reset_delay: float = 0.3,
        reset_keeps_port: bool = False,
        mpy: int | None = 6,
        has_statvfs: bool = True,
        help_modules: str | None = DEFAULT_MODULES_LISTING,
        help_flood: bool = False,
        name: str = "fake",
        unique_id: bytes = b"\xde\xad\xbe\xef\x00\x01",
    ) -> None:
        self.fs = FakeFS()
        for p, data in (files or {}).items():
            self.fs.put(p, data)
        self.platform = platform
        self.machine = machine
        self.version = version
        self.build_date = build_date
        self.has_hashlib = has_hashlib
        self.raw_paste = raw_paste
        self.run_main = run_main
        self.reset_delay = reset_delay
        self.reset_keeps_port = reset_keeps_port
        self.mpy = mpy
        self.has_statvfs = has_statvfs
        # (bsize, frsize, blocks, bfree, bavail, files, ffree, favail, flag, namemax)
        self.statvfs_result: tuple[int, ...] = (4096, 4096, 256, 200, 200, 0, 0, 0, 0, 255)
        self.help_modules = help_modules
        self.help_flood = help_flood
        self.name = name
        self.unique_id = unique_id

        self.executed: list[str] = []  # sources executed in the raw REPL (for assertions)
        self.soft_resets = 0
        self.hard_resets = 0
        self.mode = "friendly"
        self.cwd = "/"

        self._cond = threading.Condition(threading.RLock())
        self._stdin: collections.deque[int] = collections.deque()
        self._conn: FakeSerial | None = None
        self._powered = True
        self._available = True
        self._stop = False
        self._executing = False
        self._kbd_intr = 3
        self._intr = threading.Event()
        self._booted = threading.Event()
        self._device_files: set[str] = set()
        self._ns: dict[str, Any] = {}
        self._modules: dict[str, Any] = {}
        self._builtins: dict[str, Any] = {}
        self._fake_modules: dict[str, Any] = {}
        self._thread = threading.Thread(target=self._main, name=f"fake-board-{name}", daemon=True)
        self._thread.start()
        self._booted.wait(5)

    # ---------------------------------------------------------------- control (tests)

    def open(self, name: str | None = None) -> FakeSerial:
        """Plug the host in: a new connection (one at a time, like an exclusive COM port)."""
        with self._cond:
            if self._stop:
                raise SerialException("could not open port: board is closed")
            if not self._available:
                raise SerialException("could not open port: the device is not present")
            if self._conn is not None and self._conn.alive:
                raise SerialException("could not open port: Access is denied (port in use)")
            conn = FakeSerial(self, name or f"fake:{self.name}")
            self._conn = conn
            return conn

    @property
    def connected(self) -> bool:
        c = self._conn
        return c is not None and c.alive

    @property
    def available(self) -> bool:
        return self._available

    def unplug(self) -> None:
        """Pull the cable: the connection dies, the board is off until :meth:`plug`."""
        with self._cond:
            self._powered = False
            self._available = False
            self._drop_connection("device disconnected")
            self._cond.notify_all()

    def plug(self) -> None:
        with self._cond:
            self._powered = True
            self._available = True
            self._cond.notify_all()

    def close(self) -> None:
        """Stop the firmware thread for good."""
        with self._cond:
            self._stop = True
            self._powered = False
            self._drop_connection("board closed")
            self._cond.notify_all()
        self._thread.join(2)

    def __enter__(self) -> FakeBoard:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---------------------------------------------------------------- byte I/O

    def _rx_host(self, conn: FakeSerial, data: bytes) -> None:
        with self._cond:
            if conn is not self._conn:
                return
            for b in data:
                if self._executing and b == self._kbd_intr:
                    self._intr.set()
                else:
                    self._stdin.append(b)
            self._cond.notify_all()

    def _detach(self, conn: FakeSerial) -> None:
        with self._cond:
            if self._conn is conn:
                self._conn = None

    def _drop_connection(self, reason: str) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            conn._kill(reason)  # pyright: ignore[reportPrivateUsage]

    def _tx(self, data: bytes) -> None:
        conn = self._conn
        if conn is not None and data:
            conn._feed(data)  # pyright: ignore[reportPrivateUsage]

    def _tx_cooked(self, s: str) -> None:
        self._tx(s.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"))

    def _check_power(self) -> None:
        if self._stop or not self._powered:
            raise _PowerOff

    def _getc(self) -> int:
        with self._cond:
            while not self._stdin:
                self._check_power()
                self._cond.wait(0.5)
            self._check_power()
            return self._stdin.popleft()

    def _stdin_wait(self, timeout: float) -> bool:
        """True when a byte is waiting (``select.poll`` on stdin)."""
        end = time.monotonic() + timeout
        with self._cond:
            while not self._stdin:
                self._check_power()
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(min(left, 0.5))
            return True

    def _stdin_readinto(self, buf: Any, n: int) -> int:
        view = memoryview(buf)
        got = 0
        with self._cond:
            while not self._stdin:
                self._check_power()
                self._cond.wait(0.5)
            self._check_power()
            while self._stdin and got < n:
                view[got] = self._stdin.popleft()
                got += 1
        return got

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + max(0.0, seconds)
        while True:
            self._check_power()
            if self._intr.is_set():
                self._intr.clear()
                raise KeyboardInterrupt
            left = end - time.monotonic()
            if left <= 0:
                return
            self._intr.wait(min(left, 0.05))

    def _input_line(self, *, echo: bool) -> str:
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        out: list[str] = []
        while True:
            c = self._getc()
            if c in (0x0D, 0x0A):
                if echo:
                    self._tx(b"\r\n")
                return "".join(out)
            if c in (0x08, 0x7F):
                if out:
                    out.pop()
                    if echo:
                        self._tx(b"\x08\x1b[K")
                continue
            out.append(dec.decode(bytes([c])))
            if echo:
                self._tx(bytes([c]))

    # ---------------------------------------------------------------- firmware

    @property
    def banner(self) -> str:
        v = ".".join(map(str, self.version))
        return (
            f"MicroPython v{v} on {self.build_date}; {self.machine}\r\n"
            'Type "help()" for more information.\r\n'
        )

    def _main(self) -> None:
        while True:
            with self._cond:
                while not self._powered and not self._stop:
                    self._cond.wait(0.5)
                if self._stop:
                    return
            try:
                self._boot()
                self._repl_loop()
            except _PowerOff:
                self._booted.set()
                continue
            except _HardReset:
                self.hard_resets += 1
                if self.reset_keeps_port:
                    self._tx(b"\r\n")
                    continue
                with self._cond:
                    self._available = False
                    self._drop_connection("device reset")
                end = time.monotonic() + self.reset_delay
                while time.monotonic() < end and not self._stop:
                    time.sleep(0.02)
                with self._cond:
                    if self._powered:
                        self._available = True
            except Exception:  # pragma: no cover - a bug in the fake itself
                traceback.print_exc()
                return

    def _reset_state(self) -> None:
        self.fs.mounts.clear()  # a soft reset unmounts everything (the hook is gone too)
        with self._cond:
            self._stdin.clear()
        self._intr.clear()
        self._kbd_intr = 3
        self.cwd = "/"
        self._modules = {}
        self._builtins = self._make_builtins()
        self._ns = {"__name__": "__main__", "__builtins__": self._builtins}
        self._device_files = {"<stdin>"}

    def _boot(self) -> None:
        self.mode = "friendly"
        self._reset_state()
        self._run_boot_files(main=False)
        self._booted.set()
        if self.run_main:
            self._run_boot_files(main=True)

    def _run_boot_files(self, *, main: bool) -> None:
        if not self.run_main:
            return
        name = "main.py" if main else "boot.py"
        src = self.fs.get("/" + name)
        if src is None:
            return
        _, err = self._execute(src, name)
        if err:
            self._tx_cooked(err)

    def _repl_loop(self) -> None:
        mode = "friendly"
        while True:
            self.mode = mode
            try:
                r = self._raw_repl() if mode == "raw" else self._friendly_repl()
            except _SoftReset:
                r = "soft_reset"
            if r == "soft_reset":
                self.soft_resets += 1
                self._tx(b"MPY: soft reboot\r\n")
                self._reset_state()
                if mode == "friendly":
                    self._run_boot_files(main=False)
                    self._run_boot_files(main=True)
            else:
                mode = r

    # raw REPL ----------------------------------------------------------------------------

    def _raw_repl(self) -> str:
        while True:  # raw_repl_reset
            self._tx(b"raw REPL; CTRL-B to exit\r\n")
            reset = False
            while not reset:
                self._tx(b">")
                line = bytearray()
                while True:
                    c = self._getc()
                    if c == 0x01:
                        if self.raw_paste and line == b"\x05A":
                            src = self._raw_paste_receive()
                            if src is not None:
                                self._exec_raw(src, ok=False)
                            break
                        self._tx(b"\r\n")
                        reset = True
                        break
                    if c == 0x02:
                        self._tx(b"\r\n")
                        return "friendly"
                    if c == 0x03:
                        line.clear()
                    elif c == 0x04:
                        if not line:
                            self._tx(b"OK\r\n")
                            return "soft_reset"
                        self._exec_raw(bytes(line), ok=True)
                        break
                    else:
                        line.append(c)

    def _raw_paste_receive(self) -> bytes | None:
        """Source of a raw-paste transfer; None when the host aborted it with Ctrl+C (the
        firmware then ends the transfer with \\x04 and reports a KeyboardInterrupt)."""
        self._tx(b"R\x01" + struct.pack("<H", RAW_PASTE_WINDOW))
        buf = bytearray()
        got = 0
        while True:
            c = self._getc()
            if c == 0x04:
                self._tx(b"\x04")
                return bytes(buf)
            if c == 0x03:
                self._tx(b"\x04")
                self._tx(b"\x04")
                self._tx_cooked("Traceback (most recent call last):\nKeyboardInterrupt: \n")
                self._tx(b"\x04")
                return None
            buf.append(c)
            got += 1
            if got == RAW_PASTE_WINDOW:
                got = 0
                self._tx(b"\x01")

    def _exec_raw(self, src: bytes, *, ok: bool) -> None:
        if ok:
            self._tx(b"OK")
        self.executed.append(src.decode("utf-8", "replace"))
        _, err = self._execute(src, "<stdin>")
        self._tx(b"\x04")
        if err:
            self._tx_cooked(err)
        self._tx(b"\x04")

    # friendly REPL -----------------------------------------------------------------------

    def _friendly_repl(self) -> str:
        self._tx_cooked(self.banner)
        pending: list[str] = []
        while True:
            self._tx(b"... " if pending else b">>> ")
            kind, val = self._readline()
            if kind == "ctrl":
                if val == 0x01:
                    self._tx(b"\r\n")
                    return "raw"
                if val == 0x02:
                    self._tx(b"\r\n")
                    return "friendly"
                if val == 0x03:
                    self._tx(b"\r\n")
                    pending.clear()
                    continue
                if val == 0x04:
                    self._tx(b"\r\n")
                    return "soft_reset"
                if val == 0x05:
                    self._paste_mode()
                    pending.clear()
                    continue
                continue
            line = str(val)
            if pending:
                if line.strip():
                    pending.append(line)
                    continue
                src = "\n".join(pending) + "\n"
                pending.clear()
            else:
                if not line.strip():
                    continue
                try:
                    if codeop.compile_command(line, "<stdin>", "single") is None:
                        pending.append(line)
                        continue
                except SyntaxError, ValueError, OverflowError:
                    pass
                src = line
            self._interactive(src)

    def _readline(self) -> tuple[str, int | str]:
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        buf: list[str] = []
        while True:
            c = self._getc()
            if c in (0x01, 0x02, 0x03, 0x05):
                return ("ctrl", c)
            if c == 0x04:
                if not buf:
                    return ("ctrl", c)
                continue
            if c == 0x0D:
                self._tx(b"\r\n")
                return ("line", "".join(buf))
            if c == 0x0A:
                continue
            if c in (0x08, 0x7F):
                if buf:
                    buf.pop()
                    self._tx(b"\x08\x1b[K")
                continue
            if c == 0x1B:  # swallow an escape sequence (arrows, history: not emulated)
                c2 = self._getc()
                if c2 == ord("["):
                    while not (0x40 <= self._getc() <= 0x7E):
                        pass
                continue
            ch = dec.decode(bytes([c]))
            if ch:
                buf.append(ch)
            self._tx(bytes([c]))

    def _paste_mode(self) -> None:
        self._tx(b"\r\npaste mode; Ctrl-C to cancel, Ctrl-D to finish\r\n=== ")
        buf = bytearray()
        while True:
            c = self._getc()
            if c == 0x03:
                self._tx(b"\r\n")
                return
            if c == 0x04:
                self._tx(b"\r\n")
                _, err = self._execute(bytes(buf), "<stdin>")
                if err:
                    self._tx_cooked(err)
                return
            if c == 0x0D:
                buf += b"\n"
                self._tx(b"\r\n=== ")
            elif c != 0x0A:
                buf.append(c)
                self._tx(bytes([c]))

    def _interactive(self, src: str) -> None:
        try:
            code = compile(src, "<stdin>", "eval", dont_inherit=True)
        except SyntaxError:
            _, err = self._execute(src, "<stdin>")
        else:
            value, err = self._execute(code, "<stdin>")
            if not err and value is not None:
                self._tx_cooked(repr(value) + "\n")
        if err:
            self._tx_cooked(err)

    # execution ---------------------------------------------------------------------------

    def _tracer(self, frame: types.FrameType, event: str, arg: Any) -> Any:
        if frame.f_code.co_filename not in self._device_files:
            return None
        self._check_interrupt()
        return self._local_tracer

    def _local_tracer(self, frame: types.FrameType, event: str, arg: Any) -> Any:
        self._check_interrupt()
        return self._local_tracer

    def _check_interrupt(self) -> None:
        self._check_power()
        if self._intr.is_set():
            self._intr.clear()
            raise KeyboardInterrupt

    def _execute(self, src: bytes | str | types.CodeType, filename: str) -> tuple[Any, str]:
        """Run device code; returns (value, error text in MicroPython format)."""
        self._intr.clear()
        self._executing = True
        sys.settrace(self._tracer)
        try:
            code = (
                src
                if isinstance(src, types.CodeType)
                else compile(src, filename, "exec", dont_inherit=True)
            )
            return eval(code, self._ns), ""
        except _PowerOff, _HardReset, _SoftReset:
            raise
        except SystemExit:
            return None, ""
        except BaseException as e:
            return None, self._format_exc(e)
        finally:
            sys.settrace(None)
            self._executing = False

    def _format_exc(self, e: BaseException) -> str:
        lines = ["Traceback (most recent call last):"]
        if isinstance(e, SyntaxError):
            lines.append(f'  File "{e.filename or "<stdin>"}", line {e.lineno or 1}')
            lines.append(f"SyntaxError: {e.msg or 'invalid syntax'}")
            return "\n".join(lines) + "\n"
        for fs in traceback.extract_tb(e.__traceback__):
            if fs.filename in self._device_files:
                lines.append(f'  File "{fs.filename}", line {fs.lineno}, in {fs.name}')
        if isinstance(e, OSError) and e.errno is not None and len(e.args) >= 2:
            msg = f"[Errno {e.errno}] {e.strerror}"
        elif len(e.args) == 1:
            msg = str(e.args[0])
        elif e.args:
            msg = repr(e.args)
        else:
            msg = ""
        # CPython turns OSError(2, …) into FileNotFoundError; MicroPython prints OSError.
        name = "OSError" if isinstance(e, OSError) else type(e).__name__
        lines.append(f"{name}: {msg}")
        return "\n".join(lines) + "\n"

    # sandbox -----------------------------------------------------------------------------

    def _make_builtins(self) -> dict[str, Any]:
        b = dict(builtins.__dict__)
        stdout = _Stdout(self)

        def _print(*args: Any, sep: str = " ", end: str = "\n", file: Any = None) -> None:
            (file or stdout).write(sep.join(str(a) for a in args) + end)

        def _open(path: str, mode: str = "r", *args: Any, **kw: Any) -> io.IOBase:
            return self.fs.open(self.fs.abspath(path, self.cwd), mode)

        def _input(prompt: str = "") -> str:
            if prompt:
                stdout.write(prompt)
            return self._input_line(echo=True)

        def _help(what: Any = None) -> None:
            if what != "modules":
                stdout.write("Welcome to MicroPython!\n")
                return
            if self.help_flood:
                while True:
                    stdout.write("x" * 200 + "\n")
                    self._check_interrupt()
            stdout.write(self.help_modules or "")

        b.update(print=_print, open=_open, input=_input, __import__=self._import)
        if self.help_modules is not None or self.help_flood:
            b["help"] = _help
        else:
            b.pop("help", None)
        b.pop("exit", None)
        b.pop("quit", None)
        self._fake_modules = self._make_modules(stdout)
        return b

    def _import(
        self,
        name: str,
        globals: Mapping[str, Any] | None = None,
        locals: Mapping[str, Any] | None = None,
        fromlist: tuple[str, ...] | list[str] | None = (),
        level: int = 0,
    ) -> Any:
        top = name.split(".", 1)[0]
        mod = self._load(top)
        if "." in name:
            for part in name.split(".")[1:]:
                mod_part = getattr(mod, part, None)
                if mod_part is None:
                    raise ImportError(f"no module named '{name}'")
                if fromlist:
                    mod = mod_part
        return mod

    def _load(self, name: str) -> Any:
        if name in self._modules:
            return self._modules[name]
        fake = self._fake_modules.get(name)
        if fake is not None:
            self._modules[name] = fake
            return fake
        for entry in ("", "/lib"):
            for rel, pkg in ((f"{name}.py", False), (f"{name}/__init__.py", True)):
                printed = posixpath.join(entry, rel) if entry else rel
                src = self.fs.get(self.fs.abspath(printed, self.cwd))
                if src is None:
                    continue
                mod = types.ModuleType(name)
                # no __spec__ / __loader__ (both None here): Python 3.15's linecache warns
                # about a spec without a loader when a traceback passes through the module
                mod.__dict__.pop("__spec__", None)
                mod.__dict__.pop("__loader__", None)
                mod.__dict__["__builtins__"] = self._builtins
                mod.__file__ = printed
                if pkg:
                    mod.__path__ = [posixpath.dirname(printed)]  # pyright: ignore[reportAttributeAccessIssue]
                self._modules[name] = mod
                self._device_files.add(printed)
                try:
                    exec(compile(src, printed, "exec", dont_inherit=True), mod.__dict__)
                except BaseException:
                    self._modules.pop(name, None)
                    raise
                return mod
        real = _REAL_MODULES.get(name)
        if real is not None:
            mod = importlib.import_module(real)
            self._modules[name] = mod
            return mod
        raise ImportError(f"no module named '{name}'")

    def _make_modules(self, stdout: _Stdout) -> dict[str, Any]:
        board = self
        fs = self.fs
        mods: dict[str, Any] = {}

        def module(name: str, **attrs: Any) -> types.ModuleType:
            m = types.ModuleType(name)
            m.__dict__.update(attrs)
            mods[name] = m
            return m

        def ap(p: str) -> str:
            return fs.abspath(p, board.cwd)

        uname_t = collections.namedtuple(
            "uname_result", ["sysname", "nodename", "release", "version", "machine"]
        )
        v = ".".join(map(str, self.version))

        def ilistdir(path: str = "") -> Iterator[tuple[str, int, int, int]]:
            p = ap(path or ".")
            for n in fs.listdir(p):
                child = posixpath.join(p, n)
                st = fs.stat(child)
                yield (n, st[0], 0, st[6])

        def chdir(path: str) -> None:
            p = ap(path)
            m = fs._mounted(p)  # pyright: ignore[reportPrivateUsage]
            if m is not None:
                m[0].chdir(m[1])  # the VFS checks it (mpremote's hook does)
                board.cwd = p
                return
            if not fs.is_dir(p):
                raise _oserror(ENOENT)
            board.cwd = p

        def mount(vfs: Any, path: str, *, readonly: bool = False, mkfs: bool = False) -> None:
            mp = ap(path)
            if mp in fs.mounts:
                raise _oserror(EEXIST)
            vfs.mount(readonly, mkfs)
            fs.mounts[mp] = vfs

        def umount(path: str) -> None:
            mp = ap(path)
            vfs = fs.mounts.pop(mp, None)
            if vfs is None:
                raise _oserror(EINVAL)
            vfs.umount()
            if board.cwd == mp or board.cwd.startswith(mp + "/"):
                board.cwd = "/"

        osmod = module(
            "os",
            ilistdir=ilistdir,
            listdir=lambda path="": fs.listdir(ap(path or ".")),
            stat=lambda path: fs.stat(ap(path)),
            mkdir=lambda path: fs.mkdir(ap(path)),
            rmdir=lambda path: fs.rmdir(ap(path)),
            remove=lambda path: fs.remove(ap(path)),
            unlink=lambda path: fs.remove(ap(path)),
            rename=lambda a, b: fs.rename(ap(a), ap(b)),
            getcwd=lambda: board.cwd,
            chdir=chdir,
            mount=mount,
            umount=umount,
            uname=lambda: uname_t(
                self.platform, self.platform, v, f"v{v} on {self.build_date}", self.machine
            ),
            sync=lambda: None,
            sep="/",
        )
        if self.has_statvfs:
            osmod.__dict__["statvfs"] = lambda path: self.statvfs_result
        mods["uos"] = osmod

        class Implementation:
            """``sys.implementation``; ``_machine`` follows ``board.machine`` set after the
            modules were built (a test changes it before connecting)."""

            name = "micropython"
            version = (*self.version, "")

            @property
            def _mpy(self) -> int:
                if board.mpy is None:
                    raise AttributeError("_mpy")
                return board.mpy

            @property
            def _machine(self) -> str:
                return board.machine

        impl = Implementation()

        def print_exception(e: BaseException, file: Any = None) -> None:
            (file or stdout).write(board._format_exc(e))

        def sys_exit(code: Any = 0) -> None:
            raise SystemExit(code)

        mods["sys"] = module(
            "sys",
            implementation=impl,
            version=f"3.4.0; MicroPython v{v} on {self.build_date}",
            platform=self.platform,
            path=["", "/lib"],
            modules=self._modules,
            stdout=stdout,
            stderr=stdout,
            stdin=_Stdin(self),
            argv=[],
            byteorder="little",
            maxsize=2**31 - 1,
            exit=sys_exit,
            print_exception=print_exception,
        )

        t0 = time.monotonic()
        timemod = module(
            "time",
            sleep=lambda s: board._sleep(float(s)),
            sleep_ms=lambda ms: board._sleep(ms / 1000),
            sleep_us=lambda us: board._sleep(us / 1_000_000),
            ticks_ms=lambda: int((time.monotonic() - t0) * 1000) & 0x3FFFFFFF,
            ticks_us=lambda: int((time.monotonic() - t0) * 1_000_000) & 0x3FFFFFFF,
            ticks_cpu=lambda: int((time.monotonic() - t0) * 1_000_000) & 0x3FFFFFFF,
            ticks_diff=lambda a, b: ((a - b + 0x20000000) & 0x3FFFFFFF) - 0x20000000,
            ticks_add=lambda a, d: (a + d) & 0x3FFFFFFF,
            time=lambda: int(time.time()),
            time_ns=time.time_ns,
            localtime=lambda secs=None: time.localtime(secs)[:8],
            gmtime=lambda secs=None: time.gmtime(secs)[:8],
            mktime=lambda t: int(time.mktime((*tuple(t)[:8], -1))),
        )
        mods["utime"] = timemod

        class Poller:
            """``select.poll()`` for stdin only (what mpremote's hook uses)."""

            def register(self, stream: Any, flags: int = 1) -> None:
                pass

            def poll(self, ms: int = -1) -> list[tuple[Any, int]]:
                return [(None, 1)] if board._stdin_wait(ms / 1000) else []  # pyright: ignore[reportPrivateUsage]

            def ipoll(self, ms: int = -1) -> Iterator[tuple[Any, int]]:
                return iter(self.poll(ms))

        module("select", poll=Poller, POLLIN=1, POLLOUT=4)

        class Pin:
            IN, OUT, PULL_UP, PULL_DOWN, OPEN_DRAIN = 0, 1, 1, 2, 2

            def __init__(self, ident: Any, mode: int = -1, pull: int = -1, value: Any = None):
                self.ident = ident
                self._v = 0 if value is None else int(bool(value))

            def value(self, v: Any = None) -> int | None:
                if v is None:
                    return self._v
                self._v = int(bool(v))
                return None

            def on(self) -> None:
                self._v = 1

            def off(self) -> None:
                self._v = 0

            def toggle(self) -> None:
                self._v ^= 1

            def __call__(self, v: Any = None) -> int | None:
                return self.value(v)

        def hard_reset() -> None:
            raise _HardReset

        def soft_reset() -> None:
            raise _SoftReset

        machmod = module(
            "machine",
            reset=hard_reset,
            soft_reset=soft_reset,
            bootloader=hard_reset,
            unique_id=lambda: self.unique_id,
            freq=lambda *a: None if a else 125_000_000,
            reset_cause=lambda: 1,
            idle=lambda: None,
            Pin=Pin,
            PWRON_RESET=1,
            HARD_RESET=2,
            WDT_RESET=3,
            SOFT_RESET=5,
        )
        mods["umachine"] = machmod

        def kbd_intr(c: int) -> None:
            board._kbd_intr = c

        module(
            "micropython",
            const=lambda x: x,
            kbd_intr=kbd_intr,
            mem_info=lambda *a: stdout.write("stack: 0 out of 7936\nGC: total: 233472\n"),
            opt_level=lambda *a: 0,
            schedule=lambda f, arg: f(arg),
            alloc_emergency_exception_buf=lambda n: None,
        )
        gcmod = module(
            "gc",
            collect=lambda: None,
            enable=lambda: None,
            disable=lambda: None,
            mem_free=lambda: 180_000,
            mem_alloc=lambda: 20_000,
            threshold=lambda *a: -1,
        )
        mods["ugc"] = gcmod
        if self.has_hashlib:
            hl = module(
                "hashlib",
                sha256=lambda data=b"": _Sha("sha256", bytes(data)),
                sha1=lambda data=b"": _Sha("sha1", bytes(data)),
            )
            mods["uhashlib"] = hl
        return mods


# ---------------------------------------------------------------------------- TCP server


class FakeDeviceServer:
    """Serves a :class:`FakeBoard` at ``socket://host:port`` (one client at a time)."""

    def __init__(self, board: FakeBoard, host: str = "127.0.0.1", port: int = 0) -> None:
        self.board = board
        self._sock = socket.create_server((host, port))
        self._sock.settimeout(0.2)
        self.host = host
        self.port = int(self._sock.getsockname()[1])
        self._closed = False
        self._clients: list[socket.socket] = []
        self._thread = threading.Thread(target=self._serve, name="fake-board-server", daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"socket://{self.host}:{self.port}"

    def close(self) -> None:
        self._closed = True
        for c in self._clients:
            with contextlib.suppress(OSError):
                c.close()
        with contextlib.suppress(OSError):
            self._sock.close()
        self._thread.join(2)

    def __enter__(self) -> FakeDeviceServer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _serve(self) -> None:
        while not self._closed:
            try:
                client, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                conn = self.board.open(self.url)
            except SerialException:
                client.close()
                continue
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._clients.append(client)
            threading.Thread(target=self._up, args=(client, conn), daemon=True).start()
            threading.Thread(target=self._down, args=(client, conn), daemon=True).start()

    @staticmethod
    def _up(client: socket.socket, conn: FakeSerial) -> None:
        try:
            while True:
                data = client.recv(65536)
                if not data:
                    break
                conn.write(data)
        except OSError, SerialException:
            pass
        finally:
            conn.close()
            with contextlib.suppress(OSError):
                client.close()

    @staticmethod
    def _down(client: socket.socket, conn: FakeSerial) -> None:
        try:
            while conn.is_open:
                data = conn.read_some(0.1)
                if data:
                    client.sendall(data)
        except OSError, SerialException:
            pass
        finally:
            with contextlib.suppress(OSError):
                client.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                client.close()


def main(argv: list[str] | None = None, *, ready: Callable[[str], None] | None = None) -> int:
    """``python tools/fake_mpy_board.py [--port N] [--seed DIR] …`` (calls this)"""
    import argparse

    ap = argparse.ArgumentParser(description="Serve a fake MicroPython board over TCP.")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7777)
    ap.add_argument("--seed", help="local folder copied to the board's filesystem root")
    ap.add_argument("--platform", default="rp2")
    ap.add_argument("--machine", default="Raspberry Pi Pico with RP2040 (fake)")
    ap.add_argument("--no-hashlib", action="store_true")
    ap.add_argument("--no-raw-paste", action="store_true")
    args = ap.parse_args(argv)
    board = FakeBoard(
        platform=args.platform,
        machine=args.machine,
        has_hashlib=not args.no_hashlib,
        raw_paste=not args.no_raw_paste,
    )
    if args.seed:
        board.fs.seed_from(args.seed)
    server = FakeDeviceServer(board, args.host, args.port)
    print(f"fake MicroPython board at {server.url} (Ctrl+C to stop)", flush=True)
    if ready is not None:
        ready(server.url)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
        board.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
