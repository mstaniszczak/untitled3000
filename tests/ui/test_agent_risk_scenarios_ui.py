"""Risk triage in a real window (``gui``): the Agent changes list grouped by risk, a click
opening the diff at the hunk, the two commands, the default grouping and the badge on a DIFF
tab. Built on the scenario of ``test_agent_scenarios_ui``: a fake Claude Code session writes
the files, the pages are driven through their DOM."""

from __future__ import annotations

from typing import Any

import pytest

from tests.ui.conftest import pump
from tests.ui.test_agent_scenarios_ui import ROWS, Scenario, sc  # noqa: F401  (the fixture)
from untitled3000.core.settings import parse_settings_object

pytestmark = pytest.mark.needs_webview

API_BEFORE = "def util():\n    return 1\n"
API_AFTER = "def util(strict):\n    return 1\n"
HEADS = (
    "Array.prototype.map.call(document.querySelectorAll('.risk-head'),"
    " function (e) { return e.textContent; })"
)
ITEMS = "document.querySelectorAll('.risk-item').length"


def change_two_files(sc: Scenario) -> None:  # noqa: F811
    c = sc.claude
    c.prompt("change things")
    c.edit(sc.proj / "util.py", API_AFTER)
    c.edit(sc.proj / "app.py", (sc.proj / "app.py").read_text() + "subprocess.run(['ls'])\n")
    sc.wait_listed({"app.py": "modified", "util.py": "modified"})
    c.stop()


def wait_risk(sc: Scenario) -> None:  # noqa: F811
    assert pump(lambda: sc.rv.risk.wire is not None and not sc.rv.risk.busy, 30), sc.rv.risk.note


def test_group_by_risk_lists_hunks_under_their_class(sc: Scenario) -> None:  # noqa: F811
    change_two_files(sc)
    dom = sc.show_list()
    sc.u3k.run_command("review.group_by_risk")
    wait_risk(sc)
    dom.until(ITEMS, lambda n: n == 2)
    heads = dom.probe(HEADS)
    assert heads[0].startswith("Public API") and heads[1].startswith("Sensitive code"), heads
    first = dom.probe("document.querySelector('.risk-item').textContent")
    assert "util.py" in first and "changes the signature of public function `util`" in first
    assert dom.probe("document.querySelectorAll('table.files').length") == 0  # no file table


def test_clicking_a_hunk_opens_its_diff(sc: Scenario) -> None:  # noqa: F811
    from untitled3000.ui import diffview

    change_two_files(sc)
    dom = sc.show_list()
    sc.u3k.run_command("review.group_by_risk")
    wait_risk(sc)
    dom.until(ITEMS, lambda n: n == 2)
    dom.click(".risk-item", 0)  # the public API hunk: util.py

    def opened() -> bool:
        sources: list[Any] = [t.controller.source for t in diffview.tabs(sc.u3k)]
        return any(getattr(s, "kind", "") == "agent" and s.file.name == "util.py" for s in sources)

    assert pump(opened, 20), "no diff tab of util.py"


def test_group_by_file_brings_the_table_back(sc: Scenario) -> None:  # noqa: F811
    change_two_files(sc)
    dom = sc.show_list()
    sc.u3k.run_command("review.group_by_risk")
    wait_risk(sc)
    dom.until(ITEMS, lambda n: n == 2)
    sc.u3k.run_command("review.group_by_file")
    dom.until("document.querySelectorAll('table.files tr').length", lambda n: n == 2)
    assert dom.probe(ITEMS) == 0


def test_the_switch_buttons_of_the_page_work(sc: Scenario) -> None:  # noqa: F811
    change_two_files(sc)
    dom = sc.show_list()
    dom.until(ROWS, lambda rows: len(rows) == 2)  # the page has its state: a click reaches it
    dom.click("#group button[data-group=risk]")
    wait_risk(sc)
    dom.until(ITEMS, lambda n: n == 2)
    assert sc.rv.risk.mode() == "risk"
    dom.click("#group button[data-group=file]")
    dom.until("document.querySelectorAll('table.files tr').length", lambda n: n == 2)


def test_default_grouping_setting_starts_the_list_by_risk(sc: Scenario) -> None:  # noqa: F811
    sc.u3k.app.settings.set_layer(
        "project", parse_settings_object({"review": {"default_grouping": "risk"}})
    )
    change_two_files(sc)
    sc.show_list()
    wait_risk(sc)
    assert sc.rv.risk.mode() == "risk"


def test_a_diff_tab_shows_the_risk_badge_with_its_reason(sc: Scenario) -> None:  # noqa: F811
    change_two_files(sc)
    sc.show_list()
    diff = sc.open_diff("util.py")
    badge = "document.querySelector('.rv-b.k-risk-api')"
    diff.dom.until(f"!!{badge}", lambda v: v is True)
    assert "changes the signature of public function `util`" in diff.dom.probe(f"{badge}.title")
    assert diff.dom.probe(f"{badge}.textContent") == "risk: api change"
    # a risk badge never folds the hunk
    assert diff.dom.probe("document.querySelectorAll('.rv-folded').length") == 0


def test_by_risk_of_a_turn_lists_the_turn_and_a_click_opens_the_turn_diff(
    sc: Scenario,  # noqa: F811
) -> None:
    """While a turn is chosen "by risk" classifies what that turn changed (its end is the
    recorded one, not the disk), and a click opens the diff of the turn's range."""
    from untitled3000.ui import diffview

    c = sc.claude
    c.prompt("first task")
    c.edit(sc.proj / "util.py", API_AFTER)
    c.stop()
    c.prompt("second task")
    c.edit(sc.proj / "app.py", (sc.proj / "app.py").read_text() + "subprocess.run(['ls'])\n")
    c.stop()
    assert pump(lambda: len(sc.rv.model.turns) == 2, 20), sc.rv.model.turns
    sc.u3k.run_command("review.show_last_turn")
    dom = sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    # the user edits the file after the turn: the turn's own change is still what is listed
    (sc.proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    sc.u3k.run_command("review.group_by_risk")
    wait_risk(sc)
    dom.until(ITEMS, lambda n: n == 1)
    heads = dom.probe(HEADS)
    assert heads[0].startswith("Sensitive code"), heads
    dom.click(".risk-item", 0)

    def opened() -> bool:
        sources: list[Any] = [t.controller.source for t in diffview.tabs(sc.u3k)]
        return any(
            getattr(s, "kind", "") == "agent"
            and s.file.name == "app.py"
            and getattr(s, "until", None) is not None
            for s in sources
        )

    assert pump(opened, 20), "no diff tab of the turn's range for app.py"
