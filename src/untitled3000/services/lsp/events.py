"""Events the LSP manager sends to its sink (small frozen dataclasses).

The sink is called **on the async loop thread**; the UI wraps it with ``dispatcher.post``.
All positions inside events are UTF-8 ``(line, byte column)``.

Events that need an answer from the UI (:class:`ApplyEditRequest`,
:class:`ShowMessageRequest`) carry a thread-safe ``reply(...)``; only the first call counts.
A request that is never answered keeps the server waiting (servers tolerate that).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from untitled3000.services.lsp import types as T

# "missing": the command was not found (not installed) — not a crash, never retried
type ServerState = Literal["starting", "initializing", "running", "crashed", "stopped", "missing"]


@dataclass(frozen=True, slots=True)
class DiagnosticsEvent:
    """``textDocument/publishDiagnostics`` of one server (replaces its previous list)."""

    uri: str
    server: str
    version: int | None
    diagnostics: list[T.Diagnostic]


@dataclass(frozen=True, slots=True)
class ServerStateEvent:
    """``starting`` (spawning) → ``initializing`` (process up, ``initialize`` sent; message
    ``pid N``) → ``running`` → ``stopped``; ``crashed`` with ``will_restart`` telling
    whether a restart is scheduled (False: gave up — command missing or crashing too often)."""

    server: str
    state: ServerState
    message: str = ""
    will_restart: bool = False


@dataclass(frozen=True, slots=True)
class LogMessageEvent:
    """``window/logMessage`` (``type``: ``types.MessageType``)."""

    server: str
    type: int
    message: str


@dataclass(frozen=True, slots=True)
class ShowMessageEvent:
    """``window/showMessage``."""

    server: str
    type: int
    message: str


@dataclass(frozen=True, slots=True)
class ProgressEvent:
    """Work done progress (``$/progress`` with a begin/report/end value)."""

    server: str
    token: int | str
    kind: Literal["begin", "report", "end"]
    title: str | None = None
    message: str | None = None
    percentage: int | None = None
    cancellable: bool = False


@dataclass(frozen=True, slots=True)
class ResyncNeededEvent:
    """The mirror of ``uri`` no longer matches the edits reported by the UI: call
    ``manager.resync(uri, full_text)``."""

    uri: str
    reason: str


class _Once:
    """Thread-safe one-shot callback: only the first call goes through."""

    __slots__ = ("_fn", "_lock")

    def __init__(self, fn: Callable[..., None]) -> None:
        self._fn: Callable[..., None] | None = fn
        self._lock = threading.Lock()

    def __call__(self, *args: object) -> None:
        with self._lock:
            fn, self._fn = self._fn, None
        if fn is not None:
            fn(*args)


@dataclass(frozen=True, slots=True)
class ApplyEditRequest:
    """``workspace/applyEdit``: apply ``edit`` (UTF-8 positions), then ``reply(...)``.

    ``stamps``: for each open document the edit touches (by URI), the stamp the UI passed
    with its last change (``LspManager.change``) when the manager checked the edit's
    document versions — the text the edit fits. A document whose stamp changed since must
    not be edited (the user typed meanwhile). ``None``: the UI passed no stamp."""

    server: str
    edit: T.WorkspaceEdit
    label: str | None = None
    stamps: dict[str, int | None] = field(default_factory=dict, compare=False)
    _reply: Callable[..., None] = field(default=lambda *a: None, repr=False, compare=False)

    def reply(self, applied: bool, failure: str | None = None) -> None:
        """Thread-safe; only the first call is sent to the server."""
        self._reply(applied, failure)


@dataclass(frozen=True, slots=True)
class ShowMessageRequest:
    """``window/showMessageRequest``: show the message with ``actions`` as buttons, then
    ``reply(chosen action or None)``."""

    server: str
    type: int
    message: str
    actions: list[T.MessageActionItem]
    _reply: Callable[..., None] = field(default=lambda *a: None, repr=False, compare=False)

    def reply(self, action: T.MessageActionItem | None) -> None:
        """Thread-safe; only the first call is sent to the server."""
        self._reply(action)


@dataclass(frozen=True, slots=True)
class ServerDetails:
    """Snapshot of one configured server for the UI's details view
    (``LspManager.describe``)."""

    name: str
    state: ServerState
    languages: tuple[str, ...]
    command: tuple[str, ...]  # resolved argv once started, else the configured command
    pid: int | None = None
    server_info: dict[str, str] = field(default_factory=dict)  # name / version
    encoding: str | None = None  # negotiated positionEncoding (running servers)
    stderr: tuple[str, ...] = ()  # last lines the process wrote to stderr
    gave_up: bool = False  # crashed too often / command missing: not restarted
    bundled: bool = False  # the program shipped with the installed editor is used
    notes: tuple[str, ...] = ()  # what a language pack's start hook said (API 1.8.0)


type LspEvent = (
    DiagnosticsEvent
    | ServerStateEvent
    | LogMessageEvent
    | ShowMessageEvent
    | ProgressEvent
    | ResyncNeededEvent
    | ApplyEditRequest
    | ShowMessageRequest
)


def once(fn: Callable[..., None]) -> Callable[..., None]:
    return _Once(fn)
