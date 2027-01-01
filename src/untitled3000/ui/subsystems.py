"""The window's subsystems: features that plug into ``MainFrame`` through its extension
points (``ui/extensions.py``) instead of being wired into ``main_frame.py``.

A subsystem is a module listed in :data:`SUBSYSTEMS` with

* ``install(frame) -> None`` — called once per window while it is built (after the
  built-in panes, before the status bar, menus and the default pane layout are made);
  registers panes, status fields, context keys, workspace hooks, menus … via
  ``frame.ext``;
* ``CONTEXT_KEYS: dict[str, str]`` (optional) — documentation of the context keys it
  provides (generated reference, ``tests/ui/test_docs.py``);
* ``COMMANDS`` (optional) — a ``CommandSet`` registered with the built-in commands.

Keep the module itself light (it is imported at startup): import the heavy parts inside
``install``. Adding a subsystem = a new package + one line here.
"""

from __future__ import annotations

import importlib
from types import ModuleType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from untitled3000.core.commands import CommandSet
    from untitled3000.ui.main_frame import MainFrame

#: Installed in this order (it decides e.g. the order of panes on one dock side).
SUBSYSTEMS: tuple[str, ...] = (
    "untitled3000.ui.micropython.subsystem",
    "untitled3000.ui.bridge.subsystem",
    "untitled3000.ui.bridge.actions.subsystem",
    "untitled3000.ui.terminal.subsystem",
    "untitled3000.ui.docker.subsystem",  # after the terminal: resolves its compose profiles
    "untitled3000.ui.docker_debug.subsystem",
    "untitled3000.ui.docker_packages.subsystem",
    "untitled3000.ui.agent_changes.subsystem",  # hooks into the terminal and the bridge
    "untitled3000.ui.reviewed.subsystem",  # the reviewed state's status field, context keys
    "untitled3000.ui.coverage_run.subsystem",  # Review: Run Tests with Coverage
    "untitled3000.ui.git.log_subsystem",  # the Git Log pane (history graph)
    "untitled3000.ui.plugins.subsystem",  # plugins: context keys, status fields (API 1.1.0)
)


def modules() -> list[ModuleType]:
    return [importlib.import_module(name) for name in SUBSYSTEMS]


def install_all(frame: MainFrame) -> None:
    for mod in modules():
        mod.install(frame)


def documented_context_keys() -> dict[str, str]:
    keys: dict[str, str] = {}
    for mod in modules():
        keys.update(getattr(mod, "CONTEXT_KEYS", {}))
    return keys


def command_sets() -> list[CommandSet]:
    out: list[Any] = []
    for mod in modules():
        cs = getattr(mod, "COMMANDS", None)
        if cs is not None:
            out.append(cs)
    return out
