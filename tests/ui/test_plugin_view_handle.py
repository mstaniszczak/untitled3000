"""A plugin's View handle stands for the document, not the editor widget (no wx windows):
when its tab moves to another window as a new editor, the handle follows it."""

from __future__ import annotations

from typing import Any

import pytest

from untitled3000.core.buffer import Buffer
from untitled3000.core.document import DocumentOwner
from untitled3000.ui.plugins.wx_api import WxView, widget_of


class _Editor:
    def __init__(self, owner: DocumentOwner[Any]) -> None:
        self.owner = owner
        self.buffer = owner.buffer
        self.alive = True
        owner.attach(self)

    def GetModify(self) -> bool:
        return False

    def __bool__(self) -> bool:
        return self.alive


def test_a_handle_follows_its_tab_to_a_new_editor() -> None:
    owner = DocumentOwner[Any](Buffer())
    old = _Editor(owner)
    handle = WxView(old, None)  # type: ignore[arg-type]
    new = _Editor(owner)
    owner.detach(old)
    old.alive = False
    assert handle.is_alive
    assert widget_of(handle) is new
    assert handle == WxView(new, None)  # type: ignore[arg-type]
    assert hash(handle) == hash(WxView(new, None))  # type: ignore[arg-type]
    assert handle.id == owner.buffer.id


def test_a_handle_of_a_closed_tab_is_dead() -> None:
    owner = DocumentOwner[Any](Buffer())
    ed = _Editor(owner)
    handle = WxView(ed, None)  # type: ignore[arg-type]
    ed.alive = False
    assert not handle.is_alive
    with pytest.raises(RuntimeError):
        _ = widget_of(handle)


def test_handles_of_two_documents_differ() -> None:
    a = _Editor(DocumentOwner[Any](Buffer()))
    b = _Editor(DocumentOwner[Any](Buffer()))
    assert WxView(a, None) != WxView(b, None)  # type: ignore[arg-type]
