"""Coverage marks in a real window (``gui``; written for CI, not run locally): a fake Claude
Code session changes a Python file, the project has a ``coverage.json`` that lists some of the
new lines as not run, and the Agent changes diff tab shows a strip on those lines and
``2 of 4 changed lines not covered`` on the hunk. Saving the file after the tests started makes
the data stale; a report that is replaced updates the open tab; the setting
``review.coverage_file`` points elsewhere."""

from __future__ import annotations

import json
import time

import pytest

from tests.ui.conftest import pump
from tests.ui.test_agent_scenarios_ui import Scenario, sc  # noqa: F401  (the fixture)
from untitled3000.core.settings import parse_settings_object

pytestmark = [pytest.mark.gui, pytest.mark.needs_webview]

# all four lines are new (the old file had two other lines); the report lists 1 and 4 as run,
# 2 and 3 as not run: 2 of 4
CHANGED = "def util(a):\n    x = a + 1\n    y = x * 2\n    return y\n"
BARS = "document.querySelectorAll('.lm-bar.k-uncovered').length"
STALE_BARS = "document.querySelectorAll('.lm-bar.k-uncovered-stale').length"
BADGE = "document.querySelector('.rv-b.k-coverage')"
COUNT = "document.querySelectorAll('.rv-b.k-coverage').length"


def report(sc: Scenario, where: str = "") -> None:  # noqa: F811
    """A report listing util.py's new lines 2 and 3 as not run, in the project folder or in
    ``where`` (relative)."""
    doc = {
        "meta": {"timestamp": "2026-01-01T00:00:00+00:00"},
        "files": {"util.py": {"executed_lines": [1, 4], "missing_lines": [2, 3]}},
    }
    target = sc.proj / where / "coverage.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(doc), encoding="utf-8")


def test_uncovered_changed_lines_are_marked_and_counted(sc: Scenario) -> None:  # noqa: F811
    c = sc.claude
    c.prompt("rewrite util")
    c.edit(sc.proj / "util.py", CHANGED)
    sc.wait_listed({"util.py": "modified"})
    # the editor's own run: the tests started after the file was written, so not stale
    here = ".untitled/local/coverage"
    report(sc, here)
    info = {"started": time.time() + 3600}
    (sc.proj / here / "run.json").write_text(json.dumps(info), encoding="utf-8")
    diff = sc.open_diff("util.py")
    diff.dom.until(f"!!{BADGE}", lambda v: v is True)
    assert diff.dom.probe(f"{BADGE}.textContent") == "2 of 4 changed lines not covered"
    # lines 2 and 3: a strip on each of the two rows
    diff.dom.until(BARS, lambda n: n == 2)
    assert diff.dom.probe(STALE_BARS) == 0
    # a hunk is never folded by it
    assert diff.dom.probe("document.querySelectorAll('.rv-folded').length") == 0


def test_data_older_than_the_file_is_dashed_and_says_so(sc: Scenario) -> None:  # noqa: F811
    c = sc.claude
    c.prompt("rewrite util")
    c.edit(sc.proj / "util.py", CHANGED)
    sc.wait_listed({"util.py": "modified"})
    report(sc)
    # the report's own time stamp (2026-01-01) is before the file's modification time (now)
    diff = sc.open_diff("util.py")
    diff.dom.until(f"!!{BADGE}", lambda v: v is True)
    assert "data older than file" in diff.dom.probe(f"{BADGE}.textContent")
    diff.dom.until(STALE_BARS, lambda n: n == 2)
    assert diff.dom.probe(BARS) == 0


def test_a_new_report_updates_the_open_tab_and_the_setting_names_another(sc: Scenario) -> None:  # noqa: F811
    c = sc.claude
    c.prompt("rewrite util")
    c.edit(sc.proj / "util.py", CHANGED)
    sc.wait_listed({"util.py": "modified"})
    diff = sc.open_diff("util.py")
    assert pump(lambda: diff.changed_texts() != [], 15)
    diff.dom.until("document.querySelectorAll('.rv-b').length", lambda n: n >= 1)  # risk's
    assert diff.dom.probe(COUNT) == 0  # no report yet: nothing
    report(sc)  # the project folder is watched: the open tab asks again
    diff.dom.until(COUNT, lambda n: n == 1)
    # the setting names a report that says everything ran: the badge goes
    doc = {"files": {"util.py": {"executed_lines": [1, 2, 3, 4], "missing_lines": []}}}
    (sc.proj / "reports").mkdir()
    (sc.proj / "reports" / "all.json").write_text(json.dumps(doc), encoding="utf-8")
    sc.u3k.app.settings.set_layer(
        "user", parse_settings_object({"review": {"coverage_file": "reports/all.json"}})
    )
    diff.dom.until(COUNT, lambda n: n == 0)
    sc.u3k.app.settings.set_layer("user", parse_settings_object({}))
    diff.dom.until(COUNT, lambda n: n == 1)
