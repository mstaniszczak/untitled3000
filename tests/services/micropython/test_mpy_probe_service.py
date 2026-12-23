"""The device probe service on the fake board: one round trip, refusals, the cache."""

from __future__ import annotations

import json
from pathlib import Path

from tests.fake_micropython import FakeBoard
from tests.services.micropython.mpy_helpers import Recorder, make_session, run

from untitled3000.core.mpy_probe import MODULES_MARK
from untitled3000.services.micropython import probe as probe_mod
from untitled3000.services.micropython.probe import (
    boards_dir,
    cache_key,
    cache_path,
    load_cache,
    probe,
)


def probes(board: FakeBoard) -> list[str]:
    return [s for s in board.executed if "_u3k_p(" in s]


def test_probe_reads_the_facts_in_one_exec(board: FakeBoard) -> None:
    async def go() -> None:
        s = make_session(board)
        await s.connect()
        before = len(board.executed)
        r = await probe(s)
        assert r.ok and r.refused is None and not r.from_cache and not r.truncated
        f = r.facts
        assert f is not None
        assert len(board.executed) == before + 1  # one round trip
        assert f.machine == "Raspberry Pi Pico with RP2040" and f.platform == "rp2"
        assert f.version == (1, 24, 0) and f.release == "1.24.0"
        assert f.mpy == 6 and f.mpy_version == 6 and f.arch is None
        assert (f.fs_total, f.fs_free) == (4096 * 256, 4096 * 200)
        assert (f.mem_free, f.mem_alloc) == (180_000, 20_000)
        assert f.freq == 125_000_000
        assert f.modules is not None and {"machine", "asyncio", "rp2"} <= f.modules
        await s.disconnect()

    run(go())


def test_probe_leaves_no_names_on_the_board(board: FakeBoard) -> None:
    async def go() -> None:
        s = make_session(board)
        await s.connect()
        await probe(s)
        out = await s.exec(
            "print(sorted(n for n in dir() if n.startswith('_u3k_p') or n=='_u3k_g'))"
        )
        assert out.stdout.strip() == b"[]"
        await s.disconnect()

    run(go())


def test_board_without_mpy_statvfs_and_help() -> None:
    b = FakeBoard(
        platform="esp8266",
        machine="ESP module with ESP8266",
        version=(1, 19, 1),
        mpy=None,
        has_statvfs=False,
        help_modules=None,
    )

    async def go() -> None:
        s = make_session(b)
        await s.connect()
        r = await probe(s)
        f = r.facts
        assert f is not None
        assert f.mpy is None and f.arch is None and f.fs_total is None and f.fs_free is None
        assert f.modules is None  # no help(): nothing to cache either
        assert f.machine == "ESP module with ESP8266" and f.version == (1, 19, 1)
        assert f.mem_free == 180_000
        await s.disconnect()

    try:
        run(go())
    finally:
        b.close()


def test_huge_listing_is_read_whole() -> None:
    names = [f"mod{i:05d}" for i in range(6000)]
    listing = "\n".join("  ".join(names[i : i + 4]) for i in range(0, len(names), 4))
    b = FakeBoard(help_modules=listing + "\nPlus any modules on the filesystem\n")

    async def go() -> None:
        s = make_session(b)
        await s.connect()
        r = await probe(s)
        assert r.facts is not None and r.facts.modules is not None
        assert len(r.facts.modules) == 6000 and not r.truncated
        await s.disconnect()

    try:
        run(go())
    finally:
        b.close()


def test_a_board_that_never_stops_printing_is_stopped(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(probe_mod, "MAX_ANSWER", 20_000)
    b = FakeBoard(help_flood=True)

    async def go() -> None:
        s = make_session(b)
        await s.connect()
        r = await probe(s)
        assert r.truncated
        f = r.facts
        assert f is not None and f.modules is None  # a cut listing is not trusted
        assert f.machine == "Raspberry Pi Pico with RP2040"  # the facts before it are fine
        # the session still works afterwards
        out = await s.exec("print(1+1)")
        assert out.stdout.strip() == b"2"
        await s.disconnect()

    try:
        run(go())
    finally:
        b.close()
    assert not any(boards_dir().glob("*.json")) if boards_dir().exists() else True


def test_cache_roundtrip_and_hit(board: FakeBoard) -> None:
    async def go() -> None:
        s = make_session(board)
        await s.connect()
        first = await probe(s)
        assert first.facts is not None and not first.from_cache
        files = list(boards_dir().glob("*.json"))
        assert len(files) == 1
        doc = json.loads(files[0].read_text(encoding="utf-8"))
        assert doc["machine"] == "Raspberry Pi Pico with RP2040" and doc["mpy"] == 6
        assert "modules" in doc and not {"fs_total", "fs_free", "mem_free"} & set(doc)
        board.executed.clear()

        second = await probe(s)
        assert second.from_cache and second.facts is not None
        assert second.facts.modules == first.facts.modules
        assert MODULES_MARK not in board.executed[-1]  # help('modules') not asked again
        assert second.facts.mem_free == 180_000  # the live figures are still read
        await s.disconnect()

    run(go())


def test_cache_miss_for_another_firmware(board: FakeBoard) -> None:
    async def go() -> None:
        s = make_session(board)
        await s.connect()
        await probe(s)
        await s.disconnect()
        other = FakeBoard(version=(1, 25, 0))
        try:
            s2 = make_session(other)
            await s2.connect()
            r = await probe(s2)
            assert not r.from_cache and r.facts is not None and r.facts.modules is not None
            await s2.disconnect()
        finally:
            other.close()
        assert len(list(boards_dir().glob("*.json"))) == 2

    run(go())


def test_corrupt_or_foreign_cache_is_ignored_and_rewritten(board: FakeBoard) -> None:
    async def go() -> None:
        s = make_session(board)
        await s.connect()
        first = await probe(s)
        assert first.facts is not None
        key = cache_key(first.facts)
        assert key is not None
        path = cache_path(key)
        for junk in (
            "{not json",
            "[]",
            "",
            json.dumps({"kind": "other", "format": 1}),
            json.dumps({"kind": "u3k-mpy-board-facts", "format": 99, "modules": ["os"]}),
            json.dumps(
                {
                    "kind": "u3k-mpy-board-facts",
                    "format": 1,
                    "machine": "Other",
                    "version": [1, 24, 0],
                    "mpy": 6,
                    "modules": ["os"],
                }
            ),
            json.dumps(
                {
                    "kind": "u3k-mpy-board-facts",
                    "format": 1,
                    "machine": key[0],
                    "version": [1, 24, 0],
                    "mpy": 6,
                    "modules": [1, 2],
                }
            ),
        ):
            path.write_text(junk, encoding="utf-8")
            assert load_cache(key) is None
            r = await probe(s)
            assert not r.from_cache and r.facts is not None and r.facts.modules is not None
            assert load_cache(key) == r.facts.modules  # rewritten
        path.write_bytes(b"\xff\xfe\x00")
        assert load_cache(key) is None
        await s.disconnect()

    run(go())


def test_unwritable_cache_folder_does_not_fail_the_probe(board: FakeBoard, tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")

    async def go() -> None:
        s = make_session(board)
        await s.connect()
        r = await probe(s, cache_root=blocker / "boards")
        assert r.facts is not None and r.facts.modules is not None
        await s.disconnect()

    run(go())


def test_modules_false_skips_the_listing(board: FakeBoard) -> None:
    async def go() -> None:
        s = make_session(board)
        await s.connect()
        r = await probe(s, modules=False)
        assert r.facts is not None and r.facts.modules is None
        assert MODULES_MARK not in board.executed[-1]
        assert not list(boards_dir().glob("*.json")) if boards_dir().exists() else True
        await s.disconnect()

    run(go())


def test_refuses_while_the_board_is_busy_unless_interrupt(board: FakeBoard) -> None:
    import asyncio

    async def go() -> None:
        rec = Recorder()
        s = make_session(board, rec)
        await s.connect()
        task = asyncio.create_task(
            s.run("import time\nprint('started')\nwhile True:\n time.sleep(0.01)\n")
        )
        await rec.wait_for(lambda: "started" in rec.text("stdout"))
        assert s.busy
        r = await probe(s)
        assert r.refused == "busy" and r.facts is None and not r.ok
        r2 = await probe(s, interrupt=True)  # stops the program, then probes
        assert r2.ok and r2.facts is not None and r2.facts.machine
        assert (await task).interrupted
        await s.disconnect()

    run(go())


def test_refuses_on_a_silently_attached_session(board: FakeBoard) -> None:
    async def go() -> None:
        s = make_session(board, interrupt_on_connect=False)
        await s.connect()
        r = await probe(s)
        assert r.refused == "program" and r.facts is None
        assert not probes(board)  # nothing was sent
        r2 = await probe(s, interrupt=True)
        assert r2.ok and r2.facts is not None and r2.facts.modules is not None
        await s.disconnect()

    run(go())
