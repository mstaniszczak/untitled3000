"""Agent changes end to end in a real window (``gui``), the way a user meets it.

A project has a Claude Code terminal (a fake PTY) whose ``claude`` is a
:class:`~tests.ui.agent_scenario.ClaudeSession`: it sends the HTTP hooks it was started
with and writes files. The list in the terminal's *Agent changes* tab and the diff tabs are
driven through their pages — real clicks in the DOM — and the editor through its commands.
Every scenario ends with what the user would look at: the file on disk, the tab's text, the
list, the status bar. Questions are answered by ``answers`` (never shown); the recycle bin
is a fake.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.ui.agent_scenario import ClaudeSession, Dom
from tests.ui.conftest import Answers, pump, wait_project
from tests.ui.diffview.test_diff_page import MOUSE
from tests.ui.test_terminal import ECHO, IDLE, PY, FakePty
from untitled3000.core.paths import path_key
from untitled3000.core.settings import parse_settings_object
from untitled3000.services.terminal.prompt import PASTE_END, PASTE_START

pytestmark = pytest.mark.needs_webview

OLD = "".join(f"line {i}\n" for i in range(1, 31))
ONE = OLD.replace("line 3\n", "THREE\n")  # one hunk
TWO = ONE.replace("line 25\n", "TWENTYFIVE\n")  # two hunks
UTIL = "def util():\n    return 1\n"
UTIL2 = "def util():\n    return 2\n"

ROWS = (
    "Array.prototype.map.call(document.querySelectorAll('table.files tr'), function (tr) {"
    " var c = tr.children; return {rel: c[0].textContent, kind: c[1].textContent,"
    " counts: c[2].textContent,"
    " state: c[3].firstChild ? c[3].firstChild.textContent : '',"
    " save: !!c[3].querySelector('button.row-save'),"
    " failed: c[3].classList.contains('failed'), sel: tr.classList.contains('sel')}; })"
)


def _settings(frame: Any) -> None:
    """A Claude Code profile that is Python (never started: the PTY is a fake), the agent
    changes hooks on."""
    data: dict[str, Any] = {
        "terminal": {
            "default_profile": "py",
            "start_on_show": False,
            "close_on_exit": "never",
            "profiles": {
                "py": {"name": "Py", "command": [PY], "args": ["-c", ECHO]},
                "fakeclaude": {
                    "name": "Fake Claude",
                    "kind": "claude",
                    "command": [PY],
                    "args": ["-c", ECHO],
                },
                "claude": {"enabled": False},
                "compose": {"enabled": False},
                "wsl": {"enabled": False},
                "powershell": {"enabled": False},
                "shell": {"enabled": False},
            },
        }
    }
    frame.app.settings.set_layer("user", parse_settings_object(data))


class Diff:
    """The agent diff tab of one file: its page's buttons, its rows."""

    def __init__(self, sc: Scenario, tab: Any, rel: str) -> None:
        self.sc = sc
        self.tab = tab
        self.ctl = tab.controller
        assert pump(lambda: self.ctl.doc is not None and self.ctl.inits > 0, 20), rel
        self.dom = Dom(tab.page, f"the diff of {rel}")

    def buttons(self, action: str) -> int:
        return int(self.dom.probe(f"document.querySelectorAll('[data-a={action}]').length"))

    def wait_buttons(self, action: str, n: int) -> None:
        self.dom.until(f"document.querySelectorAll('[data-a={action}]').length", lambda v: v == n)

    def press(self, action: str, index: int = 0) -> None:
        self.dom.click(f"[data-a={action}]", index)

    def toast(self) -> str:
        return str(self.dom.probe("document.getElementById('toast').textContent"))

    def select_rows(self, first: str, last: str) -> None:
        """Select the rows from the one with text ``first`` to the one with ``last`` in the
        gutter (click, shift+click)."""
        doc = self.ctl.doc
        a = next(i for i, r in enumerate(doc.rows) if r.text == first)
        b = next(i for i, r in enumerate(doc.rows) if r.text == last)
        self.dom.js(
            MOUSE + f"var a = document.querySelector('.ln[data-l=\"{a}\"] .gn');"
            " __mouse(a, 'mousedown'); __mouse(a, 'mouseup');"
            f" var b = document.querySelector('.ln[data-l=\"{b}\"] .gn');"
            " __mouse(b, 'mousedown', {shiftKey: true}); __mouse(b, 'mouseup');"
        )
        self.dom.until("!document.getElementById('selbar').hidden", lambda v: v is True)

    def changed_texts(self) -> list[str]:
        """The text of the added / removed rows the controller shows."""
        doc = self.ctl.doc
        return [r.text for r in doc.rows if r.kind in "+-"] if doc is not None else []


class Scenario:
    def __init__(
        self,
        u3k: Any,
        proj: Path,
        term: Any,
        terminal: Any,
        pty: FakePty,
        claude: ClaudeSession,
        answers: Answers,
        trash: list[str],
        messages: list[str],
    ) -> None:
        self.u3k = u3k
        self.proj = proj
        self.term = term
        self.t = terminal
        self.pty = pty
        self.rv = u3k.ext.get("agent_changes")
        self.claude = claude
        self.answers = answers
        self.trash = trash
        self.messages = messages
        self._list: Dom | None = None

    # -- the list ---------------------------------------------------------------------------
    def show_list(self) -> Dom:
        """*Agent: Show Changes* until the list is in view (the command toggles)."""
        if not self.rv.tab.shown():
            self.u3k.run_command("agent.show_changes")
        assert self.rv.tab.shown(), "the list is not in the Claude Code terminal's tab"
        if self._list is None:
            self._list = Dom(self.rv.tab.page, "the Agent changes list")
        return self._list

    def labels(self) -> list[str]:
        return [label for _key, label in self.term.pane.view_tabs.labels]

    def listed(self) -> dict[str, str]:
        return {r.rel: r.kind for r in self.rv.model.rows}

    def wait_listed(self, want: dict[str, str], timeout: float = 20) -> None:
        """The model lists exactly ``want`` (rel → kind), the counts of every row are in
        (they arrive after the rows) and no action runs — and so does the page, when the
        list is in view."""
        ok = pump(
            lambda: (
                self.listed() == want
                and self.rv.model.busy == ""
                and not any(r.pending for r in self.rv.model.rows)
            ),
            timeout,
        )
        assert ok, f"listed {self.listed()} (busy {self.rv.model.busy!r}), wanted {want}"
        if self._list is not None and self.rv.tab.shown():
            self._list.until(
                ROWS,
                lambda rows: (
                    {r["rel"]: r["kind"] for r in rows} == want
                    and all(r["counts"] != "…" for r in rows)
                ),
            )

    def rows(self) -> list[dict[str, Any]]:
        return list(self.show_list().probe(ROWS))

    def select(self, rel: str) -> int:
        """Click the row of ``rel``; its index."""
        dom = self.show_list()
        # a page that was just opened shows its rows a moment later
        dom.until(ROWS, lambda rows: rel in [r["rel"] for r in rows])
        index = [r["rel"] for r in self.rows()].index(rel)
        dom.click("table.files tr", index)
        key = path_key(self.proj / rel)
        assert pump(lambda: self.rv.model.selected == key, 10), rel
        return index

    def press(self, action: str) -> None:
        """Click a button under the list. The buttons are off while the action before is
        still running, so this waits for the button like a person does; one that stays
        disabled fails the click."""
        dom, selector = self.show_list(), f"#foot button[data-action={action}]"
        if not pump(lambda: dom.enabled(selector), 10):
            m = self.rv.model
            raise AssertionError(
                f"{action} stayed disabled: enabled {m.enabled_actions()}, busy {m.busy!r}, "
                f"pending {[r.rel for r in m.rows if r.pending]}, rows {self.listed()}, "
                f"checkpoint {m.checkpoint.id if m.checkpoint else None}, turn {m.turn}"
            )
        dom.click(selector)

    def can(self, action: str) -> bool:
        return self.show_list().enabled(f"#foot button[data-action={action}]")

    def open_diff(self, rel: str) -> Diff:
        """Double-click the row of ``rel``: its diff tab."""
        from untitled3000.ui import diffview

        index = self.select(rel)
        self.show_list().dblclick("table.files tr", index)
        key = path_key(self.proj / rel)

        def tab() -> Any:
            for t in diffview.tabs(self.u3k):
                src: Any = t.controller.source
                if getattr(src, "kind", "") == "agent" and path_key(src.file) == key:
                    return t
            return None

        assert pump(lambda: tab() is not None, 20), f"no diff tab for {rel}"
        return Diff(self, tab(), rel)

    # -- the editor -------------------------------------------------------------------------
    def open_file(self, rel: str) -> Any:
        opened: list[Any] = []
        self.u3k.open_file(self.proj / rel, then=opened.append)
        assert pump(lambda: bool(opened), 15), rel
        return opened[0]

    def disk(self, rel: str) -> str:
        return (self.proj / rel).read_bytes().decode("utf-8")

    def wait_disk(self, rel: str, text: str) -> None:
        def there() -> bool:
            try:
                return self.disk(rel) == text
            except OSError:  # missing, or just being replaced (Windows: no access meanwhile)
                return False

        assert pump(there, 20), f"{rel} on disk is not {text!r}"

    def type_into(self, view: Any, text: str) -> None:
        """The user types ``text`` at the end of the tab (unsaved)."""
        view.AppendText(text)
        assert view.dirty

    def save(self, view: Any) -> None:
        assert self.u3k.save_view(view)
        assert pump(lambda: not view.dirty, 15)

    def without_file_events(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Make the project one whose tree sends no events (as on WSL or a network share):
        changed files are found by a search when the list refreshes and at a turn's end."""
        idx = self.u3k.app.index_of(self.proj)
        assert pump(lambda: idx.watch_started, 15)
        monkeypatch.setattr(type(idx), "tree_watched", property(lambda _self: False))
        monkeypatch.setattr(idx, "listeners", [])  # no tree events reach the review
        time.sleep(0.2)  # past the slack of the local clock: later writes are "after"

    @contextlib.contextmanager
    def list_held(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
        """The list stays as it is: the refreshes of the turn are over, and a file event (or
        a late hook) starts no other. What the user does still refreshes it."""
        rv = self.rv

        def idle() -> bool:
            return rv._timer is None and not rv._listing.running

        assert pump(idle, 20)
        # a refresh the pane still owes itself (asked before the list was in view) would come
        # with the next layout event, past the hold below: have it now
        rv.pane_shown()
        assert pump(lambda: idle() and not rv._dirty and not rv._unscanned, 20)
        refresh_now = rv.refresh_now
        disp = rv.app.dispatcher
        later = disp.call_later

        def no_timed_refresh(delay: float, fn: Any) -> Any:
            # a refresh timer is the one way a file event can still reach the list here
            # (seen on a busy machine: it fired between the write and the press)
            return later(delay, (lambda: None) if fn == refresh_now else fn)

        def not_for_a_layout_change() -> None:
            # the other way a list is made without the user asking: ``pane_shown`` after any
            # layout change, when the pane was made visible meanwhile (``_dirty``: the press
            # of a button shows the list first, and on a busy or slow display that is a new
            # layout) — a listing then reads the file's new text and the revert that must
            # be refused goes through (seen once on a CI display; the only unheld way left)
            if sys._getframe(1).f_code.co_name != "pane_shown":
                refresh_now()

        with monkeypatch.context() as m:
            m.setattr(rv, "request_refresh", lambda *_a, **_kw: None)
            m.setattr(rv, "refresh_now", not_for_a_layout_change)
            m.setattr(disp, "call_later", no_timed_refresh)
            yield

    def wait_said(self, text: str) -> None:
        """The status bar showed a message containing ``text``."""
        assert pump(lambda: any(text in m for m in self.messages), 20), self.messages


def _scenario(
    u3k: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answers: Answers,
    trash: list[str],
    *,
    git: bool,
) -> Iterator[Scenario]:
    proj = tmp_path / "proj"  # not tmp_path: the test profile (U3K_HOME) lives there
    proj.mkdir()
    (proj / "app.py").write_text(OLD, encoding="utf-8", newline="")
    (proj / "util.py").write_text(UTIL, encoding="utf-8", newline="")
    if git:
        from tests.services.git.git_helpers import init_repo, sh

        init_repo(proj)
        sh(proj, "add", "-A")
        sh(proj, "commit", "-q", "-m", "start")
    _settings(u3k)
    u3k.SetSize((1400, 900))
    u3k.open_folder(proj)
    wait_project(u3k)
    term = u3k.ext.get("terminal")
    rv = u3k.ext.get("agent_changes")
    assert pump(lambda: rv.tab is not None, 5)  # embedded one dispatcher turn after startup
    pty = FakePty()
    monkeypatch.setattr(term, "spawner", lambda: lambda *a, **kw: pty)
    messages: list[str] = []
    say = u3k.set_status_message

    def record(message: str, timeout: float = 4.0) -> None:
        messages.append(message)
        say(message, timeout)

    say_action = u3k.set_status_action

    def record_action(message: str, action: Any, timeout: float = 60.0, **kw: Any) -> None:
        messages.append(message)  # a message with a click action is a message too
        say_action(message, action, timeout, **kw)

    monkeypatch.setattr(u3k, "set_status_message", record)
    monkeypatch.setattr(u3k, "set_status_action", record_action)
    t = term.start_claude()
    assert pump(lambda: t.state == "running", timeout=10)
    claude = ClaudeSession(u3k, t, proj)
    yield Scenario(u3k, proj, term, t, pty, claude, answers, trash, messages)
    claude.close()
    if t.id in term.terminals:
        term.kill(t)


@pytest.fixture
def sc(
    u3k: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answers: Answers,
    trash: list[str],
) -> Iterator[Scenario]:
    """A project folder (no git) with a running Claude Code terminal."""
    yield from _scenario(u3k, tmp_path, monkeypatch, answers, trash, git=False)


@pytest.fixture
def sc_git(
    u3k: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answers: Answers,
    trash: list[str],
) -> Iterator[Scenario]:
    """The same in a git repository with everything committed."""
    yield from _scenario(u3k, tmp_path, monkeypatch, answers, trash, git=True)


# == a turn ====================================================================================
def test_a_turn_with_edits_fills_the_list_and_the_tabs_label(sc: Scenario) -> None:
    """A prompt, an edited file and a new one: both are listed with kind and +/- lines, the
    tab's label counts them — while the console is in view too. The next turn's change joins
    them (the list starts at the session's first prompt)."""
    c = sc.claude
    c.prompt("change two files")
    c.edit(sc.proj / "app.py", ONE)
    c.write(sc.proj / "new.py", "print('new')\n")
    sc.wait_listed({"app.py": "modified", "new.py": "added"})
    assert sc.labels() == ["Console", "Agent changes (2)"]  # the console is in view
    c.stop()
    sc.show_list()
    sc.wait_listed({"app.py": "modified", "new.py": "added"})
    rows = sc.rows()
    assert rows[0]["counts"] == "+1 -1" and not rows[0]["failed"] and rows[0]["state"] == ""
    assert sc.can("accept_all") and sc.can("revert_all")
    assert not sc.can("accept_file") and not sc.can("revert_file")  # no row is selected
    sc.select("app.py")
    assert sc.can("accept_file") and sc.can("revert_file")
    c.prompt("and one more")
    c.edit(sc.proj / "util.py", UTIL2)
    c.stop()
    sc.wait_listed({"app.py": "modified", "new.py": "added", "util.py": "modified"})
    assert sc.labels()[1] == "Agent changes (3)"


def test_a_file_changed_and_changed_back_leaves_the_list(sc: Scenario) -> None:
    c = sc.claude
    c.prompt("try something")
    c.edit(sc.proj / "app.py", ONE)
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    c.edit(sc.proj / "app.py", OLD)  # Claude Code undid its own change
    c.stop()
    sc.wait_listed({})
    assert sc.labels()[1] == "Agent changes"
    assert not sc.can("accept_all") and not sc.can("revert_all")


# == accept ====================================================================================
def test_accept_file_then_accept_all(sc: Scenario) -> None:
    """Accepted files leave the list and stay as the agent left them; a later change of an
    accepted file is listed again — against what was accepted."""
    c = sc.claude
    c.prompt("change two files")
    c.edit(sc.proj / "app.py", ONE)
    c.edit(sc.proj / "util.py", UTIL2)
    c.stop()
    sc.show_list()
    sc.wait_listed({"app.py": "modified", "util.py": "modified"})
    sc.select("app.py")
    sc.press("accept_file")
    sc.wait_listed({"util.py": "modified"})
    assert sc.disk("app.py") == ONE
    sc.press("accept_all")
    sc.wait_listed({})
    assert sc.disk("util.py") == UTIL2 and sc.answers.calls == []
    c.prompt("more")
    c.edit(sc.proj / "app.py", TWO)
    c.stop()
    sc.wait_listed({"app.py": "modified"})
    assert sc.rows()[0]["counts"] == "+1 -1"  # only the new hunk: the first one was accepted
    diff = sc.open_diff("app.py")
    assert diff.changed_texts() == ["line 25", "TWENTYFIVE"]


# == revert ====================================================================================
def test_revert_file_that_is_not_open_writes_the_file(sc: Scenario) -> None:
    c = sc.claude
    c.prompt("change it")
    c.edit(sc.proj / "app.py", TWO)
    c.stop()
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    sc.select("app.py")
    sc.press("revert_file")
    sc.wait_disk("app.py", OLD)
    sc.wait_listed({})
    sc.wait_said("Agent changes: 1 reverted")
    assert sc.u3k.find_view(sc.proj / "app.py") is None  # no tab was opened for it
    assert sc.answers.calls == []
    # what the revert replaced is in the local history
    history = sc.u3k.app.history_recorder.history
    got = sc.u3k.app.runtime.submit(history.timeline(sc.proj / "app.py"))
    assert pump(got.done, 10) and got.result()
    newest = sc.u3k.app.runtime.submit(history.read(got.result()[0].id))
    assert pump(newest.done, 10) and newest.result() == TWO.encode()


def test_revert_file_open_in_a_tab_changes_the_tab_until_it_is_saved(sc: Scenario) -> None:
    """The file is open while Claude Code changes it: the revert goes into the tab (one undo
    step, not saved), the file stays listed; saving the tab writes it and empties the list."""
    c = sc.claude
    view = sc.open_file("app.py")
    c.prompt("change it")
    c.edit(sc.proj / "app.py", TWO)
    c.stop()
    assert pump(lambda: view.get_text() == TWO, 15), "the tab did not follow the file"
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    sc.select("app.py")
    sc.press("revert_file")
    assert pump(lambda: view.get_text() == OLD, 15)
    sc.wait_said("1 reverted (1 in an open tab: changed in the editor, not saved)")
    assert view.dirty and sc.disk("app.py") == TWO
    sc.wait_listed({"app.py": "modified"})  # the disk still has the agent's text
    view.Undo()
    assert view.get_text() == TWO  # one undo step
    view.Redo()
    assert view.get_text() == OLD
    assert sc.u3k.save_view(view)
    sc.wait_disk("app.py", OLD)
    sc.wait_listed({})


def test_revert_all_reverts_writes_and_deletes_after_one_question(sc: Scenario) -> None:
    """Three files: one not open, one open in a tab, one the agent created. One question
    (the new file is deleted); the status bar counts what happened."""
    c = sc.claude
    view = sc.open_file("util.py")
    c.prompt("change everything")
    c.edit(sc.proj / "app.py", TWO)
    c.edit(sc.proj / "util.py", UTIL2)
    c.write(sc.proj / "new.py", "print('new')\n")
    c.stop()
    assert pump(lambda: view.get_text() == UTIL2, 15), "the tab did not follow the file"
    sc.show_list()
    sc.wait_listed({"app.py": "modified", "new.py": "added", "util.py": "modified"})
    sc.answers.confirms = [False]  # no: keep the new file
    sc.press("revert_all")
    sc.wait_disk("app.py", OLD)
    assert pump(lambda: view.get_text() == UTIL, 15)
    sc.wait_listed({"new.py": "added", "util.py": "modified"})
    assert (sc.proj / "new.py").exists() and sc.trash == []
    assert [k for k, _ in sc.answers.calls] == ["confirm"]
    assert "created" in sc.answers.calls[0][1]
    sc.wait_said("2 reverted (1 in an open tab: changed in the editor, not saved), 1 not reverted")
    # again, this time yes: the new file goes to the recycle bin
    sc.answers.confirms = [True]
    sc.press("revert_all")
    assert pump(lambda: not (sc.proj / "new.py").exists(), 15)
    assert sc.trash == [str(sc.proj / "new.py")]
    # util.py: its tab already had the checkpoint's text, so this revert saved it
    sc.wait_listed({})
    sc.wait_disk("util.py", UTIL)
    assert view.get_text() == UTIL and not view.dirty


def test_revert_all_of_a_file_changed_behind_the_list_says_so_then_works(
    sc: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file changed after the list was made and nothing told the editor: the revert is
    refused with the reason in the status bar and in the row; the list is made again by
    itself, and the next revert works."""
    c = sc.claude
    c.prompt("change it")
    c.edit(sc.proj / "app.py", ONE)
    c.stop()
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    with sc.list_held(monkeypatch):  # nobody is told
        (sc.proj / "app.py").write_text(TWO, encoding="utf-8", newline="")
        sc.press("revert_all")
        sc.wait_said("app.py not reverted: the file changed since the list was made")
    assert sc.disk("app.py") == TWO
    sc.show_list().until(ROWS, lambda rows: rows and rows[0]["counts"] == "+2 -2")
    sc.press("revert_all")
    sc.wait_disk("app.py", OLD)
    sc.wait_listed({})


def test_a_reverted_file_that_is_changed_again_is_listed_again(sc: Scenario) -> None:
    c = sc.claude
    c.prompt("change it")
    c.edit(sc.proj / "app.py", ONE)
    c.stop()
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    sc.press("revert_all")
    sc.wait_disk("app.py", OLD)
    sc.wait_listed({})
    c.prompt("another way")
    c.edit(sc.proj / "app.py", OLD.replace("line 25\n", "TWENTYFIVE\n"))
    c.stop()
    sc.wait_listed({"app.py": "modified"})
    diff = sc.open_diff("app.py")
    assert diff.changed_texts() == ["line 25", "TWENTYFIVE"]
    sc.select("app.py")
    sc.press("revert_file")
    sc.wait_disk("app.py", OLD)
    sc.wait_listed({})


def test_new_checkpoint_button_starts_the_list_anew(sc: Scenario) -> None:
    c = sc.claude
    c.prompt("change it")
    c.edit(sc.proj / "app.py", ONE)
    c.stop()
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    sc.press("new_checkpoint")
    sc.wait_listed({})
    assert sc.disk("app.py") == ONE  # nothing was reverted: only the start moved
    c.prompt("more")
    c.edit(sc.proj / "util.py", UTIL2)
    c.stop()
    sc.wait_listed({"util.py": "modified"})


# == unsaved tabs ==============================================================================
def test_revert_hunk_in_the_tab_then_revert_all_then_save(sc: Scenario) -> None:
    """Marcin, 2026-12-07: a hunk reverted in the file's open tab (not saved), then *Revert
    all* "did nothing". It reverts the rest in the tab; once the tab has the checkpoint's
    text the row and the status bar say that only saving is missing; saving empties the
    list."""
    from untitled3000.core import agent_review as ar

    c = sc.claude
    view = sc.open_file("app.py")
    c.prompt("change it")
    c.edit(sc.proj / "app.py", TWO)
    c.stop()
    assert pump(lambda: view.get_text() == TWO, 15), "the tab did not follow the file"
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    diff = sc.open_diff("app.py")
    diff.wait_buttons("undo-hunk", 2)
    diff.press("undo-hunk", 0)
    assert pump(lambda: view.get_text() == OLD.replace("line 25\n", "TWENTYFIVE\n"), 15)
    assert view.dirty and sc.disk("app.py") == TWO
    diff.wait_buttons("undo-hunk", 1)
    sc.press("revert_all")
    assert pump(lambda: view.get_text() == OLD, 15)
    sc.wait_listed({"app.py": "modified"})  # in the tab, not on disk yet
    assert sc.disk("app.py") == TWO
    sc.show_list().until(
        ROWS, lambda rows: rows and rows[0]["state"] == ar.IN_TAB and not rows[0]["failed"]
    )
    sc.press("revert_all")  # nothing is left to change in the tab: it is saved
    sc.wait_said("1 saved from an open tab")
    sc.wait_disk("app.py", OLD)
    sc.wait_listed({})
    assert not view.dirty


def _revert_all_with_one_open(sc: Scenario) -> Any:
    """app.py closed, util.py open in a tab; both changed by the agent; Revert All."""
    c = sc.claude
    view = sc.open_file("util.py")
    c.prompt("change both")
    c.edit(sc.proj / "app.py", ONE)
    c.edit(sc.proj / "util.py", UTIL2)
    c.stop()
    # the Stop hook's checkpoint comes asynchronously and lists again: wait for it first
    assert pump(lambda: any(cp.origin == "turn_end" for cp in sc.rv.model.checkpoints), 20)
    assert pump(lambda: view.get_text() == UTIL2, 15), "the tab did not follow the file"
    sc.show_list()
    sc.wait_listed({"app.py": "modified", "util.py": "modified"})
    sc.press("revert_all")
    sc.wait_disk("app.py", OLD)
    assert pump(lambda: view.get_text() == UTIL, 15)
    sc.wait_listed({"util.py": "modified"})  # the open file is only reverted in its tab
    return view


def test_a_file_reverted_in_its_tab_says_so_and_its_save_button_writes_it(sc: Scenario) -> None:
    """Marcin, 2026-12-20: Revert All "does nothing" for an open file. The row says that the
    tab has the checkpoint's text, not saved, and has a Save button that writes it."""
    from untitled3000.core import agent_review as ar

    view = _revert_all_with_one_open(sc)
    rows = sc.show_list().until(ROWS, lambda rows: rows and rows[0]["state"] == ar.IN_TAB)
    assert rows[0]["save"] and not rows[0]["failed"]
    assert sc.disk("util.py") == UTIL2 and view.dirty
    sc.show_list().click("table.files button.row-save", 0)  # a real click on the page
    sc.wait_disk("util.py", UTIL)
    assert pump(lambda: not view.dirty, 15)
    sc.wait_listed({})


def test_a_second_revert_all_saves_the_tab_reverted_before(sc: Scenario) -> None:
    view = _revert_all_with_one_open(sc)
    sc.press("revert_all")
    sc.wait_said("1 saved from an open tab")
    sc.wait_disk("util.py", UTIL)
    assert pump(lambda: not view.dirty, 15)
    sc.wait_listed({})
    assert sc.rv.model.failures == {}


def test_typing_in_the_reverted_tab_ends_the_in_tab_state(sc: Scenario) -> None:
    from untitled3000.core import agent_review as ar

    view = _revert_all_with_one_open(sc)
    sc.show_list().until(ROWS, lambda rows: rows and rows[0]["state"] == ar.IN_TAB)
    sc.type_into(view, "my own line\n")
    sc.rv.tabs_changed()  # (the editor reports a typed tab the next time its state changes)
    sc.show_list().until(ROWS, lambda rows: rows and rows[0]["state"] == "" and not rows[0]["save"])
    assert sc.disk("util.py") == UTIL2


def test_the_save_button_of_a_tab_typed_in_since_saves_and_reverts_nothing(sc: Scenario) -> None:
    """The page hears of typing only at the next event: a Save pressed on a row that still
    says "reverted in the open tab" must neither save the typing nor revert it."""
    from untitled3000.core import agent_review as ar

    view = _revert_all_with_one_open(sc)
    sc.show_list().until(ROWS, lambda rows: rows and rows[0]["state"] == ar.IN_TAB)
    sc.type_into(view, "my own line\n")
    typed = view.get_text()
    sc.show_list().click("table.files button.row-save", 0)
    sc.wait_said("changed in its tab since the revert")
    sc.show_list().until(ROWS, lambda rows: rows and rows[0]["state"] == "" and not rows[0]["save"])
    assert view.get_text() == typed and view.dirty
    assert sc.disk("util.py") == UTIL2


def test_revert_file_replaces_unsaved_typing_and_undo_brings_it_back(sc: Scenario) -> None:
    c = sc.claude
    view = sc.open_file("app.py")
    c.prompt("change it")
    c.edit(sc.proj / "app.py", ONE)
    c.stop()
    assert pump(lambda: view.get_text() == ONE, 15), "the tab did not follow the file"
    sc.type_into(view, "my own line\n")
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    sc.select("app.py")
    sc.press("revert_file")
    assert pump(lambda: view.get_text() == OLD, 15)
    assert sc.disk("app.py") == ONE and sc.answers.calls == []
    view.Undo()
    assert view.get_text() == ONE + "my own line\n"


# == the diff tab ==============================================================================
def test_the_diff_has_buttons_for_every_hunk_and_follows_the_agent(sc: Scenario) -> None:
    c = sc.claude
    c.prompt("change it")
    c.edit(sc.proj / "app.py", ONE)
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    diff = sc.open_diff("app.py")
    diff.wait_buttons("undo-hunk", 1)
    diff.wait_buttons("keep-hunk", 1)
    assert diff.changed_texts() == ["line 3", "THREE"]
    c.edit(sc.proj / "app.py", TWO)  # Claude Code goes on while the diff is open
    diff.wait_buttons("undo-hunk", 2)
    assert diff.changed_texts() == ["line 3", "THREE", "line 25", "TWENTYFIVE"]
    c.stop()
    diff.wait_buttons("undo-hunk", 2)


def test_revert_hunk_buttons_of_a_file_that_is_not_open(sc: Scenario) -> None:
    c = sc.claude
    c.prompt("change it")
    c.edit(sc.proj / "app.py", TWO)
    c.stop()
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    diff = sc.open_diff("app.py")
    diff.wait_buttons("undo-hunk", 2)
    diff.press("undo-hunk", 1)  # the second hunk
    sc.wait_disk("app.py", ONE)
    diff.wait_buttons("undo-hunk", 1)
    sc.show_list().until(ROWS, lambda rows: rows and rows[0]["counts"] == "+1 -1")
    assert sc.u3k.find_view(sc.proj / "app.py") is None  # no tab was opened behind the diff
    diff.press("undo-hunk", 0)
    sc.wait_disk("app.py", OLD)
    sc.wait_listed({})
    diff.wait_buttons("undo-hunk", 0)


def test_revert_hunk_button_of_an_open_file_then_save(sc: Scenario) -> None:
    c = sc.claude
    view = sc.open_file("app.py")
    c.prompt("change it")
    c.edit(sc.proj / "app.py", TWO)
    c.stop()
    assert pump(lambda: view.get_text() == TWO, 15), "the tab did not follow the file"
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    diff = sc.open_diff("app.py")
    diff.wait_buttons("undo-hunk", 2)
    diff.press("undo-hunk", 0)
    assert pump(lambda: view.get_text() == OLD.replace("line 25\n", "TWENTYFIVE\n"), 15)
    assert view.dirty and sc.disk("app.py") == TWO
    diff.wait_buttons("undo-hunk", 1)  # the diff shows the tab's text
    sc.save(view)
    sc.wait_disk("app.py", OLD.replace("line 25\n", "TWENTYFIVE\n"))
    sc.show_list().until(ROWS, lambda rows: rows and rows[0]["counts"] == "+1 -1")
    diff.press("undo-hunk", 0)
    assert pump(lambda: view.get_text() == OLD, 15)
    sc.save(view)
    sc.wait_listed({})
    diff.wait_buttons("undo-hunk", 0)


def test_accept_hunk_buttons(sc: Scenario) -> None:
    c = sc.claude
    c.prompt("change it")
    c.edit(sc.proj / "app.py", TWO)
    c.stop()
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    diff = sc.open_diff("app.py")
    diff.wait_buttons("keep-hunk", 2)
    diff.press("keep-hunk", 0)
    diff.wait_buttons("keep-hunk", 1)
    assert diff.changed_texts() == ["line 25", "TWENTYFIVE"]
    sc.show_list().until(ROWS, lambda rows: rows and rows[0]["counts"] == "+1 -1")
    diff.press("keep-hunk", 0)
    sc.wait_listed({})
    assert sc.disk("app.py") == TWO  # accepting never changes the file


def test_accept_hunk_is_refused_while_the_tab_has_unsaved_edits(sc: Scenario) -> None:
    from untitled3000.core import agent_review as ar

    c = sc.claude
    view = sc.open_file("app.py")
    c.prompt("change it")
    c.edit(sc.proj / "app.py", ONE)
    c.stop()
    assert pump(lambda: view.get_text() == ONE, 15), "the tab did not follow the file"
    sc.type_into(view, "my own line\n")
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    diff = sc.open_diff("app.py")
    diff.wait_buttons("keep-hunk", 2)  # the agent's hunk and the typed line
    diff.press("keep-hunk", 0)
    diff.dom.until("document.getElementById('toast').textContent", lambda v: ar.DIRTY_TAB in v)
    sc.wait_listed({"app.py": "modified"})


def test_revert_lines_of_a_selection(sc: Scenario) -> None:
    c = sc.claude
    c.prompt("change it")
    c.edit(sc.proj / "app.py", TWO)
    c.stop()
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    diff = sc.open_diff("app.py")
    diff.wait_buttons("undo-hunk", 2)
    diff.select_rows("line 3", "THREE")
    diff.press("sel-undo")
    sc.wait_disk("app.py", OLD.replace("line 25\n", "TWENTYFIVE\n"))
    diff.wait_buttons("undo-hunk", 1)


def test_keys_in_the_list_select_and_open(sc: Scenario) -> None:
    c = sc.claude
    c.prompt("change two")
    c.edit(sc.proj / "app.py", ONE)
    c.edit(sc.proj / "util.py", UTIL2)
    c.stop()
    dom = sc.show_list()
    sc.wait_listed({"app.py": "modified", "util.py": "modified"})
    key = "document.dispatchEvent(new KeyboardEvent('keydown', {key: '%s', bubbles: true}));"
    dom.js(key % "ArrowDown")
    assert pump(lambda: sc.rv.model.selected == path_key(sc.proj / "app.py"), 10)
    dom.js(key % "ArrowDown")
    assert pump(lambda: sc.rv.model.selected == path_key(sc.proj / "util.py"), 10)
    assert [r["sel"] for r in sc.rows()] == [False, True]
    dom.js(key % "Enter")
    from untitled3000.ui import diffview

    assert pump(lambda: diffview.active_tab(sc.u3k) is not None, 20)
    tab = diffview.active_tab(sc.u3k)
    assert tab is not None
    source: Any = tab.controller.source
    assert path_key(source.file) == path_key(sc.proj / "util.py")


# == the tabs of the terminal ==================================================================
def test_the_console_tab_gets_a_dot_from_the_hooks(sc: Scenario) -> None:
    """While the list covers the console: a dot when the turn ended, and when a file tool
    was announced and did not run (Claude Code probably asks for permission)."""
    c = sc.claude
    sc.show_list()
    c.prompt("change it")
    assert sc.labels()[0] == "Console"
    c.pre_tool("Edit", sc.proj / "app.py")
    assert sc.labels()[0] == "Console"  # it may just be writing
    assert pump(lambda: sc.labels()[0] == "Console ●", 6), "no dot while a tool waits"
    (sc.proj / "app.py").write_text(ONE, encoding="utf-8", newline="")  # permission given
    c.post_tool("Edit", sc.proj / "app.py")
    assert pump(lambda: sc.labels()[0] == "Console", 5)
    c.stop()
    assert pump(lambda: sc.labels()[0] == "Console ●", 5)
    c.prompt("go on")
    assert pump(lambda: sc.labels()[0] == "Console", 5)
    c.stop()
    assert pump(lambda: sc.labels()[0] == "Console ●", 5)
    sc.wait_listed({"app.py": "modified"})
    sc.term.strip_action("view", "console")  # the user looks at the console
    assert sc.labels() == ["Console", "Agent changes (1)"]


def test_choosing_since_in_the_list(sc: Scenario) -> None:
    """The chooser lists the prompts; choosing the second one leaves only what changed
    since it, choosing the session's start brings everything back."""
    c = sc.claude
    c.prompt("first prompt")
    c.edit(sc.proj / "app.py", ONE)
    c.stop()
    c.prompt("second prompt")
    c.edit(sc.proj / "util.py", UTIL2)
    c.stop()
    dom = sc.show_list()
    sc.wait_listed({"app.py": "modified", "util.py": "modified"})
    options = dom.probe(
        "Array.prototype.map.call(document.getElementById('cp').options, function (o) {"
        " return {id: o.value, text: o.textContent, on: o.selected}; })"
    )
    texts = [o["text"] for o in options]
    assert any("first prompt" in x for x in texts) and any("second prompt" in x for x in texts)
    assert next(o for o in options if o["on"])["text"].count("first prompt") == 1
    choose = (
        "(function () { var s = document.getElementById('cp'); s.value = %s;"
        " s.dispatchEvent(new Event('change', {bubbles: true})); return s.value; })()"
    )
    second = next(o["id"] for o in options if "second prompt" in o["text"])
    first = next(o["id"] for o in options if "first prompt" in o["text"])
    assert dom.probe(choose % repr(second)) == second
    sc.wait_listed({"util.py": "modified"})
    assert dom.probe(choose % repr(first)) == first
    sc.wait_listed({"app.py": "modified", "util.py": "modified"})


def test_after_the_terminal_is_closed_the_list_has_its_own_pane(sc: Scenario) -> None:
    c = sc.claude
    c.prompt("change it")
    c.edit(sc.proj / "app.py", ONE)
    c.stop()
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    sc.term.close(sc.t)
    assert pump(lambda: sc.t.id not in sc.term.terminals, 10)
    sc.u3k.run_command("agent.show_changes")
    assert pump(lambda: sc.u3k.panes.is_shown("agent_changes"), 10)
    own = Dom(sc.rv.pane.page, "the Agent changes pane")
    own.until(ROWS, lambda rows: [r["rel"] for r in rows] == ["app.py"])
    own.click("table.files tr", 0)
    own.click("#foot button[data-action=revert_file]")
    sc.wait_disk("app.py", OLD)
    own.until(ROWS, lambda rows: rows == [])


# == changes no tool hook announces (git repository, Claude Code connected) =====================
def test_files_changed_by_a_shell_command_are_listed_and_reverted(sc_git: Scenario) -> None:
    """Bash edits one file, deletes another and creates a third: no tool hook names them —
    the file events of the project do, while Claude Code is connected. Their old content
    comes from git."""
    sc = sc_git
    c = sc.claude
    c.connect()
    c.prompt("use the shell")

    def shell() -> None:
        (sc.proj / "app.py").write_text(ONE, encoding="utf-8", newline="")
        (sc.proj / "util.py").unlink()
        (sc.proj / "made.txt").write_text("made\n", encoding="utf-8", newline="")

    c.bash(shell)
    c.stop()
    sc.show_list()
    sc.wait_listed({"app.py": "modified", "made.txt": "added", "util.py": "deleted"})
    sc.answers.confirms = [True]  # delete the created file
    sc.press("revert_all")
    sc.wait_disk("app.py", OLD)
    sc.wait_disk("util.py", UTIL)
    assert pump(lambda: not (sc.proj / "made.txt").exists(), 15)
    sc.wait_listed({})


def _shell(sc: Scenario) -> None:
    (sc.proj / "app.py").write_text(ONE, encoding="utf-8", newline="")
    (sc.proj / "util.py").unlink()
    (sc.proj / "made.txt").write_text("made\n", encoding="utf-8", newline="")


def test_shell_changes_in_a_project_without_file_events(
    sc_git: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same in a project that sends no file events (WSL, a network share): the search
    at the turn's end and git find the three files."""
    sc = sc_git
    c = sc.claude
    c.connect()
    sc.without_file_events(monkeypatch)
    c.prompt("use the shell")
    c.bash(lambda: _shell(sc))
    c.stop()
    sc.show_list()
    sc.wait_listed({"app.py": "modified", "made.txt": "added", "util.py": "deleted"})
    sc.answers.confirms = [True]
    sc.press("revert_all")
    sc.wait_disk("app.py", OLD)
    sc.wait_disk("util.py", UTIL)
    assert pump(lambda: not (sc.proj / "made.txt").exists(), 15)
    sc.wait_listed({})


def test_refresh_finds_a_change_made_outside_in_a_project_without_file_events(
    sc: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hunk reverts and saves are followed without file events; a change made by another
    program shows after *Refresh*."""
    c = sc.claude
    c.connect()
    sc.without_file_events(monkeypatch)
    c.prompt("change it")
    c.edit(sc.proj / "app.py", TWO)
    c.stop()
    dom = sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    diff = sc.open_diff("app.py")
    diff.wait_buttons("undo-hunk", 2)
    diff.press("undo-hunk", 1)
    sc.wait_disk("app.py", ONE)
    dom.until(ROWS, lambda rows: rows and rows[0]["counts"] == "+1 -1")
    (sc.proj / "util.py").write_text(UTIL2, encoding="utf-8", newline="")  # another program
    sc.press("refresh")
    sc.wait_listed({"app.py": "modified", "util.py": "modified"})


def test_a_nested_repository_is_followed(sc_git: Scenario) -> None:
    """A repository inside the project (its own ``.git``): a shell change there is listed
    with the old content from that repository."""
    from tests.services.git.git_helpers import init_repo, sh

    sc = sc_git
    lib = sc.proj / "lib"
    init_repo(lib)
    (lib / "mod.py").write_text(UTIL, encoding="utf-8", newline="")
    sh(lib, "add", "-A")
    sh(lib, "commit", "-q", "-m", "lib")
    c = sc.claude
    c.connect()
    c.prompt("change the library")
    c.bash(lambda: (lib / "mod.py").write_text(UTIL2, encoding="utf-8", newline=""))
    c.stop()
    sc.show_list()
    sc.wait_listed({"lib/mod.py": "modified"})
    assert sc.rows()[0]["counts"] == "+1 -1" and sc.rows()[0]["state"] == ""
    sc.press("revert_all")
    sc.wait_disk("lib/mod.py", UTIL)
    sc.wait_listed({})


def test_an_ignored_file_written_by_a_tool_is_listed(sc_git: Scenario) -> None:
    """git ignores ``build/``; the file tools say what they write, so it is listed anyway."""
    from tests.services.git.git_helpers import sh

    sc = sc_git
    (sc.proj / ".gitignore").write_text("build/\n", encoding="utf-8", newline="")
    sh(sc.proj, "add", "-A")
    sh(sc.proj, "commit", "-q", "-m", "ignore")
    c = sc.claude
    c.prompt("write a build file")
    c.write(sc.proj / "build" / "out.txt", "built\n")
    c.stop()
    sc.show_list()
    sc.wait_listed({"build/out.txt": "added"})
    sc.answers.confirms = [True]
    sc.press("revert_all")
    assert pump(lambda: not (sc.proj / "build" / "out.txt").exists(), 15)
    sc.wait_listed({})


def test_reverting_keeps_crlf_line_endings(sc: Scenario) -> None:
    """A file with Windows line endings: a reverted hunk and a reverted file are the old
    bytes exactly."""
    crlf = OLD.replace("\n", "\r\n")
    win = sc.proj / "win.txt"
    win.write_bytes(crlf.encode())
    c = sc.claude
    c.prompt("change it")
    c.edit(win, TWO.replace("\n", "\r\n"))
    c.stop()
    sc.show_list()
    sc.wait_listed({"win.txt": "modified"})
    diff = sc.open_diff("win.txt")
    diff.wait_buttons("undo-hunk", 2)
    diff.press("undo-hunk", 0)
    sc.wait_disk("win.txt", crlf.replace("line 25\r\n", "TWENTYFIVE\r\n"))
    sc.show_list().until(ROWS, lambda rows: rows and rows[0]["counts"] == "+1 -1")
    sc.select("win.txt")
    sc.press("revert_file")
    sc.wait_disk("win.txt", crlf)
    sc.wait_listed({})


# == a prompt sent from the editor ==============================================================
def test_a_prompt_from_the_editor_takes_one_checkpoint_and_a_revert_asks_while_it_runs(
    sc: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The editor types a prompt into Claude Code (a checkpoint first); Claude Code's own
    prompt hook for that prompt takes no second one. While Claude Code works on it a
    revert asks first — it could be undone by the next edit."""
    from untitled3000.core import agent_review as ar

    c = sc.claude
    c.connect()
    term, t = sc.term, sc.t
    # the test stages what the terminal's page reports of the screen (as test_terminal does)
    now = [100.0]
    term.clock = lambda: now[0]
    view = term.view
    real_call = view.call
    monkeypatch.setattr(view, "call", lambda fn, *a: None if fn == "report" else real_call(fn, *a))
    staged = term.page_screen
    monkeypatch.setattr(
        term, "page_screen", lambda tid, msg: None if "cursor" in msg else staged(tid, msg)
    )
    sc.pty.emit("\x1b[?2004h")
    assert pump(lambda: t.modes.bracketed_paste, timeout=5)
    now[0] += 5
    term.page_screen(t.id, {**IDLE, "seen": t.seq})
    target = sc.u3k.ext.get("claude_targets").get(t.id)
    sent = term.send_when_idle(target, "Change app.py\n")
    assert sent.status in ("sent", "queued"), sent
    typed = [f"{PASTE_START}Change app.py{PASTE_END}", "\r"]
    assert pump(lambda: sc.pty.writes == typed, timeout=15), sc.pty.writes

    def prompts() -> list[Any]:
        got = sc.u3k.app.runtime.submit(sc.u3k.app.agent_changes.checkpoints(sc.proj))
        assert pump(got.done, 10)
        return [cp for cp in got.result() if cp.origin == "prompt"]

    assert len(prompts()) == 1
    c.prompt("Change app.py")  # Claude Code tells of the prompt it was just given
    assert len(prompts()) == 1
    c.edit(sc.proj / "app.py", ONE)
    sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    assert term.turn_pending(sc.proj)
    sc.answers.confirms = [False]
    sc.press("revert_all")
    assert pump(lambda: sc.answers.calls == [("confirm", ar.WORKING_QUESTION)], 10)
    sc.wait_listed({"app.py": "modified"})
    assert sc.disk("app.py") == ONE
    sc.answers.confirms = [True]
    sc.press("revert_all")
    sc.wait_disk("app.py", OLD)
    sc.wait_listed({})


# == review per turn ============================================================================
CHOOSE = (
    "(function () { var s = document.getElementById('cp'); s.value = %s;"
    " s.dispatchEvent(new Event('change', {bubbles: true})); return s.value; })()"
)
OPTIONS = (
    "Array.prototype.map.call(document.getElementById('cp').options, function (o) {"
    " return {id: o.value, text: o.textContent, on: o.selected}; })"
)


def _two_turns(sc: Scenario) -> None:
    """Turn 1 edits app.py; turn 2 edits util.py; after the second turn the agent's
    background work (not a turn of its own) edits app.py again."""
    c = sc.claude

    def ended(n: int) -> None:
        # the Stop hook is answered at once and its checkpoint is taken on the runtime: a
        # person types the next prompt seconds later, a script must not race it (two
        # checkpoints taken at once may order the other way round)
        sc.show_list()
        assert pump(
            lambda: sum(cp.origin == "turn_end" for cp in sc.rv.model.checkpoints) == n, 20
        ), sc.rv.model.checkpoints

    c.prompt("first task")
    c.edit(sc.proj / "app.py", ONE)
    c.stop()
    ended(1)
    c.prompt("second task")
    c.edit(sc.proj / "util.py", UTIL2)
    c.stop()
    ended(2)
    sc.show_list()
    sc.wait_listed({"app.py": "modified", "util.py": "modified"})
    assert pump(lambda: len(sc.rv.model.turns) == 2, 20), sc.rv.model.turns


def test_a_prompt_typed_while_the_agent_worked_makes_its_own_turn(sc: Scenario) -> None:
    """Claude Code sends the next prompt right after the Stop hook (the person typed it
    while the agent worked): the two checkpoints are taken one after the other, in that
    order, and the turns stay two."""
    c = sc.claude
    c.prompt("first task")
    c.edit(sc.proj / "app.py", ONE)
    c.stop()
    c.prompt("second task")  # no wait for the turn end's checkpoint
    c.edit(sc.proj / "util.py", UTIL2)
    c.stop()
    sc.show_list()
    assert pump(lambda: sum(cp.origin == "turn_end" for cp in sc.rv.model.checkpoints) == 2, 20)
    assert pump(lambda: len(sc.rv.model.turns) == 2, 20), sc.rv.model.checkpoints
    oldest = list(reversed(sc.rv.model.checkpoints))
    assert [cp.origin for cp in oldest][-4:] == ["prompt", "turn_end", "prompt", "turn_end"]
    times = [cp.time_ms for cp in oldest]
    assert times == sorted(set(times))


def test_a_prompt_typed_while_the_agent_worked_in_a_project_without_file_events(
    sc: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same in a project without file events (WSL, a share): the turn end first looks
    for the changed files, which takes a while, and the next prompt's hook comes meanwhile.
    It waits for that turn end: two turns, each listing only its own shell change."""
    from untitled3000.services.agent_changes import scan as scan_mod

    c = sc.claude
    c.connect()
    sc.without_file_events(monkeypatch)
    real = scan_mod.modified_since
    slow_next: list[bool] = []

    async def modified_since(*args: Any, **kw: Any) -> Any:
        got = await real(*args, **kw)
        if slow_next:  # a find in a WSL distribution taking its time
            slow_next.clear()
            await asyncio.sleep(1.5)
        return got

    monkeypatch.setattr(scan_mod, "modified_since", modified_since)
    c.prompt("first task")
    c.bash(lambda: (sc.proj / "app.py").write_text(ONE, encoding="utf-8", newline=""))
    slow_next.append(True)
    c.stop()
    c.prompt("second task")  # sent while the turn end's scan runs
    c.bash(lambda: (sc.proj / "util.py").write_text(UTIL2, encoding="utf-8", newline=""))
    c.stop()
    sc.show_list()
    assert pump(lambda: sum(cp.origin == "turn_end" for cp in sc.rv.model.checkpoints) == 2, 20)
    oldest = list(reversed(sc.rv.model.checkpoints))
    assert [cp.origin for cp in oldest] == ["prompt", "turn_end", "prompt", "turn_end"]
    assert pump(lambda: len(sc.rv.model.turns) == 2, 20), sc.rv.model.checkpoints
    _choose_turn(sc, "first task")
    sc.wait_listed({"app.py": "modified"})
    _choose_turn(sc, "second task")
    sc.wait_listed({"util.py": "modified"})


def _choose_turn(sc: Scenario, label: str) -> str:
    """Pick the chooser's entry of the turn whose prompt is ``label`` (a real change event)."""
    dom = sc.show_list()

    def turn_of(options: Any) -> list[str]:
        return [
            o["id"] for o in options or () if o["id"].startswith("turn:") and label in o["text"]
        ]

    # the page gets the new turns a moment after the model has them
    entry = turn_of(dom.until(OPTIONS, lambda options: bool(turn_of(options))))[0]
    assert dom.probe(CHOOSE % repr(entry)) == entry
    return str(entry)


def test_choosing_a_turn_lists_only_what_that_turn_changed(sc: Scenario) -> None:
    """The chooser has a group of turns: "This turn" is the last complete one, another entry
    is the first. Each lists only its own files; neither accepts nor reverts."""
    _two_turns(sc)
    dom = sc.show_list()
    options = dom.probe(OPTIONS)
    turns = [o for o in options if o["id"].startswith("turn:")]
    assert turns[0]["id"] == "turn:last" and turns[0]["text"].startswith("This turn")
    assert any("first task" in o["text"] for o in turns)
    assert dom.probe(CHOOSE % repr("turn:last")) == "turn:last"
    sc.wait_listed({"util.py": "modified"})
    assert not sc.can("accept_all") and not sc.can("revert_all")
    _choose_turn(sc, "first task")
    sc.wait_listed({"app.py": "modified"})
    sc.select("app.py")
    assert not sc.can("accept_file") and not sc.can("revert_file")
    assert sc.disk("app.py") == ONE  # nothing was touched
    # back to "since": everything again, accept works again
    since = [o["id"] for o in options if not o["id"].startswith("turn:")][-1]  # oldest
    assert dom.probe(CHOOSE % repr(since)) == since
    sc.wait_listed({"app.py": "modified", "util.py": "modified"})
    assert pump(lambda: sc.can("accept_all"), 10)


def test_the_diff_of_a_turn_shows_the_turn_not_what_came_after(sc: Scenario) -> None:
    """After the turn the file changes again (a shell command, the user): the turn's diff
    still shows the start of the turn against its end, and no hunk can be reverted from it —
    not through the palette either."""
    _two_turns(sc)
    c = sc.claude
    c.prompt("third task")  # a later prompt: the second turn is complete, the file moves on
    c.edit(sc.proj / "app.py", TWO)
    _choose_turn(sc, "first task")
    sc.wait_listed({"app.py": "modified"})
    diff = sc.open_diff("app.py")
    src = diff.tab.controller.source
    assert src.until is not None and diff.tab.controller.source.suffix().startswith("turn ")
    assert pump(lambda: bool(diff.changed_texts()), 20)
    assert diff.changed_texts() == ["line 3", "THREE"]  # not the later TWENTYFIVE
    # greyed out (docs/dev/agent-changes.md): the palette does not run them, nothing is said
    assert not sc.u3k.run_command("agent.revert_hunk")
    assert not sc.u3k.run_command("agent.revert_file")
    pump(lambda: False, 1)  # let anything that was queued run
    assert sc.disk("app.py") == TWO  # the file is as the agent left it
    assert sc.rv.model.failures == {}


def test_a_turn_over_the_limit_gets_a_quiet_warning(
    sc: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn that changed more files than ``review.turn_warn_files`` says so in the
    pane (its counter and a quiet line) and once in the status bar; a small turn after it
    only has the counter."""
    monkeypatch.setattr(sc.rv, "turn_limits", lambda: (0, 1))
    c = sc.claude
    sc.show_list()
    c.prompt("big task")
    c.edit(sc.proj / "app.py", ONE)
    c.write(sc.proj / "new.py", "print('new')\n")
    c.stop()
    sc.wait_said("too big")
    dom = sc.show_list()
    dom.until("document.getElementById('counter').textContent", lambda v: "2 files" in v)
    assert "The last turn" in dom.probe("document.getElementById('counter').textContent")
    warning = dom.probe("(document.querySelector('#notes .turn-warning') || {}).textContent")
    assert "2 files (limit 1)" in warning and "too big" in warning
    said = [m for m in sc.messages if "too big" in m]
    assert len(said) == 1
    c.prompt("small task")
    c.edit(sc.proj / "util.py", UTIL2)
    c.stop()
    assert pump(lambda: len(sc.rv.model.turns) == 2, 20)
    dom.until("document.getElementById('counter').textContent", lambda v: "1 file." in v)
    assert dom.probe("document.querySelector('#notes .turn-warning')") is None
    assert len([m for m in sc.messages if "too big" in m]) == 1  # said once, for the big turn


def test_show_last_turn_from_the_palette(sc: Scenario) -> None:
    """*Review: Show Last Turn* opens the list on the last complete turn; without one it says
    so."""
    c = sc.claude
    sc.u3k.run_command("review.show_last_turn")
    sc.wait_said("no complete turn yet")
    c.prompt("only task")
    c.edit(sc.proj / "app.py", ONE)
    c.stop()
    assert pump(lambda: len(sc.rv.model.turns) == 1, 20), sc.rv.model.turns
    sc.u3k.run_command("review.show_last_turn")
    dom = sc.show_list()
    sc.wait_listed({"app.py": "modified"})
    assert dom.probe("document.getElementById('cp').value") == "turn:last"
    dom.until("document.getElementById('counter').textContent", lambda v: "1 file" in v)


def test_a_turn_tab_cannot_revert_after_the_chooser_went_back_to_since(sc: Scenario) -> None:
    """The turn's diff tab stays open and active while the list goes back to "since": the
    file commands must not act through it (they would revert the whole since-range, the
    user's edits included). They are greyed out; nothing on disk changes."""
    _two_turns(sc)
    _choose_turn(sc, "first task")
    sc.wait_listed({"app.py": "modified"})
    diff = sc.open_diff("app.py")
    assert diff.tab.controller.source.until is not None
    dom = sc.show_list()
    options = dom.probe(OPTIONS)
    since = [o["id"] for o in options if not o["id"].startswith("turn:")][-1]  # oldest
    assert dom.probe(CHOOSE % repr(since)) == since
    sc.wait_listed({"app.py": "modified", "util.py": "modified"})
    from untitled3000.ui import diffview

    assert diffview.active_tab(sc.u3k) is diff.tab or pump(
        lambda: diffview.active_tab(sc.u3k) is diff.tab, 5
    )
    before = (sc.disk("app.py"), sc.disk("util.py"))
    for command in ("agent.revert_file", "agent.accept_file"):
        sc.u3k.run_command(command)
    sc.u3k.run_command("agent.revert_hunk")
    pump(lambda: False, 1)  # let anything that was queued run
    assert (sc.disk("app.py"), sc.disk("util.py")) == before
    sc.wait_listed({"app.py": "modified", "util.py": "modified"})  # nothing was accepted
