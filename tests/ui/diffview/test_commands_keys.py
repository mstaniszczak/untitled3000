"""The diff view's commands and keys without a window: registered with titles and
docstrings, and the default keymap sends the diff keys to them while ``diff_focus``."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.core import webview as rules
from untitled3000.core.keymap import Keymap, KeyResolver, load_bindings
from untitled3000.core.paths import package_data_dir
from untitled3000.ui.commands import diff_cmds, find_cmds
from untitled3000.ui.context_keys import CONTEXT_KEYS

COMMANDS = {
    "diff.toggle_layout",
    "diff.toggle_ignore_whitespace",
    "diff.next_change",
    "diff.prev_change",
    "diff.next_comment",
    "diff.prev_comment",
    "diff.stage_selection",
    "diff.unstage_selection",
    "diff.discard_selection",
    "diff.open_in_editor",
    "diff.as_text",
    "diff.refresh",
    "diff.compare_with_branch",
    "diff.show_commit_file",
    "diff.comment_selection",
    "diff.expand_gap",
    "diff.expand_gap_all",
    "diff.toggle_viewed",
}


def test_commands_are_registered_and_documented() -> None:
    infos = {c.id: c for c in diff_cmds.commands}
    assert set(infos) == COMMANDS
    for c in infos.values():
        assert c.title and c.title.startswith("Diff: "), c.id
        assert c.description, c.id


def test_keys_resolve_while_the_diff_page_has_focus() -> None:
    km = Keymap()
    km.set_layer("default", load_bindings(package_data_dir() / "default_keymap.jsonc", source="d"))
    expect = {
        ("alt+f5",): "diff.next_change",
        ("alt+shift+f5",): "diff.prev_change",
        ("ctrl+k", "ctrl+s"): "diff.stage_selection",
        ("ctrl+k", "ctrl+shift+s"): "diff.unstage_selection",
        ("ctrl+k", "ctrl+z"): "diff.discard_selection",
        ("f12",): "diff.open_in_editor",
        ("ctrl+k", "ctrl+m"): "review.mark_hunk",
        ("ctrl+k", "ctrl+shift+m"): "review.unmark_hunk",
        ("ctrl+k", "ctrl+j"): "review.next_unreviewed",
        ("ctrl+k", "ctrl+shift+j"): "review.prev_unreviewed",
    }
    for focused, editor in ((True, False), (False, True)):
        ctx = {"diff_focus": focused, "editor_focus": editor, "has_open_views": True}
        for seq, command in expect.items():
            res = KeyResolver(km)
            out = None
            for k in seq:
                out = res.feed(k, ctx)
            got = out.binding.command if out is not None and out.binding is not None else None
            if focused:
                assert got == command, seq
            else:
                assert got != command, seq  # the editor keeps its own meaning
    assert "diff_focus" in CONTEXT_KEYS


def test_the_page_hands_these_keys_back() -> None:
    for key in ("alt+f5", "alt+shift+f5", "ctrl+k", "f12"):
        assert not rules.page_owns_key(key), key


def test_no_ctrl_alt_letters() -> None:
    """Ctrl+Alt+letter is AltGr on Polish (and other) keyboards: a diff page hands bound keys
    back to the editor, so such a binding would eat "ń" typed into a comment."""
    for b in load_bindings(package_data_dir() / "default_keymap.jsonc", source="d"):
        if b.command.startswith("diff."):
            first = b.keys[0]
            assert not ("ctrl+alt+" in first and len(first.rsplit("+", 1)[-1]) == 1), b


class _Tab:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.focused = 0
        self.controller = self
        self.page = self

    def find(self, action: str) -> None:
        self.sent.append(action)

    def focus_page(self) -> None:
        self.focused += 1


def test_find_commands_work_on_a_diff_tab_and_keep_the_editor_behaviour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    infos = {c.id: c for c in find_cmds.commands}
    tab: _Tab | None = _Tab()
    monkeypatch.setattr(find_cmds, "_diff_tab", lambda _ctx: tab)
    ctx: Any = SimpleNamespace(view=None, window=None)

    def enabled(cid: str, c: Any) -> bool:
        check = infos[cid].is_enabled
        assert check is not None
        return check(c)

    for cid, action in (("find.show", "show"), ("find.next", "next"), ("find.prev", "prev")):
        assert enabled(cid, ctx)  # a diff tab, no editor view
        infos[cid].func(ctx)
        assert tab is not None and tab.sent[-1] == action
    assert tab is not None and tab.focused == 1  # only find.show moves the focus into the page
    assert not enabled("find.show_replace", ctx)  # replace stays editor-only
    tab = None
    assert not enabled("find.show", ctx)  # neither a view nor a diff tab
    assert enabled("find.next", SimpleNamespace(view=object(), window=None))
