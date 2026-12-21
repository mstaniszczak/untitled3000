"""Outline providers in the real editor (API 1.9.0): a plugin runtime registers an outline
provider for plain-text files; the Outline pane shows its tree (labels, visibility), reacts
to ``prefer``, to the plugin being disabled and to edits. The logic without windows:
``test_outline_providers.py``."""

from __future__ import annotations

import concurrent.futures
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.ui.conftest import pump
from untitled3000 import api
from untitled3000.core.symbols import outline_label

pytestmark = pytest.mark.gui


def _view(frame: Any, tmp_path: Path, text: str, name: str = "notes.txt") -> Any:
    p = tmp_path / name
    p.write_bytes(text.encode("utf-8"))
    frame.open_file(p)
    assert pump(lambda: frame.find_view(p.resolve()) is not None)
    return frame.find_view(p.resolve())


@pytest.fixture
def plugin(u3k: Any, tmp_path: Path) -> Iterator[Any]:
    from untitled3000.ui.plugins.host import PluginRecord
    from untitled3000.ui.plugins.wx_api import PluginRuntime

    rt = PluginRuntime(u3k.app.plugins, PluginRecord("outliner", tmp_path / "o", builtin=False))
    yield rt
    rt.dispose()


def _sections(source: api.OutlineSource) -> list[api.OutlineItem]:
    """Every ``== Name`` line is a class, every ``-- name(args)`` line below it a method."""
    heads: list[tuple[str, int, int]] = []  # (name, start, end)
    kids: list[list[api.OutlineItem]] = []
    pos = 0
    for line in source.text.splitlines(keepends=True):
        end = pos + len(line.rstrip("\r\n"))
        if line.startswith("== "):
            heads.append((line[3:].strip(), pos, end))
            kids.append([])
        elif line.startswith("-- ") and heads:
            name, _, args = line[3:].strip().partition("(")
            kids[-1].append(
                api.OutlineItem(
                    name,
                    "method",
                    pos,
                    end,
                    pos + 3,
                    pos + 3 + len(name),
                    detail="(" + args,
                    visibility="private" if name.startswith("_") else "public",
                )
            )
        pos += len(line)
    return [
        api.OutlineItem(n, "class", a, b, a + 3, a + 3 + len(n), children=tuple(k))
        for (n, a, b), k in zip(heads, kids, strict=True)
    ]


_TEXT = "== Shop\n-- total(a, b): int\n-- _hidden()\n== Cart\n"


def test_the_pane_shows_the_plugins_outline_with_signatures(
    u3k: Any, tmp_path: Path, plugin: Any
) -> None:
    plugin.outline_provider(_sections, syntaxes=["plain"])
    view = _view(u3k, tmp_path, _TEXT)
    outline = u3k.outline
    assert pump(
        lambda: outline.view is view and [s.name for s in outline.symbols] == ["Shop", "Cart"]
    )
    shop = outline.symbols[0]
    assert [outline_label(c) for c in shop.children] == ["total(a, b): int", "_hidden()"]
    assert [c.visibility for c in shop.children] == ["public", "private"]
    root = outline.tree.GetRootItem()
    first, _ = outline.tree.GetFirstChild(root)
    assert outline.tree.GetItemText(first) == "Shop"
    kid, _ = outline.tree.GetFirstChild(first)
    assert outline.tree.GetItemText(kid) == "total(a, b): int"
    # a click goes to the name
    outline._go(kid, focus=False)
    assert view.GetTextRange(*view.GetSelection()) == "total"


def test_an_edit_refreshes_the_plugins_outline(u3k: Any, tmp_path: Path, plugin: Any) -> None:
    plugin.outline_provider(_sections, syntaxes=["plain"])
    view = _view(u3k, tmp_path, _TEXT)
    outline = u3k.outline
    assert pump(lambda: outline.view is view and len(outline.symbols) == 2)
    view.AppendText("== Order\n")
    outline.on_caret(view)
    assert pump(lambda: [s.name for s in outline.symbols][-1:] == ["Order"], timeout=4.0)


def test_disabling_the_plugin_removes_the_outline(u3k: Any, tmp_path: Path, plugin: Any) -> None:
    d = plugin.outline_provider(_sections, syntaxes=["plain"])
    view = _view(u3k, tmp_path, _TEXT)
    outline = u3k.outline
    assert pump(lambda: outline.view is view and len(outline.symbols) == 2)
    assert u3k.symbols.supports(view)
    d.dispose()  # what disabling / reloading the plugin does to its subscriptions
    assert pump(lambda: outline.symbols == [], timeout=4.0)
    assert not u3k.symbols.supports(view)
    assert u3k.symbols.cached(view) in (None, [])


def test_registering_refreshes_a_visible_outline(u3k: Any, tmp_path: Path, plugin: Any) -> None:
    view = _view(u3k, tmp_path, _TEXT)
    outline = u3k.outline
    assert pump(lambda: outline.view is view)
    assert outline.symbols == []
    plugin.outline_provider(_sections, syntaxes=["plain"])
    assert pump(lambda: len(outline.symbols) == 2, timeout=4.0)


def _fake_server(symbols: list[Any]) -> Any:
    def lsp(view: Any) -> concurrent.futures.Future[Any]:
        f: concurrent.futures.Future[Any] = concurrent.futures.Future()
        f.set_result(list(symbols))
        return f

    return lsp


def test_prefer_decides_between_the_provider_and_the_server(
    u3k: Any, tmp_path: Path, plugin: Any
) -> None:
    from untitled3000.core.symbols import Symbol
    from untitled3000.core.textpos import Pos, Span

    sp = Span(Pos(0, 0), Pos(0, 1))
    u3k.symbols.lsp = _fake_server([Symbol("FromServer", 12, sp, sp)])
    try:
        d = plugin.outline_provider(_sections, syntaxes=["plain"])
        view = _view(u3k, tmp_path, _TEXT)
        outline = u3k.outline
        assert pump(lambda: outline.view is view and bool(outline.symbols))
        assert [s.name for s in outline.symbols] == ["FromServer"]  # the server comes first
        d.dispose()
        plugin.outline_provider(_sections, syntaxes=["plain"], prefer=True)
        assert pump(lambda: [s.name for s in outline.symbols] == ["Shop", "Cart"], timeout=4.0)
    finally:
        u3k.symbols.lsp = None
