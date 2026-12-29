"""The Agent changes list in the tab of a Claude Code terminal, in a real window (``gui``):
the Terminal pane's *Console* | *Agent changes* tabs exist for Claude Code terminals only,
``agent.show_changes`` goes there (the pane of its own stays hidden), the tab's label counts
the listed files, and *Console* gets a dot while the covered console wants the user."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.ui.conftest import pump, wait_project
from tests.ui.test_terminal import FakePty, _settings
from untitled3000.core.agent_review import TAB_VIEW
from untitled3000.core.terminal_views import CONSOLE

pytestmark = pytest.mark.needs_webview


@pytest.fixture
def claude(u3k: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A project with a file and a running (fake) Claude Code terminal."""
    proj = tmp_path / "proj"  # not tmp_path: the test profile (U3K_HOME) lives there
    proj.mkdir()
    (proj / "a.txt").write_text("one\n", encoding="utf-8")
    _settings(u3k)
    u3k.SetSize((1400, 900))
    u3k.open_folder(proj)
    wait_project(u3k)
    term = u3k.ext.get("terminal")
    rv = u3k.ext.get("agent_changes")
    assert pump(lambda: rv.tab is not None, 5)  # embedded one dispatcher turn after startup
    monkeypatch.setattr(term, "spawner", lambda: lambda *a, **kw: FakePty())
    t = term.start_claude()
    assert pump(lambda: t.state == "running", timeout=10)
    yield u3k, term, rv, t, proj
    term.kill(t)


def labels(term: Any) -> list[str]:
    return [label for _key, label in term.pane.view_tabs.labels]


def test_a_claude_terminal_has_console_and_agent_changes_tabs(claude: Any) -> None:
    _u3k, term, rv, t, _proj = claude
    tabs = term.pane.view_tabs
    assert tabs.IsShown() and labels(term) == ["Console", "Agent changes"]
    assert tabs.selected == CONSOLE and term.pane.shown_view == CONSOLE
    assert term.view.IsShown() and not rv.tab.IsShown()
    assert not rv.tab.page.built  # the list costs nothing until it is looked at
    shell = term.new_terminal("py", focus=False)
    assert pump(lambda: shell.state == "running", timeout=10)
    term.select(shell.id, focus=False)
    assert not tabs.IsShown() and term.view.IsShown()  # a shell: no bottom tabs
    term.select(t.id, focus=False)
    assert tabs.IsShown()
    term.kill(shell)


def test_show_changes_opens_the_tab_of_the_claude_terminal(claude: Any) -> None:
    u3k, term, rv, t, _proj = claude
    u3k.panes.show("terminal", False)
    u3k.run_command("agent.show_changes")
    assert u3k.panes.is_shown("terminal") and not u3k.panes.is_shown("agent_changes")
    assert term.current() is t and term.pane.shown_view == TAB_VIEW
    assert rv.tab.IsShown() and not term.view.IsShown() and rv.is_shown()
    assert term.pane.view_tabs.selected == TAB_VIEW
    assert pump(lambda: rv.tab.page.built, 15)
    assert not rv.pane.page.built  # the pane of its own was never needed
    assert t.state == "running"  # the console is only hidden
    term.strip_action("view", CONSOLE)  # a click on "Console"
    assert term.view.IsShown() and not rv.tab.IsShown() and not rv.is_shown()


def test_the_tab_counts_the_listed_files(claude: Any) -> None:
    u3k, term, rv, _t, proj = claude
    u3k.run_command("agent.show_changes")
    u3k.run_command("agent.new_checkpoint")
    assert pump(lambda: rv.model.checkpoint is not None, 15)
    (proj / "a.txt").write_text("two\n", encoding="utf-8")
    u3k.app.agent_changes.note_changed(proj, proj / "a.txt")
    rv.refresh_now()
    assert pump(lambda: [r.rel for r in rv.model.rows] == ["a.txt"], 15)
    assert labels(term) == ["Console", "Agent changes (1)"]
    assert rv.tab.state is not None and u3k.context_keys()["agent_has_changes"] is True
    # looking at the console: the number keeps following the list
    term.strip_action("view", CONSOLE)
    assert labels(term) == ["Console", "Agent changes (1)"]


def test_console_gets_a_dot_while_the_covered_console_wants_the_user(claude: Any) -> None:
    u3k, term, rv, t, _proj = claude
    rv.attention(t.id, "done")  # the console is in view: nothing to say
    assert labels(term)[0] == "Console"
    u3k.run_command("agent.show_changes")
    rv.attention(t.id, "done")
    assert labels(term)[0] == "Console ●"
    rv.attention(t.id, "")  # Claude Code works again
    assert labels(term)[0] == "Console"
    rv.attention(t.id, "waiting")
    assert labels(term)[0] == "Console ●"
    term.strip_action("view", CONSOLE)  # the user looks: the dot goes
    assert labels(term)[0] == "Console"
    term.strip_action("view", TAB_VIEW)
    assert labels(term)[0] == "Console"


def test_without_a_claude_terminal_the_pane_of_its_own_is_used(u3k: Any, tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    _settings(u3k)
    u3k.open_folder(proj)
    wait_project(u3k)
    rv = u3k.ext.get("agent_changes")
    assert pump(lambda: rv.tab is not None, 5)
    u3k.run_command("agent.show_changes")
    assert u3k.panes.is_shown("agent_changes") and not u3k.panes.is_shown("terminal")
    assert rv.is_shown() and not rv.tab.shown()


def test_the_pane_of_its_own_hides_while_the_tab_is_on_screen(claude: Any) -> None:
    """A saved layout (or a pane opened before Claude Code started) showed the list twice."""
    u3k, term, rv, t, _proj = claude
    assert u3k.panes.is_shown("terminal") and term.current() is t
    u3k.panes.show("agent_changes", True)
    u3k.after_layout_change()
    assert pump(lambda: not u3k.panes.is_shown("agent_changes"), 5)
    assert u3k.panes.is_shown("terminal") and term.pane.view_tabs.IsShown()
    # with the Terminal pane hidden the pane of its own may be looked at
    u3k.panes.show("terminal", False)
    u3k.panes.show("agent_changes", True)
    u3k.after_layout_change()
    assert not pump(lambda: not u3k.panes.is_shown("agent_changes"), 1)
    assert rv.is_shown()


def test_switch_view_command_does_what_a_tab_click_does(claude: Any) -> None:
    u3k, term, rv, t, _proj = claude
    assert u3k.run_command("terminal.switch_view", {"view": TAB_VIEW})
    assert term.pane.shown_view == TAB_VIEW and rv.tab.IsShown() and not term.view.IsShown()
    assert term.pane.view_tabs.selected == TAB_VIEW
    assert u3k.run_command("terminal.switch_view", {"view": CONSOLE})
    assert term.pane.shown_view == CONSOLE and term.view.IsShown() and not rv.tab.IsShown()
    # an unknown view changes nothing; a shell tab has no views, so the command is off
    assert u3k.run_command("terminal.switch_view", {"view": "nope"})
    assert term.pane.shown_view == CONSOLE
    shell = term.new_terminal("py", focus=False)
    assert pump(lambda: shell.state == "running", timeout=10)
    term.select(shell.id, focus=False)
    assert not u3k.run_command("terminal.switch_view", {"view": TAB_VIEW})
    term.select(t.id, focus=False)
    term.kill(shell)


def test_switch_view_without_a_view_asks_which(claude: Any, monkeypatch: Any) -> None:
    u3k, term, _rv, _t, _proj = claude
    shown: list[Any] = []

    class Panel:
        def show(self, items: Any, on_pick: Any, **kw: Any) -> None:
            shown.append(([(i.text, i.payload) for i in items], on_pick, items))

    monkeypatch.setattr(u3k, "quick_panel", lambda: Panel())
    assert u3k.run_command("terminal.switch_view")
    options, on_pick, items = shown[0]
    assert [k for _t, k in options] == [CONSOLE, TAB_VIEW]
    on_pick(items[1])
    assert term.pane.shown_view == TAB_VIEW
