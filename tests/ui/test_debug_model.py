"""Pure helpers of the debugger UI (ui/debug/model.py, ui/debug/icons.py): no wx needed."""

from __future__ import annotations

from untitled3000.core.breakpoints import Breakpoint
from untitled3000.core.launch import LaunchConfig, LaunchError
from untitled3000.ui.debug import icons
from untitled3000.ui.debug.bridge import _shift_line
from untitled3000.ui.debug.model import (
    History,
    ProjectDebug,
    breakpoint_detail,
    chunks,
    coalesce_runs,
    frame_label,
    hover_expression,
    hoverable_selection,
    launch_error_text,
    lines_to_drop,
    one_line,
    order_configs,
    start_error_text,
    status_text,
    variable_label,
)


def test_hover_expression_takes_the_dotted_name_up_to_the_mouse() -> None:
    line = "    total = self.items.count(x) + 3"
    assert hover_expression(line, line.index("total")) == ("total", 4, 9)
    col = line.index("items") + 2
    expr, start, end = hover_expression(line, col) or ("", 0, 0)
    assert (expr, line[start:end]) == ("self.items", "self.items")
    assert hover_expression(line, line.index("count"))[0] == "self.items.count"  # type: ignore[index]
    assert hover_expression(line, line.index("3")) is None  # a number
    assert hover_expression(line, line.index("=")) is None
    assert hover_expression("if x:", 0) is None  # keyword
    assert hover_expression("zażółć = 1", 2) == ("zażółć", 0, 6)
    assert hover_expression("", 0) is None
    assert hover_expression("a", 5) is None


def test_hover_expression_keeps_a_leading_dollar() -> None:
    php = "$sum = $this->items + $total;"
    assert hover_expression(php, php.index("total")) == ("$total", 22, 28)
    assert hover_expression(php, php.index("items"))[0] == "$this->items"  # type: ignore[index]
    assert hover_expression(php, php.index("sum")) == ("$sum", 0, 4)
    assert hoverable_selection("$this->items")
    assert hoverable_selection("$total")
    assert not hoverable_selection("$a + $b")
    assert not hoverable_selection("$f()")
    # nothing changes for the other languages
    assert hover_expression("x = a.b", 6) == ("a.b", 4, 7)
    assert hover_expression("p->next", 4)[0] == "p->next"  # type: ignore[index]


def test_hover_expression_follows_cpp_member_access() -> None:
    line = "    sum += node->next->value + pts[1].x;"
    assert hover_expression(line, line.index("value"))[0] == "node->next->value"  # type: ignore[index]
    assert hover_expression(line, line.index("next"))[0] == "node->next"  # type: ignore[index]
    assert hover_expression(line, line.index("node"))[0] == "node"  # type: ignore[index]
    assert hover_expression("a - b", 4)[0] == "b"  # type: ignore[index]  # a minus, no arrow
    assert hover_expression("x->y", 0)[0] == "x"  # type: ignore[index]


def test_labels() -> None:
    assert one_line("a\nb\r\nc") == "a ⏎ b ⏎ c"
    assert len(one_line("x" * 1000, 50)) == 50
    assert variable_label("n", "21", "int") == "n = 21"
    assert variable_label("", "'text'") == "'text'"
    assert frame_label("greet", "C:/p/app.py", 4) == "greet    app.py:5"
    assert frame_label("<native>", None, -1) == "<native>"
    assert status_text("Current File", "stopped", "breakpoint") == (
        "‖ Current File · stopped (breakpoint)"
    )
    assert status_text("Run", "running") == "▶ Run · running"
    assert status_text("Run", "terminated", exit_code=3) == "■ Run · ended (exit code 3)"
    bp = Breakpoint(1, "C:/p/a.py", 3, condition="i == 4", hit_condition="2")
    assert breakpoint_detail(bp) == "when i == 4, hit 2"
    assert breakpoint_detail(Breakpoint(2, "C:/p/a.py", 1, enabled=False)) == "disabled"


def test_errors_are_readable() -> None:
    err = LaunchError("missing program", line=4, col=7, source="x.json", config="Run")
    assert launch_error_text(err) == 'line 4, col 7: configuration "Run": missing program'
    assert start_error_text(LaunchError("bad", config="Run")) == "Run: bad"
    assert "did not answer" in start_error_text(TimeoutError())
    assert "cannot start" in start_error_text(FileNotFoundError("python"))


def test_configs_last_used_first_and_chunks() -> None:
    a, b, c = (LaunchConfig(n) for n in "abc")
    assert [x.name for x in order_configs([a, b, c], "c")] == ["c", "a", "b"]
    assert [x.name for x in order_configs([a, b, c], None)] == ["a", "b", "c"]
    assert chunks(250) == [(0, 100), (100, 100), (200, 50)]
    assert chunks(0) == []


def test_history_browsing_keeps_the_draft() -> None:
    h = History()
    for t in ("a", "b", "b", " ", "c"):
        h.add(t)
    assert h.entries == ["a", "b", "c"]
    assert h.prev("draft") == "c"
    assert h.prev("") == "b"
    assert h.prev("") == "a"
    assert h.prev("") is None  # oldest
    assert h.next() == "b"
    assert h.next() == "c"
    assert h.next() == "draft"
    assert h.next() is None


def test_console_cap() -> None:
    assert lines_to_drop(50, 100) == 0
    assert lines_to_drop(150, 100) == 50
    assert lines_to_drop(150, 0) == 0  # 0 = unlimited


def test_project_debug_state_round_trips() -> None:
    pd = ProjectDebug()
    pd.store.add("C:/p/a.py", 3, condition="x > 1")
    pd.store.add("C:/p/a.py", 7, log_message="x={x}", enabled=False)
    pd.store.exception_filters["raised"] = True
    pd.watches.add("len(items)")
    pd.last_config = "Python: Current File"
    pd.hidden_panes = {"debug_watch", "nonsense"}
    pd.filters = [("raised", "Raised Exceptions", False)]
    back = ProjectDebug.from_json(pd.to_json())
    assert back.loaded
    assert [(b.line, b.condition, b.log_message, b.enabled) for b in back.store.all()] == [
        (3, "x > 1", "", True),
        (7, "", "x={x}", False),
    ]
    assert back.store.exception_filters == {"raised": True}
    assert back.watches.to_json() == ["len(items)"]
    assert back.last_config == "Python: Current File"
    assert back.hidden_panes == {"debug_watch"}  # unknown pane names dropped
    assert back.filters == [("raised", "Raised Exceptions", False)]
    assert ProjectDebug.from_json(None).store.all() == []
    assert ProjectDebug.from_json({"filters": [["x", 1, True]], "watches": "no"}).filters == []


def test_execution_mark_follows_edits() -> None:
    assert _shift_line(5, 2, 1, 4) == 6  # line inserted above
    assert _shift_line(5, 5, 1, 0) == 6  # Enter at the start of the marked line
    assert _shift_line(5, 5, 1, 3) == 5  # Enter inside it
    assert _shift_line(5, 1, -2, 0) == 3  # two lines deleted above
    assert _shift_line(5, 4, -1, 2) == 4  # the marked line joined onto the one above


def test_icons_are_rgba_squares() -> None:
    for shape in icons.SHAPES:
        px = icons.render(shape, 12, (229, 20, 0))
        assert len(px) == 12 * 12 * 4
        alphas = px[3::4]
        assert max(alphas) == 255 and min(alphas) == 0  # a shape with a transparent border
    ring = icons.render("ring", 15, (1, 2, 3))
    centre = (7 * 15 + 7) * 4
    assert ring[centre + 3] == 0  # hollow
    assert icons.render("circle", 15, (1, 2, 3))[centre + 3] == 255
    assert icons.hex_rgb("#e51400") == (229, 20, 0)
    assert icons.hex_rgb("#fff") == (255, 255, 255)


def test_breakpoint_icon_has_the_letter_b_cut_out() -> None:
    size = 20
    px = icons.render("b_dot", size, (229, 20, 0))

    def alpha(x: int, y: int) -> int:
        return px[(y * size + x) * 4 + 3]

    assert alpha(size // 2, 1) > 0  # the dot's rim
    stem_x = int((1 - 0.27) / 2 * size)  # x = -0.27 in the unit square: the B's stem
    assert alpha(stem_x, size // 2) == 0  # cut out → the background shows the letter
    assert alpha(size - 4, size // 2) > 0  # filled right of the bowls


def test_hover_evaluates_only_names_attributes_and_simple_indexes() -> None:
    """Review B-8: a selected call must not run in the debuggee because the mouse rested on
    it."""
    for ok in (
        "x",
        "self.items",
        "self.items[0]",
        "rows[-1].name",
        'd["key"]',
        "d['k'][i]",
        "p->next->value",
        "zażółć",
        " total ",
    ):
        assert hoverable_selection(ok), ok
    for bad in (
        "os.remove(path)",
        "q.pop()",
        "a + b",
        "x = 1",
        "items[len(x)]",
        "d[k()]",
        'd["a\\"]',
        "import os",
        "lambda: 0",
        "not x",
        "",
        "for",
        "x;y",
        "a.b if c else d",
        "f'{x}'",
        "[x]",
    ):
        assert not hoverable_selection(bad), bad


def test_lines_to_drop_with_headroom() -> None:
    assert lines_to_drop(1050, 1000, 100) == 0  # within the headroom: keep
    assert lines_to_drop(1101, 1000, 100) == 101  # over it: cut back to the limit


def test_coalesce_runs_joins_neighbours_of_one_style() -> None:
    runs = [("a", 0), ("b", 0), ("c", 1), ("d", 0)]
    assert coalesce_runs(runs) == [("ab", 0), ("c", 1), ("d", 0)]
