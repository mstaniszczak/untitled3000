"""The complexity provider (``services/review/complexity.py``): annotations, the cache,
cancellation, settings and the registration (``ui/review_assist.py``)."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest
from tests.core.semantic_diff.helpers import facts

from untitled3000.core.review.annotations import merge
from untitled3000.core.semantic_diff.model import Cancelled
from untitled3000.core.settings import Settings, parse_settings_object
from untitled3000.services.review import ProviderRegistry, run_provider
from untitled3000.services.review.complexity import (
    ComplexityProvider,
    ComplexitySettings,
    settings_of,
)

OLD = "def f(a):\n    return a\n"
NEW = "def f(a):\n" + "    if a:\n        pass\n" * 5 + "    return a\n"


def run(provider: ComplexityProvider, f: Any) -> Any:
    return asyncio.run(run_provider(provider, f))


def test_a_clear_rise_gets_a_badge_that_survives_the_merge() -> None:
    f = facts(OLD, NEW)
    (a,) = run(ComplexityProvider(), f)
    assert a.hunk == 0 and a.badges[0].kind == "complexity" and a.badges[0].text == "f: 1 → 6"
    (m,) = merge([("complexity", [a])], len(f.hunks))
    assert m.badges[0].text == "f: 1 → 6" and "Cyclomatic" in m.badges[0].tooltip


def test_nothing_for_a_small_rise_a_fall_or_other_files() -> None:
    two = "def f(a):\n" + "    if a:\n        pass\n" * 2 + "    return a\n"
    assert run(ComplexityProvider(), facts(OLD, two)) == ()  # +2 < 3
    assert run(ComplexityProvider(), facts(NEW, OLD)) == ()
    assert run(ComplexityProvider(), facts(OLD, NEW, path="notes.txt")) == ()
    assert run(ComplexityProvider(), facts(OLD, None)) == ()
    assert run(ComplexityProvider(ComplexitySettings(min_increase=6)), facts(OLD, NEW)) == ()


def test_off_with_zero() -> None:
    p = ComplexityProvider(ComplexitySettings(min_increase=0, warn=1))
    assert run(p, facts(OLD, NEW)) == ()
    assert run(p, facts(None, NEW)) == ()


def test_a_new_file_uses_the_warn_limit() -> None:
    assert run(ComplexityProvider(), facts(None, NEW)) == ()  # 6 < 10
    (a,) = run(ComplexityProvider(ComplexitySettings(warn=6)), facts(None, NEW))
    assert a.badges[0].text == "f: new → 6"
    assert run(ComplexityProvider(ComplexitySettings(warn=7)), facts(None, NEW)) == ()


def test_text_that_does_not_parse_says_nothing() -> None:
    assert run(ComplexityProvider(), facts(OLD, NEW + "def (:\n")) == ()
    assert run(ComplexityProvider(), facts("def (:\n", NEW)) == ()
    big = NEW + "x = 1\n" * 30_000
    assert run(ComplexityProvider(), facts(OLD, big)) == ()


def test_an_unchanged_side_is_not_parsed_twice() -> None:
    p = ComplexityProvider()
    run(p, facts(OLD, NEW))
    assert p.sides.parses == 2
    run(p, facts(OLD, NEW))
    assert p.sides.parses == 2
    run(p, facts(OLD, NEW + "# more\n"))  # only the new side is new
    assert p.sides.parses == 3


def test_a_cancelled_run_is_not_cached() -> None:
    p = ComplexityProvider()
    stop = threading.Event()
    stop.set()
    with pytest.raises(Cancelled):
        p.compute(facts(OLD, NEW), ComplexitySettings(), stop)
    assert p.sides.parses == 1
    run(p, facts(OLD, NEW))
    assert p.sides.parses == 3


def test_cancelling_the_task_sets_the_flag() -> None:
    entered = threading.Event()
    release = threading.Event()
    flags: list[threading.Event] = []

    class Slow(ComplexityProvider):
        def compute(self, facts: Any, settings: Any, stop: threading.Event) -> list[Any]:
            flags.append(stop)
            entered.set()
            release.wait(5)
            return []

    async def scenario() -> None:
        task = asyncio.ensure_future(Slow().annotate(facts(OLD, NEW)))
        while not entered.is_set():
            await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert flags[0].is_set()
        release.set()

    asyncio.run(scenario())


def test_settings_snapshot() -> None:
    s = Settings()
    s.set_layer("default", parse_settings_object({}))
    assert settings_of(s.get) == ComplexitySettings(3, 10)
    s.set_layer(
        "user",
        parse_settings_object({"review": {"complexity_min_increase": 5, "complexity_warn": -2}}),
    )
    assert settings_of(s.get) == ComplexitySettings(5, 0)
    s.set_layer(
        "user",
        parse_settings_object(
            {"review": {"complexity_min_increase": "x", "complexity_warn": True}}
        ),
    )
    assert settings_of(s.get) == ComplexitySettings(3, 10)


def test_the_defaults_in_default_settings_match_the_code() -> None:
    import re
    from pathlib import Path

    from untitled3000.services.review import complexity as mod

    text = (Path(mod.__file__).parents[2] / "data" / "default_settings.jsonc").read_text(
        encoding="utf-8"
    )
    for key, want in (
        ("complexity_min_increase", ComplexitySettings().min_increase),
        ("complexity_warn", ComplexitySettings().warn),
    ):
        m = re.search(rf'"{key}":\s*(\d+),', text)
        assert m is not None and int(m.group(1)) == want


class FakeApp:
    def __init__(self) -> None:
        self.settings = Settings()
        self.settings.set_layer("default", parse_settings_object({}))


def test_install_registers_order_60_and_reruns_on_a_setting() -> None:
    from untitled3000.ui.review_assist import install_complexity

    app = FakeApp()
    reg = ProviderRegistry()
    install_complexity(app, reg)
    provider = reg.get("complexity")
    assert isinstance(provider, ComplexityProvider)
    seen: list[str | None] = []
    reg.subscribe(seen.append)
    app.settings.set_layer("user", parse_settings_object({"editor": {"font_size": 20}}))
    assert seen == []
    app.settings.set_layer("user", parse_settings_object({"review": {"complexity_warn": 4}}))
    assert seen == ["complexity"] and provider.settings.warn == 4
    app.settings.set_layer(
        "user", parse_settings_object({"review": {"complexity_min_increase": 0}})
    )
    assert provider.settings.min_increase == 0
