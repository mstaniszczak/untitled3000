"""The agent changes review in a real window (``gui``): the pane is registered, hidden and
lazy, the commands and context keys exist, the hooks are attached to the terminal and the
bridge, and a manual checkpoint + a changed file show up in the pane's model."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.ui.conftest import pump

pytestmark = pytest.mark.needs_webview


def test_pane_is_registered_hidden_and_does_nothing(u3k: Any) -> None:
    rv = u3k.ext.get("agent_changes")
    assert not u3k.panes.is_shown("agent_changes")
    assert not rv.pane.page.built
    assert u3k.app._agent_changes is None  # the store is not created for nothing
    keys = u3k.context_keys()
    assert keys["agent_changes_pane"] is False and keys["agent_diff"] is False
    assert keys["agent_has_changes"] is False
    for cid in (
        "agent.new_checkpoint",
        "agent.show_changes",
        "agent.open_diff",
        "agent.accept_file",
        "agent.revert_file",
        "agent.accept_all",
        "agent.revert_all",
        "agent.accept_hunk",
        "agent.revert_hunk",
    ):
        assert u3k.app.registry.get(cid) is not None, cid


def test_hooks_attach_to_the_terminal_and_the_bridge(u3k: Any) -> None:
    hooks = u3k.ext.get("agent_hooks")
    assert pump(lambda: u3k.ext.get("terminal").before_prompt == hooks.before_prompt, 5)
    assert hooks.open_diff in u3k.ext.get("claude_bridge").open_diff_listeners


def test_manual_checkpoint_then_a_change_is_listed(u3k: Any, tmp_path: Path) -> None:
    from tests.ui.conftest import wait_project

    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    u3k.open_folder(tmp_path)
    wait_project(u3k)
    u3k.run_command("agent.show_changes")
    assert u3k.panes.is_shown("agent_changes")
    rv = u3k.ext.get("agent_changes")
    u3k.run_command("agent.new_checkpoint")
    assert pump(lambda: rv.model.checkpoint is not None, 15)
    (tmp_path / "a.txt").write_text("two\n", encoding="utf-8")
    u3k.app.agent_changes.note_changed(tmp_path, tmp_path / "a.txt")
    rv.refresh_now()
    assert pump(lambda: [r.rel for r in rv.model.rows] == ["a.txt"], 15)
    assert u3k.context_keys()["agent_has_changes"] is True


def test_an_unwatched_project_is_scanned_when_the_pane_refreshes(
    u3k: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A project whose tree sends no events (as on WSL / a network share): the refresh
    finds the changed file by its modification time and lists it."""
    import time

    from tests.ui.conftest import wait_project

    proj = tmp_path / "proj"  # not tmp_path: the test profile (U3K_HOME) lives there
    proj.mkdir()
    (proj / "a.txt").write_text("one\n", encoding="utf-8")
    u3k.open_folder(proj)
    wait_project(u3k)
    idx = u3k.app.index_of(proj)
    assert pump(lambda: idx.watch_started, 15)
    monkeypatch.setattr(type(idx), "tree_watched", property(lambda _self: False))
    hooks = u3k.ext.get("agent_hooks")
    monkeypatch.setattr(idx, "listeners", [])  # no tree events reach the review
    monkeypatch.setattr(hooks, "watch", lambda _root: None)
    monkeypatch.setattr(hooks, "connected", lambda _root: True)  # a Claude Code session
    u3k.run_command("agent.show_changes")
    rv = u3k.ext.get("agent_changes")
    u3k.run_command("agent.new_checkpoint")
    assert pump(lambda: rv.model.checkpoint is not None, 15)
    time.sleep(0.2)  # past the slack of the local clock
    (proj / "a.txt").write_text("two\n", encoding="utf-8")
    rv.refresh_now()
    assert pump(lambda: [r.rel for r in rv.model.rows] == ["a.txt"], 15)
    assert not rv.model.scan_incomplete


OLD = "".join(f"line {i}\n" for i in range(1, 31))
NEW = OLD.replace("line 3\n", "THREE\n").replace("line 25\n", "TWENTYFIVE\n")


def _row(tab: Any, text: str) -> int:
    return next(i for i, r in enumerate(tab.controller.doc.rows) if r.text == text)


def _agent_diff(u3k: Any, tmp_path: Path) -> tuple[Any, Any, Path]:
    """A project whose ``a.py`` changed on disk after a checkpoint, and its agent diff tab."""
    from tests.ui.conftest import wait_project
    from untitled3000.ui import diffview

    proj = tmp_path / "proj"  # not tmp_path: the test profile (U3K_HOME) lives there
    proj.mkdir()
    f = proj / "a.py"
    f.write_text(OLD, encoding="utf-8", newline="")
    u3k.open_folder(proj)
    wait_project(u3k)
    rv = u3k.ext.get("agent_changes")
    u3k.run_command("agent.show_changes")
    u3k.run_command("agent.new_checkpoint")
    assert pump(lambda: rv.model.checkpoint is not None, 15)
    # what Claude Code's PreToolUse hook does: the content is kept before the write
    store = u3k.app.agent_changes
    kept = u3k.app.runtime.submit(store.capture_before_write(proj, f))
    assert pump(kept.done, 15) and kept.result() is True
    f.write_text(NEW, encoding="utf-8", newline="")  # the agent's write
    store.note_changed(proj, f)
    rv.refresh_now()
    assert pump(lambda: [r.rel for r in rv.model.rows] == ["a.py"], 15)
    rv.open_diff(str(f))
    assert pump(lambda: diffview.active_tab(u3k) is not None, 15)
    tab = diffview.active_tab(u3k)
    assert tab is not None
    assert pump(lambda: tab.controller.doc is not None and tab.controller.inits > 0, 15)
    assert tab.controller.caps["undo"] is True
    return rv, tab, f


def _text_now(f: Path) -> str | None:
    """The file's text, None while it cannot be opened: on Windows a file being replaced
    (the editor's atomic write: temp file + ``os.replace``) refuses to open for a moment."""
    try:
        return f.read_text(encoding="utf-8")
    except PermissionError:
        return None


def test_revert_hunk_of_a_file_that_is_not_open_writes_the_file(u3k: Any, tmp_path: Path) -> None:
    """Marcin, 2026-12-07: the hunk was reverted "nowhere" — the file stayed as the agent
    left it. A file without a tab is written on disk, and no tab is opened for it."""
    from untitled3000.ui.history.actions import find_open_view

    rv, tab, f = _agent_diff(u3k, tmp_path)
    assert find_open_view(u3k, f) is None
    tab.controller.cursor = _row(tab, "THREE")
    assert u3k.run_command("agent.revert_hunk")
    want = OLD.replace("line 25\n", "TWENTYFIVE\n")  # the other hunk stays
    assert pump(lambda: _text_now(f) == want, 15)
    assert pump(lambda: tab.controller.busy is False, 15)
    assert find_open_view(u3k, f) is None  # nothing opened behind the diff
    # the diff follows the file: one hunk left
    assert pump(
        lambda: (
            tab.controller.doc is not None
            and not any(r.text == "THREE" for r in tab.controller.doc.rows)
            and any(r.text == "TWENTYFIVE" for r in tab.controller.doc.rows)
        ),
        15,
    )
    # the second hunk: the file is the checkpoint's again and leaves the list
    tab.controller.cursor = _row(tab, "TWENTYFIVE")
    assert u3k.run_command("agent.revert_hunk")
    assert pump(lambda: _text_now(f) == OLD, 15)
    assert pump(lambda: rv.model.rows == [], 15)


def test_revert_hunk_of_an_open_file_changes_its_tab_only(u3k: Any, tmp_path: Path) -> None:
    _rv, tab, f = _agent_diff(u3k, tmp_path)
    opened: list[Any] = []
    u3k.open_file(f, then=opened.append, focus=False, select=False)
    assert pump(lambda: bool(opened), 15)
    view = opened[0]
    tab.controller.cursor = _row(tab, "THREE")
    tab.controller.apply_selection("undo")  # the command needs the diff tab in front
    want = OLD.replace("line 25\n", "TWENTYFIVE\n")
    assert pump(lambda: view.get_text() == want, 15)
    assert view.dirty and f.read_text(encoding="utf-8") == NEW  # not saved
    view.Undo()
    assert view.get_text() == NEW  # one undo step
    assert pump(lambda: tab.controller.busy is False, 15)


def test_revert_all_after_a_hunk_was_reverted_in_the_open_tab(u3k: Any, tmp_path: Path) -> None:
    """Marcin, 2026-12-07: "Revert all does nothing" — the file's tab had an unsaved hunk
    revert, and a tab with unsaved edits was refused. The revert goes into that tab (one
    undo step, not saved); once the tab has the checkpoint's text the row says so."""

    rv, tab, f = _agent_diff(u3k, tmp_path)
    opened: list[Any] = []
    u3k.open_file(f, then=opened.append, focus=False, select=False)
    assert pump(lambda: bool(opened), 15)
    view = opened[0]
    tab.controller.cursor = _row(tab, "THREE")
    tab.controller.apply_selection("undo")
    assert pump(lambda: view.get_text() == OLD.replace("line 25\n", "TWENTYFIVE\n"), 15)
    assert pump(lambda: tab.controller.busy is False, 15)
    assert view.dirty
    rv.run_action("revert_all")
    assert pump(lambda: view.get_text() == OLD, 15)
    assert pump(lambda: rv.model.busy == "", 15)
    assert view.dirty and f.read_text(encoding="utf-8") == NEW  # in the tab, not saved
    assert rv.model.failures == {}
    view.Undo()
    assert view.get_text() == OLD.replace("line 25\n", "TWENTYFIVE\n")  # one undo step
    view.Redo()
    # again: nothing is left to change in the tab — only saving it is missing
    assert pump(lambda: [r.rel for r in rv.model.rows] == ["a.py"], 15)
    rv.run_action("revert_all")
    # the tab is saved (the row drops once the save is listed)
    assert pump(lambda: f.read_text(encoding="utf-8") == OLD, 15)
    assert pump(lambda: rv.model.busy == "" and not view.dirty, 15)
    assert rv.model.failures == {}


@pytest.mark.gui
def test_closing_the_window_releases_the_thread_store_subscription(u3k: Any) -> None:
    rv = u3k.ext.get("agent_changes")
    store = u3k.app.review_threads  # the app-wide store outlives the window
    rv.push()
    assert any(
        getattr(f, "__self__", None) is rv
        for f in store._listeners  # pyright: ignore[reportPrivateUsage]
    )
    for w in list(u3k.app.windows):
        w.Close(force=True)
    pump(lambda: False, timeout=0.1)
    assert not any(
        getattr(f, "__self__", None) is rv
        for f in store._listeners  # pyright: ignore[reportPrivateUsage]
    )
