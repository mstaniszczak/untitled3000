"""Review per turn with the real store (a temp project, local history, local state): the
range between a turn's two checkpoints holds only what that turn changed — not what came
before the prompt or after the turn — through the pane's listing, its counter and the
turn's diff source."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.services.agent_changes.test_agent_changes_service import Env

from untitled3000.core import agent_turns as at
from untitled3000.core.agent_changes import Checkpoint
from untitled3000.core.paths import normalize_path
from untitled3000.ui.agent_changes import work
from untitled3000.ui.diffview.agent import TURN_READ_ONLY, AgentDiff

SESSION = "t1-0a1b2c3d"
A1, A2, A3 = b"x\ny\n", b"x\nY\n", b"x\nY\nz\n"
B1, B2 = b"b\n", b"b\nb2\n"


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    p = normalize_path(tmp_path / "proj")
    p.mkdir()
    return p


@pytest.fixture
def env(tmp_path: Path, proj: Path) -> Env:
    return Env(tmp_path, proj)


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


async def two_turns(env: Env, proj: Path) -> tuple[Path, Path, list[Checkpoint]]:
    """Turn 1 changes ``a.txt``; between the turns the user edits ``u.txt``; turn 2 changes
    ``a.txt`` again and ``b.txt``; the user edits ``u.txt`` once more after it."""
    svc = env.svc
    a, b, u = proj / "a.txt", proj / "b.txt", proj / "u.txt"
    a.write_bytes(A1)
    b.write_bytes(B1)
    u.write_bytes(b"u1\n")
    await svc.new_checkpoint(proj, label="first", origin="prompt", session=SESSION)
    await svc.record_pre_image(proj, a, A1)
    a.write_bytes(A2)
    svc.note_changed(proj, a)
    await svc.new_checkpoint(proj, origin="turn_end", session=SESSION)
    u.write_bytes(b"u2\n")  # the user, between the turns
    svc.note_changed(proj, u)
    await svc.new_checkpoint(proj, label="second", origin="prompt", session=SESSION)
    await svc.record_pre_image(proj, b, B1)
    a.write_bytes(A3)
    b.write_bytes(B2)
    svc.note_changed(proj, a, b)
    await svc.new_checkpoint(proj, origin="turn_end", session=SESSION)
    u.write_bytes(b"u3\n")  # the user, after the turn
    svc.note_changed(proj, u)
    return a, b, await svc.checkpoints(proj)


def test_a_turn_lists_only_what_it_changed(env: Env, proj: Path) -> None:
    async def go() -> None:
        _a, _b, cps = await two_turns(env, proj)
        turns = at.pair_turns(cps)
        assert [t.start.label for t in turns] == ["second", "first"]
        last, first = turns

        cs = await env.svc.changes(first.start, until=first.end)
        assert [Path(c.path).name for c in cs.changes] == ["a.txt"]
        cs = await env.svc.changes(last.start, until=last.end)
        assert sorted(Path(c.path).name for c in cs.changes) == ["a.txt", "b.txt"]
        # "since the first prompt" would hold the user's edits of u.txt: a turn never does
        since = await env.svc.changes(first.start)
        assert "u.txt" in {Path(c.path).name for c in since.changes}

    run(go())


def test_the_pane_lists_a_turn_with_its_own_counts(env: Env, proj: Path) -> None:
    async def go() -> None:
        _a, _b, cps = await two_turns(env, proj)
        first = at.pair_turns(cps)[1]
        _cps, cs, rows = await work.list_rows(env.svc, proj, None, "utf-8", first.id)
        assert cs is not None and cs.until == first.end and cs.checkpoint == first.start
        (row,) = rows
        # a.txt is A3 on disk: counted against the end of the turn (A2), not against now
        assert (row.rel, row.added, row.removed) == ("a.txt", 1, 1)
        _cps, cs, rows = await work.list_rows(env.svc, proj, None, "utf-8", "last")
        assert cs is not None and cs.until is not None
        assert {r.rel: (r.added, r.removed) for r in rows} == {"a.txt": (1, 0), "b.txt": (1, 0)}
        # without a turn: since the default start, up to now (the user's file is in it)
        _cps, cs, rows = await work.list_rows(env.svc, proj, None, "utf-8")
        assert cs is not None and cs.until is None and "u.txt" in {r.rel for r in rows}
        # a turn that is gone: the default list
        _cps, cs, _rows = await work.list_rows(env.svc, proj, None, "utf-8", "cp-gone")
        assert cs is not None and cs.until is None

    run(go())


def test_the_counter_counts_the_last_turn_and_a_chosen_one(env: Env, proj: Path) -> None:
    async def go() -> None:
        _a, _b, cps = await two_turns(env, proj)
        turn, stats = await work.turn_stats(env.svc, proj, "last", "utf-8")
        assert turn is not None and stats == at.TurnStats(2, 2, 0)
        first = at.pair_turns(cps)[1]
        turn, stats = await work.turn_stats(env.svc, proj, first.id, "utf-8")
        assert turn == first and stats == at.TurnStats(1, 1, 1)
        assert await work.turn_stats(env.svc, proj, "cp-gone", "utf-8") == (None, None)
        none = await work.turn_stats(env.svc, proj / "elsewhere", "last", "utf-8")
        assert none == (None, None)

    run(go())


def test_the_diff_of_a_turn_is_start_against_end_and_read_only(env: Env, proj: Path) -> None:
    async def go() -> None:
        a, _b, cps = await two_turns(env, proj)
        first = at.pair_turns(cps)[1]
        cs = await env.svc.changes(first.start, until=first.end)
        src = AgentDiff(env.svc, cs.changes[0], first.start, first.end)
        assert src.key[-1] == first.end.id and not src.live and src.suffix().startswith("turn ")
        loaded = await src.load(encoding=None, fallback="utf-8")
        assert (loaded.old_text, loaded.new_text) == (A1.decode(), A2.decode())  # not A3
        assert not loaded.caps["keep"] and not loaded.caps["undo"]
        assert "this turn" in src.label()
        assert "end of the turn" in await src.patch_text()
        with pytest.raises(ValueError, match="range between two checkpoints"):
            await src.apply_rows("undo", None, loaded, [0])  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="range"):
            await src.apply_rows("keep", None, loaded, [0])  # type: ignore[arg-type]
        assert a.read_bytes() == A3  # nothing was written
        assert "range between two checkpoints" in TURN_READ_ONLY
        # the same file "since the checkpoint" is the live diff against now
        since = await env.svc.changes(first.start)
        live = AgentDiff(env.svc, next(c for c in since.changes if c.path == str(a)), first.start)
        assert live.live and live.key != src.key
        loaded = await live.load(encoding=None, fallback="utf-8")
        assert loaded.new_text == A3.decode() and loaded.caps["undo"]

    run(go())


def test_a_file_the_turn_deleted_and_one_it_created(env: Env, proj: Path) -> None:
    async def go() -> None:
        svc = env.svc
        gone, new = proj / "gone.txt", proj / "new.txt"
        gone.write_bytes(b"old\n")
        await svc.new_checkpoint(proj, origin="prompt", session=SESSION)
        await svc.record_pre_image(proj, gone, b"old\n")
        await svc.record_pre_image(proj, new, None)
        gone.unlink()
        new.write_bytes(b"fresh\n")
        svc.note_changed(proj, gone, new)
        await svc.new_checkpoint(proj, origin="turn_end", session=SESSION)
        new.write_bytes(b"changed later\n")  # after the turn
        svc.note_changed(proj, new)
        await svc.new_checkpoint(proj, origin="manual")
        (turn,) = at.pair_turns(await svc.checkpoints(proj))
        cs = await svc.changes(turn.start, until=turn.end)
        by = {Path(c.path).name: c for c in cs.changes}
        assert {n: c.kind for n, c in by.items()} == {"gone.txt": "deleted", "new.txt": "added"}
        diff = AgentDiff(svc, by["new.txt"], turn.start, turn.end)
        loaded = await diff.load(encoding=None, fallback="utf-8")
        assert (loaded.old_text, loaded.new_text) == (None, "fresh\n")
        diff = AgentDiff(svc, by["gone.txt"], turn.start, turn.end)
        loaded = await diff.load(encoding=None, fallback="utf-8")
        assert (loaded.old_text, loaded.new_text) == ("old\n", None)

    run(go())


def test_nothing_of_a_range_is_accepted_or_reverted(env: Env, proj: Path) -> None:
    """Every change listed with ``until`` is marked ranged — also the ones that end at the
    disk (no ``target``) — and the store's revert planning and the pane's accept refuse it."""

    async def go() -> None:
        _a, _b, cps = await two_turns(env, proj)
        last = at.pair_turns(cps)[0]
        cs = await env.svc.changes(last.start, until=last.end)
        assert cs.changes and all(c.ranged for c in cs.changes)
        for c in cs.changes:
            plan = await env.svc.revert_plan(c, None)
            assert plan.action == "none" and "between two checkpoints" in plan.reason
            plan = await env.svc.revert_plan(
                replace(c, target=None, target_checkpoint_id=None), None
            )
            assert plan.action == "none"  # target gone: still a range
        failed = await work.accept_files(env.svc, last.start, list(cs.changes))
        assert [p for p, _why in failed] == [c.path for c in cs.changes]
        since = await env.svc.changes(last.start)
        assert not any(c.ranged for c in since.changes)

    run(go())
