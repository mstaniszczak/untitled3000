"""Language server commands (completion, hover, navigation, rename, formatting, actions)."""

from __future__ import annotations

from typing import Any

from untitled3000.core.commands import CommandContext, CommandSet

commands = CommandSet(owner="builtin")


def _features(ctx: CommandContext) -> Any:  # ui.lsp.features.LspFeatures
    return ctx.window.lsp.features


@commands.command("lsp.complete", title="LSP: Show Completions", kind="text")
def complete(ctx: CommandContext) -> None:
    """Ask the language server and the plugins' completion providers for completions at the
    caret, in one list (they also pop up while you type an identifier or after a trigger
    character such as `.`; `lsp.auto_complete`)."""
    if ctx.view is not None:
        _features(ctx).complete(ctx.view)


@commands.command("lsp.signature_help", title="LSP: Show Signature Help", kind="text")
def signature_help(ctx: CommandContext) -> None:
    """Show the parameters of the call around the caret, the current one highlighted (also
    shown automatically after `(` and `,`)."""
    if ctx.view is not None:
        _features(ctx).signature_help(ctx.view)


@commands.command("lsp.hover", title="LSP: Show Hover Info", kind="text")
def hover(ctx: CommandContext) -> None:
    """Show the type / documentation of the symbol at the caret and any problem there (the
    same appears when the mouse rests over code; `lsp.hover_delay_ms`). Plugins' hover
    providers add their text — also in files without a language server."""
    if ctx.view is not None:
        _features(ctx).hover(ctx.view)


@commands.command("lsp.goto_definition", title="LSP: Go to Definition", kind="text")
def goto_definition(ctx: CommandContext) -> None:
    """Jump to where the symbol at the caret is defined (several places → a list with
    preview; Ctrl+click does the same with `"editor.ctrl_click": "definition"`). Plugins'
    definition providers add their targets — also in files without a language server.
    When neither finds anything (or there is no server), the built-in lookup reads the
    project: PHP, CSS classes and JavaScript functions in HTML / Twig, CSS / SCSS and
    JavaScript (`lsp.builtin_definitions`)."""
    if ctx.view is not None:
        _features(ctx).goto(ctx.view, "definition")


@commands.command("lsp.goto_declaration", title="LSP: Go to Declaration", kind="text")
def goto_declaration(ctx: CommandContext) -> None:
    """Jump to the declaration of the symbol at the caret (where the server distinguishes it
    from the definition)."""
    if ctx.view is not None:
        _features(ctx).goto(ctx.view, "declaration")


@commands.command("lsp.goto_type_definition", title="LSP: Go to Type Definition", kind="text")
def goto_type_definition(ctx: CommandContext) -> None:
    """Jump to the definition of the type of the symbol at the caret."""
    if ctx.view is not None:
        _features(ctx).goto(ctx.view, "type_definition")


@commands.command("lsp.goto_implementation", title="LSP: Go to Implementation", kind="text")
def goto_implementation(ctx: CommandContext) -> None:
    """Jump to the implementations of the symbol at the caret (e.g. of an abstract method)."""
    if ctx.view is not None:
        _features(ctx).goto(ctx.view, "implementation")


@commands.command("lsp.find_references", title="LSP: Find References", kind="text")
def find_references(ctx: CommandContext) -> None:
    """List every use of the symbol at the caret in the project (with preview)."""
    if ctx.view is not None:
        _features(ctx).references(ctx.view)


@commands.command("lsp.switch_header_source", title="LSP: Switch Header / Source", kind="text")
def switch_header_source(ctx: CommandContext) -> None:
    """C / C++: open the header of the current source file, or the source of the current
    header. Asks clangd first; without an answer, looks for a file of the same name next to
    it or in the paired folder (`include` ↔ `src`)."""
    if ctx.view is not None:
        _features(ctx).switch_header_source(ctx.view)


@commands.command("lsp.rename", title="LSP: Rename Symbol…", kind="text")
def rename(ctx: CommandContext) -> None:
    """Rename the symbol at the caret everywhere it is used: open tabs change as one undo
    step each, other files of the project are edited on disk — all of them or none, and
    not when the text changed since the rename was asked for."""
    if ctx.view is not None:
        _features(ctx).rename(ctx.view)


@commands.command("lsp.format_document", title="LSP: Format Document", kind="text")
def format_document(ctx: CommandContext) -> None:
    """Format the whole file with the language server's formatter (e.g. ruff for Python)."""
    if ctx.view is not None:
        _features(ctx).format(ctx.view)


@commands.command("lsp.format_selection", title="LSP: Format Selection", kind="text")
def format_selection(ctx: CommandContext) -> None:
    """Format only the selected lines (the whole file without a selection)."""
    if ctx.view is not None:
        _features(ctx).format(ctx.view, selection=True)


@commands.command("lsp.code_actions", title="LSP: Code Actions…", kind="text")
def code_actions(ctx: CommandContext) -> None:
    """Quick fixes and refactorings for the caret / selection (fix a problem, add a missing
    import, organize imports, `noqa` …) — pick one from the list."""
    if ctx.view is not None:
        _features(ctx).code_actions(ctx.view)


@commands.command("lsp.next_problem", title="LSP: Next Problem")
def next_problem(ctx: CommandContext) -> None:
    """Move to the next error / warning in this file, then in the next file with problems."""
    _features(ctx).next_problem(ctx.view, forward=True)


@commands.command("lsp.prev_problem", title="LSP: Previous Problem")
def prev_problem(ctx: CommandContext) -> None:
    """Move to the previous error / warning (wraps to the previous file with problems)."""
    _features(ctx).next_problem(ctx.view, forward=False)


@commands.command("lsp.restart_servers", title="LSP: Restart Language Servers")
def restart_servers(ctx: CommandContext) -> None:
    """Stop the language servers of the current project; they start again for the open
    tabs (use after installing packages or changing the server's configuration)."""
    bridge = ctx.window.lsp
    proj = bridge.active_project()
    if proj is None:
        ctx.window.set_status_message("No language servers are running")
        return
    views = [
        v for v in ctx.window.all_views() if v.lsp_doc is not None and v.lsp_doc.project is proj
    ]
    for v in views:
        bridge.detach(v)
    for v in views:
        bridge.attach(v)
    ctx.window.set_status_message("Language servers restarted")


@commands.command("lsp.show_servers", title="LSP: Show Language Servers")
def show_servers(ctx: CommandContext) -> None:
    """Open a read-only tab about the current project's language servers: state (starting,
    initializing, running, crashed), process id, command line, server name and version,
    position encoding, progress, recent log messages and the last lines of stderr — what to
    look at when a server does not start or misbehaves (also: click the LSP status field)."""
    ctx.window.lsp.show_details()


# -- completion list keys (bound with `completion_visible`) ------------------------------------
@commands.command("completion.select_next")
def completion_select_next(ctx: CommandContext) -> None:
    """Completion list: highlight the next item."""
    _features(ctx).completion_move(1)


@commands.command("completion.select_prev")
def completion_select_prev(ctx: CommandContext) -> None:
    """Completion list: highlight the previous item."""
    _features(ctx).completion_move(-1)


@commands.command("completion.page_down")
def completion_page_down(ctx: CommandContext) -> None:
    """Completion list: one page down."""
    _features(ctx).completion_move(10)


@commands.command("completion.page_up")
def completion_page_up(ctx: CommandContext) -> None:
    """Completion list: one page up."""
    _features(ctx).completion_move(-10)


@commands.command("completion.accept")
def completion_accept(ctx: CommandContext) -> None:
    """Completion list: insert the highlighted item."""
    _features(ctx).completion_accept()


@commands.command("completion.cancel")
def completion_cancel(ctx: CommandContext) -> None:
    """Completion list: close it."""
    _features(ctx).completion_cancel()
