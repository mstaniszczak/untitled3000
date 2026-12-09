"""The pane model with turns (no wx): the chooser's entries, what choosing a turn does to the
list's range, the read-only rule (no accept / revert on a range), the counter and its
warning, a turn that disappears."""

from __future__ import annotations

from untitled3000.core import agent_review as ar
from untitled3000.core import agent_turns as at
from untitled3000.core.agent_changes import Checkpoint

SESSION = "t1-0a1b2c3d"


def cp(n: int, origin: str, session: str = SESSION, label: str = "") -> Checkpoint:
    t = 1_764_800_000_000 + n * 1000
    return Checkpoint(f"cp-{t}-{n:012x}", t, "/p", label, origin, session)  # type: ignore[arg-type]


def ident(c: Checkpoint | None) -> str | None:
    return c.id if c is not None else None


def model(*cps: Checkpoint) -> ar.PaneModel:
    m = ar.PaneModel(root="/p")
    m.set_checkpoints(list(reversed(cps)))
    m.set_rows(
        [ar.FileRow("/p/a.py", "a.py", "modified", 1, 1)], truncated=False, history_enabled=True
    )
    return m


FULL = (
    cp(1, "prompt", label="first"),
    cp(2, "turn_end"),
    cp(3, "prompt", label="second"),
    cp(4, "turn_end"),
    cp(5, "prompt", label="third"),  # running
)


def test_the_chooser_offers_this_turn_and_the_turns() -> None:
    wire = model(*FULL).wire()
    turns = wire["turns"]
    assert [t["id"] for t in turns] == [
        at.LAST,
        at.PREFIX + cp(3, "prompt").id,
        at.PREFIX + cp(1, "prompt").id,
    ]
    assert turns[0]["text"].startswith("This turn · ") and "second" in turns[0]["text"]
    assert "first" in turns[2]["text"] and "t1" in turns[2]["text"]
    # the "since" entries are the same as before turns existed
    assert [c["id"] for c in wire["checkpoints"]] == [
        cp(5, "prompt").id,
        cp(3, "prompt").id,
        cp(1, "prompt").id,
    ]
    assert wire["choice"] == wire["checkpoint"] == cp(1, "prompt").id  # the session's start
    assert model(cp(1, "prompt")).wire()["turns"] == []  # no complete turn: nothing to offer


def test_choosing_a_turn_lists_its_range_and_follows_the_last() -> None:
    m = model(*FULL)
    m.choose(at.LAST)
    assert m.turn is not None and m.turn.id == cp(3, "prompt").id
    assert ident(m.checkpoint) == cp(3, "prompt").id and ident(m.until) == cp(4, "turn_end").id
    assert m.wire()["choice"] == at.LAST and m.wire()["empty"] == ""
    # the running turn ends: "this turn" is the new one
    m.set_checkpoints([cp(6, "turn_end"), *reversed(FULL)])
    assert (
        m.turn is not None
        and m.turn.id == cp(5, "prompt").id
        and ident(m.until) == cp(6, "turn_end").id
    )
    # a chosen older turn stays put
    m.choose(at.PREFIX + cp(1, "prompt").id)
    m.set_checkpoints([cp(8, "prompt"), cp(7, "turn_end"), *m.checkpoints])
    assert m.turn is not None and m.turn.id == cp(1, "prompt").id
    assert m.wire()["choice"] == at.PREFIX + cp(1, "prompt").id


def test_choosing_a_checkpoint_leaves_the_turn_and_a_gone_turn_falls_back() -> None:
    m = model(*FULL)
    m.choose(at.PREFIX + cp(1, "prompt").id)
    m.choose(cp(3, "prompt").id)
    assert m.turn is None and m.until is None and ident(m.checkpoint) == cp(3, "prompt").id
    m.choose("turn:cp-unknown")  # not a turn of this list: ignored
    assert m.selected_turn is None and ident(m.checkpoint) == cp(3, "prompt").id
    m.choose(at.PREFIX + cp(1, "prompt").id)
    m.set_checkpoints([c for c in m.checkpoints if c.id != cp(2, "turn_end").id])  # its end pruned
    assert m.turn is None and m.selected_turn is None


def test_a_turn_is_read_only() -> None:
    m = model(*FULL)
    assert m.enabled_actions()["accept_all"] and m.enabled_actions("/p/a.py")["revert_file"]
    m.choose(at.LAST)
    on = m.enabled_actions("/p/a.py")
    assert not any(on[k] for k in ("accept_file", "revert_file", "accept_all", "revert_all"))
    assert on["refresh"] and on["new_checkpoint"]
    m.rows = []
    assert "turn" in m.wire()["empty"]


def test_the_counter_belongs_to_the_turn_it_was_counted_for() -> None:
    m = model(*FULL)
    m.warn_lines, m.warn_files = 100, 0
    assert m.counter() is None  # not counted yet
    last = m.counted_turn
    assert last is not None and last.id == cp(3, "prompt").id
    m.set_turn_stats(last, at.TurnStats(3, 150, 50))
    c = m.counter()
    assert c is not None
    assert c["text"].startswith("The last turn (") and "200 lines in 3 files" in c["text"]
    assert "200 lines (limit 100)" in c["warning"] and "too big" in c["warning"]
    assert m.wire()["counter"] == c
    m.choose(at.PREFIX + cp(1, "prompt").id)  # another turn: the numbers are not its
    assert m.counter() is None and not m.stats_current()
    m.set_turn_stats(m.counted_turn, at.TurnStats(1, 1, 0))
    c = m.counter()
    assert c is not None and c["text"] == "This turn changed 1 line in 1 file." and not c["warning"]
    m.set_turn_stats(None, None)
    assert m.counter() is None


def test_the_warning_follows_the_limits_and_zero_is_off() -> None:
    m = model(*FULL)
    m.set_turn_stats(m.counted_turn, at.TurnStats(40, 10, 10))
    m.warn_lines, m.warn_files = 1000, 20
    c = m.counter()
    assert c is not None and "40 files (limit 20)" in c["warning"] and "lines" not in c["warning"]
    m.warn_files = 0
    c = m.counter()
    assert c is not None and c["warning"] == ""


def test_a_scan_that_stopped_early_counts_only_inside_the_turn() -> None:
    cps = [cp(6, "turn_end"), cp(5, "prompt"), cp(4, "turn_end"), cp(3, "prompt"), cp(1, "prompt")]
    cut = {cp(5, "prompt").id}  # the range after the turn (5 .. 6) is the incomplete one
    assert ar.scan_incomplete(cps, cp(3, "prompt").id, cut)
    assert not ar.scan_incomplete(cps, cp(3, "prompt").id, cut, until=cp(4, "turn_end").id)
    assert ar.scan_incomplete(
        cps, cp(3, "prompt").id, {cp(3, "prompt").id}, until=cp(4, "turn_end").id
    )


class _Rv:
    """What ``AgentReview.tab_mismatch`` looks at: the list's range."""

    def __init__(self, since: Checkpoint | None, until: Checkpoint | None) -> None:
        self.listed_range = lambda: (since, until)
        self.active_source = lambda: None


class _Src:
    def __init__(self, checkpoint: Checkpoint, until: Checkpoint | None = None) -> None:
        self.checkpoint, self.until = checkpoint, until


def test_a_diff_tab_of_another_range_than_the_list_is_not_the_lists_change() -> None:
    from untitled3000.ui.agent_changes.review import AgentReview

    p1, e1, p2, e2 = cp(1, "prompt"), cp(2, "turn_end"), cp(3, "prompt"), cp(4, "turn_end")

    def mismatch(rv: _Rv, src: _Src) -> bool:
        return AgentReview.tab_mismatch(rv, src)  # type: ignore[arg-type]

    turn_tab = _Src(p1, e1)
    assert not mismatch(_Rv(p1, e1), turn_tab)  # the list shows that turn
    assert mismatch(_Rv(p1, None), turn_tab)  # the chooser went back to "since": a tab of a range
    assert mismatch(_Rv(p2, e2), turn_tab) and mismatch(_Rv(p1, e2), turn_tab)
    since_tab = _Src(p1)
    assert not mismatch(_Rv(p1, None), since_tab)
    assert mismatch(_Rv(p2, None), since_tab)  # a tab for checkpoint A while the list shows B
    assert mismatch(_Rv(p1, e1), since_tab)  # and a "since" tab while the list shows a turn
    assert mismatch(_Rv(None, None), since_tab)
