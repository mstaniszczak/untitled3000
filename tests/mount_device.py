"""The board side of the mount protocol for tests: a client that speaks mpremote's hook
protocol (``RemoteCommand`` / ``RemoteFS`` of ``mpremote.transport_serial``) against a
:class:`~untitled3000.services.micropython.mount.MountServer`, over an in-memory wire.

It uses the command numbers of the installed mpremote, so a renumbering fails the tests.
The real hook code (executed by the fake board) is covered in ``test_mpy_mount_session.py``.
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

from untitled3000.services.micropython.mount import SYNC, MountServer, hook_protocol


class Wire:
    """Two byte queues. ``feed`` = what the board wrote (read by the server's ``pull``,
    in the pieces given); ``back`` = what the server wrote to the board."""

    def __init__(self) -> None:
        self.feed: list[bytes] = []
        self.back = bytearray()

    def pull(self, timeout: float) -> bytes:
        return self.feed.pop(0) if self.feed else b""

    def send(self, data: bytes) -> None:
        self.back += data


class Device:
    """The hook's ``RemoteCommand`` + ``RemoteFS`` + ``RemoteFile`` in one small class."""

    def __init__(
        self,
        root: Path,
        *,
        writable: bool = False,
        notes: list[str] | None = None,
        **server_kw: Any,
    ) -> None:
        self.cmd = hook_protocol().commands
        self.wire = Wire()
        self.notes: list[str] = notes if notes is not None else []
        self.server = MountServer(
            root,
            writable=writable,
            pull=self.wire.pull,
            send=self.wire.send,
            notify=self.notes.append,
            **server_kw,
        )
        self.output = bytearray()  # program output that came through the filter

    # --- wire ---------------------------------------------------------------------------

    def request(self, name: str, *params: bytes, chunks: int = 1) -> None:
        """Send ``0x18 cmd params`` (split into ``chunks`` reads, the first one goes through
        ``filter``, the rest arrive via ``pull`` like a slow serial port)."""
        raw = bytes([SYNC, self.cmd[name]]) + b"".join(params)
        size = max(1, -(-len(raw) // chunks))
        pieces = [raw[i : i + size] for i in range(0, len(raw), size)]
        self.wire.feed.extend(pieces[1:])
        self.output += self.server.filter(pieces[0])

    def take(self, n: int) -> bytes:
        out = bytes(self.wire.back[:n])
        del self.wire.back[:n]
        assert len(out) == n, f"the server sent {len(out)} of {n} bytes"
        return out

    def ack(self) -> None:
        assert self.take(1) == bytes([SYNC])

    def s8(self) -> int:
        return struct.unpack("<b", self.take(1))[0]

    def s32(self) -> int:
        return struct.unpack("<i", self.take(4))[0]

    def u32(self) -> int:
        return struct.unpack("<I", self.take(4))[0]

    def blob(self) -> bytes:
        return self.take(self.s32())

    @staticmethod
    def s(text: str) -> bytes:
        b = text.encode()
        return struct.pack("<i", len(b)) + b

    # --- RemoteFS -----------------------------------------------------------------------

    def stat(self, path: str) -> tuple[int, int, int] | int:
        """``(mode, size, mtime)`` or the negative errno."""
        self.request("CMD_STAT", self.s(path))
        self.ack()
        res = self.s8()
        if res < 0:
            return res
        mode, size, _atime, mtime, _ctime = (self.u32() for _ in range(5))
        return mode, size, mtime

    def listdir(self, path: str) -> list[tuple[str, int]] | int:
        self.request("CMD_ILISTDIR_START", self.s(path))
        self.ack()
        res = self.s8()
        if res < 0:
            return res
        out: list[tuple[str, int]] = []
        while True:
            self.request("CMD_ILISTDIR_NEXT")
            self.ack()
            n = self.s32()
            if n == 0:
                return out
            name = self.take(n).decode()
            out.append((name, self.u32()))

    def open(self, path: str, mode: str = "rb") -> int:
        self.request("CMD_OPEN", self.s(path), self.s(mode))
        self.ack()
        return self.s8()

    def close(self, fd: int) -> None:
        self.request("CMD_CLOSE", struct.pack("<b", fd))
        self.ack()

    def read(self, fd: int, n: int = -1, chunks: int = 1) -> bytes:
        self.request("CMD_READ", struct.pack("<b", fd), struct.pack("<i", n), chunks=chunks)
        self.ack()
        return self.blob()

    def readline(self, fd: int) -> bytes:
        self.request("CMD_READLINE", struct.pack("<b", fd))
        self.ack()
        return self.blob()

    def write(self, fd: int, data: bytes) -> int:
        self.request("CMD_WRITE", struct.pack("<b", fd), struct.pack("<i", len(data)) + data)
        self.ack()
        return self.s32()

    def seek(self, fd: int, n: int, whence: int = 0) -> int:
        self.request(
            "CMD_SEEK", struct.pack("<b", fd), struct.pack("<i", n), struct.pack("<b", whence)
        )
        self.ack()
        return self.s32()

    def _status(self, name: str, *paths: str) -> int:
        self.request(name, *(self.s(p) for p in paths))
        self.ack()
        return self.s32()

    def remove(self, path: str) -> int:
        return self._status("CMD_REMOVE", path)

    def rmdir(self, path: str) -> int:
        return self._status("CMD_RMDIR", path)

    def mkdir(self, path: str) -> int:
        return self._status("CMD_MKDIR", path)

    def rename(self, old: str, new: str) -> int:
        return self._status("CMD_RENAME", old, new)

    def read_all(self, path: str, *, step: int = 249) -> bytes:
        """What ``open(path, 'rb')`` + repeated ``readinto`` does on the board."""
        fd = self.open(path)
        assert fd >= 0, fd
        out = bytearray()
        while True:
            part = self.read(fd, step)
            if not part:
                break
            out += part
        self.close(fd)
        return bytes(out)
