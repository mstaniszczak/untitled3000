"""The device probe service on the fake board: one round trip, refusals, the cache."""

from __future__ import annotations

import ast
import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from tests.fake_micropython import FakeBoard
from tests.services.micropython.mpy_helpers import Recorder, make_session, run

from untitled3000.core.mpy_probe import MODULES_MARK, BoardFacts, probe_code
from untitled3000.services.micropython import probe as probe_mod
from untitled3000.services.micropython.probe import (
    boards_dir,
    cache_key,
    cache_path,
    load_cache,
    probe,
    store_cache,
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
        assert (f.fs_total, f.fs_free, f.fs_block) == (4096 * 256, 4096 * 200, 4096)
        assert (f.mem_free, f.mem_alloc) == (180_000, 20_000)
        assert f.freq == 125_000_000
        assert f.modules is not None and {"machine", "asyncio", "rp2"} <= f.modules
        await s.disconnect()

    run(go())


def test_probe_leaves_no_names_on_the_board(board: FakeBoard) -> None:
    listing = "print(sorted(n for n in dir() if n.startswith('_u3k_')))"

    async def go() -> None:
        s = make_session(board)
        await s.connect()
        before = (await s.exec(listing)).stdout
        await probe(s)
        after = (await s.exec(listing)).stdout
        assert after == before  # nothing new
        present = ast.literal_eval(after.decode())
        deleted = [
            n
            for line in probe_code().splitlines()
            if line.startswith("del ")
            for n in line[4:].split(",")
        ]
        assert len(deleted) >= 4
        for name in deleted:
            assert name not in present
        # every global the script assigns is on the deleted list
        assigned = {
            line.split("=", 1)[0].strip()
            for line in probe_code().splitlines()
            if line.startswith("_u3k_") and "=" in line.split("(", 1)[0]
        }
        defined = {
            line.split("(")[0][4:] for line in probe_code().splitlines() if line.startswith("def ")
        }
        imported = {
            line.rsplit(" ", 1)[-1] for line in probe_code().splitlines() if " as _u3k_" in line
        }
        assert (assigned | defined | imported) <= set(deleted)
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


def test_a_board_that_never_stops_printing_is_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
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


def test_silent_attach_refusal_clears_once_the_raw_repl_was_entered(board: FakeBoard) -> None:
    async def go() -> None:
        s = make_session(board, interrupt_on_connect=False)
        await s.connect()
        assert not s.raw_entered
        assert (await probe(s)).refused == "program"
        assert (await probe(s, interrupt=True)).ok
        assert s.raw_entered
        follow_up = await probe(s)  # no interrupt: the program was stopped already
        assert follow_up.ok and follow_up.refused is None
        await s.disconnect()

        s2 = make_session(board, interrupt_on_connect=False)
        await s2.connect()
        assert (await probe(s2)).refused == "program"
        await s2.exec("1")  # any operation enters the raw REPL
        assert (await probe(s2)).ok
        await s2.disconnect()

    run(go())


def test_identity_changed_after_connect_asks_for_the_listing_again(board: FakeBoard) -> None:
    async def go() -> None:
        s = make_session(board)
        await s.connect()
        assert s.info is not None
        # the session believes in another build (re-flashed after connect) and a cache exists for it
        s.info = replace(s.info, uname_version="an older build")
        stale = replace(
            (await probe(s, modules=False)).facts or BoardFacts(),
            build="an older build",
            modules=frozenset({"old_module"}),
        )
        assert store_cache(stale)
        board.executed.clear()
        r = await probe(s)
        assert not r.from_cache and r.facts is not None
        assert r.facts.modules is not None and "old_module" not in r.facts.modules
        assert len(probes(board)) == 2  # the cached ask, then the listing
        assert MODULES_MARK in board.executed[-1]
        key = cache_key(r.facts)
        assert key is not None and load_cache(key) == r.facts.modules  # rewritten
        await s.disconnect()

    run(go())


def test_the_build_string_is_part_of_the_cache_key(board: FakeBoard) -> None:
    a = BoardFacts(machine="M", version=(1, 25, 0), mpy=6, build="v1.25.0 on 2025-04-01")
    b = replace(a, build="v1.25.0-preview.3 on 2025-05-01")
    assert cache_key(a) != cache_key(b)
    ka, kb = cache_key(a), cache_key(b)
    assert ka is not None and kb is not None
    assert cache_path(ka) != cache_path(kb)
    assert cache_path(ka).name == cache_path(ka).name
    long_a = replace(a, machine="X" * 200 + "a")
    long_b = replace(a, machine="X" * 200 + "b")
    kla, klb = cache_key(long_a), cache_key(long_b)
    assert kla is not None and klb is not None
    assert cache_path(kla) != cache_path(klb)  # the slug is lossy, the hash is not


def test_oversized_cache_file_is_rejected(board: FakeBoard) -> None:
    key = ("M", (1, 24, 0), 6, "b")
    path = cache_path(key)
    path.parent.mkdir(parents=True)
    good = {
        "kind": "u3k-mpy-board-facts",
        "format": 1,
        "machine": "M",
        "version": [1, 24, 0],
        "mpy": 6,
        "build": "b",
        "modules": ["os"],
    }
    path.write_text(json.dumps(good), encoding="utf-8")
    assert load_cache(key) == frozenset({"os"})
    path.write_text(json.dumps({**good, "modules": ["m" * 50] * 40_000}), encoding="utf-8")
    assert path.stat().st_size > 1 << 20
    assert load_cache(key) is None


def test_script_error_is_reported_not_ok(board: FakeBoard, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        probe_mod, "probe_code", lambda **kw: "print(('platform', 'rp2'))\nraise MemoryError('x')\n"
    )

    async def go() -> None:
        s = make_session(board)
        await s.connect()
        r = await probe(s)
        assert not r.ok and r.error is not None and "MemoryError" in r.error
        assert r.facts is not None and r.facts.platform == "rp2"  # what came before is kept
        assert not r.truncated and not r.cancelled
        assert not list(boards_dir().glob("*.json")) if boards_dir().exists() else True
        await s.disconnect()

    run(go())


def test_timeout_and_cancel_are_reported_separately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the output cap must stay out of reach within the deadline (a fast CI runner printed
    # 50 MB in 0.5 s): the deadline, not the cap, has to stop the flood
    monkeypatch.setattr(probe_mod, "MAX_ANSWER", 1 << 40)
    monkeypatch.setattr(probe_mod, "PROBE_DEADLINE", 0.5)
    b = FakeBoard(help_flood=True)

    async def go() -> None:
        s = make_session(b)
        await s.connect()
        r = await probe(s)
        assert r.timed_out and r.truncated and not r.cancelled and r.error is None
        monkeypatch.setattr(probe_mod, "PROBE_DEADLINE", 60.0)
        task = asyncio.create_task(probe(s))
        await asyncio.sleep(0.3)
        s.cancel_operation()
        r2 = await task
        assert r2.cancelled and not r2.truncated and not r2.timed_out and not r2.ok
        await s.disconnect()

    try:
        run(go())
    finally:
        b.close()


def test_filesystem_size_uses_the_fragment_size() -> None:
    b = FakeBoard()
    b.statvfs_result = (512, 4096, 100, 50, 50, 0, 0, 0, 0, 255)

    async def go() -> None:
        s = make_session(b)
        await s.connect()
        f = (await probe(s, modules=False)).facts
        assert f is not None and (f.fs_total, f.fs_free) == (4096 * 100, 4096 * 50)
        b.statvfs_result = (512, 0, 100, 50, 50, 0, 0, 0, 0, 255)  # no fragment size
        f = (await probe(s, modules=False)).facts
        assert f is not None and (f.fs_total, f.fs_free) == (512 * 100, 512 * 50)
        await s.disconnect()

    try:
        run(go())
    finally:
        b.close()


def test_exec_max_output_keeps_the_head_and_stops_the_program(board: FakeBoard) -> None:
    async def go() -> None:
        s = make_session(board)
        await s.connect()
        r = await s.exec("while True:\n print('y' * 100)\n", max_output=1000)
        assert r.interrupted and not r.timed_out
        assert len(r.stdout) == 1000
        assert set(r.stdout.replace(b"\r", b"").replace(b"\n", b"")) == {ord("y")}
        # under the cap nothing changes
        r2 = await s.exec("print('hello')", max_output=1000)
        assert r2.stdout.strip() == b"hello" and not r2.interrupted
        assert (await s.exec("print(2)")).stdout.strip() == b"2"  # the session is fine
        await s.disconnect()

    run(go())


def test_exec_total_timeout_stops_a_running_program(board: FakeBoard) -> None:
    async def go() -> None:
        s = make_session(board)
        await s.connect()
        r = await s.exec(
            "import time\nwhile True:\n time.sleep(0.01)\n", total_timeout=0.3, timeout=5.0
        )
        assert r.interrupted and r.timed_out
        assert (await s.exec("print(3)")).stdout.strip() == b"3"
        await s.disconnect()

    run(go())
