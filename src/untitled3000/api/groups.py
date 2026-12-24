"""Tab groups of a window (API 1.2.0): the editor area split into groups side by side or
stacked (*View: Split Right / Down*, dragging a tab to an edge). Re-exported by
:mod:`untitled3000.api`; see :meth:`~untitled3000.api.Window.groups` and
:meth:`~untitled3000.api.Window.focus_group`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from untitled3000.api._deprecation import WarnList, by_id

if TYPE_CHECKING:
    from untitled3000.api import View

__all__ = ["GroupDirection", "TabGroup"]

type GroupDirection = Literal["left", "right", "up", "down", "next", "previous"]
"""Where :meth:`~untitled3000.api.Window.focus_group` goes: the group on that side (by the
groups' positions on screen), ``"next"`` in display order (wrapping around) or
``"previous"``: the group that was active before (Vim's ``Ctrl-W p``)."""


@dataclass(frozen=True, slots=True)
class TabGroup:
    """One tab group of a window, as it was when :meth:`~untitled3000.api.Window.groups` was
    called. Added in API 1.2.0.

    * ``index``: its position in display order (left to right, top to bottom) — what
      :meth:`~untitled3000.api.Window.focus_group` and
      :meth:`~untitled3000.api.Window.active_group` use.
    * ``views``: its editor tabs in tab order (like :meth:`~untitled3000.api.Window.views`:
      restored tabs not shown yet and documentation tabs are not listed). Your own copy: do
      not change it (a list that reports when you do since API 1.11.0; a tuple in 2.0.0).
    * ``active_view``: the tab it shows (None: it shows another kind of tab, e.g. one still
      loading).
    * ``rect``: ``(x, y, width, height)`` of the group (its tab bar included) in pixels,
      relative to the editor area's top left corner — the same for every group, so compare
      them to see which is left of / above which. Compare only groups of the same ``window``.
    * ``window`` (API 1.5.0): the editor window the group is in: 0 = the main window, n = the
      floating window with id n. Its ``rect`` is relative to that window's editor area."""

    index: int
    views: list[View]
    active_view: View | None
    rect: tuple[int, int, int, int]
    window: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "views", WarnList.of(by_id("tab_group.views"))(self.views))
