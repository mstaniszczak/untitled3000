"""Plugin API 1.11.0 spellings in the real editor: ``on_will_save(syntaxes=)`` (and the retired
``languages=``), a stop that every plugin sees as its own copy, tab groups with a list that
reports a change, and the toolbar's own copy of a plugin's ``args``."""

from __future__ import annotations

import dataclasses
import sys
from typing import Any

import pytest

from untitled3000 import api
from untitled3000.api import _deprecation as dep
from untitled3000.ui.plugins.debug import _own

pytestmark = pytest.mark.gui


@pytest.fixture
def rt(u3k: Any) -> Any:
    host = u3k.app.plugins
    host.start(defer=False)
    assert host.activate("line_tools")
    yield host.records["line_tools"].runtime
    host.shutdown()
    for mod in [m for m in sys.modules if m.startswith("u3k_plugins")]:
        del sys.modules[mod]


def _ids(hits: list[dep.Hit]) -> list[str]:
    return [h.dep.id for h in hits]


def test_on_will_save_syntaxes_registers_without_a_report(rt: Any) -> None:
    hits: list[dep.Hit] = []
    dep.set_sink(hits.append)
    try:
        rt.on_will_save(lambda save: None, syntaxes=["python"])
    finally:
        dep.set_sink(None)
    assert hits == []
    assert [e.spec.languages for e in rt.host.saves._will_save] == [("python",)]


def test_on_will_save_languages_still_works_and_reports_once(rt: Any) -> None:
    hits: list[dep.Hit] = []
    dep.set_sink(hits.append)
    try:
        rt.on_will_save(lambda save: None, languages=["python"])
    finally:
        dep.set_sink(None)
    assert _ids(hits) == ["plugin_context.on_will_save.languages"]
    assert [e.spec.languages for e in rt.host.saves._will_save] == [("python",)]


def test_on_will_save_with_both_names_is_a_type_error(rt: Any) -> None:
    with pytest.raises(TypeError, match="not both"):
        rt.on_will_save(lambda save: None, syntaxes=["python"], languages=["python"])
    with pytest.raises(TypeError, match="syntaxes must"):
        rt.on_will_save(lambda save: None, syntaxes="python")
    with pytest.raises(TypeError, match="languages must"):
        rt.on_will_save(lambda save: None, languages="python")


def test_every_plugin_gets_its_own_copy_of_a_stop() -> None:
    ev = api.StoppedEvent("step", 1, 1, [api.StackFrame(1, "main")])
    mine, yours = _own(ev), _own(ev)
    assert mine is not ev and mine == ev == yours
    assert mine is not None and yours is not None and mine.frames is not yours.frames
    hits: list[dep.Hit] = []
    dep.set_sink(hits.append)
    try:
        mine.frames.clear()  # a plugin that changes its list
    finally:
        dep.set_sink(None)
    assert _ids(hits) == ["stopped_event.frames"]
    assert len(yours.frames) == 1 and len(ev.frames) == 1  # nobody else sees it
    assert dataclasses.is_dataclass(mine) and _own(None) is None


def test_window_groups_report_a_change_of_views(u3k: Any, rt: Any) -> None:
    rt.window.new_file("x")
    group = rt.window.groups()[0]
    hits: list[dep.Hit] = []
    dep.set_sink(hits.append)
    try:
        assert len(group.views) == 1  # reading is free
        group.views.append(group.views[0])
    finally:
        dep.set_sink(None)
    assert _ids(hits) == ["tab_group.views"]
    assert len(rt.window.groups()[0].views) == 1  # a fresh list per call


def test_a_toolbar_keeps_its_own_copy_of_the_args(rt: Any) -> None:
    from untitled3000.ui.plugins.toolbars import _check_items

    args = {"n": 1}
    items, _ = _check_items(rt, [api.ToolbarButton("go", "Go", command="x.y", args=args)])
    args["n"] = 2
    assert items[0].args == {"n": 1}
    toggle = api.ToolbarToggle("t", "T", command="x.y", checked=lambda v: True, args=args)
    items, _ = _check_items(rt, [toggle])
    args.clear()
    assert items[0].args == {"n": 2}
