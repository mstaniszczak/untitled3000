"""Hover / definition providers in the real editor (API 1.2.0): a plugin runtime registers
providers for plain-text files (no language server), the hover tip and *Go to
Definition* show their answers — merged with a (fake) language server's when there is one.
The run's logic without windows: test_provider_run.py."""

from __future__ import annotations

import asyncio
import concurrent.futures
import re
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.ui.conftest import pump
from untitled3000 import api
from untitled3000.ui import editor_menu

pytestmark = pytest.mark.gui


def _view(frame: Any, tmp_path: Path, text: str, name: str) -> Any:
    p = tmp_path / name
    p.write_bytes(text.encode("utf-8"))
    frame.open_file(p)
    assert pump(lambda: frame.find_view(p.resolve()) is not None)
    return frame.find_view(p.resolve())


@pytest.fixture
def plugin(u3k: Any, tmp_path: Path) -> Iterator[Any]:
    """A running plugin ``jira`` (its runtime, as ``activate`` would get it)."""
    from untitled3000.ui.plugins.host import PluginRecord
    from untitled3000.ui.plugins.wx_api import PluginRuntime

    rt = PluginRuntime(u3k.app.plugins, PluginRecord("jira", tmp_path / "jira", builtin=False))
    yield rt
    rt.dispose()


def _fake_lsp(hover_text: str) -> Any:
    """A ``ViewDoc`` stand-in whose server answers hovers at once."""

    def hover(uri: str, pos: Any) -> concurrent.futures.Future[Any]:
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        fut.set_result({"contents": {"kind": "markdown", "value": hover_text}})
        return fut

    project = SimpleNamespace(
        starting=lambda: [], store=SimpleNamespace(at=lambda uri, pos: [], get=lambda uri: [])
    )
    return SimpleNamespace(
        manager=SimpleNamespace(hover=hover), uri="file:///fake.txt", project=project
    )


def _issue_hover(view: api.View, pos: int) -> api.Hover | None:
    for m in re.finditer(r"[A-Z]+-\d+", view.text()):
        if m.start() <= pos <= m.end():
            return api.Hover(f"**{m.group()}**: Fix it\n\n_In progress_", api.Region(*m.span()))
    return None


def test_mouse_is_watched_only_where_a_provider_applies(
    u3k: Any, tmp_path: Path, plugin: Any
) -> None:
    txt = _view(u3k, tmp_path, "ABC-12 is broken\n", "notes.txt")
    log = _view(u3k, tmp_path, "nothing\n", "run.log")
    assert not txt.hover_bound and not log.hover_bound  # no provider: no dwell events
    d = plugin.hover_provider(_issue_hover, globs=["*.txt"])
    assert pump(lambda: txt.hover_bound)
    assert not log.hover_bound
    d.dispose()
    assert pump(lambda: not txt.hover_bound)


def test_hover_without_a_language_server(u3k: Any, tmp_path: Path, plugin: Any) -> None:
    plugin.hover_provider(_issue_hover, syntaxes=["plain"])
    txt = _view(u3k, tmp_path, "see ABC-12 now\n", "notes.txt")
    feats = u3k.lsp.features
    txt.GotoPos(6)
    feats.hover(txt)
    assert txt.CallTipActive()
    text = feats.hover_text_for(txt)
    assert "ABC-12: Fix it" in text and "In progress" in text
    assert "**" not in text and "──" not in text  # Markdown as plain text; one source
    feats.hide_hover()
    txt.GotoPos(0)
    feats.hover(txt)
    assert not txt.CallTipActive()
    assert u3k.status.GetStatusText(0) == "No information at the caret"


def test_async_hover_merges_with_the_language_server(u3k: Any, tmp_path: Path, plugin: Any) -> None:
    async def later(text: str) -> api.Hover:
        await asyncio.sleep(0.01)
        return api.Hover(text)

    plugin.hover_provider(lambda v, p: later("plugin says hi"))
    txt = _view(u3k, tmp_path, "word\n", "notes.txt")
    txt.lsp_doc = _fake_lsp("lsp says hi")
    try:
        feats = u3k.lsp.features
        feats.hover(txt)
        assert pump(lambda: bool(feats.hover_text_for(txt)))
        assert feats.hover_text_for(txt) == (
            "── Language server ──\nlsp says hi\n\n── jira ──\nplugin says hi"
        )
    finally:
        txt.lsp_doc = None


def test_late_hover_after_an_edit_is_dropped(u3k: Any, tmp_path: Path, plugin: Any) -> None:
    release = threading.Event()

    async def slow() -> api.Hover:
        while not release.is_set():
            await asyncio.sleep(0.005)
        return api.Hover("too late")

    plugin.hover_provider(lambda v, p: slow(), timeout=5)
    txt = _view(u3k, tmp_path, "word\n", "notes.txt")
    feats = u3k.lsp.features
    feats.hover(txt)
    txt.InsertText(0, "x")  # the text changed while the provider worked
    release.set()
    assert not pump(lambda: bool(feats.hover_text_for(txt)), timeout=0.5)
    assert not txt.CallTipActive()


def test_failing_provider_goes_to_the_plugins_log(u3k: Any, tmp_path: Path, plugin: Any) -> None:
    def broken(view: api.View, pos: int) -> api.Hover:
        raise LookupError("jira is down")

    plugin.hover_provider(broken)
    plugin.hover_provider(lambda v, p: api.Hover("still here"))
    txt = _view(u3k, tmp_path, "word\n", "notes.txt")
    feats = u3k.lsp.features
    feats.hover(txt)
    assert feats.hover_text_for(txt) == "still here"
    assert "hover provider skipped: jira is down" in u3k.app.plugins.log.text()
    assert "jira is down" not in u3k.status.GetStatusText(0)


def test_definition_jumps_to_the_character_column(u3k: Any, tmp_path: Path, plugin: Any) -> None:
    target = tmp_path / "views.txt"
    target.write_bytes("first\nżółć = 1\n".encode())
    plugin.definition_provider(
        lambda v, p: [api.Location(target, 1, 4, "żółć view")], globs=["urls.txt"]
    )
    src = _view(u3k, tmp_path, "route('żółć')\n", "urls.txt")
    other = _view(u3k, tmp_path, "x\n", "other.txt")
    ids = [e.command if e else None for e in editor_menu.entries(u3k, src)]
    assert "lsp.goto_definition" in ids and "lsp.find_references" not in ids
    assert "lsp.goto_definition" not in [
        e.command if e else None for e in editor_menu.entries(u3k, other)
    ]
    u3k.focus_view(src)
    assert u3k.run_command("lsp.goto_definition")

    def arrived() -> bool:
        v = u3k.active_view()
        return v is not None and v.buffer.path == target.resolve()

    assert pump(arrived)
    v = u3k.active_view()
    pos = v.GetCurrentPos()
    assert v.LineFromPosition(pos) == 1
    assert v.GetTextRange(v.PositionFromLine(1), pos) == "żółć"


def test_several_definitions_are_listed_with_titles(u3k: Any, tmp_path: Path, plugin: Any) -> None:
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_bytes(b"one\n")
    b.write_bytes(b"x\ny\nz\n")
    plugin.definition_provider(
        lambda v, p: [api.Location(a, 0, 0, "view A"), api.Location(b, 2), api.Location(a, 0)]
    )
    src = _view(u3k, tmp_path, "call\n", "src.txt")
    u3k.focus_view(src)
    assert u3k.run_command("lsp.goto_definition")
    panel = u3k.quick_panel()
    try:
        assert pump(lambda: len(panel.results) == 2)  # the same place once
        texts = [it.text for it, _m in panel.results]
        assert texts[0] == "view A" and texts[1].endswith("b.txt:3")
    finally:
        panel.dismiss()


def test_no_definition_without_a_server_or_provider(u3k: Any, tmp_path: Path) -> None:
    src = _view(u3k, tmp_path, "call\n", "src.txt")
    u3k.focus_view(src)
    assert u3k.run_command("lsp.goto_definition")
    assert u3k.status.GetStatusText(0) == "No language server for this tab"


def test_empty_answers_say_so(u3k: Any, tmp_path: Path, plugin: Any) -> None:
    plugin.definition_provider(lambda v, p: [])
    src = _view(u3k, tmp_path, "call\n", "src.txt")
    u3k.focus_view(src)
    assert u3k.run_command("lsp.goto_definition")
    assert u3k.status.GetStatusText(0) == "No definition found"


def test_fallback_definition_is_asked_only_when_nobody_found_one(
    u3k: Any, tmp_path: Path, plugin: Any
) -> None:
    ordinary, fallback = tmp_path / "ordinary.txt", tmp_path / "fallback.txt"
    ordinary.write_bytes(b"o\n")
    fallback.write_bytes(b"f\n")
    asked: list[str] = []

    def fb(v: api.View, p: int) -> list[api.Location]:
        asked.append("fallback")
        return [api.Location(fallback, 0)]

    plugin.definition_provider(fb, fallback=True)
    src = _view(u3k, tmp_path, "call\n", "src.txt")
    u3k.focus_view(src)
    # nobody else knows: the fallback answers
    assert u3k.run_command("lsp.goto_definition")
    assert pump(
        lambda: (v := u3k.active_view()) is not None and v.buffer.path == fallback.resolve()
    )
    assert asked == ["fallback"]
    # an ordinary provider answers: the fallback is not asked at all
    plugin.definition_provider(lambda v, p: [api.Location(ordinary, 0)])
    u3k.focus_view(src)
    assert u3k.run_command("lsp.goto_definition")
    assert pump(
        lambda: (v := u3k.active_view()) is not None and v.buffer.path == ordinary.resolve()
    )
    assert asked == ["fallback"]


def test_fallback_alone_with_nothing_found_says_so(u3k: Any, tmp_path: Path, plugin: Any) -> None:
    plugin.definition_provider(lambda v, p: [], fallback=True)
    src = _view(u3k, tmp_path, "call\n", "src.txt")
    u3k.focus_view(src)
    assert u3k.run_command("lsp.goto_definition")
    assert pump(lambda: u3k.status.GetStatusText(0) == "No definition found")


def test_a_definition_provider_flag_must_be_a_bool(u3k: Any, plugin: Any) -> None:
    with pytest.raises(TypeError):
        plugin.definition_provider(lambda v, p: None, fallback="yes")
