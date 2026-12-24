"""A plugin that uses a retired Plugin API spelling (test fixture) — uses only
untitled3000.api. ``USE_LINE`` is the line of the retired call, which the tests look for in
the API warnings tab."""

from __future__ import annotations

from untitled3000 import api


def activate(ctx: api.PluginContext) -> None:
    ctx.on_will_save(lambda save: None, languages=["python"])  # retired: syntaxes=
