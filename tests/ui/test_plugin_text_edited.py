"""``text_edited`` (Plugin API 1.7.0) without windows: the bookkeeping of
``ui/plugins/view_events.py`` over fake editors and the manual dispatcher, and the Event a
plugin handler gets. In the real editor: ``test_plugin_view_events_ui.py`` (GUI)."""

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
from untitled3000.ui.plugins.view_events import MAX_PENDING_EDITS, RawEdit, ViewEvents
from untitled3000.ui.plugins.wx_api import PluginRuntime, WxView, widget_of


@dataclass(eq=False)
class FakeEditor:
    """A UTF-8 text with the few Scintilla calls the bookkeeping makes."""

    name: str
    text: str = ""
    alive: bool = True
    bound: dict[str, Callable[..., None]] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.alive

    def CountCharacters(self, a: int, b: int) -> int:
        return len(self.text.encode()[a:b].decode())

    # the "Scintilla" side: edit the text, then notify (like STC_MOD_* after the change)
    def insert(self, char_pos: int, text: str, *, lines: int = 0, origin: str = "user") -> None:
        byte = len(self.text[:char_pos].encode())
        self.text = self.text[:char_pos] + text + self.text[char_pos:]
        raw = RawEdit(True, byte, len(text.encode()), len(text), lines, origin)  # type: ignore[arg-type]
        self.bound["text_edited"](self, raw)

    def delete(self, char_pos: int, n: int, *, lines: int = 0) -> None:
        byte = len(self.text[:char_pos].encode())
        gone = self.text[char_pos : char_pos + n]
        self.text = self.text[:char_pos] + self.text[char_pos + n :]
        self.bound["text_edited"](
            self, RawEdit(False, byte, len(gone.encode()), len(gone), lines, "user")
        )

    def load(self) -> None:
        self.bound["text_edited"](self, None)


def fake_bind(ed: FakeEditor, kind: str, noted: Callable[..., None]) -> Callable[[], None]:
    assert kind not in ed.bound
    ed.bound[kind] = noted

    def unbind() -> None:
        del ed.bound[kind]

    return unbind


class Rig:
    def __init__(self, *editors: FakeEditor) -> None:
        self.d = ManualDispatcher()
        self.editors = list(editors)
        self.got: list[tuple[str, api.TextEdit]] = []
        self.events = ViewEvents(
            dispatcher=self.d,
            emit=lambda kind, ed: None,
            views=lambda: self.editors,
            clock=lambda: self.d.now,
            bind=fake_bind,  # type: ignore[arg-type]
            emit_edit=lambda ed, edit: self.got.append((ed.name, edit)),
        )


@pytest.fixture
def rig() -> Rig:
    return Rig(FakeEditor("a"), FakeEditor("b"))


def test_nothing_is_hooked_without_a_listener(rig: Rig) -> None:
    rig.events.listen("text_changed")
    assert all("text_edited" not in ed.bound for ed in rig.editors)
    sub = rig.events.listen("text_edited")
    assert rig.events.hooked("text_edited") == 2
    late = FakeEditor("late")
    rig.events.view_added(late)
    assert "text_edited" in late.bound
    sub.dispose()
    assert rig.events.hooked("text_edited") == 0


def test_every_edit_is_an_event_in_order_with_character_offsets(rig: Rig) -> None:
    rig.events.listen("text_edited")
    a, _b = rig.editors
    a.insert(0, "ąę")
    a.insert(2, "x")
    a.insert(3, "\n", lines=1)
    a.delete(1, 2)
    assert rig.got == []  # never inside the notification
    rig.d.run_pending()
    assert [e for _n, e in rig.got] == [
        api.TextEdit("insert", 0, 2),
        api.TextEdit("insert", 2, 1),
        api.TextEdit("insert", 3, 1, 1),
        api.TextEdit("delete", 1, 2),
    ]


def test_undo_origin_and_far_edits(rig: Rig) -> None:
    rig.events.listen("text_edited")
    a, _b = rig.editors
    a.insert(0, "x" * 50)
    a.insert(10, "é", origin="undo")  # an edit before the anchor
    a.delete(50, 1)  # one past it
    rig.d.run_pending()
    assert [(e.kind, e.pos, e.origin) for _n, e in rig.got] == [
        ("insert", 0, "user"),
        ("insert", 10, "undo"),
        ("delete", 50, "user"),
    ]


def test_a_file_load_is_not_an_event_and_resets_the_offsets(rig: Rig) -> None:
    rig.events.listen("text_edited")
    a, _b = rig.editors
    a.insert(0, "abc")
    rig.d.run_pending()
    a.text = "é" * 10  # the editor loads a document
    a.load()
    a.insert(10, "z")
    rig.d.run_pending()
    assert [e.pos for _n, e in rig.got] == [0, 10]


def test_a_burst_is_capped_per_delivery(rig: Rig) -> None:
    rig.events.listen("text_edited")
    a, _b = rig.editors
    for i in range(MAX_PENDING_EDITS + 50):
        a.insert(i, "x")
    rig.d.run_pending()
    assert len(rig.got) == MAX_PENDING_EDITS
    a.insert(0, "y")  # the next burst is fine
    rig.d.run_pending()
    assert len(rig.got) == MAX_PENDING_EDITS + 1


def test_edits_after_the_last_listener_or_of_a_closed_editor_are_dropped(rig: Rig) -> None:
    sub = rig.events.listen("text_edited")
    a, b = rig.editors
    a.insert(0, "x")
    b.insert(0, "y")
    b.alive = False
    rig.d.run_pending()
    assert [n for n, _e in rig.got] == ["a"]
    a.insert(1, "z")
    sub.dispose()
    rig.d.run_pending()
    assert len(rig.got) == 1


def test_a_moved_editor_keeps_its_pending_edits(rig: Rig) -> None:
    rig.events.listen("text_edited")
    a, _b = rig.editors
    a.insert(0, "x")
    moved = FakeEditor("a2", text=a.text)
    rig.events.view_moved(a, moved)
    a.alive = False
    assert not a.bound and "text_edited" in moved.bound
    rig.d.run_pending()
    assert [(n, e.kind) for n, e in rig.got] == [("a2", "insert")]
    moved.insert(1, "y")  # offsets restart from the start of the new editor
    rig.d.run_pending()
    assert [e.pos for _n, e in rig.got] == [0, 1]


# -- through the host: events.on, the Event a handler gets ---------------------------------------
def _host(ed: FakeEditor, d: ManualDispatcher) -> Any:
    host: Any = SimpleNamespace(reported=[])
    host.report = lambda record, what, exc: host.reported.append(what)
    host.event_hub = PluginEvents(host)
    host.ui = SimpleNamespace(
        view_events=ViewEvents(
            dispatcher=d,
            emit=lambda kind, e: host.event_hub.emit_view_event(kind, e),
            views=lambda: [ed],
            clock=lambda: d.now,
            bind=fake_bind,  # type: ignore[arg-type]
            emit_edit=lambda e, edit: host.event_hub.emit_edit_event(e, edit),
        )
    )
    return host


def test_events_on_text_edited_gives_view_path_and_edit() -> None:
    ed = FakeEditor("a")
    ed.buffer = Buffer()  # type: ignore[attr-defined]
    d = ManualDispatcher()
    host = _host(ed, d)
    rt = PluginRuntime(host, SimpleNamespace(name="fx", manifest=SimpleNamespace(version="1")))  # type: ignore[arg-type]
    got: list[api.Event] = []
    sub = rt.events.on("text_edited", got.append)
    assert "text_edited" in ed.bound and "text_changed" not in ed.bound
    ed.insert(0, "a")
    d.run_pending()
    (ev,) = got
    assert ev.name == "text_edited" and ev.edit == api.TextEdit("insert", 0, 1)
    assert isinstance(ev.view, WxView) and widget_of(ev.view) is ed
    sub.dispose()
    assert not ed.bound


def test_a_raising_handler_does_not_stop_the_others() -> None:
    ed = FakeEditor("a")
    ed.buffer = Buffer()  # type: ignore[attr-defined]
    d = ManualDispatcher()
    host = _host(ed, d)
    rt = PluginRuntime(host, SimpleNamespace(name="fx", manifest=SimpleNamespace(version="1")))  # type: ignore[arg-type]
    got: list[api.Event] = []

    def bad(_ev: api.Event) -> None:
        raise RuntimeError("boom")

    rt.events.on("text_edited", bad)
    rt.events.on("text_edited", got.append)
    ed.insert(0, "a")
    ed.insert(1, "b")
    d.run_pending()
    assert [e.edit.pos for e in got if e.edit] == [0, 1]
    assert host.reported == ["text_edited handler failed"] * 2


def test_the_api_names() -> None:
    assert tuple(map(int, api.VERSION.split("."))) >= (1, 7, 0)
    assert "text_edited" in api.EVENTS
    assert api.Event("x").edit is None
    assert "point_of" in api.View.__abstractmethods__


def test_a_burst_beyond_the_cap_says_how_many_were_left_out(rig: Rig) -> None:
    rig.events.listen("text_edited")
    a, _b = rig.editors
    for i in range(MAX_PENDING_EDITS + 50):
        a.insert(i, "x")
    rig.d.run_pending()
    edits = [e for _n, e in rig.got]
    assert len(edits) == MAX_PENDING_EDITS
    assert [e.dropped for e in edits[:-1]] == [0] * (MAX_PENDING_EDITS - 1)
    assert edits[-1].dropped == 50
    a.insert(0, "y")  # the next delivery starts clean, with correct offsets
    rig.d.run_pending()
    last = rig.got[-1][1]
    assert last.dropped == 0 and last.pos == 0
    a.insert(5, "z")
    rig.d.run_pending()
    assert rig.got[-1][1].pos == 5


# -- the Scintilla handler (bind_editor) with fake notifications ----------------------------------
class _Evt:
    def __init__(self, mt: int, pos: int, n: int, text: str = "", lines: int = 0) -> None:
        self.mt, self.pos, self.n, self.text, self.lines = mt, pos, n, text, lines

    def Skip(self) -> None:
        pass

    def GetModificationType(self) -> int:
        return self.mt

    def GetLength(self) -> int:
        return self.n

    def GetPosition(self) -> int:
        return self.pos

    def GetString(self) -> str:
        return self.text

    def GetLinesAdded(self) -> int:
        return self.lines


class _Owner:
    def __init__(self) -> None:
        self.recording: object = None
        self.journal_paused = False

    def records(self, view: object) -> bool:
        return view is self.recording


class _StcEditor:
    def __init__(self, owner: _Owner) -> None:
        self.owner = owner
        self.handler: Callable[[Any], None] | None = None

    def Bind(self, _event: object, handler: Callable[[Any], None]) -> None:
        self.handler = handler

    def Unbind(self, _event: object, handler: object = None) -> None:
        self.handler = None

    def __bool__(self) -> bool:
        return True

    def CountCharacters(self, a: int, b: int) -> int:
        return b - a


def test_only_the_recording_view_of_a_document_reports_an_edit() -> None:
    import wx.stc as stc

    from untitled3000.ui.plugins.view_events import bind_editor

    owner = _Owner()
    first, second = _StcEditor(owner), _StcEditor(owner)
    owner.recording = first
    got: list[tuple[object, RawEdit | None]] = []
    for ed in (first, second):
        bind_editor(ed, "text_edited", lambda e, raw: got.append((e, raw)))  # type: ignore[arg-type]
    evt = _Evt(stc.STC_MOD_INSERTTEXT | stc.STC_PERFORMED_USER, 3, 1, "a")
    assert first.handler and second.handler
    first.handler(evt)
    second.handler(evt)  # the same notification reaches every view of the document
    assert [e for e, _r in got] == [first]
    raw = got[0][1]
    assert raw is not None and raw.insert and raw.byte == 3 and raw.nchars == 1
    owner.journal_paused = True  # a load: told to forget the offsets, not an edit
    first.handler(evt)
    assert got[1] == (first, None)


def test_a_handler_that_swaps_the_listener_does_not_hand_the_rest_to_the_new_one(
    rig: Rig,
) -> None:
    a, _b = rig.editors
    sub = rig.events.listen("text_edited")
    late: list[api.TextEdit] = []

    def first_handler(ed: Any, edit: api.TextEdit) -> None:
        rig.got.append((ed.name, edit))
        if len(rig.got) == 1:  # unload the only listener, load another, mid-delivery
            sub.dispose()
            rig.events.listen("text_edited")
            rig.events._emit_edit = lambda e, ed2: late.append(ed2)  # type: ignore[assignment]

    rig.events._emit_edit = first_handler
    a.insert(0, "x")
    a.insert(1, "y")
    a.insert(2, "z")
    rig.d.run_pending()
    assert len(rig.got) == 1 and late == []  # the stale rest went nowhere
    a.insert(3, "w")  # the new listener hears new edits, with correct offsets
    rig.d.run_pending()
    assert [e.pos for e in late] == [3]


def test_a_moved_editor_extends_its_pending_edits(rig: Rig) -> None:
    rig.events.listen("text_edited")
    a, _b = rig.editors
    a.insert(0, "x")
    moved = FakeEditor("a2", text=a.text)
    rig.events.view_added(moved)  # the new editor exists (hooked) and has an edit of its own
    moved.insert(1, "y")
    rig.events.view_moved(a, moved)
    rig.d.run_pending()
    assert [(n, e.pos) for n, e in rig.got] == [("a2", 0), ("a2", 1)]  # old first, then new
