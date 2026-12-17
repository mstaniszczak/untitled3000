"""The diagnostics provider (``services/review/diagnostics.py``): the new side must be the
file the diagnostics were made for, the quiet badge, new / was there before."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

from tests.core.semantic_diff.helpers import facts
from tests.core.test_review_diagnostics import diag

from untitled3000.core.diagnostics import Severity
from untitled3000.core.diffdoc import from_texts
from untitled3000.core.review.annotations import DiffFacts, facts_of, merge
from untitled3000.core.review.diagnostics import Snapshot
from untitled3000.services.review import run_provider
from untitled3000.services.review.diagnostics import DiagnosticsProvider


def full(old: str, new: str, path: Path) -> DiffFacts:
    """Facts of the whole-file document the diff tab shows (every line, hunks apart)."""
    doc = from_texts(old, new)
    return facts_of(doc, path="m.py", kind="working", worktree=path, old_text=old, new_text=new)


OLD = "a\nb\nc\n"
NEW = "a\nb\nadded\nc\n"


def make(tmp_path: Path, *, on_disk: str | None = NEW, **kw: Any) -> DiffFacts:
    path = tmp_path / "pkg" / "app.py"
    path.parent.mkdir(exist_ok=True)
    if on_disk is not None:
        path.write_text(on_disk, encoding="utf-8")
    return replace(facts(OLD, NEW), worktree=path, **kw)


class Taker:
    def __init__(self, snap: Snapshot | None) -> None:
        self.snap = snap
        self.asked: list[tuple[Path, str | None]] = []

    async def __call__(self, path: Path, checkpoint: str | None) -> Snapshot | None:
        self.asked.append((path, checkpoint))
        return self.snap


def run(provider: DiagnosticsProvider, f: DiffFacts) -> Any:
    return asyncio.run(run_provider(provider, f))


def test_marks_on_the_added_line_when_the_disk_is_the_new_side(tmp_path: Path) -> None:
    f = make(tmp_path)
    take = Taker(Snapshot((diag(3, "boom"), diag(1, "elsewhere")), checked=True))
    out = run(DiagnosticsProvider(take), f)
    (m,) = merge([("diagnostics", out)], len(f.hunks), f.hunks)
    assert [(k.first, k.last, k.kind) for k in m.marks] == [(3, 3, "diag-error")]
    assert m.badges[0].text == "1 error"
    assert take.asked == [(f.worktree, None)]


def test_nothing_when_the_new_side_is_not_the_file(tmp_path: Path) -> None:
    f = make(tmp_path, on_disk="a\nb\nchanged since\nc\n")
    assert run(DiagnosticsProvider(Taker(Snapshot((diag(3),), checked=True))), f) == ()
    f = make(tmp_path, on_disk=None)  # no file
    assert run(DiagnosticsProvider(Taker(Snapshot((diag(3),), checked=True))), f) == ()
    assert (
        run(DiagnosticsProvider(Taker(Snapshot((diag(3),), checked=True))), facts(OLD, NEW)) == ()
    )


def test_an_open_tab_is_compared_by_its_buffer_not_the_disk(tmp_path: Path) -> None:
    f = make(tmp_path, on_disk="something else\n")  # disk differs: a tab with unsaved edits
    same = Snapshot((diag(3),), 5, True, False, NEW)
    out = run(DiagnosticsProvider(Taker(same)), f)
    assert out[0].marks[0].first == 3
    typed = Snapshot((diag(3),), 6, True, False, "a\nb\nX\nc\n")  # the buffer moved on
    assert run(DiagnosticsProvider(Taker(typed)), f) == ()
    too_big = Snapshot((diag(3),), 6, True, False, None)  # open, text not taken
    assert run(DiagnosticsProvider(Taker(too_big)), make(tmp_path)) == ()


def test_a_file_nobody_checked_gets_a_badge_on_the_first_hunk_only(tmp_path: Path) -> None:
    old = "".join(f"l{i}\n" for i in range(40))
    new = old.replace("l2\n", "l2\nx\n").replace("l30\n", "l30\ny\n")
    path = tmp_path / "m.py"
    path.write_text(new, encoding="utf-8")
    f = replace(full(old, new, path))
    assert len(f.hunks) == 2
    out = run(DiagnosticsProvider(Taker(Snapshot(wanted=True))), f)
    assert [a.hunk for a in out] == [0] and "not checked" in out[0].badges[0].text
    assert run(DiagnosticsProvider(Taker(Snapshot(wanted=False))), f) == ()
    assert run(DiagnosticsProvider(Taker(Snapshot(checked=True, wanted=True))), f) == ()


def test_the_checkpoint_is_passed_and_new_ones_are_told_from_old(tmp_path: Path) -> None:
    f = make(tmp_path, checkpoint="cp-1")
    snap = Snapshot(
        (diag(3, "old one"), diag(3, "new one")), checked=True, before=(diag(9, "old one"),)
    )
    take = Taker(snap)
    (a,) = run(DiagnosticsProvider(take), f)
    assert take.asked[0][1] == "cp-1"
    assert a.badges[0].text == "1 new error" and len(a.marks) == 2
    # a checkpoint without a record (before None): no claim, both counted
    (b,) = run(DiagnosticsProvider(Taker(Snapshot(snap.diagnostics, checked=True))), f)
    assert b.badges[0].text == "2 errors"


def test_off_and_a_closing_editor_say_nothing(tmp_path: Path) -> None:
    f = make(tmp_path)
    snap = Snapshot((diag(3),), checked=True)
    assert run(DiagnosticsProvider(Taker(snap), lambda: False), f) == ()
    assert run(DiagnosticsProvider(Taker(None)), f) == ()
    assert run(DiagnosticsProvider(Taker(Snapshot(checked=True))), f) == ()


def test_hints_are_not_shown(tmp_path: Path) -> None:
    f = make(tmp_path)
    snap = Snapshot((diag(3, "hint", Severity.HINT),), checked=True)
    assert run(DiagnosticsProvider(Taker(snap)), f) == ()


class FakeApp:
    def __init__(self) -> None:
        from untitled3000.core.settings import Settings, parse_settings_object

        self.settings = Settings()
        self.settings.set_layer("default", parse_settings_object({}))


def test_install_registers_order_80_and_follows_the_setting() -> None:
    from untitled3000.core.settings import parse_settings_object
    from untitled3000.services.review import ProviderRegistry
    from untitled3000.ui.review_assist import checkpoint_taken, install_diagnostics

    app = FakeApp()
    reg = ProviderRegistry()
    install_diagnostics(app, reg)
    provider = reg.get("diagnostics")
    assert isinstance(provider, DiagnosticsProvider) and provider.enabled()
    assert [e.order for e in reg._entries if e.provider is provider] == [80]  # pyright: ignore[reportPrivateUsage]
    seen: list[str | None] = []
    reg.subscribe(seen.append)
    app.settings.set_layer("user", parse_settings_object({"editor": {"font_size": 20}}))
    assert seen == []
    app.settings.set_layer("user", parse_settings_object({"review": {"diagnostics": False}}))
    assert seen == ["diagnostics"] and not provider.enabled()
    checkpoint_taken(app, "cp-1", Path("x"))  # off: nothing is recorded (and nothing breaks)


def test_the_default_setting_is_on() -> None:
    import re

    from untitled3000.services.review import diagnostics as mod

    text = (Path(mod.__file__).parents[2] / "data" / "default_settings.jsonc").read_text(
        encoding="utf-8"
    )
    assert re.search(r'"diagnostics":\s*true,', text)
