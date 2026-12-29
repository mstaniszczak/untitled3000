"""GUI scenarios of the Live chart pane (ui/micropython/chart.py) against the fake board: a
program prints numbers -> the page gets the series; a hidden pane parses nothing; pause, clear
and the view the page asks for; Export CSV writes the buffer (the save dialog is replaced).
The page's JavaScript is not driven here: its messages go to the pane's own handler and the
model it sends is checked, not pixels. The parser itself: tests/core/test_mpy_chart.py."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tests.fake_micropython import FakeBoard
from tests.ui.conftest import pump
from tests.ui.test_micropython_ui import board, configure, text, wait_text, write  # noqa: F401

PROGRAM = """\
for i in range(20):
    print(f"a:{i} b:{i * 2}")
print("done")
"""
COLUMNS = """\
print("1 2 3")
print("4 5 6")
print("not numbers")
print("7,8,9")
print("done")
"""


def _pane(frame: Any) -> Any:
    return frame.panes.pane("mpy_chart").window


def _show(frame: Any) -> Any:
    assert frame.run_command("micropython.toggle_live_chart")
    assert frame.panes.is_shown("mpy_chart")
    pane = _pane(frame)
    assert pump(lambda: pane.active)
    return pane


def _run(frame: Any, board_: FakeBoard, tmp_path: Path, code: str) -> None:
    path = write(tmp_path / "proj" / "prog.py", code)
    configure(frame, board_)
    frame.open_file(path)
    assert pump(lambda: frame.find_view(path) is not None)
    assert frame.run_command("micropython.run_current_file")
    wait_text(frame, "done", timeout=10)
    assert pump(lambda: frame.micropython.running is None, timeout=5)


def test_command_toggles_the_pane_and_the_tap(u3k: Any) -> None:
    assert not u3k.panes.is_shown("mpy_chart")
    pane = _pane(u3k)
    assert not pane.active and pane.buffer is None and u3k.micropython.output_taps == []
    _show(u3k)
    assert pane.buffer is not None and u3k.micropython.output_taps == [pane.on_output]
    assert u3k.run_command("micropython.toggle_live_chart")
    assert pump(lambda: not pane.active)
    assert pane.buffer is None and u3k.micropython.output_taps == []  # nothing kept or tapped


def test_a_program_prints_named_series(u3k: Any, board: FakeBoard, tmp_path: Path) -> None:  # noqa: F811
    pane = _show(u3k)
    _run(u3k, board, tmp_path, PROGRAM)
    assert pump(lambda: pane.last_model is not None and pane.last_model["buffered"] == 20, 10)
    model = pane.last_model
    assert model["names"] == ["a", "b"]
    assert model["lo"][0] == [float(i) for i in range(20)]
    assert model["lo"][1] == [float(i * 2) for i in range(20)]
    assert model["t"] == sorted(model["t"])
    assert pane.sent >= 1 and pane.page.built
    assert "a:19 b:38" in text(u3k)  # the REPL shows the output as before


def test_columns_and_noise(u3k: Any, board: FakeBoard, tmp_path: Path) -> None:  # noqa: F811
    pane = _show(u3k)
    _run(u3k, board, tmp_path, COLUMNS)
    assert pump(lambda: pane.buffer is not None and len(pane.buffer) == 3, 10)
    assert pane.buffer.names == ["1", "2", "3"]
    assert pump(lambda: pane.last_model is not None and pane.last_model["buffered"] == 3)
    assert pane.last_model["lo"][2] == [3.0, 6.0, 9.0]


def test_a_hidden_pane_parses_nothing(u3k: Any, board: FakeBoard, tmp_path: Path) -> None:  # noqa: F811
    pane = _pane(u3k)
    _run(u3k, board, tmp_path, PROGRAM)
    assert pane.parsed_chunks == 0 and pane.buffer is None and pane.sent == 0
    assert u3k.micropython.output_taps == []
    _show(u3k)  # showing starts empty: nothing was kept while hidden
    assert pane.buffer is not None and len(pane.buffer) == 0
    assert u3k.run_command("micropython.toggle_live_chart")
    assert pump(lambda: not pane.active)
    parsed = pane.parsed_chunks
    _run(u3k, board, tmp_path, PROGRAM.replace("done", "done again"))
    assert pane.parsed_chunks == parsed


def test_pause_clear_and_the_pages_view(u3k: Any, board: FakeBoard, tmp_path: Path) -> None:  # noqa: F811
    pane = _show(u3k)
    _run(u3k, board, tmp_path, PROGRAM)
    assert pump(lambda: pane.last_model is not None and pane.last_model["buffered"] == 20, 10)
    pane.handle_command({"op": "view", "window": "samples", "value": 5, "width": 400})
    assert pane.window == ("samples", 5.0, 400)
    assert pane.last_model["count"] == 5 and pane.last_model["lo"][0] == [
        15.0,
        16.0,
        17.0,
        18.0,
        19.0,
    ]
    pane.handle_command({"op": "view", "window": "all", "value": 0, "width": 50})
    assert len(pane.last_model["t"]) == 20  # fewer samples than buckets: every one is drawn
    pane.handle_command({"op": "pause", "on": True})
    assert pane.paused and pane.last_model["paused"]
    sent = pane.sent
    pane.on_output("a:100\n", "repl")  # the buffer keeps filling, the page is left alone
    assert pump(lambda: len(pane.buffer) == 21)
    assert pump(lambda: False, 0.4) is False and pane.sent == sent
    # a new window while paused still shows what was on screen, not the newer sample
    pane.handle_command({"op": "view", "window": "samples", "value": 3, "width": 400})
    assert pane.last_model["lo"][0] == [17.0, 18.0, 19.0] and pane.last_model["paused"]
    sent = pane.sent
    pane.handle_command({"op": "pause", "on": False})
    assert pane.sent == sent + 1 and pane.last_model["buffered"] == 21
    pane.handle_command({"op": "format_disk"})  # refused, nothing happens
    pane.handle_command({"op": "clear"})
    assert len(pane.buffer) == 0 and pane.last_model["names"] == []


def test_stderr_is_not_data(u3k: Any) -> None:
    pane = _show(u3k)
    pane.on_output("1 2 3\n", "stderr")
    pane.flush()
    assert len(pane.buffer) == 0
    pane.on_output("1 2 3\n", "stdout")
    pane.flush()
    assert len(pane.buffer) == 1


def test_export_csv_writes_the_buffer(u3k: Any, board: FakeBoard, tmp_path: Path) -> None:  # noqa: F811
    pane = _show(u3k)
    _run(u3k, board, tmp_path, PROGRAM)
    assert pump(lambda: pane.buffer is not None and len(pane.buffer) == 20, 10)
    pane.handle_command({"op": "view", "window": "samples", "value": 3, "width": 100})
    target = tmp_path / "out" / "chart.csv"
    target.parent.mkdir()
    pane._ask_path = lambda: target  # type: ignore[method-assign]  # the native save dialog
    assert u3k.run_command("micropython.export_chart_csv")
    assert pump(lambda: pane.exported == target, 5)
    lines = target.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "time_s,a,b"
    assert len(lines) == 21  # the whole buffer, not the visible window
    assert lines[-1].endswith(",19.0,38.0")


def test_export_asks_nothing_when_empty_or_cancelled(u3k: Any, tmp_path: Path) -> None:
    pane = _show(u3k)
    asked: list[int] = []
    pane._ask_path = lambda: asked.append(1)  # type: ignore[method-assign]
    assert not pane.export_csv() and not asked  # nothing buffered: no dialog
    pane.on_output("1 2\n", "repl")
    assert not pane.export_csv() and asked  # cancelled
    assert pane.exported is None


def test_export_and_clear_need_the_pane(u3k: Any) -> None:
    assert not u3k.panes.is_shown("mpy_chart")
    assert not u3k.run_command("micropython.export_chart_csv")  # disabled while hidden
    assert not u3k.run_command("micropython.clear_live_chart")
    _show(u3k)
    assert u3k.run_command("micropython.clear_live_chart")


def test_max_points_setting_bounds_the_buffer(u3k: Any) -> None:
    from untitled3000.core.settings import parse_settings_object

    u3k.app.settings.set_layer(
        "user", parse_settings_object({"micropython": {"chart_max_points": 150}})
    )
    pane = _show(u3k)
    assert pane.buffer.max_points == 150
    pane.on_output("".join(f"{i}\n" for i in range(400)), "repl")
    pane.flush()
    assert len(pane.buffer) == 150


def test_the_page_loads_and_asks_for_its_view(u3k: Any) -> None:
    """With a web view engine the real page loads, says ready and posts its first view
    (window + plot width); without one this is skipped."""
    import pytest

    from untitled3000.ui import webview as shared

    if not shared.webview_available():
        pytest.skip("no web view engine")
    pane = _show(u3k)
    seen: list[Any] = []
    original = pane.handle_command
    pane.handle_command = lambda data: (seen.append(data), original(data))[1]  # type: ignore[method-assign]
    assert pump(lambda: pane.page.ready, 20)
    assert pump(lambda: any(d.get("op") == "view" for d in seen if isinstance(d, dict)), 10)
    view = next(d for d in seen if d.get("op") == "view")
    assert view["window"] == "all" and 50 <= view["width"] <= 2000
    pane.on_output("x:1 y:2\n", "repl")
    assert pump(lambda: pane.last_model is not None and pane.last_model["names"] == ["x", "y"], 5)


def test_a_flood_is_queued_bounded_and_parsed_by_the_tick(u3k: Any) -> None:
    from untitled3000.core import mpy_chart
    from untitled3000.ui.micropython import chart as chart_mod

    pane = _show(u3k)
    chunk = "1 2 3\n" * 1000
    for _ in range(2000):  # 12 MB of small events between two ticks
        pane.on_output(chunk, "stdout")
    assert pane._pending_chars <= chart_mod.PENDING_CHARS
    assert len(pane.buffer) == 0  # nothing parsed in the tap
    assert pump(lambda: len(pane.buffer) > 0, 5)  # the tick parses it
    assert pane.buffer.dropped > 0 and len(pane.buffer) <= mpy_chart.DEFAULT_MAX_POINTS
    assert pane._pending_chars == 0


def test_closing_the_pane_with_its_own_button_stops_everything(u3k: Any) -> None:
    pane = _show(u3k)
    u3k.panes.toggle("mpy_chart")  # as the pane's close button does: no layout-change call
    assert not u3k.panes.is_shown("mpy_chart")
    assert pump(lambda: not pane.active, 5)  # the tick notices
    assert pane.buffer is None and u3k.micropython.output_taps == [] and pane._timer is None


def test_disconnect_keeps_the_pane_and_window_close_cleans_up(
    u3k: Any,
    board: FakeBoard,  # noqa: F811
    tmp_path: Path,
) -> None:
    pane = _show(u3k)
    _run(u3k, board, tmp_path, PROGRAM)
    assert pump(lambda: pane.buffer is not None and len(pane.buffer) == 20, 10)
    assert u3k.run_command("micropython.disconnect")
    assert pump(lambda: u3k.micropython.state == "disconnected", 10)
    assert pane.active and len(pane.buffer) == 20  # the data stays for export
    pane.close()  # what the window's shutdown does
    assert not pane.active and u3k.micropython.output_taps == [] and pane._timer is None
    pane.close()  # twice is harmless
