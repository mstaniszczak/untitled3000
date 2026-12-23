"""wx test fixtures: one wx.App per session, an Application with an isolated U3K_HOME.

Every test using these fixtures is a ``gui`` test (``tests/conftest.py``): ``uv run pytest``
leaves them out, ``uv run pytest -m gui`` runs them. Their windows are *quiet* (see
:func:`show`) unless ``U3K_TEST_QUIET_WINDOWS=0`` or the test is marked ``gui_focus``.
"""

from __future__ import annotations

import contextlib
import os
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import wx


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "lsp: GUI test that starts real language servers")
    config.addinivalue_line(
        "markers", "lsp_integration: tests against real language servers (deselect with -m)"
    )
    config.addinivalue_line(
        "markers", "dap_integration: tests against the real debugpy adapter (deselect with -m)"
    )
    config.addinivalue_line(
        "markers",
        "needs_webview: needs a web view runtime (WebView2 / WebKitGTK / WKWebView): skipped "
        "without one, an error instead when U3K_TEST_REQUIRE_WEBVIEW=1 (CI)",
    )


def pytest_runtest_setup(item: pytest.Item) -> None:
    if item.get_closest_marker("needs_webview") is None:
        return
    from untitled3000.ui.webview import webview_available

    if not webview_available():
        reason = "no web view runtime (WebView2 / WebKitGTK)"
        if os.environ.get("U3K_TEST_REQUIRE_WEBVIEW") == "1":
            pytest.fail(f"{reason}, but U3K_TEST_REQUIRE_WEBVIEW=1", pytrace=False)
        pytest.skip(reason)


# a "CLI" that fails at once (not logged in): GUI tests never reach the real gh / glab
NO_FORGE_CLI = [sys.executable, "-I", "-c", "import sys; sys.exit(1)"]


# -- quiet windows ---------------------------------------------------------------------------
#: ``U3K_TEST_QUIET_WINDOWS``: ``1`` = the tests' windows stay out of the way (the default on
#: Windows and macOS), ``0`` = shown like the editor shows them (the default on Linux: on a
#: bare X server an off-screen window gets no Expose events, so it never paints). On macOS
#: a plain ``Show()`` activates the window, which the tests of the active editor area do
#: not expect (a new floating window would become the active area).
QUIET_WINDOWS = os.environ.get(
    "U3K_TEST_QUIET_WINDOWS", "1" if sys.platform in ("win32", "darwin") else "0"
)
QUIET_WINDOWS_ON = QUIET_WINDOWS == "1"
_quiet = QUIET_WINDOWS_ON  # per test: off for gui_focus tests (_window_mode)


def _needs_focus(mark: pytest.Mark | None) -> bool:
    """A ``gui_focus`` mark applies here: always, or only on the ``sys.platform`` values it
    names (``@pytest.mark.gui_focus(platforms=("darwin",))``)."""
    if mark is None:
        return False
    platforms = mark.kwargs.get("platforms")
    return platforms is None or sys.platform in platforms


@pytest.fixture(autouse=True)
def _window_mode(request: pytest.FixtureRequest) -> Iterator[None]:
    global _quiet
    _quiet = QUIET_WINDOWS_ON and not _needs_focus(request.node.get_closest_marker("gui_focus"))
    yield
    _quiet = QUIET_WINDOWS_ON


def offscreen_position() -> wx.Point:
    """Below every display, at the primary display's left edge: the nearest display (whose
    DPI the window gets) stays the primary one, where Windows creates new windows, and a
    test that makes the window wider or taller only moves its far edges further away."""
    bottom = 0
    left = 0
    for i in range(wx.Display.GetCount()):
        d = wx.Display(i)
        g = d.GetGeometry()
        bottom = max(bottom, g.GetBottom())
        if d.IsPrimary():
            left = g.GetLeft()
    return wx.Point(left, bottom + 200)


def show(win: wx.TopLevelWindow, *, keep_position: bool = False) -> None:
    """Show a test's top-level window; *quiet* (``U3K_TEST_QUIET_WINDOWS=1``, not a
    ``gui_focus`` test): moved off-screen (unless ``keep_position``; its size stays), without
    a taskbar button and without activation, so it never takes the focus from the desktop.

    Dialogs the code under test opens are answered by fakes (``answers``) and never shown;
    child frames (quick panel, AUI floating panes) have the main frame as owner (no taskbar
    button) and are placed relative to it (off-screen with it)."""
    if not _quiet:
        win.Show()
        return
    if not keep_position:
        win.Move(offscreen_position())
    from untitled3000 import platform

    if not platform.hide_from_taskbar(int(win.GetHandle())):
        win.SetWindowStyleFlag(win.GetWindowStyleFlag() | wx.FRAME_NO_TASKBAR)
    win.ShowWithoutActivating()


@pytest.fixture(scope="session")
def wx_app() -> Iterator[wx.App]:
    app = wx.App(False)
    from untitled3000.ui.app import configure_wx

    configure_wx()
    yield app


@pytest.fixture
def u3k(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wx_app: wx.App,
) -> Iterator[Any]:
    from untitled3000.core.paths import default_paths
    from untitled3000.ui.app import Application
    from untitled3000.ui.commands import register_builtin_commands
    from untitled3000.ui.lsp.hub import LspHub
    from untitled3000.ui.main_frame import MainFrame

    monkeypatch.setenv("U3K_HOME", str(tmp_path / "home"))
    # Claude Code lock files of the bridge: never in the user's ~/.claude
    monkeypatch.setenv("U3K_CLAUDE_HOME", str(tmp_path / "claude-home"))
    if request.node.get_closest_marker("lsp") is None:
        # GUI tests open .py files: don't start real language servers unless asked to
        monkeypatch.setattr(LspHub, "enabled", lambda self: False)
    # the Claude Code installation check never looks at the real PATH / WSL: "found"
    # unless a test says otherwise (the claude_install fixture)
    from untitled3000.services import claude_install

    monkeypatch.setattr(claude_install, "DETECTOR", FakeClaudeInstall())
    app = Application(default_paths())
    # trusted folders: the tests' projects (under tmp_path) are trusted unless a test says
    # otherwise (app.trust.store.untrust); the trust question is never shown
    app.trust.store.trust(tmp_path)
    from untitled3000.ui import dialogs as _dialogs

    monkeypatch.setattr(_dialogs, "ask_trust_folder", lambda *a, **k: False)
    # never the real gh / glab: tests that need a forge install the fakes (use_cli)
    app.forge.gh_argv = app.forge.glab_argv = NO_FORGE_CLI
    register_builtin_commands(app.registry)
    from untitled3000.ui import floating_window

    # floating windows of the editor are quiet too (off-screen, no focus)
    monkeypatch.setattr(floating_window, "present", lambda win, activate=True: show(win))
    frame = MainFrame(app)
    show(frame)
    yield frame
    for w in list(app.windows):  # a test may have closed/replaced the frame
        if w:
            w.Close(force=True)
    pump(lambda: False, timeout=0.05)
    app.shutdown()


class FakeClaudeInstall:
    """``services/claude_install.DETECTOR`` of the GUI tests: answers ``state`` for every
    site (``found`` at ``path``), records the checked sites and the forgotten ones."""

    def __init__(self, state: str = "found", path: str = "/fake/bin/claude") -> None:
        self.state = state
        self.path = path
        self.sites: list[Any] = []
        self.forgotten: list[Any] = []

    async def detect(self, site: Any, env: Any) -> Any:
        from untitled3000.core.claude_presence import Detection

        self.sites.append(site)
        if self.state == "found":
            return Detection(site, "found", path=self.path)
        return Detection(site, self.state, detail="fake: not installed")  # type: ignore[arg-type]

    def forget(self, site: Any) -> None:
        self.forgotten.append(site)


@pytest.fixture
def claude_install(u3k: Any) -> FakeClaudeInstall:
    """The fake installation check the window uses (set ``state`` before a check)."""
    from untitled3000.services import claude_install as module

    fake = module.DETECTOR
    assert isinstance(fake, FakeClaudeInstall)
    return fake


def new_window(app: Any) -> Any:
    """Open another MainFrame on the same Application (e.g. after closing the first)."""
    from untitled3000.ui.main_frame import MainFrame

    frame = MainFrame(app)
    show(frame)
    return frame


class _Tick(wx.Timer):
    """A repeating timer that does nothing: its expiry is an event, so a blocked
    ``Dispatch()`` on GTK always returns soon."""

    def Notify(self) -> None:
        pass


def pump(until: Callable[[], bool], timeout: float = 3.0) -> bool:
    """Run the wx event loop until ``until()`` is true (or timeout).

    Uses an *active* GUI event loop so that timers (``wx.CallLater``, debounces) fire too —
    a bare ``wx.Yield()`` outside ``MainLoop`` doesn't deliver them.
    """
    deadline = time.monotonic() + timeout
    app = wx.GetApp()
    loop = wx.GUIEventLoop()
    previous = wx.EventLoopBase.GetActive()
    wx.EventLoopBase.SetActive(loop)
    # on GTK Pending() can be true while no event is ready and Dispatch() then waits for the
    # next one (a CI test hung 10 minutes): a short repeating timer makes sure one arrives
    # (DispatchTimeout is no option there, see below)
    tick = _Tick() if sys.platform.startswith("linux") else None
    if tick is not None:
        tick.Start(25)
    try:
        while time.monotonic() < deadline:
            # bounded: a WebView2 child keeps the queue non-empty (it posts messages all the
            # time), so "while Pending()" would never end
            for _ in range(200):
                if not loop.Pending():
                    break
                if sys.platform == "darwin":
                    # on macOS Pending() can be true while no event is ready, and Dispatch()
                    # then blocks until the next OS event (a test or its teardown hung for
                    # minutes); elsewhere Dispatch(): with DispatchTimeout GTK crashed
                    # (SIGSEGV) in a multiline text control's SetValue
                    if loop.DispatchTimeout(1) <= 0:
                        break
                else:
                    loop.Dispatch()
            app.ProcessPendingEvents()
            loop.ProcessIdle()
            # Windows refuses to open a file while a save replaces it: not yet, ask again
            # (the last question below raises it, so a lasting refusal still fails the test)
            with contextlib.suppress(PermissionError):
                if until():
                    return True
            time.sleep(0.005)
        return until()
    finally:
        if tick is not None:
            tick.Stop()
        wx.EventLoopBase.SetActive(previous)


def wait_project(frame: Any, timeout: float = 5.0) -> None:
    """After ``workspace.load`` / ``switch`` / ``open_folder``: the project's settings, file
    tree and index arrive asynchronously (ui/project_open.py) — wait for them, and for the
    project's tree watch (set up in the executor: changes made before it would be missed)."""
    assert pump(lambda: not frame.opener.pending, timeout=timeout)
    assert pump(lambda: getattr(frame.project_index, "watch_started", True), timeout=timeout)


def wait_tabs(frame: Any, timeout: float = 5.0) -> None:
    """After a restore: the active tab and the hot-exit buffers are built asynchronously;
    the other restored tabs stay placeholders (ui/lazy_tabs.py)."""
    assert pump(
        lambda: (
            not any(ph.dirty or ph.loading for ph in frame.lazy.placeholders())
            and (frame.notebook.GetSelection() < 0 or frame.active_view() is not None)
        ),
        timeout=timeout,
    )


# -- modal questions (ui/dialogs.py) and the Recycle Bin, answered by tests ------------
class Answers:
    """Scripted answers for ui/dialogs.py; records every question."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        from untitled3000.ui import dialogs

        self.calls: list[tuple[str, Any]] = []
        self.save = "discard"
        self.confirms: list[bool] = []
        self.deleted = "keep"
        self.names: list[str | None] = []
        self.save_paths: list[Path | None] = []
        mp.setattr(dialogs, "ask_save_changes", self._save)
        mp.setattr(dialogs, "confirm", self._confirm)
        mp.setattr(dialogs, "ask_deleted_dirty", self._deleted)
        mp.setattr(dialogs, "ask_name", self._name)
        mp.setattr(dialogs, "ask_save_path", self._save_path)

    def _save(self, parent: Any, names: list[str], *, verb: str = "") -> str:
        self.calls.append(("save", list(names)))
        return self.save

    def _confirm(self, parent: Any, message: str, *, action: str) -> bool:
        self.calls.append(("confirm", message))
        return self.confirms.pop(0) if self.confirms else False

    def _deleted(self, parent: Any, names: list[str]) -> str:
        self.calls.append(("deleted", list(names)))
        return self.deleted

    def _name(self, parent: Any, prompt: str, value: str, validate: Any) -> str | None:
        self.calls.append(("name", prompt))
        return self.names.pop(0) if self.names else None

    def _save_path(self, parent: Any, name: str, folder: str) -> Path | None:
        self.calls.append(("save_path", name))
        return self.save_paths.pop(0) if self.save_paths else None

    def kinds(self) -> list[str]:
        return [k for k, _ in self.calls]


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> Answers:
    return Answers(monkeypatch)


@pytest.fixture
def trash(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """send2trash.send2trash → record the call and remove the item (never the real bin)."""
    import send2trash

    from untitled3000.core import fileops

    calls: list[str] = []

    def fake(path: str) -> None:
        calls.append(path)
        fileops.delete_permanently(Path(path))

    monkeypatch.setattr(send2trash, "send2trash", fake)
    return calls
