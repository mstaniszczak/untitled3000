"""The by-id breakpoint commands refuse a wrong argument type (no display needed)."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.ui.commands import debug_cmds


class Bridge:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def set_enabled(self, *a: Any) -> None:
        self.calls.append(("enabled", *a))

    def remove_breakpoint(self, *a: Any) -> None:
        self.calls.append(("remove", *a))

    def go_to_breakpoint(self, *a: Any) -> None:
        self.calls.append(("goto", *a))

    def edit_breakpoint_by_id(self, *a: Any, **kw: Any) -> None:
        self.calls.append(("edit", *a))


def ctx() -> tuple[Any, Bridge]:
    b = Bridge()
    return SimpleNamespace(window=SimpleNamespace(debug=b)), b


def test_a_real_id_goes_through() -> None:
    c, b = ctx()
    debug_cmds.remove_breakpoint_by_id(c, 3)
    debug_cmds.go_to_breakpoint_by_id(c, 3)
    debug_cmds.edit_breakpoint_by_id(c, 3)
    debug_cmds.set_breakpoint_enabled_by_id(c, 3, False)
    assert [x[0] for x in b.calls] == ["remove", "goto", "edit", "enabled"]


@pytest.mark.parametrize("bad", ["3", True, 3.0, None])
def test_a_wrong_id_type_is_refused_with_a_log_line(
    bad: Any, caplog: pytest.LogCaptureFixture
) -> None:
    c, b = ctx()
    with caplog.at_level(logging.WARNING):
        debug_cmds.remove_breakpoint_by_id(c, bad)
        debug_cmds.go_to_breakpoint_by_id(c, bad)
        debug_cmds.edit_breakpoint_by_id(c, bad)
        debug_cmds.set_breakpoint_enabled_by_id(c, bad, True)
    assert b.calls == [] and len(caplog.records) == 4


@pytest.mark.parametrize("bad", ["false", 1, None])
def test_enabled_must_be_a_real_bool(bad: Any, caplog: pytest.LogCaptureFixture) -> None:
    c, b = ctx()
    with caplog.at_level(logging.WARNING):
        debug_cmds.set_breakpoint_enabled_by_id(c, 3, bad)
    assert b.calls == [] and len(caplog.records) == 1
