"""External formatters (``format.formatters``: your own and the language packs')."""

from __future__ import annotations

from typing import Any

from untitled3000.core.commands import CommandContext, CommandSet

commands = CommandSet(owner="builtin")


@commands.command("format.format_file", title="Format: Format File", kind="text")
def format_file(ctx: CommandContext, formatter: str = "") -> None:
    """Format the file with an external formatter of its language (`format.formatters`,
    language packs): one runs at once, several offer a list (argument `formatter`: a name).
    The language server's formatting is **LSP: Format Document**."""
    view = ctx.view
    if view is None:
        return
    frame: Any = ctx.window
    hub = frame.app.plugins.formatters
    syntax = view.buffer.syntax
    choices = hub.for_syntax(syntax)
    if formatter:
        choices = [f for f in choices if f.name == formatter]
        if not choices:
            frame.set_status_message(f"Format: no enabled formatter {formatter!r} for {syntax}")
            return
    if not choices:
        frame.set_status_message(
            f"Format: no formatter for {syntax} (format.formatters; LSP: Format Document "
            "uses the language server)"
        )
        return

    def run(fmt: Any) -> None:
        frame.set_status_message(f"Formatting with {fmt.title or fmt.name}…", timeout=0)
        hub.format_view(view, fmt, frame.project_root, frame.set_status_message)

    if len(choices) == 1:
        run(choices[0])
        return
    from untitled3000.ui.palette import QuickItem

    items = [QuickItem(f.title or f.name, ", ".join(f.languages), f) for f in choices]
    frame.quick_panel().show(items, lambda it: run(it.payload), placeholder="Formatter…")
