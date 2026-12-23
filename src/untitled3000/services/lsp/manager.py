"""Per-project LSP manager: the one object the UI talks to (see ``docs/dev/lsp.md``).

Threading
---------
* All state lives on the :class:`~untitled3000.core.async_bridge.AsyncRuntime` loop.
* Document sync methods (:meth:`LspManager.open`, :meth:`~LspManager.change`, …) are called
  on the GUI thread; they only enqueue (``loop.call_soon_threadsafe``), so they never block,
  are thread-safe and keep their order.
* Requests (:meth:`~LspManager.completion`, …) return ``concurrent.futures.Future``\\ s.
  ``future.cancel()`` sends ``$/cancelRequest``. Pending ``didChange``\\ s of the document are
  flushed before a request is sent, so the server sees the text the request refers to.
* The event ``sink`` is called on the loop thread (the UI wraps it with ``dispatcher.post``).

Positions
---------
Everything the UI sends or receives uses UTF-8 ``(line, byte column)`` in the usual LSP
shapes (``character`` = byte column). The manager converts per server with the negotiated
``positionEncoding``, using its text mirror for open documents and reading files that are
not open from disk (executor, cached per request).

Routing
-------
Servers are asked in configured order (``specs`` order). Single-answer requests go to all
capable servers at once and return the first non-empty answer in that order; code actions
and workspace symbols are merged. Diagnostics are kept and emitted per (uri, server).
``ServerSpec.disabled_features`` removes a feature from a server.

Sync
----
``didChange`` is debounced (``change_debounce``) and flushed early before any request on
the document; incremental when the server supports it, else the mirror's full text. An edit
whose ``deleted`` text does not match the mirror marks the document desynced and emits
:class:`ResyncNeededEvent`; further edits are ignored until :meth:`LspManager.resync`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import functools
import logging
import os
import time
from collections.abc import Callable, Collection, Coroutine, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from untitled3000.api.packs import ServerStart
from untitled3000.core import bundled
from untitled3000.core.async_bridge import AsyncRuntime
from untitled3000.core.cmd_quote import BatchFolderError
from untitled3000.core.jsonrpc import ErrorCode, ResponseError
from untitled3000.core.pack_hooks import HOOKS, HookFailure, ServerPlan, check_server_launch
from untitled3000.core.pack_tools import os_key, server_meta
from untitled3000.core.paths import normalize_path
from untitled3000.services import process
from untitled3000.services.lsp import capabilities as caps_mod
from untitled3000.services.lsp import convert
from untitled3000.services.lsp import types as T
from untitled3000.services.lsp.client import LanguageClient, ServerNotRunning
from untitled3000.services.lsp.documents import DocumentMirror
from untitled3000.services.lsp.events import (
    DiagnosticsEvent,
    LogMessageEvent,
    LspEvent,
    ProgressEvent,
    ResyncNeededEvent,
    ServerDetails,
    ServerState,
    ServerStateEvent,
    ShowMessageEvent,
)
from untitled3000.services.lsp.mapping import Positions
from untitled3000.services.lsp.requests import ORIGINS_LIMIT, Requests
from untitled3000.services.lsp.server_requests import ServerRequests, StaleEditError
from untitled3000.services.lsp.servers import (
    TSC_OLD_MARK,
    ServerSpec,
    confine_hook_launch,
    effective_settings,
    find_program,
    is_tsc,
    parse_tsc_version,
    resolve_command,
    tsc_too_old,
    wire_language_id,
)
from untitled3000.services.lsp.state import Doc, Server
from untitled3000.services.lsp.uris import uri_key
from untitled3000.services.lsp.watched import watch_match

log = logging.getLogger(__name__)

LspError = ResponseError  # error responses surface as this exception
MAX_CRASHES = 3  # within CRASH_WINDOW seconds, then the server stays down
CRASH_WINDOW = 60.0
CONTENT_MODIFIED = -32801  # LSP ErrorCodes
SERVER_CANCELLED = -32802
PULL_RETRY_DELAY = 0.2  # s before a pull is repeated after ContentModified / ServerCancelled
REFRESH_DEBOUNCE = 0.2  # s: workspace/diagnostic/refresh requests are coalesced
PULL_TIMEOUT = 60.0  # a pull of a big project may take a while; a newer pull cancels it anyway
RESTART_BACKOFF = 0.5  # seconds, doubled per recent crash

__all__ = [
    "CRASH_WINDOW",
    "MAX_CRASHES",
    "ORIGINS_LIMIT",
    "RESTART_BACKOFF",
    "LspError",
    "LspManager",
    "Sink",
    "StaleEditError",
    "Triggers",
    "missing_message",
]

type Sink = Callable[[LspEvent], None]
type Triggers = tuple[frozenset[str], frozenset[str]]  # (completion, signature help)


# npm packages behind the programs that are installed with npm (not uv / pipx)
NPM_PACKAGES = {"tsc": "typescript", "typescript-language-server": "typescript-language-server"}


def _retriable(e: ResponseError) -> bool:
    """A pull the server could not answer now: ``ContentModified`` or ``ServerCancelled`` with
    ``retriggerRequest``."""
    if e.code == CONTENT_MODIFIED:
        return True
    return (
        e.code == SERVER_CANCELLED
        and isinstance(e.data, dict)
        and bool(e.data.get("retriggerRequest"))
    )


def missing_message(name: str, exe: str, install_hint: str = "") -> str:
    """Why a server did not start and how to fix it (status bar, details tab).
    ``install_hint``: a language pack's own advice for its server."""
    if install_hint:
        return f"{exe} not found — {install_hint}, or set lsp.servers.{name}.command"
    stem = os.path.splitext(os.path.basename(exe))[0].lower()
    package = NPM_PACKAGES.get(stem)
    if package is not None:
        return (
            f"{exe} not found (looked in the project's node_modules/.bin and PATH) — install it "
            f"with npm: `npm install --save-dev {package}` in the project (or `npm install -g "
            f"{package}`), or set lsp.servers.{name}.command"
        )
    return (
        f"{exe} not found (looked in the project's virtual environment, PATH and the editor's "
        f"own folder) — install it, e.g. `uv tool install {exe}` or `pipx install {exe}` (or "
        f"into the project's .venv), or set lsp.servers.{name}.command"
    )


def tsc_old_message(name: str, exe: str, version: str) -> str:
    """A ``tsc`` that has no ``--lsp`` (before TypeScript 7)."""
    return (
        f"{exe} is TypeScript {version}: its own language server {TSC_OLD_MARK} — "
        f"upgrade with `npm install --save-dev typescript@latest` and run LSP: Restart Language "
        f"Servers, or use typescript-language-server instead (set lsp.servers.{name}.command, "
        f"see the language servers guide)"
    )


@dataclass(frozen=True, slots=True)
class _Lookup:
    """What :meth:`LspManager._lookup` found: the argv (None: not found), the plan of a
    pack's start hook, or why the hook failed."""

    argv: list[str] | None
    plan: ServerPlan | None
    failure: str | None


class LspManager:
    """LSP servers of one project root; see the module docstring for the contract."""

    def __init__(
        self,
        runtime: AsyncRuntime,
        root: Path,
        specs: Sequence[ServerSpec],
        sink: Sink,
        *,
        change_debounce: float = 0.1,
        request_timeout: float = 10.0,
        search_path: str | None = None,
        trusted: bool = False,
        single_file: bool = False,
    ) -> None:
        self._runtime = runtime
        # no workspace: ``root`` is only the servers' working directory (initialize_params)
        self.single_file = single_file
        # the project folder is trusted: its .venv and project-relative commands may be used
        self._trusted = trusted
        self._loop = runtime.loop
        self.root = normalize_path(root)
        self._sink = sink
        self._debounce = change_debounce
        self._timeout = request_timeout
        self._search_path = search_path
        self._servers: dict[str, Server] = {s.name: Server(s) for s in specs}
        self._docs: dict[str, Doc] = {}
        self._pos = Positions(self._docs, self._loop)
        self._server_requests = ServerRequests(
            loop=self._loop,
            emit=self._emit,
            doc=self._doc,
            pos=self._pos,
            refresh_diagnostics=self._pull_all,
        )
        self._requests = Requests(
            docs=self._docs,
            doc=self._doc,
            servers_for=self._servers_for,
            servers=lambda: self._servers,
            flush=self._flush,
            pos=self._pos,
            raise_if_stale=self._server_requests.raise_if_stale,
            timeout=lambda: self._timeout,
        )
        self._closed = False
        # resolved tsc program → version (() = could not be read), see _check_tsc
        self._tsc_versions: dict[str, tuple[int, ...]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._stopping: dict[str, asyncio.Future[Any]] = {}  # removed servers being stopped
        # Snapshots readable from any thread (replaced, never mutated).
        self._states: dict[str, ServerState] = {s.name: "stopped" for s in specs}
        # running server name → (spec, completion triggers, signature help triggers); replaced whole
        self._triggers: dict[str, tuple[ServerSpec, frozenset[str], frozenset[str]]] = {}
        # settings overlays (name → (language, settings tree)), see set_overlay
        self._overlays: dict[str, tuple[str, Mapping[str, Any]]] = {}

    # == GUI-thread API: document sync (non-blocking, ordered) ================================
    def open(self, uri: str, language_id: str, text: str, *, stamp: int | None = None) -> None:
        """A document was opened (or re-opened with another language). ``stamp``: see
        :meth:`change`."""
        self._post(self._open, uri, language_id, text, stamp)

    def change(
        self,
        uri: str,
        line: int,
        col: int,
        deleted: str,
        inserted: str,
        *,
        stamp: int | None = None,
    ) -> None:
        """One Scintilla modification at UTF-8 ``(line, col)``: ``deleted`` was removed and
        ``inserted`` inserted there (either may be empty). ``stamp``: the UI's counter of
        the text after it (the view's change counter) — handed back with server-initiated
        edits (:class:`ApplyEditRequest`) so the UI knows which text they fit."""
        self._post(self._change, uri, line, col, deleted, inserted, stamp)

    def change_many(
        self,
        uri: str,
        edits: Sequence[tuple[int, int, str, str]],
        *,
        stamp: int | None = None,
    ) -> None:
        """Several :meth:`change`\\ s in order, with one thread hop (replace all, undo groups).
        ``stamp``: the UI's change counter of the text after the whole batch."""
        self._post(self._change_many, uri, list(edits), stamp)

    def resync(self, uri: str, text: str, *, stamp: int | None = None) -> None:
        """Replace the whole text (reload from disk, after :class:`ResyncNeededEvent`)."""
        self._post(self._resync, uri, text, stamp)

    def save(self, uri: str, text: str | None = None) -> None:
        """The document was saved (``text``: the saved text, if the UI has it at hand)."""
        self._post(self._save, uri, text)

    def close(self, uri: str) -> None:
        self._post(self._close, uri)

    def files_changed(self, changes: Sequence[tuple[str, int]]) -> None:
        """Files changed on disk: ``(uri, types.FileChangeType)``. Forwarded as
        ``workspace/didChangeWatchedFiles`` to servers whose registered watchers match."""
        self._post(self._files_changed, list(changes))

    def update_specs(self, specs: Sequence[ServerSpec]) -> None:
        """New server configuration (settings changed). Settings-only changes are sent as
        ``workspace/didChangeConfiguration``; command/env/init option changes restart the
        server; removed or disabled servers are stopped."""
        self._post(self._update_specs, list(specs))

    def set_overlay(
        self, name: str, settings: Mapping[str, Any] | None, *, language: str = "python"
    ) -> None:
        """Settings the editor adds for this project to every server of ``language`` (e.g.
        Docker support's ``extraPaths`` for the container's packages), merged over the
        spec settings by :func:`~untitled3000.services.lsp.servers.merge_overlay` (the
        user's values win). ``None`` removes the overlay ``name``. Running servers get
        ``workspace/didChangeConfiguration`` when their settings change — no restart."""
        self._post(self._set_overlay, name, settings, language)

    def set_trusted(self, trusted: bool) -> None:
        """The folder's trust changed: every server is started again (its program and the
        interpreter it is given depend on it)."""
        self._post(self._set_trusted, trusted)

    def configure(
        self, *, change_debounce: float | None = None, request_timeout: float | None = None
    ) -> None:
        if change_debounce is not None:
            self._debounce = change_debounce
        if request_timeout is not None:
            self._timeout = request_timeout

    # == any-thread snapshots ================================================================
    def server_states(self) -> dict[str, ServerState]:
        return dict(self._states)

    def describe(self) -> concurrent.futures.Future[list[ServerDetails]]:
        """Every configured server: state, pid, command, server info, position encoding and
        the tail of its stderr (taken on the loop thread)."""

        async def snapshot() -> list[ServerDetails]:
            out = []
            for srv in self._servers.values():
                c = srv.client
                info = c.server_info if c is not None and c.server_info else {}
                out.append(
                    ServerDetails(
                        name=srv.name,
                        state=srv.state,
                        languages=tuple(srv.spec.languages),
                        command=tuple(c.argv if c is not None else srv.spec.command),
                        pid=c.pid if c is not None else None,
                        server_info={k: str(v) for k, v in info.items()},
                        encoding=c.encoding if c is not None and c.running else None,
                        stderr=tuple(c.stderr_tail) if c is not None else (),
                        gave_up=srv.gave_up,
                        bundled=c is not None and bool(c.argv) and bundled.is_bundled(c.argv[0]),
                        notes=tuple(srv.plan.notes) if srv.plan is not None else (),
                    )
                )
            return out

        return self._submit(snapshot())

    def trigger_characters(self, language_id: str, uri: str | None = None) -> Triggers:
        """``(completion triggers, signature help triggers)`` of the running servers for a
        file of syntax ``language_id`` (``uri``: the file; without one every server that
        can serve some file of the syntax counts)."""
        comp: set[str] = set()
        sig: set[str] = set()
        for spec, c, sg in self._triggers.values():
            if spec.handles(language_id, uri) if uri else language_id in spec.syntax_ids:
                comp |= c
                sig |= sg
        return frozenset(comp), frozenset(sig)

    # == GUI-thread API: requests ============================================================
    def completion(
        self, uri: str, pos: T.Position, context: T.CompletionContext | None = None
    ) -> concurrent.futures.Future[T.CompletionList | None]:
        return self._submit(self._requests.completion(uri, pos, context))

    def completion_resolve(
        self, item: T.CompletionItem
    ) -> concurrent.futures.Future[T.CompletionItem]:
        """Resolve an item of a :meth:`completion` result — pass the very object received."""
        return self._submit(self._requests.completion_resolve(item))

    def hover(self, uri: str, pos: T.Position) -> concurrent.futures.Future[T.Hover | None]:
        return self._submit(self._requests.hover(uri, pos))

    def signature_help(
        self, uri: str, pos: T.Position, context: T.SignatureHelpContext | None = None
    ) -> concurrent.futures.Future[T.SignatureHelp | None]:
        """Parameter label offsets in the result are UTF-8 byte offsets into the label."""
        return self._submit(self._requests.signature_help(uri, pos, context))

    def definition(self, uri: str, pos: T.Position) -> concurrent.futures.Future[list[T.Location]]:
        return self._submit(
            self._requests.locations("definition", "textDocument/definition", uri, pos)
        )

    def declaration(self, uri: str, pos: T.Position) -> concurrent.futures.Future[list[T.Location]]:
        return self._submit(
            self._requests.locations("declaration", "textDocument/declaration", uri, pos)
        )

    def type_definition(
        self, uri: str, pos: T.Position
    ) -> concurrent.futures.Future[list[T.Location]]:
        return self._submit(
            self._requests.locations("type_definition", "textDocument/typeDefinition", uri, pos)
        )

    def implementation(
        self, uri: str, pos: T.Position
    ) -> concurrent.futures.Future[list[T.Location]]:
        return self._submit(
            self._requests.locations("implementation", "textDocument/implementation", uri, pos)
        )

    def references(
        self, uri: str, pos: T.Position, include_declaration: bool = True
    ) -> concurrent.futures.Future[list[T.Location]]:
        ctx: T.ReferenceContext = {"includeDeclaration": include_declaration}
        return self._submit(
            self._requests.locations(
                "references", "textDocument/references", uri, pos, {"context": ctx}
            )
        )

    def prepare_rename(
        self, uri: str, pos: T.Position
    ) -> concurrent.futures.Future[T.PrepareRenameResult | None]:
        """``Range`` / ``{range, placeholder}`` / ``{defaultBehavior: true}`` (also when the
        renaming server has no prepare support) or ``None`` (cannot rename here)."""
        return self._submit(self._requests.prepare_rename(uri, pos))

    def rename(
        self, uri: str, pos: T.Position, new_name: str
    ) -> concurrent.futures.Future[T.WorkspaceEdit | None]:
        return self._submit(self._requests.rename(uri, pos, new_name))

    def formatting(
        self, uri: str, options: T.FormattingOptions
    ) -> concurrent.futures.Future[list[T.TextEdit]]:
        return self._submit(self._requests.formatting(uri, None, options))

    def range_formatting(
        self, uri: str, rng: T.Range, options: T.FormattingOptions
    ) -> concurrent.futures.Future[list[T.TextEdit]]:
        return self._submit(self._requests.formatting(uri, rng, options))

    def code_actions(
        self,
        uri: str,
        rng: T.Range,
        diagnostics: Sequence[T.Diagnostic] | None = None,
        only: Sequence[str] | None = None,
        trigger_kind: int | None = None,
    ) -> concurrent.futures.Future[list[T.CodeAction | T.Command]]:
        """Merged from all capable servers (configured order). ``diagnostics=None``: each
        server gets its own diagnostics overlapping ``rng``. Diagnostic objects received in
        a :class:`DiagnosticsEvent` are routed back to the server that sent them."""
        diags = list(diagnostics) if diagnostics is not None else None
        return self._submit(self._requests.code_actions(uri, rng, diags, only, trigger_kind))

    def code_action_resolve(self, action: T.CodeAction) -> concurrent.futures.Future[T.CodeAction]:
        """Resolve (fill ``edit``) an action of a :meth:`code_actions` result — pass the very
        object received. Returns it unchanged when its server has no resolve support."""
        return self._submit(self._requests.code_action_resolve(action))

    def execute_command(
        self, command: str, arguments: list[Any] | None = None
    ) -> concurrent.futures.Future[Any]:
        """``workspace/executeCommand`` on the server that advertises ``command``."""
        return self._submit(self._requests.execute_command(command, arguments))

    def document_symbols(
        self, uri: str
    ) -> concurrent.futures.Future[list[T.DocumentSymbol] | list[T.SymbolInformation]]:
        return self._submit(self._requests.document_symbols(uri))

    def workspace_symbols(
        self, query: str
    ) -> concurrent.futures.Future[list[T.SymbolInformation | T.WorkspaceSymbol]]:
        return self._submit(self._requests.workspace_symbols(query))

    def custom_request(
        self,
        uri: str,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        server: str | None = None,
        owned: Collection[str] = (),
        position: T.Position | None = None,
        timeout: float | None = None,
        text_document: bool = True,
    ) -> concurrent.futures.Future[tuple[str, Any, str]]:
        """A plugin's request to a server of ``uri`` (``ctx.lsp.request``, API 1.8.0):
        ``(server name, raw result, position encoding)``; ``position`` in the UI's UTF-8
        terms. See ``Requests.custom``."""
        return self._submit(
            self._requests.custom(
                uri,
                method,
                params,
                server=server,
                owned=owned,
                pos=position,
                timeout=timeout,
                text_document=text_document,
            )
        )

    def running_servers(self, language_id: str, uri: str) -> list[tuple[str, frozenset[str]]]:
        """Any thread: the running servers for a file, in priority order, with their
        ``disabled_features``."""
        return [
            (n, spec.disabled_features)
            for n, (spec, _c, _s) in self._triggers.items()
            if spec.handles(language_id, uri)
        ]

    def stop(self) -> concurrent.futures.Future[None]:
        """Shut every server down (``shutdown`` ≤ 2 s → ``exit`` → kill tree)."""
        self._closed = True
        return self._runtime.submit(self._stop_all())

    # == plumbing ===========================================================================
    def _post(self, fn: Callable[..., None], *args: Any) -> None:
        if self._closed:
            return
        try:
            self._runtime.call_soon(functools.partial(self._guard, fn, *args))
        except RuntimeError:
            log.debug("LSP manager: loop not running, dropped %s", fn.__name__)

    @staticmethod
    def _guard(fn: Callable[..., None], *args: Any) -> None:
        try:
            fn(*args)
        except Exception:
            log.exception("LSP manager: %s failed", fn.__name__)

    def _submit[R](self, coro: Coroutine[Any, Any, R]) -> concurrent.futures.Future[R]:
        return self._runtime.submit(coro)

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Future[Any]:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def wait_stopped(
        self, names: Collection[str], timeout: float
    ) -> concurrent.futures.Future[bool]:
        """Any thread: True once the servers ``names`` that the last :meth:`update_specs`
        removed have ended (``shutdown``, then their process tree killed), False after
        ``timeout`` (a language pack being uninstalled waits for its servers)."""

        async def wait() -> bool:
            tasks = [t for n, t in self._stopping.items() if n in names and not t.done()]
            if not tasks:
                return True
            _, pending = await asyncio.wait(tasks, timeout=timeout)
            return not pending

        return self._runtime.submit(wait())

    def _emit(self, ev: LspEvent) -> None:
        try:
            self._sink(ev)
        except Exception:
            log.exception("LSP event sink failed for %r", type(ev).__name__)

    def _set_state(self, srv: Server, state: ServerState, message: str = "", **kw: Any) -> None:
        srv.state = state
        if self._servers.get(srv.name) is srv:
            self._states = {**self._states, srv.name: state}
        self._update_triggers()
        self._emit(ServerStateEvent(srv.name, state, message, **kw))

    def _update_triggers(self) -> None:
        out: dict[str, tuple[ServerSpec, frozenset[str], frozenset[str]]] = {}
        for srv in self._servers.values():
            c = srv.ready_client()
            if c is None:
                continue
            comp, sig = caps_mod.trigger_characters(c.capabilities)
            out[srv.name] = (
                srv.spec,
                frozenset(comp) if c.supports("completion") else frozenset(),
                frozenset(sig) if c.supports("signature_help") else frozenset(),
            )
        self._triggers = out

    def _server_of(self, client: LanguageClient) -> Server | None:
        srv = self._servers.get(client.name)
        return srv if srv is not None and srv.client is client else None

    def _doc(self, uri: str) -> Doc | None:
        return self._docs.get(uri_key(uri))

    def _servers_for(self, language_id: str, uri: str | None = None) -> list[Server]:
        return [s for s in self._servers.values() if s.spec.handles(language_id, uri)]

    # == server lifecycle ===================================================================
    def _ensure_started(self, srv: Server) -> None:
        if (
            self._closed
            or srv.client is not None
            or srv.gave_up
            or srv.restart_handle is not None
            or srv.checking
            or not srv.spec.enabled
        ):
            return
        pack = server_meta(srv.name)  # a language pack's server (API 1.8.0)
        if pack is not None and pack.spec.trusted_only and not self._trusted:
            srv.gave_up = True
            self._set_state(
                srv,
                "missing",
                f"{srv.name} (from the plugin {pack.plugin}) runs only in a trusted folder — "
                "trust this folder to start it",
            )
            return
        # finding the program stats files (and a pack's hook may run): never on the loop
        srv.checking = True  # (no state event: "starting" comes with the argv)
        srv.preparing = waiting = self._loop.create_future()
        task = self._spawn(self._prepare(srv, srv.spec, self._trusted))
        task.add_done_callback(lambda _t: waiting.done() or waiting.set_result(None))

    def _lookup(self, spec: ServerSpec, trusted: bool) -> _Lookup:
        """Blocking (a worker thread): a language pack's start hook (if any), then the argv
        to start ``spec`` with (None when its program is not found)."""
        pack = server_meta(spec.name)
        project_dirs = pack.spec.command.project_dirs if pack is not None else ()
        command: Sequence[str] = spec.command
        plan: ServerPlan | None = None
        if spec.hook and pack is not None:
            try:
                plan = self._run_hook(spec, pack.plugin, Path(pack.paths.plugin_dir), trusted)
            except HookFailure as e:
                return _Lookup(None, None, str(e))
            refusal, env, notes = confine_hook_launch(
                plan.command, plan.env, self.root, trusted=trusted
            )
            if refusal is not None:
                return _Lookup(None, None, refusal)
            plan = replace(plan, env=env, notes=(*plan.notes, *notes))
            command = plan.command
        argv = resolve_command(
            command,
            self.root,
            search_path=self._search_path,
            trusted=trusted,
            project_dirs=project_dirs,
            extra_dirs=plan.search_dirs if plan is not None else (),
        )
        return _Lookup(argv, plan, None)

    def _run_hook(
        self, spec: ServerSpec, plugin: str, plugin_dir: Path, trusted: bool
    ) -> ServerPlan:
        project_dirs = pack.spec.command.project_dirs if (pack := server_meta(spec.name)) else ()

        def finder(*names: str, extra_dirs: Sequence[str | Path] = ()) -> str | None:
            return find_program(
                names, self.root, trusted=trusted, project_dirs=project_dirs,
                extra_dirs=extra_dirs, search_path=self._search_path,
            )  # fmt: skip

        start = ServerStart(
            server=spec.name,
            plugin=plugin,
            command=tuple(spec.command),
            settings=copy.deepcopy(dict(spec.settings)),
            initialization_options=copy.deepcopy(spec.initialization_options),
            env={k: v for k, v in spec.env.items() if v is not None},
            root=self.root,
            single_file=self.single_file,
            trusted=trusted,
            pack_settings=spec.pack_settings,
            plugin_dir=plugin_dir,
            os=os_key(),
            find_program=finder,
        )
        result = HOOKS.call(plugin, spec.hook, start, point="start")
        return check_server_launch(result, start)

    async def _prepare(self, srv: Server, spec: ServerSpec, trusted: bool) -> None:
        """Find the program of ``spec`` off the loop, then start it (or report it missing)
        — unless the server changed meanwhile (its spec, the folder's trust): then look
        again for the current one."""
        try:
            found = await asyncio.to_thread(self._lookup, spec, trusted)
        except Exception as e:
            log.warning("LSP %s: finding its program failed: %r", srv.name, e)
            found = _Lookup(None, None, None)
        finally:
            srv.checking = False
        if self._closed or srv.client is not None or self._servers.get(srv.name) is not srv:
            return  # (removed meanwhile: a disabled / uninstalled pack must not start)
        if srv.spec is not spec or self._trusted != trusted:
            if any(srv.spec.handles(d.language_id, d.uri) for d in self._docs.values()):
                self._ensure_started(srv)
            return
        argv, srv.plan = found.argv, found.plan
        if found.failure is not None:  # a language pack's hook refused or failed
            srv.gave_up = True
            self._set_state(srv, "missing", f"{srv.name}: {found.failure}")
            return
        if argv is None:
            srv.gave_up = True
            pack = server_meta(srv.name)
            hint = pack.spec.install_hint if pack is not None else ""
            self._set_state(srv, "missing", missing_message(srv.name, srv.spec.command[0], hint))
            return
        if is_tsc(argv):
            version = self._tsc_versions.get(argv[0])
            if version is None:
                srv.checking = True
                self._set_state(srv, "starting", f"checking {argv[0]} --version")
                self._spawn(self._check_tsc(srv, argv))
                return
            if tsc_too_old(version or None):
                srv.gave_up = True
                self._set_state(srv, "missing", self._old_tsc(srv, argv, version))
                return
        self._launch(srv, argv)

    def _old_tsc(self, srv: Server, argv: list[str], version: tuple[int, ...]) -> str:
        return tsc_old_message(srv.name, srv.spec.command[0], ".".join(map(str, version)))

    def _launch(self, srv: Server, argv: list[str]) -> None:
        spec, plan = srv.spec, srv.plan
        if plan is not None:  # what the pack's start hook made of it
            for note in plan.notes:
                log.info("LSP %s: %s", srv.name, note)
            spec = replace(
                spec,
                settings=plan.settings,
                initialization_options=plan.initialization_options,
                env=plan.env,
            )
        settings = self._settings_for(spec)
        client = LanguageClient(
            spec, argv, self.root, self, settings=settings, single_file=self.single_file
        )
        srv.client = client
        srv.opened = set()
        self._set_state(srv, "starting", " ".join(argv))
        self._spawn(self._start(srv, client))

    async def _check_tsc(self, srv: Server, argv: list[str]) -> None:
        """``tsc --version`` once per resolved program (cached, also when it failed: an empty
        tuple = unknown, then the server is tried anyway), then start or give up."""
        version: tuple[int, ...] = ()
        try:
            res = await process.run([argv[0], "--version"], cwd=self.root, timeout=30)
            version = parse_tsc_version(res.stdout.decode("utf-8", "replace")) or ()
        except (OSError, TimeoutError) as e:
            log.info("LSP %s: %s --version failed: %s", srv.name, argv[0], e)
        finally:
            srv.checking = False
        self._tsc_versions[argv[0]] = version
        if self._closed or srv.client is not None or self._servers.get(srv.name) is not srv:
            return
        # resolve again: the folder's trust (so the program found) may have changed meanwhile
        self._ensure_started(srv)

    async def _start(self, srv: Server, client: LanguageClient) -> None:
        t0 = time.perf_counter()
        try:
            await client.start()
        except asyncio.CancelledError:
            raise
        except BatchFolderError as e:  # the same every time: no restarts
            if srv.client is client:
                srv.client = None
                srv.gave_up = True
                self._set_state(srv, "crashed", str(e))
            return
        except Exception as e:
            if srv.client is client:
                self._handle_crash(srv, f"failed to start: {e!r}")
            return
        log.info(
            "LSP %s ready in %.2f s (pid %s, %s, positionEncoding %s)",
            client.name,
            time.perf_counter() - t0,
            client.pid,
            client.server_info,
            client.encoding,
        )

    # ClientHooks ---------------------------------------------------------------------------
    def on_spawned(self, client: LanguageClient) -> None:
        srv = self._server_of(client)
        if srv is not None:
            self._set_state(srv, "initializing", f"pid {client.pid}")

    def on_ready(self, client: LanguageClient) -> None:
        srv = self._server_of(client)
        if srv is None:
            return
        info = client.server_info or {}
        label = " ".join(x for x in (info.get("name"), info.get("version")) if x)
        self._set_state(srv, "running", label or client.name)
        for doc in list(self._docs.values()):
            if srv.spec.handles(doc.language_id, doc.uri):
                self._open_on(srv, client, doc)

    def on_exit(self, client: LanguageClient, returncode: int | None, message: str) -> None:
        srv = self._server_of(client)
        if srv is not None:
            self._handle_crash(srv, message)

    def _handle_crash(self, srv: Server, message: str) -> None:
        srv.client = None
        srv.opened = set()
        self._clear_diagnostics(srv)
        now = time.monotonic()
        srv.crashes.append(now)
        while srv.crashes and now - srv.crashes[0] > CRASH_WINDOW:
            srv.crashes.popleft()
        if self._closed:
            return
        log.warning("LSP %s crashed: %s", srv.name, message)
        if len(srv.crashes) >= MAX_CRASHES:
            srv.gave_up = True
            self._set_state(
                srv,
                "crashed",
                f"{message}\n(gave up after {MAX_CRASHES} crashes in {CRASH_WINDOW:.0f} s)",
            )
            return
        delay = RESTART_BACKOFF * 2 ** (len(srv.crashes) - 1)
        srv.restart_handle = self._loop.call_later(delay, self._restart, srv)
        self._set_state(srv, "crashed", message, will_restart=True)

    def _restart(self, srv: Server) -> None:
        srv.restart_handle = None
        if any(srv.spec.handles(d.language_id, d.uri) for d in self._docs.values()):
            self._ensure_started(srv)

    def _clear_diagnostics(self, srv: Server) -> None:
        for key in list(srv.raw_diagnostics):
            doc = self._docs.get(key)
            uri = doc.uri if doc is not None else key
            srv.diag_seq[key] = srv.diag_seq.get(key, 0) + 1
            self._emit(DiagnosticsEvent(uri, srv.name, None, []))
        srv.raw_diagnostics.clear()
        srv.diag_origin.clear()
        srv.diag_version.clear()
        for key in list(srv.pull_tasks) + list(srv.pull_ids):
            self._drop_pull(srv, key)
        if srv.refresh_handle is not None:
            srv.refresh_handle.cancel()
            srv.refresh_handle = None

    async def _stop_server(self, srv: Server) -> None:
        if srv.restart_handle is not None:
            srv.restart_handle.cancel()
            srv.restart_handle = None
        client, srv.client = srv.client, None
        srv.opened = set()
        if client is None:
            return
        try:
            await client.stop()
        finally:
            if srv.client is None:  # not restarted meanwhile
                self._set_state(srv, "stopped")

    async def _stop_removed(self, srv: Server) -> None:
        """Stop a server the specs dropped: first let its in-flight preparation (a pack's
        start hook runs in a thread and cannot be cancelled) end, so ``wait_stopped`` does
        not report it stopped while the hook still runs from the pack's folder."""
        waiting = srv.preparing
        if waiting is not None and not waiting.done():
            await asyncio.shield(waiting)
        await self._stop_server(srv)

    async def _stop_all(self) -> None:
        self._closed = True
        for doc in self._docs.values():
            if doc.flush_handle is not None:
                doc.flush_handle.cancel()
        await asyncio.gather(
            *(self._stop_server(s) for s in self._servers.values()), return_exceptions=True
        )
        for t in list(self._tasks):
            t.cancel()

    def _settings_for(self, spec: ServerSpec) -> dict[str, Any]:
        overlays = [
            tree
            for _name, (language, tree) in sorted(self._overlays.items())
            if language in spec.syntax_ids
        ]
        return effective_settings(
            spec, self.root, search_path=self._search_path, overlays=overlays, trusted=self._trusted
        )

    @staticmethod
    def _send_settings(c: LanguageClient, settings: dict[str, Any]) -> None:
        c.settings = settings
        params: T.DidChangeConfigurationParams = {"settings": dict(settings)}
        c.notify("workspace/didChangeConfiguration", params)

    def _set_overlay(self, name: str, settings: Mapping[str, Any] | None, language: str) -> None:
        old = self._overlays.get(name)
        if settings is None:
            self._overlays.pop(name, None)
        else:
            self._overlays[name] = (language, settings)
        affected = {language} | ({old[0]} if old is not None else set())
        for srv in self._servers.values():
            c = srv.client
            if c is None or not affected & srv.spec.syntax_ids:
                continue  # not started: the overlay is applied when it starts
            new = self._settings_for(c.spec)  # a pack hook's settings are the client's spec
            if new == c.settings:
                continue
            if c.running:
                self._send_settings(c, new)
            else:  # still starting: its workspace/configuration requests get the new tree
                c.settings = new

    def retry_missing(self) -> None:
        """Forget what was learned about missing / too old programs (``tsc --version``, the
        give-up of a server not found) so that the next ``open`` looks again: the user
        installed or upgraded it and restarts the servers."""
        self._post(self._retry_missing)

    def _retry_missing(self) -> None:
        self._tsc_versions.clear()
        for srv in self._servers.values():
            if srv.state == "missing":
                srv.gave_up = False

    def retry_servers(self, names: Collection[str]) -> None:
        """A language pack's hooks are there again (its activation succeeded): its servers
        that could not start (``missing``) start again for the open files (API 1.8.0)."""
        wanted = set(names)
        self._post(lambda: self._retry_servers(wanted))

    def _retry_servers(self, names: set[str]) -> None:
        for srv in self._servers.values():
            if srv.name not in names or srv.state != "missing":
                continue
            srv.gave_up = False
            if any(srv.spec.handles(d.language_id, d.uri) for d in self._docs.values()):
                self._ensure_started(srv)

    def _set_trusted(self, trusted: bool) -> None:
        if trusted == self._trusted:
            return
        self._trusted = trusted
        for srv in self._servers.values():
            if srv.restart_handle is not None:
                srv.restart_handle.cancel()
            old_client = srv.client
            srv.client, srv.restart_handle, srv.opened = None, None, set()
            self._clear_diagnostics(srv)
            if old_client is not None:
                self._spawn(old_client.stop())
            srv.gave_up = False
            srv.crashes.clear()
            self._set_state(srv, "stopped", "folder trust changed")
        for srv in self._servers.values():
            if any(srv.spec.handles(d.language_id, d.uri) for d in self._docs.values()):
                self._ensure_started(srv)

    def _update_specs(self, specs: list[ServerSpec]) -> None:
        new = {s.name: s for s in specs}
        for name in list(self._servers):
            if name not in new:
                srv = self._servers.pop(name)
                self._clear_diagnostics(srv)  # else its problems stay in the UI for good
                task = self._spawn(self._stop_removed(srv))
                self._stopping[name] = task
                task.add_done_callback(
                    lambda t, n=name: (
                        self._stopping.pop(n, None) if self._stopping.get(n) is t else None
                    )
                )
        servers: dict[str, Server] = {}
        for spec in specs:
            srv = self._servers.get(spec.name)
            if srv is None:
                srv = Server(spec)
            elif not srv.spec.same_process(spec):
                if srv.restart_handle is not None:
                    srv.restart_handle.cancel()
                old_client = srv.client
                srv.client, srv.restart_handle, srv.opened = None, None, set()
                self._clear_diagnostics(srv)
                if old_client is not None:
                    self._spawn(old_client.stop())
                srv.spec, srv.gave_up = spec, False
                srv.crashes.clear()
                self._set_state(srv, "stopped", "configuration changed")
            else:
                old_spec, srv.spec = srv.spec, spec
                c = srv.ready_client()
                if c is not None and dict(old_spec.settings) != dict(spec.settings):
                    self._send_settings(c, self._settings_for(spec))
                if "diagnostics" in spec.disabled_features - old_spec.disabled_features:
                    self._clear_diagnostics(srv)
            servers[spec.name] = srv
        self._servers = servers
        self._states = {n: s.state for n, s in servers.items()}
        self._update_triggers()
        for srv in servers.values():
            if any(srv.spec.handles(d.language_id, d.uri) for d in self._docs.values()):
                self._ensure_started(srv)

    def checked_by(self, uri: str) -> frozenset[str]:
        """The servers whose diagnostics are for the text of the open document ``uri`` as it
        is now: they answered for its current version, an empty or repeated list too (or gave
        no version). Empty: not open, or edits still waiting to be sent. Dict lookups only:
        any thread."""
        key = uri_key(uri)
        doc = self._docs.get(key)
        if doc is None or doc.pending:
            return frozenset()
        now, missing = doc.version, object()
        out: set[str] = set()
        for srv in list(self._servers.values()):
            version = srv.diag_version.get(key, missing)
            if version is None or version == now:
                out.add(srv.name)
        return frozenset(out)

    # == document sync ======================================================================
    def _open(self, uri: str, language_id: str, text: str, stamp: int | None = None) -> None:
        key = uri_key(uri)
        old = self._docs.get(key)
        if old is not None:
            if old.language_id == language_id:
                self._resync(uri, text, stamp)
                return
            self._close(uri)
        doc = Doc(uri, key, language_id, DocumentMirror(text), stamp=stamp, synced_stamp=stamp)
        self._docs[key] = doc
        for srv in self._servers_for(language_id, uri):
            c = srv.ready_client()
            if c is not None:
                self._open_on(srv, c, doc)
            else:
                self._ensure_started(srv)

    def _open_on(self, srv: Server, client: LanguageClient, doc: Doc) -> None:
        self._flush(doc)  # other servers must not miss edits made before this point
        if not caps_mod.wants_open_close(client.capabilities):
            return
        item: T.TextDocumentItem = {
            "uri": doc.uri,
            "languageId": wire_language_id(doc.language_id, doc.uri),
            "version": doc.version,
            "text": doc.mirror.text,
        }
        params: T.DidOpenTextDocumentParams = {"textDocument": item}
        client.notify("textDocument/didOpen", params)
        srv.opened.add(doc.key)
        self._pull(srv, client, doc)

    def _change_many(
        self, uri: str, edits: list[tuple[int, int, str, str]], stamp: int | None = None
    ) -> None:
        for edit in edits:
            self._change(uri, *edit, stamp)

    def _change(
        self, uri: str, line: int, col: int, deleted: str, inserted: str, stamp: int | None = None
    ) -> None:
        doc = self._doc(uri)
        if doc is None:
            return
        doc.stamp = stamp
        if doc.desynced:
            return
        change = doc.mirror.apply(line, col, deleted, inserted)
        if change is None:
            log.warning(
                "LSP mirror of %s out of sync at %d:%d (deleted %r)", uri, line, col, deleted[:40]
            )
            self._flush(doc)
            doc.desynced = True
            self._emit(ResyncNeededEvent(doc.uri, f"edit at {line}:{col} does not match"))
            return
        doc.pending.append(change)
        if doc.flush_handle is not None:
            doc.flush_handle.cancel()
        doc.flush_handle = self._loop.call_later(self._debounce, self._flush, doc)

    def _opened_clients(self, doc: Doc) -> list[tuple[Server, LanguageClient]]:
        out: list[tuple[Server, LanguageClient]] = []
        for srv in self._servers.values():
            c = srv.ready_client()
            if c is not None and doc.key in srv.opened:
                out.append((srv, c))
        return out

    def _flush(self, doc: Doc) -> None:
        if doc.flush_handle is not None:
            doc.flush_handle.cancel()
            doc.flush_handle = None
        if not doc.pending:
            return
        changes, doc.pending = doc.pending, []
        doc.version += 1
        doc.synced_stamp = doc.stamp
        for srv, c in self._opened_clients(doc):
            kind = caps_mod.sync_kind(c.capabilities)
            if kind == T.TextDocumentSyncKind.None_:
                continue
            content: list[T.TextDocumentContentChangeEvent]
            if kind == T.TextDocumentSyncKind.Incremental:
                content = []
                for ch in changes:
                    (sl, sc), (el, ec) = ch.range(c.encoding)
                    rng: T.Range = {
                        "start": {"line": sl, "character": sc},
                        "end": {"line": el, "character": ec},
                    }
                    content.append({"range": rng, "text": ch.inserted})
            else:
                content = [{"text": doc.mirror.text}]
            self._send_change(c, doc, content)
            self._pull(srv, c, doc)

    @staticmethod
    def _send_change(
        c: LanguageClient, doc: Doc, content: list[T.TextDocumentContentChangeEvent]
    ) -> None:
        params: T.DidChangeTextDocumentParams = {
            "textDocument": {"uri": doc.uri, "version": doc.version},
            "contentChanges": content,
        }
        c.notify("textDocument/didChange", params)

    def _resync(self, uri: str, text: str, stamp: int | None = None) -> None:
        doc = self._doc(uri)
        if doc is None:
            return
        if stamp is not None:
            doc.stamp = stamp
        doc.synced_stamp = doc.stamp
        if doc.flush_handle is not None:
            doc.flush_handle.cancel()
            doc.flush_handle = None
        doc.pending = []
        doc.desynced = False
        doc.mirror.set_text(text)
        doc.version += 1
        for srv, c in self._opened_clients(doc):
            if caps_mod.sync_kind(c.capabilities) != T.TextDocumentSyncKind.None_:
                self._send_change(c, doc, [{"text": text}])
                self._pull(srv, c, doc)

    def _save(self, uri: str, text: str | None) -> None:
        doc = self._doc(uri)
        if doc is None:
            return
        self._flush(doc)
        if text is not None and text != doc.mirror.text:
            self._resync(uri, text)
        for srv, c in self._opened_clients(doc):
            send, include = caps_mod.save_options(c.capabilities)
            if not send:
                continue
            params: T.DidSaveTextDocumentParams = {"textDocument": {"uri": doc.uri}}
            if include:
                params["text"] = doc.mirror.text
            c.notify("textDocument/didSave", params)
            self._pull(srv, c, doc)

    def _close(self, uri: str) -> None:
        doc = self._docs.pop(uri_key(uri), None)
        if doc is None:
            return
        if doc.flush_handle is not None:
            doc.flush_handle.cancel()
        for srv in self._servers.values():
            c = srv.ready_client()
            if c is not None and doc.key in srv.opened:
                params: T.DidCloseTextDocumentParams = {"textDocument": {"uri": doc.uri}}
                c.notify("textDocument/didClose", params)
            srv.opened.discard(doc.key)
            srv.raw_diagnostics.pop(doc.key, None)
            srv.diag_origin.pop(doc.key, None)
            srv.diag_version.pop(doc.key, None)
            self._drop_pull(srv, doc.key)

    def _files_changed(self, changes: list[tuple[str, int]]) -> None:
        for srv in self._servers.values():
            c = srv.ready_client()
            if c is None:
                continue
            watchers: list[T.FileSystemWatcher] = []
            for reg in c.registrations.values():
                if reg.get("method") == "workspace/didChangeWatchedFiles":
                    opts = cast(
                        T.DidChangeWatchedFilesRegistrationOptions, reg.get("registerOptions") or {}
                    )
                    watchers.extend(opts.get("watchers") or [])
            if not watchers:
                continue
            events: list[T.FileEvent] = [
                {"uri": uri, "type": typ}
                for uri, typ in changes
                if any(watch_match(w, uri, typ, self.root) for w in watchers)
            ]
            if events:
                params: T.DidChangeWatchedFilesParams = {"changes": events}
                c.notify("workspace/didChangeWatchedFiles", params)

    # == notifications & requests from servers ==============================================
    def on_notification(self, client: LanguageClient, method: str, params: Any) -> None:
        srv = self._server_of(client)
        if srv is None:
            return
        if method == "textDocument/publishDiagnostics":
            self._on_diagnostics(srv, client, cast(T.PublishDiagnosticsParams, params))
        elif method == "window/logMessage":
            lm = cast(T.LogMessageParams, params)
            log.debug("LSP %s log: %s", srv.name, lm.get("message"))
            self._emit(LogMessageEvent(srv.name, lm.get("type", 4), lm.get("message", "")))
        elif method == "window/showMessage":
            sm = cast(T.ShowMessageParams, params)
            self._emit(ShowMessageEvent(srv.name, sm.get("type", 3), sm.get("message", "")))
        elif method == "$/progress":
            self._on_progress(srv, cast(T.ProgressParams, params))
        elif method not in ("telemetry/event", "$/logTrace"):
            log.debug("LSP %s: ignored notification %s", srv.name, method)

    def _on_progress(self, srv: Server, params: T.ProgressParams) -> None:
        value = params.get("value")
        if not isinstance(value, dict) or value.get("kind") not in ("begin", "report", "end"):
            return
        v = cast(dict[str, Any], value)
        self._emit(
            ProgressEvent(
                srv.name,
                params["token"],
                v["kind"],
                title=v.get("title"),
                message=v.get("message"),
                percentage=v.get("percentage"),
                cancellable=bool(v.get("cancellable", False)),
            )
        )

    def _on_diagnostics(
        self, srv: Server, client: LanguageClient, params: T.PublishDiagnosticsParams
    ) -> None:
        if not client.supports("diagnostics"):
            return
        self._publish(srv, client, params["uri"], params.get("version"), params.get("diagnostics"))

    def _publish(
        self,
        srv: Server,
        client: LanguageClient,
        uri: str,
        version: int | None,
        diagnostics: list[T.Diagnostic] | None,
        *,
        skip_same: bool = False,
    ) -> None:
        """Convert and emit one server's diagnostics of a document (replaces the previous
        list). ``skip_same``: emit nothing when the server's list did not change (a pull
        answering after a push of the same list)."""
        key = uri_key(uri)
        raw = list(diagnostics or [])
        if skip_same and srv.raw_diagnostics.get(key) == raw:
            self._answered(srv, key, version)
            return
        srv.raw_diagnostics[key] = raw
        seq = srv.diag_seq.get(key, 0) + 1
        srv.diag_seq[key] = seq

        async def convert_and_emit() -> None:
            out = await self._pos.to_utf8(client, lambda m: convert.diagnostics(m, uri, raw))
            if srv.diag_seq.get(key) != seq:
                return  # a newer publish (or a crash) overtook this one
            srv.diag_origin[key] = {id(c): (c, r) for c, r in zip(out, raw, strict=True)}
            doc = self._docs.get(key)
            self._emit(DiagnosticsEvent(doc.uri if doc else uri, srv.name, version, out))
            self._answered(srv, key, version)

        self._spawn(convert_and_emit())

    # -- pull diagnostics (LSP 3.17 textDocument/diagnostic) -------------------------------
    def _answered(self, srv: Server, key: str, version: int | None) -> None:
        """``srv`` told the diagnostics of an open document (:meth:`checked_by`); what it
        says of a closed one (many servers publish an empty list then) tells nothing."""
        if key in self._docs:
            srv.diag_version[key] = version

    def _drop_pull(self, srv: Server, key: str) -> None:
        srv.pull_ids.pop(key, None)
        task = srv.pull_tasks.pop(key, None)
        if task is not None:
            task.cancel()

    def _pull_all(self, srv: Server, client: LanguageClient) -> None:
        """``workspace/diagnostic/refresh``: ask again for every open document — once for a
        burst of refreshes (a chatty server must not keep restarting slow pulls)."""
        if srv.refresh_handle is not None:
            return
        srv.refresh_handle = self._loop.call_later(REFRESH_DEBOUNCE, self._refresh_now, srv, client)

    def _refresh_now(self, srv: Server, client: LanguageClient) -> None:
        srv.refresh_handle = None
        if srv.client is not client:  # restarted meanwhile
            return
        for doc in list(self._docs.values()):
            if doc.key in srv.opened:
                self._pull(srv, client, doc)

    def _pull(self, srv: Server, client: LanguageClient, doc: Doc) -> None:
        """Request the document's diagnostics when the server pulls instead of pushing. Called
        right after a ``didOpen`` / ``didChange`` / ``didSave`` was sent (changes are already
        debounced); a request still in flight for the older text is cancelled."""
        ident = caps_mod.pulls_diagnostics(client.capabilities)
        if ident is None or not client.supports("diagnostics"):
            return
        old = srv.pull_tasks.pop(doc.key, None)
        if old is not None:
            old.cancel()  # $/cancelRequest goes out from client.request
        task = asyncio.ensure_future(self._pull_one(srv, client, doc, ident))
        srv.pull_tasks[doc.key] = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _pull_one(self, srv: Server, client: LanguageClient, doc: Doc, ident: str) -> None:
        key, task = doc.key, asyncio.current_task()
        version = doc.version
        try:
            report: Any = None
            for attempt in (1, 2):
                params: T.DocumentDiagnosticParams = {"textDocument": {"uri": doc.uri}}
                if ident:
                    params["identifier"] = ident
                prev = srv.pull_ids.get(key)
                if prev is not None:
                    params["previousResultId"] = prev
                try:
                    report = await client.request(
                        "textDocument/diagnostic", params, timeout=PULL_TIMEOUT
                    )
                    break
                except ResponseError as e:
                    # the server was busy or the text moved on: try once more, if it did not
                    if attempt == 1 and _retriable(e):
                        await asyncio.sleep(PULL_RETRY_DELAY)
                        if self._pull_current(srv, doc, version):
                            continue
                    log.info("LSP %s: textDocument/diagnostic failed: %s", srv.name, e)
                    return
                except (ServerNotRunning, TimeoutError) as e:
                    log.info("LSP %s: textDocument/diagnostic: %s", srv.name, e)
                    return
        finally:
            if srv.pull_tasks.get(key) is task:
                del srv.pull_tasks[key]
        if not self._pull_current(srv, doc, version):
            return  # the answer is for older text (a new pull follows)
        if not isinstance(report, dict):
            log.info("LSP %s: ignored a malformed diagnostic report: %r", srv.name, report)
            return
        kind, items, rid = report.get("kind"), report.get("items"), report.get("resultId")
        if kind == "full" and isinstance(items, list):
            self._publish(srv, client, doc.uri, version, items, skip_same=True)
        elif kind == "unchanged":  # what was emitted before still holds
            self._answered(srv, key, version)
        else:
            log.info("LSP %s: ignored a malformed diagnostic report: %r", srv.name, report)
            return
        if isinstance(rid, str):
            srv.pull_ids[key] = rid

    def _pull_current(self, srv: Server, doc: Doc, version: int) -> bool:
        """The document is still open on ``srv`` with the text version ``version`` (nothing
        waiting to be sent either)."""
        return (
            self._docs.get(doc.key) is doc
            and doc.key in srv.opened
            and doc.version == version
            and not doc.pending
        )

    async def on_request(self, client: LanguageClient, method: str, params: Any) -> Any:
        srv = self._server_of(client)
        if srv is None:
            raise ResponseError(ErrorCode.INTERNAL_ERROR, "server was replaced")
        return await self._server_requests.handle(srv, client, method, params)

    def _stale(self, edit: Any) -> str | None:
        return self._server_requests.stale(edit)
