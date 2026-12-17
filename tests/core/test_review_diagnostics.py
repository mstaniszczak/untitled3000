"""Diagnostics on the changed lines (``core/review/diagnostics.py``): the reduction, new or
was there before, marks and badges, the checkpoint records."""

from __future__ import annotations

from tests.core.semantic_diff.helpers import facts

from untitled3000.core.diagnostics import Diagnostic, Severity
from untitled3000.core.review.annotations import merge
from untitled3000.core.review.diagnostics import (
    BEFORE,
    NEW,
    Finding,
    Record,
    Records,
    Snapshot,
    annotations_for,
    classify,
    findings_of,
    hunk_annotations,
)
from untitled3000.core.textpos import Pos, Span

BASE = "".join(f"line {i}\n" for i in range(1, 31))
# lines 3..4 and 25 are added
CHANGED = BASE.replace("line 3\n", "line 3\nadded a\nadded b\n").replace(
    "line 24\n", "line 24\nadded c\n"
)


def diag(
    line: int,
    msg: str = "boom",
    sev: Severity = Severity.ERROR,
    *,
    end: int | None = None,
    end_col: int = 5,
    source: str = "ruff",
    code: str | int | None = "E1",
) -> Diagnostic:
    """A diagnostic on the 1-based ``line`` (``end``: the last line)."""
    last = (end or line) - 1
    return Diagnostic(
        Span(Pos(line - 1, 0), Pos(last, end_col)), msg, sev, source=source, code=code
    )


def marks(result: list, hunk: int = 0) -> list[tuple[int, int, str]]:
    return [(m.first, m.last, m.kind) for a in result if a.hunk == hunk for m in a.marks]


def test_findings_drop_hints_and_use_one_based_lines() -> None:
    found = findings_of(
        [
            diag(7, "later"),
            diag(2, "hint", Severity.HINT),
            diag(3, "w", Severity.WARNING, end=5),
        ]
    )
    assert [(f.first, f.last, f.message) for f in found] == [(3, 5, "w"), (7, 7, "later")]


def test_a_range_ending_at_column_zero_stops_before_that_line() -> None:
    (f,) = findings_of([diag(3, end=5, end_col=0)])
    assert (f.first, f.last) == (3, 4)
    (g,) = findings_of([diag(3, end=3, end_col=0)])
    assert (g.first, g.last) == (3, 3)


def test_classify_counts_duplicates_and_ignores_lines() -> None:
    now = findings_of([diag(1, "a"), diag(9, "a"), diag(12, "a"), diag(20, "b")])
    before = findings_of([diag(30, "a"), diag(2, "a")])
    assert classify(now, before) == [BEFORE, BEFORE, NEW, NEW]
    assert classify(now, None) == [None] * 4
    assert classify(now, ()) == [NEW] * 4


def test_marks_sit_on_added_lines_only_and_the_badge_counts_them() -> None:
    f = facts(BASE, CHANGED)
    found = findings_of(
        [
            diag(1, "unchanged line"),
            diag(3, "context line"),
            diag(4, "on an added line"),
            diag(4, "a warning", Severity.WARNING),
            diag(5, "info", Severity.INFORMATION, end=6),
        ]
    )
    out = hunk_annotations(f.hunks, found, classify(found, None))
    assert marks(out) == [
        (4, 4, "diag-error"),
        (4, 4, "diag-warning"),
        (5, 5, "diag-info"),
    ]
    (a,) = (x for x in out if x.hunk == 0)
    assert a.badges[0].text == "1 error, 1 warning, 1 info"
    (m,) = merge([("diagnostics", out)], len(f.hunks), f.hunks)
    assert len(m.marks) == 3 and m.badges[0].kind == "diagnostics"


def test_a_range_over_context_is_cut_into_runs_of_added_lines() -> None:
    new = "a\nb\nc\nd\ne\nf\ng\n"
    old = "a\nc\nd\nf\ng\n"  # b and e are added
    f = facts(old, new)
    found = findings_of([diag(1, "wide", end=7)])
    out = hunk_annotations(f.hunks, found, [None])
    assert sorted(marks(out)) == [(2, 2, "diag-error"), (5, 5, "diag-error")]


def test_with_a_record_only_new_ones_are_counted() -> None:
    f = facts(BASE, CHANGED)
    found = findings_of([diag(4, "old one"), diag(5, "new one"), diag(5, "new two")])
    before = findings_of([diag(40, "old one")])
    out = hunk_annotations(f.hunks, found, classify(found, before))
    (a,) = out
    assert a.badges[0].text == "2 new errors"
    assert len(a.marks) == 3  # the older one stays marked
    tips = sorted(m.tooltip for m in a.marks)
    assert (
        any("was there before" in t for t in tips) and sum(t.startswith("New") for t in tips) == 2
    )
    assert "1 more" in a.badges[0].tooltip


def test_only_older_ones_give_marks_but_no_badge() -> None:
    f = facts(BASE, CHANGED)
    found = findings_of([diag(4, "same")])
    (a,) = hunk_annotations(f.hunks, found, classify(found, found))
    assert a.badges == () and len(a.marks) == 1


def test_the_counts_come_from_every_finding_not_from_the_marks_that_fit() -> None:
    old = "x\n"
    new = "x\n" + "".join(f"y{i}\n" for i in range(700))
    f = facts(old, new)
    found = findings_of([diag(2 + i, f"m{i}") for i in range(700)])
    out = hunk_annotations(f.hunks, found, [None] * 700)
    (m,) = merge([("diagnostics", out)], len(f.hunks), f.hunks)
    assert len(m.marks) == 500
    assert m.badges[0].text == "700 errors"


def test_the_tooltip_has_message_source_and_code() -> None:
    f = facts(BASE, CHANGED)
    found = findings_of([diag(4, "undefined name", source="pyright", code="E5")])
    (a,) = hunk_annotations(f.hunks, found, [None])
    assert a.marks[0].tooltip == "undefined name (pyright E5)"


def test_annotate_says_not_checked_on_the_first_hunk_only_when_wanted() -> None:
    f = facts(BASE, CHANGED)
    out = hunk_annotations(f.hunks, (), [])  # hunks only: no finding
    assert out == []
    (a,) = annotations_for(f.hunks, (), None, checked=False, wanted=True)
    assert a.hunk == 0 and "not checked" in a.badges[0].text and not a.marks
    assert annotations_for(f.hunks, (), None, checked=True, wanted=True) == []
    assert annotations_for(f.hunks, (), None, checked=False, wanted=False) == []


def test_records_are_capped_per_project_and_in_all() -> None:
    r = Records(per_project=2, total=3)
    rec = Record({}, {})
    for i in range(4):
        r.add("p", f"cp{i}", rec)
    assert [r.get(f"cp{i}") is not None for i in range(4)] == [False, False, True, True]
    r.add("q", "q0", rec)
    r.add("q", "q1", rec)
    assert len(r) == 3 and r.get("cp2") is None and r.get("q1") is rec


def test_a_record_answers_for_checked_files_only() -> None:
    d = (diag(1),)
    who = frozenset({"srv"})
    rec = Record({"k1": d}, {"k1": who, "k2": who})
    assert rec.before("k1") == rec.before("k1", who) == d
    # a server that had not answered then has diagnostics now: nothing is claimed
    assert rec.before("k1", who | {"slow"}) is None
    assert rec.before("k2") == ()  # looked at, nothing found
    assert rec.before("k3") is None  # nobody looked: no claim


def test_equal_snapshots_ignore_the_text_and_the_record() -> None:
    a = Snapshot((diag(1),), 3, True, False, "text", None)
    b = Snapshot((diag(1),), 3, True, False, None, (diag(2),))
    assert a == b
    assert a != Snapshot((diag(1),), 4, True, False)
    assert Finding(1, 1, Severity.ERROR, "m").identity == ("", "", "m")


def test_equal_findings_on_unchanged_lines_use_up_the_old_count_first() -> None:
    # "dup" twice now: one on an unchanged line (line 1), one on a changed line (line 5);
    # it was there once before: the unchanged one was certainly it, the changed one is new
    now = findings_of([diag(1, "dup"), diag(5, "dup")])
    before = findings_of([diag(9, "dup")])
    assert classify(now, before, [4, 5]) == [BEFORE, NEW]
    # both on changed lines: in order, the first takes the old one
    assert classify(now, before, [1, 5]) == [BEFORE, NEW]
    # the unchanged one comes later in the file than the changed one: still it that was there
    now = findings_of([diag(2, "dup"), diag(8, "dup")])
    assert classify(now, before, [2, 3]) == [NEW, BEFORE]


def test_records_keep_the_start_of_the_newest_session_in_a_long_session() -> None:
    r = Records(per_project=3, total=50)
    rec = Record({}, {})
    r.add("p", "old-session", rec, "s0", "prompt")
    r.add("p", "first", rec, "s1", "prompt")
    for i in range(10):  # many prompts and manual ones of the same session
        r.add("p", f"later{i}", rec, "s1", "prompt")
    r.add("p", "manual", rec, "s1", "manual")
    for i in range(10):
        r.add("p", f"last{i}", rec, "s1", "prompt")
    assert r.get("first") is rec  # the list's default start
    assert r.get("manual") is rec  # a start the user set
    assert r.get("old-session") is None and r.get("later0") is None
    assert r.get("last9") is rec
    assert len([c for c in ("first", "manual", *[f"last{i}" for i in range(10)]) if r.get(c)]) == 3
