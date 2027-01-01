"""The mount server (``services/micropython/mount.py``) against a protocol harness that plays
the board's side of mpremote's hook (``tests/mount_device.py``); no board, no session."""

from __future__ import annotations

import os
import re
import struct
import subprocess
import sys
from pathlib import Path

import pytest
from tests.mount_device import Device

from untitled3000.services.micropython import mount
from untitled3000.services.micropython.mount import SYNC, hook_protocol

# ---------------------------------------------------------------------------- pin mpremote


def test_pin_the_protocol_we_rely_on() -> None:
    """A newer mpremote that changes the hook fails here, not on a board."""
    proto = hook_protocol()
    assert proto.commands == {
        "CMD_STAT": 1,
        "CMD_ILISTDIR_START": 2,
        "CMD_ILISTDIR_NEXT": 3,
        "CMD_OPEN": 4,
        "CMD_CLOSE": 5,
        "CMD_READ": 6,
        "CMD_READLINE": 7,
        "CMD_WRITE": 8,
        "CMD_SEEK": 9,
        "CMD_REMOVE": 10,
        "CMD_RENAME": 11,
        "CMD_MKDIR": 12,
        "CMD_RMDIR": 13,
    }
    assert proto.mount_point == "/remote"
    code = proto.code
    assert "RemoteFS" in code and "def __mount()" in code
    assert f"os.mount(RemoteFS(RemoteCommand()), '{proto.mount_point}')" in code
    assert "os.chdir('/remote')" in code
    # the sync byte the board sends and waits for, and that a request is sync + command
    assert "b4[0] = 0x18" in code and "== 0x18" in code
    assert SYNC == 0x18
    # the command numbers are substituted into the code, none is left by name
    assert not re.search(r"CMD_[A-Z_]+", code)
    assert "os.umount" not in code  # we unmount ourselves (session.unmount)


def test_the_hook_is_not_copied_into_our_sources() -> None:
    here = Path(mount.__file__).read_text(encoding="utf-8")
    assert "class RemoteFS" not in here and "os.mount(" not in here


# ---------------------------------------------------------------------------- reading


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    (r / "lib").mkdir(parents=True)
    (r / "main.py").write_bytes(b"import lib.util\nprint('hi')\n")
    (r / "lib" / "util.py").write_bytes(b"X = 1\n")
    (r / "data.bin").write_bytes(bytes(range(256)) * 4)
    return r


def test_stat_file_dir_and_missing(root: Path) -> None:
    dev = Device(root)
    mode, size, _ = dev.stat("/main.py")  # type: ignore[misc]
    assert mode & 0x8000 and size == len(b"import lib.util\nprint('hi')\n")
    mode, _, _ = dev.stat("/lib")  # type: ignore[misc]
    assert mode & 0x4000
    assert dev.stat("/") != -2 and isinstance(dev.stat("/"), tuple)
    assert dev.stat("/nope.py") == -2


def test_listdir_sorted_with_types(root: Path) -> None:
    dev = Device(root)
    assert dev.listdir("/") == [("data.bin", 0x8000), ("lib", 0x4000), ("main.py", 0x8000)]
    assert dev.listdir("/lib") == [("util.py", 0x8000)]
    assert dev.listdir("/nope") == -2


def test_read_in_chunks_and_all_at_once(root: Path) -> None:
    dev = Device(root)
    expect = (root / "data.bin").read_bytes()
    assert dev.read_all("/data.bin") == expect
    fd = dev.open("/data.bin")
    assert dev.read(fd, -1) == expect
    assert dev.read(fd, 10) == b""  # at the end
    assert dev.seek(fd, 5) == 5
    assert dev.read(fd, 3) == expect[5:8]
    dev.close(fd)
    fd = dev.open("/main.py", "r")
    assert dev.readline(fd) == b"import lib.util\n"
    assert dev.readline(fd) == b"print('hi')\n"
    assert dev.readline(fd) == b""
    dev.close(fd)


def test_requests_split_over_several_reads(root: Path) -> None:
    """A serial port delivers a request in pieces; the server waits for the rest."""
    dev = Device(root)
    fd = dev.open("/main.py")
    data = dev.read(fd, 1000, chunks=5)
    assert data == (root / "main.py").read_bytes()


def test_open_errors_and_fd_reuse(root: Path) -> None:
    dev = Device(root)
    assert dev.open("/nope.py") == -2
    assert dev.open("/lib") in (-13, -21)  # a directory (EACCES on Windows, EISDIR on Linux)
    assert dev.open("/main.py", "rz") == -22
    a = dev.open("/main.py")
    b = dev.open("/lib/util.py")
    assert (a, b) == (0, 1)
    dev.close(a)
    assert dev.open("/data.bin") == 0  # the freed slot is used again


def test_too_many_open_files(root: Path) -> None:
    dev = Device(root)
    fds = [dev.open("/main.py") for _ in range(mount.MAX_OPEN_FILES)]
    assert fds == list(range(mount.MAX_OPEN_FILES))
    assert dev.open("/main.py") == -24


def test_huge_file_is_not_served(root: Path) -> None:
    (root / "big.bin").write_bytes(b"x" * 5000)
    dev = Device(root, max_file_bytes=4096)
    assert dev.open("/big.bin") == -27
    assert any("larger than" in n for n in dev.notes)
    assert dev.read_all("/data.bin")  # smaller files still work


def test_interleaved_program_output_and_requests(root: Path) -> None:
    """Program output around (and between) requests comes out untouched."""
    dev = Device(root)
    raw = b"hello " + bytes([SYNC, dev.cmd["CMD_STAT"]]) + dev.s("/main.py") + b" world\r\n"
    out = dev.server.filter(raw)
    assert out == b"hello  world\r\n"
    dev.ack()
    assert dev.s8() == 0
    for _ in range(5):
        dev.u32()
    assert dev.server.requests == 1
    assert dev.server.filter(b"plain output") == b"plain output"


def test_two_requests_in_one_read(root: Path) -> None:
    dev = Device(root)
    raw = (
        bytes([SYNC, dev.cmd["CMD_STAT"]])
        + dev.s("/nope")
        + bytes([SYNC, dev.cmd["CMD_STAT"]])
        + dev.s("/main.py")
    )
    assert dev.server.filter(raw) == b""
    dev.ack()
    assert dev.s8() == -2
    dev.ack()
    assert dev.s8() == 0


def test_a_silent_board_abandons_the_request(root: Path) -> None:
    """Parameters that never come: the request is dropped, later output still flows."""
    dev = Device(root, read_timeout=0.05)
    out = dev.server.filter(bytes([SYNC, dev.cmd["CMD_STAT"]]) + struct.pack("<i", 50))
    assert out == b""
    assert dev.server.filter(b"after") == b"after"


def test_stop_abandons_a_request(root: Path) -> None:
    dev = Device(root, stopped=lambda: True)
    assert dev.server.filter(bytes([SYNC, dev.cmd["CMD_STAT"]])) == b""


def test_unknown_request_is_reported_once(root: Path) -> None:
    dev = Device(root)
    dev.server.filter(bytes([SYNC, 99]))
    dev.server.filter(bytes([SYNC, 99]))
    assert len([n for n in dev.notes if "unknown request" in n]) == 1


# ---------------------------------------------------------------------------- read-only


def test_read_only_refuses_every_change(root: Path) -> None:
    dev = Device(root)
    assert dev.open("/new.txt", "w") == -30
    assert dev.open("/main.py", "r+") == -30
    assert dev.open("/main.py", "ab") == -30
    assert dev.remove("/main.py") == -30
    assert dev.rename("/main.py", "/m.py") == -30
    assert dev.mkdir("/d") == -30
    assert dev.rmdir("/lib") == -30
    assert sorted(p.name for p in root.iterdir()) == ["data.bin", "lib", "main.py"]
    assert dev.read_all("/main.py")  # reading is fine


# ---------------------------------------------------------------------------- writable


def test_writable_creates_changes_and_deletes_inside_the_folder(root: Path) -> None:
    dev = Device(root, writable=True)
    fd = dev.open("/out.txt", "w")
    assert fd >= 0
    assert dev.write(fd, b"abc") == 3
    assert dev.write(fd, b"def") == 3
    dev.close(fd)
    assert (root / "out.txt").read_bytes() == b"abcdef"
    fd = dev.open("/out.txt", "a")
    dev.write(fd, b"!")
    dev.close(fd)
    assert (root / "out.txt").read_bytes() == b"abcdef!"
    assert dev.mkdir("/sub") == 0
    assert dev.mkdir("/sub") == -17
    assert dev.rename("/out.txt", "/sub/out.txt") == 0
    assert (root / "sub" / "out.txt").exists()
    assert dev.remove("/sub/out.txt") == 0
    assert dev.rmdir("/sub") == 0
    assert dev.remove("/gone") == -2


def test_writable_keeps_the_root_and_the_size_cap(root: Path) -> None:
    dev = Device(root, writable=True, max_file_bytes=10)
    assert dev.rmdir("/") == -1 and dev.remove("") == -1 and dev.rename("/", "/x") == -1
    fd = dev.open("/w.txt", "w")
    assert dev.write(fd, b"12345678") == 8
    assert dev.write(fd, b"12345678") == 0  # beyond the cap: a short write
    dev.close(fd)
    assert (root / "w.txt").read_bytes() == b"12345678"


# ---------------------------------------------------------------------------- escapes


def test_dotdot_is_refused_and_reported_once(root: Path) -> None:
    (root.parent / "secret.txt").write_text("s")
    dev = Device(root)
    for _ in range(3):
        assert dev.open("/../secret.txt") == -1
    assert dev.stat("/lib/../../secret.txt") == -1
    assert dev.listdir("/..") == -1
    assert len([n for n in dev.notes if "'/../secret.txt'" in n]) == 1
    assert dev.server.denied[0] == "/../secret.txt"


def test_dotdot_is_refused_when_writable_too(root: Path) -> None:
    dev = Device(root, writable=True)
    assert dev.open("/../evil.txt", "w") == -1
    assert dev.mkdir("/../evil") == -1
    assert dev.rename("/main.py", "/../main.py") == -1
    assert dev.remove("/../proj/main.py") == -1
    assert not (root.parent / "evil.txt").exists() and (root / "main.py").exists()


def _symlink(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except OSError, NotImplementedError:
        if sys.platform == "win32" and target.is_dir():  # a junction needs no privilege
            done = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                check=False,
            )
            if done.returncode == 0:
                return
        if sys.platform == "win32":
            pytest.skip("symlinks need a privilege on this Windows")
        raise


def test_a_symlink_out_of_the_root_is_refused(root: Path) -> None:
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / "s.txt").write_text("secret")
    _symlink(root / "out_dir", outside)
    dev = Device(root, writable=True)
    assert dev.open("/out_dir/s.txt") == -1
    assert dev.listdir("/out_dir") == -1
    assert dev.stat("/out_dir") == -1
    assert dev.open("/out_dir/new.txt", "w") == -1
    assert (outside / "s.txt").read_text() == "secret" and not (outside / "new.txt").exists()
    assert any("link" in n for n in dev.notes)


def test_a_file_symlink_out_of_the_root_is_refused(root: Path) -> None:
    (root.parent / "s2.txt").write_text("secret")
    try:
        os.symlink(root.parent / "s2.txt", root / "out_file.txt")
    except OSError, NotImplementedError:
        pytest.skip("file symlinks need a privilege on this Windows")
    dev = Device(root, writable=True)
    assert dev.open("/out_file.txt") == -1
    assert dev.remove("/out_file.txt") == -1
    assert (root.parent / "s2.txt").exists()


def test_a_link_inside_the_root_works(root: Path) -> None:
    _symlink(root / "libs", root / "lib")
    dev = Device(root)
    assert dev.read_all("/libs/util.py") == (root / "lib" / "util.py").read_bytes()


def test_bad_paths(root: Path) -> None:
    dev = Device(root)
    assert dev.open("/a\0b") == -22
    assert dev.open("/" + "x" * 2000) == -36
    assert dev.open("lib/util.py") >= 0  # without the leading slash
    assert dev.open("/./lib//util.py") >= 0


def test_errno_mapping() -> None:
    assert mount.board_errno(FileNotFoundError()) == 2
    assert mount.board_errno(PermissionError()) == 13
    assert mount.board_errno(FileExistsError()) == 17
    assert mount.board_errno(OSError()) == 5
    import errno

    assert mount.board_errno(OSError(errno.ENOTEMPTY, "x")) == 39


def test_close_releases_open_files(root: Path) -> None:
    dev = Device(root, writable=True)
    fd = dev.open("/held.txt", "w")
    dev.write(fd, b"x")
    dev.server.close()
    (root / "held.txt").unlink()  # impossible on Windows while the handle is open


# ---------------------------------------------------------------------------- the reader


class _ScriptLink:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.written = bytearray()

    def read_some(self, timeout: float) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""

    def write(self, data: bytes, /) -> None:
        self.written += data

    def close(self) -> None:
        pass


def test_the_reader_takes_requests_out_of_the_output(root: Path) -> None:
    from untitled3000.services.micropython.mount import MountServer
    from untitled3000.services.micropython.rawrepl import RawRepl

    dev = Device(root)
    request = bytes([SYNC, dev.cmd["CMD_STAT"]]) + dev.s("/main.py")
    # program output, a request split over two reads, more output
    link = _ScriptLink([b"one\r\n" + request[:5], request[5:] + b"two\r\n", b"three\r\n"])
    repl = RawRepl(link)
    repl.mount = MountServer(root, pull=link.read_some, send=repl.write)
    while link.chunks:
        repl.fill(0)
    assert bytes(repl.buf) == b"one\r\ntwo\r\nthree\r\n"
    assert bytes(link.written[:1]) == bytes([SYNC]) and len(link.written) == 1 + 1 + 20
    # without a mount the same bytes are plain output
    plain = RawRepl(_ScriptLink([b"a" + bytes([SYNC]) + b"b"]))
    plain.fill(0)
    assert bytes(plain.buf) == b"a\x18b"


def test_requests_are_refused_while_the_board_is_interrupted(root: Path) -> None:
    dev = Device(root)
    dev.server.interrupting = True
    assert dev.open("/main.py") == -5
    dev.server.interrupting = False
    assert dev.open("/main.py") == 0
