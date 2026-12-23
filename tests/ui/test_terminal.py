"""The integrated terminal in a real window: the pane, xterm.js in the web view, real
processes (Python one-liners), several terminals, the profile picker, parking / resuming a
project with a live terminal, the close warning, the Claude Code target and the
PromptSink with a fake PTY."""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.ui.conftest import pump, wait_project
from untitled3000.core.claude_target import TargetRegistry
from untitled3000.core.paths import normalize_path
from untitled3000.core.settings import parse_settings_object
from untitled3000.services.terminal.prompt import PASTE_END, PASTE_START

pytestmark = pytest.mark.needs_webview

PY = sys.executable
ECHO = (
    "import sys\n"
    "print('ready', flush=True)\n"
    "for line in sys.stdin:\n"
    "    print('echo:' + line.strip(), flush=True)\n"
)


def _settings(frame: Any, extra: dict[str, Any] | None = None) -> None:
    """Test profiles (Python instead of real shells), never the real claude."""
    data: dict[str, Any] = {
        "terminal": {
            "default_profile": "py",
            "start_on_show": False,
            "close_on_exit": "never",
            "profiles": {
                "py": {"name": "Py", "command": [PY], "args": ["-c", ECHO]},
                "once": {"name": "Once", "command": [PY], "args": ["-c", "print('bye')"]},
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
    if extra:
        data["terminal"].update(extra)
    # the stand-in for Claude Code is Python and posts no hooks: no ``--settings`` argument
    # of the agent changes review for it (the scenario tests have a stand-in that reads it)
    data["agent_changes"] = {"cli_hooks": False}
    frame.app.settings.set_layer("user", parse_settings_object(data))


@pytest.fixture
def term(u3k: Any) -> Any:
    _settings(u3k)
    u3k.SetSize((1400, 900))
    return u3k.ext.get("terminal")


def started(t: Any, timeout: float = 15.0) -> None:
    assert pump(lambda: t.process is not None and "ready" in t.process.transcript, timeout), (
        t.state,
        t.error,
    )


def _screen(term: Any, tid: str) -> list[str]:
    """The xterm.js screen of a terminal, read back through a page → host message."""
    got: list[dict[str, Any]] = []
    orig = term.page_screen
    term.page_screen = lambda i, msg: got.append(msg) if i == tid else orig(i, msg)
    try:
        term.view.call("report", tid)
        assert pump(lambda: bool(got), timeout=5)
    finally:
        term.page_screen = orig
    return got[-1]["lines"]


def test_pane_is_registered_and_lazy(u3k: Any) -> None:
    term = u3k.ext.get("terminal")
    assert not u3k.panes.is_shown("terminal")
    assert term.view is None  # no web view until the first terminal
    assert isinstance(u3k.ext.get("claude_targets"), TargetRegistry)
    bar = u3k.GetMenuBar()
    labels = [bar.GetMenuLabelText(i) for i in range(bar.GetMenuCount())]
    assert "Terminal" in labels
    assert u3k.context_keys()["terminal_focus"] is False


def test_terminal_runs_a_python_one_liner_and_the_view_shows_it(term: Any, u3k: Any) -> None:
    u3k.run_command("terminal.toggle")
    assert u3k.panes.is_shown("terminal")
    t: Any = term.current()
    assert t is not None
    started(t)
    assert t.profile.id == "py" and t.target.kind in ("windows", "posix")
    term.page_input(t.id, "hello terminal\r")
    assert pump(lambda: "echo:hello terminal" in t.process.transcript, timeout=10)
    assert pump(lambda: any("echo:hello terminal" in ln for ln in _screen(term, t.id)), timeout=5)
    assert t.size is not None and t.process.cols == t.size[0]
    # the strip shows it
    assert [it.id for it in term.pane.strip.items] == [t.id]


def test_several_terminals_and_kill(term: Any, u3k: Any) -> None:
    a = term.new_terminal("py")
    b = term.new_terminal("py")
    started(a)
    started(b)
    assert [it.id for it in term.pane.strip.items] == [a.id, b.id]
    assert term.current() is b
    term.select(a.id)
    assert term.current() is a
    u3k.run_command("terminal.kill")
    assert pump(lambda: a.state == "exited", timeout=10)
    assert b.state == "running"
    assert [it.running for it in term.pane.strip.items] == [False, True]
    u3k.run_command("terminal.kill")  # an exited terminal is closed
    assert [it.id for it in term.pane.strip.items] == [b.id]
    u3k.run_command("terminal.clear")


def test_exit_code_and_close_on_exit(term: Any, u3k: Any) -> None:
    t = term.new_terminal("once")
    assert pump(lambda: t.state == "exited", timeout=15)
    assert t.exit_code == 0 and "bye" in t.process.transcript
    assert t.id in term.terminals  # close_on_exit "never" in these tests
    _settings(u3k, {"close_on_exit": "clean"})
    t2 = term.new_terminal("once")
    assert pump(lambda: t2.id not in term.terminals, timeout=15)


def test_missing_program_fails_readably(term: Any, u3k: Any) -> None:
    _settings(u3k)
    raw = {"terminal": {"profiles": {"nope": {"name": "Nope", "command": ["no-such-u3k-x"]}}}}
    layer = u3k.app.settings.layer("user")
    from untitled3000.core.settings import deep_merge

    merged = deep_merge(deep_merge({}, layer.general), raw)
    u3k.app.settings.set_layer("user", parse_settings_object(merged))
    t = term.new_terminal("nope")
    assert pump(lambda: t.state == "failed", timeout=10)
    assert "not found" in (t.error or "")


def test_profile_resolver_builds_the_command_of_a_compose_profile(term: Any, u3k: Any) -> None:
    from untitled3000.core.terminal_profiles import ComposeLaunch

    _settings(u3k)
    raw = {"terminal": {"profiles": {"dock": {"name": "Dock", "kind": "compose"}}}}
    layer = u3k.app.settings.layer("user")
    from untitled3000.core.settings import deep_merge

    u3k.app.settings.set_layer(
        "user", parse_settings_object(deep_merge(deep_merge({}, layer.general), raw))
    )
    # without a resolver a compose profile cannot start (the Docker subsystem's set aside)
    term._resolvers.clear()
    t0 = term.new_terminal("dock")
    assert pump(lambda: t0.state == "failed", timeout=10)
    assert "Docker" in (t0.error or "")

    seen: list[tuple[Any, ...]] = []

    async def resolve(profile: Any, root: Any, folder: Any, options: dict[str, Any]) -> Any:
        seen.append((profile.id, options))
        if options.get("fail"):
            raise RuntimeError("docker compose config failed: no engine")
        script = "print('ready', flush=True); print('in-container', flush=True)"
        return ComposeLaunch("web", ("-c", script), program=PY, title="web (compose)")

    sub = term.add_profile_resolver("compose", resolve)
    with pytest.raises(ValueError):
        term.add_profile_resolver("compose", resolve)
    t = term.new_terminal("dock", close_on_exit="never", options={"service": "web"})
    assert pump(lambda: t.state == "exited", timeout=15), (t.state, t.error)
    assert "in-container" in t.process.transcript and t.exit_code == 0
    assert t.label == "web (compose)" and t.id in term.terminals  # kept: close_on_exit never
    assert seen == [("dock", {"service": "web"})]
    bad = term.new_terminal("dock", options={"fail": True})
    assert pump(lambda: bad.state == "failed", timeout=10)
    assert "no engine" in (bad.error or "")
    titled = term.new_terminal("once", title="Custom")
    assert titled.label == "Custom"
    sub.dispose()


def test_profile_picker(term: Any, u3k: Any) -> None:
    u3k.run_command("terminal.new")
    panel = u3k.palette
    assert pump(lambda: panel is not None and panel.IsShown())
    names = [it.text for it in panel.items]
    assert names == ["Py", "Once", "Fake Claude"]
    panel.input.SetValue("Once")
    assert pump(lambda: bool(panel.results) and panel.results[0][0].payload == "once")
    panel._accept()
    assert pump(lambda: any(t.profile and t.profile.id == "once" for t in term.terminals.values()))


def _plain(t: Any) -> str:
    """The transcript without the quotes a Windows batch file's ``%*`` shows around arguments."""
    return str(t.process.transcript).replace('"', "")


def _stand_in_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *tools: str) -> None:
    """``npm`` / ``composer`` stand-ins on ``PATH`` that print their arguments and folder."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in tools:
        if sys.platform == "win32":
            (bin_dir / f"{tool}.cmd").write_text(f"@echo off\r\necho {tool} got: %* in %CD%\r\n")
        else:
            exe = bin_dir / tool
            exe.write_text(f'#!/bin/sh\necho "{tool} got: $* in $(pwd)"\n', "utf-8")
            exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_run_project_script_starts_the_package_manager(
    term: Any, u3k: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "web"
    (root / "assets" / "js").mkdir(parents=True)
    (root / "assets" / "package.json").write_text(
        '{"scripts": {"build": "encore production", "dev": "encore dev --watch"}}', "utf-8"
    )
    (root / "composer.json").write_text(
        '{"scripts": {"post-install-cmd": ["@auto-scripts"], "lint": "phpstan analyse"}}', "utf-8"
    )
    page = root / "assets" / "js" / "app.js"
    page.write_text("//\n", "utf-8")
    _stand_in_tools(tmp_path, monkeypatch, "npm", "composer")
    u3k.workspace.load(root)
    wait_project(u3k)
    u3k.open_file(page)
    assert pump(lambda: (v := u3k.active_view()) is not None and v.buffer.path == page)

    u3k.run_command("terminal.run_script")  # reads the manifests off the GUI thread
    assert pump(lambda: u3k.palette is not None and u3k.palette.IsShown(), timeout=10)
    panel = u3k.palette
    # the package.json nearest to the open file, then the project's composer.json
    assert [it.text for it in panel.items] == [
        "npm run build",
        "npm run dev",
        "composer run-script lint",  # Composer's own event hooks are not offered
    ]
    assert panel.items[0].detail == "encore production"
    panel._accept()
    assert pump(lambda: term.current() is not None)
    t: Any = term.current()
    assert pump(lambda: t.state == "exited", timeout=15), (t.state, t.error)
    # it ran in the folder of the package.json, in the terminal's profile environment
    assert f"npm got: run build in {normalize_path(root / 'assets')}" in _plain(t)
    assert t.label == "npm run build" and t.id in term.terminals  # the output is kept

    u3k.run_command("terminal.run_script", {"name": "lint"})
    assert pump(lambda: term.current() is not t)
    t2: Any = term.current()
    assert pump(lambda: t2.state == "exited", timeout=15), (t2.state, t2.error)
    assert "composer got: run-script lint" in _plain(t2)
    assert f"in {normalize_path(root)}" in _plain(t2)

    count = len(term.terminals)
    said: list[str] = []
    monkeypatch.setattr(u3k, "set_status_message", lambda text, *a, **k: said.append(text))
    u3k.run_command("terminal.run_script", {"name": "nope"})
    assert pump(lambda: bool(said))
    assert said == ["No project script 'nope'"] and len(term.terminals) == count


def test_run_project_script_reports_a_broken_manifest(
    term: Any, u3k: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "broken"
    root.mkdir()
    (root / "package.json").write_text("{not json", "utf-8")
    u3k.workspace.load(root)
    wait_project(u3k)
    said: list[str] = []
    monkeypatch.setattr(u3k, "set_status_message", lambda text, *a, **k: said.append(text))
    u3k.run_command("terminal.run_script")
    assert pump(lambda: bool(said))
    assert said[0].startswith("Run Project Script: package.json: not valid JSON")
    assert not term.terminals


def test_run_project_script_asks_before_running_project_code(
    term: Any, u3k: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.ui import dialogs

    root = tmp_path / "web"
    root.mkdir()
    (root / "package.json").write_text('{"scripts": {"build": "x"}}', "utf-8")
    _stand_in_tools(tmp_path, monkeypatch, "npm")
    u3k.workspace.load(root)
    wait_project(u3k)
    u3k.app.trust.store.untrust(root)
    asked: list[Any] = []
    said: list[str] = []
    monkeypatch.setattr(u3k, "set_status_message", lambda text, *a, **k: said.append(text))
    monkeypatch.setattr(dialogs, "ask_trust_folder", lambda *a, **k: asked.append(a) and False)
    u3k.run_command("terminal.run_script", {"name": "build"})
    assert len(asked) == 1 and not term.terminals  # declined: nothing started
    assert said and "not trusted" in said[-1]

    monkeypatch.setattr(dialogs, "ask_trust_folder", lambda *a, **k: True)
    u3k.run_command("terminal.run_script", {"name": "build"})
    assert pump(lambda: term.current() is not None)
    t: Any = term.current()
    assert pump(lambda: t.state == "exited", timeout=15), (t.state, t.error)
    assert "npm got: run build" in _plain(t)


def test_run_project_script_after_the_project_changed_runs_nothing(
    term: Any, u3k: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "web"
    root.mkdir()
    (root / "package.json").write_text('{"scripts": {"build": "x"}}', "utf-8")
    _stand_in_tools(tmp_path, monkeypatch, "npm")
    u3k.workspace.load(root)
    wait_project(u3k)
    u3k.run_command("terminal.run_script")
    assert pump(lambda: u3k.palette is not None and u3k.palette.IsShown(), timeout=10)
    panel = u3k.palette
    u3k.app.trust.store.untrust(root)  # while the picker is open
    said: list[str] = []
    monkeypatch.setattr(u3k, "set_status_message", lambda text, *a, **k: said.append(text))
    panel._accept()
    assert pump(lambda: bool(said))
    assert not term.terminals
    assert said == ["Run Project Script: the project changed - nothing was run"]


def test_run_project_script_names_with_shell_characters_arrive_intact(
    term: Any, u3k: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "web"
    root.mkdir()
    names = ["a&b", "%PATH%", "x|y", "p q", "c^d", "$(id)"]
    (root / "package.json").write_text(json.dumps({"scripts": {n: "x" for n in names}}), "utf-8")
    _stand_in_tools(tmp_path, monkeypatch, "npm")
    u3k.workspace.load(root)
    wait_project(u3k)
    for name in names:
        before = set(term.terminals)
        u3k.run_command("terminal.run_script", {"name": name})
        assert pump(lambda before=before: set(term.terminals) != before, timeout=10), name
        t: Any = term.current()
        assert pump(lambda t=t: t.state == "exited", timeout=15), (name, t.state, t.error)
        out = _plain(t)
        assert f"got: run {name}" in out, (name, out)  # one argument, never run as a shell line
        assert "uid=" not in out


def test_park_and_resume_keep_the_process_alive(term: Any, u3k: Any, tmp_path: Path) -> None:
    a, b = tmp_path / "pa", tmp_path / "pb"
    a.mkdir()
    b.mkdir()
    u3k.app.settings.set_layer(
        "user",
        parse_settings_object(
            {**u3k.app.settings.layer("user").general, "projects": {"keep_warm": 0}}
        ),
    )
    u3k.workspace.load(a)
    wait_project(u3k)
    t = term.new_terminal()
    started(t)
    assert t.root == normalize_path(a)
    assert t.process.cwd and Path(t.process.cwd) == normalize_path(a)
    assert term.has_live_process(normalize_path(a))
    u3k.workspace.switch(b)
    wait_project(u3k)
    assert [ws.root for ws in u3k.workspace.warm.values()] == [normalize_path(a)]  # pinned
    assert term.pane.strip.items == []  # b has no terminals
    term.page_input(t.id, "while parked\r")  # output keeps arriving while parked
    assert pump(lambda: "echo:while parked" in t.process.transcript, timeout=10)
    assert t.state == "running"
    # the switcher marks the project
    assert term.project_badge(normalize_path(a)) == "● 1 terminal running"
    u3k.workspace.switch(a)
    wait_project(u3k)
    assert [it.id for it in term.pane.strip.items] == [t.id]
    assert pump(lambda: any("echo:while parked" in ln for ln in _screen(term, t.id)), timeout=5)


def test_close_warning_while_claude_runs(term: Any, u3k: Any, answers: Any) -> None:
    t = term.new_terminal("fakeclaude")
    started(t)
    assert t.is_claude
    target = u3k.ext.get("claude_targets").get(t.id)
    assert target is not None and target.pid == t.process.pid
    assert term.running_claude() == ["Claude Code is running in the scratch window"]
    answers.confirms = [False]
    u3k.Close()
    pump(lambda: False, timeout=0.05)
    assert u3k and u3k in u3k.app.windows
    assert "Claude Code is running" in answers.calls[0][1]
    assert t.state == "running"
    pid_proc = t.process
    answers.confirms = [True]
    u3k.Close()
    assert pump(lambda: not u3k)
    assert pump(lambda: pid_proc.state == "exited", timeout=10)


def test_launch_hook_runs_before_claude_starts(term: Any, u3k: Any) -> None:
    from untitled3000.core.claude_target import BridgeEndpoint

    calls: list[Any] = []
    targets = u3k.ext.get("claude_targets")

    def hook(target: Any, proceed: Any) -> None:
        calls.append(target)
        targets.update(target.with_bridge(BridgeEndpoint(45678, "tok"), None))
        u3k.app.dispatcher.call_later(0.3, proceed)

    term.add_launch_hook(hook)
    t: Any = term.start_claude()
    assert pump(lambda: bool(calls), timeout=10)
    assert t.process is None  # waits for proceed()
    started(t)
    proc: Any = t.process
    assert proc.env["CLAUDE_CODE_SSE_PORT"] == "45678"
    assert "tok" not in str(proc.env)
    term.kill(t)
    assert pump(lambda: targets.get(t.id) is None, timeout=10)


def test_claude_config_dir_from_settings_and_the_project(
    term: Any, u3k: Any, tmp_path: Path
) -> None:
    root = tmp_path / "proj"
    (root / ".untitled").mkdir(parents=True)
    u3k.workspace.load(root)
    wait_project(u3k)
    _settings(u3k)
    layer = u3k.app.settings.layer("user").general
    u3k.app.settings.set_layer(
        "user", parse_settings_object({**layer, "claude": {"config_dir": "~/.claude-cp"}})
    )
    t = term.start_claude()
    started(t)
    assert t.process.env["CLAUDE_CONFIG_DIR"] == str(Path.home() / ".claude-cp")
    # the tab's tool tip says which folder (login) this Claude Code uses, as configured
    assert term.tooltip(t) == "Claude Code · config: ~/.claude-cp"
    assert pump(lambda: any(it.tooltip == term.tooltip(t) for it in term.pane.strip.items))
    reg = u3k.ext.get("claude_targets")
    assert reg.get(t.id).config_dir == "~/.claude-cp"
    term.kill(t)
    # the project's .untitled/project.json wins
    (root / ".untitled" / "project.json").write_text(
        '{"claude": {"config_dir": "~/.claude-prv"}}', encoding="utf-8"
    )
    t2 = term.start_claude()
    started(t2)
    assert t2.process.env["CLAUDE_CONFIG_DIR"] == str(Path.home() / ".claude-prv")
    term.kill(t2)
    # a shell terminal is left alone
    t3 = term.new_terminal("py")
    started(t3)
    assert t3.process.env.get("CLAUDE_CONFIG_DIR") == os.environ.get("CLAUDE_CONFIG_DIR")
    assert term.tooltip(t3) == ""
    term.kill(t3)


def test_claude_tab_tooltip_without_a_config_dir(
    term: Any, u3k: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    u3k.workspace.load(root)
    wait_project(u3k)
    _settings(u3k)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    t = term.start_claude()
    started(t)
    assert term.tooltip(t) == "Claude Code · config: default (~/.claude)"
    term.kill(t)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cc"))  # the editor's own
    t2 = term.start_claude()
    started(t2)
    assert term.tooltip(t2) == f"Claude Code · config: {tmp_path / 'cc'} (inherited)"
    term.kill(t2)


def test_tab_strip_shows_the_tooltip_of_the_tab_under_the_mouse(term: Any) -> None:
    from untitled3000.ui.terminal.pane import TabItem

    strip = term.pane.strip
    strip.set_items(
        [TabItem("a", "t1", True, True, "Claude Code · config: x"), TabItem("b", "t2", True)],
        "a",
    )
    import wx

    strip._rects = [(wx.Rect(0, 0, 50, 20), "tab", "a"), (wx.Rect(60, 0, 50, 20), "tab", "b")]
    assert strip.tooltip_at(wx.Point(10, 5)) == "Claude Code · config: x"
    assert strip.tooltip_at(wx.Point(70, 5)) == ""
    assert strip.tooltip_at(wx.Point(55, 5)) == ""
    strip._show_tip("Claude Code · config: x")
    assert strip.GetToolTipText() == "Claude Code · config: x"
    strip._show_tip("")
    assert strip.GetToolTipText() == ""


# == PromptSink with a fake PTY ==============================================================
class FakePty:
    """A PTY whose output the test scripts and whose input it records."""

    def __init__(self) -> None:
        self.pid = 4242
        self.writes: list[str] = []
        self._out: list[str | None] = []
        self._cv = threading.Condition()

    def emit(self, text: str | None) -> None:
        with self._cv:
            self._out.append(text)
            self._cv.notify()

    def read(self) -> str | None:
        with self._cv:
            while not self._out:
                self._cv.wait()
            return self._out.pop(0)

    def write(self, data: str) -> None:
        self.writes.append(data)

    def resize(self, cols: int, rows: int) -> None:
        pass

    def alive(self) -> bool:
        return True

    def exit_code(self) -> int | None:
        return 0

    def kill(self) -> None:
        self.emit(None)

    def close(self) -> None:
        pass


RULE = "\u2500" * 10
IDLE = {"lines": ["", RULE, '> Try "x"', RULE], "solid": ["", RULE, ">", RULE]}
TYPED = {"lines": ["", RULE, "> my own text", RULE], "solid": ["", RULE, "> my own text", RULE]}
DIALOG = {"lines": [" Do you trust this folder?", " \u276f 1. Yes", "   2. No"], "solid": []}


def _fake_claude(term: Any, u3k: Any, monkeypatch: Any) -> tuple[Any, Any, Any, list[float]]:
    fake = FakePty()
    monkeypatch.setattr(term, "spawner", lambda: lambda *a, **kw: fake)
    now = [100.0]
    term.clock = lambda: now[0]
    t = term.start_claude()
    assert pump(lambda: t.state == "running" and t.process.state == "running", timeout=10)
    # the tests stage the screen reports themselves (page_screen). The real page reports too -
    # on the app's "report" call and by itself once the output settles (quiet_ms) - at a time
    # of its own (slow in WKWebView) and with a screen only the fake output drew, which reads
    # as "no prompt" / a dialog. Reports from the page carry a cursor row, staged ones do not.
    view = term.view
    real_call = view.call
    monkeypatch.setattr(view, "call", lambda fn, *a: None if fn == "report" else real_call(fn, *a))
    staged_screen = term.page_screen
    monkeypatch.setattr(
        term,
        "page_screen",
        lambda tid, msg: None if "cursor" in msg else staged_screen(tid, msg),
    )
    target = u3k.ext.get("claude_targets").get(t.id)
    return fake, t, target, now


def test_prompt_sink_waits_for_an_idle_prompt(term: Any, u3k: Any, monkeypatch: Any) -> None:
    fake, t, target, now = _fake_claude(term, u3k, monkeypatch)
    assert target.pid == 4242
    events: list[Any] = []
    term.on_prompt_event(events.append)
    fake.emit("\x1b[?2004h\u273b Working\u2026 (esc to interrupt)\r\n")
    assert pump(lambda: t.modes.bracketed_paste, timeout=5)
    r = term.send_when_idle(target, "Explain foo\n")
    assert r.status == "queued" and r.reason == "Claude Code is printing output"
    assert [w.text for w in term.waiting_prompts()] == ["Explain foo\n"]
    assert term.send_when_idle(target, "x", queue=False).status == "refused"
    now[0] += 5  # quiet now; the screen still says it is busy
    term.page_screen(t.id, {"lines": ["esc to interrupt", *IDLE["lines"]], "seen": t.seq})
    assert fake.writes == []
    term.page_screen(t.id, {**IDLE, "seen": t.seq})
    first = f"{PASTE_START}Explain foo{PASTE_END}"
    assert pump(lambda: fake.writes == [first, "\r"], timeout=3), fake.writes  # + Enter
    assert [e.kind for e in events] == ["queued", "sent"] and term.waiting_prompts() == []
    # right after typing, the next prompt waits (Claude Code is about to work)
    r = term.send_when_idle(target, "second")
    assert r.status == "queued" and r.reason == "Claude Code is taking the last prompt"
    # a newer prompt replaces the waiting one — never a stack of hidden prompts
    r = term.send_when_idle(target, "third")
    assert r.status == "queued" and r.replaced
    assert [w.text for w in term.waiting_prompts()] == ["third"]
    assert events[-2].kind == "dropped" and events[-1].kind == "queued"
    now[0] += 5
    term.page_screen(t.id, {**IDLE, "seen": t.seq})
    third = f"{PASTE_START}third{PASTE_END}"
    assert pump(lambda: fake.writes[-1] == third, timeout=3), fake.writes
    assert second_never_sent(fake)
    # an ended process refuses and drops the queue
    fake.emit(None)
    assert pump(lambda: t.state == "exited", timeout=5)
    assert term.send_when_idle(target, "late").status == "refused"
    assert u3k.ext.get("claude_targets").get(t.id) is None


def second_never_sent(fake: Any) -> bool:
    return not any("second" in w for w in fake.writes)


def test_prompt_sink_input_dialogs_and_expiry(term: Any, u3k: Any, monkeypatch: Any) -> None:
    from untitled3000.services.terminal.prompt import CLEAR_INPUT

    fake, t, target, now = _fake_claude(term, u3k, monkeypatch)
    events: list[Any] = []
    term.on_prompt_event(events.append)
    fake.emit("\x1b[?2004h")
    assert pump(lambda: t.modes.bracketed_paste, timeout=5)
    now[0] += 5
    # text in Claude Code's input: never mixed with ours unless asked
    term.page_screen(t.id, {**TYPED, "seen": t.seq})
    r = term.send_when_idle(target, "hello\n")
    assert (r.status, r.draft) == ("input", "my own text") and fake.writes == []
    r = term.send_when_idle(target, "hello\n", if_input="replace")
    assert r.status == "sent"
    # Escape, Escape (0.35 s apart: "Esc again to clear"), then — once the screen shows the
    # empty input — the paste, Enter on its own
    _cleared(fake, t, term, IDLE)
    want = [*CLEAR_INPUT, f"{PASTE_START}hello{PASTE_END}", "\r"]
    assert pump(lambda: fake.writes == want, timeout=5), fake.writes
    now[0] += 5
    term.page_screen(t.id, {**TYPED, "seen": t.seq})
    assert term.send_when_idle(target, "more", if_input="append").status == "sent"
    assert pump(lambda: f"{PASTE_START} more{PASTE_END}" in fake.writes, timeout=3)
    # a dialog or the user typing: refused, not queued
    now[0] += 5
    term.page_screen(t.id, {**DIALOG, "seen": t.seq})
    r = term.send_when_idle(target, "x")
    assert r.status == "refused" and "not at its prompt" in r.reason
    term.page_screen(t.id, {**IDLE, "seen": t.seq})
    term.page_input(t.id, "a")
    r = term.send_when_idle(target, "x")
    assert r.status == "refused" and "typing" in r.reason
    # a waiting prompt whose terminal shows typed text later is dropped, not appended
    before = t.seq
    fake.emit("\u273b Working\u2026 (3s)\r\n")
    assert pump(lambda: t.seq > before, timeout=5)
    assert term.send_when_idle(target, "later").status == "queued"
    now[0] += 5
    term.page_screen(t.id, {**TYPED, "seen": t.seq})
    assert pump(lambda: events[-1].kind == "dropped", timeout=3)
    assert events[-1].reason == "Claude Code's input is not empty"
    assert not any("later" in w for w in fake.writes)
    # it expires (terminal.claude.queue_timeout_s), and can be cancelled
    before = t.seq
    fake.emit("\u273b Working\u2026 (4s)\r\n")
    assert pump(lambda: t.seq > before, timeout=5)
    assert term.send_when_idle(target, "expires").status == "queued"
    now[0] += 1000
    assert pump(lambda: events[-1].kind == "expired", timeout=3)
    assert term.waiting_prompts() == []
    before = t.seq
    fake.emit("\u273b Working\u2026 (5s)\r\n")
    assert pump(lambda: t.seq > before, timeout=5)
    assert term.send_when_idle(target, "cancel me").status == "queued"
    assert term.cancel_waiting() == 1 and events[-1].kind == "cancelled"
    assert term.cancel_waiting() == 0
    term.kill(t)


def _cleared(fake: FakePty, t: Any, term: Any, screen: dict[str, Any]) -> None:
    """The clear keys were typed: Claude Code redraws, the page reports ``screen``."""
    from untitled3000.services.terminal.prompt import CLEAR_INPUT

    assert pump(lambda: fake.writes[-len(CLEAR_INPUT) :] == list(CLEAR_INPUT), timeout=5)
    before = t.seq
    fake.emit("\x1b[2K")  # the redraw after the second Escape
    assert pump(lambda: t.seq > before, timeout=5)
    term.page_screen(t.id, {**screen, "seen": t.seq})


CHIP = {  # Claude Code 2.1.332 with the bridge: the IDE context chip, nothing typed
    "lines": ["", RULE, "\u276f [\u29c9 In views.py]", RULE],
    "solid": ["", RULE, "\u276f [\u29c9 In views.py]", RULE],
}
CHIP_TYPED = {
    "lines": ["", RULE, "\u276f [\u29c9 3 lines selected] my own text", RULE],
    "solid": ["", RULE, "\u276f [\u29c9 3 lines selected] my own text", RULE],
}
REWIND = {  # what Escape twice opens on an input without typed text
    "lines": ["", RULE, "  Rewind", "  \u276f (current)", "  Enter to continue · Esc to cancel"],
    "solid": [],
}


def test_replace_never_clears_an_input_holding_only_the_ide_chip(
    term: Any, u3k: Any, monkeypatch: Any
) -> None:
    """Escape twice on an input without typed text opens Claude Code's Rewind dialog, which
    swallowed the prompt ("Replace did not work"): the chip alone is an empty input."""
    fake, t, target, now = _fake_claude(term, u3k, monkeypatch)
    fake.emit("\x1b[?2004h")
    assert pump(lambda: t.modes.bracketed_paste, timeout=5)
    now[0] += 5
    term.page_screen(t.id, {**CHIP, "seen": t.seq})
    r = term.send_when_idle(target, "explain\n", if_input="refuse")
    assert r.status == "sent"  # not "input": nothing to ask about
    want = [f"{PASTE_START}explain{PASTE_END}", "\r"]
    assert pump(lambda: fake.writes == want, timeout=3), fake.writes
    # typed text after the chip is the draft — without the chip
    now[0] += 5
    term.page_screen(t.id, {**CHIP_TYPED, "seen": t.seq})
    r = term.send_when_idle(target, "x")
    assert (r.status, r.draft) == ("input", "my own text")
    term.kill(t)


def test_replace_checks_the_cleared_screen_before_pasting(
    term: Any, u3k: Any, monkeypatch: Any
) -> None:
    from untitled3000.services.terminal.prompt import CLEAR_INPUT

    fake, t, target, now = _fake_claude(term, u3k, monkeypatch)
    events: list[Any] = []
    term.on_prompt_event(events.append)
    fake.emit("\x1b[?2004h")
    assert pump(lambda: t.modes.bracketed_paste, timeout=5)
    # a dialog instead of the cleared input (Rewind): closed again, nothing pasted
    now[0] += 5
    term.page_screen(t.id, {**CHIP_TYPED, "seen": t.seq})
    assert term.send_when_idle(target, "first\n", if_input="replace").status == "sent"
    _cleared(fake, t, term, REWIND)
    assert pump(lambda: bool(events) and events[-1].kind == "failed", timeout=5), events
    assert "dialog" in events[-1].reason
    assert fake.writes == [*CLEAR_INPUT, "\x1b"]
    # the text stayed: never mixed with the prompt
    fake.writes.clear()
    now[0] += 5
    term.page_screen(t.id, {**CHIP_TYPED, "seen": t.seq})
    assert term.send_when_idle(target, "second\n", if_input="replace").status == "sent"
    _cleared(fake, t, term, CHIP_TYPED)
    assert pump(lambda: events[-1].reason == "Claude Code's input could not be cleared", timeout=5)
    assert fake.writes == list(CLEAR_INPUT)
    # cleared (the chip stays): pasted and submitted
    fake.writes.clear()
    now[0] += 5
    term.page_screen(t.id, {**CHIP_TYPED, "seen": t.seq})
    assert term.send_when_idle(target, "third\n", if_input="replace").status == "sent"
    _cleared(fake, t, term, CHIP)
    want = [*CLEAR_INPUT, f"{PASTE_START}third{PASTE_END}", "\r"]
    assert pump(lambda: fake.writes == want, timeout=5), fake.writes
    term.kill(t)


def test_waiting_replace_prompt_keeps_what_was_typed_while_it_waited(
    term: Any, u3k: Any, monkeypatch: Any
) -> None:
    fake, t, target, now = _fake_claude(term, u3k, monkeypatch)
    events: list[Any] = []
    term.on_prompt_event(events.append)
    fake.emit("\x1b[?2004h")
    assert pump(lambda: t.modes.bracketed_paste, timeout=5)
    busy = ["✻ Working… (esc to interrupt)"]
    # queued while busy with "my own text" in the input: that text is replaced later
    now[0] += 5
    term.page_screen(t.id, {"lines": busy + CHIP_TYPED["lines"], "seen": t.seq})
    assert term.send_when_idle(target, "later\n", if_input="replace").status == "queued"
    term.page_screen(t.id, {**CHIP_TYPED, "seen": t.seq})
    _cleared(fake, t, term, CHIP)
    assert pump(lambda: f"{PASTE_START}later{PASTE_END}" in fake.writes, timeout=5)
    assert [e.kind for e in events][-2:] == ["queued", "sent"]
    # queued with an empty input; the user typed meanwhile: dropped, the text kept
    fake.writes.clear()
    now[0] += 5
    term.page_screen(t.id, {"lines": busy + CHIP["lines"], "seen": t.seq})
    assert term.send_when_idle(target, "again\n", if_input="replace").status == "queued"
    term.page_screen(t.id, {**CHIP_TYPED, "seen": t.seq})
    assert pump(lambda: events[-1].kind == "dropped", timeout=3)
    assert events[-1].reason == "Claude Code's input is not empty" and fake.writes == []
    term.kill(t)


def test_focusing_a_claude_terminal_makes_it_active(term: Any, u3k: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(term, "spawner", lambda: lambda *a, **kw: FakePty())
    a = term.start_claude()
    b = term.start_claude()
    assert pump(lambda: a.state == "running" and b.state == "running", timeout=10)
    reg = u3k.ext.get("claude_targets")
    # start from b chosen: the real page may already have reported a focus while pumping
    # (WebView2 on Windows), and focusing an already active terminal changes nothing
    reg.set_active(b.id)
    seen: list[Any] = []
    reg.on_active_change(seen.append)
    root = reg.get(a.id).project_root
    term.page_focus(a.id, True)
    assert reg.active_for(root).terminal_id == a.id and seen
    term.select(b.id, focus=False)
    assert reg.active_for(root).terminal_id == b.id
    term.kill(b)
    assert pump(lambda: reg.get(b.id) is None, timeout=10)
    assert reg.active_for(root).terminal_id == a.id  # the one left
    term.kill(a)


def test_prompt_sink_refuses_unknown_targets(term: Any) -> None:
    from untitled3000.core.claude_target import make_target

    r = term.send_when_idle(make_target(Path.home(), "nope"), "hi")
    assert r.status == "refused"


# == links =====================================================================================
def test_file_links_are_checked_and_open_the_file(
    term: Any, u3k: Any, tmp_path: Path, monkeypatch: Any
) -> None:
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("one\ntwo\nthree\n", encoding="utf-8")
    u3k.workspace.load(root)
    wait_project(u3k)
    t = term.new_terminal("py")
    started(t)
    answers: list[tuple[Any, ...]] = []
    orig = term.view.call

    def call(fn: str, *args: Any) -> None:
        if fn == "links":
            answers.append(args)
        else:
            orig(fn, *args)

    monkeypatch.setattr(term.view, "call", call)
    line = 'Edited src/a.py:2 and missing.py:3 — see File "src/a.py", line 3'
    term.page_links(t.id, 7, line)
    assert pump(lambda: bool(answers), timeout=10)
    tid, req, items = answers[0]
    assert (tid, req) == (t.id, 7)
    path = str(normalize_path(root / "src" / "a.py"))
    assert [(i["path"], i["line"]) for i in items] == [(path, 2), (path, 3)]  # no missing.py
    assert line[items[0]["start"] : items[0]["end"]] == "src/a.py:2"
    # the second time from the cache, answered at once
    term.page_links(t.id, 8, "src/a.py:1")
    assert answers[-1][1] == 8 and answers[-1][2][0]["line"] == 1
    term.page_links(t.id, 9, "no links here")
    assert answers[-1] == (t.id, 9, [])
    # Ctrl+click → the file opens at the line
    term.page_open(path, 2, 1)
    assert pump(lambda: u3k.find_view(normalize_path(root / "src" / "a.py")) is not None)
    view = u3k.find_view(normalize_path(root / "src" / "a.py"))
    assert pump(lambda: view.LineFromPosition(view.GetCurrentPos()) == 1)
