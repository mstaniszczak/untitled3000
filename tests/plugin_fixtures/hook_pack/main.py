"""The hook pack's code: activation and a command that asks its server (ctx.lsp)."""

from pathlib import Path

from untitled3000 import api

ctx: api.PluginContext | None = None


def activate(c: api.PluginContext) -> None:
    global ctx
    ctx = c


@api.command("hook_pack.switch_header_source", title="Hooky: Switch Header / Source", kind="text")
def switch_header_source(c: api.CommandContext) -> None:
    """Open the counterpart the server names (``.hky`` ↔ ``.hkh``)."""
    assert ctx is not None and c.view is not None and c.window is not None
    window = c.window

    def opened(r: api.LspResponse) -> None:
        if isinstance(r.result, str):
            window.open_file(Path.from_uri(r.result))
        else:
            window.status_message("no counterpart")

    try:
        params = {"uri": ctx.lsp.uri(c.view)}
    except api.LspError as e:
        window.status_message(f"switch failed: {e}")
        return
    ctx.lsp.request(c.view, "textDocument/switchSourceHeader", params, text_document=False).then(
        opened, lambda e: window.status_message(f"switch failed: {e}")
    )
