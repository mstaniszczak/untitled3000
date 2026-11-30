"""A plugin with save participants (test fixture) — uses only the stdlib and untitled3000.api.

``sort_imports`` (order 10) sorts the leading ``import`` lines on the GUI thread; ``spacing``
(order 20) puts spaces around ``=`` in a coroutine on the editor's loop, like a formatter run
as a subprocess. The tests steer them through :data:`CONFIG` and read :data:`CALLS`."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from untitled3000 import api

CONFIG: dict[str, Any] = {
    "delay": 0.0,  # seconds the spacing coroutine sleeps
    "fail": False,  # spacing raises FormatError
    "crlf": False,  # spacing answers with \r\n line ends (like black in text mode)
    "timeout": None,  # spacing's own timeout (seconds)
}
CALLS: list[tuple[str, str, str]] = []  # (participant, reason, text it got)
CANCELLED: list[str] = []


class FormatError(Exception):
    """``FormatError(message, detail)``: the editor shows the message, logs the rest."""


def sort_imports(text: str) -> str:
    lines = text.splitlines(keepends=True)
    n = 0
    while n < len(lines) and lines[n].startswith(("import ", "from ")):
        n += 1
    return "".join(sorted(lines[:n]) + lines[n:])


def spacing(text: str) -> str:
    return re.sub(r"(?m)^(\s*\w+)\s*=\s*(?=\S)", r"\1 = ", text)


def activate(ctx: api.PluginContext) -> None:
    def sort_participant(save: api.WillSave) -> str | None:
        CALLS.append(("sort_imports", save.reason, save.text))
        new = sort_imports(save.text)
        return new if new != save.text else None

    def spacing_participant(save: api.WillSave) -> Any:
        CALLS.append(("spacing", save.reason, save.text))
        text = save.text  # read on the GUI thread; the coroutine must not touch the API

        async def run() -> str:
            try:
                await asyncio.sleep(CONFIG["delay"])
            except asyncio.CancelledError:
                CANCELLED.append("spacing")
                raise
            if CONFIG["fail"]:
                raise FormatError("spacing: cannot parse", "a long detail for the log")
            out = spacing(text)
            return out.replace("\n", "\r\n") if CONFIG["crlf"] else out

        return run()

    ctx.on_will_save(sort_participant, order=10, languages=["python"])
    ctx.on_will_save(spacing_participant, order=20, languages=["python"], timeout=CONFIG["timeout"])

    @ctx.command("save_fmt.format_file", kind="text")
    def format_file(c: api.CommandContext) -> None:
        assert c.view is not None
        c.view.set_text(spacing(sort_imports(c.view.text())))
