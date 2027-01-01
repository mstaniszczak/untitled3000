"""Keystroke latency in an editor while the Git Log reads a big history (budget p95 16 ms;
bench/keystroke.py has the method: the key takes the editor's own path, synchronous repaint).
The numbers are printed, not asserted (a shared machine makes them noise)."""

from __future__ import annotations

import statistics
import time
from pathlib import Path
from typing import Any

import pytest
import wx

from tests.ui.conftest import pump
from tests.ui.test_git_log_ui import bulk_commits, open_log
from tests.ui.test_git_log_ui import repo as repo
from tests.ui.test_git_ui import _git_isolation as _git_isolation

pytestmark = pytest.mark.gui

COMMITS = 50_000


def _press(frame: Any, view: wx.Window, ch: str) -> None:
    def ev(kind: int, code: int) -> wx.KeyEvent:
        e = wx.KeyEvent(kind)
        e.SetEventObject(view)
        e.SetId(view.GetId())
        e.SetKeyCode(code)
        e.SetUnicodeKey(code)
        return e

    hook = ev(wx.wxEVT_CHAR_HOOK, ord(ch.upper()))
    frame._on_char_hook(hook)
    if hook.GetSkipped():
        if not view.ProcessWindowEvent(ev(wx.wxEVT_KEY_DOWN, ord(ch.upper()))):
            view.ProcessWindowEvent(ev(wx.wxEVT_CHAR, ord(ch)))
        view.ProcessWindowEvent(ev(wx.wxEVT_KEY_UP, ord(ch.upper())))


def test_typing_while_a_big_history_loads_is_reported(u3k: Any, repo: Path) -> None:
    pane = open_log(u3k, repo, log={"max_commits": 200_000})
    ctl = pane.controller
    bulk_commits(repo, COMMITS)  # the history grows behind the open log: one big read follows
    u3k.new_file()
    view = u3k.active_view()
    view.SetFocus()
    text = "thequickbrownfoxjumpsoverthelazydog" * 3

    def type_text(*, while_loading: bool = False) -> list[float]:
        out: list[float] = []
        keys = text * 12 if while_loading else text
        for ch in keys:
            if while_loading and not ctl.loading:
                break
            t0 = time.perf_counter()
            _press(u3k, view, ch)
            wx.GetApp().ProcessPendingEvents()
            view.Update()
            out.append((time.perf_counter() - t0) * 1000)
            pump(lambda: False, timeout=0.03)  # the loop (portions, paints) runs between keys
        out.sort()
        return out

    base = type_text()
    ctl.reload()  # the big load starts again, progressively, while we type
    assert ctl.loading
    times = type_text(while_loading=True)  # keys only while the list is being read
    assert times, "the load was over before the first key"
    assert view.GetLength() >= len(text) + len(times), "the keys did not reach the editor"
    p95 = times[int(len(times) * 0.95) - 1]
    base95 = base[int(len(base) * 0.95) - 1]
    print(
        f"keystroke, {COMMITS}-commit Git Log: idle p95 {base95:.1f} ms; while it loads "
        f"median {statistics.median(times):.1f} ms, p95 {p95:.1f} ms, max {times[-1]:.1f} ms "
        f"({len(times)} keys during the load)"
    )
    # report only: the timing of a shared machine proves nothing; what is checked is that the
    # keys reached the editor (above) and the load still finishes
    assert pump(lambda: ctl.model.complete and len(ctl.model) > COMMITS, timeout=60)
    assert pump(lambda: ctl.model.complete and len(ctl.model) > COMMITS, timeout=60)
