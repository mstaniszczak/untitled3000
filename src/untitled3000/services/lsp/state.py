"""State holders of :class:`~untitled3000.services.lsp.manager.LspManager`: one open
document, one configured server, and where a converted result came from."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from untitled3000.core.pack_hooks import ServerPlan
from untitled3000.services.lsp import types as T
from untitled3000.services.lsp.client import LanguageClient
from untitled3000.services.lsp.documents import Change, DocumentMirror
from untitled3000.services.lsp.events import ServerState
from untitled3000.services.lsp.servers import ServerSpec


@dataclass(eq=False)
class Doc:
    uri: str
    key: str
    language_id: str
    mirror: DocumentMirror
    version: int = 1
    pending: list[Change] = field(default_factory=list)
    flush_handle: asyncio.TimerHandle | None = None
    desynced: bool = False
    stamp: int | None = None  # the UI's stamp of the text in the mirror (see change())
    synced_stamp: int | None = None  # … of the text last sent to the servers


@dataclass(eq=False)
class Server:
    spec: ServerSpec
    client: LanguageClient | None = None
    state: ServerState = "stopped"
    crashes: deque[float] = field(default_factory=deque)
    restart_handle: asyncio.TimerHandle | None = None
    gave_up: bool = False
    checking: bool = False  # its program is being looked up, or `tsc --version` runs
    # done when the lookup of its program (before a start) has ended: requests wait for it
    preparing: asyncio.Future[None] | None = None
    plan: ServerPlan | None = None  # what a language pack's start hook said (last start)
    opened: set[str] = field(default_factory=set)  # doc keys opened on the current client
    raw_diagnostics: dict[str, list[T.Diagnostic]] = field(default_factory=dict)
    # id(converted diagnostic) → server original, per doc key (code action context)
    diag_origin: dict[str, dict[int, tuple[T.Diagnostic, T.Diagnostic]]] = field(
        default_factory=dict
    )
    diag_seq: dict[str, int] = field(default_factory=dict)
    # the text version the server's last answer was for (an empty or repeated list too; None:
    # it did not say), per key of an open document: ``LspManager.checked_by``
    diag_version: dict[str, int | None] = field(default_factory=dict)
    # pull diagnostics (textDocument/diagnostic), per doc key: the last ``resultId`` the server
    # gave (sent back as ``previousResultId``) and the request in flight
    pull_ids: dict[str, str] = field(default_factory=dict)
    refresh_handle: asyncio.TimerHandle | None = None  # a debounced workspace/diagnostic/refresh
    pull_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.spec.name

    def ready_client(self) -> LanguageClient | None:
        c = self.client
        return c if c is not None and c.running else None


@dataclass(frozen=True, slots=True)
class Origin:
    server: str
    client: LanguageClient
    uri: str
    raw: Any
