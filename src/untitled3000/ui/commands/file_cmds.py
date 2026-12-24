"""File commands: new, open, save, close."""

from __future__ import annotations

import codecs
from dataclasses import replace
from pathlib import Path

import wx
import wx.stc as stc

from untitled3000.core.commands import CommandContext, CommandSet, has_view
from untitled3000.ui.palette import QuickItem

commands = CommandSet(owner="builtin")


@commands.command("file.new", title="File: New File")
def new_file(ctx: CommandContext) -> None:
    """Open a new untitled tab."""
    ctx.window.new_file()


@commands.command("file.open", title="File: Open…")
def open_file(ctx: CommandContext, path: str | None = None) -> None:
    """Open a file (dialog if no path is given)."""
    if path:
        ctx.window.open_file(Path(path))
        return
    view = ctx.view
    start = str(view.buffer.path.parent) if view and view.buffer.path else ""
    with wx.FileDialog(
        ctx.window,
        "Open",
        defaultDir=start,
        style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST,
    ) as dlg:
        if dlg.ShowModal() == wx.ID_OK:
            ctx.window.open_files([Path(p) for p in dlg.GetPaths()])


@commands.command("file.save", title="File: Save", is_enabled=has_view)
def save(ctx: CommandContext) -> None:
    """Save the active file (Save As for untitled files)."""
    ctx.window.save_view(ctx.view)


@commands.command("file.save_as", title="File: Save As…", is_enabled=has_view)
def save_as(ctx: CommandContext) -> None:
    """Save the active file under a new name."""
    ctx.window.save_view(ctx.view, save_as=True)


@commands.command("file.save_all", title="File: Save All")
def save_all(ctx: CommandContext) -> None:
    """Save every modified file."""
    ctx.window.save_all()


def _active_page(ctx: CommandContext) -> object | None:
    nb = ctx.window.active_notebook()
    idx = nb.GetSelection()
    return nb.GetPage(idx) if idx >= 0 else None


@commands.command(
    "file.close", title="File: Close", is_enabled=lambda c: _active_page(c) is not None
)
def close(ctx: CommandContext) -> None:
    """Close the active tab (asks to save if modified); also a diff tab or the
    documentation viewer."""
    if ctx.view is not None:
        ctx.window.close_view(ctx.view)
        return
    page = _active_page(ctx)
    if page is not None:
        from untitled3000.ui import tab_ops

        tab_ops.close_pages(ctx.window, [page])  # type: ignore[list-item]


@commands.command("file.close_all", title="File: Close All")
def close_all(ctx: CommandContext) -> None:
    """Close all tabs (asks once about modified files)."""
    ctx.window.close_all()


@commands.command("file.reopen_closed", title="File: Reopen Closed File")
def reopen_closed(ctx: CommandContext) -> None:
    """Reopen the most recently closed file."""
    ctx.window.reopen_closed()


# -- encoding / line endings -------------------------------------------------------------------
ENCODINGS: list[tuple[str, str, bool]] = [  # (label, codec, bom)
    ("UTF-8", "utf-8", False),
    ("UTF-8 with BOM", "utf-8", True),
    ("UTF-16 LE with BOM", "utf-16-le", True),
    ("UTF-16 BE with BOM", "utf-16-be", True),
    ("Windows-1250 (Central European)", "cp1250", False),
    ("Windows-1252 (Western)", "cp1252", False),
    ("ISO-8859-2 (Latin-2)", "iso8859-2", False),
    ("ISO-8859-1 (Latin-1)", "latin-1", False),
    ("CP852 (DOS Central European)", "cp852", False),
]
EOLS = [("LF (Unix)", "\n"), ("CRLF (Windows)", "\r\n"), ("CR (classic Mac)", "\r")]


def _pick(ctx: CommandContext, items: list[QuickItem], on_pick, placeholder: str) -> None:
    ctx.window.quick_panel().show(items, on_pick, placeholder=placeholder)


@commands.command("file.save_with_encoding", title="File: Save with Encoding…", is_enabled=has_view)
def save_with_encoding(
    ctx: CommandContext, encoding: str | None = None, bom: bool | None = None
) -> None:
    """Save the file in a chosen encoding (UTF-8, UTF-16, cp1250, ...)."""
    view = ctx.view
    if encoding is None:
        cur = (view.buffer.fmt.encoding, view.buffer.fmt.bom)
        items = [
            QuickItem(label, "current" if (codec, b) == cur else "", (codec, b))
            for label, codec, b in ENCODINGS
        ]

        def picked(item: QuickItem) -> None:
            codec, b = item.payload
            ctx.window.run_command("file.save_with_encoding", {"encoding": codec, "bom": b})

        _pick(ctx, items, picked, "Save with encoding…")
        return
    old = view.buffer.fmt
    view.buffer.fmt = replace(old, encoding=encoding, bom=bool(bom))
    if not ctx.window.save_view(view, sync=True):
        view.buffer.fmt = old  # e.g. characters not representable in that encoding


@commands.command(
    "file.reopen_with_encoding",
    title="File: Reopen with Encoding…",
    is_enabled=lambda c: c.view is not None and c.view.buffer.path is not None,
)
def reopen_with_encoding(ctx: CommandContext, encoding: str | None = None) -> None:
    """Reload the file from disk decoded with a chosen encoding. After a load with
    decoding errors, the encodings that read the file without errors are marked."""
    view = ctx.view
    if encoding is None:
        clean = set(view.buffer.suggested_encodings)

        def hint(codec: str) -> str:
            return "reads without errors" if codecs.lookup(codec).name in clean else ""

        items = [QuickItem(label, hint(codec), codec) for label, codec, b in ENCODINGS if not b]
        items.insert(1, QuickItem("UTF-16 LE", "", "utf-16-le"))

        def picked(item: QuickItem) -> None:
            ctx.window.run_command("file.reopen_with_encoding", {"encoding": item.payload})

        _pick(ctx, items, picked, "Reopen with encoding…")
        return
    ctx.window.reload_view(view, encoding=encoding)


def _in_conflict(ctx: CommandContext) -> bool:
    return ctx.view is not None and bool(ctx.view.buffer.conflict)


@commands.command(
    "file.reload_from_disk",
    title="File: Reload from Disk (Discard My Changes)",
    is_enabled=_in_conflict,
)
def reload_from_disk(ctx: CommandContext) -> None:
    """The "changed on disk" bar's Reload: discard the unsaved changes of this tab and load
    the file from disk. Only while the tab shows that bar."""
    view = ctx.view
    ctx.window.reload_view(view, encoding=view.buffer.fmt.encoding, confirm=False)


@commands.command(
    "file.keep_my_version",
    title="File: Keep My Version (Overwrite the Disk File on Save)",
    is_enabled=_in_conflict,
)
def keep_my_version(ctx: CommandContext) -> None:
    """The "changed on disk" bar's Keep mine: hide the bar and keep the unsaved text; the
    next save overwrites the disk file. Only while the tab shows that bar."""
    ctx.window.docs.keep_mine(ctx.view)


@commands.command(
    "file.show_disk_diff",
    title="File: Show Diff Against the File on Disk",
    is_enabled=_in_conflict,
)
def show_disk_diff(ctx: CommandContext) -> None:
    """The "changed on disk" bar's Show diff: open a diff from the file on disk to the text
    in this tab. Only while the tab shows that bar."""
    ctx.window.docs.show_disk_diff(ctx.view)


@commands.command(
    "file.reopen_as_text",
    title="File: Reopen as Text",
    is_enabled=lambda c: c.view is not None and c.view.buffer.preview_only is not None,
)
def reopen_as_text(ctx: CommandContext) -> None:
    """Open a file that a plugin shows as a preview only (a waveform, a model …) in the
    text editor instead, in the same tab position. Opening the file again later shows the
    preview again."""
    view = ctx.view
    if view is None or view.buffer.preview_only is None:
        ctx.window.set_status_message("This tab is not a preview-only tab")
        return
    ctx.window.reopen_as_text(view)


@commands.command("file.set_line_endings", title="File: Set Line Endings…", kind="text")
def set_line_endings(ctx: CommandContext, eol: str | None = None) -> None:
    """Convert all line endings in the buffer (marks it modified)."""
    view = ctx.view
    if eol is None:
        items = [
            QuickItem(label, "current" if e == view.buffer.fmt.eol else "", e) for label, e in EOLS
        ]

        def picked(item: QuickItem) -> None:
            ctx.window.run_command("file.set_line_endings", {"eol": item.payload})

        _pick(ctx, items, picked, "Line endings…")
        return
    mode = {"\n": stc.STC_EOL_LF, "\r\n": stc.STC_EOL_CRLF, "\r": stc.STC_EOL_CR}[eol]
    view.ConvertEOLs(mode)
    view.SetEOLMode(mode)
    view.buffer.fmt = replace(view.buffer.fmt, eol=eol)
    view.buffer.mixed_eol = False
    ctx.window.refresh_status()
