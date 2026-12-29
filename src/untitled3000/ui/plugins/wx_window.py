"""The plugin API's :class:`~untitled3000.api.Window` on a main frame (``WxWindow``): its
views, files, tab groups, quick panel, web dialog and file dialogs
(``ui/plugins/wx_api.py`` re-exports it).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000 import api
from untitled3000.api._deprecation import by_id, report
from untitled3000.core import view_state
from untitled3000.ui.plugins.facade import expose
from untitled3000.ui.plugins.wx_positions import _int
from untitled3000.ui.plugins.wx_view import WxView

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime


_FRAME = by_id("window.frame")


def frame_of(window: api.Window) -> MainFrame:
    """The main frame behind an API window (``RuntimeError``: closed). The editor's own way
    in: ``window.frame`` is deprecated for plugins and warns."""
    if not isinstance(window, WxWindow):
        raise TypeError("window must be an api.Window of this editor")
    return window._live


# -- window ----------------------------------------------------------------------------------
class WxWindow(api.Window):
    __slots__ = ("_frame", "_rt")

    def __init__(self, frame: MainFrame, rt: PluginRuntime) -> None:
        self._frame = frame
        self._rt = rt

    @property
    def _live(self) -> MainFrame:
        if not self._frame:
            raise RuntimeError("the window was closed")
        return self._frame

    @property
    def frame(self) -> MainFrame:
        """The main frame. Not API (the editor uses :func:`frame_of`): a plugin that reads it
        is reported, and gets nothing from 2.0.0 on."""
        report(_FRAME, 2, detail="frame")
        return self._live

    def __eq__(self, other: object) -> bool:
        return isinstance(other, WxWindow) and other._frame is self._frame

    def __hash__(self) -> int:
        return id(self._frame)

    @property
    def project_root(self) -> Path | None:
        return self._live.project_root

    def active_view(self) -> api.View | None:
        ed = self._live.active_view()
        return WxView(ed, self._rt) if ed is not None else None

    def views(self) -> list[api.View]:
        return [WxView(v, self._rt) for v in self._live.views()]

    def open_file(
        self,
        path: str | Path,
        *,
        line: int | None = None,
        column: int = 0,
        then: Callable[[api.View], None] | None = None,
    ) -> api.Pending[api.View]:
        from untitled3000.ui.plugins.host_services import PendingResult

        rt = self._rt
        pending: PendingResult[api.View] = PendingResult(rt, "open_file")
        frame = self._frame
        if not frame:
            pending.set_exception(RuntimeError("the window was closed"))
            return expose(pending)

        def arrived(ed: EditorView) -> None:
            try:
                if line is not None:
                    ln = max(0, min(line, ed.GetLineCount() - 1))
                    start, end = ed.PositionFromLine(ln), ed.GetLineEndPosition(ln)
                    pos = ed.PositionRelative(start, column) if column > 0 else start
                    pos = end if pos < 0 or pos > end or (pos == 0 and column > 0) else pos
                    ed.set_selections([(pos, pos)])
                    ed.EnsureCaretVisible()
                view = WxView(ed, rt)
                if then is not None:
                    rt.guard("open_file callback", then, view)
            except Exception as exc:  # the Pending must settle, whatever went wrong here
                pending.set_exception(exc)
                raise
            pending.set_result(view)

        frame.open_file(Path(path), then=arrived, on_error=pending.set_exception)
        return expose(pending)

    def new_file(
        self,
        text: str = "",
        *,
        title: str | None = None,
        syntax: str | None = None,
        state: dict[str, Any] | None = None,
    ) -> api.View:
        frame = self._live
        states = view_state.set_state({}, self._rt.name, state) if state is not None else {}
        ed = frame.new_file(plugin_state=states)
        if text:
            ed.SetText(text)
            ed.EmptyUndoBuffer()
            ed.SetSavePoint()
            ed.GotoPos(0)
        if syntax and ed.buffer.syntax != syntax:
            ed.set_syntax(syntax)
        if title:
            ed.buffer.title = title
            frame._update_tab(ed)
        return WxView(ed, self._rt)

    def status_message(self, text: str, timeout: float = 4.0) -> None:
        self._live.set_status_message(text, timeout=timeout)

    def show_error(self, text: str) -> None:
        self._live.show_error(text)

    def quick_panel(
        self,
        items: Sequence[api.QuickItem],
        on_select: Callable[[api.QuickItem], None],
        *,
        placeholder: str = "",
        on_cancel: Callable[[], None] | None = None,
    ) -> None:
        from untitled3000.ui.palette import QuickItem

        rt = self._rt
        rows = [QuickItem(i.text, i.hint, i) for i in items]

        def chosen(row: QuickItem) -> None:
            rt.guard("quick panel callback", on_select, row.payload)

        def cancelled() -> None:
            if on_cancel is not None:
                rt.guard("quick panel callback", on_cancel)

        self._live.quick_panel().show(rows, chosen, placeholder=placeholder, on_cancel=cancelled)

    # -- API 1.2: web
    def web_dialog(
        self,
        entry: str,
        *,
        title: str,
        size: tuple[int, int] = (640, 480),
        data: Any = None,
    ) -> api.WebDialog:
        from untitled3000.core.webview import MAX_POST_BYTES, encode_json
        from untitled3000.ui.plugins.web import DialogSurface, check_entry

        rt = self._rt
        if rt.stopped:
            raise RuntimeError("the plugin has stopped")
        rel = check_entry(rt.path, entry)
        if not isinstance(title, str):
            raise TypeError(f"title must be a str, not {type(title).__name__}")
        w, h = (_int("size", v) for v in size)
        if w <= 0 or h <= 0:
            raise ValueError("size must be positive (width, height)")
        encode_json(data, max_bytes=MAX_POST_BYTES, what="dialog data")
        return expose(DialogSurface(rt, self._live, entry=rel, title=title, size=(w, h), data=data))

    # -- API 1.2: groups
    def groups(self) -> list[api.TabGroup]:
        return [g for _area, _local, g in self._all_groups()]

    def _areas(self) -> list[Any]:
        """The areas in display order: the main one, then the floating ones by window id."""
        areas = self._live.areas
        return [areas.main, *sorted(areas.floating(), key=lambda a: a.window_id)]

    def _all_groups(self) -> list[tuple[Any, int, api.TabGroup]]:
        """``(area, index in its area, TabGroup)`` for every group of every area."""
        from untitled3000.ui.editor.page import EditorPage

        out: list[tuple[Any, int, api.TabGroup]] = []
        for area in self._areas():
            nb = area.notebook
            for local, (gid, pages) in enumerate(zip(nb.group_ids(), nb.groups(), strict=True)):
                views: list[api.View] = [
                    WxView(p.view, self._rt) for p in pages if isinstance(p, EditorPage)
                ]
                shown = nb.group_selection(gid)
                active = WxView(shown.view, self._rt) if isinstance(shown, EditorPage) else None
                group = api.TabGroup(
                    len(out), views, active, nb.group_rect(gid), window=area.window_id
                )
                out.append((area, local, group))
        return out

    def active_group(self) -> int:
        area = self._live.areas.active
        nb = area.notebook
        gids = nb.group_ids()
        active = nb.active_group()
        local = gids.index(active) if active in gids else 0
        for area_, i, group in self._all_groups():
            if area_ is area and i == local:
                return group.index
        return 0

    def focus_group(self, target: int | api.GroupDirection) -> bool:
        from untitled3000.core.group_nav import DIRECTIONS
        from untitled3000.ui.group_focus import focus_group

        if isinstance(target, bool) or not isinstance(target, int | str):
            raise TypeError(f"target must be a group index or a direction, not {target!r}")
        if isinstance(target, str) and target not in DIRECTIONS:
            raise ValueError(f"unknown direction {target!r} (one of {', '.join(DIRECTIONS)})")
        frame = self._live
        if isinstance(target, int):
            groups = self._all_groups()
            if not 0 <= target < len(groups):
                return False
            area, local, _group = groups[target]
        else:
            area, local = frame.areas.active, target  # a direction: inside the active area
        if area.floating:
            area.host.Raise()
        frame.focus_area(area)  # before the selection: commands then act there
        return focus_group(frame, local, area.notebook)

    # -- API 1.3: file dialogs
    def save_file_dialog(
        self,
        *,
        title: str = "Save As",
        default_path: str | Path | None = None,
        filters: Sequence[api.FileFilter] | None = None,
    ) -> api.Pending[Path | None]:
        from untitled3000.ui.plugins.host_services import file_dialog

        return expose(
            file_dialog(
                self._rt,
                self._live,
                "save",
                title=title,
                default_path=default_path,
                filters=filters,
            )
        )

    def open_file_dialog(
        self,
        *,
        title: str = "Open",
        default_path: str | Path | None = None,
        filters: Sequence[api.FileFilter] | None = None,
        multiple: bool = False,
    ) -> api.Pending[Path | list[Path] | None]:
        from untitled3000.ui.plugins.host_services import file_dialog

        return expose(
            file_dialog(
                self._rt,
                self._live,
                "open",
                title=title,
                default_path=default_path,
                filters=filters,
                multiple=multiple,
            )
        )
