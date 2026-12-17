"""Syntax id → Scintilla lexer, keyword lists, lexer properties and style→scope mapping.

Style constants are referenced by name and resolved with ``getattr`` so a constant missing in
a given wxPython build is skipped instead of crashing.
"""

from __future__ import annotations

import builtins
import keyword
from dataclasses import dataclass, field

import wx.stc as stc

from untitled3000.core.language_packs import LexerContribution
from untitled3000.core.owned_registry import OwnedRegistry

_PY_KEYWORDS = " ".join(sorted({*keyword.kwlist, *keyword.softkwlist}))
_PY_BUILTINS = " ".join([*sorted(n for n in dir(builtins) if not n.startswith("_")), "self", "cls"])

_JS_KEYWORDS = (
    "async await break case catch class const continue debugger default delete do else export "
    "extends finally for function if import in instanceof let new return static super switch "
    "this throw try typeof var void while with yield of get set"
)
_JS_WORD2 = "true false null undefined NaN Infinity console window document"
_CPP_KEYWORDS = (
    "alignas alignof and asm auto bool break case catch char char8_t char16_t char32_t class "
    "concept const consteval constexpr constinit const_cast continue co_await co_return "
    "co_yield decltype default delete do double dynamic_cast else enum explicit export extern "
    "false float for friend goto if inline int long mutable namespace new noexcept not nullptr "
    "operator or private protected public register reinterpret_cast requires return short "
    "signed sizeof static static_assert static_cast struct switch template this thread_local "
    "throw true try typedef typeid typename union unsigned using virtual void volatile wchar_t "
    "while xor"
)


@dataclass(frozen=True)
class LexerDef:
    lexer: str  # name of the STC_LEX_* constant
    keywords: tuple[str, ...] = ()
    styles: dict[str, str] = field(default_factory=dict)  # STC_* style const name -> scope
    properties: dict[str, str] = field(default_factory=dict)


LEXERS: dict[str, LexerDef] = {
    "python": LexerDef(
        "STC_LEX_PYTHON",
        (_PY_KEYWORDS, _PY_BUILTINS),
        {
            "STC_P_DEFAULT": "default",
            "STC_P_COMMENTLINE": "comment",
            "STC_P_COMMENTBLOCK": "comment",
            "STC_P_NUMBER": "number",
            "STC_P_STRING": "string",
            "STC_P_CHARACTER": "string",
            "STC_P_STRINGEOL": "invalid",
            "STC_P_TRIPLE": "docstring",
            "STC_P_TRIPLEDOUBLE": "docstring",
            "STC_P_FSTRING": "fstring",
            "STC_P_FCHARACTER": "fstring",
            "STC_P_FTRIPLE": "fstring",
            "STC_P_FTRIPLEDOUBLE": "fstring",
            "STC_P_WORD": "keyword",
            "STC_P_WORD2": "builtin",
            "STC_P_CLASSNAME": "class",
            "STC_P_DEFNAME": "function",
            "STC_P_DECORATOR": "decorator",
            "STC_P_OPERATOR": "operator",
            "STC_P_IDENTIFIER": "default",
            "STC_P_ATTRIBUTE": "default",
        },
        {
            "fold": "1",
            "fold.quotes.python": "1",
            "fold.compact": "0",
            "lexer.python.keywords2.no.sub.identifiers": "1",
            "lexer.python.decorator.attributes": "1",
            "lexer.python.strings.f.pep.701": "1",
            "lexer.python.unicode.identifiers": "1",
        },
    ),
    "json": LexerDef(
        "STC_LEX_JSON",
        ("true false null",),
        {
            "STC_JSON_DEFAULT": "default",
            "STC_JSON_NUMBER": "number",
            "STC_JSON_STRING": "string",
            "STC_JSON_STRINGEOL": "invalid",
            "STC_JSON_PROPERTYNAME": "identifier",
            "STC_JSON_ESCAPESEQUENCE": "keyword2",
            "STC_JSON_LINECOMMENT": "comment",
            "STC_JSON_BLOCKCOMMENT": "comment",
            "STC_JSON_OPERATOR": "operator",
            "STC_JSON_KEYWORD": "keyword",
            "STC_JSON_ERROR": "invalid",
        },
        {"fold": "1", "lexer.json.allow.comments": "1", "lexer.json.escape.sequence": "1"},
    ),
    "markdown": LexerDef(
        "STC_LEX_MARKDOWN",
        (),
        {
            "STC_MARKDOWN_DEFAULT": "default",
            "STC_MARKDOWN_LINE_BEGIN": "default",
            "STC_MARKDOWN_STRONG1": "strong",
            "STC_MARKDOWN_STRONG2": "strong",
            "STC_MARKDOWN_EM1": "emphasis",
            "STC_MARKDOWN_EM2": "emphasis",
            "STC_MARKDOWN_HEADER1": "heading",
            "STC_MARKDOWN_HEADER2": "heading",
            "STC_MARKDOWN_HEADER3": "heading",
            "STC_MARKDOWN_HEADER4": "heading",
            "STC_MARKDOWN_HEADER5": "heading",
            "STC_MARKDOWN_HEADER6": "heading",
            "STC_MARKDOWN_PRECHAR": "operator",
            "STC_MARKDOWN_ULIST_ITEM": "keyword",
            "STC_MARKDOWN_OLIST_ITEM": "keyword",
            "STC_MARKDOWN_BLOCKQUOTE": "comment",
            "STC_MARKDOWN_STRIKEOUT": "comment",
            "STC_MARKDOWN_HRULE": "operator",
            "STC_MARKDOWN_LINK": "link",
            "STC_MARKDOWN_CODE": "code",
            "STC_MARKDOWN_CODE2": "code",
            "STC_MARKDOWN_CODEBK": "code",
        },
    ),
    "yaml": LexerDef(
        "STC_LEX_YAML",
        ("true false yes no null",),
        {
            "STC_YAML_DEFAULT": "default",
            "STC_YAML_COMMENT": "comment",
            "STC_YAML_IDENTIFIER": "identifier",
            "STC_YAML_KEYWORD": "keyword",
            "STC_YAML_NUMBER": "number",
            "STC_YAML_REFERENCE": "keyword2",
            "STC_YAML_DOCUMENT": "heading",
            "STC_YAML_TEXT": "string",
            "STC_YAML_ERROR": "invalid",
            "STC_YAML_OPERATOR": "operator",
        },
        {"fold": "1"},
    ),
    "ini": LexerDef(
        "STC_LEX_PROPERTIES",
        (),
        {
            "STC_PROPS_DEFAULT": "default",
            "STC_PROPS_COMMENT": "comment",
            "STC_PROPS_SECTION": "heading",
            "STC_PROPS_ASSIGNMENT": "operator",
            "STC_PROPS_DEFVAL": "keyword2",
            "STC_PROPS_KEY": "identifier",
        },
        {"fold": "1"},
    ),
    "diff": LexerDef(
        "STC_LEX_DIFF",
        (),
        {
            "STC_DIFF_DEFAULT": "default",
            "STC_DIFF_COMMENT": "comment",
            "STC_DIFF_COMMAND": "keyword",
            "STC_DIFF_HEADER": "heading",
            "STC_DIFF_POSITION": "keyword2",
            "STC_DIFF_DELETED": "deleted",
            "STC_DIFF_ADDED": "inserted",
            "STC_DIFF_CHANGED": "changed",
        },
    ),
}

_C_STYLES = {
    "STC_C_DEFAULT": "default",
    "STC_C_COMMENT": "comment",
    "STC_C_COMMENTLINE": "comment",
    "STC_C_COMMENTDOC": "docstring",
    "STC_C_COMMENTLINEDOC": "docstring",
    "STC_C_COMMENTDOCKEYWORD": "keyword2",
    "STC_C_NUMBER": "number",
    "STC_C_WORD": "keyword",
    "STC_C_WORD2": "builtin",
    "STC_C_STRING": "string",
    "STC_C_CHARACTER": "string",
    "STC_C_STRINGRAW": "string",
    "STC_C_VERBATIM": "string",
    "STC_C_TRIPLEVERBATIM": "string",
    "STC_C_STRINGEOL": "invalid",
    "STC_C_PREPROCESSOR": "preprocessor",
    "STC_C_OPERATOR": "operator",
    "STC_C_IDENTIFIER": "default",
    "STC_C_REGEX": "regex",
    "STC_C_GLOBALCLASS": "class",
    "STC_C_ESCAPESEQUENCE": "keyword2",
    "STC_C_TASKMARKER": "keyword2",
}
LEXERS["cpp"] = LexerDef(
    "STC_LEX_CPP",
    (_CPP_KEYWORDS, "std size_t"),
    _C_STYLES,
    {"fold": "1", "fold.preprocessor": "1", "fold.comment": "1"},
)
LEXERS["javascript"] = LexerDef(
    "STC_LEX_CPP",
    (_JS_KEYWORDS, _JS_WORD2),
    _C_STYLES,
    {"fold": "1", "fold.comment": "1", "lexer.cpp.backquoted.strings": "1"},
)
LEXERS["css"] = LexerDef(
    "STC_LEX_CSS",
    (),
    {
        "STC_CSS_DEFAULT": "default",
        "STC_CSS_COMMENT": "comment",
        "STC_CSS_TAG": "tag",
        "STC_CSS_CLASS": "class",
        "STC_CSS_IDENTIFIER": "attribute",
        "STC_CSS_VALUE": "string",
        "STC_CSS_OPERATOR": "operator",
        "STC_CSS_DOUBLESTRING": "string",
        "STC_CSS_SINGLESTRING": "string",
    },
    {"fold": "1"},
)
_HTML_STYLES = {
    "STC_H_DEFAULT": "default",
    "STC_H_TAG": "tag",
    "STC_H_TAGUNKNOWN": "tag",
    "STC_H_ATTRIBUTE": "attribute",
    "STC_H_ATTRIBUTEUNKNOWN": "attribute",
    "STC_H_NUMBER": "number",
    "STC_H_DOUBLESTRING": "string",
    "STC_H_SINGLESTRING": "string",
    "STC_H_COMMENT": "comment",
    "STC_H_ENTITY": "keyword2",
    "STC_H_TAGEND": "tag",
    "STC_H_XMLSTART": "tag",
    "STC_H_XMLEND": "tag",
    "STC_H_CDATA": "string",
}
LEXERS["html"] = LexerDef("STC_LEX_HTML", (), _HTML_STYLES, {"fold": "1", "fold.html": "1"})
LEXERS["xml"] = LexerDef("STC_LEX_XML", (), _HTML_STYLES, {"fold": "1", "fold.html": "1"})
LEXERS["shell"] = LexerDef(
    "STC_LEX_BASH",
    (
        "if then else elif fi case esac for while until do done in function return local export "
        "readonly declare echo exit set unset shift source",
    ),
    {
        "STC_SH_DEFAULT": "default",
        "STC_SH_COMMENTLINE": "comment",
        "STC_SH_NUMBER": "number",
        "STC_SH_WORD": "keyword",
        "STC_SH_STRING": "string",
        "STC_SH_CHARACTER": "string",
        "STC_SH_OPERATOR": "operator",
        "STC_SH_SCALAR": "identifier",
        "STC_SH_PARAM": "identifier",
        "STC_SH_BACKTICKS": "string",
        "STC_SH_HERE_DELIM": "keyword2",
        "STC_SH_HERE_Q": "string",
        "STC_SH_ERROR": "invalid",
    },
    {"fold": "1"},
)
# Scintilla has no Dockerfile lexer. The bash lexer fits it well enough (``#`` comments,
# strings, ``$VAR`` / ``${VAR}``, here-documents, ``\`` continuations of RUN lines) with
# the instructions added to its keywords — matched case-sensitively, upper case being the
# convention.
_DOCKERFILE_INSTRUCTIONS = (
    "FROM RUN CMD LABEL MAINTAINER EXPOSE ENV ADD COPY ENTRYPOINT VOLUME USER WORKDIR ARG "
    "ONBUILD STOPSIGNAL HEALTHCHECK SHELL"
)
LEXERS["dockerfile"] = LexerDef(
    "STC_LEX_BASH",
    (f"{_DOCKERFILE_INSTRUCTIONS} {LEXERS['shell'].keywords[0]}",),
    LEXERS["shell"].styles,
    {"fold": "0"},
)
LEXERS["toml"] = LexerDef("STC_LEX_TOML", ("true false",), {}, {"fold": "1"})
LEXERS["makefile"] = LexerDef("STC_LEX_MAKEFILE", (), {})
LEXERS["batch"] = LexerDef("STC_LEX_BATCH", (), {})
LEXERS["powershell"] = LexerDef("STC_LEX_POWERSHELL", (), {}, {"fold": "1"})
LEXERS["sql"] = LexerDef("STC_LEX_SQL", (), {}, {"fold": "1"})


#: lexers of language packs (API 1.8.0): one per language, the first pack by rank wins; a
#: pack's lexer for one of the editor's languages replaces the built-in one while registered
PACK_LEXERS: OwnedRegistry[LexerDef] = OwnedRegistry("lexer")


def lexer_for(syntax: str) -> LexerDef | None:
    return PACK_LEXERS.get(syntax) or LEXERS.get(syntax)


def check_contribution(c: LexerContribution) -> tuple[LexerDef | None, list[str], list[str]]:
    """A pack's lexer checked against this wxPython's Scintilla: ``(definition, problems,
    warnings)``. An unknown ``STC_LEX_*`` is a problem (the pack is refused); an unknown
    style constant only a warning (builds differ: the style is skipped)."""
    problems: list[str] = []
    warnings: list[str] = []
    if resolve(c.lexer) is None:
        problems.append(
            f'lexers ({c.language}): "lexer": "{c.lexer}" is not a lexer of this editor\'s '
            "Scintilla"
        )
        return None, problems, warnings
    styles: dict[str, str] = {}
    for name, scope in c.styles.items():
        if resolve(name) is None:
            warnings.append(
                f'lexers ({c.language}): style "{name}" is not in this editor\'s Scintilla: skipped'
            )
        else:
            styles[name] = scope
    return LexerDef(c.lexer, tuple(c.keywords), styles, dict(c.properties)), problems, warnings


def resolve(name: str) -> int | None:
    v = getattr(stc, name, None)
    return v if isinstance(v, int) else None
