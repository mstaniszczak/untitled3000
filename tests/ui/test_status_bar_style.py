"""The status bar's style: no ``wxSTB_SHOW_TIPS`` (wx asserts when ``on_motion`` sets a
tooltip by hand on a bar that shows tips of its own); the rest of the default stays."""

from __future__ import annotations

import wx

from untitled3000.ui.status_bar import BAR_STYLE


def test_the_bar_does_not_show_tips_of_its_own() -> None:
    assert not BAR_STYLE & wx.STB_SHOW_TIPS
    assert BAR_STYLE == wx.STB_DEFAULT_STYLE ^ wx.STB_SHOW_TIPS
    assert BAR_STYLE & wx.STB_ELLIPSIZE_END and BAR_STYLE & wx.STB_SIZEGRIP
