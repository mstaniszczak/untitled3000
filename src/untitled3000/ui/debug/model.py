"""Pure helpers of the debugger UI (no wx): labels, the expression under the mouse, console
history, variable paging, per-project debug state and its JSON form.

Kept free of wx so the logic is unit-tested without a window (``tests/ui/test_debug_model.py``).
"""

from __future__ import annotations

import keyword
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from untitled3000.ui.debug import PANES

if TYPE_CHECKING:
    from untitled3000.core.breakpoints import Breakpoint, BreakpointStore
    from untitled3000.core.launch import LaunchConfig, LaunchError
    from untitled3000.core.watches import WatchList

__all__ = ["PANES", "ProjectDebug"]
PAGE_SIZE = 100  # children of a big list / dict are shown in chunks of this many
VALUE_MAX = 300  # characters of a value shown in a tree row
HOVER_MAX = 2000  # characters of a value in the hover tip
_STATE_ICON = {
    "initializing": "…",
    "running": "▶",
    "stopped": "‖",
    "exited": "■",
}  # Segoe UI has these


# == per-project state ==========================================================================
def _new_store() -> BreakpointStore:
    from untitled3000.core.breakpoints import BreakpointStore  # not on the startup path

    return BreakpointStore()


def _new_watches() -> WatchList:
    from untitled3000.core.watches import WatchList

    return WatchList()


@dataclass
class ProjectDebug:
    """Debug state of one project (or the scratch window), kept in its session ``misc``."""

    store: BreakpointStore = field(default_factory=_new_store)
    watches: WatchList = field(default_factory=_new_watches)
    last_config: str | None = None  # name of the configuration started last
    hidden_panes: set[str] = field(default_factory=set)  # closed by the user while debugging
    # exception filters the adapter offered last time: (filter id, label, default) — shown in
    # the Breakpoints pane before a session has started
    filters: list[tuple[str, str, bool]] = field(default_factory=list)
    loaded: bool = False  # restored from the session (or created by a session restore)

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = self.store.to_json()
        if len(self.watches):
            out["watches"] = self.watches.to_json()
        if self.last_config:
            out["last_config"] = self.last_config
        if self.hidden_panes:
            out["hidden_panes"] = sorted(self.hidden_panes)
        if self.filters:
            out["filters"] = [list(f) for f in self.filters]
        return out

    @classmethod
    def from_json(cls, data: Any) -> ProjectDebug:
        from untitled3000.core.breakpoints import BreakpointStore
        from untitled3000.core.watches import WatchList

        d = data if isinstance(data, dict) else {}
        pd = cls(BreakpointStore.from_json(d), WatchList.from_json(d.get("watches")))
        last = d.get("last_config")
        pd.last_config = last if isinstance(last, str) and last else None
        hidden = d.get("hidden_panes")
        if isinstance(hidden, list):
            pd.hidden_panes = {h for h in hidden if isinstance(h, str) and h in PANES}
        for f in d.get("filters") or []:
            if (
                isinstance(f, list)
                and len(f) == 3
                and isinstance(f[0], str)
                and isinstance(f[1], str)
                and isinstance(f[2], bool)
            ):
                pd.filters.append((f[0], f[1], f[2]))
        pd.loaded = True
        return pd


# == labels =====================================================================================
def one_line(text: str, limit: int = VALUE_MAX) -> str:
    """A value for a tree row / list cell: newlines shown as ``⏎``, cut at ``limit``."""
    s = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ⏎ ")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def variable_label(name: str, value: str, type_: str = "") -> str:
    if not name:
        return one_line(value)
    return f"{name} = {one_line(value)}" if value != "" else name


def relative(path: str, root: str | None) -> str:
    """``path`` relative to the project ``root`` (else the path itself)."""
    if root:
        try:
            rel = os.path.relpath(path, root)
        except ValueError:  # another drive
            return path
        if not rel.startswith(".."):
            return rel
    return path


def frame_label(name: str, path: str | None, line: int, root: str | None = None) -> str:
    """``greet  greet.py:5`` (1-based line; no location for frames without a source)."""
    if path is None or line < 0:
        return name
    return f"{name}    {os.path.basename(path)}:{line + 1}"


def breakpoint_location(bp: Breakpoint) -> str:
    return f"{os.path.basename(bp.path)}:{bp.display_line + 1}"


def breakpoint_detail(bp: Breakpoint) -> str:
    """What makes the breakpoint special (empty for a plain one)."""
    parts = []
    if bp.condition:
        parts.append(f"when {bp.condition}")
    if bp.hit_condition:
        parts.append(f"hit {bp.hit_condition}")
    if bp.log_message:
        parts.append(f"log {bp.log_message!r}")
    if not bp.enabled:
        parts.append("disabled")
    elif bp.message:
        parts.append(bp.message)
    return ", ".join(parts)


def status_text(name: str, state: str, reason: str = "", exit_code: int | None = None) -> str:
    """Status bar field: ``⏸ Current File · stopped (breakpoint)``."""
    if state == "terminated":
        tail = f"ended (exit code {exit_code})" if exit_code is not None else "ended"
        return f"■ {name} · {tail}"
    if state == "exited":
        return f"■ {name} · exited ({exit_code})" if exit_code is not None else f"■ {name} · exited"
    icon = _STATE_ICON.get(state, "▶")
    if state == "stopped" and reason:
        return f"{icon} {name} · stopped ({reason})"
    return f"{icon} {name} · {state}"


def launch_error_text(err: LaunchError) -> str:
    """One line for a launch.json problem: ``line 4, col 7: configuration "x": …``."""
    where = f"line {err.line}, col {err.col}: " if err.line is not None else ""
    name = f'configuration "{err.config}": ' if err.config else ""
    return f"{where}{name}{err.message}"


def start_error_text(exc: BaseException) -> str:
    """Readable reason a debug session could not start."""
    from untitled3000.core.launch import LaunchError

    if isinstance(exc, LaunchError):
        return exc.message if not exc.config else f"{exc.config}: {exc.message}"
    msg = getattr(exc, "message", None)  # DapError: formatted body.error
    if isinstance(msg, str) and msg:
        return msg
    if isinstance(exc, TimeoutError):
        return "the debugger did not answer in time (setting debug.adapter_timeout_s)"
    if isinstance(exc, OSError):
        return f"cannot start the debug adapter: {exc}"
    return str(exc) or type(exc).__name__


def order_configs(configs: Sequence[LaunchConfig], last: str | None) -> list[LaunchConfig]:
    """The configuration used last first, the others in file order."""
    first = [c for c in configs if c.name == last]
    return first + [c for c in configs if c.name != last]


def chunks(total: int, size: int = PAGE_SIZE) -> list[tuple[int, int]]:
    """``(start, count)`` pages for ``total`` indexed children."""
    return [(s, min(size, total - s)) for s in range(0, max(0, total), size)]


# == the expression under the mouse ===============================================================
def _is_ident(ch: str) -> bool:
    return ch == "_" or ch.isalnum()


def hover_expression(line: str, col: int) -> tuple[str, int, int] | None:
    """The dotted name under character column ``col`` of ``line``: hovering ``b`` in
    ``a.b.c`` gives ``("a.b", start, end)`` (character columns). None over anything else
    (operators, numbers, strings' quotes, keywords are left to the caller)."""
    if not 0 <= col < len(line) or not _is_ident(line[col]):
        return None
    start = col
    while start > 0 and _is_ident(line[start - 1]):
        start -= 1
    end = col + 1
    while end < len(line) and _is_ident(line[end]):
        end += 1
    word = line[start:end]
    if word[0].isdigit():
        return None
    # extend to the left over ".name" parts (a.b.c → hovering c gives a.b.c), and over C/C++
    # "->" (p->next->value)
    left = start
    while True:
        if left > 1 and line[left - 1] == "." and _is_ident(line[left - 2]):
            sep = 1
        elif left > 2 and line[left - 2 : left] == "->" and _is_ident(line[left - 3]):
            sep = 2
        else:
            break
        j = left - sep
        while j > 0 and _is_ident(line[j - 1]):
            j -= 1
        if line[j].isdigit():
            break
        left = j
    if left > 0 and line[left - 1] == "$":  # PHP: the sigil is part of the name ($total)
        left -= 1
    expr = line[left:end]
    if expr in _KEYWORDS:
        return None
    return expr, left, end


_KEYWORDS = frozenset(keyword.kwlist)

_NAME = r"[^\W\d]\w*"
_INDEX = rf"""\[\s*(?:-?\d+|{_NAME}|'[^'\\\n]*'|"[^"\\\n]*")\s*\]"""
_HOVERABLE = re.compile(rf"\$?{_NAME}(?:\s*(?:\.|->)\s*{_NAME}|\s*{_INDEX})*")


def hoverable_selection(text: str) -> bool:
    """A selection the hover may evaluate in the debuggee: a name, attributes and simple
    indexes (``a``, ``self.items[0]``, ``d["key"]``, ``p->next``, ``rows[i].name``, PHP's
    ``$this->items``). Never
    calls, operators or assignments: hovering must not run code the user only selected
    (``os.remove(x)``, ``q.pop()``)."""
    text = text.strip()
    if not text or text in _KEYWORDS or len(text) > 200:
        return False
    return _HOVERABLE.fullmatch(text) is not None


# == console ==================================================================================
class History:
    """Debug console input history (Up / Down), newest last, without consecutive repeats."""

    def __init__(self, entries: Iterable[str] = (), limit: int = 200) -> None:
        self.entries: list[str] = list(entries)[-limit:]
        self.limit = limit
        self._pos: int | None = None  # index while browsing; None = editing a new line
        self._draft = ""

    def add(self, text: str) -> None:
        text = text.strip()
        self._pos = None
        if not text:
            return
        if not self.entries or self.entries[-1] != text:
            self.entries.append(text)
            del self.entries[: -self.limit]

    def prev(self, current: str) -> str | None:
        if not self.entries:
            return None
        if self._pos is None:
            self._draft = current
            self._pos = len(self.entries)
        if self._pos == 0:
            return None
        self._pos -= 1
        return self.entries[self._pos]

    def next(self) -> str | None:
        if self._pos is None:
            return None
        self._pos += 1
        if self._pos >= len(self.entries):
            self._pos = None
            return self._draft
        return self.entries[self._pos]


def lines_to_drop(line_count: int, max_lines: int, headroom: int = 0) -> int:
    """How many lines to remove from the top of the console (0 = keep everything). With
    ``headroom`` nothing is dropped until the console is ``headroom`` lines over the limit,
    then it is cut back to the limit at once (one deletion per ``headroom`` lines of output,
    not one per append)."""
    if max_lines <= 0 or line_count <= max_lines + max(headroom, 0):
        return 0
    return line_count - max_lines


def coalesce_runs(runs: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """Neighbouring ``(text, style)`` runs of the same style joined into one."""
    out: list[tuple[str, int]] = []
    for text, style in runs:
        if out and out[-1][1] == style:
            out[-1] = (out[-1][0] + text, style)
        else:
            out.append((text, style))
    return out


def exception_text(type_name: str, message: str, description: str = "") -> str:
    head = type_name or "Exception"
    body = message or description
    return f"{head}: {body}" if body else head
