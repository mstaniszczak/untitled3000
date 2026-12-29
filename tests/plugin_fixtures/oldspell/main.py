"""A plugin that uses a retired Plugin API spelling (test fixture) — uses only
untitled3000.api. The retired call is on line 11 (``CALL_LINE`` in the tests): the API
warnings tab must name exactly that line."""

from __future__ import annotations

from untitled3000 import api


def activate(ctx: api.PluginContext) -> None:
    ctx.on_will_save(lambda save: None, languages=["python"])  # retired: syntaxes=
