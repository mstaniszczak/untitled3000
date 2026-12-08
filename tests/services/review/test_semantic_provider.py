"""The semantic diff provider (``services/review/semantic.py``): verdicts → annotations,
the cache, cancellation, settings, and its registration (``ui/review_assist.py``)."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import pytest
from tests.core.semantic_diff.helpers import facts

from untitled3000.core.review.annotations import MAX_SHORT, FileTexts, merge, utf16_len
from untitled3000.core.semantic_diff import Options
from untitled3000.core.semantic_diff import python as py
from untitled3000.core.settings import Settings, parse_settings_object
from untitled3000.services.review import ProviderRegistry, run_provider
from untitled3000.services.review import semantic as sem
from untitled3000.services.review.semantic import (
    SemanticProvider,
    SemanticSettings,
    fit,
    settings_of,
)

OLD = "import os\nimport sys\n\n\ndef f(a, b):\n    value = a+b\n    return value\n"
FILLER = "".join(f"\n\nX{i} = {i}\n" for i in range(6))


def run(provider: SemanticProvider, f: Any) -> Any:
    return asyncio.run(run_provider(provider, f))


def test_cosmetic_hunk_badge_and_collapsed_summary() -> None:
    f = facts(OLD, OLD.replace("a+b", "a + b"))
    (a,) = run(SemanticProvider(), f)
    assert a.hunk == 0 and [b.kind for b in a.badges] == ["cosmetic"]
    h = f.hunks[0]
    assert a.collapsed == f"cosmetic: {h.last_row - h.first_row + 1} lines"
    # the merge keeps it (badge kind, summary)
    (m,) = merge([("semantic", [a])], len(f.hunks))
    assert m.collapsed == a.collapsed and m.badges[0].text == "cosmetic"


def test_no_fold_when_collapse_is_off() -> None:
    p = SemanticProvider(SemanticSettings(collapse=False))
    (a,) = run(p, facts(OLD, OLD.replace("a+b", "a + b")))
    assert a.collapsed is None and a.badges[0].kind == "cosmetic"


def test_real_change_says_nothing() -> None:
    assert run(SemanticProvider(), facts(OLD, OLD.replace("a+b", "a-b"))) == ()


def test_reordered_imports_badge_is_not_folded() -> None:
    (a,) = run(
        SemanticProvider(),
        facts(OLD, OLD.replace("import os\nimport sys", "import sys\nimport os")),
    )
    assert [(b.kind, b.text) for b in a.badges] == [("imports", "imports reordered")]
    assert a.collapsed is None


def test_rename_badge() -> None:
    (a,) = run(SemanticProvider(), facts(OLD, OLD.replace("value", "total")))
    (b,) = a.badges
    assert b.kind == "rename" and b.text == "looks like rename value → total (1 place)"
    assert a.collapsed is None


def test_moved_badges_name_the_other_place() -> None:
    movable = "def moved():\n    return 1\n"
    old = movable + FILLER
    new = FILLER.lstrip("\n") + "\n\n" + movable
    anns = run(SemanticProvider(), facts(old, new))
    texts = sorted(b.text for a in anns for b in a.badges)
    assert len(texts) == 2
    assert texts[0] == "moved from line 1" and texts[1].startswith("moved to line ")
    assert all(a.collapsed is None for a in anns)
    # across files
    other = FileTexts("pkg/other.py", "", movable)
    (a,) = run(SemanticProvider(), facts("X = 1\n\n\n" + movable, "X = 1\n", others=(other,)))
    # another module: never "moved unchanged"; the tooltip names the place and says why
    assert a.badges[0].text == "moved (scope or order changed)"
    assert "pkg/other.py, line 1" in a.badges[0].tooltip
    assert "check that it still behaves the same" in a.badges[0].tooltip


def test_moved_past_a_use_says_the_order_changed() -> None:
    old = "def f():\n    return 1\n" + FILLER + "\n\nx = f()\n"
    new = FILLER.lstrip("\n") + "\n\nx = f()\n\n\ndef f():\n    return 1\n"
    texts = {b.text for a in run(SemanticProvider(), facts(old, new)) for b in a.badges}
    assert texts == {"moved (scope or order changed)"}


def test_whitespace_fallback_tooltip() -> None:
    (a,) = run(SemanticProvider(), facts("a:  1\n", "a: 1\n", path="conf.yaml"))
    assert a.badges[0].kind == "cosmetic" and "not read as code" in a.badges[0].tooltip
    # YAML indentation is not cosmetic
    assert run(SemanticProvider(), facts("a:\n  b: 1\n", "a:\nb: 1\n", path="c.yaml")) == ()


def test_settings_reach_the_analysis() -> None:
    f = facts(OLD, OLD.replace("    return value\n", "    return value  # done\n"))
    assert len(run(SemanticProvider(), f)) == 1
    strict = SemanticProvider(SemanticSettings(Options(comments=False)))
    assert run(strict, f) == ()


def test_associations_pick_the_language() -> None:
    f = facts("def f(:\n    pass\n", "def f(:\n  pass\n", path="tool.cfgpy")
    # not Python: indentation-free? no — unknown languages keep the indentation
    assert run(SemanticProvider(), f) == ()
    js = facts("a = 1;\n", "  a = 1;\n", path="x.cfgpy")
    p = SemanticProvider(SemanticSettings(associations=(("*.cfgpy", "javascript"),)))
    assert [b.kind for a in run(p, js) for b in a.badges] == ["cosmetic"]


def test_cache_by_content() -> None:
    p = SemanticProvider()
    f = facts(OLD, OLD.replace("a+b", "a + b"))
    first = run(p, f)
    assert p.runs == 1
    assert run(p, facts(OLD, OLD.replace("a+b", "a + b"), path="pkg/app.py")) == first
    assert p.runs == 1 and p.cache.hits == 1
    run(p, facts(OLD, OLD.replace("a+b", "a  +  b")))
    assert p.runs == 2
    # bounded
    for i in range(sem.CACHE_SIZE + 5):
        run(p, facts(OLD, OLD.replace("a+b", "a+ b") + f"# {i}\n"))
    assert len(p.cache) == sem.CACHE_SIZE


def test_cancelled_with_its_document(monkeypatch: pytest.MonkeyPatch) -> None:
    started = threading.Event()
    stopped: list[bool] = []
    real = sem.analyze

    def slow(*args: Any, cancel: Any = None, **kw: Any) -> Any:
        started.set()
        deadline = time.monotonic() + 10
        while not cancel() and time.monotonic() < deadline:
            time.sleep(0.01)
        stopped.append(cancel())
        return real(*args, cancel=cancel, **kw)

    monkeypatch.setattr(sem, "analyze", slow)
    p = SemanticProvider()

    async def go() -> None:
        task = asyncio.ensure_future(p.annotate(facts(OLD, OLD.replace("a+b", "a + b"))))
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    deadline = time.monotonic() + 10
    while not stopped and time.monotonic() < deadline:
        time.sleep(0.01)
    assert stopped == [True]
    assert len(p.cache) == 0  # a cancelled analysis is not kept


def test_big_side_gets_only_the_whitespace_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(py, "MAX_AST_CHARS", 20)
    (a,) = run(SemanticProvider(), facts(OLD, OLD.replace("a+b", "a+b ")))
    assert "not read as code" in a.badges[0].tooltip
    assert run(SemanticProvider(), facts(OLD, OLD.replace("a+b", "a-b"))) == ()


def test_fit_keeps_the_count() -> None:
    long = "a_really_long_identifier_name_for_testing"
    text = fit("looks like rename ", long, long + "_2", " (12 places)")
    assert utf16_len(text) <= MAX_SHORT and text.endswith(" (12 places)") and "…" in text
    assert fit("p ", "x", "y", " s") == "p x → y s"


def test_settings_snapshot() -> None:
    s = Settings()
    s.set_layer("default", parse_settings_object({}))
    assert settings_of(s.get) == SemanticSettings()
    s.set_layer(
        "user",
        parse_settings_object(
            {
                "review": {
                    "comments_are_cosmetic": False,
                    "docstrings_are_cosmetic": True,
                    "collapse_cosmetic": False,
                },
                "files": {"associations": {"*.x": "python"}},
            }
        ),
    )
    got = settings_of(s.get)
    assert got.options == Options(comments=False, docstrings=True)
    assert not got.collapse and got.associations == (("*.x", "python"),)


class FakeApp:
    def __init__(self) -> None:
        self.settings = Settings()
        self.settings.set_layer("default", parse_settings_object({}))


def test_install_registers_order_20_and_reruns_on_a_setting() -> None:
    from untitled3000.ui.review_assist import install_providers

    app = FakeApp()
    reg = ProviderRegistry()
    install_providers(app, reg)
    provider = reg.get("semantic")
    assert isinstance(provider, SemanticProvider)
    seen: list[str | None] = []
    reg.subscribe(seen.append)
    app.settings.set_layer("user", parse_settings_object({"editor": {"font_size": 20}}))
    assert seen == []
    app.settings.set_layer("user", parse_settings_object({"review": {"collapse_cosmetic": False}}))
    assert seen == ["semantic"] and provider.settings.collapse is False
