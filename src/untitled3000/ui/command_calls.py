"""``command_call``: a no-argument callback that runs a named command, for buttons and
context-menu items (every user-facing action is a command; the widget only asks for it)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from untitled3000.ui.main_frame import MainFrame

__all__ = ["command_call"]


def command_call(
    frame: MainFrame,
    command_id: str,
    args: dict[str, Any] | None = None,
    source: str = "button",
) -> Callable[[], None]:
    """A callback that runs ``command_id`` (with ``args``) in ``frame``."""

    def call() -> None:
        frame.run_command(command_id, args, source)

    return call
