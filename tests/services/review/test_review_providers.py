"""The review assist's provider registry and runners (``services/review/providers.py``):
the fixed order, ids, change listeners, a failing / slow / wrong provider isolated,
cancellation passed through, actions."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Sequence
from pathlib import Path

import pytest
from tests.fake_review import FakeProvider

from untitled3000.core.diffdoc import from_texts
from untitled3000.core.review.annotations import DiffFacts, HunkAnnotation, facts_of
from untitled3000.services.review import ProviderRegistry, run_action, run_provider


def facts() -> DiffFacts:
    old = "a\nb\nc\n"
    new = "a\nB\nc\n"
    doc = from_texts(old, new)
    return facts_of(
        doc, path="a.txt", kind="working", worktree=Path("a.txt"), old_text=old, new_text=new
    )


# -- registry --------------------------------------------------------------------------------
def test_order_is_order_then_registration() -> None:
    reg = ProviderRegistry()
    reg.register(FakeProvider("late"), order=30)
    reg.register(FakeProvider("first"), order=10)
    reg.register(FakeProvider("second"), order=10)
    reg.register(FakeProvider("default"))
    assert [p.id for p in reg.providers()] == ["first", "second", "late", "default"]
    assert reg.get("late") is not None and reg.get("nope") is None


def test_invalid_and_taken_ids_are_refused() -> None:
    reg = ProviderRegistry()
    reg.register(FakeProvider("one"))
    with pytest.raises(ValueError, match="already registered"):
        reg.register(FakeProvider("one"))
    for bad in ("", "Upper", "has space", 'x"y'):
        with pytest.raises(ValueError, match="invalid"):
            reg.register(FakeProvider(bad))


def test_listeners_hear_registration_changes_and_removal() -> None:
    reg = ProviderRegistry()
    heard: list[str | None] = []
    sub = reg.subscribe(heard.append)
    handle = reg.register(FakeProvider("one"))
    reg.changed("one")
    reg.changed()
    handle.dispose()
    handle.dispose()  # twice: once
    assert heard == ["one", "one", None, "one"]
    assert reg.providers() == []
    sub.dispose()
    reg.changed()
    assert heard == ["one", "one", None, "one"]


def test_a_failing_listener_does_not_stop_the_others() -> None:
    reg = ProviderRegistry()
    heard: list[str | None] = []

    def bad(_pid: str | None) -> None:
        raise RuntimeError("boom")

    reg.subscribe(bad)
    reg.subscribe(heard.append)
    reg.changed("x")
    assert heard == ["x"]


# -- running ---------------------------------------------------------------------------------
def test_run_provider_returns_its_annotations() -> None:
    p = FakeProvider()
    got = asyncio.run(run_provider(p, facts()))
    assert got is not None and [a.hunk for a in got] == [0] and p.calls


def test_a_failing_provider_gives_none() -> None:
    # None, not (): the diff tab keeps what the provider said before about the document
    assert asyncio.run(run_provider(FakeProvider(fail=True), facts())) is None


def test_a_slow_provider_times_out() -> None:
    gate = threading.Event()  # never set
    p = FakeProvider(gate=gate)
    assert asyncio.run(run_provider(p, facts(), timeout=0.05)) is None
    assert p.cancelled == 1


class Odd:
    """Returns things that are not annotations."""

    def __init__(self, value: object) -> None:
        self.value = value

    @property
    def id(self) -> str:
        return "odd"

    async def annotate(self, facts: DiffFacts) -> Sequence[HunkAnnotation]:
        return self.value  # pyright: ignore[reportReturnType]


def test_wrong_results_are_dropped() -> None:
    f = facts()
    assert asyncio.run(run_provider(Odd(None), f)) == ()
    assert asyncio.run(run_provider(Odd(42), f)) is None  # not a sequence: a failure
    got = asyncio.run(run_provider(Odd([HunkAnnotation(0, reviewed=True), "x", None]), f))
    assert got == (HunkAnnotation(0, reviewed=True),)


def test_cancellation_goes_through() -> None:
    gate = threading.Event()
    p = FakeProvider(gate=gate)

    async def main() -> None:
        task = asyncio.ensure_future(run_provider(p, facts()))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert p.cancelled == 1


# -- actions ---------------------------------------------------------------------------------
def test_run_action_routes_to_the_provider() -> None:
    p = FakeProvider()
    f = facts()
    message = asyncio.run(run_action(p, "mark", f.hunks[0], "k0", f))
    assert message == "Hunk 1 marked" and p.actions == [("mark", 0, "k0")]
    assert p.reviewed == {0}


def test_run_action_errors_are_readable() -> None:
    f = facts()
    with pytest.raises(ValueError, match="offers no actions"):
        asyncio.run(run_action(Odd([]), "mark", f.hunks[0], None, f))  # pyright: ignore[reportArgumentType]
    p = FakeProvider()
    p.action_error = "Not now"
    with pytest.raises(ValueError, match="Not now"):
        asyncio.run(run_action(p, "mark", f.hunks[0], None, f))


def test_run_action_cleans_the_message() -> None:
    class Loud(FakeProvider):
        async def on_action(self, action, hunk, key, facts):  # pyright: ignore[reportIncompatibleMethodOverride]
            return "done\n\u202e" + "x" * 500

    f = facts()
    message = asyncio.run(run_action(Loud(), "mark", f.hunks[0], None, f))
    assert message is not None and message.startswith("done x") and len(message) == 200
