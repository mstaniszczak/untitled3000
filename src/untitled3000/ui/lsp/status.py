"""The LSP status bar field and the "Language Servers" details text (pure, wx-free).

The field follows a project's servers through their start (docs/user/lsp.md):

* ``LSP: starting basedpyright...`` — the process is being spawned;
* ``LSP: initializing basedpyright...`` — it runs, ``initialize`` is pending;
* ``basedpyright: Indexing — 120/800 files 15%`` — ``$/progress`` work done progress, with
  the server's percentage, or animated dots when it sends none (never a made-up number);
* ``LSP: ready`` for a few seconds once every server runs, then the usual
  ``LSP: basedpyright, ruff`` (the bridge puts the error / warning counts in front);
* ``LSP: ruff crashed`` (restarting / gave up);
* ``LSP: ruff not installed`` — its command was not found (shown after the running
  servers: ``LSP: basedpyright · ruff not installed``).

:func:`status` returns the text and when to render again (animation, the end of the
"ready" moment); the bridge owns the timer.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from untitled3000.services.lsp.servers import TSC_OLD_MARK

READY_SECONDS = 3.0  # "LSP: ready" stays this long before the server names come back
TICK_SECONDS = 0.4  # animation step of the dots
_STARTING = ("starting", "initializing")


@dataclass(frozen=True, slots=True)
class StatusText:
    text: str
    refresh_in: float | None = None  # seconds until the text changes by itself


def dots(tick: int) -> str:
    """Indeterminate progress: ``.``, ``..``, ``...`` (padded, so the text doesn't jump)."""
    n = tick % 3 + 1
    return "." * n + " " * (3 - n)


def progress_text(server: str, title: str | None, message: str | None, pct: int | None) -> str:
    head = title or message or "working"
    if message and title and message != title:
        head = f"{title} — {message}"
    return f"{server}: {head}" + (f" {pct}%" if pct is not None else "")


def status(
    states: Mapping[str, Any],
    progress: Sequence[Any],
    *,
    ready_at: float | None,
    now: float,
    tick: int = 0,
) -> StatusText:
    """``states``: server → ``ServerStateEvent`` (``state``, ``will_restart``);
    ``progress``: active ``ProgressEvent``\\ s, oldest first; ``ready_at``: when the last
    server became ready (monotonic seconds)."""
    crashed = [s for s, st in states.items() if st.state == "crashed"]
    if crashed:
        return StatusText("LSP: " + ", ".join(crashed) + " crashed")
    if progress:
        p = progress[-1]
        text = progress_text(p.server, p.title, p.message, p.percentage)
        if p.percentage is None:
            return StatusText(text + " " + dots(tick), TICK_SECONDS)
        return StatusText(text)
    for phase in _STARTING:
        names = [s for s, st in states.items() if st.state == phase]
        if names:
            return StatusText(f"LSP: {phase} {', '.join(names)}{dots(tick)}", TICK_SECONDS)
    running = [s for s, st in states.items() if st.state == "running"]
    missing = [s for s, st in states.items() if st.state == "missing"]
    old = [s for s in missing if TSC_OLD_MARK in (getattr(states[s], "message", "") or "")]
    absent = [s for s in missing if s not in old]
    parts = ([f"{', '.join(absent)} not installed"] if absent else []) + [
        f"{s}: tsc older than 7" for s in old
    ]
    tail = ", ".join(parts)
    if not running:
        return StatusText(f"LSP: {tail}" if tail else "")
    if ready_at is not None and now - ready_at < READY_SECONDS:
        return StatusText("LSP: ready", READY_SECONDS - (now - ready_at) + 0.05)
    return StatusText("LSP: " + ", ".join(running) + (f" · {tail}" if tail else ""))


def starting_servers(states: Mapping[str, Any]) -> list[str]:
    """Servers still starting / initializing (requests to them wait until they are up)."""
    return [s for s, st in states.items() if st.state in _STARTING]


def details_text(
    root: str,
    servers: Iterable[Any],
    *,
    progress: Sequence[Any] = (),
    logs: Mapping[str, Iterable[str]] | None = None,
    messages: Mapping[str, str] | None = None,
    extra: Sequence[str] = (),
) -> str:
    """The "Language Servers" tab: one block per configured server (``ServerDetails``),
    then the ``extra`` lines other features add (e.g. Docker support's container
    packages)."""
    logs = logs or {}
    messages = messages or {}
    lines = [f"Language servers of {root}", ""]
    any_server = False
    for d in servers:
        any_server = True
        info = " ".join(x for x in (d.server_info.get("name"), d.server_info.get("version")) if x)
        head = f"{d.name} — {d.state}" + (" (gave up)" if d.gave_up else "")
        lines.append(head)
        lines.append(f"  languages: {', '.join(d.languages) or '-'}")
        lines.append(f"  command:   {' '.join(d.command)}")
        if getattr(d, "bundled", False):
            lines.append("  source:    bundled with the editor (no project / PATH copy found)")
        if d.pid is not None:
            lines.append(f"  pid:       {d.pid}")
        if info:
            lines.append(f"  server:    {info}")
        if d.encoding:
            lines.append(f"  positions: {d.encoding}")
        lines.extend(f"  note:      {n}" for n in d.notes)  # a language pack's hook
        msg = messages.get(d.name, "").strip()
        if msg and d.state == "crashed":
            lines.append(f"  last error: {msg.splitlines()[-1]}")
        elif msg and d.state == "missing":
            lines.append(f"  not installed: {msg.splitlines()[-1]}")
        for p in progress:
            if p.server == d.name:
                parts = [x for x in (p.title, p.message) if x]
                if p.percentage is not None:
                    parts.append(f"{p.percentage}%")
                lines.append("  progress:  " + " ".join(parts))
        recent = list(logs.get(d.name, ()))
        if recent:
            lines.append("  recent log:")
            lines.extend("    " + ln for ln in recent)
        if d.stderr:
            lines.append("  stderr (last lines):")
            lines.extend("    " + ln for ln in d.stderr)
        lines.append("")
    if not any_server:
        lines.append("No language server is configured (setting lsp.servers).")
    if extra:
        lines += ["", *extra]
    return "\n".join(lines).rstrip() + "\n"
