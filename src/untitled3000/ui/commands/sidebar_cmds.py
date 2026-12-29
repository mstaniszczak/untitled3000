"""File tree commands: new file / folder, rename, delete, find in folder (ui/file_ops.py).

Target: ``path`` (the file tree's context menu passes the right-clicked item). Without it:
the selected tree item when the file tree has the focus (F2 / Delete there), otherwise the
active tab's file, otherwise the selected tree item (or the project folder).
New File / New Folder on a file create next to it (in its folder).
"""

from __future__ import annotations

from pathlib import Path

from untitled3000.core.commands import CommandContext, CommandSet
from untitled3000.core.paths import normalize_path

commands = CommandSet(owner="builtin")


def target(ctx: CommandContext, path: str | None = None) -> tuple[Path, bool] | None:
    """(path, is_dir) a sidebar command acts on (see the module docstring)."""
    w = ctx.window
    sb = w.sidebar
    if path:
        p = normalize_path(path)
        is_dir = sb.is_dir(p) if sb is not None else None
        return p, p.is_dir() if is_dir is None else is_dir  # disk only for API calls
    if sb is not None and ctx.keys.get("sidebar_focus"):
        node = sb.selected_node()
        if node is not None:
            return node
    view = ctx.view
    if view is not None and view.buffer.path is not None:
        return view.buffer.path, False
    if sb is not None:
        return sb.selected_node() or (sb.root, True)
    return None


def _folder(t: tuple[Path, bool]) -> Path:
    p, is_dir = t
    return p if is_dir else p.parent


def _can_create(ctx: CommandContext) -> bool:
    return ctx.source == "context_menu" or target(ctx) is not None


def _can_change(ctx: CommandContext) -> bool:
    if ctx.source == "context_menu":
        return True
    t = target(ctx)
    if t is None or t[0].parent == t[0]:  # drive root
        return False
    sb = ctx.window.sidebar
    return sb is None or t[0] != sb.root


@commands.command("sidebar.new_file", title="Sidebar: New File…", is_enabled=_can_create)
def new_file(ctx: CommandContext, path: str | None = None) -> None:
    """Create a file in the folder (on a file: next to it). The name is typed in the file
    tree (a dialog when the folder isn't shown there); the new file opens."""
    t = target(ctx, path)
    if t is not None:
        ctx.window.file_ops.new_item(_folder(t), False)


@commands.command("sidebar.new_folder", title="Sidebar: New Folder…", is_enabled=_can_create)
def new_folder(ctx: CommandContext, path: str | None = None) -> None:
    """Create a folder in the folder (on a file: next to it); the name is typed in the tree."""
    t = target(ctx, path)
    if t is not None:
        ctx.window.file_ops.new_item(_folder(t), True)


@commands.command("sidebar.rename", title="Sidebar: Rename…", is_enabled=_can_change)
def rename(ctx: CommandContext, path: str | None = None) -> None:
    """Rename a file or folder (in the tree: F2). Open tabs follow (title, syntax, language
    server, git); a modified tab asks Save / Don't Save / Cancel first (Don't Save keeps the
    edits in the renamed tab). Never overwrites an existing name."""
    t = target(ctx, path)
    if t is not None:
        ctx.window.file_ops.rename(*t)


@commands.command("sidebar.delete", title="Sidebar: Delete…", is_enabled=_can_change)
def delete(ctx: CommandContext, path: str | None = None) -> None:
    """Delete a file or folder (in the tree: Delete) after a confirmation: to the Recycle Bin
    on local fixed disks; WSL / network locations and removable drives (USB sticks, memory
    cards) have none, so they ask again before deleting permanently. Open unmodified tabs
    close; modified ones ask (Save As / Close / Keep)."""
    t = target(ctx, path)
    if t is not None:
        ctx.window.file_ops.delete(*t)


@commands.command(
    "sidebar.find_in_folder", title="Sidebar: Find in Folder…", is_enabled=_can_create
)
def find_in_folder(ctx: CommandContext, path: str | None = None) -> None:
    """Open Find in Files searching only this folder (on a file: its folder)."""
    t = target(ctx, path)
    if t is not None:
        ctx.window.file_ops.find_in_folder(_folder(t))


@commands.command("sidebar.open", title="Sidebar: Open File", is_enabled=_can_create)
def open_file(ctx: CommandContext, path: str | None = None) -> None:
    """Open the file in a tab (the file tree's Open; a folder is not opened)."""
    t = target(ctx, path)
    sb = ctx.window.sidebar
    if t is not None and not t[1] and sb is not None:
        sb.on_open(t[0])


@commands.command("sidebar.copy_path", title="Sidebar: Copy Full Path", is_enabled=_can_create)
def copy_path(ctx: CommandContext, path: str | None = None) -> None:
    """Copy the full path of the file or folder to the clipboard (without a `path`: the
    selected tree item, else the active tab's file)."""
    from untitled3000.ui.sidebar import copy_text

    t = target(ctx, path)
    if t is not None:
        copy_text(str(t[0]))


@commands.command("sidebar.reveal", title="Sidebar: Reveal in File Manager", is_enabled=_can_create)
def reveal(ctx: CommandContext, path: str | None = None) -> None:
    """Show the file or folder in the system file manager (Explorer, Finder; on Linux its
    folder is opened)."""
    from untitled3000.ui.sidebar import reveal as reveal_in_manager

    t = target(ctx, path)
    if t is not None:
        reveal_in_manager(t[0])
