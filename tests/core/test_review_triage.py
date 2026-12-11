"""Hunks grouped by risk (``core/review/triage.py``) and the pane's messages."""

from __future__ import annotations

from tests.core.semantic_diff.helpers import facts

from untitled3000.core.agent_review import parse_command
from untitled3000.core.review import risk
from untitled3000.core.review.triage import MAX_LISTED, HunkRef, build, refs_of


def ref(rel: str, kind: str, start: int = 1, hunk: int = 0) -> HunkRef:
    return HunkRef("/p/" + rel, rel, hunk, kind, start, start + 1, "new", f"why {rel}")


def test_groups_follow_the_class_order_and_skip_empty_ones() -> None:
    refs = [ref("b.py", "logic"), ref("a.py", "api"), ref("c.py", "cosmetic"), ref("d.py", "test")]
    wire, shown = build(refs)
    assert [g["kind"] for g in wire["groups"]] == ["api", "logic", "test", "cosmetic"]
    assert wire["groups"][0]["title"] == "Public API"
    assert [s.rel for s in shown] == ["a.py", "b.py", "d.py", "c.py"]
    items = [it for g in wire["groups"] for it in g["items"]]
    assert [it["i"] for it in items] == [0, 1, 2, 3]
    assert items[0]["reason"] == "why a.py"


def test_items_are_sorted_by_file_and_line() -> None:
    wire, shown = build(
        [ref("b.py", "logic", 9), ref("a.py", "logic", 30), ref("a.py", "logic", 2)]
    )
    assert [(s.rel, s.start) for s in shown] == [("a.py", 2), ("a.py", 30), ("b.py", 9)]
    assert wire["groups"][0]["count"] == 3


def test_cap_lists_the_important_classes_first_and_counts_the_rest() -> None:
    refs = [ref(f"l{i}.py", "logic") for i in range(5)] + [
        ref(f"s{i}.py", "sensitive") for i in range(3)
    ]
    wire, shown = build(refs, cap=4)
    sens, logic = wire["groups"]
    assert (sens["kind"], len(sens["items"]), sens["more"]) == ("sensitive", 3, 0)
    assert (logic["kind"], len(logic["items"]), logic["more"], logic["count"]) == ("logic", 1, 4, 5)
    assert len(shown) == 4
    assert MAX_LISTED == 200


def test_refs_of_uses_the_changed_lines_and_the_first_reason() -> None:
    f = facts("def f(a):\n    pass\n", "def f(a, b):\n    pass\n", context=0)
    got = refs_of("/p/app.py", "pkg/app.py", f, risk.classify(f))
    assert [(r.kind, r.start, r.end, r.side) for r in got] == [("api", 1, 1, "new")]
    assert got[0].reason.startswith("changes the signature")
    gone = facts("a\nb\n", "a\n", context=0)
    (r,) = refs_of("/p/x", "x", gone, risk.classify(gone))
    assert (r.side, r.start) == ("old", 2)


def test_page_messages_are_validated() -> None:
    assert parse_command({"type": "group", "value": "risk"}).value == "risk"  # type: ignore[union-attr]
    assert parse_command({"type": "group", "value": "file"}) is not None
    assert parse_command({"type": "group", "value": "x"}) is None
    assert parse_command({"type": "group"}) is None
    cmd = parse_command({"type": "risk", "index": 3, "gen": 7})
    assert cmd is not None
    assert (cmd.type, cmd.index, cmd.gen) == ("risk", 3, 7)
    assert parse_command({"type": "risk", "index": 3}) is None  # no list named
    assert parse_command({"type": "risk", "index": 3, "gen": -1}) is None
    assert parse_command({"type": "risk", "index": -1}) is None
    assert parse_command({"type": "risk", "index": True}) is None
    assert parse_command({"type": "risk", "index": "1"}) is None
