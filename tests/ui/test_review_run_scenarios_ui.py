"""The review assist of 0.9.1 as a user meets it (``gui``; written for CI, not run locally): a
fake Claude Code session makes a function much more complex, its diff tab is open, and *Review:
Run Tests with Coverage* (a fake Python) brings the coverage marks into that tab. The complexity,
coverage and diagnostics badges share one hunk, the strip and the letter one line."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.fake_coverage import FakeTarget
from tests.ui.conftest import pump
from tests.ui.test_agent_scenarios_ui import Scenario, sc  # noqa: F401  (the fixture)
from tests.ui.test_review_complexity_scenarios_ui import BRANCHY
from tests.ui.test_review_diagnostics_scenarios_ui import error, publish
from untitled3000.core.diagnostics import DiagnosticStore
from untitled3000.services.review import coverage_run as service

pytestmark = [pytest.mark.gui, pytest.mark.needs_webview]

LINES = BRANCHY.count("\n")
MISSING = [4, 5]  # `if a == 1:` and its `return 1`: no test ran them
BARS = "document.querySelectorAll('.lm-bar.k-uncovered').length"
SIGNS = "document.querySelectorAll('.lm-sign.k-diag-error').length"


def badge(kind: str) -> str:
    b = f"document.querySelector('.rv-b.k-{kind}')"
    return f"{b} ? {b}.textContent : ''"


def test_the_tests_run_and_the_open_diff_shows_everything_on_the_hunk(
    sc: Scenario,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    util = sc.proj / "util.py"
    store = DiagnosticStore()
    sc.u3k.lsp.watch_store(store)
    publish(store, util, error(2, "returns a constant"))  # checked at the checkpoint
    c = sc.claude
    c.prompt("make util smarter")
    c.edit(util, BRANCHY)
    sc.wait_listed({"util.py": "modified"})
    publish(store, util, error(4, "never true"))
    diff = sc.open_diff("util.py")
    diff.dom.until(badge("complexity"), lambda v: v == "util: 1 → 6")
    diff.dom.until(badge("diagnostics"), lambda v: v == "1 new error")
    assert diff.dom.probe(badge("coverage")) == ""  # nothing ran yet

    target = FakeTarget(tmp_path / "fake")
    target.tmp.mkdir()
    ran = [n for n in range(1, LINES + 1) if n not in MISSING]
    files = {"util.py": {"executed_lines": ran, "missing_lines": MISSING}}
    target.mode["FAKE_FILES"] = json.dumps(files)
    monkeypatch.setattr(service, "resolve_target", lambda _root: target)
    assert sc.u3k.run_command("review.run_coverage")
    ctl = sc.u3k.ext.get("coverage_run")
    assert pump(lambda: not ctl.running(), 30)

    # the run tells the open tab; nobody refreshes it
    diff.dom.until(badge("coverage"), lambda v: v.startswith("2 of "))
    assert diff.dom.probe(badge("coverage")).endswith("changed lines not covered")
    diff.dom.until(BARS, lambda n: n == len(MISSING))
    assert diff.dom.probe(SIGNS) == 1  # line 4 has the strip and the letter
    assert diff.dom.probe(badge("complexity")) == "util: 1 → 6"
    assert diff.dom.probe(badge("diagnostics")) == "1 new error"
    # what the run wrote is not a change of the agent
    sc.wait_listed({"util.py": "modified"})
