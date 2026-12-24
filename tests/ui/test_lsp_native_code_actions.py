"""Built-in (in-process) code actions next to the language server's: order, no duplicates,
and the list still shown when the server cannot answer. Fakes only (no window, no server)."""

from __future__ import annotations

import concurrent.futures
from types import SimpleNamespace
from typing import Any

from untitled3000.ui.lsp.bridge import LspBridge
from untitled3000.ui.lsp.code_edits import CodeEdits


class FakeView:
    def GetSelectionStart(self) -> int:
        return 0

    def GetSelectionEnd(self) -> int:
        return 1

    def pos_of(self, offset: int) -> Any:
        return SimpleNamespace(line=0, col=offset)


class FakePanel:
    def __init__(self) -> None:
        self.shown: list[list[Any]] = []
        self.chosen: Any = None

    def show(self, items: list[Any], on_choose: Any, **_kw: Any) -> None:
        self.shown.append(items)
        self.chosen = on_choose


def make(fut: concurrent.futures.Future[Any], native: list[Any]) -> tuple[CodeEdits, FakePanel]:
    panel = FakePanel()
    frame = SimpleNamespace(
        quick_panel=lambda: panel,
        set_status_message=lambda text: None,
        app=SimpleNamespace(dispatcher=SimpleNamespace(post=lambda fn: fn())),
    )
    doc = SimpleNamespace(
        manager=SimpleNamespace(code_actions=lambda uri, rng, only: fut), uri="file:///x.py"
    )

    def when_done(f: Any, ok: Any, what: str, *, quiet: bool = False) -> None:
        def done(g: Any) -> None:
            if g.exception() is None:
                ok(g.result())

        f.add_done_callback(done)

    edits = CodeEdits(
        frame,  # type: ignore[arg-type]
        lambda view: doc,  # type: ignore[arg-type, return-value]
        lambda d: None,
        when_done,
        lambda: {},
        lambda *a, **k: None,
        lambda view, a, b: native,
    )
    return edits, panel


def test_native_actions_come_first_and_are_not_listed_twice() -> None:
    ran: list[str] = []
    native = [("Install aioble with mip", lambda: ran.append("mip"))]
    fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
    edits, panel = make(fut, native)
    edits.code_actions(FakeView())  # type: ignore[arg-type]
    assert panel.shown == []  # waits for the server
    fut.set_result([{"title": "Fix it"}, {"title": "Install aioble with mip"}])
    assert [it.text for it in panel.shown[0]] == ["Install aioble with mip", "Fix it"]
    panel.chosen(panel.shown[0][0])
    assert ran == ["mip"]


def test_native_actions_are_shown_when_the_server_fails() -> None:
    fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
    edits, panel = make(fut, [("Do it", lambda: None)])
    edits.code_actions(FakeView())  # type: ignore[arg-type]
    fut.set_exception(RuntimeError("server died"))
    assert [it.text for it in panel.shown[0]] == ["Do it"]


def test_bridge_collects_sources_and_survives_a_broken_one() -> None:
    bridge = LspBridge.__new__(LspBridge)  # the registry needs no window
    bridge.native_actions = []

    class Good:
        def code_actions(self, view: Any, a: int, b: int) -> list[Any]:
            return [("one", lambda: None)]

    class Bad:
        def code_actions(self, view: Any, a: int, b: int) -> list[Any]:
            raise RuntimeError("boom")

    sub = bridge.add_native_actions(Good())
    bridge.add_native_actions(Bad())
    assert [t for t, _ in bridge.native_code_actions(None, 0, 0)] == ["one"]  # type: ignore[arg-type]
    sub.dispose()
    assert bridge.native_code_actions(None, 0, 0) == []  # type: ignore[arg-type]
