"""A restored tab's syntax (API 1.8.0): detected again unless the user picked it."""

from __future__ import annotations

from pathlib import Path

from untitled3000.core.session import ViewState
from untitled3000.core.syntax import REGISTRY, SyntaxDef
from untitled3000.ui.workspace import restored_buffer, restored_syntax


def test_detected_again_unless_picked() -> None:
    toy = Path("x.toy")
    assert restored_syntax(ViewState(path=toy, syntax="toy"), None) == "plain"  # pack gone
    h = REGISTRY.register(SyntaxDef("toy", "Toy", ("toy",)), "pack_toy")
    try:
        assert restored_syntax(ViewState(path=toy, syntax="plain"), None) == "toy"  # pack new
        picked = ViewState(path=toy, syntax="css", syntax_chosen=True)
        assert restored_syntax(picked, None) == "css"
        gone = ViewState(path=toy, syntax="nope", syntax_chosen=True)
        assert restored_syntax(gone, None) == "toy"  # the picked language no longer exists
    finally:
        h.dispose()
    assert restored_syntax(ViewState(path=toy, syntax="css"), {"*.toy": "css"}) == "css"


def test_an_untitled_tab_keeps_its_syntax() -> None:
    assert restored_syntax(ViewState(path=None, syntax="diff"), None) == "diff"


def test_a_shebang_file_is_detected_from_its_restored_text() -> None:
    php = SyntaxDef("php", "PHP", ("php",), shebangs=("php",))
    h = REGISTRY.register(php, "php_pack")
    try:
        state = ViewState(path=Path("bin/console"), syntax="plain")
        assert restored_syntax(state, None) == "plain"  # no text: the name alone
        text = "#!/usr/bin/env php\r\n<?php\n"
        assert restored_syntax(state, None, text) == "php"
    finally:
        h.dispose()


def test_first_line_of() -> None:
    from untitled3000.core.syntax import FIRST_LINE_CHARS, first_line_of

    assert first_line_of("#!/usr/bin/env php\r\nx") == "#!/usr/bin/env php"
    assert first_line_of(b"\xef\xbb\xbf#!/bin/sh\nx".decode("utf-8")) == "#!/bin/sh"
    assert first_line_of(b"#!/usr/bin/php\nx") == "#!/usr/bin/php"
    assert first_line_of(None) == "" and first_line_of("") == ""
    assert len(first_line_of("a" * 100_000)) == FIRST_LINE_CHARS


def test_a_chosen_syntax_that_is_gone_is_not_kept_as_chosen() -> None:
    from untitled3000.core.textfile import TextFormat

    toy = Path("x.toy")
    gone = ViewState(path=toy, syntax="nope", syntax_chosen=True)
    buffer = restored_buffer(gone, TextFormat())
    assert buffer.syntax == "plain" and not buffer.syntax_chosen  # detected, so re-detected later
    picked = ViewState(path=toy, syntax="css", syntax_chosen=True)
    assert restored_buffer(picked, TextFormat()).syntax_chosen
