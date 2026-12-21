"""Language pack lexers (API 1.8.0): the wx check and the registry (no window)."""

from __future__ import annotations

from untitled3000.core.language_packs import LexerContribution
from untitled3000.ui.editor import lexers


def test_a_valid_lexer_and_an_unknown_style() -> None:
    c = LexerContribution(
        "toy", "STC_LEX_CPP", ("", "let"), {"STC_C_WORD": "keyword", "STC_NOPE_X": "string"}
    )
    ldef, problems, warnings = lexers.check_contribution(c)
    assert problems == [] and ldef is not None
    assert ldef.styles == {"STC_C_WORD": "keyword"} and ldef.keywords == ("", "let")
    assert warnings == [
        'lexers (toy): style "STC_NOPE_X" is not in this editor\'s Scintilla: skipped'
    ]


def test_an_unknown_lexer_refuses_the_pack() -> None:
    ldef, problems, _ = lexers.check_contribution(LexerContribution("toy", "STC_LEX_TOY"))
    assert ldef is None
    assert problems == [
        'lexers (toy): "lexer": "STC_LEX_TOY" is not a lexer of this editor\'s Scintilla'
    ]


def test_a_pack_lexer_replaces_the_editors_until_disposed() -> None:
    core = lexers.lexer_for("css")
    mine = lexers.LexerDef("STC_LEX_CSS", (), {}, {"lexer.css.scss.language": "1"})
    h = lexers.PACK_LEXERS.register("css", mine, "pack_css")
    try:
        assert lexers.lexer_for("css") is mine
        assert lexers.lexer_for("toy") is None
    finally:
        h.dispose()
    assert lexers.lexer_for("css") is core
