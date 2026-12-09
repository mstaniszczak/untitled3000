"""PHP, Twig, SCSS / Less and TypeScript highlighting: the Scintilla lexers and properties
chosen in ``ui/editor/lexers.py`` colour what a Symfony / web project contains."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest
import wx
import wx.stc as stc

from untitled3000.core.paths import package_data_dir
from untitled3000.core.theme import load_theme
from untitled3000.ui.editor import styling

type StyleAt = Callable[..., int]


@pytest.fixture
def colourise(wx_app: Any) -> Iterator[Callable[[str, str], tuple[stc.StyledTextCtrl, StyleAt]]]:
    frame = wx.Frame(None)
    theme = load_theme(package_data_dir() / "themes" / "untitled-dark.jsonc")

    def make(syntax: str, text: str) -> tuple[stc.StyledTextCtrl, StyleAt]:
        ed = stc.StyledTextCtrl(frame)
        styling.apply_syntax(ed, theme, syntax)
        ed.SetText(text)
        ed.Colourise(0, -1)

        def style(word: str, nth: int = 0) -> int:
            pos = -1
            for _ in range(nth + 1):
                pos = text.index(word, pos + 1)
            return ed.GetStyleAt(len(text[:pos].encode("utf-8")))

        return ed, style

    yield make
    frame.Destroy()


PHP = """\
<?php
// a comment
namespace App\\Controller;

final class HomeController
{
    public function index(string $name): string
    {
        return "Hello $name";
    }
}
"""


def test_php(colourise: Any) -> None:
    ed, style = colourise("php", PHP)
    assert ed.GetLexer() == stc.STC_LEX_HTML
    assert style("<?php") == stc.STC_H_QUESTION
    assert style("// a comment") == stc.STC_HPHP_COMMENTLINE
    for word in ("namespace", "final", "class", "public", "function", "return"):
        assert style(word) == stc.STC_HPHP_WORD, word
    assert style("$name") == stc.STC_HPHP_VARIABLE
    assert style('"Hello') == stc.STC_HPHP_HSTRING


TWIG = """\
{# a Twig comment #}
{% extends 'base.html.twig' %}
{% block body %}
  <h1 class="title">{{ title|upper }}</h1>
  <script>const n = 1;</script>
{% endblock %}
"""


def test_twig(colourise: Any) -> None:
    ed, style = colourise("twig", TWIG)
    assert ed.GetLexer() == stc.STC_LEX_HTML
    # the lexer's Django mode: delimiters as "ASP", the code inside with the Python styles
    # of server-side script (HPA), Twig's tags as its keywords
    assert style("{#") == stc.STC_H_ASP
    assert style("a Twig") == stc.STC_H_COMMENT
    assert style("extends") == stc.STC_HPA_WORD
    assert style("block") == stc.STC_HPA_WORD
    assert style("endblock") == stc.STC_HPA_WORD
    assert style("'base.html.twig'") in (stc.STC_HPA_CHARACTER, stc.STC_HPA_STRING)
    assert style("title|") == stc.STC_HPA_IDENTIFIER
    assert style("{{") == stc.STC_H_ASP
    assert style("<h1") == stc.STC_H_TAG
    assert style("class=") == stc.STC_H_ATTRIBUTE
    assert style("const") == stc.STC_HJ_KEYWORD


SCSS = """\
// a line comment
$brand: #336699;
.button {
  color: $brand;
  &:hover { color: red; }
  @include rounded(4px);
}
"""


def test_scss(colourise: Any) -> None:
    ed, style = colourise("scss", SCSS)
    assert ed.GetLexer() == stc.STC_LEX_CSS
    assert style("// a line") == stc.STC_CSS_COMMENT
    assert style("$brand") == stc.STC_CSS_VARIABLE
    assert style("button") == stc.STC_CSS_CLASS
    assert style("include rounded") == stc.STC_CSS_DIRECTIVE


def test_less(colourise: Any) -> None:
    _ed, style = colourise("less", "// c\n@brand: #333;\n.a { color: @brand; }\n")
    assert style("// c") == stc.STC_CSS_COMMENT
    assert style("@brand", 1) == stc.STC_CSS_VARIABLE


def test_typescript(colourise: Any) -> None:
    ts = "interface Point { x: number }\nconst p: Point = { x: 1 };\n"
    ed, style = colourise("typescript", ts)
    assert ed.GetLexer() == stc.STC_LEX_CPP
    assert style("interface") == stc.STC_C_WORD
    assert style("number") == stc.STC_C_WORD2
    assert style("const") == stc.STC_C_WORD


def test_dotenv(colourise: Any) -> None:
    ed, style = colourise("dotenv", "# comment\nAPP_ENV=dev\n")
    assert ed.GetLexer() == stc.STC_LEX_PROPERTIES
    assert style("# comment") == stc.STC_PROPS_COMMENT
