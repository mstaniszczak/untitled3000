"""Small modal questions of the git UI (one place, so tests can answer them)."""

from __future__ import annotations

import wx


def confirm(parent: wx.Window | None, message: str, *, action: str = "Discard") -> bool:
    """Yes/No question with ``action`` on the Yes button (default: No)."""
    dlg = wx.MessageDialog(
        parent, message, "Git", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING | wx.CENTRE
    )
    dlg.SetYesNoLabels(action, "Cancel")
    try:
        return dlg.ShowModal() == wx.ID_YES
    finally:
        dlg.Destroy()


def ask_text(parent: wx.Window | None, prompt: str, value: str = "") -> str | None:
    """One line of text (None = cancelled)."""
    dlg = wx.TextEntryDialog(parent, prompt, "Git", value)
    try:
        if dlg.ShowModal() != wx.ID_OK:
            return None
        return dlg.GetValue().strip() or None
    finally:
        dlg.Destroy()


def choose(parent: wx.Window | None, message: str, choices: list[str]) -> int | None:
    """One of ``choices`` (index; None = cancelled); the first is preselected."""
    dlg = wx.SingleChoiceDialog(parent, message, "Git", choices)
    try:
        dlg.SetSelection(0)
        if dlg.ShowModal() != wx.ID_OK:
            return None
        return int(dlg.GetSelection())
    finally:
        dlg.Destroy()


def ask_tag(parent: wx.Window | None, prompt: str) -> tuple[str, str] | None:
    """A tag's name and its message (empty: a light tag); None = cancelled."""
    dlg = wx.Dialog(parent, title="Git", style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
    try:
        sc = dlg.FromDIP
        name = wx.TextCtrl(dlg, size=sc(wx.Size(360, -1)))
        text = wx.TextCtrl(dlg, style=wx.TE_MULTILINE, size=sc(wx.Size(360, 90)))
        name.SetHint("Tag name")
        text.SetHint("Message (optional: with one the tag is annotated)")
        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(wx.StaticText(dlg, label=prompt), 0, wx.ALL, sc(8))
        sizer.Add(name, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, sc(8))
        sizer.Add(text, 1, wx.EXPAND | wx.ALL, sc(8))
        buttons = dlg.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL)
        sizer.Add(buttons, 0, wx.EXPAND | wx.ALL, sc(8))
        dlg.SetSizerAndFit(sizer)
        name.SetFocus()
        if dlg.ShowModal() != wx.ID_OK:
            return None
        return name.GetValue().strip(), text.GetValue().strip()
    finally:
        dlg.Destroy()
