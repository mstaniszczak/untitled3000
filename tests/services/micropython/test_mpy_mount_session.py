"""Mounting a folder through a DeviceSession: mpremote's real hook code runs on the fake
board (CPython executes it; ``os.mount`` / ``select`` / ``stdin.buffer.readinto`` are faked),
our MountServer answers from a temp folder over the session's reader."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from mpy_helpers import Recorder, make_session, run
from tests.fake_micropython import FakeBoard

from untitled3000.services.micropython import MountStateEvent, MpyError


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    (r / "pkg").mkdir(parents=True)
    (r / "util.py").write_text("X = 41\n\ndef twice(n):\n    return n * 2\n", encoding="utf-8")
    (r / "pkg" / "__init__.py").write_text("NAME = 'pkg'\n", encoding="utf-8")
    (r / "data.txt").write_bytes(b"line one\nline two\n")
    (tmp_path / "secret.txt").write_text("outside", encoding="utf-8")
    return r


def mount_events(rec: Recorder) -> list[MountStateEvent]:
    return rec.of(MountStateEvent)


def test_mount_imports_from_the_pc(board: FakeBoard, proj: Path) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        assert s.mount_root is None
        point = await s.mount(proj)
        assert point == "/remote" and s.mount_root == proj and not s.mount_writable
        assert board.cwd == "/remote" and "/remote" in board.fs.mounts
        r = await s.run("import util, pkg\nprint(util.twice(util.X), pkg.NAME)\n")
        assert r.stdout == "82 pkg\r\n" and not r.stderr
        r = await s.run(
            "print(open('data.txt').read().splitlines())\nimport os\nprint(os.listdir())"
        )
        assert r.stdout.splitlines()[0] == "['line one', 'line two']"
        assert "util.py" in r.stdout
        assert mount_events(rec)[-1] == MountStateEvent(
            "fake:test", True, str(proj), False, "/remote"
        )
        await s.disconnect()

    run(main())


def test_device_files_do_not_show_the_mount(board: FakeBoard, proj: Path) -> None:
    async def main() -> None:
        s = make_session(board)
        await s.connect()
        await s.mount(proj)
        assert "/remote" not in [e.path for e in await s.listdir("/")]
        assert all(not e.path.startswith("/remote") for e in await s.walk("/"))
        await s.disconnect()

    run(main())


def test_read_only_by_default_and_writable_on_request(board: FakeBoard, proj: Path) -> None:
    code = "f = open('/remote/made.txt', 'w')\nf.write('hi')\nf.close()\nprint('wrote')\n"

    async def main() -> None:
        s = make_session(board)
        await s.connect()
        await s.mount(proj)
        r = await s.run(code)
        assert "OSError" in r.stderr and "30" in r.stderr  # EROFS
        assert not (proj / "made.txt").exists()
        await s.mount(proj, writable=True)  # mounting again replaces the mount
        assert s.mount_writable
        r = await s.run(code)
        assert r.stdout == "wrote\r\n", r.stderr
        assert (proj / "made.txt").read_text() == "hi"
        await s.disconnect()

    run(main())


def test_the_board_cannot_leave_the_folder(board: FakeBoard, proj: Path) -> None:
    rec = Recorder()
    # the fake's os.* normalises "..", so go through the hook's own RemoteFS like a board
    # program that builds the request itself would
    probe = (
        "fs = RemoteFS(RemoteCommand())\n"
        "for p in ('/../secret.txt', '/pkg/../../secret.txt'):\n"
        "    try:\n"
        "        fs.open(p, 'r')\n"
        "        print('opened', p)\n"
        "    except OSError as e:\n"
        "        print('refused', p, e.args[0])\n"
    )

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        await s.mount(proj, writable=True)
        r = await s.run(probe)
        assert r.stdout.count("refused") == 2 and "opened" not in r.stdout, r.stderr
        await rec.wait_for(lambda: "[mount] refused" in rec.text("repl"))
        assert rec.text("repl").count("[mount] refused '/../secret.txt'") == 1
        await s.disconnect()

    run(main())


def test_soft_reset_keeps_the_mount(board: FakeBoard, proj: Path) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        await s.mount(proj)
        await s.soft_reset(run_main=False)  # raw REPL reset
        assert "/remote" in board.fs.mounts and s.mount_root == proj
        assert (await s.run("import util\nprint(util.X)")).stdout == "41\r\n"
        await s.soft_reset()  # Ctrl+D in the REPL: main.py runs, then the mount is back
        assert board.soft_resets == 2 and "/remote" in board.fs.mounts
        assert (await s.run("import util\nprint(util.X)")).stdout == "41\r\n"
        await rec.wait_for(lambda: "mounted at /remote again" in rec.text("repl"))
        assert rec.text("repl").count("main ran") >= 1
        assert [e.mounted for e in mount_events(rec)] == [True]  # never reported as gone
        # the REPL works afterwards and shows a prompt
        await rec.wait_for(lambda: rec.text("repl").endswith(">>> "))
        await s.disconnect()

    run(main())


def test_run_with_soft_reset_before_keeps_the_mount(board: FakeBoard, proj: Path) -> None:
    async def main() -> None:
        s = make_session(board)
        await s.connect()
        await s.mount(proj)
        r = await s.run("import util\nprint(util.X)", soft_reset=True)
        assert r.stdout == "41\r\n", r.stderr
        await s.disconnect()

    run(main())


def test_unmount_restores_the_board(board: FakeBoard, proj: Path) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        await s.unmount()  # nothing mounted: nothing happens
        await s.mount(proj)
        await s.unmount()
        assert s.mount_root is None and not board.fs.mounts and board.cwd == "/"
        assert mount_events(rec)[-1].mounted is False and mount_events(rec)[-1].message == ""
        r = await s.run("import util")
        assert "ImportError" in r.stderr  # the PC's files are gone
        assert (await s.run("print(1 + 1)")).stdout == "2\r\n"
        await s.disconnect()

    run(main())


def test_disconnect_and_hard_reset_end_the_mount(proj: Path) -> None:
    rec = Recorder()
    with FakeBoard(reset_keeps_port=True) as b:

        async def main() -> None:
            s = make_session(b, rec, reconnect_timeout=5)
            await s.connect()
            await s.mount(proj)
            await s.hard_reset()
            assert s.mount_root is None
            assert mount_events(rec)[-1].mounted is False
            assert "reset" in mount_events(rec)[-1].message
            await s.mount(proj)
            await s.disconnect()
            assert s.mount_root is None
            assert [e.mounted for e in mount_events(rec)] == [True, False, True, False]
            assert "disconnected" in mount_events(rec)[-1].message

        run(main())


def test_ctrl_c_stops_a_program_that_reads_through_the_mount(board: FakeBoard, proj: Path) -> None:
    loop_code = "while True:\n    open('/remote/data.txt').read()\n"

    async def main() -> None:
        s = make_session(board)
        await s.connect()
        await s.mount(proj)
        task = asyncio.create_task(s.run(loop_code, timeout=20))
        await asyncio.sleep(0.5)
        s.interrupt()
        r = await asyncio.wait_for(task, 10)
        # a board that only ever reads never sees Ctrl+C (it is off during a request): the
        # server refuses the requests instead and the program ends with OSError 5 (EIO)
        assert r.interrupted and any(
            word in r.stderr
            for word in ("KeyboardInterrupt", "OSError: 5", "timeout waiting for remote")
        )
        # the protocol is still in step: the next run works, the REPL answers
        assert (await s.run("import util\nprint(util.X)")).stdout == "41\r\n"
        await s.disconnect()

    run(main())


def test_program_output_interleaves_with_requests(board: FakeBoard, proj: Path) -> None:
    code = (
        "for i in range(5):\n"
        "    print('before', i)\n"
        "    n = len(open('/remote/data.txt').read())\n"
        "    print('after', i, n)\n"
    )

    async def main() -> None:
        s = make_session(board)
        await s.connect()
        await s.mount(proj)
        r = await s.run(code)
        expect = "".join(f"before {i}\r\nafter {i} 18\r\n" for i in range(5))
        assert r.stdout == expect
        await s.disconnect()

    run(main())


def test_mount_needs_a_folder_and_a_serial_link(board: FakeBoard, proj: Path) -> None:
    async def main() -> None:
        s = make_session(board)
        await s.connect()
        with pytest.raises(MpyError, match="not a folder"):
            await s.mount(proj / "util.py")
        await s.disconnect()

    run(main())

    async def webrepl() -> None:
        from untitled3000.services.micropython import DeviceSession

        s = DeviceSession("ws://192.168.4.1:8266", link_factory=board.open)
        await s.connect()
        with pytest.raises(MpyError, match="WebREPL"):
            await s.mount(proj)
        await s.disconnect()

    run(webrepl())


def test_repl_keeps_working_while_mounted(board: FakeBoard, proj: Path) -> None:
    """Typed REPL input and an import from the REPL (requests in the idle pump)."""
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        await s.mount(proj)
        s.repl_write("import util\r")
        await rec.wait_for(lambda: rec.text("repl").endswith("import util\r\n>>> "))
        s.repl_write("print(util.twice(4))\r")
        await rec.wait_for(lambda: "\r\n8\r\n" in rec.text("repl"))
        assert "\x18" not in rec.text("repl")
        await s.disconnect()

    run(main())


def test_the_board_does_not_see_private_files(board: FakeBoard, proj: Path) -> None:
    (proj / ".git").mkdir()
    (proj / ".git" / "config").write_text("x")
    (proj / ".env").write_text("T=1")
    (proj / "secrets.py").write_text("PW = 'x'")
    (proj / "build").mkdir()
    (proj / "build" / "o.py").write_text("x")

    async def main() -> None:
        s = make_session(board)
        await s.connect()
        await s.mount(proj, secrets=["secrets.py"], excludes=["build/"])
        r = await s.run("import os\nprint(sorted(os.listdir('/remote')))")
        assert r.stdout.strip() == "['data.txt', 'pkg', 'util.py']", r.stderr
        r = await s.run("import secrets")
        assert "ImportError" in r.stderr
        await s.disconnect()

    run(main())


def test_a_dead_mount_does_not_block_the_next_one(board: FakeBoard, proj: Path) -> None:
    async def main() -> None:
        s = make_session(board)
        await s.connect()
        await s.mount(proj)
        # the session forgets the mount (a crashed editor, a cable pulled and plugged back)
        # while the board still has it: no reset in between
        s._drop_mount("")  # pyright: ignore[reportPrivateUsage]
        assert "/remote" in board.fs.mounts
        assert "/remote" not in [e.path for e in await s.walk("/")]
        assert all(not e.path.startswith("/remote") for e in await s.walk("/"))
        await s.mount(proj)
        assert (await s.run("import util\nprint(util.X)")).stdout == "41\r\n"
        await s.disconnect()
        assert not board.fs.mounts and board.cwd == "/"  # a clean disconnect unmounts
        s2 = make_session(board)
        await s2.connect()
        await s2.mount(proj)
        assert (await s2.run("import util\nprint(util.X)")).stdout == "41\r\n"
        await s2.disconnect()

    run(main())


def test_recursive_delete_never_enters_the_mount(board: FakeBoard, proj: Path) -> None:
    async def main() -> None:
        s = make_session(board)
        await s.connect()
        await s.mount(proj, writable=True)
        board.fs.put("/app/a.py", "x")
        await s.remove("/app", recursive=True)
        with pytest.raises(Exception):  # noqa: B017 - the root cannot be deleted
            await s.remove("/", recursive=True)
        assert (proj / "util.py").exists() and (proj / "pkg" / "__init__.py").exists()
        await s.disconnect()

    run(main())


def test_a_loop_on_one_open_file_stops_on_ctrl_c(board: FakeBoard, proj: Path) -> None:
    code = "f = open('/remote/data.txt', 'rb')\nwhile True:\n    f.seek(0)\n    f.read(5)\n"

    async def main() -> None:
        s = make_session(board)
        await s.connect()
        await s.mount(proj)
        task = asyncio.create_task(s.run(code, timeout=20))
        await asyncio.sleep(0.5)
        s.interrupt()
        r = await asyncio.wait_for(task, 15)
        assert r.interrupted and r.stderr  # a traceback: the board's request timed out
        assert (await s.run("print(2 + 2)")).stdout == "4\r\n"
        await s.disconnect()

    run(main())


def test_ctrl_c_in_the_repl_stops_a_loop_of_file_reads(board: FakeBoard, proj: Path) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        await s.mount(proj)
        s.repl_write("while True: open('/remote/data.txt').read()\r\r")
        await asyncio.sleep(0.5)
        s.repl_write("\x03")
        assert s._mount is not None and s._mount.server is not None  # pyright: ignore[reportPrivateUsage]
        assert s._mount.server.interrupting  # pyright: ignore[reportPrivateUsage]
        await rec.wait_for(
            lambda: "Traceback" in rec.text("repl") and rec.text("repl").endswith(">>> "),
            timeout=10,
        )
        s.repl_write("print(6 * 7)\r")
        await rec.wait_for(lambda: "\r\n42\r\n" in rec.text("repl"))
        await s.disconnect()

    run(main())


def test_a_soft_reset_typed_in_the_repl_mounts_again(board: FakeBoard, proj: Path) -> None:
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        await s.mount(proj)
        s.repl_write("import machine\r")
        s.repl_write("machine.soft_reset()\r")
        await rec.wait_for(lambda: "mounted at /remote again" in rec.text("repl"), timeout=10)
        assert "/remote" in board.fs.mounts and s.mount_root == proj
        assert (await s.run("import util\nprint(util.X)")).stdout == "41\r\n"
        assert [e.mounted for e in mount_events(rec)] == [True]
        await s.disconnect()

    run(main())


def test_a_hard_reset_typed_in_the_repl_forgets_the_mount(proj: Path) -> None:
    rec = Recorder()
    with FakeBoard(reset_keeps_port=True) as b:

        async def main() -> None:
            s = make_session(b, rec)
            await s.connect()
            await s.mount(proj)
            s.repl_write("import machine\r")
            s.repl_write("machine.reset()\r")
            await rec.wait_for(lambda: s.mount_root is None, timeout=10)
            assert [e.mounted for e in mount_events(rec)] == [True, False]
            assert "reset" in mount_events(rec)[-1].message
            await s.disconnect()

        run(main())


def test_a_banner_alone_keeps_the_mount(board: FakeBoard, proj: Path) -> None:
    """Ctrl+B shows the banner again; nothing was reset."""
    rec = Recorder()

    async def main() -> None:
        s = make_session(board, rec)
        await s.connect()
        await s.mount(proj)
        s.repl_write("\x02")
        await rec.wait_for(lambda: rec.text("repl").count("MicroPython v") >= 2, timeout=5)
        await asyncio.sleep(0.5)
        assert s.mount_root == proj and "/remote" in board.fs.mounts
        assert [e.mounted for e in mount_events(rec)] == [True]
        await s.disconnect()

    run(main())
