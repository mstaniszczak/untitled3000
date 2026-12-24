"""Plugin web views (API 1.2.0) in the real editor: the fixture plugin ``webdemo``
(tests/plugin_fixtures/webdemo) installed from a local bare git repository — a pane
(``ctx.web_pane``) and a dialog (``Window.web_dialog``) with real web views (skipped
without one; CI requires them).

Without windows: ``test_plugin_web_model.py``; the asset server alone:
``test_webview_assets.py``."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

import pytest
import wx
import wx.aui

from tests.plugin_helpers import GIT, PluginRepo, isolated_git_env
from tests.ui.conftest import pump
from untitled3000 import api
from untitled3000.ui import webview as shared

pytestmark = pytest.mark.needs_webview

MODULE = "u3k_plugins.webdemo.main"
KEY = "webdemo.demo"
PANE = "plugin.webdemo.demo"


@pytest.fixture
def webdemo(u3k: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The installed + active ``webdemo`` plugin's module (``SEEN``, ``RESULTS``,
    ``SURFACES``)."""
    if GIT is None:
        pytest.skip("git not found")
    for k, v in isolated_git_env(tmp_path / "gitcfg").items():
        monkeypatch.setenv(k, v)
    host = u3k.app.plugins
    host.start(defer=False)
    repo = PluginRepo(tmp_path / "remote", "webdemo")
    repo.publish("1.0.0")
    mgr = host.manager
    assert mgr.install(repo.url)
    assert pump(lambda: not mgr.busy, timeout=30)
    assert host.records["webdemo"].state == "active"  # on_startup
    module = sys.modules[MODULE]
    module.SEEN.clear()
    module.RESULTS.clear()
    yield module
    host.shutdown()
    for mod in [m for m in sys.modules if m.startswith("u3k_plugins")]:
        del sys.modules[mod]


def _page(frame: Any) -> Any:
    return frame.app.plugins.ui.web.panes[KEY].page_in(frame)


def _loaded(module: Any) -> list[dict[str, Any]]:
    return [m for m in module.SEEN if isinstance(m, dict) and m.get("kind") == "loaded"]


def test_pane_is_lazy_and_toggles_from_the_view_menu_command(u3k: Any, webdemo: Any) -> None:
    frame = u3k
    assert frame.panes.pane(PANE).IsOk()
    assert not frame.panes.is_shown(PANE)
    page = _page(frame)
    assert page is not None and not page.built  # no web view before the first show
    assert frame.run_command("plugins.toggle_pane", {"pane": KEY})
    assert frame.panes.is_shown(PANE)
    assert pump(lambda: bool(_loaded(webdemo)), timeout=20), webdemo.SEEN
    report = _loaded(webdemo)[0]
    assert report["module"] is True
    assert report["json"] is True
    assert report["wasm"] is True  # "web": {"wasm": true} in the manifest
    assert report["network"] == "blocked"
    assert report["dark"] is frame.app.theme.dark
    assert report["bg"] == frame.app.theme.ui.get("background")
    assert report["origin"] == page.site.origin
    assert frame.run_command("plugins.toggle_pane", {"pane": KEY})
    assert not frame.panes.is_shown(PANE)
    # visibility (API 1.3.0): shown / hidden, heard once each
    pane = webdemo.SURFACES["pane"]
    heard: list[bool] = []
    pane.on_visible(heard.append)
    assert frame.run_command("plugins.toggle_pane", {"pane": KEY})
    assert pump(lambda: heard == [True], timeout=5) and pane.visible
    assert frame.run_command("plugins.toggle_pane", {"pane": KEY})
    assert pump(lambda: heard == [True, False], timeout=5) and not pane.visible
    # the View menu has the entry
    bar = frame.GetMenuBar()
    view = bar.GetMenu(bar.FindMenu("View"))
    assert any(i.GetItemLabelText() == "Web Demo" for i in view.GetMenuItems())


def test_pane_messages_both_ways_and_state(u3k: Any, webdemo: Any) -> None:
    frame = u3k
    pane = webdemo.SURFACES["pane"]
    pane.post({"kind": "early"})  # before the page exists: waits for it
    pane.focus()
    assert pump(lambda: bool(_loaded(webdemo)), timeout=20)
    page = _page(frame)
    shared.run_script(page.web, 'u3k.post({kind: "ping", text: "hi"});')
    assert pump(lambda: {"kind": "ping", "text": "hi"} in webdemo.SEEN, timeout=10)
    shared.run_script(page.web, "u3k.setState({a: 1});")
    assert pump(lambda: {"kind": "got", "m": {"kind": "early"}} in webdemo.SEEN, timeout=10)
    assert pump(lambda: {"kind": "got", "m": {"kind": "echo", "text": "hi"}} in webdemo.SEEN)
    assert pump(lambda: pane.state == {"a": 1}, timeout=10)
    webdemo.SEEN.clear()
    pane.reload()
    assert pump(lambda: bool(_loaded(webdemo)), timeout=20)
    assert _loaded(webdemo)[0]["state"] == {"a": 1}
    # kept in the session
    from untitled3000.ui.workspace import capture

    session, _b, _h = capture(frame)
    assert session.misc["web_panes"][KEY] == {"a": 1}


BLOB_SCRIPT = """
(async () => {
  const big = new Uint8Array(5 * 1024 * 1024 + 123);
  for (let i = 0; i < big.length; i++) big[i] = (i * 31) & 255;
  await u3k.postBlob("big.bin", big);
  const canvas = document.createElement("canvas");
  canvas.width = 64; canvas.height = 48;
  const g = canvas.getContext("2d");
  g.fillStyle = "#c00"; g.fillRect(0, 0, 64, 48);
  const png = await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
  await u3k.postBlob("shot.png", png);
  let tooLarge = "resolved";
  try { await u3k.postBlob("x", new Uint8Array(64 * 1024 * 1024 + 1)); }
  catch (e) { tooLarge = e.name; }
  u3k.post({kind: "blobs_sent", tooLarge});
})();
"""


def test_pane_blob_arrives_whole_in_chunks(u3k: Any, webdemo: Any) -> None:
    """``u3k.postBlob`` (API 1.3.0) in a real web view: 5 MiB of bytes and a canvas PNG
    arrive whole in ``on_blob``; a blob over 64 MiB is refused in the page."""
    pane = webdemo.SURFACES["pane"]
    got: list[tuple[str, bytes]] = []
    pane.on_blob(lambda name, data: got.append((name, data)))
    pane.focus()
    assert pump(lambda: bool(_loaded(webdemo)), timeout=20)
    shared.run_script(_page(u3k).web, BLOB_SCRIPT)
    assert pump(lambda: len(got) == 2, timeout=60), [n for n, _d in got]
    expected = bytes((i * 31) & 255 for i in range(5 * 1024 * 1024 + 123))
    assert got[0] == ("big.bin", expected)
    name, png = got[1]
    assert name == "shot.png" and png.startswith(b"\x89PNG\r\n\x1a\n")
    assert pump(lambda: {"kind": "blobs_sent", "tooLarge": "RangeError"} in webdemo.SEEN)


def test_pane_keeps_its_place_while_the_plugin_is_off(u3k: Any, webdemo: Any) -> None:
    frame = u3k
    host = frame.app.plugins
    frame.run_command("plugins.toggle_pane", {"pane": KEY})
    info = frame.panes.pane(PANE)
    info.Left().Row(3)
    frame.panes.update()
    host.disable("webdemo")
    assert not frame.panes.pane(PANE).IsOk()
    saved = frame.panes.save()
    assert f"name={PANE};" in saved  # still in the layout the session saves
    host.enable("webdemo")
    assert pump(lambda: frame.panes.pane(PANE).IsOk(), timeout=10)
    back = frame.panes.pane(PANE)
    assert back.dock_direction == wx.aui.AUI_DOCK_LEFT and back.dock_row == 3
    assert frame.panes.is_shown(PANE)


def test_dialog_result_from_the_page_and_from_escape(u3k: Any, webdemo: Any) -> None:
    frame = u3k
    assert frame.run_command("webdemo.ask", {"question": "Name?"})
    dialog = webdemo.SURFACES["dialog"]
    assert not dialog.done and dialog.visible
    assert not frame.IsEnabled()  # modal: the editor takes no input meanwhile
    ready = {"kind": "dialog_ready", "data": {"question": "Name?"}}
    assert pump(lambda: ready in webdemo.SEEN, timeout=20), webdemo.SEEN
    dialog.post({"kind": "fill", "text": "Marcin"})
    dialog.post({"kind": "submit"})
    assert pump(lambda: dialog.done, timeout=10)
    assert dialog.result() == {"answer": "Marcin", "sum": 2}
    assert pump(lambda: webdemo.RESULTS == [{"answer": "Marcin", "sum": 2}])
    assert frame.IsEnabled()
    # Escape / the close button: None
    assert frame.run_command("webdemo.ask")
    second = webdemo.SURFACES["dialog"]
    assert pump(lambda: second._impl._page is not None and second._impl._page.ready, timeout=20)
    shared.run_script(
        second._impl._page.web,
        'window.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", code: "Escape"}));',
    )
    assert pump(lambda: second.done, timeout=10)
    assert second.result() is None
    assert frame.IsEnabled()


def test_dialog_can_be_awaited_from_a_coroutine(u3k: Any, webdemo: Any) -> None:
    frame = u3k
    rt = frame.app.plugins.records["webdemo"].runtime
    window = rt.window
    dialog = window.web_dialog("web/dialog.html", title="Await", data={"question": "?"})
    results: list[Any] = []

    async def wait() -> Any:
        return await dialog

    rt.run_async(wait(), on_done=results.append)
    assert pump(lambda: dialog._impl._page is not None and dialog._impl._page.ready, timeout=20)
    dialog.close({"answer": "x"})
    assert pump(lambda: results == [{"answer": "x"}], timeout=10)


def test_cancelling_the_awaiting_task_leaves_a_closable_dialog(u3k: Any, webdemo: Any) -> None:
    import asyncio

    frame = u3k
    rt = frame.app.plugins.records["webdemo"].runtime
    dialog = rt.window.web_dialog("web/dialog.html", title="Await", data={"question": "?"})
    errors: list[BaseException] = []

    async def wait() -> Any:
        return await asyncio.wait_for(dialog, 0.05)  # the plugin gives up waiting

    rt.run_async(wait(), on_error=errors.append)
    assert pump(lambda: bool(errors), timeout=10)
    assert isinstance(errors[0], TimeoutError)
    assert not dialog.done and not frame.IsEnabled()  # still open and modal
    dialog.close({"answer": "late"})  # the user can still close it
    assert dialog.done and dialog.result() == {"answer": "late"}
    assert pump(lambda: frame.IsEnabled())


def test_cancelling_the_dialogs_future_closes_it(u3k: Any, webdemo: Any) -> None:
    frame = u3k
    window = frame.app.plugins.records["webdemo"].runtime.window
    dialog = window.web_dialog("web/dialog.html", title="Cancel", data={"question": "?"})
    got: list[Any] = []
    dialog.then(got.append)
    assert dialog.future().cancel()
    assert pump(lambda: dialog.done and got == [None], timeout=10)
    assert dialog.result() is None
    assert pump(lambda: frame.IsEnabled())


def test_dialog_then_is_a_pending_then_never_inside_the_call(u3k: Any, webdemo: Any) -> None:
    frame = u3k
    window = frame.app.plugins.records["webdemo"].runtime.window
    dialog = window.web_dialog("web/dialog.html", title="Pending", data={"question": "?"})
    assert isinstance(dialog, api.Pending)
    open_got: list[Any] = []
    dialog.then(open_got.append, on_error=lambda exc: None)  # while it is open
    dialog.close({"ok": 1})  # pyright: ignore[reportAttributeAccessIssue]
    late: list[Any] = []
    dialog.then(late.append)  # after it closed: still not inside the call
    assert late == []
    assert pump(lambda: open_got == [{"ok": 1}] and late == [{"ok": 1}], timeout=10)
    with pytest.raises(TypeError):
        dialog.then(late.append, on_error="not callable")  # type: ignore[arg-type]


def test_destroying_the_dialog_window_releases_the_other_windows(u3k: Any, webdemo: Any) -> None:
    frame = u3k
    window = frame.app.plugins.records["webdemo"].runtime.window
    dialog = window.web_dialog("web/dialog.html", title="Gone", data={"question": "?"})
    assert not frame.IsEnabled()
    dialog._impl._dialog.Destroy()  # e.g. destroyed together with its parent (at the next idle)
    assert pump(lambda: dialog.done, timeout=10)
    assert dialog.result() is None
    assert pump(lambda: frame.IsEnabled())


def test_dialog_opened_in_a_nested_loop_closes_after_that_loop_ended(
    u3k: Any, webdemo: Any
) -> None:
    """A dialog opened from a dispatcher callback while a short-lived nested event loop runs,
    closed after that loop is gone. macOS: wx bound the dialog's modal session to that loop
    and ended it there on close — a crash (SIGSEGV) before ``modal_disabler``."""
    frame = u3k
    app = wx.GetApp()
    window = frame.app.plugins.records["webdemo"].runtime.window
    opened: list[Any] = []

    def open_it() -> None:
        opened.append(window.web_dialog("web/dialog.html", title="Nested", data={"question": "?"}))

    nested = wx.GUIEventLoop()
    previous = wx.EventLoopBase.GetActive()
    wx.EventLoopBase.SetActive(nested)
    try:
        frame.app.dispatcher.post(open_it)
        deadline = time.monotonic() + 10
        while not opened and time.monotonic() < deadline:
            app.ProcessPendingEvents()
            nested.ProcessIdle()
            time.sleep(0.005)
    finally:
        wx.EventLoopBase.SetActive(previous)
    del nested  # the loop is gone; the dialog stays open
    assert opened
    dialog = opened[0]
    assert not frame.IsEnabled()  # still modal
    assert pump(lambda: dialog._impl._page is not None and dialog._impl._page.ready, timeout=20)
    dialog.close({"answer": "x"})
    assert dialog.result() == {"answer": "x"}
    assert pump(lambda: frame.IsEnabled())


def test_plugin_stop_closes_its_dialog_with_none(u3k: Any, webdemo: Any) -> None:
    frame = u3k
    assert frame.run_command("webdemo.ask")
    dialog = webdemo.SURFACES["dialog"]
    frame.app.plugins.disable("webdemo")
    assert dialog.done and dialog.result() is None
    assert frame.IsEnabled()


@pytest.mark.skipif(sys.platform != "win32", reason="the page forwards keys on Windows only")
def test_editor_shortcut_pressed_in_the_page_runs_in_the_editor(u3k: Any, webdemo: Any) -> None:
    frame = u3k
    webdemo.SURFACES["pane"].focus()
    assert pump(lambda: bool(_loaded(webdemo)), timeout=20)
    page = _page(frame)
    shared.run_script(
        page.web,
        'document.body.dispatchEvent(new KeyboardEvent("keydown", {code: "KeyP", key: "P",'
        " ctrlKey: true, shiftKey: true, bubbles: true}));",
    )
    assert pump(lambda: bool(frame.palette and frame.palette.IsShown()), timeout=10)


@pytest.mark.skipif(sys.platform != "win32", reason="the page forwards keys on Windows only")
def test_page_in_the_background_cannot_type_editor_shortcuts(
    u3k: Any, webdemo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.ui.webview import page as page_mod

    frame = u3k
    webdemo.SURFACES["pane"].focus()
    assert pump(lambda: bool(_loaded(webdemo)), timeout=20)
    page = _page(frame)
    monkeypatch.setattr(page_mod, "_focused_window", lambda: frame)  # the editor has focus
    shared.run_script(
        page.web,
        'window.wx.postMessage(JSON.stringify({u3k: 1, type: "key", key: "ctrl+shift+p"}));',
    )
    pump(lambda: False, timeout=1.5)
    assert not (frame.palette and frame.palette.IsShown())


def test_script_cannot_open_windows_or_navigate_away(
    u3k: Any, webdemo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.ui.webview import page as page_mod

    opened: list[str] = []
    monkeypatch.setattr(page_mod, "open_external", lambda url: opened.append(url) or True)
    webdemo.SURFACES["pane"].focus()
    assert pump(lambda: bool(_loaded(webdemo)), timeout=20)
    page = _page(u3k)
    loads = page.loads
    # navigation away from script: refused, nothing reaches the browser
    shared.run_script(
        page.web,
        'setTimeout(function () { location.href = "https://example.com/away"; }, 50);',
    )
    pump(lambda: False, timeout=2.0)
    assert opened == []
    assert page.loads == loads and page.ready  # and the page stayed where it was
    # new windows: only with the user's gesture, and only http(s) / mailto. The gesture
    # comes from the engine (a script the host runs counts as one in WebView2), so the
    # events are made here.
    import wx.html2 as html2

    class NewWindow:
        def __init__(self, url: str, action: int) -> None:
            self.url, self.action, self.vetoed = url, action, False

        def GetURL(self) -> str:
            return self.url

        def GetNavigationAction(self) -> int:
            return self.action

        def Veto(self) -> None:
            self.vetoed = True

    other, user = html2.WEBVIEW_NAV_ACTION_OTHER, html2.WEBVIEW_NAV_ACTION_USER
    for url, action in (
        ("https://example.com/popup", other),
        ("file:///C:/Windows/System32/calc.exe", user),
        ("ms-msdt:/id", user),
        ("https://example.com/clicked", user),
    ):
        evt = NewWindow(url, action)
        page._on_new_window(evt)
        assert evt.vetoed
    assert opened == ["https://example.com/clicked"]


def test_page_keeps_typing_keys_on_linux_and_macos(u3k: Any, webdemo: Any) -> None:
    webdemo.SURFACES["pane"].focus()
    page = _page(u3k)
    assert pump(lambda: page.web is not None, timeout=20)
    owns = page.web.owns_key
    assert owns("a") and owns("ctrl+c") and owns("enter")
    assert not owns("ctrl+shift+p") and not owns("ctrl+k")
