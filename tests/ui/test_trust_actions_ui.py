"""Trusted folders, the actions behind them: F5 in an untrusted folder, Manage Trusted
Folders, and a project's Claude Code configuration folder (``ui/trust.py``)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.ui.conftest import pump, wait_project
from tests.ui.test_debug_ui import TIMEOUT, _fake_config
from untitled3000.ui import dialogs
from untitled3000.ui import trust as trust_ui


def _fake_project(tmp_path: Path) -> tuple[Path, Any]:
    """A project with a launch.json holding one configuration of the fake adapter."""
    cfg = _fake_config(tmp_path)  # registers the adapter, writes its script
    root = tmp_path / "unsafe" / "proj"
    (root / ".untitled").mkdir(parents=True)
    (root / "prog.py").write_text("x = 1\n", encoding="utf-8")
    launch = {
        "version": "0.2.0",
        "configurations": [
            {"name": "Fake", "type": "fake", "program": cfg.program, **dict(cfg.extra)}
        ],
    }
    (root / ".untitled" / "launch.json").write_text(json.dumps(launch), encoding="utf-8")
    (root / ".untitled" / "project.json").write_text(
        json.dumps({"python": "/somewhere/python"}), encoding="utf-8"
    )
    return root, cfg


@pytest.fixture
def trust_answers(u3k: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The trust question: records it, answers ``answer[0]`` (default Keep Restricted)."""
    u3k.app.trust.store.untrust(tmp_path)
    asked: list[Any] = []
    answer = [False]

    def ask(parent: Any, folder: str, reasons: list[str]) -> bool:
        asked.append((folder, reasons))
        return answer[0]

    monkeypatch.setattr(dialogs, "ask_trust_folder", ask)
    asked.append(answer)  # asked[0] is the switch; the questions follow
    return asked


def test_f5_in_an_untrusted_folder_asks_and_keep_restricted_starts_nothing(
    u3k: Any, tmp_path: Path, trust_answers: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _cfg = _fake_project(tmp_path)
    u3k.workspace.load(root)
    wait_project(u3k)
    dbg = u3k.debug
    started: list[Any] = []
    real_start = dbg.manager.start
    monkeypatch.setattr(
        dbg.manager, "start", lambda *a, **k: (started.append(a), real_start(*a, **k))[1]
    )
    errors: list[str] = []
    monkeypatch.setattr(u3k, "show_error", errors.append)
    assert not u3k.app.trust.is_trusted(root)

    pump(lambda: False, timeout=0.5)  # (the question at project open comes first, if any)
    before = len(trust_answers)
    assert u3k.run_command("debug.start", {"name": "Fake"})
    assert pump(lambda: len(trust_answers) == before + 1, timeout=10)
    folder, reasons = trust_answers[-1]
    assert Path(folder) == root and any("debug session" in r for r in reasons)
    assert pump(lambda: any("not trusted" in e for e in errors), timeout=5)
    pump(lambda: False, timeout=0.3)
    # nothing started: no session, no adapter / program / build step (manager.start is
    # where all of them begin), and the folder is still not trusted
    assert started == []
    assert not dbg.alive and dbg.sid is None and not dbg._starting
    assert not u3k.app.trust.is_trusted(root)
    assert not (root / "fake.jsonl").exists()


def test_f5_in_an_untrusted_folder_trusting_it_starts_the_session(
    u3k: Any, tmp_path: Path, trust_answers: list[Any]
) -> None:
    root, _cfg = _fake_project(tmp_path)
    u3k.workspace.load(root)
    wait_project(u3k)
    pump(lambda: False, timeout=0.5)  # (the question at project open comes first, if any)
    trust_answers[0][0] = True  # Trust
    before = len(trust_answers)
    dbg = u3k.debug
    assert u3k.run_command("debug.start", {"name": "Fake"})
    assert pump(lambda: dbg.alive or dbg.sid is not None, timeout=TIMEOUT)
    assert len(trust_answers) == before + 1  # asked once, by F5
    assert u3k.app.trust.is_trusted(root)
    dbg.stop()
    assert pump(lambda: not dbg.alive, timeout=TIMEOUT)


# -- Project: Manage Trusted Folders ---------------------------------------------------------
def _capture_panel(frame: Any, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    shown: list[Any] = []
    panel = frame.quick_panel()
    monkeypatch.setattr(
        panel,
        "show",
        lambda items, on_pick, **kw: shown.append((list(items), on_pick, kw)),
    )
    return shown


def test_manage_trusted_folders_lists_and_removes(
    u3k: Any, tmp_path: Path, trust_answers: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    app = u3k.app
    a, b = tmp_path / "a" / "proj", tmp_path / "b" / "proj"
    for p in (a, b):
        (p / ".untitled").mkdir(parents=True)
    app.trust.trust(a)
    app.trust.trust(b)
    shown = _capture_panel(u3k, monkeypatch)
    assert u3k.run_command("project.manage_trusted_folders")
    assert len(shown) == 1
    items, on_pick, _kw = shown[0]
    assert sorted(it.payload for it in items) == sorted([str(a), str(b)])
    on_pick(next(it for it in items if it.payload == str(a)))
    assert not app.trust.is_trusted(a) and not app.trust.is_trusted(a / "sub")
    assert app.trust.is_trusted(b)
    # the state file follows: wait for the background save itself (no polling of the file:
    # a reader hammering it blocks the atomic replace on Windows)
    path = app.trust.store.path
    assert path is not None

    def trusted_on_disk() -> list[str]:
        return json.loads(path.read_text("utf-8"))["trusted"]

    assert pump(lambda: app.trust.wait_saved(0.05))
    assert trusted_on_disk() == [str(b)]
    # the list now has one entry; removing the last one says so afterwards
    shown.clear()
    assert u3k.run_command("project.manage_trusted_folders")
    assert [it.payload for it in shown[0][0]] == [str(b)]
    assert u3k.run_command("project.manage_trusted_folders", {"path": str(b)})
    assert not app.trust.is_trusted(b)
    assert pump(lambda: app.trust.wait_saved(0.05))
    assert trusted_on_disk() == []
    shown.clear()
    assert u3k.run_command("project.manage_trusted_folders")
    assert shown == []  # nothing to list: a status message instead
    assert "No folder is trusted" in u3k.status.GetStatusText(0)


def test_a_failed_trust_save_is_retried_and_reported(
    u3k: Any, tmp_path: Path, trust_answers: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    app = u3k.app
    monkeypatch.setattr(trust_ui, "_SAVE_DELAY", 0.001)
    errors: list[str] = []
    monkeypatch.setattr(app, "error_sink", errors.append)
    real_save = app.trust.store.save
    calls = []

    def flaky() -> None:
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError(5, "sharing violation")
        real_save()

    monkeypatch.setattr(app.trust.store, "save", flaky)
    root = tmp_path / "flaky" / "proj"
    root.mkdir(parents=True)
    app.trust.trust(root)
    assert pump(lambda: app.trust.wait_saved(0.05))
    assert len(calls) == 3 and errors == []  # retried, then written
    assert json.loads(app.trust.store.path.read_text("utf-8"))["trusted"] == [str(root)]  # type: ignore[union-attr]

    def broken() -> None:
        raise PermissionError(5, "sharing violation")

    monkeypatch.setattr(app.trust.store, "save", broken)
    assert app.trust.untrust(root)
    assert pump(lambda: bool(errors))
    assert "Could not save the trusted folders" in errors[0]
    assert not app.trust.wait_saved(0.05)  # the failure is remembered, not swallowed


def test_trust_and_stop_trusting_flip_held_back_settings_of_the_shown_project(
    u3k: Any, tmp_path: Path, trust_answers: list[Any]
) -> None:
    app = u3k.app
    root = tmp_path / "held" / "proj"
    (root / ".untitled").mkdir(parents=True)
    rg = str(tmp_path / "bin" / "rg.exe")
    gh = str(tmp_path / "bin" / "gh.exe")
    (root / ".untitled" / "project.json").write_text(
        json.dumps({"settings": {"search.rg_path": rg, "forge": {"gh_path": gh}}}),
        encoding="utf-8",
    )
    u3k.workspace.load(root)
    wait_project(u3k)
    assert app.settings.get("search.rg_path") == "" and app.settings.get("forge.gh_path") == ""
    assert app.settings_loader.held_back == ["forge.gh_path", "search.rg_path"]
    u3k.run_command("project.trust_folder")
    assert app.settings.get("search.rg_path") == rg and app.settings.get("forge.gh_path") == gh
    assert app.settings_loader.held_back == []
    # Manage Trusted Folders removes it again: held back as before
    u3k.run_command("project.manage_trusted_folders", {"path": str(root)})
    assert app.settings.get("search.rg_path") == "" and app.settings.get("forge.gh_path") == ""
    assert app.settings_loader.held_back == ["forge.gh_path", "search.rg_path"]


# -- SEC.5: project.json "claude": {"config_dir"} ----------------------------------------------
def test_project_claude_config_dir_is_used_only_in_a_trusted_folder(
    u3k: Any, tmp_path: Path, trust_answers: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.ui.test_terminal import _settings, started

    root = tmp_path / "cc" / "proj"
    (root / ".untitled").mkdir(parents=True)
    (root / ".untitled" / "project.json").write_text(
        json.dumps({"claude": {"config_dir": "~/.claude-prv"}}), encoding="utf-8"
    )
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    _settings(u3k)
    u3k.SetSize((1400, 900))
    term = u3k.ext.get("terminal")
    u3k.workspace.load(root)
    wait_project(u3k)
    assert not u3k.app.trust.is_trusted(root)
    t = term.start_claude()
    started(t)
    assert t.process.env.get("CLAUDE_CONFIG_DIR") != str(Path.home() / ".claude-prv")
    assert "CLAUDE_CONFIG_DIR" not in t.process.env or not str(
        t.process.env["CLAUDE_CONFIG_DIR"]
    ).endswith(".claude-prv")
    term.kill(t)
    u3k.run_command("project.trust_folder")
    t2 = term.start_claude()
    started(t2)
    assert t2.process.env["CLAUDE_CONFIG_DIR"] == str(Path.home() / ".claude-prv")
    term.kill(t2)
    assert os.environ.get("CLAUDE_CONFIG_DIR") is None
