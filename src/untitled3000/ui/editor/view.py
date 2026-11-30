"""EditorView — the StyledTextCtrl wrapper used for every open buffer."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import wx
import wx.stc as stc

from untitled3000.core.buffer import Buffer
from untitled3000.core.selection import SelectionState
from untitled3000.core.settings import Settings
from untitled3000.core.syntax import get_syntax
from untitled3000.core.textfile import LoadedText
from untitled3000.core.textpos import Pos, to_offset
from untitled3000.core.theme import Theme
from untitled3000.core.undo_journal import JournalSnapshot, Op, UndoJournal, utf8_len
from untitled3000.ui.editor import styling
from untitled3000.ui.fonts import mono_face

_EOL_MODES = {"\r\n": stc.STC_EOL_CRLF, "\n": stc.STC_EOL_LF, "\r": stc.STC_EOL_CR}
_BRACES = "()[]{}"
_PY_DEDENT_KEYWORDS = re.compile(r"^\s*(return|pass|break|continue|raise)\b")

# Scintilla default keys that clash with our keymap, which provides the real ones.
_CLEAR_KEYS: tuple[tuple[int, int], ...] = (
    (ord("D"), stc.STC_SCMOD_CTRL),  # line duplicate (ours: add next occurrence)
    (ord("L"), stc.STC_SCMOD_CTRL),  # line cut (ours: expand to line)
    (ord("L"), stc.STC_SCMOD_CTRL | stc.STC_SCMOD_SHIFT),  # line delete
    (ord("T"), stc.STC_SCMOD_CTRL),  # line transpose
    (ord("T"), stc.STC_SCMOD_CTRL | stc.STC_SCMOD_SHIFT),  # line copy
    (ord("U"), stc.STC_SCMOD_CTRL),  # lower case (ours: soft undo / undo selection)
    (ord("U"), stc.STC_SCMOD_CTRL | stc.STC_SCMOD_SHIFT),  # upper case
    (ord("["), stc.STC_SCMOD_CTRL),  # paragraph up
    (ord("]"), stc.STC_SCMOD_CTRL),  # paragraph down
)

ChangeListener = Callable[["EditorView"], None]
# (view, line, UTF-8 byte column, deleted text, inserted text) — one Scintilla modification
TextChangeListener = Callable[["EditorView", int, int, str, str], None]

_UNDO_REDO = stc.STC_PERFORMED_UNDO | stc.STC_PERFORMED_REDO


class _EditorDropTarget(wx.DropTarget):
    """Accepts dropped files (→ open) *and* text (→ Scintilla's own drop handling).

    Scintilla registers a text-only drop target, which swallows file drops from Explorer;
    this composite target keeps in-editor text drag & drop working.
    """

    def __init__(self, view: EditorView) -> None:
        super().__init__()
        self.view = view
        self.composite = wx.DataObjectComposite()
        self.files = wx.FileDataObject()
        self.text = wx.TextDataObject()
        self.composite.Add(self.files, True)
        self.composite.Add(self.text)
        self.SetDataObject(self.composite)

    # Feedback while dragging is Scintilla's (drop caret); the data kind is known only in OnData.
    def OnEnter(self, x: int, y: int, defResult: wx.DragResult | int) -> wx.DragResult:
        return self.view.DoDragEnter(x, y, defResult)

    def OnDragOver(self, x: int, y: int, defResult: wx.DragResult | int) -> wx.DragResult:
        return self.view.DoDragOver(x, y, defResult)

    def OnLeave(self) -> None:
        self.view.DoDragLeave()

    def OnData(self, x: int, y: int, defResult: wx.DragResult | int) -> wx.DragResult:
        if not self.GetData():
            return wx.DragNone
        if self.composite.GetReceivedFormat().GetType() == wx.DF_FILENAME:
            if self.view.on_files_dropped is not None:
                paths = list(self.files.GetFilenames())
                wx.CallAfter(self.view.on_files_dropped, paths)
            return wx.DragCopy
        if not self.view.DoDropText(x, y, self.text.GetText()):
            return wx.DragNone
        return wx.DragResult(defResult)  # move/copy as Scintilla decided during drag-over


class EditorView(stc.StyledTextCtrl):
    def __init__(self, parent: wx.Window, buffer: Buffer) -> None:
        super().__init__(parent, style=wx.BORDER_NONE)
        self.buffer = buffer
        self.change_counter = 0  # increments on every text modification (save snapshots)
        self._settings: Settings | None = None
        self._theme: Theme | None = None
        self._font_delta = 0
        self.overrides: dict[str, object] = {}  # view-local settings (toggles), highest priority
        self._sel_state: SelectionState | None = None
        # selections in the focused colours (``selection``) or not (``selection_inactive``)
        self._selection_active = False
        self._restored_dirty = False
        self.is_preview = False  # transient Goto Anything preview tab
        self._collect_changes: list[tuple[str, int, int]] | None = None  # during undo/redo
        # mirror of Scintilla's undo history, saved with hot-exit buffers (core/undo_journal)
        self.journal = UndoJournal(is_clean=lambda: not self.GetModify())
        self._journal_paused = False
        self.on_dirty_changed: ChangeListener | None = None
        self.on_caret_moved: ChangeListener | None = None
        self.on_scrolled: ChangeListener | None = None  # vertical scroll / content change
        self.on_configured: ChangeListener | None = None  # settings/theme/syntax re-applied
        self.on_files_dropped: Callable[[list[str]], None] | None = None
        # right-click / menu key: (view, client point or None for the keyboard) — our own
        # menu (ui/editor_menu.py) instead of Scintilla's
        self.on_context_menu: Callable[[EditorView, wx.Point | None], None] | None = None
        self.on_text_changed: TextChangeListener | None = None  # LSP document sync
        self.on_char_typed: Callable[[EditorView, int], None] | None = None  # LSP triggers
        self.lsp_doc: Any = None  # ui.lsp.bridge.ViewDoc while a language server has it open
        self.extra_marks = False  # an extra store's diagnostics painted (settings problems)
        self.git_doc: Any = None  # ui.git.bridge.GitDoc while the file is in a git repository
        self.debug_doc: Any = None  # ui.debug.bridge._ViewHook (breakpoint margin, edits)
        self.page: Any = None  # the EditorPage holding this view (its parent may be a splitter)
        self.SetDropTarget(_EditorDropTarget(self))

        self.SetModEventMask(stc.STC_MOD_INSERTTEXT | stc.STC_MOD_DELETETEXT)
        self.UsePopUp(stc.STC_POPUP_TEXT)  # until a frame installs on_context_menu
        self._menu_shown_at = 0.0
        self.Bind(wx.EVT_CONTEXT_MENU, self._on_context_menu)  # keyboard: Shift+F10, menu key
        self.Bind(wx.EVT_RIGHT_UP, self._on_right_up)
        for key, mods in _CLEAR_KEYS:
            self.CmdKeyClear(key, mods)

        # multi-selection basics (Alt+F3 / Ctrl+D logic: core/selection.py)
        self.SetMultipleSelection(True)
        self.SetAdditionalSelectionTyping(True)
        self.SetMultiPaste(stc.STC_MULTIPASTE_EACH)
        self.SetMouseSelectionRectangularSwitch(True)
        self.SetRectangularSelectionModifier(stc.STC_KEYMOD_ALT)
        self.SetVirtualSpaceOptions(stc.STC_VS_RECTANGULARSELECTION)
        self.SetAdditionalCaretsBlink(True)

        self.SetIdleStyling(stc.STC_IDLESTYLING_ALL)
        self.SetLayoutCache(stc.STC_CACHE_PAGE)
        self.SetEndAtLastLine(False)
        self.SetScrollWidthTracking(True)
        self.SetScrollWidth(1)
        self.SetMarginLeft(4)
        self.SetBackSpaceUnIndents(True)
        self.SetTabIndents(True)
        self.SetIndentationGuides(stc.STC_IV_LOOKBOTH)

        # explicit masks: Scintilla's defaults show every non-fold marker in margin 1
        self.SetMarginType(styling.MARGIN_DEBUG, stc.STC_MARGIN_SYMBOL)
        self.SetMarginWidth(styling.MARGIN_DEBUG, 0)
        self.SetMarginMask(styling.MARGIN_DEBUG, 0)
        self.SetMarginType(styling.MARGIN_NUMBERS, stc.STC_MARGIN_NUMBER)
        self.SetMarginMask(styling.MARGIN_NUMBERS, 0)
        self.SetMarginType(styling.MARGIN_SYMBOLS, stc.STC_MARGIN_SYMBOL)
        self.SetMarginWidth(styling.MARGIN_SYMBOLS, 0)
        self.SetMarginMask(styling.MARGIN_SYMBOLS, 0)
        self.SetMarginType(styling.MARGIN_FOLD, stc.STC_MARGIN_SYMBOL)
        self.SetMarginMask(styling.MARGIN_FOLD, stc.STC_MASK_FOLDERS)
        self.SetMarginSensitive(styling.MARGIN_FOLD, True)
        self.SetAutomaticFold(stc.STC_AUTOMATICFOLD_SHOW | stc.STC_AUTOMATICFOLD_CHANGE)
        self.SetFoldFlags(stc.STC_FOLDFLAG_LINEAFTER_CONTRACTED)

        self.Bind(stc.EVT_STC_MODIFIED, self._on_modified)
        self.Bind(stc.EVT_STC_SAVEPOINTLEFT, self._on_savepoint)
        self.Bind(stc.EVT_STC_SAVEPOINTREACHED, self._on_savepoint)
        self.Bind(stc.EVT_STC_UPDATEUI, self._on_update_ui)
        self.Bind(stc.EVT_STC_CHARADDED, self._on_char_added)
        self.Bind(stc.EVT_STC_MARGINCLICK, self._on_margin_click)
        self.Bind(stc.EVT_STC_ZOOM, lambda e: self._update_number_margin())
        self.Bind(wx.EVT_SET_FOCUS, self._on_set_focus)
        self.Bind(wx.EVT_KILL_FOCUS, self._on_kill_focus)

    # -- configuration ----------------------------------------------------------------------
    def configure(self, settings: Settings, theme: Theme) -> None:
        """(Re)apply settings and theme. Cheap enough to call on every settings change."""
        self._settings, self._theme = settings, theme
        get = self.setting

        face = mono_face(str(get("editor.font_face", "Consolas")))
        size = int(get("editor.font_size", 11)) + self._font_delta
        tech = str(get("editor.technology", "directwrite"))
        self.SetTechnology(
            stc.STC_TECHNOLOGY_DIRECTWRITE if tech == "directwrite" else stc.STC_TECHNOLOGY_DEFAULT
        )
        styling.apply_base_style(self, theme, face, max(4, size))
        if not self._selection_active:
            styling.apply_selection_colours(self, theme, active=False)
        styling.apply_syntax(self, theme, self.buffer.syntax)
        from untitled3000.ui.find_panel import define_find_indicator

        define_find_indicator(self, theme)

        tab = int(get("editor.tab_size", 4))
        self.SetTabWidth(tab)
        self.SetIndent(tab)
        self.SetUseTabs(not bool(get("editor.translate_tabs_to_spaces", True)))
        self.SetMultiPaste(
            stc.STC_MULTIPASTE_ONCE
            if get("editor.multi_paste", "each") == "once"
            else stc.STC_MULTIPASTE_EACH
        )
        self.SetCaretLineVisible(bool(get("editor.highlight_line", True)))
        self.SetCaretLineVisibleAlways(True)
        self.SetCaretWidth(int(get("editor.caret_width", 2)))
        self.SetCaretPeriod(int(get("editor.caret_blink_ms", 500)))
        self.SetViewWhiteSpace(
            stc.STC_WS_VISIBLEALWAYS if get("editor.show_whitespace") else stc.STC_WS_INVISIBLE
        )
        large = self.is_large()
        # large files: no wrapping (layout of every line), lex only what is shown + after it
        self.SetWrapMode(
            stc.STC_WRAP_WORD if get("editor.word_wrap") and not large else stc.STC_WRAP_NONE
        )
        self.SetIdleStyling(stc.STC_IDLESTYLING_AFTERVISIBLE if large else stc.STC_IDLESTYLING_ALL)
        self.SetIndentationGuides(
            stc.STC_IV_LOOKBOTH if get("editor.indent_guides", True) else stc.STC_IV_NONE
        )
        rulers = get("editor.rulers", []) or []
        if isinstance(rulers, list) and rulers:
            self.SetEdgeMode(stc.STC_EDGE_MULTILINE)
            self.MultiEdgeClearAll()
            for col in rulers:
                self.MultiEdgeAddLine(int(col), styling.colour(theme.color("ruler")))
        else:
            self.SetEdgeMode(stc.STC_EDGE_NONE)
        self.SetMarginWidth(styling.MARGIN_FOLD, 14 if get("editor.folding", True) else 0)
        self._show_numbers = bool(get("editor.line_numbers", True))
        self._update_number_margin()
        self.SetEOLMode(_EOL_MODES[self.buffer.fmt.eol])
        mb = float(get("session.undo_history_mb", 4) or 0)
        was_enabled = self.journal.enabled
        self.journal.limit_bytes = max(0, int(mb * 1024 * 1024))
        if self.journal.enabled and not was_enabled:  # history so far was not recorded
            self.journal.reset(clean=False)
            if not self.GetModify() and not self._restored_dirty:
                self.journal.mark_saved()

    def _on_set_focus(self, evt: wx.FocusEvent) -> None:
        evt.Skip()
        self.show_selection_active(True)

    def _on_kill_focus(self, evt: wx.FocusEvent) -> None:
        evt.Skip()
        self.show_selection_active(False)

    @property
    def selection_active(self) -> bool:
        return self._selection_active

    def show_selection_active(self, active: bool) -> None:
        """Paint the selections in the theme's focused colours or in ``selection_inactive``.

        Follows the focus of this view; the find panel keeps the view active while the focus
        is in it (the current match is the selection)."""
        if active == self._selection_active:
            return
        self._selection_active = active
        if self._theme is not None:
            styling.apply_selection_colours(self, self._theme, active=active)

    def setting(self, key: str, default: Any = None) -> Any:
        """Effective setting for this view: overrides → project/user/default (per syntax)."""
        if key in self.overrides:
            return self.overrides[key]
        if self._settings is None:
            return default
        return self._settings.get(key, default, syntax=self.buffer.syntax)

    def is_large(self) -> bool:
        """Above ``files.large_file_threshold_mb``: degraded mode (no minimap/wrap, lazy lexing,
        later no LSP) to keep editing fast."""
        mb = float(self.setting("files.large_file_threshold_mb", 5))
        return self.GetLength() > mb * 1024 * 1024

    def _reconfigure(self) -> None:
        """Re-apply settings via the owning page (so the minimap follows) or directly."""
        if self._settings is None or self._theme is None:
            return
        page = self.page or self.GetParent()
        page_configure = getattr(page, "configure", None)
        if getattr(page, "view", None) is self and callable(page_configure):
            page_configure(self._settings, self._theme)
        else:
            self.configure(self._settings, self._theme)

    def set_override(self, key: str, value: object) -> None:
        self.overrides[key] = value
        self._reconfigure()

    def set_font_delta(self, delta: int) -> None:
        self._font_delta = delta
        self._reconfigure()

    def _update_number_margin(self) -> None:
        if not getattr(self, "_show_numbers", True):
            self.SetMarginWidth(styling.MARGIN_NUMBERS, 0)
            return
        digits = max(3, len(str(self.GetLineCount())))
        width = self.TextWidth(stc.STC_STYLE_LINENUMBER, "9" * (digits + 1))
        if self.GetMarginWidth(styling.MARGIN_NUMBERS) != width:
            self.SetMarginWidth(styling.MARGIN_NUMBERS, width)

    def set_syntax(self, syntax: str) -> None:
        self.buffer.syntax = syntax
        self._reconfigure()

    # -- content ----------------------------------------------------------------------------
    def _on_right_up(self, evt: wx.MouseEvent) -> None:
        # wxSTC does not turn a right click into EVT_CONTEXT_MENU once Scintilla's own popup
        # is off (STC_POPUP_NEVER), so the mouse opens our menu here
        if self.on_context_menu is None:
            evt.Skip()
            return
        self._menu_shown_at = time.monotonic()
        self.on_context_menu(self, evt.GetPosition())

    def _on_context_menu(self, evt: wx.ContextMenuEvent) -> None:
        if self.on_context_menu is None:
            evt.Skip()  # Scintilla's own menu
            return
        pos = evt.GetPosition()
        if pos != wx.DefaultPosition and time.monotonic() - self._menu_shown_at < 0.5:
            return  # the same right click, already handled by _on_right_up
        point = None if pos == wx.DefaultPosition else self.ScreenToClient(pos)
        self.on_context_menu(self, point)

    def load(self, loaded: LoadedText) -> None:
        self.buffer.fmt = loaded.fmt
        self.buffer.mixed_eol = loaded.mixed_eol
        self.buffer.disk_mtime_ns = loaded.mtime_ns
        self.buffer.disk_size = loaded.size
        self.SetEOLMode(_EOL_MODES[loaded.fmt.eol])
        with self._journal_off():  # no need to copy the whole text into the journal
            self.SetText(loaded.text)
        self.EmptyUndoBuffer()
        self.SetSavePoint()
        self.GotoPos(0)
        self._update_number_margin()

    def get_text(self) -> str:
        return self.GetText()

    def get_line_count(self) -> int:
        return self.GetLineCount()

    # core.textpos.LineLookup — UTF-8 (line, byte col) positions from the LSP models
    @property
    def line_count(self) -> int:
        return self.GetLineCount()

    def line_start(self, line: int) -> int:
        return self.PositionFromLine(line)

    def line_end(self, line: int) -> int:
        return self.GetLineEndPosition(line)

    def offset_of(self, pos: Pos) -> int:
        """Absolute byte position of a :class:`Pos` (LSP clamping rules)."""
        return to_offset(self, pos)

    def pos_of(self, offset: int) -> Pos:
        line = self.LineFromPosition(offset)
        return Pos(line, offset - self.PositionFromLine(line))

    @property
    def dirty(self) -> bool:
        """Unsaved changes — Scintilla's modify flag, or text restored from a hot-exit buffer
        (its undo history is gone, so Scintilla thinks it is clean)."""
        return self.GetModify() or self._restored_dirty

    def mark_restored_dirty(self) -> None:
        self._restored_dirty = True
        self.journal.mark_unsaved()  # no state in the history equals the file on disk
        if self.on_dirty_changed is not None:
            self.on_dirty_changed(self)

    def SetSavePoint(self) -> None:
        self._restored_dirty = False
        super().SetSavePoint()
        self.journal.mark_saved()
        if self.on_dirty_changed is not None:
            self.on_dirty_changed(self)

    def EmptyUndoBuffer(self) -> None:
        """Forget the undo history (also sets Scintilla's save point)."""
        super().EmptyUndoBuffer()
        self.journal.reset(clean=True)

    @contextmanager
    def _journal_off(self) -> Iterator[None]:
        paused, self._journal_paused = self._journal_paused, True
        try:
            yield
        finally:
            self._journal_paused = paused

    def history_snapshot(self) -> JournalSnapshot | None:
        """Undo history to keep with a hot-exit buffer (``None``: disabled or empty)."""
        j = self.journal
        return j.snapshot() if j.enabled and j.steps else None

    def restore_text(self, text: str, history: JournalSnapshot | None) -> bool:
        """Show a hot-exit buffer's ``text``; with its saved ``history`` rebuild Scintilla's
        undo/redo steps and save point. Returns whether the history was restored.

        Rebuild = base text (``history.base_text``), every step replayed as one undo group
        (save point set after step ``save_at``), then Undo for the redo steps. If anything
        doesn't add up, the text is shown without history and stays dirty until saved.
        """
        base = history.base_text(text) if history is not None and self.journal.enabled else None
        if history is not None and base is not None and self._replay(base, history, text):
            self.journal.adopt(history)
            if history.save_at is None:
                self.mark_restored_dirty()
            elif self.on_dirty_changed is not None:
                self.on_dirty_changed(self)
            return True
        with self._journal_off():
            self.SetText(text)
        self.EmptyUndoBuffer()
        self.mark_restored_dirty()
        return False

    def _replay(self, base: str, history: JournalSnapshot, expected: str) -> bool:
        def replay(step: tuple[Op, ...]) -> None:
            self.BeginUndoAction()
            for op in step:
                if op.kind == "i":
                    self.InsertText(op.pos, op.text)
                else:
                    self.DeleteRange(op.pos, op.nbytes)
            self.EndUndoAction()

        with self._journal_off():
            self.SetText(base)
            super().EmptyUndoBuffer()  # save point at the base text
            for k, step in enumerate(history.steps, 1):
                replay(step)
                if k == history.save_at:
                    super().SetSavePoint()
                elif k == 1 and history.save_at is None:
                    # no state equals the file: make Scintilla's save point unreachable like
                    # it does itself (save after step 1, undo, diverge by redoing it anew)
                    super().SetSavePoint()
                    self.Undo()
                    replay(step)
            for _ in range(len(history.steps) - history.cur):
                self.Undo()
        return self.GetText() == expected

    @contextmanager
    def undo_group(self) -> Iterator[None]:
        self.BeginUndoAction()
        try:
            yield
        finally:
            self.EndUndoAction()

    def replace_all_text(self, new: str, *, minimal: bool = True) -> bool:
        """Make the text ``new`` in one undo step (save participants, ``View.set_text``).

        ``minimal``: only the parts that differ are replaced (``core/minimal_edit``), from
        the last to the first, so carets, selections, folds and the scroll position outside
        them stay where they were; otherwise the whole text is replaced. False when the text
        already is ``new``."""
        from untitled3000.core.minimal_edit import minimal_edits, to_utf8

        old = self.GetText()
        if old == new:
            return False
        if minimal:
            replacements = to_utf8(old, minimal_edits(old, new))
        else:
            replacements = [(0, self.GetLength(), new)]
        x_offset = self.GetXOffset()
        with self.undo_group():
            for start, end, text in reversed(replacements):
                self.SetTargetRange(start, end)
                self.ReplaceTarget(text)
        if self.GetXOffset() != x_offset:
            self.SetXOffset(x_offset)
        return True

    # -- events -----------------------------------------------------------------------------
    def _on_modified(self, evt: stc.StyledTextEvent) -> None:
        self.change_counter += 1
        if not self._journal_paused and self.journal.enabled and evt.GetLength() > 0:
            self._journal_notification(evt)
        if self.on_text_changed is not None and evt.GetLength() > 0:
            pos = evt.GetPosition()
            line = self.LineFromPosition(pos)  # the text before pos is unchanged
            col = pos - self.PositionFromLine(line)
            text = evt.GetString()
            if evt.GetModificationType() & stc.STC_MOD_INSERTTEXT:
                self.on_text_changed(self, line, col, "", text)
            else:
                self.on_text_changed(self, line, col, text, "")
        if self._collect_changes is not None:
            mt = evt.GetModificationType()
            kind = "insert" if mt & stc.STC_MOD_INSERTTEXT else "delete"
            self._collect_changes.append((kind, evt.GetPosition(), evt.GetLength()))
        if evt.GetLinesAdded():
            self._update_number_margin()
        evt.Skip()

    def _journal_notification(self, evt: stc.StyledTextEvent) -> None:
        mt = evt.GetModificationType()
        text = evt.GetString()
        nbytes = evt.GetLength()
        op = Op("i" if mt & stc.STC_MOD_INSERTTEXT else "d", evt.GetPosition(), text, nbytes)
        if utf8_len(text) != nbytes:
            # text not representable (e.g. invalid UTF-8 bytes): history can't be trusted
            self.journal.reset(clean=not self.GetModify())
            return
        if mt & _UNDO_REDO:
            self.journal.performed(
                op,
                redo=bool(mt & stc.STC_PERFORMED_REDO),
                last=bool(mt & stc.STC_LASTSTEPINUNDOREDO),
            )
        else:
            self.journal.record(op, start=bool(mt & stc.STC_STARTACTION))

    def undo_keeping_selections(self, *, redo: bool = False) -> None:
        """Undo/Redo that brings back every caret/selection of a multi-cursor edit.

        Scintilla collapses to one caret after undoing a multi-selection edit; we watch the
        changes the undo performs and put carets (deletions) / selections (re-inserted text)
        at each place.
        """
        from untitled3000.core.selection import selections_from_changes

        self._collect_changes = []
        try:
            if redo:
                self.Redo()
            else:
                self.Undo()
            changes = self._collect_changes
        finally:
            self._collect_changes = None
        sels = selections_from_changes(changes)
        if len(sels) > 1:
            self.set_selections(sels, len(sels) - 1)
            self.EnsureCaretVisible()

    def _on_savepoint(self, evt: stc.StyledTextEvent) -> None:
        if self.on_dirty_changed is not None:
            self.on_dirty_changed(self)
        evt.Skip()

    def _on_update_ui(self, evt: stc.StyledTextEvent) -> None:
        updated = evt.GetUpdated()
        if updated & (stc.STC_UPDATE_SELECTION | stc.STC_UPDATE_CONTENT):
            self._match_braces()
            if self.on_caret_moved is not None:
                self.on_caret_moved(self)
        if updated & (stc.STC_UPDATE_V_SCROLL | stc.STC_UPDATE_CONTENT) and self.on_scrolled:
            self.on_scrolled(self)
        evt.Skip()

    def _match_braces(self) -> None:
        if not self.setting("editor.match_brackets", True):
            return
        pos = self.GetCurrentPos()
        brace = -1
        # GetCharAt returns a (possibly signed) byte; braces are ASCII
        if pos > 0 and chr(self.GetCharAt(pos - 1) & 0xFF) in _BRACES:
            brace = pos - 1
        elif chr(self.GetCharAt(pos) & 0xFF) in _BRACES:
            brace = pos
        if brace < 0:
            self.BraceHighlight(stc.STC_INVALID_POSITION, stc.STC_INVALID_POSITION)
            return
        other = self.BraceMatch(brace)
        if other == stc.STC_INVALID_POSITION:
            self.BraceBadLight(brace)
        else:
            self.BraceHighlight(brace, other)

    def _on_char_added(self, evt: stc.StyledTextEvent) -> None:
        evt.Skip()
        if self.on_char_typed is not None:
            self.on_char_typed(self, evt.GetKey())
        if evt.GetKey() not in (10, 13):
            return
        if not self.setting("editor.auto_indent", True):
            return
        # CR of a CRLF pair: wait for the LF event
        if evt.GetKey() == 13 and self.GetEOLMode() == stc.STC_EOL_CRLF:
            return
        self._auto_indent_all_carets()

    def _auto_indent_all_carets(self) -> None:
        smart = bool(self.setting("editor.smart_indent", True))
        for i in range(self.GetSelections()):
            caret = self.GetSelectionNCaret(i)
            line = self.LineFromPosition(caret)
            if line == 0:
                continue
            prev = line - 1
            indent = self.GetLineIndentation(prev)
            prev_text = self.GetLine(prev).rstrip("\r\n")
            if smart and self.buffer.syntax == "python":
                code = prev_text.split("#", 1)[0].rstrip()
                if code.endswith(":"):
                    indent += self.GetIndent()
                elif _PY_DEDENT_KEYWORDS.match(prev_text):
                    indent = max(0, indent - self.GetIndent())
            elif smart and prev_text.rstrip().endswith(("{", "[", "(")):
                indent += self.GetIndent()
            if indent <= 0:
                continue
            self.SetLineIndentation(line, indent)
            new_caret = self.GetLineIndentPosition(line)
            self.SetSelectionNCaret(i, new_caret)
            self.SetSelectionNAnchor(i, new_caret)

    def _on_margin_click(self, evt: stc.StyledTextEvent) -> None:
        if evt.GetMargin() == styling.MARGIN_FOLD:
            line = self.LineFromPosition(evt.GetPosition())
            if self.GetFoldLevel(line) & stc.STC_FOLDLEVELHEADERFLAG:
                self.ToggleFold(line)
        evt.Skip()

    # -- multiple selections (core/selection.py) ---------------------------------------------
    def selection_state(self) -> SelectionState:
        """Current selections as a core state; reuses the last applied state (with its
        Ctrl+U history and Ctrl+D mode) if the user hasn't changed the selection since."""
        sels = [
            (self.GetSelectionNAnchor(i), self.GetSelectionNCaret(i))
            for i in range(self.GetSelections())
        ]
        main = self.GetMainSelection()
        last = self._sel_state
        if last is not None and last.sels == sels and last.main == main:
            return last
        return SelectionState(sels, main)

    def set_selections(self, sels: list[tuple[int, int]], main: int = 0) -> None:
        """Replace all selections with ``(anchor, caret)`` pairs; ``main`` indexes ``sels``.

        Note: Scintilla's SetSelection (SCI_SETSEL) only changes the *main* selection and keeps
        the others, so we must ClearSelections first.
        """
        if not sels:
            return
        self.ClearSelections()
        a0, c0 = sels[0]
        self.SetSelection(a0, c0)
        for a, c in sels[1:]:
            self.AddSelection(c, a)  # AddSelection(caret, anchor)
        self.SetMainSelection(max(0, min(main, len(sels) - 1)))

    def apply_selection_state(self, state: SelectionState) -> None:
        main_anchor, main_caret = state.sels[state.main]
        self.set_selections(state.sels, state.main)  # keeps our order → states compare equal
        self.ScrollRange(main_anchor, main_caret)
        self._sel_state = state

    # -- helpers for text commands ----------------------------------------------------------
    def selections(self) -> list[tuple[int, int]]:
        """``(anchor, caret)`` for every selection, main first."""
        main = self.GetMainSelection()
        order = [main, *(i for i in range(self.GetSelections()) if i != main)]
        return [(self.GetSelectionNAnchor(i), self.GetSelectionNCaret(i)) for i in order]

    def line_comment_token(self) -> str | None:
        return get_syntax(self.buffer.syntax).line_comment

    def block_comment_tokens(self) -> tuple[str, str] | None:
        return get_syntax(self.buffer.syntax).block_comment
