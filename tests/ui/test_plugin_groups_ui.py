"""``Window.groups`` / ``focus_group`` (Plugin API 1.2.0) with real split tab groups. Without
windows: ``test_plugin_groups.py``."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from tests.ui.conftest import pump
from untitled3000.ui.plugins.wx_api import PluginRuntime, WxWindow, widget_of

pytestmark = pytest.mark.gui


def _window(frame: Any) -> WxWindow:
    record = SimpleNamespace(name="vim", manifest=SimpleNamespace(version="1.0.0"))
    rt = PluginRuntime(frame.app.plugins, record)  # type: ignore[arg-type]
    return WxWindow(frame, rt)


def test_two_split_groups(u3k: Any) -> None:
    frame = u3k
    w = _window(frame)
    left = w.new_file("left", title="L")
    right = w.new_file("right", title="R")
    assert len(w.groups()) == 1
    assert frame.run_command("view.split_right")
    pump(lambda: False, timeout=0.1)
    groups = w.groups()
    assert len(groups) == 2
    assert groups[0].views == [left] and groups[1].views == [right]
    assert groups[1].active_view == right
    (x0, y0, w0, _h0), (x1, y1, _w1, _h1) = groups[0].rect, groups[1].rect
    assert x0 == 0 and y0 == y1 == 0 and x1 >= x0 + w0  # side by side
    assert w.active_group() == 1
    assert w.focus_group("left")
    assert w.active_group() == 0
    assert w.active_view() == left
    assert not w.focus_group("left")  # no wrap-around
    assert not w.focus_group("up")
    assert w.focus_group("next")
    assert w.active_view() == right
    assert w.focus_group("previous")
    assert w.active_view() == left
    assert w.focus_group(1)
    assert w.active_view() == right
    assert not w.focus_group(2)


def test_focus_group_command(u3k: Any) -> None:
    """``view.focus_group`` (keys, other plugins) picks the group as ``Window.focus_group``."""
    frame = u3k
    w = _window(frame)
    left = w.new_file("left", title="L")
    right = w.new_file("right", title="R")
    assert not frame.run_command("view.focus_group", {"direction": "left"})  # one group
    assert frame.run_command("view.split_right")
    pump(lambda: False, timeout=0.1)
    status = frame.status.GetStatusText

    def run(args: dict[str, Any]) -> None:
        assert frame.run_command("view.focus_group", args)
        pump(lambda: False, timeout=0.02)

    run({"direction": "left"})
    assert w.active_view() == left
    run({"direction": "left"})
    assert w.active_view() == left and "No tab group left" in status(0)
    run({"direction": "next"})
    assert w.active_view() == right
    run({"direction": "previous"})
    assert w.active_view() == left
    run({})  # "next" by default
    assert w.active_view() == right
    run({"group": 0})
    assert w.active_view() == left
    run({"group": 2})
    assert w.active_view() == left and "No tab group 2 (there are 2)" in status(0)
    run({"direction": "top"})
    assert "direction must be one of left, right, up, down, next, previous" in status(0)


def test_view_activate_brings_a_tab_to_the_front(u3k: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """``View.activate`` (API 1.3.0): the tab selected in its group, that group active; the
    window raised and the focus moved only with ``focus=True``; False once closed."""
    frame = u3k
    w = _window(frame)
    left = w.new_file("left", title="L")
    right = w.new_file("right", title="R")
    assert frame.run_command("view.split_right")
    pump(lambda: False, timeout=0.1)
    other = w.new_file("other", title="O")  # into the active (right) group, shown there
    assert [g.active_view for g in w.groups()] == [left, other]
    selected: list[bool] = []
    raised: list[bool] = []
    select_page = frame.notebook.select_page

    def spy(page: Any, *, focus: bool = False) -> None:
        selected.append(focus)
        select_page(page, focus=focus)

    monkeypatch.setattr(frame.notebook, "select_page", spy)
    monkeypatch.setattr(frame, "Raise", lambda: raised.append(True))

    assert left.activate(focus=False)
    assert w.active_view() == left and w.active_group() == 0
    assert (selected, raised) == ([False], [])
    assert right.activate()  # not the shown tab of its group
    assert w.active_view() == right and w.active_group() == 1
    assert [g.active_view for g in w.groups()] == [left, right]
    assert (selected, raised) == ([False, True], [True])
    assert right.activate()  # already in front: still True
    with pytest.raises(TypeError):
        left.activate(focus="yes")  # type: ignore[arg-type]

    ed = widget_of(other)
    assert frame.close_view(ed)
    pump(lambda: not other.is_alive, timeout=1)
    assert not other.activate()
    assert w.active_view() == right


def test_view_activate_an_opened_file(u3k: Any, tmp_path: Any) -> None:
    frame = u3k
    w = _window(frame)
    f = tmp_path / "a.txt"
    f.write_text("hello\n", encoding="utf-8")
    got: list[Any] = []
    w.open_file(f, then=got.append)
    assert pump(lambda: bool(got), timeout=5)
    untitled = w.new_file("x")
    assert w.active_view() == untitled
    assert got[0].activate()
    shown = w.active_view()
    assert shown == got[0] and shown is not None and shown.path == f
    assert untitled.activate(focus=False)
    assert w.active_view() == untitled


def test_groups_over_floating_windows(u3k: Any) -> None:
    """Plugin API 1.5: a floating window's groups are in ``groups()`` with ``window`` set."""
    frame = u3k
    w = _window(frame)
    main = w.new_file("m", title="M")
    moved = w.new_file("f", title="F")
    assert frame.run_command("tab.move_to_new_window")  # acts on the active tab: ``moved``
    pump(lambda: False, timeout=0.1)
    area = frame.areas.floating()[0]
    groups = w.groups()
    assert [g.window for g in groups] == [0, area.window_id]
    assert [g.index for g in groups] == [0, 1]
    assert groups[0].views == [main] and groups[1].views == [moved]
    assert w.active_group() == 1 and w.active_view() == moved
    assert w.focus_group(0)
    assert w.active_group() == 0 and w.active_view() == main
    assert w.focus_group(1)
    assert w.active_group() == 1 and w.active_view() == moved
    assert not w.focus_group(2)
    assert not w.focus_group("left")  # directions stay inside the floating window
