"""Single panes of AUI perspective strings (``core/pane_layout.py``); vectors:
``tests/vectors/pane_layout/``."""

from __future__ import annotations

from typing import Any

import pytest

from untitled3000.core.pane_layout import pane_parts, part_name, split_parts, with_parts

SAVED = (
    "layout2|name=editor;caption=;state=768;dir=5;layer=0;row=0;pos=0|"
    "name=plugin.demo.log;caption=Demo\\|Log;state=2099196;dir=2;layer=0;row=0;pos=0|"
    "dock_size(5,0,0)=22|dock_size(2,0,0)=180|"
)


def test_escaped_bars_stay_inside_a_part() -> None:
    parts = split_parts(SAVED)
    assert parts[2].startswith("name=plugin.demo.log;caption=Demo\\|Log;")
    assert part_name(parts[2]) == "plugin.demo.log"
    assert part_name("dock_size(5,0,0)=22") is None


def test_round_trip_of_an_absent_pane() -> None:
    kept = pane_parts(SAVED)["plugin.demo.log"]
    without = SAVED.replace(kept + "|", "")
    assert "plugin.demo" not in without
    back = with_parts(without, {"plugin.demo.log": kept})
    assert pane_parts(back)["plugin.demo.log"] == kept
    assert back.endswith("dock_size(5,0,0)=22|dock_size(2,0,0)=180|")
    assert with_parts(back, {"plugin.demo.log": kept}) == back  # present: unchanged


def test_a_plugin_panes_first_width_is_checked_and_clamped() -> None:
    from untitled3000.core.pane_layout import (
        MAX_PANE_WIDTH,
        MIN_PANE_WIDTH,
        check_pane_width,
        first_width,
    )

    assert check_pane_width(None) is None  # no request
    assert check_pane_width(360) == 360
    assert check_pane_width(5) == MIN_PANE_WIDTH and check_pane_width(99999) == MAX_PANE_WIDTH
    for bad in ("360", 360.0, True, [360]):
        with pytest.raises(TypeError):
            check_pane_width(bad)
    for bad_value in (0, -10):
        with pytest.raises(ValueError):
            check_pane_width(bad_value)
    assert first_width("right", 360) == 360
    assert first_width("left", 200) is None  # beside the Files tree: no column of its own
    assert first_width("right", 360, 1000) == 360 and first_width("right", 360, 600) == 300
    assert first_width("right", 360, 40) == 60  # never below the pane's minimum size
    assert first_width("bottom", 360) is None  # a bottom pane has no width
    assert first_width("right", None) is None  # no request: the default size


def test_declared_panes_and_tree_views_take_a_width() -> None:
    from untitled3000.core.plugin_manifest import ManifestError, parse_manifest

    def parse(**contributes: Any) -> Any:
        return parse_manifest(
            {"name": "p", "version": "1.0.0", "entry": "m:f", "contributes": contributes}
        )

    m = parse(
        panes=[{"id": "a", "title": "A", "width": 360}, {"id": "b", "title": "B"}],
        tree_views=[{"id": "t", "title": "T", "width": 50}],
    )
    assert [p.width for p in m.panes] == [360, None]
    assert m.tree_view("t").width == 120  # clamped  # type: ignore[union-attr]
    assert not any("width" in w for w in m.warnings)  # a known key
    for bad in ("wide", 0, True, 1.5, None):
        with pytest.raises(ManifestError, match="width"):
            parse(panes=[{"id": "a", "title": "A", "width": bad}])
        with pytest.raises(ManifestError, match="width"):
            parse(tree_views=[{"id": "a", "title": "A", "width": bad}])
