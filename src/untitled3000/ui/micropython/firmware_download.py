"""The "Download…" dialog of Flash Firmware: pick a release (and a variant) from the official
micropython.org page of the board and fetch it into the cache. Nothing is read or downloaded
until the dialog opens / the user clicks Download; all I/O runs on the AsyncRuntime
(``services/micropython/flash/download``), progress comes back through the dispatcher.

``result`` is the :class:`~untitled3000.services.micropython.flash.download.DownloadedFirmware`
once a download succeeded; the Flash dialog then validates the file like any chosen one. When the
page has no link of the known shape (its layout changed) the dialog says so and offers the page
in the browser — it never guesses a URL.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import wx

from untitled3000.core import mpy_firmware_index as index
from untitled3000.core import mpy_flash_ui as flash_ui
from untitled3000.core.async_bridge import run_async
from untitled3000.core.mpy_boards import Board
from untitled3000.core.mpy_firmware_index import FirmwareFile
from untitled3000.services.micropython.flash.download import DownloadedFirmware, DownloadError
from untitled3000.services.micropython.flash.models import FlashCancel

if TYPE_CHECKING:
    from untitled3000.ui.micropython.flash import FlashController

log = logging.getLogger(__name__)


class FirmwareDownloadDialog(wx.Dialog):
    def __init__(self, parent: wx.Window | None, ctl: FlashController, board: Board) -> None:
        super().__init__(
            parent,
            title=f"Download MicroPython Firmware: {board.name}",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.ctl = ctl
        self.board = board
        self.result: DownloadedFirmware | None = None
        self.page = index.page_url(board.firmware_board or "")
        self._alive = True
        self._files: list[FirmwareFile] = []
        self._shown: list[FirmwareFile] = []  # the releases in the choice
        self._variants: list[FirmwareFile] = []  # the variants of the chosen release
        self._cancel: FlashCancel | None = None
        self._layout_changed = False

        self.status = wx.StaticText(self, label="Reading the list from micropython.org…")
        self.release = wx.Choice(self, size=(320, -1))
        self.previews = wx.CheckBox(self, label="Include preview builds")
        self.variant = wx.Choice(self, size=(320, -1))
        self.variant_label = wx.StaticText(self, label="Variant:")
        self.gauge = wx.Gauge(self, range=100, size=(320, 14))
        self.checks = wx.StaticText(self, label=flash_ui.DOWNLOAD_NOTE)
        self.download_button = wx.Button(self, label="Download")
        self.page_button = wx.Button(self, label="Open the download page")
        self.close_button = wx.Button(self, wx.ID_CANCEL, "Close")
        self.download_button.Disable()
        self.release.Disable()
        self.variant.Disable()
        self.previews.Disable()
        self._layout()
        self._bind()
        self._load()

    # -- layout / events --------------------------------------------------------------------
    def _layout(self) -> None:
        grid = wx.FlexGridSizer(0, 2, 6, 8)
        grid.AddGrowableCol(1)
        grid.Add(wx.StaticText(self, label="Version:"), 0, wx.ALIGN_CENTER_VERTICAL)
        grid.Add(self.release, 1, wx.EXPAND)
        grid.AddSpacer(0)
        grid.Add(self.previews)
        grid.Add(self.variant_label, 0, wx.ALIGN_CENTER_VERTICAL)
        grid.Add(self.variant, 1, wx.EXPAND)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.Add(self.page_button)
        buttons.AddStretchSpacer(1)
        buttons.Add(self.download_button, 0, wx.RIGHT, 8)
        buttons.Add(self.close_button)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(self.status, 0, wx.EXPAND | wx.ALL, 10)
        root.Add(grid, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)
        root.Add(self.gauge, 0, wx.EXPAND | wx.ALL, 10)
        root.Add(self.checks, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        root.Add(buttons, 0, wx.EXPAND | wx.ALL, 10)
        self.SetSizerAndFit(root)
        self.checks.Wrap(460)
        self.Fit()
        self._show_variants(False)

    def _bind(self) -> None:
        self.release.Bind(wx.EVT_CHOICE, lambda e: self._release_changed())
        self.previews.Bind(wx.EVT_CHECKBOX, lambda e: self._fill_releases())
        self.download_button.Bind(wx.EVT_BUTTON, lambda e: self._download())
        self.page_button.Bind(wx.EVT_BUTTON, lambda e: self._open_page())
        self.Bind(wx.EVT_WINDOW_DESTROY, self._destroyed)
        self.Bind(wx.EVT_CLOSE, self._closing)
        self.close_button.Bind(wx.EVT_BUTTON, lambda e: self._closing(None))

    def _destroyed(self, evt: wx.WindowDestroyEvent) -> None:
        if evt.GetEventObject() is self:
            self._alive = False
            if self._cancel is not None:
                self._cancel.cancel()
        evt.Skip()

    def _closing(self, evt: wx.CloseEvent | None) -> None:
        if self._cancel is not None:  # a download is running: stop it (nothing is cached)
            self._cancel.cancel()
        if evt is not None:
            evt.Skip()
        if self.IsModal():
            self.EndModal(wx.ID_CANCEL)
        else:
            self.Hide()

    # -- background work --------------------------------------------------------------------
    def _spawn(self, coro: Any, done: Any, failed: Any) -> None:
        app = self.ctl.app

        def ok(result: Any) -> None:
            if self._alive:
                done(result)

        def bad(exc: BaseException) -> None:
            log.warning("firmware download: %r", exc)
            if self._alive:
                failed(exc)

        run_async(app.runtime, app.dispatcher, coro, on_done=ok, on_error=bad)

    def _load(self) -> None:
        self._spawn(self.ctl.firmware_list_coro(self.board), self._got_files, self._list_failed)

    def _got_files(self, files: list[FirmwareFile]) -> None:
        self._files = files
        self.previews.Enable()
        self.release.Enable()
        self._fill_releases()

    def _list_failed(self, exc: BaseException) -> None:
        self._layout_changed = isinstance(exc, DownloadError) and exc.layout
        text = str(exc) if isinstance(exc, DownloadError) else f"Could not read the list: {exc}"
        if self._layout_changed:
            text += " Use the button below to open the page and download the file yourself."
        self.status.SetLabel(text)
        self.status.Wrap(460)
        self.Layout()
        self.Fit()

    def _fill_releases(self) -> None:
        old = self._selected_release_key()
        self._shown = index.releases(self._files, previews=bool(self.previews.GetValue()))
        self.release.Set([f.release_label for f in self._shown])
        pick = next((i for i, f in enumerate(self._shown) if f.release_key == old), 0)
        if self._shown:
            self.release.SetSelection(pick)
        self._release_changed()

    def _selected_release_key(self) -> str:
        i = self.release.GetSelection()
        return self._shown[i].release_key if 0 <= i < len(self._shown) else ""

    def _release_changed(self) -> None:
        key = self._selected_release_key()
        self._variants = index.variants_of(self._files, key) if key else []
        self.variant.Set([f.variant_label for f in self._variants])
        if self._variants:
            self.variant.SetSelection(0)
        many = len(self._variants) > 1
        self.variant.Enable(many)
        self._show_variants(many)
        self.download_button.Enable(bool(self._variants))
        if self._variants:
            self.status.SetLabel(
                f"{self.board.name}: {len(self._shown)} version(s) on micropython.org. "
                "Choose one and click Download."
            )
        elif self._files:
            self.status.SetLabel("No version to choose from: tick the preview builds.")
        self.Layout()

    def _show_variants(self, show: bool) -> None:
        self.variant.Show(show)
        self.variant_label.Show(show)
        self.Layout()

    def selected_file(self) -> FirmwareFile | None:
        i = max(0, self.variant.GetSelection())
        return self._variants[i] if i < len(self._variants) else None

    def _download(self) -> None:
        file = self.selected_file()
        if file is None or self._cancel is not None:
            return
        self._cancel = cancel = FlashCancel()
        self.download_button.Disable()
        self.release.Disable()
        self.variant.Disable()
        self.previews.Disable()
        self.gauge.SetValue(0)
        self.status.SetLabel(f"Downloading {file.filename}…")
        dispatcher = self.ctl.app.dispatcher

        def on_chunk(done: int, total: int | None) -> None:  # worker thread
            dispatcher.post_latest("mpy-fw-progress", lambda: self._progress(done, total))

        self._spawn(
            self.ctl.firmware_download_coro(file, on_chunk, cancel),
            self._downloaded,
            self._download_failed,
        )

    def _progress(self, done: int, total: int | None) -> None:
        if not self._alive:
            return
        if total:
            self.gauge.SetValue(min(100, int(100 * done / total)))
        else:
            self.gauge.Pulse()  # the size is not known: show that something happens

    def _downloaded(self, done: DownloadedFirmware) -> None:
        self._cancel = None
        self.result = done
        self.gauge.SetValue(100)
        self.status.SetLabel("Done.")
        if self.IsModal():
            self.EndModal(wx.ID_OK)

    def _download_failed(self, exc: BaseException) -> None:
        self._cancel = None
        self.gauge.SetValue(0)
        self.release.Enable()
        self.previews.Enable()
        self._release_changed()
        self.status.SetLabel(f"Download failed: {exc}")
        self.status.Wrap(460)
        self.Layout()

    def _open_page(self) -> None:
        from untitled3000.ui.external import open_external

        open_external(self.page)
