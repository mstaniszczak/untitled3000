"""core/save_participants.py — ordering, timeouts and settings of save participants
(vectors: tests/vectors/save_participants/*)."""

from __future__ import annotations

from dataclasses import dataclass

from untitled3000.core.save_participants import (
    DEFAULT_ORDER,
    ParticipantSpec,
    applies,
    parse_save_order,
    participant_timeout,
    run_order,
    save_limits,
)


@dataclass
class Entry:
    name: str
    spec: ParticipantSpec


def test_run_order_works_on_any_item_type() -> None:
    items = [
        Entry("black", ParticipantSpec("black_format", 20, ("python",), 1)),
        Entry("isort", ParticipantSpec("isort_format", 10, ("python",), 2)),
        Entry("md", ParticipantSpec("md_tidy", 1, ("markdown",), 3)),
    ]
    assert [e.name for e in run_order(items, lambda e: e.spec, "python")] == ["isort", "black"]
    swapped = run_order(items, lambda e: e.spec, "python", ("black_format",))
    assert [e.name for e in swapped] == ["black", "isort"]
    assert [e.name for e in run_order(items, lambda e: e.spec, "markdown")] == ["md"]


def test_defaults() -> None:
    spec = ParticipantSpec("p")
    assert spec.order == DEFAULT_ORDER and applies(spec, "anything")
    assert not applies(ParticipantSpec("p", languages=("python",)), "plain")


def test_timeout_and_limits() -> None:
    lim = save_limits(None, None, None)
    assert (lim.timeout_s, lim.budget_s, lim.close_budget_s) == (5.0, 10.0, 5.0)
    assert participant_timeout(None, lim.timeout_s, lim.budget_s, 9.0) == 1.0
    assert participant_timeout(-1, 3.0, 10.0, 0.0) == 3.0
    assert save_limits(float("nan"), 2500.0, 7000).budget_s == 2.5
    assert save_limits(float("nan"), 0, 0).timeout_s == 5.0


def test_parse_save_order() -> None:
    assert parse_save_order(("a", "b")) == ("a", "b")
    assert parse_save_order({"a": 1}) == ()
