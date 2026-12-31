"""Modal questions of the MicroPython UI (one module, so tests can answer them by
monkeypatching these functions)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import wx

if TYPE_CHECKING:
    from untitled3000.core.mpy_sync import SyncPlan
    from untitled3000.ui.micropython.flash import FlashController, FlashRequest

TITLE = "MicroPython"


def confirm(parent: wx.Window | None, message: str, *, action: str = "OK") -> bool:
    """Yes/No question with ``action`` on the Yes button (default: Cancel)."""
    dlg = wx.MessageDialog(
        parent, message, TITLE, wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING | wx.CENTRE
    )
    dlg.SetYesNoLabels(action, "Cancel")
    try:
        return dlg.ShowModal() == wx.ID_YES
    finally:
        dlg.Destroy()


def show_info(parent: wx.Window | None, title: str, text: str) -> None:
    """A read-only text with an OK button."""
    dlg = wx.MessageDialog(parent, text, f"{TITLE}: {title}", wx.OK | wx.ICON_INFORMATION)
    try:
        dlg.ShowModal()
    finally:
        dlg.Destroy()


def ask_text(parent: wx.Window | None, prompt: str, value: str = "") -> str | None:
    """One line of text (None = cancelled or empty)."""
    dlg = wx.TextEntryDialog(parent, prompt, TITLE, value)
    try:
        if dlg.ShowModal() != wx.ID_OK:
            return None
        return dlg.GetValue().strip() or None
    finally:
        dlg.Destroy()


def choose_files(parent: wx.Window | None, directory: Path | None) -> list[Path]:
    """Local files to upload (empty = cancelled)."""
    dlg = wx.FileDialog(
        parent,
        "Upload to the board",
        defaultDir=str(directory or ""),
        style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST,
    )
    try:
        if dlg.ShowModal() != wx.ID_OK:
            return []
        return [Path(p) for p in dlg.GetPaths()]
    finally:
        dlg.Destroy()


def choose_save_path(parent: wx.Window | None, name: str, directory: Path | None) -> Path | None:
    """Where to save a downloaded board file."""
    dlg = wx.FileDialog(
        parent,
        "Download from the board",
        defaultDir=str(directory or ""),
        defaultFile=name,
        style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT,
    )
    try:
        return Path(dlg.GetPath()) if dlg.ShowModal() == wx.ID_OK else None
    finally:
        dlg.Destroy()


def choose_csv_path(parent: wx.Window | None, name: str, directory: Path | None) -> Path | None:
    """Where to save the Live chart's CSV (None = cancelled)."""
    dlg = wx.FileDialog(
        parent,
        "Export the Live chart as CSV",
        defaultDir=str(directory or ""),
        defaultFile=name,
        wildcard="CSV (*.csv)|*.csv|All files|*",
        style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT,
    )
    try:
        return Path(dlg.GetPath()) if dlg.ShowModal() == wx.ID_OK else None
    finally:
        dlg.Destroy()


def show_text(parent: wx.Window | None, title: str, text: str) -> None:
    """A read-only, copyable text (stub advice)."""
    dlg = wx.Dialog(
        parent, title=title, size=(760, 460), style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER
    )
    box = wx.TextCtrl(dlg, value=text, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP)
    box.SetFont(wx.Font(wx.FontInfo(9).Family(wx.FONTFAMILY_TELETYPE)))
    s = wx.BoxSizer(wx.VERTICAL)
    s.Add(box, 1, wx.EXPAND | wx.ALL, 8)
    s.Add(dlg.CreateButtonSizer(wx.OK), 0, wx.EXPAND | wx.BOTTOM | wx.LEFT | wx.RIGHT, 8)
    dlg.SetSizer(s)
    try:
        dlg.ShowModal()
    finally:
        dlg.Destroy()


def flash_firmware(parent: wx.Window | None, ctl: FlashController) -> FlashRequest | None:
    """The Flash Firmware dialog (None = cancelled)."""
    from untitled3000.ui.micropython import flash

    return flash.ask(parent, ctl)


def show_flash_failure(
    parent: wx.Window | None, message: str, hint: str, log: str, *, retry: bool = False
) -> bool:
    """A failed flash: the short message, the troubleshooting hint and the tool's log behind
    a Details button. Returns True when Retry was chosen (offered when ``retry``)."""
    dlg = wx.Dialog(
        parent,
        title="Flashing failed",
        style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
    )
    text = message + (f"\n\n{hint}" if hint else "")
    label = wx.StaticText(dlg, label=text)
    label.Wrap(480)
    details = wx.TextCtrl(
        dlg,
        value=log or "(no output)",
        size=(560, 220),
        style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP,
    )
    details.SetFont(wx.Font(wx.FontInfo(9).Family(wx.FONTFAMILY_TELETYPE)))
    details.Hide()
    toggle = wx.Button(dlg, label="Details")
    buttons = wx.BoxSizer(wx.HORIZONTAL)
    buttons.Add(toggle)
    buttons.AddStretchSpacer(1)
    if retry:
        again = wx.Button(dlg, wx.ID_RETRY, "Retry")
        again.Bind(wx.EVT_BUTTON, lambda e: dlg.EndModal(wx.ID_RETRY))
        buttons.Add(again, 0, wx.RIGHT, 8)
    close = wx.Button(dlg, wx.ID_CLOSE, "Close")
    close.Bind(wx.EVT_BUTTON, lambda e: dlg.EndModal(wx.ID_CLOSE))
    buttons.Add(close)
    s = wx.BoxSizer(wx.VERTICAL)
    s.Add(label, 0, wx.EXPAND | wx.ALL, 12)
    s.Add(details, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 12)
    s.Add(buttons, 0, wx.EXPAND | wx.ALL, 12)

    def toggled(_: wx.CommandEvent) -> None:
        details.Show(not details.IsShown())
        toggle.SetLabel("Hide details" if details.IsShown() else "Details")
        dlg.Layout()
        dlg.Fit()

    toggle.Bind(wx.EVT_BUTTON, toggled)
    dlg.SetSizerAndFit(s)
    dlg.SetEscapeId(wx.ID_CLOSE)
    try:
        return dlg.ShowModal() == wx.ID_RETRY
    finally:
        dlg.Destroy()


def review_sync(parent: wx.Window | None, plan: SyncPlan, target: str = "") -> set[str] | None:
    """The sync plan with a checkbox per upload / delete. Returns the ``rel`` paths to
    apply (None = cancelled). ``target``: the name of the project target (several targets)."""
    dlg = SyncDialog(parent, plan, target)
    try:
        if dlg.ShowModal() != wx.ID_OK:
            return None
        return dlg.selected()
    finally:
        dlg.Destroy()


class SyncDialog(wx.Dialog):
    """Uploads (new / changed) and deletes are checked; unchanged files, files only on
    the board and conflicts are listed for information."""

    def __init__(self, parent: wx.Window | None, plan: SyncPlan, target: str = "") -> None:
        self.target = target
        super().__init__(
            parent,
            title=f"Sync to the board ({target})" if target else "Sync to the board",
            size=(720, 520),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        from untitled3000.core.mpy_sync import human_size

        self.plan = plan
        self.head = wx.StaticText(self, label=self._head_text(plan))
        self.actions = [i for i in plan.items if i.action in ("upload", "delete")]
        labels = []
        for i in self.actions:
            verb = "upload" if i.action == "upload" else "DELETE"
            name = f"{i.source} → {i.rel}" if i.source else i.rel
            labels.append(f"{verb}  {name}  ({human_size(i.size)}, {i.reason})")
        self.list = wx.CheckListBox(self, choices=labels)
        for n in range(len(labels)):
            self.list.Check(n, True)
        self.list.Bind(wx.EVT_CHECKLISTBOX, lambda _e: self._refresh_head())
        self.Bind(wx.EVT_BUTTON, self._on_sync, id=wx.ID_OK)
        info_lines = []
        for i in plan.items:
            if i.action == "unchanged":
                info_lines.append(f"unchanged  {i.rel}  ({i.reason})")
            elif i.action == "keep":
                info_lines.append(f"only on the board  {i.rel}")
            elif i.action == "conflict":
                info_lines.append(f"CONFLICT  {i.rel}  ({i.reason})")
        info = wx.TextCtrl(
            self, value="\n".join(info_lines), style=wx.TE_MULTILINE | wx.TE_READONLY
        )
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(self.head, 0, wx.EXPAND | wx.ALL, 8)
        s.Add(wx.StaticText(self, label="Changes:"), 0, wx.LEFT | wx.RIGHT, 8)
        s.Add(self.list, 3, wx.EXPAND | wx.ALL, 8)
        if info_lines:
            s.Add(wx.StaticText(self, label="Not copied:"), 0, wx.LEFT | wx.RIGHT, 8)
            s.Add(info, 2, wx.EXPAND | wx.ALL, 8)
        else:
            info.Hide()
        buttons = self.CreateButtonSizer(wx.OK | wx.CANCEL)
        s.Add(buttons, 0, wx.EXPAND | wx.ALL, 8)
        ok = self.FindWindow(wx.ID_OK)
        if ok is not None:
            ok.SetLabel("Sync")
        self.SetSizer(s)

    def _head_text(self, plan: SyncPlan) -> str:
        text = f"{plan.local_root}  →  board {plan.device_root}\n{plan.summary()}"
        if self.target:
            text = f"Target {self.target}: {text}"
        est = plan.flash_estimate()
        if est is not None:
            text += f"\n{est.line()}" + ("" if est.fits else "  (does not fit)")
        return text

    def _chosen_plan(self) -> SyncPlan:
        from untitled3000.ui.micropython.model import filter_plan

        return filter_plan(self.plan, self.selected())

    def _refresh_head(self) -> None:
        self.head.SetLabel(self._head_text(self._chosen_plan()))
        self.Layout()

    def _on_sync(self, event: wx.CommandEvent) -> None:
        est = self._chosen_plan().flash_estimate()
        if est is not None and not est.fits:
            warn = est.warning() or ""
            if not confirm(self, f"{warn}\n\nUpload anyway?", action="Upload anyway"):
                return
        event.Skip()

    def selected(self) -> set[str]:
        return {self.actions[n].rel for n in range(len(self.actions)) if self.list.IsChecked(n)}
