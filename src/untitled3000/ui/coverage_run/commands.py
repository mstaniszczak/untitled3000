"""``review.run_coverage`` / ``review.cancel_coverage`` (the controller is
``frame.ext.get("coverage_run")``)."""

from __future__ import annotations

from typing import Any

from untitled3000.core.commands import CommandContext, CommandSet

COMMANDS = CommandSet(owner="builtin")


def _ctl(ctx: CommandContext) -> Any:  # CoverageController
    return ctx.window.ext.get("coverage_run")


def _has_project(ctx: CommandContext) -> bool:
    return ctx.window is not None and ctx.window.project_root is not None


def _running(ctx: CommandContext) -> bool:
    return ctx.window is not None and ctx.window.ext.has("coverage_run") and _ctl(ctx).running()


@COMMANDS.command(
    "review.run_coverage", title="Review: Run Tests with Coverage", is_enabled=_has_project
)
def run_coverage(ctx: CommandContext) -> None:
    """Run the project's tests under coverage.py (`python -m coverage run -m pytest`, then
    `coverage json`) in the project's folder, with the project's own Python (project.json
    "python", `.venv`, or `python` on PATH; inside the distribution for a WSL project): the
    editor never installs coverage or pytest, a missing one is explained. The output streams
    into the Debug Console. When pytest ran the tests (they may fail) the report goes to
    `.untitled/local/coverage/` and the diff tabs can mark covered lines; pytest arguments
    come from the machine setting `review.coverage_command`. Only in a trusted folder, one
    run per project, not while a debug session runs. `review.cancel_coverage` stops it."""
    _ctl(ctx).start()


@COMMANDS.command(
    "review.cancel_coverage", title="Review: Cancel Coverage Run", is_enabled=_running
)
def cancel_coverage(ctx: CommandContext) -> None:
    """Stop the running coverage run (also: click its status bar field): the tests' whole
    process tree is killed and the earlier report stays."""
    _ctl(ctx).cancel()
