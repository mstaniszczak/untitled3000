"""The scan of a project without file events (services/agent_changes/scan.py): ``find``
inside a WSL distribution (a fake runner: no WSL needed), the bounded walk, the capped
process reader, and the whole flow with the real store — files found by the scan are listed
like watcher notes, and the turn-end checkpoint captures them."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from tests.services.agent_changes.test_agent_changes_service import Env

from untitled3000.core import agent_scan as sc
from untitled3000.core.wsl import RUN_SCRIPT
from untitled3000.services.agent_changes import scan
from untitled3000.services.agent_changes.scan import FindRun, ScanResult
from untitled3000.ui.agent_changes import work

ROOT = r"\\wsl.localhost\Ubuntu-22.04\home\me\projects\crates"
T = 1_764_800_000_000  # the checkpoint (editor clock, ms)
BEHIND = 90_000  # the distribution's clock is 90 s behind the editor's


def never(_p: Path, _d: bool) -> bool:
    return False


def _rec(ms_after: int, rel: str) -> bytes:
    """A find record of a file written ``ms_after`` the checkpoint (distribution clock)."""
    ns = (T + ms_after - BEHIND) * 1_000_000
    return f"{ns // 10**9}.{ns % 10**9:09d}\t./{rel}".encode() + b"\0"


class FakeRun:
    """Stands in for ``wsl.exe``: records the argv, answers with canned output."""

    def __init__(self, out: bytes, rc: int | None = 0, *, stderr: bytes = b"", cut: str = ""):
        self.out, self.rc, self.stderr, self.cut = out, rc, stderr, cut
        self.argv: list[str] = []

    async def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float, max_bytes: int
    ) -> FindRun:
        self.argv = list(argv)
        assert env.get("WSL_UTF8") == "1" and timeout > 0 and max_bytes > 0
        # the distribution printed its clock when the editor's was T + 5 s
        return FindRun(self.rc, self.out, self.stderr, self.cut, T + 5_000)


def _clock_line() -> bytes:
    return b"u3k-clock %d\n" % ((T + 5_000 - BEHIND) * 1_000_000)


def _find(run: FakeRun, **kw: Any) -> ScanResult | None:
    args: dict[str, Any] = {
        "exe": "wsl.exe",
        "ignored": never,
        "max_files": 1000,
        "run": run,
        "clock": lambda: T + 5_000,
    }
    args.update(kw)
    return asyncio.run(scan.find_in_wsl(ROOT, T, **args))


def test_find_runs_in_the_distribution_with_argv_only() -> None:
    run = FakeRun(_clock_line())
    got = _find(run, names=["node_modules"], dirs=[".venv"])
    assert got == ScanResult((), True, "wsl", "")
    argv = run.argv
    assert argv[:5] == ["wsl.exe", "-d", "Ubuntu-22.04", "--cd", "/"]
    assert "LC_ALL=C" in argv
    i = argv.index(RUN_SCRIPT)
    assert argv[i + 1 : i + 3] == ["u3k", "/home/me/projects/crates"]  # cd target, one argument
    assert argv[i + 3 : i + 7] == ["sh", "-c", sc.FIND_SCRIPT, "u3k"]
    find = argv[i + 7 :]
    assert find[0] == "." and "node_modules" in find and ".venv" in find
    assert find[find.index("-mmin") + 1] == "-6"  # 5 s old + the 5 min start-up margin
    # the project's path travels only as the cd argument, never inside a script
    assert sum("crates" in a for a in argv) == 1


def test_find_compares_in_the_distributions_clock() -> None:
    out = (
        _clock_line()
        + _rec(-3_000, "before.py")  # changed before the checkpoint: not this range
        + _rec(1, "src/after.py")  # right after it
        + _rec(-20, "coarse.py")  # a coarse kernel stamp, within the slack
        + _rec(2_000, "build/out.o")  # ignored by the project
        + _rec(2_000, "dir with space/ż.txt")
    )
    got = _find(FakeRun(out), ignored=lambda p, _d: "build" in str(p))
    assert got is not None and got.complete and got.how == "wsl"
    assert list(got.paths) == [
        ROOT + r"\src\after.py",
        ROOT + r"\coarse.py",
        ROOT + r"\dir with space\ż.txt",
    ]


def test_find_caps_and_cuts_mean_incomplete() -> None:
    out = _clock_line() + b"".join(_rec(10 + i, f"f{i}.py") for i in range(5))
    got = _find(FakeRun(out), max_files=3)
    assert got is not None and not got.complete and len(got.paths) == 3
    cut = _find(FakeRun(out + b"1764800001.0\t./partial", None, cut="no answer in 15 s"))
    assert cut is not None and not cut.complete and len(cut.paths) == 5


def test_find_that_cannot_run_falls_back() -> None:
    bad = FakeRun(_clock_line(), 1, stderr=b"find: unrecognized: -printf\n")
    assert _find(bad) is None
    denied = FakeRun(_clock_line() + _rec(5, "a.py"), 1, stderr=b"find: './x': Permission denied\n")
    got = _find(denied)
    assert got is not None and list(got.paths) == [ROOT + r"\a.py"]
    assert _find(FakeRun(b"", 0xFFFFFFFF)) is None  # WSL itself failed
    assert _find(FakeRun(b"", 128)) is None  # the folder is gone

    async def broken(*_a: Any) -> FindRun:
        raise OSError("wsl.exe vanished")

    assert _find(broken) is None  # pyright: ignore[reportArgumentType]


def test_files_vanishing_while_find_runs_are_no_failure() -> None:
    # the agent deletes temporary files while find walks: exit 1, output still good
    racy = b"find: './tmp/x.swp': No such file or directory\nfind: './y': Permission denied\n"
    got = _find(FakeRun(_clock_line() + _rec(5, "a.py"), 1, stderr=racy))
    assert got is not None and got.complete and list(got.paths) == [ROOT + r"\a.py"]
    # ... but only when find ran at all (its clock line came first)
    assert _find(FakeRun(b"", 1, stderr=racy)) is None


def test_one_scan_per_project_at_a_time() -> None:
    started: list[int] = []

    async def go() -> list[ScanResult]:
        gate = scan.ScanGate()
        release = asyncio.Event()

        async def slow() -> ScanResult:
            started.append(1)
            await release.wait()
            started.append(-1)  # ended
            return ScanResult(("x",), True, "walk")

        async def later() -> ScanResult:
            started.append(2)
            return ScanResult(("y",), True, "walk")

        a = asyncio.ensure_future(gate.run("p", 1, slow))
        b = asyncio.ensure_future(gate.run("p", 1, slow))  # the same: shares the first
        c = asyncio.ensure_future(gate.run("p", 2, later))  # a newer start: after it
        await asyncio.sleep(0.01)
        assert started == [1] and gate.running("p")
        release.set()
        return list(await asyncio.gather(a, b, c))

    a, b, c = asyncio.run(go())
    assert a is b and a.paths == ("x",) and c.paths == ("y",)
    assert started == [1, -1, 2]  # one at a time


def test_a_hung_share_holds_one_thread_and_answers_in_time() -> None:
    import threading

    stuck = threading.Event()

    def hang() -> int:
        stuck.wait(30)
        return 1

    async def go() -> tuple[str, str]:
        with pytest.raises(scan.Hung) as first:
            await scan.in_pool("hung-share", hang, 0.2)
        with pytest.raises(scan.Hung) as second:
            await scan.in_pool("hung-share", lambda: 2, 5)  # not started: one is stuck
        return str(first.value), str(second.value)

    try:
        first, second = asyncio.run(go())
    finally:
        stuck.set()
    assert "did not answer" in first and "not finished" in second


def test_a_remote_clock_gets_the_wider_slack(tmp_path: Path) -> None:
    root = tmp_path / "share"
    a = _write(root / "a.txt", (T - 1_000) * 1_000_000)  # 1 s before the checkpoint

    def scan_as(kind: Any) -> ScanResult:
        return asyncio.run(
            scan.modified_since(root, T, ignored=never, max_files=9, path_class=lambda _p: kind)
        )

    assert scan_as("local").paths == ()  # the same clock: 50 ms
    assert scan_as("remote").paths == (str(a),)  # a mapped network drive: 2 s


def test_modified_since_walks_when_find_cannot_be_used(tmp_path: Path) -> None:
    run = FakeRun(b"", 127)
    got = asyncio.run(
        scan.modified_since(
            ROOT, T, ignored=never, max_files=10, wsl_exe=lambda: "wsl.exe", run=run
        )
    )
    assert run.argv and got.how == "walk"  # the share itself is walked (here: not there)
    got = asyncio.run(
        scan.modified_since(ROOT, T, ignored=never, max_files=10, wsl_exe=lambda: None)
    )
    assert got.how == "walk"  # no WSL: no find


# -- the walk ------------------------------------------------------------------------------------
def _write(p: Path, ns: int) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")
    os.utime(p, ns=(ns, ns))
    return p


def test_walk_finds_newer_files_and_prunes(tmp_path: Path) -> None:
    root = tmp_path / "p"
    limit = T * 1_000_000
    new, old = limit + 1_000_000, limit - 1_000_000
    after = _write(root / "src" / "a.py", new)
    _write(root / "src" / "old.py", old)
    _write(root / "node_modules" / "x.js", new)
    _write(root / ".venv" / "lib.py", new)
    _write(root / ".git" / "index", new)
    _write(root / ".untitled" / "local" / "state.json", new)
    _write(root / "build" / "out.o", new)
    cfg = _write(root / ".untitled" / "project.json", new)
    got = scan.walk_modified(
        str(root),
        limit,
        lambda p, _d: p.name == "build",
        names=["node_modules"],
        dirs=[".venv"],
        max_files=10,
    )
    assert got.complete and got.how == "walk"
    assert sorted(got.paths) == sorted([str(after), str(cfg)])


def test_walk_bounds_mean_incomplete(tmp_path: Path) -> None:
    root = tmp_path / "p"
    for i in range(6):
        _write(root / f"d{i}" / "f.txt", (T + 1) * 1_000_000)
    capped = scan.walk_modified(str(root), T * 1_000_000, never, max_files=2)
    assert not capped.complete and len(capped.paths) == 2
    few = scan.walk_modified(str(root), T * 1_000_000, never, max_files=99, max_entries=3)
    assert not few.complete
    ticks = iter(range(100))
    slow = scan.walk_modified(
        str(root), T * 1_000_000, never, max_files=99, budget_s=2, clock=lambda: next(ticks)
    )
    assert not slow.complete


# -- the capped reader ---------------------------------------------------------------------------
def _py(code: str) -> list[str]:
    return [sys.executable, "-I", "-c", code]


def test_run_capped_reads_everything_and_notes_the_first_line() -> None:
    code = "import sys; sys.stdout.buffer.write(b'u3k-clock 1\\nrest\\0'); sys.exit(1)"
    got = asyncio.run(scan.run_capped(_py(code), dict(os.environ), 30, 1024, clock=lambda: 42))
    assert got == FindRun(1, b"u3k-clock 1\nrest\0", b"", "", 42)


def test_run_capped_stops_a_flood_and_a_hang() -> None:
    flood = "import sys\nwhile True: sys.stdout.buffer.write(b'x' * 65536)"
    got = asyncio.run(scan.run_capped(_py(flood), dict(os.environ), 30, 100_000))
    assert got.returncode is None and got.cut == "too much output" and len(got.stdout) == 100_000
    t0 = time.monotonic()
    hang = (
        "import sys, time; sys.stdout.buffer.write(b'u3k-clock 1\\n'); sys.stdout.flush(); "
        "time.sleep(60)"
    )
    got = asyncio.run(scan.run_capped(_py(hang), dict(os.environ), 1.0, 1024))
    assert got.returncode is None and got.cut.startswith("no answer")
    assert got.stdout == b"u3k-clock 1\n" and got.first_line_ms is not None
    # output closed, process alive: the exit is under the same bound
    quiet = "import os, sys, time; sys.stdout.flush(); os.close(1); time.sleep(60)"
    got = asyncio.run(scan.run_capped(_py(quiet), dict(os.environ), 1.0, 1024))
    assert got.returncode is None and got.cut.startswith("no answer")
    assert time.monotonic() - t0 < 30


# -- the whole flow with the real store ----------------------------------------------------------
@pytest.fixture
def env(tmp_path: Path) -> Env:
    proj = tmp_path / "proj"
    proj.mkdir()
    return Env(tmp_path, proj)


def test_a_scanned_change_is_listed_and_captured_at_the_turn_end(env: Env) -> None:
    """A project that is no git repository (the WSL folder holding several repositories):
    the scan's file is listed with an unknown pre-image (no git, no history), the turn-end
    checkpoint captures it, so a change in the next turn has an exact pre-image."""
    proj, svc = env.proj, env.svc
    a = proj / "repo" / "a.py"
    a.parent.mkdir()
    a.write_bytes(b"one\n")
    old = time.time_ns() - 60 * 10**9
    os.utime(a, ns=(old, old))

    async def walk_scan(since_ms: int) -> ScanResult:
        return await scan.modified_since(proj, since_ms, ignored=never, max_files=100)

    async def go() -> tuple[Any, ...]:
        prompt = await svc.new_checkpoint(proj, origin="prompt")
        assert (await walk_scan(prompt.time_ms)).paths == ()  # nothing changed yet
        await asyncio.sleep(0.06)  # past the slack of a local clock
        a.write_bytes(b"two\n")
        new_cp, outcome = await work.checkpoint_after_scan(svc, proj, walk_scan)
        assert outcome == work.ScanOutcome(prompt.id, True, 1)
        listed = await svc.changes(prompt)
        assert new_cp is not None and new_cp.origin == "turn_end"
        since_end = await svc.changes(new_cp)
        await asyncio.sleep(0.06)
        a.write_bytes(b"three\n")
        again = await work.scan_and_note(svc, proj, walk_scan)
        return listed, since_end, again, await svc.changes(new_cp)

    listed, since_end, again, next_turn = asyncio.run(go())
    (c,) = listed.changes
    assert c.path == str(a) and c.kind == "modified"
    assert c.pre_image.kind == "unknown" and not c.revertible  # no git facts, no history
    assert len(since_end) == 0  # captured as it was at the turn end
    assert again.noted == 1
    (n,) = next_turn.changes
    assert n.pre_image.kind == "disk" and n.revertible


SID = "t1-00000000"


class SlowScan:
    """A scan that finds ``paths`` and returns only once released (a ``find`` in a WSL
    distribution taking its time); ``since`` records what every call was asked."""

    def __init__(self, *paths: Path) -> None:
        self.paths = tuple(str(p) for p in paths)
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.since: list[int] = []

    async def __call__(self, since_ms: int) -> ScanResult:
        self.since.append(since_ms)
        self.started.set()
        await self.release.wait()
        return ScanResult(self.paths, True, "wsl")


def found(*paths: Path, calls: list[int] | None = None) -> work.Scan:
    async def scan(since_ms: int) -> ScanResult:
        if calls is not None:
            calls.append(since_ms)
        return ScanResult(tuple(str(p) for p in paths), True, "wsl")

    return scan


def _names(cs: Any) -> set[str]:
    return {Path(c.path).name for c in cs.changes}


@pytest.mark.parametrize("prompt_scans", [False, True], ids=["editor-gate", "prompt-hook"])
def test_a_prompt_sent_during_the_turn_end_scan_comes_after_the_turn_end(
    env: Env, prompt_scans: bool
) -> None:
    """Claude Code sends the prompt typed while it worked right after ``Stop``: in a project
    without file events the turn end's scan is still running. The prompt — the editor's gate
    (no scan) or Claude Code's prompt hook (a scan of its own) — waits for the scan and the
    turn end: prompt 1 → turn end 1 → prompt 2, the scan's file belongs to turn 1 and turn
    2 starts from the state after it (the 2026-12-09 report: the turn end was skipped and
    two turns merged)."""
    from untitled3000.core.agent_turns import pair_turns

    proj, svc = env.proj, env.svc
    a, b = proj / "a.py", proj / "b.py"
    a.write_bytes(b"one\n")
    b.write_bytes(b"b1\n")

    prompt_scanned: list[int] = []

    async def go() -> tuple[Any, ...]:
        p1 = await svc.new_checkpoint(proj, origin="prompt", label="first", session=SID)
        a.write_bytes(b"two\n")  # turn 1, by a shell command: only the scan sees it
        slow = SlowScan(a)
        end = asyncio.create_task(
            work.checkpoint_after_scan(svc, proj, slow, origin="turn_end", session=SID)
        )
        await slow.started.wait()
        # the next prompt, milliseconds after Stop
        if prompt_scans:
            nxt = asyncio.create_task(
                work.checkpoint_after_scan(
                    svc,
                    proj,
                    found(a, calls=prompt_scanned),
                    origin="prompt",
                    label="second",
                    session=SID,
                )
            )
        else:
            nxt = asyncio.create_task(
                svc.new_checkpoint(proj, origin="prompt", label="second", session=SID)
            )
        await asyncio.sleep(0.1)
        waited = not nxt.done()
        slow.release.set()
        t1, outcome = await end
        got = await nxt
        p2 = got[0] if isinstance(got, tuple) else got
        # turn 2 changes b.py; its scan finds a.py too (it is newer than the slack)
        b.write_bytes(b"b2\n")
        t2, _ = await work.checkpoint_after_scan(
            svc, proj, found(a, b), origin="turn_end", session=SID
        )
        cps = await svc.checkpoints(proj)
        turns = pair_turns(cps)
        ranges = [await svc.changes(t.start, until=t.end) for t in turns]
        return p1, t1, p2, t2, outcome, waited, cps, turns, ranges

    p1, t1, p2, t2, outcome, waited, cps, turns, ranges = asyncio.run(go())
    assert t1 is not None, "the turn end of turn 1 was skipped"
    assert [c.id for c in reversed(cps)] == [p1.id, t1.id, p2.id, t2.id]
    assert [c.origin for c in reversed(cps)] == ["prompt", "turn_end", "prompt", "turn_end"]
    times = [c.time_ms for c in reversed(cps)]
    assert times == sorted(set(times))
    assert waited, "the prompt did not wait for the turn end"
    assert outcome == work.ScanOutcome(p1.id, True, 1)
    assert [(t.start.id, t.end.id) for t in turns] == [(p2.id, t2.id), (p1.id, t1.id)]
    turn2, turn1 = ranges
    assert _names(turn1) == {"a.py"}  # the scan's file belongs to turn 1
    assert _names(turn2) == {"b.py"}  # turn 2 starts after turn 1: a.py is not its change
    # the prompt hook's own scan is left out: it follows the turn end being taken
    assert prompt_scanned == []


def test_a_prompt_on_its_own_scans_first(env: Env) -> None:
    """A prompt hook's checkpoint with no other checkpoint being taken scans first: the
    user's own edits since the turn end are noted against it."""
    proj, svc = env.proj, env.svc
    a = proj / "a.py"
    calls: list[int] = []

    async def go() -> tuple[Any, ...]:
        end = await svc.new_checkpoint(proj, origin="turn_end", session=SID)
        a.write_bytes(b"edited by the user\n")
        p, outcome = await work.checkpoint_after_scan(
            svc, proj, found(a, calls=calls), origin="prompt", session=SID
        )
        return end, p, outcome, await svc.changes(end, until=p)

    end, p, outcome, between = asyncio.run(go())
    assert calls == [end.time_ms] and outcome == work.ScanOutcome(end.id, True, 1)
    assert p.origin == "prompt" and _names(between) == {"a.py"}


def test_a_failed_or_cut_scan_still_gives_the_turn_end(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj, svc = env.proj, env.svc

    async def broken(_since: int) -> ScanResult:
        raise OSError("the share is gone")

    async def bounded(_since: int) -> ScanResult:
        return ScanResult((str(proj / "a.py"),), False, "walk", "bound reached")

    async def hangs(_since: int) -> ScanResult:
        await asyncio.sleep(3600)
        raise AssertionError("not cut")

    monkeypatch.setattr(work, "SCAN_CAP_S", 0.2)

    async def go() -> list[tuple[Any, work.ScanOutcome, str]]:
        out: list[tuple[Any, work.ScanOutcome, str]] = []
        for scan_ in (broken, bounded, hangs):
            newest = (await svc.checkpoints(proj) or [None])[0]
            if newest is None:
                newest = await svc.new_checkpoint(proj, origin="prompt", session=SID)
            cp, outcome = await work.checkpoint_after_scan(svc, proj, scan_, session=SID)
            out.append((cp, outcome, newest.id))
        return out

    for cp, outcome, newest in asyncio.run(go()):
        assert cp is not None and cp.origin == "turn_end"
        assert not outcome.complete and outcome.checkpoint_id == newest


def test_the_store_works_while_a_turn_end_scan_runs(env: Env) -> None:
    """Holding the project's checkpoint order across a scan blocks nothing but the next
    checkpoint: listing, accepting, noting and other projects' checkpoints go on; a manual
    checkpoint asked for meanwhile comes after the turn end."""
    proj, svc, other = env.proj, env.svc, env.proj.parent / "other"
    other.mkdir()
    a = proj / "a.py"
    a.write_bytes(b"one\n")

    async def go() -> tuple[Any, ...]:
        p1 = await svc.new_checkpoint(proj, origin="prompt", session=SID)
        a.write_bytes(b"two\n")
        svc.note_changed(proj, a)
        slow = SlowScan(a)
        end = asyncio.create_task(work.checkpoint_after_scan(svc, proj, slow, session=SID))
        await slow.started.wait()
        manual = asyncio.create_task(svc.new_checkpoint(proj, origin="manual"))

        async def meanwhile() -> tuple[Any, ...]:
            listed = await svc.changes(p1)
            (change,) = listed.changes
            accepted = await svc.accept(p1, change.path, b"two\n")
            elsewhere = await svc.new_checkpoint(other, origin="manual")
            return listed, accepted, elsewhere, await svc.checkpoints(proj)

        got = await asyncio.wait_for(meanwhile(), 10)
        assert not end.done() and not manual.done()
        slow.release.set()
        t1, _ = await end
        m = await manual
        return got, t1, m, await svc.checkpoints(proj)

    (_listed, accepted, elsewhere, during), t1, m, cps = asyncio.run(go())
    assert accepted and elsewhere.origin == "manual"
    assert [c.origin for c in during] == ["prompt"]
    assert [c.id for c in cps][:2] == [m.id, t1.id]


def test_notes_go_to_the_checkpoint_the_scan_was_for(env: Env) -> None:
    proj, svc = env.proj, env.svc
    a, b, c = proj / "a.py", proj / "b.py", proj / "c.py"
    for f in (a, b, c):
        f.write_bytes(b"new\n")

    async def go() -> tuple[Any, ...]:
        scanned = await svc.new_checkpoint(proj, origin="prompt")
        nxt = await svc.new_checkpoint(proj, origin="prompt")  # taken during the scan
        svc.note_changed(proj, a, checkpoint_id=scanned.id)
        svc.note_changed(proj, b)  # the watcher: the newest, as before
        svc.note_changed(proj, c, checkpoint_id="cp-1-0123456789ab")  # gone: the newest
        return await svc.changes(scanned), await svc.changes(nxt)

    since_scanned, since_next = asyncio.run(go())
    assert {Path(x.path).name for x in since_scanned} == {"a.py", "b.py", "c.py"}
    assert {Path(x.path).name for x in since_next} == {"b.py", "c.py"}


def test_noting_a_file_again_writes_nothing(env: Env) -> None:
    proj, svc = env.proj, env.svc
    marks: list[str] = []
    real = svc._mark  # pyright: ignore[reportPrivateUsage]

    def mark(checkpoint_id: str) -> None:
        marks.append(checkpoint_id)
        real(checkpoint_id)

    svc._mark = mark  # pyright: ignore[reportPrivateUsage]

    async def go() -> None:
        await svc.new_checkpoint(proj)
        marks.clear()
        svc.note_changed(proj, proj / "a.py")
        await svc.flush()
        svc.note_changed(proj, proj / "a.py")
        svc.note_changed(proj, proj / "node_modules" / "x.js")  # excluded: no record
        await svc.flush()

    asyncio.run(go())
    assert len(marks) == 1
