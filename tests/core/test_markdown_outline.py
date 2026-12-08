from untitled3000.core.markdown.outline import markdown_outline
from untitled3000.core.textpos import Pos


def test_headings_nest_by_level_with_utf8_columns() -> None:
    text = "# Tytuł\n\nintro\n\n## Zażółć\n\ntext\n\n### Deep\n\n## Second\n\n# Other\n"
    syms = markdown_outline(text)
    assert [s.name for s in syms] == ["Tytuł", "Other"]
    assert [c.name for c in syms[0].children] == ["Zażółć", "Second"]
    zz = syms[0].children[0]
    assert [c.name for c in zz.children] == ["Deep"]
    assert zz.selection_range.end == Pos(4, len("## Zażółć".encode()))
    assert zz.range.end.line == 9  # up to the line before "## Second"
    assert syms[0].range.end.line == 11


def test_code_blocks_are_not_headings() -> None:
    assert [s.name for s in markdown_outline("```\n# not a heading\n```\n# Real\n")] == ["Real"]


def test_headings_from_parsing_match_the_render() -> None:
    """W-32: the outline parses only; the headings are those of the full render."""
    from untitled3000.core.markdown.render import headings, render

    text = (
        "---\ntitle: T\n---\n# Top\n\nSetext\n======\n\n```python\n# not a heading\nx = 1\n```\n"
        "## Zażółć *bold*\n\n> ### quoted\n\n- item\n  #### in a list\n\n## Top\n"
    )
    assert headings(text) == render(text).headings
    assert [h.slug for h in headings(text)][-1] == "top-1"  # unique slugs as in the render


def test_line_numbers_ignore_unicode_separators() -> None:
    r"""Only \n, \r\n and \r break lines (as in the editor); \x0c and U+2028 do not."""
    text = "intro\x0c\u2028still line 0\n# Title\n\n## Sub\n"
    syms = markdown_outline(text)
    assert syms[0].selection_range.start.line == 1
    assert syms[0].children[0].selection_range.start.line == 3
