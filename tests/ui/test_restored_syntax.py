"""A restored tab's syntax (API 1.8.0): detected again unless the user picked it."""

from __future__ import annotations

from pathlib import Path

from untitled3000.core.session import ViewState
from untitled3000.core.syntax import REGISTRY, SyntaxDef
from untitled3000.ui.workspace import restored_syntax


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
