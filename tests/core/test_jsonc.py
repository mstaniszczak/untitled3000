from __future__ import annotations

import pytest

from untitled3000.core import jsonc


def test_comments_and_trailing_commas() -> None:
    text = """
    // line comment
    {
      "a": 1, // trailing comment
      /* block
         comment */
      "b": [1, 2, 3,],
      "c": {"x": "// not a comment", "y": "/* nor this */",},
    }
    """
    assert jsonc.loads(text) == {
        "a": 1,
        "b": [1, 2, 3],
        "c": {"x": "// not a comment", "y": "/* nor this */"},
    }


def test_escaped_quotes_in_strings() -> None:
    assert jsonc.loads(r'{"a": "he said \"hi\" // x", }') == {"a": 'he said "hi" // x'}


def test_trailing_comma_before_comment_and_bracket() -> None:
    assert jsonc.loads("[1, 2, // c\n]") == [1, 2]


def test_comma_inside_string_not_trailing() -> None:
    assert jsonc.loads('{"a": ",}"}') == {"a": ",}"}


def test_empty_and_comment_only_is_none() -> None:
    assert jsonc.loads("") is None
    assert jsonc.loads("// nothing\n") is None


def test_bom_is_ignored() -> None:
    assert jsonc.loads(chr(0xFEFF) + '{"a": 1}') == {"a": 1}


def test_error_position_matches_original_text() -> None:
    text = '{\n  // comment\n  "a": 1\n  "b": 2\n}'
    with pytest.raises(jsonc.JsoncError) as ei:
        jsonc.loads(text, source="x.jsonc")
    assert ei.value.line == 4
    assert "x.jsonc:4:" in str(ei.value)


def test_unterminated_block_comment() -> None:
    with pytest.raises(jsonc.JsoncError) as ei:
        jsonc.loads('{\n "a": 1 /* oops\n}')
    assert ei.value.line == 2


def test_strip_keeps_length_and_newlines() -> None:
    text = '{/* a\nb */ "k": [1,],}'
    out = jsonc.strip_jsonc(text)
    assert len(out) == len(text)
    assert out.count("\n") == text.count("\n")


def test_one_grammar_for_loads_and_span_parser() -> None:
    from untitled3000.core import jsonc_edit
    from untitled3000.core.importers.resources import loads as sublime_loads

    tab = '{"a": "x\ty"}'  # raw tab inside a string: accepted by every reader
    assert jsonc.loads(tab) == {"a": "x\ty"} == sublime_loads(tab)
    assert jsonc_edit.parse(tab) is not None
    for bad in ('{"a": NaN}', "[Infinity]", "[-Infinity]"):
        with pytest.raises(jsonc.JsoncError):
            jsonc.loads(bad)
        with pytest.raises(jsonc.JsoncError):
            sublime_loads(bad)
        with pytest.raises(jsonc.JsoncError):
            jsonc_edit.parse(bad)
    assert jsonc.loads('{"a": "NaN"}') == {"a": "NaN"}
    assert jsonc.loads("\ufeff[1]") == [1]


def test_project_exclude_one_reading() -> None:
    from untitled3000.core.project import ProjectConfig
    from untitled3000.core.settings import ProjectLayer

    for raw, want in (({"exclude": "x"}, ["x"]), ({"exclude": ["a", 1]}, ["a"]), ({}, [])):
        assert ProjectConfig(raw).exclude == want
        assert ProjectLayer(None, None, [], raw).excludes == want  # type: ignore[arg-type]


def test_integer_beyond_the_digit_limit_is_a_jsonc_error() -> None:
    with pytest.raises(jsonc.JsoncError):
        jsonc.loads('{"a": ' + "9" * 5000 + "}")
