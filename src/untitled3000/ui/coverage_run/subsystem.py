"""Running the tests with coverage as a window subsystem (``ui/subsystems.py``): the
``review.run_coverage`` / ``review.cancel_coverage`` commands, the status field of a running
run (click = cancel) and the hooks that end a run with its window / project. The logic is
``services/review/coverage_run.py``; ``controller.py`` is the GUI side."""

from __future__ import annotations

from typing import TYPE_CHECKING

from untitled3000.ui.coverage_run.commands import COMMANDS
from untitled3000.ui.coverage_run.controller import STATUS_FIELD, CoverageController

if TYPE_CHECKING:
    from untitled3000.ui.main_frame import MainFrame

__all__ = ["COMMANDS", "CONTEXT_KEYS", "install"]

CONTEXT_KEYS: dict[str, str] = {}


def install(frame: MainFrame) -> None:
    from untitled3000.ui.extensions import StatusField, WorkspaceHook

    ctl = CoverageController(frame)
    ext = frame.ext
    ext.provide("coverage_run", ctl)

    def clicked(_pos: object) -> None:
        ctl.cancel()

    ext.add_status_field(
        StatusField(STATUS_FIELD, 210, order=27, collapse_when_empty=True, on_click=clicked)
    )
    ext.add_workspace_hook(WorkspaceHook(parked=ctl.project_parked, discarded=ctl.project_parked))
    ext.on_close(ctl.close)
