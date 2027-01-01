"""The window's extension points (``ui/extensions.py``, ``ui/subsystems.py``): a dummy
subsystem (``tests/ui/dummy_subsystem.py``) registers a pane, a status field, a context key,
a workspace hook and a menu entry; park / resume / discard / close reach the hook."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import wx

from tests.ui import dummy_subsystem
from tests.ui.conftest import new_window, pump, wait_project
from untitled3000.core.commands import CommandRegistry
from untitled3000.core.paths import normalize_path
from untitled3000.core.settings import parse_settings_object
from untitled3000.ui import subsystems
from untitled3000.ui.context_keys import all_context_keys
from untitled3000.ui.extensions import StatusField, StatusFields

DUMMY = "tests.ui.dummy_subsystem"


@pytest.fixture
def with_dummy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subsystems, "SUBSYSTEMS", (*subsystems.SUBSYSTEMS, DUMMY))


@pytest.fixture
def frame(u3k: Any, with_dummy: None) -> Any:
    """A window built with the dummy subsystem installed (like the built-in ones)."""
    u3k.app.registry.register_set(dummy_subsystem.COMMANDS)
    frame = new_window(u3k.app)
    frame.SetSize((2400, 900))  # room for every status field (clicks hit real rects)
    frame.SendSizeEvent()
    # Windows clamps a window to the display: on a small one the fields are squeezed and
    # their rects overlap, so the clicks below would hit the wrong field
    need = sum(w for w in frame._status_widths if w > 0) + 400
    width = frame.GetSize().width
    assert width >= need, f"the window got {width} px (display too small?), needs {need} px"
    pump(lambda: frame.status.GetFieldRect(frame.ext.status.index("dummy")).width > 50)
    return frame


def events(frame: Any, *kinds: str) -> list[tuple[Any, ...]]:
    return [e for e in frame.ext.get("dummy").events if not kinds or e[0] in kinds]


def test_subsystem_context_key_and_docs(frame: Any) -> None:
    frame.new_file()
    keys = frame.context_keys()
    assert keys["dummy_active"] is True
    assert "micropython_connected" in keys  # the built-in subsystem is still there
    assert set(keys) == set(all_context_keys())


def test_status_field_after_the_builtin_ones(frame: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    st = frame.ext.status
    # MicroPython (order 10, board 11, target 12, mount 13), the debug session (20) and the
    # container packages copy (25, ui/docker_packages) keep their places; the review requests
    # counter (order 50, ui/forge/inbox.py) comes after the dummy (also 50, registered earlier:
    # subsystems are installed before the forge bridge); the Claude actions' waiting prompt / active
    # target field (41, ui/bridge/actions) comes before the dummy; the reviewed hunks counter of a
    # diff tab (26, ui/reviewed) right after the copy, then the coverage run (27, ui/coverage_run)
    assert (st.index("device"), st.index("debug"), st.index("dummy")) == (9, 13, 18)
    assert st.index("board") == 10  # the board of the active file (ui/micropython)
    assert st.index("target") == 11  # the active target, with 2+ targets (ui/micropython)
    assert st.index("mount") == 12  # the mounted folder (ui/micropython)
    assert st.index("docker_packages") == 14 and st.index("review_state") == 15
    assert st.index("coverage_run") == 16 and st.index("claude_prompt") == 17
    assert st.index("reviews") == 19
    assert frame.status.GetFieldsCount() == 20
    # the board, the target, the mount, debug, the copy, the reviewed counter, the coverage
    # run, the Claude prompt and the review requests counter: no room while empty
    assert frame._status_widths[9:] == [170, 0, 0, 0, 0, 0, 0, 0, 0, 90, 0]
    st.set("dummy", "● 2 terminals")
    assert frame.status.GetStatusText(18) == "● 2 terminals"
    assert st.text("dummy") == "● 2 terminals"

    popped: list[list[tuple[str, str]]] = []

    def popup(self: StatusFields, entries: list[tuple[str, str]], pos: wx.Point) -> None:
        popped.append(entries)
        self._run_command(entries[0][1])

    monkeypatch.setattr(StatusFields, "_popup", popup)
    rect = frame.status.GetFieldRect(18)
    center = wx.Point(rect.x + rect.width // 2, rect.y + rect.height // 2)
    assert st.click(center)
    assert popped == [[("Ping", "dummy.ping")]]
    assert events(frame, "ping") == [("ping",)]
    st.set("dummy", "")
    assert not st.click(center)  # an empty field ignores clicks


def test_collapsing_field_takes_room_only_with_text(frame: Any) -> None:
    clicks: list[wx.Point] = []
    frame.ext.add_status_field(
        StatusField("late", 120, order=30, collapse_when_empty=True, on_click=clicks.append)
    )
    st = frame.ext.status
    assert st.index("late") == 17 and st.index("dummy") == 19  # sorted by order
    assert st.index("reviews") == 20
    assert frame.status.GetFieldsCount() == 21
    assert frame._status_widths[17] == 0
    st.set("late", "busy")
    assert frame._status_widths[17] == 120
    assert frame.status.GetStatusText(17) == "busy"
    rect = frame.status.GetFieldRect(17)
    assert st.click(wx.Point(rect.x + 2, rect.y + 2))
    assert len(clicks) == 1
    st.set("late", "")
    assert frame._status_widths[17] == 0


def test_status_fields_before_the_bar_exists() -> None:
    st = StatusFields(fixed=3)
    d = st.add(StatusField("b", 10, order=20))
    st.add(StatusField("a", 10, order=10))
    st.set("a", "x")  # remembered until attach
    assert (st.index("a"), st.index("b"), st.count()) == (3, 4, 5)
    assert st.text("a") == "x"
    with pytest.raises(ValueError):
        st.add(StatusField("a", 5))
    with pytest.raises(KeyError):
        st.set("nope", "x")
    d.dispose()
    assert st.count() == 4
    with pytest.raises(KeyError):
        st.index("b")


def test_pane_is_built_when_shown_and_kept_in_the_layout(frame: Any) -> None:
    frame.after_layout_change()
    assert events(frame, "pane_shown") == []  # hidden by default
    frame.panes.show("dummy", True)
    frame.after_layout_change()
    assert events(frame, "pane_shown") == [("pane_shown",)]
    assert "name=dummy;" in frame.panes.save()  # saved with the per-project layout
    frame.apply_chrome_theme()
    assert ("theme",) in events(frame)


def test_menu_contribution(frame: Any) -> None:
    bar = frame.GetMenuBar()
    labels = [bar.GetMenuLabelText(i) for i in range(bar.GetMenuCount())]
    # a new menu goes before Preferences and Help, which always close the menu bar
    assert labels[-3:] == ["Dummy Menu", "Preferences", "Help"]
    menu = bar.GetMenu(labels.index("Dummy Menu"))
    assert [i.GetItemLabelText() for i in menu.GetMenuItems()] == ["Ping the Dummy"]


def test_park_and_resume_call_the_workspace_hook(frame: Any, tmp_path: Path) -> None:
    a, b = tmp_path / "wa", tmp_path / "wb"
    a.mkdir()
    b.mkdir()
    A, B = normalize_path(a), normalize_path(b)
    frame.workspace.load(a)
    wait_project(frame)
    frame.workspace.switch(b)
    wait_project(frame)
    frame.workspace.switch(a)  # warm
    wait_project(frame)
    assert events(frame, "shown", "parked", "discarded") == [
        ("shown", A, False),
        ("parked", A),
        ("shown", B, False),
        ("parked", B),
        ("shown", A, True),
    ]


def _keep_warm(frame: Any, n: int) -> None:
    frame.app.settings.set_layer("user", parse_settings_object({"projects": {"keep_warm": n}}))


def test_pinned_workspace_is_parked_even_with_keep_warm_zero(frame: Any, tmp_path: Path) -> None:
    a, b = tmp_path / "pa", tmp_path / "pb"
    a.mkdir()
    b.mkdir()
    A, B = normalize_path(a), normalize_path(b)
    _keep_warm(frame, 0)
    dummy = frame.ext.get("dummy")
    dummy.pinned.add(A)  # e.g. a live terminal
    frame.workspace.load(a)
    wait_project(frame)
    frame.workspace.switch(b)
    wait_project(frame)
    assert [ws.root for ws in frame.workspace.warm.values()] == [A]  # parked, not freed
    frame.workspace.switch(a)
    wait_project(frame)
    # keep_warm = 0: freed once its session is on disk
    assert pump(lambda: events(frame, "parked", "discarded")[-1] == ("discarded", B))
    assert ("shown", A, True) in events(frame)
    dummy.pinned.clear()
    frame.workspace.switch(b)
    wait_project(frame)
    assert pump(lambda: events(frame, "parked", "discarded")[-1] == ("discarded", A))
    assert frame.workspace.warm == {}


def test_eviction_skips_pinned_workspaces(frame: Any, tmp_path: Path) -> None:
    roots = []
    for name in ("ea", "eb", "ec", "ed"):
        (tmp_path / name).mkdir()
        roots.append(normalize_path(tmp_path / name))
    _keep_warm(frame, 1)
    frame.ext.get("dummy").pinned.add(roots[0])
    frame.workspace.load(roots[0])
    wait_project(frame)
    for r in roots[1:]:
        frame.workspace.switch(r)
        wait_project(frame)
    # warm: ea (pinned, not counted) + ec (the one allowed); eb was the oldest unpinned one
    assert pump(lambda: [ws.root for ws in frame.workspace.warm.values()] == [roots[0], roots[2]])
    assert events(frame, "discarded") == [("discarded", roots[1])]


def test_close_warnings_ask_before_the_window_closes(frame: Any, answers: Any) -> None:
    dummy = frame.ext.get("dummy")
    dummy.warnings = ["Claude Code is running in wa"]
    answers.confirms = [False]
    frame.Close()
    pump(lambda: False, timeout=0.05)
    assert frame and frame in frame.app.windows  # cancelled
    assert answers.kinds() == ["confirm"]
    assert "Claude Code is running in wa" in answers.calls[0][1]
    assert ("close",) not in dummy.events
    answers.confirms = [True]
    frame.Close()
    assert pump(lambda: not frame)
    assert ("close",) in dummy.events


def test_no_warnings_no_question(frame: Any, answers: Any) -> None:
    dummy = frame.ext.get("dummy")
    frame.Close()
    assert pump(lambda: not frame)
    assert answers.calls == []
    assert dummy.events[-1] == ("close",)


def test_subsystem_commands_and_documented_keys(with_dummy: None, monkeypatch: Any) -> None:
    from untitled3000.ui.commands import register_builtin_commands

    reg = CommandRegistry()
    register_builtin_commands(reg)
    assert reg.get("dummy.ping") is not None
    assert all_context_keys()["dummy_active"]
    monkeypatch.setattr(dummy_subsystem, "CONTEXT_KEYS", {"editor_focus": "clash"})
    with pytest.raises(ValueError):
        all_context_keys()


def test_status_message_field_keeps_room_in_a_narrow_window(frame: Any) -> None:
    from untitled3000.core.status_layout import MIN_MESSAGE

    # every field shown: the fixed fields add up to about a 1280 px window
    frame.SetSize((1280, 860))
    frame.SendSizeEvent()
    frame._apply_status_widths()
    bar = frame.status
    # the drawn width: the bar's own field gaps / size grip are accounted for too (after
    # the follow-up fit, for a native bar that lays the fields out a little later)
    pump(lambda: bar.GetFieldRect(0).width >= MIN_MESSAGE, timeout=1)
    assert bar.GetFieldRect(0).width >= MIN_MESSAGE, frame._status_fitted
    assert frame._status_widths[0] == -1  # the requested widths are kept as they were
    frame.SetSize((2400, 860))
    frame.SendSizeEvent()
    frame._apply_status_widths()
    assert frame._status_fitted == frame._status_widths  # room enough: nothing shrinks
