"""Line Tools commands: written against ``untitled3000.api`` only, like any plugin."""

from __future__ import annotations

from collections.abc import Callable

from untitled3000 import api

from .lines import line_blocks, reverse_lines, sort_lines, split_eol, unique_lines

_ctx: api.PluginContext | None = None


def activate(ctx: api.PluginContext) -> None:
    global _ctx
    _ctx = ctx
    ctx.on_dispose(_forget)


def _forget() -> None:
    global _ctx
    _ctx = None


def _case_sensitive() -> bool:
    return bool(_ctx.settings.get_own("case_sensitive", True)) if _ctx is not None else True


def _apply(view: api.View, transform: Callable[[list[str]], list[str]]) -> None:
    """Transform the line blocks of the selections as one multi-edit."""
    sels = []
    for r in view.selections():
        first = view.line_of(r.begin)
        last = view.line_of(r.end)
        end_col = r.end - view.line_region(last).begin
        sels.append((first, last, end_col, r.empty))
    blocks = line_blocks(sels, view.line_count())
    edits: list[tuple[int, int, str]] = []
    done: list[tuple[int, int, int]] = []  # (begin, old length, new length), first block first
    for first, last in blocks:
        region = api.Region(view.line_region(first).begin, view.line_region(last).end)
        old = view.substr(region)
        lines, eol = split_eol(old)
        text = eol.join(transform(lines))
        if text != old:
            edits.append((region.begin, region.end, text))
        done.append((region.begin, len(old), len(text)))
    if len(sels) == 1 and sels[0][3]:
        # one caret: the whole file is the block; like the old replace, the caret goes to the
        # block's start when the text changed and stays where it was when it did not
        if edits:
            view.apply_edits(edits, selections=[(edits[0][0], edits[0][0])])
        return
    # keep the processed lines selected; earlier blocks shift the later ones
    shift = 0
    out = []
    for begin, old_len, new_len in done:
        out.append((begin + shift, begin + shift + new_len))
        shift += new_len - old_len
    view.apply_edits(edits, selections=out)


@api.command("line_tools.sort_lines", kind="text")
def sort(c: api.CommandContext, reverse: bool = False) -> None:
    """Sort the lines of each selection (or of the whole file) alphabetically."""
    assert c.view is not None
    cs = _case_sensitive()
    _apply(c.view, lambda lines: sort_lines(lines, case_sensitive=cs, reverse=reverse))


@api.command("line_tools.reverse_lines", kind="text")
def reverse(c: api.CommandContext) -> None:
    """Reverse the order of the lines of each selection (or of the whole file)."""
    assert c.view is not None
    _apply(c.view, reverse_lines)


@api.command("line_tools.unique_lines", kind="text")
def unique(c: api.CommandContext) -> None:
    """Remove duplicate lines (keeps the first one) in each selection (or the whole file)."""
    assert c.view is not None
    cs = _case_sensitive()
    _apply(c.view, lambda lines: unique_lines(lines, case_sensitive=cs))
