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


# ---------------------------------------------------------------------------- device names


@pytest.mark.parametrize(
    "name",
    [
        "CON",
        "nul.txt",
        "AUX.",
        "COM3",
        "com1.log",
        "LPT9",
        "conin$",
        "CONOUT$",
        "a:b",
        "C:x",
        "prn ",
    ],
)
def test_windows_device_names_are_refused(
    root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    assert mount.reserved_name(name)
    monkeypatch.setattr(mount, "_WINDOWS", True)
    dev = Device(root, writable=True)
    assert dev.open("/" + name) == -22
    assert dev.open("/lib/" + name, "w") == -22
    assert dev.stat("/" + name) == -22
    assert dev.listdir("/" + name) == -22
    assert dev.mkdir("/" + name) == -22


def test_ordinary_names_are_not_device_names() -> None:
    for name in ("console.py", "com.py", "COM10", "lpt", "a.b.c", "nul_x", "aux2"):
        assert not mount.reserved_name(name), name


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
def test_a_pipe_is_not_a_file(root: Path) -> None:
    os.mkfifo(root / "pipe")  # type: ignore[attr-defined]
    dev = Device(root, writable=True)
    assert dev.open("/pipe") == -1  # refused before open() could block
    assert dev.stat("/pipe") == -2
    assert ("pipe", 0x8000) not in dev.listdir("/")  # type: ignore[operator]


# ---------------------------------------------------------------------------- deny list


@pytest.fixture
def proj_with_secrets(root: Path) -> Path:
    for d in (".git", ".hg", ".svn", ".githooks", ".untitled", ".vscode", ".idea", "lib/.git"):
        (root / d).mkdir(parents=True, exist_ok=True)
        (root / d / "x").write_text("private")
    (root / ".env").write_text("TOKEN=1")
    (root / "secrets.py").write_text("WIFI = 'x'")
    (root / "build").mkdir()
    (root / "build" / "out.py").write_text("x = 1")
    return root


def test_the_deny_list_hides_and_protects(proj_with_secrets: Path) -> None:
    root = proj_with_secrets
    dev = Device(root, writable=True, secrets=["secrets.py"])
    names = [n for n, _ in dev.listdir("/")]  # type: ignore[misc]
    assert names == ["build", "data.bin", "lib", "main.py"]
    assert [n for n, _ in dev.listdir("/lib")] == ["util.py"]  # type: ignore[misc]
    for hidden in (
        "/.git/x",
        "/.GIT/x",
        "/.git./x",
        "/.Git /x",
        "/.hg/x",
        "/.svn/x",
        "/.githooks/x",
        "/.untitled/x",
        "/.vscode/x",
        "/.idea/x",
        "/lib/.git/x",
        "/.env",
        "/.ENV",
        "/secrets.py",
        "/Secrets.py",
    ):
        assert dev.stat(hidden) == -2, hidden
        assert dev.open(hidden) == -2, hidden
        assert dev.open(hidden, "w") == -1, hidden
        assert dev.remove(hidden) == -1, hidden
        assert dev.rename(hidden, "/free.txt") == -1, hidden
        assert dev.rename("/main.py", hidden) == -1, hidden
    assert dev.listdir("/.git") == -2
    assert dev.mkdir("/.vscode2/../.idea") in (-1,)  # '..' first
    assert dev.mkdir("/.git") == -1
    assert (root / ".git" / "x").read_text() == "private" and (root / "main.py").exists()
    assert not (root / "free.txt").exists()


def test_a_link_to_a_denied_file_is_refused(proj_with_secrets: Path) -> None:
    root = proj_with_secrets
    _symlink(root / "looks_fine", root / ".git")
    dev = Device(root)
    assert dev.open("/looks_fine/x") in (-1, -2)


def test_the_syncs_ignore_rules_apply_to_listings_and_opens(root: Path) -> None:
    from untitled3000.core import mpy_sync

    (root / "build").mkdir()
    (root / "build" / "out.py").write_text("x")
    (root / "debug.log").write_text("log")
    rules = mpy_sync.make_rules(root, ["build/", "*.log"])
    dev = Device(root, excluded=rules.is_ignored)
    assert [n for n, _ in dev.listdir("/")] == ["data.bin", "lib", "main.py"]  # type: ignore[misc]
    assert dev.open("/build/out.py") == -2 and dev.open("/debug.log") == -2
    assert dev.stat("/build") == -2
    assert dev.read_all("/lib/util.py")


# ---------------------------------------------------------------------------- text mode


def test_text_reads_never_split_a_character(root: Path) -> None:
    text = "zażółć gęślą jaźń — łódź\n" * 3
    (root / "pl.txt").write_bytes(text.encode("utf-8"))
    dev = Device(root)
    for step in (1, 2, 3, 5, 100):
        fd = dev.open("/pl.txt", "r")
        out = bytearray()
        while True:
            part = dev.read(fd, step)
            if not part:
                break
            part.decode("utf-8")  # a split character would raise
            assert len(part.decode("utf-8")) <= step
            out += part
        dev.close(fd)
        assert bytes(out) == text.encode("utf-8"), step
    fd = dev.open("/pl.txt", "r")
    assert dev.readline(fd).decode() == "zażółć gęślą jaźń — łódź\n"
    assert dev.read(fd, 1).decode() == "z"
    assert dev.read(fd, -1).decode() == text[25 + 1 :]
    dev.close(fd)
    # binary mode keeps the byte semantics
    fd = dev.open("/pl.txt", "rb")
    assert dev.read(fd, 3) == text.encode()[:3]


def test_complete_prefix() -> None:
    raw = "aż".encode()  # a, 0xC5 0xBC
    assert mount.complete_prefix(raw) == 3 and mount.complete_prefix(raw[:2]) == 1
    assert mount.complete_prefix("—".encode()[:2]) == 0
    assert mount.complete_prefix(b"ok\xff") == 3  # invalid bytes are not waited for


# ---------------------------------------------------------------------------- interrupting, caps


def test_interrupting_leaves_fd_requests_unanswered(root: Path) -> None:
    """No reply: the board's request times out after a second and raises, so even a loop that
    only reads one open file stops (an empty answer would let it spin forever)."""
    dev = Device(root, writable=True)
    fd = dev.open("/data.bin")
    dev.server.interrupting = True
    for name, params in (
        ("CMD_READ", struct.pack("<b", fd) + struct.pack("<i", 10)),
        ("CMD_READLINE", struct.pack("<b", fd)),
        ("CMD_WRITE", struct.pack("<b", fd) + struct.pack("<i", 1) + b"x"),
    ):
        dev.request(name, params)
        dev.ack()
        assert not dev.wire.back, name
    dev.server.interrupting = False
    assert dev.read(fd, 4) == (root / "data.bin").read_bytes()[:4]  # the stream stayed in step


def test_total_bytes_written_are_capped(root: Path) -> None:
    dev = Device(root, writable=True, max_write_bytes=10)
    fd = dev.open("/a.txt", "w")
    assert dev.write(fd, b"123456") == 6
    assert dev.write(fd, b"123456") == 0
    assert dev.write(fd, b"1234") == 4
    assert any("MiB" in n or "wrote more" in n for n in dev.notes)


def test_listing_types_come_from_lstat(root: Path) -> None:
    if sys.platform == "win32":
        pytest.skip("lstat of a junction is not a link type")
    outside = root.parent / "elsewhere"
    outside.mkdir()
    _symlink(root / "out_dir", outside)
    dev = Device(root)
    assert ("out_dir", 0x8000) in dev.listdir("/")  # type: ignore[operator]


# ---------------------------------------------------------------------------- review round 3


def test_a_folder_cannot_be_renamed_around_the_deny_list(root: Path) -> None:
    (root / "conf").mkdir()
    (root / "conf" / "secrets.py").write_text("PW = 1")
    (root / "conf" / "app.py").write_text("x = 1")
    (root / "sub").mkdir()
    (root / "sub" / "keep.key").write_text("k")
    from untitled3000.core import mpy_sync

    rules = mpy_sync.make_rules(root, ["/sub/keep.key"])
    dev = Device(root, writable=True, secrets=["conf/secrets.py"], excluded=rules.is_ignored)
    assert dev.rename("/conf", "/c2") == -1
    assert dev.rename("/sub", "/s2") == -1
    assert dev.rename("/lib", "/lib2") == -1  # any folder: files only
    assert dev.rename("/main.py", "/lib") == -1
    assert (root / "conf" / "secrets.py").exists() and (root / "sub").is_dir()
    assert dev.open("/c2/secrets.py") == -2 and dev.open("/s2/keep.key") == -2
    assert dev.rename("/conf/app.py", "/conf/app2.py") == 0  # files still move
    assert dev.rename("/conf/app2.py", "/conf/secrets.py") == -1  # … but not onto a denied name
    assert dev.rmdir("/conf") in (-39, -41, -1, -13, -17, -5)  # not empty: the OS refuses
    assert (root / "conf" / "secrets.py").read_text() == "PW = 1"


@pytest.mark.parametrize(
    "name", [".gitignore", ".ignore", ".rgignore", ".GitIgnore", ".gitignore."]
)
def test_ignore_files_can_be_read_but_not_changed(root: Path, name: str) -> None:
    (root / ".gitignore").write_text("*.key\n")
    (root / "lib" / ".gitignore").write_text("x\n")
    dev = Device(root, writable=True)
    for path in (f"/{name}", f"/lib/{name}"):
        assert dev.open(path, "w") == -1
        assert dev.open(path, "a") == -1
        assert dev.remove(path) == -1
        assert dev.rename("/main.py", path) == -1
        assert dev.rename(path, "/moved") == -1
    assert dev.mkdir(f"/{name}") == -1
    assert (root / ".gitignore").read_bytes().strip() == b"*.key"
    assert (root / "lib" / ".gitignore").exists() and not (root / "moved").exists()
    if name == ".gitignore":
        assert dev.read_all("/.gitignore") == (root / ".gitignore").read_bytes()  # reading is fine


def test_a_link_to_a_folder_does_not_leak_denied_names(root: Path) -> None:
    (root / "vault").mkdir()
    (root / "vault" / "secrets.py").write_text("PW = 1")
    (root / "vault" / "ok.py").write_text("x = 1")
    _symlink(root / "alias", root / "vault")
    dev = Device(root, secrets=["vault/secrets.py"])
    assert [n for n, _ in dev.listdir("/vault")] == ["ok.py"]  # type: ignore[misc]
    assert [n for n, _ in dev.listdir("/alias")] == ["ok.py"]  # type: ignore[misc]
    assert dev.open("/alias/secrets.py") == -2


def test_superscript_device_names() -> None:
    assert mount.reserved_name("COM¹") and mount.reserved_name("lpt².txt")
    assert not mount.reserved_name("COM¹0")
