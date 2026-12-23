"""Apply a core Theme + settings to a StyledTextCtrl."""

from __future__ import annotations

import wx
import wx.stc as stc

from untitled3000.core.theme import ScopeStyle, Theme
from untitled3000.ui.editor import lexers

# Margins, left to right (Scintilla draws them in index order):
MARGIN_DEBUG = 0  # breakpoints + execution line arrows (ui/debug/gutter.py), like VS Code
MARGIN_NUMBERS = 1
MARGIN_PLUGIN = 2  # plugins' margin markers + region bars, a text margin (ui/plugins/margins.py)
MARGIN_SYMBOLS = 3  # diagnostics (decorations.py)
MARGIN_FOLD = 4
MARGIN_GIT = 5  # git change bars, right next to the text
MARGIN_COUNT = 6  # Scintilla has 5 margins by default: EditorView asks for one more

# Scintilla number registry (markers and indicators live in the *shared document*, so every
# view sharing it — split views, the minimap — sees and can clobber them; keep them unique):
#   markers:    0-4 breakpoints (enabled / disabled / conditional / logpoint / unverified),
#               5-6 current execution line (arrow / line background), 7-8 selected stack
#               frame (arrow / line background), 9 + 22 small arrows over a breakpoint
#               (ui/debug/gutter.py),
#               10-13 diagnostics (decorations.py), 14-16 git changes (git_decor.py),
#               17-19 + 21 merge conflict ours / base / theirs / marker lines (git_decor.py),
#               20 minimap viewport (minimap.py),
#               23 review thread bubble (symbols margin) + 24 invisible anchor per review
#               thread (ui/forge/decor.py),
#               25-31 fold markers (Scintilla)
#   indicators: 8 Ctrl+click link underline (ctrl_click.py), 9 find matches
#               (find_panel.py), 10-14 diagnostics (decorations.py),
#               15 first line of an unreviewed hunk, minimap only (review_decor.py),
#               16-23 plugin highlights / line marks, a pool (ui/plugins/decor.py)
#   styles:     200 git blame EOL annotation (git_decor.py); review thread annotations
#               (below the line) use *extended* styles (AllocateExtendedStyles +
#               AnnotationSetStyleOffset, ui/forge/decor.py) — no lexer number is taken;
#               210-239 the plugin gutter column's text (ui/plugins/margins.py)
#   annotations: below-the-line annotations = review threads (ui/forge/decor.py), plugin
#               notes and region rules on other lines (extended style offset + 7, + 8-15,
#               ui/plugins/decor.py); end-of-line annotations = git blame of the caret line
#               (git_decor.py)
#   margin text: the plugin gutter column (MARGIN_PLUGIN, ui/plugins/margins.py), also used
#               for the unreviewed-hunk dot (owner ("untitled3000", "review"),
#               ui/git/review_marks.py)
# Own documents (no clash with the above): MicroPython REPL styles 0-3 (micropython/repl.py).


def colour(hex_: str) -> wx.Colour:
    return wx.Colour(hex_)


def _spec(
    style: ScopeStyle, default_fg: str, bg: str
) -> tuple[wx.Colour, wx.Colour, bool, bool, bool]:
    return (
        colour(style.fg or default_fg),
        colour(style.bg or bg),
        style.bold,
        style.italic,
        style.underline,
    )


def apply_base_style(ed: stc.StyledTextCtrl, theme: Theme, face: str, size: int) -> None:
    """Default style + StyleClearAll + margins/caret/selection colours."""
    bg = theme.color("background")
    fg = theme.color("foreground")
    ed.StyleResetDefault()
    ed.StyleSetFaceName(stc.STC_STYLE_DEFAULT, face)
    ed.StyleSetSize(stc.STC_STYLE_DEFAULT, size)
    ed.StyleSetForeground(stc.STC_STYLE_DEFAULT, colour(fg))
    ed.StyleSetBackground(stc.STC_STYLE_DEFAULT, colour(bg))
    ed.StyleClearAll()

    gutter_bg = colour(theme.color("gutter_background", bg))
    ed.StyleSetBackground(stc.STC_STYLE_LINENUMBER, gutter_bg)
    ed.StyleSetForeground(stc.STC_STYLE_LINENUMBER, colour(theme.color("gutter_foreground", fg)))
    ed.StyleSetForeground(stc.STC_STYLE_INDENTGUIDE, colour(theme.color("indent_guide", fg)))
    ed.StyleSetBackground(stc.STC_STYLE_INDENTGUIDE, colour(bg))
    ed.StyleSetForeground(stc.STC_STYLE_BRACELIGHT, colour(theme.color("brace_match_fg", fg)))
    ed.StyleSetBackground(stc.STC_STYLE_BRACELIGHT, colour(theme.color("brace_match_bg", bg)))
    ed.StyleSetBold(stc.STC_STYLE_BRACELIGHT, True)
    ed.StyleSetForeground(stc.STC_STYLE_BRACEBAD, colour(theme.color("brace_bad", fg)))
    ed.StyleSetBackground(stc.STC_STYLE_CONTROLCHAR, colour(bg))

    ed.SetCaretForeground(colour(theme.color("caret", fg)))
    ed.SetAdditionalCaretForeground(colour(theme.color("caret", fg)))
    apply_selection_colours(ed, theme)
    ed.SetCaretLineBackground(colour(theme.color("line_highlight", bg)))
    ed.SetWhitespaceForeground(True, colour(theme.color("whitespace", fg)))
    ed.SetEdgeColour(colour(theme.color("ruler", fg)))

    fold_bg = colour(theme.color("fold_margin", bg))
    ed.SetFoldMarginColour(True, fold_bg)
    ed.SetFoldMarginHiColour(True, fold_bg)
    marker_fg = colour(theme.color("fold_marker", fg))
    for marker, symbol in (
        (stc.STC_MARKNUM_FOLDEROPEN, stc.STC_MARK_BOXMINUS),
        (stc.STC_MARKNUM_FOLDER, stc.STC_MARK_BOXPLUS),
        (stc.STC_MARKNUM_FOLDERSUB, stc.STC_MARK_VLINE),
        (stc.STC_MARKNUM_FOLDERTAIL, stc.STC_MARK_LCORNER),
        (stc.STC_MARKNUM_FOLDEREND, stc.STC_MARK_BOXPLUSCONNECTED),
        (stc.STC_MARKNUM_FOLDEROPENMID, stc.STC_MARK_BOXMINUSCONNECTED),
        (stc.STC_MARKNUM_FOLDERMIDTAIL, stc.STC_MARK_TCORNER),
    ):
        ed.MarkerDefine(marker, symbol, fold_bg, marker_fg)
        ed.MarkerSetBackground(marker, marker_fg)
        ed.MarkerSetForeground(marker, fold_bg)


def apply_selection_colours(ed: stc.StyledTextCtrl, theme: Theme, *, active: bool = True) -> None:
    """Selection colours of ``ed``: ``selection`` / ``additional_selection`` while it has the
    focus (``active``), ``selection_inactive`` for every selection otherwise.

    Selected text is drawn in ``selection_foreground`` when the theme sets it, else in its own
    syntax colours. wxSTC turns a selection foreground on by default (the system's highlight
    text colour, white), which made selected text white in a light theme.

    The Scintilla in wxPython 4.3 (5.0.0) has no inactive-selection colours of its own
    (``SC_ELEMENT_SELECTION_INACTIVE_*`` / ``SCI_SETSELECTIONLAYER`` came with 5.0.1; the
    messages are ignored), so the editor swaps the colours itself on focus changes
    (``EditorView.show_selection_active``).
    """
    selection = theme.color("selection")
    if active:
        main = selection
        extra = theme.color("additional_selection", selection)
    else:
        main = extra = theme.color("selection_inactive", selection)
    ed.SetSelBackground(True, colour(main))
    ed.SetSelAlpha(stc.STC_ALPHA_NOALPHA)
    ed.SetAdditionalSelBackground(colour(extra))
    ed.SetAdditionalSelAlpha(stc.STC_ALPHA_NOALPHA)
    text = theme.ui.get("selection_foreground")
    if text:
        ed.SetSelForeground(True, colour(text))
        ed.SetAdditionalSelForeground(colour(text))
    else:
        ed.SetSelForeground(False, colour(theme.color("foreground")))


def apply_syntax(ed: stc.StyledTextCtrl, theme: Theme, syntax: str) -> None:
    """Select the lexer for ``syntax`` and colour its styles from the theme scopes."""
    bg = theme.color("background")
    fg = theme.color("foreground")
    ldef = lexers.lexer_for(syntax)
    if ldef is None:
        ed.SetLexer(stc.STC_LEX_NULL)
        return
    lexer_id = lexers.resolve(ldef.lexer)
    ed.SetLexer(lexer_id if lexer_id is not None else stc.STC_LEX_NULL)
    for i, words in enumerate(ldef.keywords):
        ed.SetKeyWords(i, words)
    for key, value in ldef.properties.items():
        ed.SetProperty(key, value)
    for const_name, scope in ldef.styles.items():
        style_id = lexers.resolve(const_name)
        if style_id is None:
            continue
        f, b, bold, italic, underline = _spec(theme.scope(scope), fg, bg)
        ed.StyleSetForeground(style_id, f)
        ed.StyleSetBackground(style_id, b)
        ed.StyleSetBold(style_id, bold)
        ed.StyleSetItalic(style_id, italic)
        ed.StyleSetUnderline(style_id, underline)
