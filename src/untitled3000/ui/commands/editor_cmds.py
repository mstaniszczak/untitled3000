"""Text commands operating on the active EditorView (each runs as one undo step)."""

from __future__ import annotations

from collections.abc import Callable

import wx
import wx.stc as stc

from untitled3000.core import selection, textops
from untitled3000.core.commands import CommandContext, CommandSet
from untitled3000.ui.editor.view import EditorView

commands = CommandSet(owner="builtin")


def _view(ctx: CommandContext) -> EditorView:
    return ctx.view


def _line_span(v: EditorView, anchor: int, caret: int) -> tuple[int, int]:
    """Lines covered by a selection; a selection ending at column 0 excludes that line."""
    start, end = sorted((anchor, caret))
    first = v.LineFromPosition(start)
    last = v.LineFromPosition(end)
    if end > start and last > first and v.PositionFromLine(last) == end:
        last -= 1
    return first, last


def _selected_line_blocks(v: EditorView) -> list[tuple[int, int]]:
    """Merged, sorted (first, last) line ranges of all selections."""
    spans = sorted(_line_span(v, a, c) for a, c in v.selections())
    merged: list[tuple[int, int]] = []
    for first, last in spans:
        if merged and first <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        else:
            merged.append((first, last))
    return merged


def _line_text(v: EditorView, line: int) -> str:
    return v.GetTextRange(v.PositionFromLine(line), v.GetLineEndPosition(line))


def _replace_lines(v: EditorView, first: int, last: int, lines: list[str]) -> None:
    start = v.PositionFromLine(first)
    end = v.GetLineEndPosition(last)
    v.SetTargetRange(start, end)
    eol = {stc.STC_EOL_CRLF: "\r\n", stc.STC_EOL_CR: "\r"}.get(v.GetEOLMode(), "\n")
    v.ReplaceTarget(eol.join(lines))


# -- comments ----------------------------------------------------------------------------------
@commands.command("editor.toggle_comment", title="Edit: Toggle Comment", kind="text")
def toggle_comment(ctx: CommandContext) -> None:
    """Toggle line comments on all lines touched by the selections."""
    v = _view(ctx)
    token = v.line_comment_token()
    if token is None:
        block = v.block_comment_tokens()
        if block is not None:
            toggle_block_comment(ctx)
        return
    saved = [(_line_col(v, a), _line_col(v, c)) for a, c in v.selections()]
    changed: dict[int, tuple[bytes, bytes]] = {}  # line -> (old, new) as UTF-8 bytes
    for first, last in reversed(_selected_line_blocks(v)):
        lines = [_line_text(v, i) for i in range(first, last + 1)]
        new = textops.toggle_line_comments(lines, token)
        if new != lines:
            _replace_lines(v, first, last, new)
            for i, (o, n) in enumerate(zip(lines, new, strict=True)):
                if o != n:
                    changed[first + i] = (o.encode(), n.encode())
    # Keep every caret/anchor on the same character it was on (line count is unchanged).
    _restore_selections(v, saved, changed)


def _line_col(v: EditorView, pos: int) -> tuple[int, int]:
    line = v.LineFromPosition(pos)
    return line, pos - v.PositionFromLine(line)


def _restore_selections(
    v: EditorView,
    saved: list[tuple[tuple[int, int], tuple[int, int]]],
    changed: dict[int, tuple[bytes, bytes]],
) -> None:
    def pos(line: int, col: int) -> int:
        if line in changed:
            col = textops.map_column(changed[line][0], changed[line][1], col)
        return v.PositionFromLine(line) + col

    v.set_selections([(pos(al, ac), pos(cl, cc)) for (al, ac), (cl, cc) in saved], 0)


@commands.command("editor.toggle_block_comment", title="Edit: Toggle Block Comment", kind="text")
def toggle_block_comment(ctx: CommandContext) -> None:
    """Wrap / unwrap the selection (or line) in a block comment."""
    v = _view(ctx)
    tokens = v.block_comment_tokens()
    if tokens is None:
        return
    start_tok, end_tok = tokens
    sels = sorted((min(a, c), max(a, c)) for a, c in v.selections())
    for start, end in reversed(sels):
        if start == end:
            line = v.LineFromPosition(start)
            start, end = v.PositionFromLine(line), v.GetLineEndPosition(line)
        text = v.GetTextRange(start, end)
        v.SetTargetRange(start, end)
        v.ReplaceTarget(textops.toggle_block_comment(text, start_tok, end_tok))


# -- indentation -------------------------------------------------------------------------------
@commands.command("editor.indent", title="Edit: Indent", kind="text")
def indent(ctx: CommandContext) -> None:
    """Indent the selected lines (or the current line) by one level."""
    v = _view(ctx)
    width = v.GetIndent()
    for first, last in _selected_line_blocks(v):
        for line in range(first, last + 1):
            if _line_text(v, line).strip() or first == last:
                v.SetLineIndentation(line, v.GetLineIndentation(line) + width)


@commands.command("editor.unindent", title="Edit: Unindent", kind="text")
def unindent(ctx: CommandContext) -> None:
    """Unindent the selected lines (or the current line) by one level."""
    v = _view(ctx)
    width = v.GetIndent()
    for first, last in _selected_line_blocks(v):
        for line in range(first, last + 1):
            cur = v.GetLineIndentation(line)
            if cur:
                v.SetLineIndentation(line, max(0, (cur - 1) // width * width))


# -- lines -------------------------------------------------------------------------------------
@commands.command("editor.duplicate_line", title="Edit: Duplicate Line", kind="text")
def duplicate_line(ctx: CommandContext) -> None:
    """Duplicate the selection, or the current line when the selection is empty."""
    _view(ctx).SelectionDuplicate()


@commands.command("editor.delete_line", title="Edit: Delete Line", kind="text")
def delete_line(ctx: CommandContext) -> None:
    """Delete the line(s) touched by the selections."""
    v = _view(ctx)
    for first, last in reversed(_selected_line_blocks(v)):
        start = v.PositionFromLine(first)
        end = v.PositionFromLine(last + 1) if last + 1 < v.GetLineCount() else v.GetLength()
        if last + 1 >= v.GetLineCount() and first > 0:
            start = v.GetLineEndPosition(first - 1)  # last line: eat the preceding EOL
        v.DeleteRange(start, end - start)


@commands.command("editor.expand_selection_to_line", title="Selection: Expand to Line", kind="text")
def expand_selection_to_line(ctx: CommandContext) -> None:
    """Select whole lines (incl. EOL); repeating extends the selection by the next line."""
    v = _view(ctx)
    new: list[tuple[int, int]] = []
    for a, c in v.selections():
        start, end = sorted((a, c))
        first = v.LineFromPosition(start)
        # A selection ending at a line start already covers the previous line fully, so the
        # line starting at `end` is the one to add next — LineFromPosition(end) gives exactly it.
        last = v.LineFromPosition(end)
        nxt = last + 1
        full_end = v.PositionFromLine(nxt) if nxt < v.GetLineCount() else v.GetLength()
        new.append((v.PositionFromLine(first), full_end))
    v.set_selections(new, 0)


@commands.command("editor.move_line_up", title="Edit: Move Line Up", kind="text")
def move_line_up(ctx: CommandContext) -> None:
    """Move the selected line(s) up."""
    _view(ctx).MoveSelectedLinesUp()


@commands.command("editor.move_line_down", title="Edit: Move Line Down", kind="text")
def move_line_down(ctx: CommandContext) -> None:
    """Move the selected line(s) down."""
    _view(ctx).MoveSelectedLinesDown()


@commands.command("editor.insert_line_after", title="Edit: Insert Line After", kind="text")
def insert_line_after(ctx: CommandContext) -> None:
    """Insert a new indented line below the current one."""
    v = _view(ctx)
    v.LineEnd()
    v.NewLine()  # triggers auto-indent via CHARADDED


@commands.command("editor.insert_line_before", title="Edit: Insert Line Before", kind="text")
def insert_line_before(ctx: CommandContext) -> None:
    """Insert a new line above the current one with the same indent."""
    v = _view(ctx)
    line = v.LineFromPosition(v.GetCurrentPos())
    indent = v.GetLineIndentation(line)
    v.GotoPos(v.PositionFromLine(line))
    v.NewLine()
    v.GotoLine(line)
    v.SetLineIndentation(line, indent)
    v.GotoPos(v.GetLineIndentPosition(line))


@commands.command("editor.join_lines", title="Edit: Join Lines", kind="text")
def join_lines(ctx: CommandContext) -> None:
    """Join the next line (or the selected lines) into one, single-spaced."""
    v = _view(ctx)
    for first, last in reversed(_selected_line_blocks(v)):
        if first == last:
            last = first + 1
        if last >= v.GetLineCount():
            continue
        text = _line_text(v, first)
        for line in range(first + 1, last + 1):
            text = textops.join_lines(text, _line_text(v, line))
        start = v.PositionFromLine(first)
        v.SetTargetRange(start, v.GetLineEndPosition(last))
        v.ReplaceTarget(text)


def _convert_case(v: EditorView, fn: Callable[[str], str]) -> None:
    """Apply ``fn`` to every selection (empty selection → word at caret), keep selections.

    Done in Python rather than with Scintilla's UpperCase/LowerCase so that all Unicode
    (Polish ą→Ą, ß→SS, ...) converts correctly.
    """
    ranges = []
    for a, c in v.selections():
        start, end = sorted((a, c))
        if start == end:
            start, end = v.WordStartPosition(start, True), v.WordEndPosition(start, True)
        ranges.append((start, end, a <= c))
    # replace from the end so earlier positions stay valid; then shift for earlier edits
    order = sorted(range(len(ranges)), key=lambda i: ranges[i][0], reverse=True)
    deltas: dict[int, int] = {}
    for i in order:
        start, end, _ = ranges[i]
        old = v.GetTextRange(start, end)
        new = fn(old)
        if new != old:
            v.SetTargetRange(start, end)
            v.ReplaceTarget(new)
        deltas[i] = len(new.encode()) - (end - start)
    moved = selection.shift_after_edits(
        [(s, e) for s, e, _ in ranges], [deltas[i] for i in range(len(ranges))]
    )
    v.set_selections(
        [(s, e) if f else (e, s) for (s, e), (_, _, f) in zip(moved, ranges, strict=True)], 0
    )


@commands.command("editor.upper_case", title="Edit: Convert to Upper Case", kind="text")
def upper_case(ctx: CommandContext) -> None:
    """Convert the selections (or the word at the caret) to upper case."""
    _convert_case(_view(ctx), str.upper)


@commands.command("editor.lower_case", title="Edit: Convert to Lower Case", kind="text")
def lower_case(ctx: CommandContext) -> None:
    """Convert the selections (or the word at the caret) to lower case."""
    _convert_case(_view(ctx), str.lower)


# -- multiple selections -----------------------------------------------------------------------
def _sel_op(ctx: CommandContext, op: Callable[..., selection.SelectionState], **kw: object) -> None:
    v = _view(ctx)
    state = v.selection_state()
    new = op(v.GetTextRaw(), state, **kw) if kw else op(v.GetTextRaw(), state)
    if new is not state:
        v.apply_selection_state(new)


@commands.command("editor.find_all_under", title="Selection: Select All Occurrences", kind="text")
def find_all_under(ctx: CommandContext) -> None:
    """Alt+F3: empty selection → whole word under caret (case-sensitive); else literal."""
    _sel_op(ctx, selection.find_all_under)


@commands.command("editor.add_next_occurrence", title="Selection: Add Next Occurrence", kind="text")
def add_next_occurrence(ctx: CommandContext) -> None:
    """Ctrl+D: select word / add the next occurrence of the selection."""
    _sel_op(ctx, selection.add_next)


@commands.command("editor.skip_occurrence", title="Selection: Skip Occurrence", kind="text")
def skip_occurrence(ctx: CommandContext) -> None:
    """Ctrl+K Ctrl+D: drop the last added occurrence and add the next one."""
    _sel_op(ctx, selection.skip_next)


@commands.command("editor.undo_selection", title="Selection: Undo Selection Step", kind="text")
def undo_selection(ctx: CommandContext) -> None:
    """Ctrl+U: revert the last multi-selection step."""
    v = _view(ctx)
    state = v.selection_state()
    prev = selection.undo_step(state)
    if prev is not state:
        v.apply_selection_state(prev)


@commands.command("editor.add_caret_above", title="Selection: Add Caret Above", kind="text")
def add_caret_above(ctx: CommandContext) -> None:
    """Ctrl+Alt+Up: add a caret on the line above (keeps the column)."""
    _sel_op(ctx, selection.add_caret_line, down=False)


@commands.command("editor.add_caret_below", title="Selection: Add Caret Below", kind="text")
def add_caret_below(ctx: CommandContext) -> None:
    """Ctrl+Alt+Down: add a caret on the line below (keeps the column)."""
    _sel_op(ctx, selection.add_caret_line, down=True)


# -- selection ---------------------------------------------------------------------------------
@commands.command(
    "editor.single_selection",
    title="Selection: Single Selection",
    kind="text",
    is_enabled=lambda c: c.view.GetSelections() > 1,
)
def single_selection(ctx: CommandContext) -> None:
    """Collapse multiple selections to the main one (Escape)."""
    v = _view(ctx)
    v.set_selections([v.selections()[0]])


@commands.command("editor.select_all", title="Selection: Select All", kind="text")
def select_all(ctx: CommandContext) -> None:
    """Select the whole document."""
    _view(ctx).SelectAll()


# -- folding -----------------------------------------------------------------------------------
def _fold_header(v: EditorView, line: int) -> int:
    if v.GetFoldLevel(line) & stc.STC_FOLDLEVELHEADERFLAG:
        return line
    return v.GetFoldParent(line)


@commands.command("editor.fold", title="Code Folding: Fold", kind="text")
def fold(ctx: CommandContext) -> None:
    """Fold the code block containing the caret."""
    v = _view(ctx)
    header = _fold_header(v, v.LineFromPosition(v.GetCurrentPos()))
    if header >= 0 and v.GetFoldExpanded(header):
        v.ToggleFold(header)
        v.refresh_sticky()


@commands.command("editor.unfold", title="Code Folding: Unfold", kind="text")
def unfold(ctx: CommandContext) -> None:
    """Unfold the code block containing the caret."""
    v = _view(ctx)
    header = _fold_header(v, v.LineFromPosition(v.GetCurrentPos()))
    if header >= 0 and not v.GetFoldExpanded(header):
        v.ToggleFold(header)
        v.refresh_sticky()


@commands.command("editor.fold_all", title="Code Folding: Fold All", kind="text")
def fold_all(ctx: CommandContext) -> None:
    """Fold all foldable blocks in the file."""
    v = _view(ctx)
    v.FoldAll(stc.STC_FOLDACTION_CONTRACT)
    v.refresh_sticky()


@commands.command("editor.unfold_all", title="Code Folding: Unfold All", kind="text")
def unfold_all(ctx: CommandContext) -> None:
    """Unfold every folded block."""
    v = _view(ctx)
    v.FoldAll(stc.STC_FOLDACTION_EXPAND)
    v.refresh_sticky()


# -- goto --------------------------------------------------------------------------------------
@commands.command("editor.goto_line", title="Goto: Line…", kind="text")
def goto_line(ctx: CommandContext, line: int | None = None) -> None:
    """Go to a 1-based line (asks if not given). Goto Anything does the same: Ctrl+P, then ':'."""
    v = _view(ctx)
    if line is None:
        cur = v.LineFromPosition(v.GetCurrentPos()) + 1
        with wx.TextEntryDialog(
            ctx.window, f"Line (1-{v.GetLineCount()}):", "Goto Line", str(cur)
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            try:
                line = int(dlg.GetValue().strip())
            except ValueError:
                return
    target = max(0, min(v.GetLineCount() - 1, line - 1))
    v.EnsureVisibleEnforcePolicy(target)
    v.GotoLine(target)
    v.VerticalCentreCaret()
    v.SetFocus()


# -- clipboard / undo --------------------------------------------------------------------------
@commands.command(
    "editor.undo", title="Edit: Undo", kind="text", is_enabled=lambda c: c.view.CanUndo()
)
def undo(ctx: CommandContext) -> None:
    """Undo the last edit."""
    _view(ctx).undo_keeping_selections()


@commands.command(
    "editor.redo", title="Edit: Redo", kind="text", is_enabled=lambda c: c.view.CanRedo()
)
def redo(ctx: CommandContext) -> None:
    """Redo the last undone edit."""
    _view(ctx).undo_keeping_selections(redo=True)


@commands.command("editor.cut", title="Edit: Cut", kind="text")
def cut(ctx: CommandContext) -> None:
    """Cut the selection; with nothing selected, cut the whole line."""
    v = _view(ctx)
    if v.GetSelectionEmpty() and v.GetSelections() == 1:
        v.LineCut()  # nothing selected: cut the whole line
    else:
        v.Cut()


@commands.command("editor.copy", title="Edit: Copy", kind="text")
def copy(ctx: CommandContext) -> None:
    """Copy the selection; with nothing selected, copy the whole line."""
    v = _view(ctx)
    if v.GetSelectionEmpty() and v.GetSelections() == 1:
        v.LineCopy()
    else:
        v.Copy()


@commands.command("editor.paste", title="Edit: Paste", kind="text")
def paste(ctx: CommandContext) -> None:
    """Paste; with several carets, one clipboard line per caret (editor.multi_paste)."""
    _view(ctx).Paste()
