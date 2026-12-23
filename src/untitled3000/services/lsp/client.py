"""One language server process: lifecycle, JSON-RPC plumbing, built-in server requests.

:class:`LanguageClient` runs on the async loop only (not thread-safe; the manager is its
only user). The process and its pipes are a
:class:`~untitled3000.services.rpc.StreamTransport` (spawn — no console window, job object —,
stdout read loop through :class:`~untitled3000.core.jsonrpc.Connection`, stderr drained into
this module's log with a short tail kept for crash messages, kill); the requests waiting for
an answer a :class:`~untitled3000.services.rpc.PendingRequests`. This class adds JSON-RPC /
LSP on top: ``initialize`` / ``initialized``, ``$/cancelRequest`` both ways, ``shutdown`` /
``exit``, and answers the server→client requests that need no UI:

* ``workspace/configuration`` — from the spec's settings, by dotted section path;
* ``client/registerCapability`` / ``client/unregisterCapability`` — stored in
  :attr:`LanguageClient.registrations` (the manager uses them for watched files and routing);
* ``window/workDoneProgress/create`` — accepted (progress arrives as ``$/progress``);
* ``workspace/workspaceFolders`` — the project root.

Everything else goes to :class:`ClientHooks` (the manager), which raises ``MethodNotFound``
for what it does not know. Document sync decisions (open/close, full vs incremental) are the
manager's; this class only exposes the negotiated capabilities and ``positionEncoding``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol, cast

from untitled3000.core import jsonrpc
from untitled3000.core.positions import Encoding
from untitled3000.services import process
from untitled3000.services.lsp import capabilities as caps_mod
from untitled3000.services.lsp import types as T
from untitled3000.services.lsp.servers import ServerSpec, lookup_section
from untitled3000.services.rpc import PendingRequests, StreamTransport

log = logging.getLogger(__name__)

STDERR_TAIL = 20
INIT_TIMEOUT = 30.0


class ClientHooks(Protocol):
    def on_spawned(self, client: LanguageClient) -> None:
        """The process runs (``pid`` known); ``initialize`` is about to be sent."""
        ...

    def on_ready(self, client: LanguageClient) -> None:
        """``initialized`` was sent; runs before any request waiting for readiness resumes."""
        ...

    def on_notification(self, client: LanguageClient, method: str, params: Any) -> None: ...

    async def on_request(self, client: LanguageClient, method: str, params: Any) -> Any:
        """Answer a server→client request or raise ``jsonrpc.ResponseError``."""
        ...

    def on_exit(self, client: LanguageClient, returncode: int | None, message: str) -> None:
        """The process ended without :meth:`LanguageClient.stop` being called."""
        ...


class ServerNotRunning(ConnectionError):
    pass


class LanguageClient:
    def __init__(
        self,
        spec: ServerSpec,
        argv: list[str],
        root: Path,
        hooks: ClientHooks,
        *,
        settings: Mapping[str, Any] | None = None,
        init_timeout: float = INIT_TIMEOUT,
        single_file: bool = False,
    ) -> None:
        self.spec = spec
        self.name = spec.name
        self.argv = argv
        self.root = root  # the working directory; also the workspace unless single_file
        self.single_file = single_file
        self.hooks = hooks
        self.settings: Mapping[str, Any] = settings if settings is not None else spec.settings
        self.init_timeout = init_timeout
        self.capabilities: T.ServerCapabilities = {}
        self.server_info: T.ServerInfo | None = None
        self.encoding: Encoding = "utf-16"
        self.registrations: dict[str, T.Registration] = {}
        self.pid: int | None = None
        self._conn = jsonrpc.Connection()
        self._io = StreamTransport[jsonrpc.Event](
            self.name,
            self._conn,
            self._dispatch,
            self._on_eof,
            logger=log,
            task_prefix="lsp",
            kill_on_reader_error=True,
            stderr_tail=STDERR_TAIL,
        )
        self._pending = PendingRequests[jsonrpc.RequestId]()
        self._incoming: dict[jsonrpc.RequestId, asyncio.Task[None]] = {}
        self._ready: asyncio.Future[bool] | None = None
        self._initialized = False
        self._stopping = False

    # -- state -----------------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._initialized and not self._exited

    @property
    def stderr_tail(self) -> list[str]:
        return self._io.stderr_tail

    @property
    def _proc(self) -> process.Process | None:
        return self._io.proc

    @property
    def _exited(self) -> bool:
        return self._io.at_eof

    def supports(self, feature: str) -> bool:
        return caps_mod.supports(
            self.capabilities, feature, self.registrations, self.spec.disabled_features
        )

    async def wait_ready(self) -> bool:
        """True once initialized; False if the start failed or the server is gone."""
        if self._ready is None:
            return False
        try:
            await asyncio.shield(self._ready)
        except Exception:
            return False
        return self.running

    # -- lifecycle -------------------------------------------------------------------------
    async def start(self) -> None:
        """Spawn + ``initialize`` + ``initialized``. Raises on failure (process killed)."""
        loop = asyncio.get_running_loop()
        self._ready = loop.create_future()
        self._ready.add_done_callback(_consume_exception)
        env = merged_env(os.environ, self.spec.env) if self.spec.env else None
        try:
            proc = await self._io.spawn(self.argv, cwd=self.root, env=env)
        except (OSError, ValueError) as e:  # ValueError: a batch file that cannot be run
            self._fail_ready(e)
            raise
        if self._stopping:
            # stop() ran while the process was being created: it found nothing to stop, so
            # the process must not outlive this call (it would run until the editor exits)
            err = ServerNotRunning(f"{self.name} was stopped while starting")
            self._fail_ready(err)
            await asyncio.shield(self._io.kill())
            raise err
        self.pid = proc.pid
        self.hooks.on_spawned(self)
        self._io.open_process()
        params = caps_mod.initialize_params(
            self.root,
            initialization_options=self.spec.initialization_options,
            single_file=self.single_file,
        )
        try:
            result = await self._request("initialize", params, self.init_timeout)
        except BaseException as e:
            self._fail_ready(e if isinstance(e, Exception) else ServerNotRunning("cancelled"))
            self._stopping = True  # reported by the exception, not by on_exit
            await asyncio.shield(self._kill())
            raise
        result = result if isinstance(result, dict) else {}
        init: T.InitializeResult = {"capabilities": result.get("capabilities") or {}}
        self.capabilities = init["capabilities"]
        info = result.get("serverInfo")
        self.server_info = cast(T.ServerInfo, info) if isinstance(info, dict) else None
        self.encoding = caps_mod.negotiated_encoding(self.capabilities)
        self._send_notification("initialized", {})
        self._initialized = True
        try:
            self.hooks.on_ready(self)
        finally:
            if not self._ready.done():
                self._ready.set_result(True)

    async def stop(self, timeout: float = 2.0) -> None:
        """``shutdown`` (bounded by ``timeout``) → ``exit`` → wait briefly → kill the tree."""
        self._stopping = True
        proc = self._io.proc
        if proc is None:
            return
        if self._initialized and not self._exited:
            try:
                await self._request("shutdown", None, timeout)
            except Exception as e:
                log.debug("%s: shutdown failed: %r", self.name, e)
            self._send_notification("exit", None)
        if proc.returncode is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(proc.wait()), 1.0)
        await self._kill()

    async def _kill(self) -> None:
        await self._io.kill()
        await self._io.close()
        for t in list(self._incoming.values()):
            t.cancel()

    def _fail_ready(self, exc: BaseException) -> None:
        if self._ready is not None and not self._ready.done():
            self._ready.set_exception(exc)

    # -- sending ---------------------------------------------------------------------------
    def notify(self, method: str, params: Any) -> None:
        """Send a notification; dropped (debug log) unless the server is running."""
        if not self.running:
            log.debug("%s: dropping %s (not running)", self.name, method)
            return
        self._send_notification(method, params)

    async def request(self, method: str, params: Any, *, timeout: float | None = None) -> Any:
        """Send a request once the server is ready. Cancelling the awaiting task (or the
        timeout) sends ``$/cancelRequest``. Raises ``jsonrpc.ResponseError`` for error
        responses, :class:`ServerNotRunning` when the server is not (or no longer) there,
        ``TimeoutError`` on timeout."""
        if not await self.wait_ready():
            raise ServerNotRunning(f"{self.name} is not running")
        return await self._request(method, params, timeout)

    async def _request(self, method: str, params: Any, timeout: float | None) -> Any:
        if self._exited:
            raise ServerNotRunning(f"{self.name} has exited")
        rid = self._conn.send_request(method, params)
        fut = self._pending.add(rid)
        self._io.flush()

        def abandon() -> None:  # timeout / the awaiting task was cancelled
            if not self._exited:
                self._conn.cancel(rid)
                self._io.flush()

        return await self._pending.wait(rid, fut, timeout, abandon)

    def _send_notification(self, method: str, params: Any) -> None:
        if self._exited:
            return
        self._conn.send_notification(method, params)
        self._io.flush()

    # -- receiving (the transport's read loop calls these) ---------------------------------
    async def _on_eof(self) -> None:
        proc = self._io.proc
        rc = proc.returncode if proc is not None else None
        err = ServerNotRunning(f"{self.name} exited (code {rc})")
        self._pending.fail_all(err)
        self._fail_ready(err)
        if not self._stopping:
            tail = "\n".join(self._io.stderr_tail)
            message = f"exited with code {rc}" + (f"\n{tail}" if tail else "")
            try:
                self.hooks.on_exit(self, rc, message)
            except Exception:
                log.exception("%s: on_exit hook failed", self.name)

    def _dispatch(self, ev: jsonrpc.Event) -> None:
        match ev:
            case jsonrpc.Response(id=rid, result=result):
                self._pending.resolve(rid, result)
            case jsonrpc.ErrorResponse(id=rid, error=error):
                self._pending.reject(rid, error)
            case jsonrpc.Request():
                task = asyncio.create_task(self._answer(ev))
                self._incoming[ev.id] = task
            case jsonrpc.Notification(method="$/cancelRequest", params=params):
                rid = params.get("id") if isinstance(params, dict) else None
                task = self._incoming.get(rid) if isinstance(rid, (int, str)) else None
                if task is not None:
                    task.cancel()
            case jsonrpc.Notification(method=method, params=params):
                try:
                    self.hooks.on_notification(self, method, params)
                except Exception:
                    log.exception("%s: handling %s failed", self.name, method)
            case jsonrpc.ProtocolError(message=message):
                log.warning("%s: protocol error: %s", self.name, message)

    async def _answer(self, req: jsonrpc.Request) -> None:
        try:
            result = await self._handle_request(req.method, req.params)
        except jsonrpc.ResponseError as e:
            self._conn.send_error(req.id, e.code, e.message, e.data)
        except asyncio.CancelledError:
            if not self._exited:
                self._conn.send_error(req.id, T.LSPErrorCodes.RequestCancelled, "cancelled")
        except Exception as e:
            log.exception("%s: answering %s failed", self.name, req.method)
            self._conn.send_error(req.id, jsonrpc.ErrorCode.INTERNAL_ERROR, str(e))
        else:
            self._conn.send_response(req.id, result)
            if req.method == "client/registerCapability" and self._registers_configuration(
                req.params
            ):
                # like VS Code: a server that registers for configuration changes dynamically
                # gets its settings once, after the answer (it asks for nothing otherwise)
                self.notify("workspace/didChangeConfiguration", {"settings": dict(self.settings)})
        finally:
            self._incoming.pop(req.id, None)
            self._io.flush()

    def _registers_configuration(self, params: Any) -> bool:
        """Does this ``client/registerCapability`` register ``didChangeConfiguration`` (and
        do we have settings to send)?"""
        if not self.settings or not isinstance(params, dict):
            return False
        return any(
            isinstance(r, dict) and r.get("method") == "workspace/didChangeConfiguration"
            for r in params.get("registrations") or []
        )

    async def _handle_request(self, method: str, params: Any) -> Any:
        if method == "workspace/configuration":
            cfg = cast(T.ConfigurationParams, params if isinstance(params, dict) else {"items": []})
            return [lookup_section(self.settings, it.get("section")) for it in cfg["items"]]
        if method == "client/registerCapability":
            reg: T.RegistrationParams = params
            for r in reg.get("registrations") or []:
                self.registrations[r["id"]] = r
                log.debug("%s: registered %s (%s)", self.name, r["method"], r["id"])
            return None
        if method == "client/unregisterCapability":
            unreg: T.UnregistrationParams = params
            # The spec's field name has a typo; accept the corrected spelling too.
            items = unreg.get("unregisterations") or params.get("unregistrations") or []
            for u in items:
                self.registrations.pop(u["id"], None)
            return None
        if method == "window/workDoneProgress/create":
            return None
        if method == "workspace/workspaceFolders":
            return None if self.single_file else caps_mod.workspace_folders(self.root)
        return await self.hooks.on_request(self, method, params)


def _consume_exception(fut: asyncio.Future[bool]) -> None:
    if not fut.cancelled():
        fut.exception()  # mark retrieved: a failed start is reported elsewhere


def merged_env(base: Mapping[str, str], changes: Mapping[str, str | None]) -> dict[str, str]:
    """``base`` with ``changes``: a value sets a variable, ``None`` removes it (names compare
    without case on Windows, like the system does)."""
    env = dict(base)
    for k, v in changes.items():
        if os.name == "nt":
            for key in [e for e in env if e.upper() == k.upper()]:
                del env[key]
        else:
            env.pop(k, None)
        if v is not None:
            env[k] = v
    return env
