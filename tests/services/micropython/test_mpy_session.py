"""DeviceSession against the fake board: REPL streaming, serialisation, run, filesystem,
sync, resets and disconnects."""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from pathlib import Path

import pytest
from mpy_helpers import Recorder, make_session, run
from tests.fake_micropython import FakeBoard, FakeDeviceServer

from untitled3000.core import mpy_sync
from untitled3000.core.mpy_paths import DevicePathMapper
from untitled3000.services.micropython import (
    BusyEvent,
    ConnectionStateEvent,
    DeviceDisconnected,
    DeviceSession,
    DeviceTimeout,
    NotConnected,
    PortError,
    RemoteOSError,
    SyncResult,
    TransferProgressEvent,
    ports,
    rawrepl,
)


def states(rec: Recorder) -> list[str]:
    return [e.state for e in rec.of(ConnectionStateEvent)]


# ---------------------------------------------------------------------------- connection


def test_connect_probes_and_shows_banner(board: FakeBoard) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        info = await s.connect()
        assert info is not None and info.platform == "rp2" and s.info == info
        assert s.connected and s.state == "connected"
        await rec.wait_for(lambda: 'Type "help()"' in rec.text("repl"))
        assert rec.text("repl").startswith("MicroPython v1.24.0")
        assert rec.text("repl").endswith(">>> ")
        assert await s.connect() is info  # already connected
        await s.disconnect()
        await s.disconnect()  # idempotent
        assert not s.connected

    run(main())
    assert states(rec) == ["connecting", "connected", "disconnected"]
    assert len(rec.threads) == 1  # the sink always runs on the loop thread
    assert threading.get_ident() not in rec.threads or len(rec.threads) == 1


def test_connect_without_interrupt_attaches_silently(tmp_path: Path) -> None:
    rec = Recorder()
    with FakeBoard(files={"/main.py": "import time\nwhile True:\n    time.sleep(0.01)\n"}) as b:

        async def main() -> None:
            s = make_session(b, rec, interrupt_on_connect=False)
            assert await s.connect() is None
            await asyncio.sleep(0.1)
            assert b.executed == []  # nothing ran in the raw REPL: main.py undisturbed
            s.interrupt()  # Ctrl+C to the REPL
            await rec.wait_for(lambda: "KeyboardInterrupt" in rec.text("repl"))
            await s.disconnect()

        run(main())


def test_connect_errors(board: FakeBoard, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rawrepl, "ENTER_TIMEOUT", 0.2)
    rec = Recorder()

    class Silent:
        def read_some(self, timeout: float) -> bytes:
            time.sleep(min(timeout, 0.01))
            return b""

        def write(self, data: bytes) -> None:
            pass

        def close(self) -> None:
            pass

    async def main() -> None:
        def missing() -> Silent:
            raise OSError("could not open port 'COM99'")

        s = DeviceSession("COM99", sink=rec, link_factory=missing)
        with pytest.raises(PortError):
            await s.connect()
        assert s.state == "disconnected"
        s2 = DeviceSession("COM98", sink=rec, link_factory=Silent)
        with pytest.raises(DeviceTimeout):
            await s2.connect()
        assert not s2.connected
        with pytest.raises(NotConnected):
            await s2.listdir("/")

    run(main(), timeout=60)
    assert rec.of(ConnectionStateEvent)[-1].state == "disconnected"


def test_port_names_fake_registry_and_socket(board: FakeBoard) -> None:
    unregister = ports.register_fake("unit", board)

    async def main() -> None:
        s = DeviceSession("fake:unit")
        assert (await s.connect()) is not None
        assert [e.name for e in await s.listdir("/")] == ["lib", "main.py"]
        await s.disconnect()
        with FakeBoard() as b2, FakeDeviceServer(b2) as srv:
            s2 = DeviceSession(srv.url)
            info = await s2.connect()
            assert info is not None and s2.resolved_port == srv.url
            await s2.write_file("/over_tcp.txt", b"tcp")
            assert b2.fs.get("/over_tcp.txt") == b"tcp"
            await s2.disconnect()

    try:
        run(main())
        assert any(p.device == "fake:unit" for p in ports.list_ports())
    finally:
        unregister()
    assert not any(p.device == "fake:unit" for p in ports.list_ports())


# ---------------------------------------------------------------------------- REPL


def test_repl_streaming_and_ctrl_c(board: FakeBoard) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        s.repl_write("6*7\r")
        await rec.wait_for(lambda: "42\r\n>>> " in rec.text("repl"))
        s.repl_write("import time\r")
        s.repl_write("while True: time.sleep(0.01)\r\r")
        await asyncio.sleep(0.15)
        s.repl_write("\x03")
        await rec.wait_for(lambda: "KeyboardInterrupt" in rec.text("repl"))
        s.repl_write(b"\x05print('pasted')\r\x04")
        await rec.wait_for(lambda: "pasted\r\n" in rec.text("repl"))
        s.repl_write("print('zażółć gęślą jaźń')\r")
        await rec.wait_for(lambda: "zażółć gęślą jaźń\r\n" in rec.text("repl"))
        await s.disconnect()

    run(main())
    assert "�" not in rec.text("repl")
    assert "raw REPL" not in rec.text("repl")  # protocol traffic never leaks into the REPL


class OneByteLink:
    """Delivers the board's output one byte per read: UTF-8 characters arrive split."""

    def __init__(self, inner: object) -> None:
        self.inner = inner
        self.pending = bytearray()

    def read_some(self, timeout: float) -> bytes:
        if not self.pending:
            self.pending += self.inner.read_some(timeout)  # pyright: ignore[reportAttributeAccessIssue]
        if not self.pending:
            return b""
        b = bytes(self.pending[:1])
        del self.pending[:1]
        return b

    def write(self, data: bytes) -> None:
        self.inner.write(data)  # pyright: ignore[reportAttributeAccessIssue]

    def close(self) -> None:
        self.inner.close()  # pyright: ignore[reportAttributeAccessIssue]


def test_incremental_utf8_decoding(board: FakeBoard) -> None:
    rec = Recorder()

    async def main() -> None:
        s = DeviceSession("fake", sink=rec, link_factory=lambda: OneByteLink(board.open()))
        await s.connect()
        s.repl_write("print('ąęłńóśźż€😀')\r")
        await rec.wait_for(lambda: "ąęłńóśźż€😀\r\n>>> " in rec.text("repl"), timeout=10)
        r = await s.run("print('żółw 🐢')\n")
        assert r.stdout == "żółw 🐢\r\n"
        await s.disconnect()

    run(main())
    assert "�" not in rec.text()
    assert rec.text("stdout") == "żółw 🐢\r\n"


def test_operations_are_serialised_with_the_repl(board: FakeBoard) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        n_before = len(rec.text("repl"))
        # many concurrent operations + REPL typing at the same time
        results = await asyncio.gather(
            *(s.write_file(f"/f{i}.txt", str(i).encode() * 300) for i in range(5)),
            *(s.listdir("/") for _ in range(5)),
            s.eval("2**10"),
        )
        assert results[-1] == 1024
        for i in range(5):
            assert board.fs.get(f"/f{i}.txt") == str(i).encode() * 300
        busy = [e for e in rec.of(BusyEvent)]
        # strictly alternating busy/idle: one operation at a time
        assert [e.busy for e in busy] == [True, False] * (len(busy) // 2)
        s.repl_write("print('after')\r")
        await rec.wait_for(lambda: "after\r\n>>> " in rec.text("repl"))
        assert "raw REPL" not in rec.text("repl")[n_before:]
        await s.disconnect()

    run(main())


def test_repl_input_is_held_during_an_operation(board: FakeBoard) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        task = asyncio.create_task(s.write_file("/big.bin", b"x" * 100_000))
        await rec.wait_for(lambda: s.busy)
        s.repl_write("print('typed while busy')\r")
        await asyncio.sleep(0.05)
        assert "typed" not in rec.text("repl")
        await task
        await rec.wait_for(lambda: "typed while busy\r\n>>> " in rec.text("repl"))
        await s.disconnect()

    run(main())


def test_fresh_prompt_after_an_operation(board: FakeBoard) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        await rec.wait_for(lambda: rec.text("repl").endswith(">>> "))
        s.repl_write("print('x')\r")
        await rec.wait_for(lambda: rec.text("repl").endswith("x\r\n>>> "))
        await s.listdir("/")
        assert rec.text("repl").endswith("x\r\n>>> \r\n>>> ")  # REPL had output → new prompt
        await s.listdir("/")
        await s.listdir("/")
        assert rec.text("repl").endswith("x\r\n>>> \r\n>>> ")  # no output since → no prompt spam
        await s.disconnect()

    run(main())


# ---------------------------------------------------------------------------- run


def test_run_streams_output_and_maps_traceback(board: FakeBoard, tmp_path: Path) -> None:
    rec = Recorder()
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "sensor.py").write_bytes(b"def read(x):\n    return 10 // x\n")
    script = tmp_path / "app.py"
    script.write_bytes(b"import sensor\nprint('reading')\nprint(sensor.read(0))\n")

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        r = await s.run(
            script.read_text(), local_path=script, mapper=DevicePathMapper(tmp_path, "/")
        )
        assert r.stdout == "reading\r\n"
        assert not r.ok and not r.interrupted
        assert r.traceback is not None
        assert r.traceback.exc_type == "ZeroDivisionError"
        frames = [(f.file, f.line, f.local_path) for f in r.traceback.frames]
        assert frames == [
            ("<stdin>", 3, script),
            ("/lib/sensor.py", 2, tmp_path / "lib" / "sensor.py"),
        ]
        assert r.traceback.location is not None
        assert r.traceback.location.local_path == tmp_path / "lib" / "sensor.py"
        assert r.local_path == script
        ok = await s.run(b"\xef\xbb\xbfprint('bom and crlf')\r\nprint(2)\r\n")
        assert ok.ok and ok.stdout == "bom and crlf\r\n2\r\n" and ok.traceback is None
        await s.disconnect()

    run(main())
    assert "reading\r\n" in rec.text("stdout")
    assert "ZeroDivisionError" in rec.text("stderr")


def test_run_interrupt_timeout_and_cancel(board: FakeBoard) -> None:
    rec = Recorder()
    loop_src = "import time\nprint('tick')\nwhile True:\n    time.sleep(0.01)\n"

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        task = asyncio.create_task(s.run(loop_src))
        await rec.wait_for(lambda: "tick" in rec.text("stdout"))
        s.interrupt()
        r = await task
        assert r.interrupted and not r.timed_out
        assert r.traceback is not None and r.traceback.exc_type == "KeyboardInterrupt"

        r = await s.run("while True:\n    pass\n", timeout=0.2)
        assert r.interrupted and r.timed_out

        task = asyncio.create_task(s.run(loop_src))
        await rec.wait_for(lambda: rec.text("stdout").count("tick") == 2)
        s.repl_write("\x03")  # Ctrl+C typed into the REPL pane stops the run too
        assert (await task).interrupted

        task = asyncio.create_task(s.run(loop_src))
        await rec.wait_for(lambda: rec.text("stdout").count("tick") == 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await s.eval("'usable'") == "usable"
        await s.disconnect()

    run(main())


def test_run_stdin_and_soft_reset_before(board: FakeBoard) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        await s.exec("leftover = 1")
        task = asyncio.create_task(
            s.run("name = input('name? ')\nprint('hello', name)\n", soft_reset=True)
        )
        await rec.wait_for(lambda: "name? " in rec.text("stdout"))
        s.repl_write("Marta\r")
        r = await task
        assert "hello Marta" in r.stdout
        res = await s.exec("print(leftover)")
        assert b"NameError" in res.stderr  # the soft reset cleared it
        await s.disconnect()

    run(main())


# ---------------------------------------------------------------------------- filesystem


def test_filesystem_round_trip(board: FakeBoard, tmp_path: Path) -> None:
    rec = Recorder()
    blob = bytes(range(256)) * 40 + b"\x03\x04\x05\x01\x02"

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        await s.write_file("/data/sub/zażółć.bin", blob)  # parents created
        assert board.fs.get("/data/sub/zażółć.bin") == blob
        assert await s.read_file("/data/sub/zażółć.bin") == blob
        entries = await s.listdir("/data/sub")
        assert [(e.name, e.size, e.is_dir) for e in entries] == [("zażółć.bin", len(blob), False)]
        root = await s.listdir("/")
        assert [e.name for e in root] == ["data", "lib", "main.py"]  # dirs first
        st = await s.stat("/data")
        assert st is not None and st.is_dir
        assert await s.stat("/nope") is None
        await s.mkdir("/a/b/c", parents=True)
        await s.rename("/data/sub/zażółć.bin", "/a/b/c/moved.bin")
        local = tmp_path / "down.bin"
        await s.download("/a/b/c/moved.bin", local)
        assert local.read_bytes() == blob
        (tmp_path / "up.py").write_bytes(b"print('up')\n")
        await s.upload(tmp_path / "up.py", "/up.py")
        assert board.fs.get("/up.py") == b"print('up')\n"
        walked = [e.path for e in await s.walk("/a")]
        assert walked == ["/a/b", "/a/b/c", "/a/b/c/moved.bin"]
        await s.remove("/a", recursive=True)
        assert await s.stat("/a") is None
        with pytest.raises(RemoteOSError) as ei:
            await s.remove("/missing.py")
        assert ei.value.not_found
        hashes = await s.hash_files(["/up.py"])
        assert hashes == {"/up.py": hashlib.sha256(b"print('up')\n").digest()}
        await s.disconnect()

    run(main())
    prog = rec.of(TransferProgressEvent)
    up = [p for p in prog if p.operation == "upload" and p.path.endswith(".bin")]
    assert up[0].done == 0 and up[-1].done == up[-1].total == len(blob)
    assert any(p.operation == "download" and p.done == len(blob) for p in prog)


def test_cancel_upload_keeps_board_usable(board: FakeBoard) -> None:
    async def main() -> None:
        s = make_session(board)
        await s.connect()
        board.fs.put("/big.bin", b"old")
        task = asyncio.create_task(s.write_file("/big.bin", b"x" * 400_000))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # the next operation queues behind the clean-up (interrupt, close and remove the
        # partial copy): the old file is untouched (it used to be cut to the part sent)
        assert [e.name for e in await s.listdir("/")] == ["lib", "big.bin", "main.py"]
        assert board.fs.get("/big.bin") == b"old"
        # a complete upload replaces it
        await s.write_file("/big.bin", b"new" * 1000)
        assert board.fs.get("/big.bin") == b"new" * 1000
        assert [e.name for e in await s.listdir("/")] == ["lib", "big.bin", "main.py"]
        await s.disconnect()

    run(main())


# ---------------------------------------------------------------------------- sync


def _project(root: Path) -> None:
    files = {
        "main.py": "print('main v2')\n",
        "lib/sensor.py": "def read(x):\n    return 10 // x\n",  # same as on the board
        "lib/new.py": "X = 1\n",
        "notes.md": "local only, excluded\n",
        ".gitignore": "build/\n",
        "build/fw.bin": "ignored\n",
    }
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode())


def test_sync_plan_apply_and_noop(board: FakeBoard, tmp_path: Path) -> None:
    _project(tmp_path)
    board.fs.put("/old.py", "remote only\n")
    board.fs.put("/data/log.txt", "keep me\n")
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        excludes = ["*.md", "data/"]
        plan = await s.plan_sync(tmp_path, excludes=excludes)
        by = {i.rel: i.action for i in plan.items}
        assert by == {
            ".gitignore": "upload",
            "lib/new.py": "upload",
            "lib/sensor.py": "unchanged",
            "main.py": "upload",
            "old.py": "keep",
        }
        assert plan.compare == "sha256"
        assert plan.excluded_remote == ("data/log.txt",)
        assert board.fs.get("/main.py") == b"print('main ran')\n"  # dry run changed nothing
        result = await s.apply_sync(plan)
        assert result.ok and sorted(result.uploaded) == [".gitignore", "lib/new.py", "main.py"]
        assert board.fs.get("/main.py") == b"print('main v2')\n"
        assert board.fs.get("/lib/new.py") == b"X = 1\n"
        again = await s.plan_sync(tmp_path, excludes=excludes)
        assert again.is_noop
        deleting = await s.plan_sync(tmp_path, excludes=excludes, delete_remote=True)
        assert [i.rel for i in deleting.deletes] == ["old.py"]
        result = await s.apply_sync(deleting)
        assert result.deleted == ("old.py",)
        assert board.fs.get("/old.py") is None
        assert board.fs.get("/data/log.txt") == b"keep me\n"  # excluded: never deleted
        await s.disconnect()

    run(main())
    assert any(isinstance(e, TransferProgressEvent) and e.operation == "sync" for e in rec.events)


def test_sync_into_missing_device_root_and_without_hashlib(tmp_path: Path) -> None:
    _project(tmp_path)
    with FakeBoard(
        has_hashlib=False, files={"/app/lib/sensor.py": "def read(x):\n    return 1\n"}
    ) as b:

        async def main() -> None:
            s = make_session(b)
            await s.connect()
            plan = await s.plan_sync(tmp_path, device_root="/app", excludes=["*.md"])
            assert plan.compare == "size"
            by = {i.rel: (i.action, i.reason) for i in plan.items}
            # same size, different content: cannot tell without hashlib
            assert (
                by["lib/sensor.py"] == ("upload", mpy_sync.SIZE_DIFFERS)
                or by["lib/sensor.py"][1] == mpy_sync.SAME_SIZE_UNVERIFIED
            )
            r = await s.apply_sync(plan)
            assert r.ok
            assert b.fs.get("/app/main.py") == b"print('main v2')\n"
            forced = await s.plan_sync(tmp_path, device_root="/app", excludes=["*.md"], force=True)
            assert all(i.reason == mpy_sync.FORCED for i in forced.uploads)
            await s.disconnect()

        run(main())
    with FakeBoard() as b2:

        async def fresh() -> None:
            s = make_session(b2)
            await s.connect()
            plan = await s.plan_sync(tmp_path, device_root="/fw/v1", excludes=["*.md"])
            assert plan.mkdirs[:2] == ("/fw", "/fw/v1")
            assert (await s.apply_sync(plan)).ok
            assert b2.fs.get("/fw/v1/lib/new.py") == b"X = 1\n"
            await s.disconnect()

        run(fresh())


def test_sync_cancel_returns_partial_result(board: FakeBoard, tmp_path: Path) -> None:
    for i in range(8):
        (tmp_path / f"m{i}.py").write_bytes(b"#" * 30_000)

    async def main() -> None:
        s = make_session(board)
        await s.connect()
        plan = await s.plan_sync(tmp_path)
        assert len(plan.uploads) == 8
        task = asyncio.create_task(s.apply_sync(plan))
        await asyncio.sleep(0.15)
        s.cancel_operation()
        result = await task
        assert result.cancelled and not result.ok
        assert len(result.uploaded) < 8 and result.skipped
        assert len(result.uploaded) + len(result.skipped) == 8
        assert await s.eval("1") == 1
        await s.disconnect()

    run(main())


# ---------------------------------------------------------------------------- resets


def test_soft_reset_variants(board: FakeBoard) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        await s.exec("marker = 1")
        await s.soft_reset()
        await rec.wait_for(lambda: "MPY: soft reboot\r\nmain ran\r\n" in rec.text("repl"))
        await rec.wait_for(lambda: rec.text("repl").endswith(">>> "))
        assert b"NameError" in (await s.exec("marker")).stderr
        n = rec.text("repl").count("main ran")
        await s.soft_reset(run_main=False)
        assert board.soft_resets == 2
        await asyncio.sleep(0.1)
        assert rec.text("repl").count("main ran") == n  # main.py not run
        await s.disconnect()

    run(main())


@pytest.mark.parametrize("keeps_port", [False, True])
def test_hard_reset_reconnects(tmp_path: Path, keeps_port: bool) -> None:
    rec = Recorder()
    with FakeBoard(
        files={"/main.py": "print('booted')\n"}, reset_keeps_port=keeps_port, reset_delay=0.3
    ) as b:

        async def main() -> None:
            s = make_session(b, rec, reconnect_timeout=5)
            info = await s.connect()
            await s.write_file("/keep.txt", b"survives")
            assert await s.hard_reset() == info
            assert b.hard_resets == 1
            assert s.state == "connected"
            assert await s.read_file("/keep.txt") == b"survives"
            await s.disconnect()

        run(main())
    assert "resetting" in states(rec)
    assert states(rec)[-1] == "disconnected"


def test_hard_reset_board_does_not_come_back() -> None:
    rec = Recorder()
    with FakeBoard(reset_delay=5.0) as b:

        async def main() -> None:
            s = make_session(b, rec, reconnect_timeout=0.5)
            await s.connect()
            with pytest.raises(DeviceDisconnected, match="did not come back"):
                await s.hard_reset()
            assert not s.connected

        run(main())
    last = rec.of(ConnectionStateEvent)[-1]
    assert last.state == "disconnected" and last.unexpected


# ---------------------------------------------------------------------------- disconnects


def test_unplug_mid_operation_and_reconnect(board: FakeBoard) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        task = asyncio.create_task(s.run("while True:\n    pass\n"))
        queued = asyncio.create_task(s.listdir("/"))
        await rec.wait_for(lambda: s.busy)
        board.unplug()
        with pytest.raises(DeviceDisconnected):
            await task
        with pytest.raises((DeviceDisconnected, NotConnected)):
            await queued
        await rec.wait_for(lambda: s.state == "disconnected")
        assert not s.connected
        with pytest.raises(NotConnected):
            await s.listdir("/")
        s.repl_write("ignored\r")  # no error when disconnected
        board.plug()
        await asyncio.sleep(0.05)
        assert await s.connect() is not None
        assert [e.name for e in await s.listdir("/")] == ["lib", "main.py"]
        await s.disconnect()

    run(main())
    ev = [e for e in rec.of(ConnectionStateEvent) if e.state == "disconnected"]
    assert ev[0].unexpected and "connection lost" in ev[0].message
    assert not ev[-1].unexpected


def test_unplug_while_idle(board: FakeBoard) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        board.unplug()
        await rec.wait_for(lambda: s.state == "disconnected")
        await s.disconnect()

    run(main())
    assert rec.of(ConnectionStateEvent)[-1].unexpected


def test_old_firmware_session(tmp_path: Path) -> None:
    with FakeBoard(raw_paste=False) as b:

        async def main() -> None:
            s = make_session(b)
            await s.connect()
            await s.write_file("/x.bin", bytes(range(256)) * 4)
            assert await s.read_file("/x.bin") == bytes(range(256)) * 4
            r = await s.run("print('old')\n")
            assert r.stdout == "old\r\n"
            await s.disconnect()

        run(main())


class _BreaksWhileRecovering:
    """A link that dies when the session interrupts the board after a timed-out operation
    (the first Ctrl+C after our slow code went out)."""

    def __init__(self, inner: object) -> None:
        self.inner = inner
        self.code_sent = False
        self.broken = False

    def read_some(self, timeout: float) -> bytes:
        if self.broken:
            raise OSError("device unplugged")
        return self.inner.read_some(timeout)  # type: ignore[attr-defined]

    def write(self, data: bytes) -> object:
        if self.broken or (self.code_sent and data.startswith(b"\x03")):
            self.broken = True
            raise OSError("device unplugged")
        if b"time.sleep(5)" in data:
            self.code_sent = True
        return self.inner.write(data)  # type: ignore[attr-defined]

    def close(self) -> None:
        self.inner.close()  # type: ignore[attr-defined]


def test_link_lost_while_recovering_fails_the_operation(board: FakeBoard) -> None:
    """Review D-13: the link dropping inside _recover() used to leave the operation waiting
    forever."""
    rec = Recorder()

    async def main() -> None:
        s = DeviceSession(
            "fake:test", sink=rec, link_factory=lambda: _BreaksWhileRecovering(board.open())
        )
        await s.connect()
        with pytest.raises(DeviceDisconnected):
            await asyncio.wait_for(s.exec("import time\ntime.sleep(5)\n", timeout=0.3), 10)
        await rec.wait_for(lambda: s.state == "disconnected")
        assert not s.connected and not s.busy
        await s.disconnect()

    run(main())


def test_overlapping_connects_open_the_port_once(board: FakeBoard) -> None:
    """Review: a reconnect attempt and a click could both open the port (two device
    threads); a disconnect during a connect was lost."""
    rec = Recorder()
    opened: list[object] = []

    def factory() -> object:
        time.sleep(0.2)  # a slow port: the second connect arrives meanwhile
        link = board.open()
        opened.append(link)
        return link

    async def main() -> None:
        s = DeviceSession("fake:test", sink=rec, link_factory=factory)  # type: ignore[arg-type]
        a, b = await asyncio.gather(s.connect(), s.connect())
        assert a is not None and a == b
        assert len(opened) == 1 and s.connected
        await s.disconnect()
        assert not s.connected
        # a disconnect that arrives while the connect is still opening the port wins
        task = asyncio.create_task(s.connect())
        await asyncio.sleep(0.05)
        await s.disconnect()
        await task
        assert not s.connected
        assert len(opened) == 2

    run(main())


def test_sync_plan_reads_the_file_system_size(board: FakeBoard, tmp_path: Path) -> None:
    _project(tmp_path)
    rec = Recorder()

    async def main(has_statvfs: bool) -> mpy_sync.SyncPlan:
        b = board if has_statvfs else FakeBoard(files={"/boot.py": ""}, has_statvfs=False)
        s = make_session(b, rec)
        await s.connect()
        try:
            return await s.plan_sync(tmp_path, excludes=["*.md", "data/"])
        finally:
            await s.disconnect()

    plan = asyncio.run(main(True))
    assert plan.budget is not None
    assert (plan.budget.total, plan.budget.free, plan.budget.block) == (
        4096 * 256,
        4096 * 200,
        4096,
    )
    est = plan.flash_estimate()
    assert est is not None and est.fits and est.used_after > est.used_before
    # a board without os.statvfs: the plan still works, without a figure
    again = asyncio.run(main(False))
    assert again.budget is None and again.flash_estimate() is None and again.uploads


def test_a_stale_source_is_not_deleted_when_its_mpy_failed(
    board: FakeBoard, tmp_path: Path
) -> None:
    board.fs.put("/a.py", "source\n")
    good = tmp_path / "ok.mpy"
    good.write_bytes(b"M\x06\x03zz")
    items = (
        mpy_sync.SyncItem("a.mpy", "upload", "new", tmp_path / "missing.mpy", "/a.mpy", 5),
        mpy_sync.SyncItem("a.py", "delete", "stale", None, "/a.py", 7, replaced_by="a.mpy"),
        mpy_sync.SyncItem("b.mpy", "upload", "new", good, "/b.mpy", 5),
        mpy_sync.SyncItem("b.py", "delete", "stale", None, "/b.py", 7, replaced_by="b.mpy"),
    )
    board.fs.put("/b.py", "source\n")
    plan = mpy_sync.SyncPlan(tmp_path, "/", items)

    async def main() -> SyncResult:
        s = make_session(board, Recorder())
        await s.connect()
        try:
            return await s.apply_sync(plan)
        finally:
            await s.disconnect()

    res = asyncio.run(main())
    assert [f.path for f in res.failed] == ["a.mpy"]  # the upload could not read its file
    assert board.fs.get("/a.py") == b"source\n"  # kept: the .mpy never arrived
    assert board.fs.get("/b.py") is None and board.fs.get("/b.mpy") == b"M\x06\x03zz"
    assert "a.py" in res.skipped
