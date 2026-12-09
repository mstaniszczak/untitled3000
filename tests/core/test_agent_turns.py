"""Turns of an agent session (``core.agent_turns``): pairing the prompt checkpoint with the
turn-end checkpoint, the cases without a pair, the chooser's text and the counter."""

from __future__ import annotations

from untitled3000.core import agent_turns as at
from untitled3000.core.agent_changes import Checkpoint

A, B = "t1-0a1b2c3d", "t2-99887766"


def cp(n: int, origin: str, session: str = A, label: str = "") -> Checkpoint:
    t = 1_764_800_000_000 + n * 1000
    return Checkpoint(f"cp-{t}-{n:012x}", t, "/p", label, origin, session)  # type: ignore[arg-type]


def turns(*cps: Checkpoint) -> list[at.Turn]:
    """``cps`` given oldest first (the store gives them newest first)."""
    return at.pair_turns(list(reversed(cps)))


def ids(ts: list[at.Turn]) -> list[tuple[int, int]]:
    def n(c: Checkpoint) -> int:
        return int(c.id.rsplit("-", 1)[1], 16)

    return [(n(t.start), n(t.end)) for t in ts]


def test_a_prompt_and_its_turn_end_make_a_turn_newest_first() -> None:
    ts = turns(cp(1, "prompt"), cp(2, "turn_end"), cp(3, "prompt"), cp(4, "turn_end"))
    assert ids(ts) == [(3, 4), (1, 2)]
    assert not any(t.shared for t in ts)


def test_the_turn_still_running_is_not_a_turn() -> None:
    assert ids(turns(cp(1, "prompt"), cp(2, "turn_end"), cp(3, "prompt"))) == [(1, 2)]
    assert turns(cp(1, "prompt")) == []


def test_two_prompts_in_a_row_leave_the_first_without_a_turn() -> None:
    """Where the first one stopped is unknown: a range up to the next prompt would hold the
    user's own edits."""
    ts = turns(cp(1, "prompt"), cp(2, "prompt"), cp(3, "turn_end"))
    assert ids(ts) == [(2, 3)]


def test_the_end_is_the_last_turn_end_before_the_next_prompt() -> None:
    """A heuristic end of a turn that paused, then the real Stop: what the agent did in
    between belongs to the turn."""
    ts = turns(cp(1, "prompt"), cp(2, "turn_end"), cp(3, "turn_end"), cp(4, "prompt"))
    assert ids(ts) == [(1, 3)]


def test_a_turn_end_without_a_prompt_is_skipped() -> None:
    """The prompt was pruned (or it is an older build's checkpoint)."""
    assert turns(cp(1, "turn_end"), cp(2, "turn_end")) == []
    assert ids(turns(cp(1, "turn_end"), cp(2, "prompt"), cp(3, "turn_end"))) == [(2, 3)]


def test_manual_and_untagged_checkpoints_neither_start_nor_end_a_turn() -> None:
    ts = turns(
        cp(1, "prompt"),
        cp(2, "manual", ""),  # taken by the user in the middle of the turn
        cp(3, "turn_end"),
        cp(4, "manual", ""),
        cp(5, "prompt", ""),  # an older build's prompt: no session
        cp(6, "turn_end", ""),
    )
    assert ids(ts) == [(1, 3)]  # the range spans the manual checkpoint
    assert not ts[0].shared


def test_a_late_end_does_not_stretch_a_turn_over_a_manual_checkpoint() -> None:
    """A Stop that arrives after the user took a checkpoint would put the user's own edits
    into the turn: the end stays where it was."""
    ts = turns(cp(1, "prompt"), cp(2, "turn_end"), cp(3, "manual", ""), cp(4, "turn_end"))
    assert ids(ts) == [(1, 2)]
    # a manual checkpoint before the first end is spanned, as before
    assert ids(turns(cp(1, "prompt"), cp(2, "manual", ""), cp(3, "turn_end"))) == [(1, 3)]
    # a second end with nothing in between still extends it
    assert ids(turns(cp(1, "prompt"), cp(2, "turn_end"), cp(3, "turn_end"))) == [(1, 3)]


def test_a_late_end_does_not_stretch_a_turn_over_another_terminals_prompt() -> None:
    ts = turns(cp(1, "prompt", A), cp(2, "turn_end", A), cp(3, "prompt", B), cp(4, "turn_end", A))
    assert (1, 2) in ids(ts) and (1, 4) not in ids(ts)


def test_a_turn_is_shared_when_the_other_terminals_work_overlaps_it() -> None:
    # B's turn never ended (still running) but began inside A's turn
    ts = turns(cp(1, "prompt", A), cp(2, "prompt", B), cp(3, "turn_end", A))
    assert [t.shared for t in ts] == [True]
    # B started before A's turn and is still running: overlap, no checkpoint of B inside
    ts = turns(cp(1, "prompt", B), cp(2, "prompt", A), cp(3, "turn_end", A))
    assert [t.shared for t in ts] == [True]
    # B finished before A started: not shared
    ts = turns(cp(1, "prompt", B), cp(2, "turn_end", B), cp(3, "prompt", A), cp(4, "turn_end", A))
    assert [t.shared for t in ts] == [False, False]


def test_the_same_millisecond_pairs_a_prompt_with_its_end() -> None:
    t0 = 1_764_800_000_000
    p = Checkpoint(f"cp-{t0}-ffffffffffff", t0, "/p", "", "prompt", A)  # sorts after the end
    e = Checkpoint(f"cp-{t0}-000000000000", t0, "/p", "", "turn_end", A)
    # whatever the random part of the ids says, and in either order given
    for given in ([e, p], [p, e]):
        (t,) = at.pair_turns(given)
        assert (t.start, t.end) == (p, e)


def test_two_terminals_pair_apart_and_are_marked_shared_when_they_overlap() -> None:
    ts = turns(
        cp(1, "prompt", A),
        cp(2, "prompt", B),
        cp(3, "turn_end", A),
        cp(4, "turn_end", B),
        cp(5, "prompt", A),
        cp(6, "turn_end", A),
    )
    assert ids(ts) == [(5, 6), (2, 4), (1, 3)]
    by = {t.start.id: t for t in ts}
    assert by[cp(1, "prompt").id].shared and by[cp(2, "prompt").id].shared
    assert not by[cp(5, "prompt").id].shared
    assert by[cp(1, "prompt").id].terminal == "t1" and by[cp(2, "prompt").id].terminal == "t2"
    assert "another terminal" in at.turn_text(by[cp(1, "prompt").id])


def test_pick_the_last_a_start_id_or_nothing() -> None:
    ts = turns(cp(1, "prompt"), cp(2, "turn_end"), cp(3, "prompt"), cp(4, "turn_end"))
    assert at.pick(ts, "last") is ts[0] and at.pick(ts, at.LAST) is ts[0]
    assert at.pick(ts, ts[1].id) is ts[1] and at.pick(ts, at.PREFIX + ts[1].id) is ts[1]
    assert (
        at.pick(ts, "cp-gone") is None and at.pick(ts, "") is None and at.pick([], "last") is None
    )


def test_the_chooser_text_cleans_the_prompt_it_quotes() -> None:
    t = turns(cp(1, "prompt", label="fix\x1b[31m the‮ parser\n now"), cp(2, "turn_end"))[0]
    text = at.turn_text(t)
    assert "fix[31m the parser now" in text and "\x1b" not in text and "‮" not in text
    assert "t1" in text
    assert at.prompt_line(cp(3, "prompt", label="x" * 200)).endswith("…")
    assert len(at.prompt_line(cp(3, "prompt", label="x" * 200))) <= at.LABEL_CHARS


def test_the_counter_says_what_was_counted() -> None:
    assert at.counter_text(at.TurnStats(4, 100, 20)) == "This turn changed 120 lines in 4 files."
    assert at.counter_text(at.TurnStats(1, 1, 0)) == "This turn changed 1 line in 1 file."
    assert at.counter_text(at.TurnStats()) == "This turn changed no files."
    partial = at.TurnStats(3, 5, 5, uncounted=1)
    assert at.counter_text(partial, label="The last turn") == (
        "The last turn changed at least 10 lines in 3 files."
    )


def test_limits_zero_is_off_and_only_going_over_warns() -> None:
    stats = at.TurnStats(20, 600, 400)
    assert at.warning_text(stats, 1000, 20) == ""  # exactly at the limits: not over
    assert at.warning_text(at.TurnStats(21, 600, 401), 1000, 20).startswith("Over the limit:")
    assert at.warning_text(at.TurnStats(500, 10**6, 0), 0, 0) == ""
    w = at.warning_text(at.TurnStats(30, 700, 400), 1000, 20)
    assert "1100 lines (limit 1000)" in w and "30 files (limit 20)" in w and "too big" in w
    assert "lines" not in at.warning_text(at.TurnStats(30, 5000, 1), 0, 20)  # lines are off


def test_a_setting_that_is_not_a_number_is_off() -> None:
    values = (5, 5.9, 0, -3, "9", None, True, [1], float("inf"), float("nan"), 1e999, 10**30)
    assert [at.parse_limit(v) for v in values] == [5, 5, 0, 0, 0, 0, 0, 0, 0, 0, 0, at.LIMIT_MAX]
