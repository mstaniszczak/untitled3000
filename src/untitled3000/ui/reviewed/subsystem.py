"""The reviewed state as a window subsystem (``ui/subsystems.py``): the status field
"N/M reviewed" of the active diff tab (a click runs ``review.next_unreviewed``) and the
context keys ``review_hunk`` / ``review_unreviewed``. The ``review.*`` commands are in
``ui/commands/review_cmds.py``; the logic in ``ui/diffview/reviewed.py``.

The field is hidden without a diff tab, with ``review.enabled`` off, or when the diff has no
hunk with a reviewed state. It is refreshed when the active tab changes and when the tab's
counts change (a provider answered, a hunk was marked) — never by scanning a diff.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from untitled3000.ui.main_frame import MainFrame

__all__ = ["CONTEXT_KEYS", "install"]

CONTEXT_KEYS: dict[str, str] = {}  # documented in ui/context_keys.py

FIELD_TIP = "Hunks of this diff marked reviewed — click for the next unreviewed hunk"


class ReviewedField:
    """The window's status field; ``update()`` follows the active diff tab."""

    def __init__(self, frame: MainFrame) -> None:
        self.frame = frame

    def _tab(self) -> Any:
        from untitled3000.ui import diffview

        return diffview.active_tab(self.frame)

    def update(self) -> None:
        from untitled3000.ui.diffview import reviewed

        if not self.frame or getattr(self.frame, "_closing", False):
            return
        text = reviewed.status_text(self._tab())
        status = self.frame.ext.status
        status.set(reviewed.STATUS_FIELD, text)
        status.set_tip(reviewed.STATUS_FIELD, FIELD_TIP if text else "")

    def keys(self, _focus: Any) -> dict[str, Any]:
        from untitled3000.ui.diffview import reviewed

        return reviewed.context_keys(self._tab())

    def clicked(self, _pos: Any) -> None:
        self.frame.run_command("review.next_unreviewed", source="status")


def install(frame: MainFrame) -> None:
    from untitled3000.core.events import ActiveViewChanged
    from untitled3000.ui.diffview import reviewed
    from untitled3000.ui.extensions import StatusField

    field = ReviewedField(frame)
    ext = frame.ext
    ext.provide("review_field", field)
    ext.add_status_field(
        StatusField(
            reviewed.STATUS_FIELD, 130, order=26, collapse_when_empty=True, on_click=field.clicked
        )
    )
    ext.add_context_keys(field.keys)
    sub = frame.app.bus.on(ActiveViewChanged, lambda _e: field.update(), owner="window")
    ext.on_close(sub.dispose)
