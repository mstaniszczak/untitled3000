"""The plugin API's :class:`~untitled3000.api.View` on an editor tab (``WxView``), made on
demand by :class:`~.wx_runtime.PluginRuntime` (``ui/plugins/wx_api.py`` re-exports it).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000 import api
from untitled3000.api._deprecation import by_id, report
from untitled3000.core import view_state
from untitled3000.core.disposable import Disposable
from untitled3000.core.document import live_view
from untitled3000.core.multi_edit import check_edits, check_positions, length_after
from untitled3000.core.view_scroll import SCROLL_AT, clamp_line, first_row_for
from untitled3000.ui.plugins import decor, margins
from untitled3000.ui.plugins.wx_positions import _int, _region, to_byte, to_bytes, to_char, to_chars

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime


_EDITOR = by_id("view.editor")

CARET_INS_MASK = 0xF  # Scintilla SC_CARETSTYLE_INS_MASK: the caret style of insert mode


# -- view ------------------------------------------------------------------------------------
def _document(ed: EditorView) -> object:
    """What a plugin's View stands for: the editor's document (``core/document.py``), so a
    handle stays valid when its tab moves to another window as a new editor."""
    return getattr(ed, "owner", ed)


def widget_of(view: api.View) -> EditorView:
    """The editor widget behind an API view (``RuntimeError``: closed). The editor's own way in:
    ``view.editor`` is deprecated for plugins and warns."""
    if not isinstance(view, WxView):
        raise TypeError("view must be an api.View of this editor")
    return view._widget


class WxView(api.View):
    __slots__ = ("_ed", "_rt")

    def __init__(self, ed: EditorView, rt: PluginRuntime) -> None:
        self._ed = ed
        self._rt = rt

    def __eq__(self, other: object) -> bool:
        return isinstance(other, WxView) and _document(other._ed) is _document(self._ed)

    def __hash__(self) -> int:
        return id(_document(self._ed))

    def __repr__(self) -> str:
        return f"<View {self.id} {self.path or 'untitled'}>"

    @property
    def _widget(self) -> EditorView:
        ed = live_view(self._ed)  # a tab moved to another window: the view showing it now
        if ed is None:
            raise RuntimeError("the view was closed")
        return ed

    @property
    def editor(self) -> EditorView:
        """The underlying widget. Not API (the editor uses :func:`widget_of`): a plugin that
        reads it is reported, and gets nothing from 2.0.0 on."""
        report(_EDITOR, 2, detail="editor")
        return self._widget

    @property
    def id(self) -> int:
        return self._widget.buffer.id

    @property
    def path(self) -> Path | None:
        return self._widget.buffer.path

    @property
    def syntax(self) -> str:
        return self._widget.buffer.syntax

    @property
    def is_dirty(self) -> bool:
        return bool(self._widget.dirty)

    @property
    def is_alive(self) -> bool:
        return live_view(self._ed) is not None

    def text(self) -> str:
        return self._widget.GetText()

    def substr(self, region: api.Region) -> str:
        ed = self._widget
        a, b = to_bytes(ed, (region.begin, region.end))
        return ed.GetTextRange(a, b)

    def length(self) -> int:
        ed = self._widget
        return ed.CountCharacters(0, ed.GetLength())

    def line_count(self) -> int:
        return self._widget.GetLineCount()

    def line_of(self, pos: int) -> int:
        ed = self._widget
        return ed.LineFromPosition(to_byte(ed, pos))

    def line_region(self, line: int) -> api.Region:
        ed = self._widget
        line = max(0, min(line, ed.GetLineCount() - 1))
        a, b = to_chars(ed, (ed.PositionFromLine(line), ed.GetLineEndPosition(line)))
        return api.Region(a, b)

    def selections(self) -> list[api.Region]:
        ed = self._widget
        raw = ed.selections()
        flat = to_chars(ed, [p for pair in raw for p in pair])
        sels = [api.Region(flat[2 * i], flat[2 * i + 1]) for i in range(len(raw))]
        main = ed.GetMainSelection()
        if 0 < main < len(sels):
            sels.insert(0, sels.pop(main))
        return sels

    def set_selections(
        self, regions: Sequence[api.Region | tuple[int, int]], main: int = 0
    ) -> None:
        ed = self._widget
        pairs = [_region(r) for r in regions]
        if not pairs:
            raise ValueError("set_selections needs at least one region")
        flat = to_bytes(ed, [p for pair in pairs for p in pair])
        ed.set_selections([(flat[2 * i], flat[2 * i + 1]) for i in range(len(pairs))], main)

    def insert(self, pos: int, text: str) -> None:
        ed = self._widget
        ed.InsertText(to_byte(ed, pos), text)

    def replace(self, region: api.Region, text: str) -> None:
        ed = self._widget
        a, b = to_bytes(ed, (region.begin, region.end))
        ed.SetTargetRange(a, b)
        ed.ReplaceTarget(text)

    def apply_edits(
        self,
        edits: Iterable[tuple[int, int, str]],
        *,
        selections: Sequence[api.Region | tuple[int, int]] | None = None,
    ) -> None:
        from untitled3000.ui.editor.apply_edits import apply_edits

        ed = self._widget
        length = to_char(ed, ed.GetLength())
        items = check_edits(edits, length)  # everything is checked before anything changes
        pairs = None
        if selections is not None:
            if not selections:
                raise ValueError("selections must not be empty")
            pairs = check_positions(
                ((r.a, r.b) if isinstance(r, api.Region) else (r[0], r[1]) for r in selections),
                length_after(length, items),
            )
        if not items and pairs is None:
            return
        flat = to_bytes(ed, [p for a, b, _ in items for p in (a, b)])
        byte_edits = [(flat[2 * i], flat[2 * i + 1], t) for i, (_, _, t) in enumerate(items)]
        if pairs is None:
            apply_edits(ed, byte_edits, ed.selections())  # main first
            return
        apply_edits(ed, byte_edits)
        after = to_bytes(ed, [p for pair in pairs for p in pair])
        ed.set_selections([(after[2 * i], after[2 * i + 1]) for i in range(len(pairs))])

    def edit(self) -> AbstractContextManager[None]:
        return self._widget.undo_group()

    def set_text(self, text: str, *, minimal: bool = True) -> bool:
        if not isinstance(text, str):
            raise TypeError(f"set_text needs a str, not {type(text).__name__}")
        return self._widget.replace_all_text(text, minimal=minimal)

    # -- scrolling (display rows ↔ document lines: Scintilla's contraction state) ----------
    def visible_lines(self) -> tuple[int, int]:
        ed = self._widget
        count = ed.GetLineCount()
        top = ed.GetFirstVisibleLine()
        first = clamp_line(ed.DocLineFromVisible(top), count)
        last = clamp_line(ed.DocLineFromVisible(top + self.page_lines() - 1), count)
        return first, max(first, last)

    def scroll_to_line(self, line: int, *, at: api.ScrollAt = "top") -> None:
        if at not in SCROLL_AT:
            raise ValueError(f'at must be "top", "center" or "bottom", not {at!r}')
        ed = self._widget
        line = clamp_line(_int("line", line), ed.GetLineCount())
        rows = ed.WrapCount(line) if ed.GetLineVisible(line) else 1
        row = ed.VisibleFromDocLine(line)
        ed.SetFirstVisibleLine(first_row_for(row, rows, self.page_lines(), at))

    def scroll_lines(self, n: int) -> None:
        ed = self._widget
        ed.SetFirstVisibleLine(max(ed.GetFirstVisibleLine() + _int("n", n), 0))

    def page_lines(self) -> int:
        return max(self._widget.LinesOnScreen(), 1)

    def shift_line(self, line: int, n: int) -> int:
        ed = self._widget
        count = ed.GetLineCount()
        row = ed.VisibleFromDocLine(clamp_line(_int("line", line), count)) + _int("n", n)
        return clamp_line(ed.DocLineFromVisible(max(row, 0)), count)

    def point_of(self, pos: int) -> api.ViewPoint | None:
        ed = self._widget
        pos = _int("pos", pos)
        if pos < 0 or not ed.IsShownOnScreen():
            return None
        byte = to_byte(ed, pos)
        if byte == ed.GetLength() and pos != ed.CountCharacters(0, byte):
            return None  # past the end of the text
        if not ed.GetLineVisible(ed.LineFromPosition(byte)):
            return None  # inside a closed fold
        point = ed.PointFromPosition(byte)
        height = ed.TextHeight(ed.LineFromPosition(byte))
        size = ed.GetClientSize()
        left = ed.GetMarginLeft() + sum(ed.GetMarginWidth(i) for i in range(ed.GetMarginCount()))
        if point.y < 0 or point.y + height > size.height or point.x < left or point.x >= size.width:
            return None  # scrolled out of the view
        return api.ViewPoint(point.x, point.y, height)

    def begin_undo_group(self) -> Disposable:
        ed = self._widget
        if self._rt.stopped:
            return Disposable()
        ed.BeginUndoAction()
        return self._rt.decorations.open_undo_group(ed)

    def set_caret(
        self, style: api.CaretStyle | None = None, *, overtype: bool | None = None
    ) -> None:
        import wx.stc as stc

        if style not in (None, "line", "block"):
            raise ValueError(f'caret style must be "line" or "block", not {style!r}')
        if overtype is not None and not isinstance(overtype, bool):
            raise TypeError(f"overtype must be a bool, not {type(overtype).__name__}")
        ed = self._widget
        if self._rt.stopped:
            return
        self._rt.decorations.remember_caret(ed)
        if style is not None:
            base = stc.STC_CARETSTYLE_BLOCK if style == "block" else stc.STC_CARETSTYLE_LINE
            # keep the flags above the insert-mode bits (overstrike / block-after styles)
            ed.SetCaretStyle((ed.GetCaretStyle() & ~CARET_INS_MASK) | base)
        if overtype is not None:
            ed.SetOvertype(overtype)

    # -- decorations ---------------------------------------------------------------------
    def highlight(
        self,
        key: str,
        regions: Iterable[api.Region],
        *,
        style: api.HighlightStyle = "box",
        color: str | None = None,
    ) -> None:
        ed = self._widget
        rs = list(regions)
        flat = to_bytes(ed, [p for r in rs for p in (r.begin, r.end)])
        ranges = [(flat[2 * i], flat[2 * i + 1]) for i in range(len(rs))]
        self._rt.decorations.paint_indicator(ed, key, style, color, ranges)

    def mark_lines(self, key: str, lines: Iterable[int], *, color: str | None = None) -> None:
        ed = self._widget
        last = ed.GetLineCount() - 1
        ranges = []
        for line in lines:
            if 0 <= line <= last:
                start, end = ed.PositionFromLine(line), ed.GetLineEndPosition(line)
                if end == start:  # empty line: cover the line break so it shows
                    end = ed.PositionFromLine(line + 1) if line < last else start
                ranges.append((start, end))
        self._rt.decorations.paint_indicator(ed, key, "line", color, ranges)

    def annotate(self, key: str, line: int, text: str | None) -> None:
        ed = self._widget
        self._rt.decorations.touch(ed)
        margins.track(ed, self._rt.host.app)  # notes follow edits (API 1.3.0)
        decor.set_annotation(ed, (self._rt.name, key), line, text)

    def clear_decorations(self, key: str | None = None) -> None:
        self._rt.decorations.clear_view(self._widget, key)

    # -- API 1.3: margin and region markers
    def set_margin_markers(self, key: str, markers: Mapping[int, api.MarginMarker]) -> None:
        from untitled3000.core import plugin_marks as pm

        key = pm.check_key(key)
        if not isinstance(markers, Mapping):
            raise TypeError("markers must be a dict: line -> api.MarginMarker")
        checked: dict[int, pm.MarginMark] = {}
        for line, m in markers.items():
            ln = pm.check_line(line)
            if not isinstance(m, api.MarginMarker):
                raise TypeError(f"a marker must be an api.MarginMarker, not {type(m).__name__}")
            checked[ln] = pm.check_margin_marker(
                m.text, m.icon, m.color, m.tooltip, m.command, m.args
            )
        ed = self._widget
        if self._rt.stopped:
            return
        self._rt.decorations.touch(ed)
        margins.set_marks(ed, self._rt.host.app, (self._rt.name, key), checked)

    def clear_margin_markers(self, key: str | None = None) -> None:
        if key is not None:
            from untitled3000.core.plugin_marks import check_key

            check_key(key)
        margins.clear(self._widget, self._rt.name, key, regions=False)

    def set_region_markers(self, key: str, regions: Sequence[api.RegionMarker]) -> None:
        from untitled3000.core import plugin_marks as pm

        key = pm.check_key(key)
        if isinstance(regions, str | bytes) or not isinstance(regions, Sequence):
            raise TypeError("regions must be a list of api.RegionMarker")
        checked: list[pm.RegionMark] = []
        for r in regions:
            if not isinstance(r, api.RegionMarker):
                raise TypeError(f"a region must be an api.RegionMarker, not {type(r).__name__}")
            checked.append(
                pm.check_region_marker(r.start_line, r.end_line, r.style, r.color, r.label)
            )
        ed = self._widget
        if self._rt.stopped:
            return
        self._rt.decorations.touch(ed)
        margins.set_regions(ed, self._rt.host.app, (self._rt.name, key), checked)

    def clear_region_markers(self, key: str | None = None) -> None:
        if key is not None:
            from untitled3000.core.plugin_marks import check_key

            check_key(key)
        margins.clear(self._widget, self._rt.name, key, marks=False)

    # -- API 1.2: view state
    def get_state(self) -> dict[str, Any]:
        return view_state.get_state(self._widget.buffer.plugin_state, self._rt.name)

    def set_state(self, state: dict[str, Any]) -> None:
        buffer = self._widget.buffer
        states = view_state.set_state(buffer.plugin_state, self._rt.name, state)  # checks it
        if not self._rt.stopped:
            buffer.plugin_state = states

    # -- API 1.3: the view's window and project
    @property
    def window(self) -> api.Window | None:
        from untitled3000.ui.plugins.wx_window import WxWindow  # seam: WxWindow imports this module

        found = _place_of(self._rt.host.app, self._widget)
        return WxWindow(found[0], self._rt) if found is not None else None

    @property
    def project_root(self) -> Path | None:
        found = _place_of(self._rt.host.app, self._widget)
        return found[1] if found is not None else None

    def activate(self, *, focus: bool = True) -> bool:
        if not isinstance(focus, bool):
            raise TypeError(f"focus must be a bool, not {type(focus).__name__}")
        ed = live_view(self._ed)
        if ed is None or self._rt.stopped:
            return False
        for frame in list(self._rt.host.app.windows):
            if not frame or not any(v is ed for v in frame.views()):
                continue  # elsewhere, or parked with a project the window does not show
            if focus:
                if frame.IsIconized():
                    frame.Iconize(False)
                frame.Raise()
            area = frame.area_of_view(ed)  # its own area: a floating window's too
            if area is None:
                return False
            if focus:
                if area.floating:
                    area.host.Raise()
                frame.focus_area(area)  # before the selection: commands then act there
            # one selection (select_page also moves the focus): not focus_view on top of it
            area.notebook.select_page(ed.page or ed.GetParent(), focus=focus)
            return True
        return False


def _place_of(app: Any, ed: EditorView) -> tuple[MainFrame, Path | None] | None:
    """The window ``ed`` is in and its project's folder — the shown project's, or that of
    the parked (warm) project the tab belongs to."""
    for frame in list(app.windows):
        if not frame:
            continue
        if any(v is ed for v in frame.views()):
            return frame, frame.project_root
        manager = getattr(frame, "workspace", None)
        for ws in list(manager.warm.values()) if manager is not None else ():
            nb = ws.notebook
            if nb and any(
                getattr(nb.GetPage(i), "view", None) is ed for i in range(nb.GetPageCount())
            ):
                return frame, ws.root
    return None
