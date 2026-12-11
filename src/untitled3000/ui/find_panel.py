"""Find / replace panel (a strip at the bottom of the editor area)."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable
from typing import TYPE_CHECKING

import wx
import wx.stc as stc

from untitled3000.core.find import (
    FindError,
    FindQuery,
    FindTimeout,
    Match,
    find_all,
    next_match,
    replace_all,
)
from untitled3000.core.keymap import key_label
from untitled3000.core.theme import Theme
from untitled3000.ui.editor.apply_edits import apply_edits
from untitled3000.ui.editor.styling import colour

if TYPE_CHECKING:
    from untitled3000.core.async_bridge import Cancellable, Dispatcher
    from untitled3000.ui.editor.view import EditorView

FIND_INDICATOR = 9  # container indicators start at 8
# fill opacity (0-255) of the match highlight in the editor: drawn over the selection too, so
# the current match is ``find_highlight`` at this alpha over ``selection`` (tests/core/test_theme)
FIND_ALPHA = 70
MAX_HIGHLIGHTS = 20_000  # also where search as you type stops collecting matches
INCREMENTAL_LIMIT = 2 * 1024 * 1024  # above this size, search only on Enter
SEARCH_DELAY = 0.12  # s after the last keystroke before searching as you type
# s one search as you type may take: longer (a slow pattern, a huge buffer) → Enter searches
INCREMENTAL_BUDGET = 0.1


def define_find_indicator(ed: stc.StyledTextCtrl, theme: Theme, *, minimap: bool = False) -> None:
    c = colour(theme.color("find_highlight", theme.color("selection")))
    ed.IndicatorSetStyle(
        FIND_INDICATOR, stc.STC_INDIC_FULLBOX if minimap else stc.STC_INDIC_ROUNDBOX
    )
    ed.IndicatorSetForeground(FIND_INDICATOR, c)
    ed.IndicatorSetAlpha(FIND_INDICATOR, 200 if minimap else FIND_ALPHA)
    ed.IndicatorSetOutlineAlpha(FIND_INDICATOR, 220 if minimap else 160)
    ed.IndicatorSetUnder(FIND_INDICATOR, True)


def _eol(view: EditorView) -> str:
    """The buffer's line end: what a line break in a replacement becomes."""
    return {stc.STC_EOL_CRLF: "\r\n", stc.STC_EOL_CR: "\r"}.get(view.GetEOLMode(), "\n")


def _template(field: wx.TextCtrl) -> str:
    """The replacement typed into ``field``. A line break in a one-line field reads back as a
    lone CR on macOS, which would go into the text as it is."""
    return field.GetValue().replace("\r\n", "\n").replace("\r", "\n")


class FindPanel(wx.Panel):
    def __init__(
        self,
        parent: wx.Window,
        get_view: Callable[[], EditorView | None],
        theme: Theme,
        dispatcher: Dispatcher | None = None,  # None: search as you type at once (no delay)
    ) -> None:
        super().__init__(parent)
        self.get_view = get_view
        self._dispatcher = dispatcher
        self._pending: Cancellable | None = None  # the delayed search as you type
        self._partial = False  # matches of a search as you type that stopped at its cap
        self.matches: list[Match] = []
        self.query: FindQuery | None = None
        self._origin = 0
        self._scope: tuple[int, int] | None = None  # "in selection" byte range
        self._scope_view: EditorView | None = None  # the view ``_scope`` belongs to
        # what ``matches`` were computed for: (view, its change_counter, query, scope)
        self._searched: tuple[EditorView, int, FindQuery, tuple[int, int] | None] | None = None
        self._highlighted: EditorView | None = None
        self._kept_active: EditorView | None = None  # see _on_child_focus
        self.replace_mode = False

        def toggle(label: str, tip: str) -> wx.ToggleButton:
            b = wx.ToggleButton(
                self, label=label, size=self.FromDIP(wx.Size(34, -1)), style=wx.BORDER_NONE
            )
            b.SetToolTip(tip)
            b.Bind(wx.EVT_TOGGLEBUTTON, lambda e: self.refresh())
            return b

        self.regex = toggle(".*", f"Regular expression ({key_label('alt+r')})")
        self.case = toggle("Aa", f"Case sensitive ({key_label('alt+c')})")
        self.word = toggle("“w”", f"Whole word ({key_label('alt+w')})")
        self.in_sel = toggle("[ ]", f"In selection ({key_label('alt+s')})")
        self.find_text = wx.TextCtrl(self, style=wx.TE_PROCESS_ENTER)
        self.find_text.SetHint("Find")
        self.replace_text = wx.TextCtrl(self, style=wx.TE_PROCESS_ENTER)
        self.replace_text.SetHint("Replace")
        self.info = wx.StaticText(
            self, label="", size=self.FromDIP(wx.Size(110, -1)), style=wx.ST_NO_AUTORESIZE
        )
        btn_prev = wx.Button(self, label="Prev", style=wx.BU_EXACTFIT)
        btn_prev.SetToolTip(
            f"Previous match ({key_label('shift+enter')} / {key_label('shift+f3')})"
        )
        btn_next = wx.Button(self, label="Find", style=wx.BU_EXACTFIT)
        btn_next.SetToolTip(f"Next match ({key_label('enter')} / {key_label('f3')})")
        btn_all = wx.Button(self, label="Find All", style=wx.BU_EXACTFIT)
        btn_all.SetToolTip(f"Select every match as multiple selections ({key_label('alt+enter')})")
        self.btn_replace = wx.Button(self, label="Replace", style=wx.BU_EXACTFIT)
        self.btn_replace_all = wx.Button(self, label="Replace All", style=wx.BU_EXACTFIT)
        btn_close = wx.Button(
            self, label="✕", size=self.FromDIP(wx.Size(28, -1)), style=wx.BU_EXACTFIT
        )

        # Find in Files: "Where" field (folders, include globs, -exclude globs)
        self.where_text = wx.TextCtrl(self, style=wx.TE_PROCESS_ENTER)
        self.where_text.SetHint("Where: project — or folders, *.py, -tests/ (comma separated)")
        self.btn_in_files = wx.Button(self, label="Find in Files", style=wx.BU_EXACTFIT)
        self.files_mode = False
        self.on_find_in_files: Callable[[FindQuery, str], None] | None = None

        grid = wx.FlexGridSizer(3, 4, 4, 6)
        grid.AddGrowableCol(2, 1)
        opts = wx.BoxSizer(wx.HORIZONTAL)
        for b in (self.regex, self.case, self.word, self.in_sel):
            opts.Add(b, 0, wx.RIGHT, 2)
        grid.Add(opts, 0, wx.ALIGN_CENTER_VERTICAL)
        grid.Add(self.info, 0, wx.ALIGN_CENTER_VERTICAL)
        grid.Add(self.find_text, 1, wx.EXPAND)
        row1 = wx.BoxSizer(wx.HORIZONTAL)
        for b in (btn_next, btn_prev, btn_all, btn_close):
            row1.Add(b, 0, wx.LEFT, 2)
        grid.Add(row1, 0)
        grid.AddSpacer(0)
        grid.AddSpacer(0)
        grid.Add(self.replace_text, 1, wx.EXPAND)
        row2 = wx.BoxSizer(wx.HORIZONTAL)
        for b in (self.btn_replace, self.btn_replace_all):
            row2.Add(b, 0, wx.LEFT, 2)
        grid.Add(row2, 0)
        grid.AddSpacer(0)
        grid.AddSpacer(0)
        grid.Add(self.where_text, 1, wx.EXPAND)
        grid.Add(self.btn_in_files, 0)
        self._replace_row = (self.replace_text, self.btn_replace, self.btn_replace_all)
        self._files_row = (self.where_text, self.btn_in_files)
        self.btn_in_files.Bind(wx.EVT_BUTTON, lambda e: self.find_in_files())
        self.where_text.Bind(wx.EVT_KEY_DOWN, self._on_key)
        for w in self._files_row:
            w.Hide()
        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(grid, 1, wx.EXPAND | wx.ALL, 6)
        self.SetSizer(outer)
        self.apply_theme(theme)

        self.find_text.Bind(wx.EVT_TEXT, lambda e: self._search_soon())
        for ctrl in (self.find_text, self.replace_text):
            ctrl.Bind(wx.EVT_KEY_DOWN, self._on_key)
        btn_next.Bind(wx.EVT_BUTTON, lambda e: self.find_next())
        btn_prev.Bind(wx.EVT_BUTTON, lambda e: self.find_next(forward=False))
        btn_all.Bind(wx.EVT_BUTTON, lambda e: self.find_all_select())
        self.btn_replace.Bind(wx.EVT_BUTTON, lambda e: self.replace_next())
        self.btn_replace_all.Bind(wx.EVT_BUTTON, lambda e: self.replace_everything())
        btn_close.Bind(wx.EVT_BUTTON, lambda e: self.close())
        for child in self.GetChildren():
            child.Bind(wx.EVT_SET_FOCUS, self._on_child_focus)
            child.Bind(wx.EVT_KILL_FOCUS, self._on_child_focus)

    def apply_theme(self, theme: Theme) -> None:
        bg = colour(theme.color("chrome_background", theme.color("background")))
        fg = colour(theme.color("chrome_foreground", theme.color("foreground")))
        self.SetBackgroundColour(bg)
        self.info.SetForegroundColour(fg)
        for t in (self.find_text, self.replace_text):
            t.SetBackgroundColour(colour(theme.color("background")))
            t.SetForegroundColour(colour(theme.color("foreground")))
        self._theme = theme

    def _on_child_focus(self, evt: wx.FocusEvent) -> None:
        """The current match is the editor's selection: keep it in the focused selection
        colours while the focus is in this panel (the view turned them inactive when the focus
        left it), and let them go inactive when the focus leaves the panel elsewhere. A kill
        comes before the set of the next control, so moving inside the panel ends active."""
        evt.Skip()
        if evt.GetEventType() == wx.wxEVT_SET_FOCUS:
            view = self.get_view()
            if view is not None:
                view.show_selection_active(True)
            self._kept_active = view
        else:
            kept, self._kept_active = self._kept_active, None
            if kept:  # not destroyed meanwhile
                kept.show_selection_active(False)

    # -- open / close -----------------------------------------------------------------------
    def open(self, *, replace: bool = False, files: bool = False) -> None:
        view = self.get_view()
        self.replace_mode = replace and not files
        self.files_mode = files
        for w in self._replace_row:
            w.Show(self.replace_mode)
        for w in self._files_row:
            w.Show(files)
        if files:
            self.in_sel.SetValue(False)
            self._clear_highlights()
        self._scope = None
        if view is not None:
            self._origin = min(view.GetSelectionStart(), view.GetSelectionEnd())
            sel = view.GetSelectedText()
            multi_line = "\n" in sel
            if sel and not multi_line and view.GetSelections() == 1:
                self.find_text.ChangeValue(sel)
            if multi_line:
                self.in_sel.SetValue(True)
            if self.in_sel.GetValue() and view.GetSelectionStart() != view.GetSelectionEnd():
                self._scope = (view.GetSelectionStart(), view.GetSelectionEnd())
                self._scope_view = view
        self.Show()
        self.GetParent().Layout()
        self.find_text.SetFocus()
        self.find_text.SelectAll()
        self.refresh(incremental=True)

    def close(self) -> None:
        self._clear_highlights()
        self.Hide()
        self.GetParent().Layout()
        view = self.get_view()
        if view is not None:
            view.SetFocus()

    # -- searching --------------------------------------------------------------------------
    def current_query(self) -> FindQuery | None:
        pattern = self.find_text.GetValue()
        if not pattern:
            return None
        return FindQuery(pattern, self.regex.GetValue(), self.case.GetValue(), self.word.GetValue())

    def _search_soon(self) -> None:
        """Typing in the find field: search when the typing pauses (each keystroke searched
        the whole buffer at once: 150-280 ms per key in a 2 MB file)."""
        self._cancel_pending()
        if self._dispatcher is None:
            self.refresh(incremental=True)
            return
        self._pending = self._dispatcher.call_later(SEARCH_DELAY, self._search_now)

    def _search_now(self) -> None:
        self._pending = None
        if self:  # not destroyed meanwhile
            self.refresh(incremental=True)

    def _cancel_pending(self) -> None:
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None

    def refresh(self, *, incremental: bool = False) -> bool:
        """Recompute matches + highlights. Returns False if there is nothing to search.

        ``incremental`` (search as you type): at most :data:`MAX_HIGHLIGHTS` matches and
        :data:`INCREMENTAL_BUDGET` seconds; otherwise every match up to ``MAX_MATCHES``."""
        self._cancel_pending()
        view = self.get_view()
        self._clear_highlights()
        self.matches = []
        self._partial = False
        self._searched = None
        if self.files_mode:  # searching files: Enter runs it, nothing to do in the buffer
            self._set_info("Enter: search files")
            return False
        q = self.current_query()
        self.query = q
        if view is None or q is None:
            self._set_info("")
            return False
        if incremental and view.GetLength() > INCREMENTAL_LIMIT:
            self._set_info("Enter to search")
            return False
        if not self.in_sel.GetValue() or self._scope_view is not view:
            self._scope = None  # (a range of another tab means nothing here)
        start, end = self._scope if self._scope else (0, None)
        try:
            if incremental:
                self.matches = find_all(
                    view.GetText(),
                    q,
                    start=start,
                    end=end,
                    limit=MAX_HIGHLIGHTS,
                    budget=INCREMENTAL_BUDGET,
                )
                self._partial = len(self.matches) >= MAX_HIGHLIGHTS
            else:
                self.matches = find_all(view.GetText(), q, start=start, end=end)
        except FindTimeout:
            # as you type: too slow to keep up with the keys; Enter searches (longer budget)
            self._set_info(
                "Enter to search" if incremental else "Regex too slow", error=not incremental
            )
            return False
        except FindError as e:
            self._set_info(str(e).split(":")[0], error=True)
            return False
        self._searched = (view, view.change_counter, q, self._scope)
        self._highlight(view)
        if incremental and self.matches:
            m = next_match(self.matches, self._origin)
            if m is not None:
                self._select(view, m)
        self._update_info(view)
        return True

    def _highlight(self, view: EditorView) -> None:
        view.SetIndicatorCurrent(FIND_INDICATOR)
        for m in self.matches[:MAX_HIGHLIGHTS]:
            if m.end > m.start:
                view.IndicatorFillRange(m.start, m.end - m.start)
        self._highlighted = view

    def view_moved(self, old: EditorView, new: EditorView, *, same_window: bool) -> None:
        """``old``'s tab moved as ``new``, a view of the same document (``ui/editor/move.py``;
        called while ``old`` still shows it). In this window the search state follows the
        new view (the highlights are document data); to another window it is dropped and
        the highlights cleared."""
        if not same_window:
            if self._highlighted is old:
                self._clear_highlights()
            if self._scope_view is old:
                self._scope_view, self._scope = None, None
            if self._searched is not None and self._searched[0] is old:
                self._searched = None
            if self._kept_active is old:
                self._kept_active = None
            return
        if self._highlighted is old:
            self._highlighted = new
        if self._scope_view is old:
            self._scope_view = new
        if self._searched is not None and self._searched[0] is old:
            self._searched = (new, *self._searched[1:])
        if self._kept_active is old:
            self._kept_active = new

    def _clear_highlights(self) -> None:
        v = self._highlighted
        if v:
            v.SetIndicatorCurrent(FIND_INDICATOR)
            v.IndicatorClearRange(0, v.GetLength())
        self._highlighted = None

    def _select(self, view: EditorView, m: Match) -> None:
        view.set_selections([(m.start, m.end)])
        view.EnsureVisibleEnforcePolicy(view.LineFromPosition(m.start))
        view.ScrollRange(m.end, m.start)

    def _update_info(self, view: EditorView) -> None:
        n = len(self.matches)
        if not n:
            self._set_info("No results", error=True)
            return
        if self._partial:
            self._set_info(f"{n}+ matches")
            return
        cur = view.GetSelectionStart()
        i = bisect_left(self.matches, cur, key=lambda m: m.start)
        found = i < n and self.matches[i].start == cur
        self._set_info(f"{i + 1} of {n}" if found else f"{n} matches")

    def _set_info(self, text: str, *, error: bool = False) -> None:
        self.info.SetLabel(text)
        theme = self._theme
        key = "brace_bad" if error else "chrome_foreground"
        self.info.SetForegroundColour(colour(theme.color(key, theme.color("foreground"))))

    def _up_to_date(self, view: EditorView) -> bool:
        """Are ``matches`` those of the current query in ``view`` as it is now? (Not after an
        edit or in another tab: their offsets would select shifted text, even half a
        character.)"""
        searched = self._searched
        return (
            searched is not None
            and searched[0] is view
            and searched[1] == view.change_counter
            and searched[2] == self.current_query()
            and searched[3] == (self._scope if self.in_sel.GetValue() else None)
            and self._pending is None  # typed, but the delayed search has not run yet
            and not self._partial  # search as you type stopped at its cap
        )

    def find_next(self, *, forward: bool = True) -> None:
        view = self.get_view()
        if view is None:
            return
        if not self._up_to_date(view) and not self.refresh():
            return
        if not self.matches:
            return
        pos = view.GetSelectionEnd() if forward else view.GetSelectionStart()
        m = next_match(self.matches, pos, forward=forward)
        if m is not None:
            self._select(view, m)
            self._origin = m.start
        self._update_info(view)

    def find_all_select(self) -> None:
        """Alt+Enter: turn every match into a selection (multi-cursor)."""
        view = self.get_view()
        if view is None or not self.refresh() or not self.matches:
            return
        view.set_selections([(m.start, m.end) for m in self.matches], 0)
        self.close()

    def replace_next(self) -> None:
        view = self.get_view()
        if view is None or not self.refresh() or not self.query:
            return
        cur = (view.GetSelectionStart(), view.GetSelectionEnd())
        hit = next((m for m in self.matches if (m.start, m.end) == cur), None)
        if hit is not None:
            from untitled3000.core.find import expand_replacement

            try:
                rep = expand_replacement(
                    self.query, hit, _template(self.replace_text), eol=_eol(view)
                )
            except FindError as e:
                self._set_info(str(e), error=True)
                return
            view.SetTargetRange(hit.start, hit.end)
            view.ReplaceTarget(rep)
            self._origin = hit.start + len(rep.encode())
            view.GotoPos(self._origin)
            self.refresh()
        self.find_next()

    def replace_everything(self) -> None:
        view = self.get_view()
        q = self.current_query()
        if view is None or q is None:
            return
        in_sel = self._scope and self.in_sel.GetValue() and self._scope_view is view
        start, end = self._scope if in_sel and self._scope else (0, None)
        try:
            pairs = replace_all(
                view.GetText(),
                q,
                _template(self.replace_text),
                start=start,
                end=end,
                eol=_eol(view),
            )
        except FindError as e:
            self._set_info(str(e), error=True)
            return
        if not pairs:
            self._set_info("No results", error=True)
            return
        # one undo step; the language servers get all the changes in one message
        # (a match replaced by itself would only add undo work)
        apply_edits(view, [(m.start, m.end, rep) for m, rep in pairs if rep != m.text])
        self._clear_highlights()
        self.matches = []
        self._set_info(f"Replaced {len(pairs)}")

    def find_in_files(self) -> None:
        q = self.current_query()
        if q is None:
            self._set_info("Type something to find", error=True)
            return
        if self.on_find_in_files is not None:
            self.on_find_in_files(q, self.where_text.GetValue())

    # -- keys -------------------------------------------------------------------------------
    def _on_key(self, evt: wx.KeyEvent) -> None:
        code = evt.GetKeyCode()
        if code == wx.WXK_ESCAPE:
            self.close()
        elif code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER) and self.files_mode:
            self.find_in_files()
        elif code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            if evt.AltDown():
                self.find_all_select()
            elif evt.GetEventObject() is self.replace_text:
                if evt.ControlDown() and evt.AltDown():
                    self.replace_everything()
                else:
                    self.replace_next()
            else:
                self.find_next(forward=not evt.ShiftDown())
        elif (
            evt.AltDown()
            and not evt.ControlDown()
            and code in (ord("R"), ord("C"), ord("W"), ord("S"))
        ):
            btn = {
                ord("R"): self.regex,
                ord("C"): self.case,
                ord("W"): self.word,
                ord("S"): self.in_sel,
            }[code]
            btn.SetValue(not btn.GetValue())
            self.refresh(incremental=True)
        else:
            evt.Skip()
