"""Diagnostics on the changed lines in a real window (``gui``; written for CI, not run
locally): a fake Claude Code session changes a file while a store (the kind the settings
problems use) holds diagnostics; the Agent changes diff tab marks those on the added lines
and counts only the *new* ones, then follows the store and the setting live."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.ui.test_agent_scenarios_ui import Scenario, sc  # noqa: F401  (the fixture)
from untitled3000.core.diagnostics import Diagnostic, DiagnosticStore, Severity
from untitled3000.core.settings import parse_settings_object
from untitled3000.core.textpos import Pos, Span
from untitled3000.services.lsp.uris import path_to_uri

pytestmark = [pytest.mark.gui, pytest.mark.needs_webview]

# util.py: `def util():` / `return 1`  ->  an added line 2 and `return 2` as line 3
CHANGED = "def util():\n    y = 1\n    return 2\n"
BADGE = "document.querySelector('.rv-b.k-diagnostics')"
BADGES = "document.querySelectorAll('.rv-b.k-diagnostics').length"
SIGNS = "document.querySelectorAll('.lm-sign.k-diag-error').length"


def error(line: int, message: str) -> Diagnostic:
    return Diagnostic(
        Span(Pos(line - 1, 0), Pos(line - 1, 4)), message, Severity.ERROR, source="demo", code="D1"
    )


def publish(store: DiagnosticStore, path: Path, *diags: Diagnostic) -> None:
    store.set(path_to_uri(path), "demo", diags)


def test_new_errors_on_added_lines_are_counted_and_the_store_is_followed(
    sc: Scenario,  # noqa: F811
) -> None:
    util = sc.proj / "util.py"
    store = DiagnosticStore()
    sc.u3k.lsp.watch_store(store)  # what the settings problems / plugins use
    publish(store, util, error(2, "returns a constant"))  # on `return 1`: there before
    c = sc.claude
    c.prompt("rework util")  # the checkpoint records the store
    c.edit(util, CHANGED)
    sc.wait_listed({"util.py": "modified"})
    # the old finding moved to line 3, a second one is new, one sits on an unchanged line
    publish(store, util, error(1, "naming"), error(2, "unused y"), error(3, "returns a constant"))
    diff = sc.open_diff("util.py")
    diff.dom.until(f"!!{BADGE}", lambda v: v is True)
    assert diff.dom.probe(f"{BADGE}.textContent") == "1 new error"
    assert diff.dom.probe(SIGNS) == 2  # the old one stays marked
    # a store change reaches the open tab (debounced)
    publish(store, util, error(2, "unused y"), error(3, "another"))
    diff.dom.until(f"{BADGE}.textContent", lambda t: t == "2 new errors")
    # nothing left: no marks (a "not checked" label may take the badge's place)
    publish(store, util)
    diff.dom.until(SIGNS, lambda n: n == 0)
    publish(store, util, error(2, "unused y"))
    diff.dom.until(SIGNS, lambda n: n == 1)
    # the setting switches it off live
    sc.u3k.app.settings.set_layer(
        "project", parse_settings_object({"review": {"diagnostics": False}})
    )
    diff.dom.until(SIGNS, lambda n: n == 0)


def test_a_file_that_was_not_checked_then_makes_no_claim(sc: Scenario) -> None:  # noqa: F811
    util = sc.proj / "util.py"
    store = DiagnosticStore()
    sc.u3k.lsp.watch_store(store)
    c = sc.claude
    c.prompt("rework util")  # the store holds nothing: nobody had checked the file then
    c.edit(util, CHANGED)
    sc.wait_listed({"util.py": "modified"})
    publish(store, util, error(2, "unused y"))
    diff = sc.open_diff("util.py")
    diff.dom.until(f"!!{BADGE}", lambda v: v is True)
    # no claim about new or old: a plain count
    assert diff.dom.probe(f"{BADGE}.textContent") == "1 error"
