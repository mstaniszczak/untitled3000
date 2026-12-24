"""``text_changed`` / ``caret_moved`` (Plugin API 1.2.0) without windows: the bookkeeping of
``ui/plugins/view_events.py`` over fake editors and the manual dispatcher — nothing hooked
without listeners, debounce, throttle, unhooking. In the real editor:
``test_plugin_view_events_ui.py`` (GUI)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000 import api
from untitled3000.core.async_bridge import ManualDispatcher
from untitled3000.core.buffer import Buffer
from untitled3000.ui.plugins.event_hub import PluginEvents
from untitled3000.ui.plugins.view_events import CARET_INTERVAL, ViewEvents
from untitled3000.ui.plugins.wx_api import PluginRuntime, WxView, widget_of


@dataclass(eq=False)
class FakeEditor:
    name: str
    alive: bool = True
    caret: int = 0
    anchor: int = 0
    bound: dict[str, Callable[[Any], None]] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.alive

    # what _selection reads
    def GetSelections(self) -> int:
        return 1

    def GetMainSelection(self) -> int:
        return 0

    def GetSelectionNCaret(self, _i: int) -> int:
        return self.caret

    def GetSelectionNAnchor(self, _i: int) -> int:
        return self.anchor

    # the "Scintilla" side
    def edit(self) -> None:
        self.bound["text_changed"](self)

    def move(self, pos: int) -> None:
        self.caret = self.anchor = pos
        self.bound["caret_moved"](self)


def fake_bind(ed: FakeEditor, kind: str, noted: Callable[[Any], None]) -> Callable[[], None]:
    assert kind not in ed.bound
    ed.bound[kind] = noted

    def unbind() -> None:
        del ed.bound[kind]

    return unbind


class Rig:
    def __init__(self, *editors: FakeEditor) -> None:
        self.d = ManualDispatcher()
        self.editors = list(editors)
        self.got: list[tuple[str, str, int]] = []
        self.events = ViewEvents(
            dispatcher=self.d,
            emit=lambda kind, ed: self.got.append((kind, ed.name, ed.caret)),
            views=lambda: self.editors,
            delay=lambda: 0.3,
            clock=lambda: self.d.now,
            bind=fake_bind,  # type: ignore[arg-type]
        )


@pytest.fixture
def rig() -> Rig:
    return Rig(FakeEditor("a"), FakeEditor("b"))


def test_nothing_is_hooked_without_listeners(rig: Rig) -> None:
    assert all(not ed.bound for ed in rig.editors)
    late = FakeEditor("late")
    rig.events.view_added(late)
    assert not late.bound


def test_first_listener_hooks_every_editor_last_one_unhooks(rig: Rig) -> None:
    one = rig.events.listen("text_changed")
    two = rig.events.listen("text_changed")
    assert rig.events.hooked("text_changed") == 2
    assert rig.events.hooked("caret_moved") == 0
    late = FakeEditor("late")
    rig.events.view_added(late)
    assert "text_changed" in late.bound and "caret_moved" not in late.bound
    one.dispose()
    one.dispose()  # twice: counted once
    assert rig.events.hooked("text_changed") == 3
    two.dispose()
    assert rig.events.hooked("text_changed") == 0
    assert all(not ed.bound for ed in [*rig.editors, late])


def test_text_changed_is_debounced_per_editor(rig: Rig) -> None:
    rig.events.listen("text_changed")
    a, b = rig.editors
    a.edit()
    rig.d.advance(0.2)
    a.edit()  # typing on: the event waits for the pause
    b.edit()
    rig.d.advance(0.2)
    assert rig.got == []
    rig.d.advance(0.1)  # 0.3 s after the last edits
    assert rig.got == [("text_changed", "a", 0), ("text_changed", "b", 0)]
    rig.d.advance(5)
    assert len(rig.got) == 2  # one per pause


def test_text_changed_of_a_closed_editor_or_after_the_last_listener(rig: Rig) -> None:
    sub = rig.events.listen("text_changed")
    a, b = rig.editors
    a.edit()
    b.edit()
    a.alive = False  # closed meanwhile
    rig.d.advance(0.3)
    assert rig.got == [("text_changed", "b", 0)]
    b.edit()
    sub.dispose()
    rig.d.advance(1)
    assert rig.got == [("text_changed", "b", 0)]


def test_caret_moved_is_throttled_and_reports_where_it_ended(rig: Rig) -> None:
    rig.events.listen("caret_moved")
    a, _b = rig.editors
    a.move(1)
    rig.d.run_pending()  # the first one at once (after the notification returned)
    assert rig.got == [("caret_moved", "a", 1)]
    a.move(2)
    a.move(3)
    a.move(4)
    rig.d.run_pending()
    assert len(rig.got) == 1  # within the interval: waits
    rig.d.advance(CARET_INTERVAL)
    assert rig.got == [("caret_moved", "a", 1), ("caret_moved", "a", 4)]
    rig.d.advance(1)
    a.move(4)  # an update that moved nothing
    rig.d.advance(1)
    assert len(rig.got) == 2
    a.anchor = 0  # a selection change counts
    a.bound["caret_moved"](a)
    rig.d.advance(1)
    assert len(rig.got) == 3


def test_caret_moved_per_editor(rig: Rig) -> None:
    rig.events.listen("caret_moved")
    a, b = rig.editors
    a.move(5)
    b.move(7)
    rig.d.run_pending()
    assert rig.got == [("caret_moved", "a", 5), ("caret_moved", "b", 7)]


def test_destroyed_editors_are_forgotten(rig: Rig) -> None:
    rig.events.listen("caret_moved")
    a, _b = rig.editors
    a.alive = False
    rig.events.view_added(FakeEditor("c"))
    assert rig.events.hooked("caret_moved") == 2


# -- through the host: events.on, the Event a handler gets -----------------------------------
def test_events_on_hooks_the_editors_and_handlers_get_view_and_pos() -> None:
    ed = FakeEditor("a")
    ed.buffer = Buffer()  # type: ignore[attr-defined]
    ed.GetCurrentPos = lambda: ed.caret  # type: ignore[attr-defined]
    ed.GetLength = lambda: 100  # type: ignore[attr-defined]
    ed.CountCharacters = lambda a, b: b - a  # type: ignore[attr-defined]
    d = ManualDispatcher()
    host: Any = SimpleNamespace()
    host.event_hub = PluginEvents(host)
    host.ui = SimpleNamespace(
        view_events=ViewEvents(
            dispatcher=d,
            emit=lambda kind, e: host.event_hub.emit_view_event(kind, e),
            views=lambda: [ed],
            clock=lambda: d.now,
            bind=fake_bind,  # type: ignore[arg-type]
        )
    )
    record = SimpleNamespace(name="vim", manifest=SimpleNamespace(version="1.0.0"))
    rt = PluginRuntime(host, record)  # type: ignore[arg-type]
    got: list[api.Event] = []
    with pytest.raises(ValueError, match="unknown event"):
        rt.events.on("text_typed", got.append)
    sub = rt.events.on("caret_moved", got.append)
    rt.events.on("text_changed", got.append)
    assert set(ed.bound) == {"caret_moved", "text_changed"}
    ed.move(3)
    d.run_pending()
    ed.edit()
    d.advance(1)
    assert [(e.name, e.pos) for e in got] == [("caret_moved", 3), ("text_changed", None)]
    assert all(isinstance(e.view, WxView) and widget_of(e.view) is ed for e in got)
    sub.dispose()
    assert set(ed.bound) == {"text_changed"}


def test_a_moved_editor_hands_its_hooks_and_pending_events_to_the_new_one(rig: Rig) -> None:
    """A tab moved to another window = a new editor of the same document: the old one is
    unhooked, the new one hooked, and the events still on their way arrive for it."""
    rig.events.listen("text_changed")
    rig.events.listen("caret_moved")
    a, _b = rig.editors
    a.edit()
    a.move(3)
    rig.d.run_pending()  # the first caret event goes out at once
    assert rig.got == [("caret_moved", "a", 3)]
    a.move(5)  # within the interval: waits
    moved = FakeEditor("a2", caret=5, anchor=5)
    rig.events.view_moved(a, moved)
    a.alive = False
    assert not a.bound
    assert set(moved.bound) == {"text_changed", "caret_moved"}
    rig.d.advance(CARET_INTERVAL + 0.3)
    assert sorted(rig.got[1:]) == [("caret_moved", "a2", 5), ("text_changed", "a2", 5)]


def test_moving_an_editor_without_listeners_hooks_nothing(rig: Rig) -> None:
    a, _b = rig.editors
    moved = FakeEditor("a2")
    rig.events.view_moved(a, moved)
    assert not moved.bound
