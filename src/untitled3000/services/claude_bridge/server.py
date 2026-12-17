r"""The bridge: a WebSocket MCP server per workspace that Claude Code connects to (no wx).

One :class:`Bridge` per workspace (project), shared by all of its Claude Code terminals,
with one :class:`Endpoint` per target environment (``windows`` / ``posix`` / one per WSL
distribution — each has its own address, port, lock file and path mapper, see
:mod:`.placement`). All endpoints share the session's auth token (32 hex characters from
:mod:`secrets`), checked on the WebSocket handshake (``x-claude-code-ide-authorization``);
a connection without it, or with another one, is refused with HTTP 401.

Threads: the WebSocket side runs on the AsyncRuntime loop; everything the editor answers
runs on the GUI thread through a :class:`BridgeHost` (``ui/bridge/``) — a tool call is
posted with the :class:`~untitled3000.core.async_bridge.Dispatcher` and the host calls
``reply`` once (from any thread). ``openDiff`` waits for the user without a time limit; the
other tools are answered within :data:`TOOL_TIMEOUT` seconds. Requests of one connection
run concurrently (Claude Code may ask for diagnostics while a diff waits).

Lifecycle (GUI thread): :meth:`Bridge.open_endpoint` binds the listening socket at once
(the port is known synchronously, so the terminal can pass ``CLAUDE_CODE_SSE_PORT`` before
it spawns ``claude``), then starts serving and writes the lock file in the background;
:meth:`Bridge.close_endpoint` / :meth:`Bridge.stop` close the connections and remove the
lock files.

Claude Code hooks (``core/claude_hooks.py``): an endpoint opened with ``hooks=True`` also
listens for Claude Code's HTTP hooks on a second port of the same address
(:class:`~untitled3000.services.claude_bridge.hook_server.HookServer`, its own token
:attr:`Bridge.hooks_token`); each event is posted to the GUI thread
(``BridgeHost.hook_event``, optional) with the project root and the endpoint's terminal. A
``prompt`` is answered when the host calls ``done()`` or after :data:`PROMPT_ANSWER_CAP_S`,
a ``pre_tool`` likewise within ``PRE_TOOL_ANSWER_CAP_S``; ``stop`` and ``post_tool`` at once.
A tool event reaches the host only for a file inside the project, with ``event.path``
already the editor's path (``core.claude_hooks.tool_file``).

The agent's review guide (``docs/dev/review-assist.md``): an endpoint opened with
``guide=True`` makes the same listener serve the MCP endpoint ``/mcp/<terminal id>``
(:mod:`~untitled3000.services.claude_bridge.mcp_http`) with one tool,
``submit_review_guide`` (:mod:`~untitled3000.services.review.guide_tool`) and, with a
``questions`` store, ``answer_review_question`` (:mod:`~untitled3000.services.review.ask_tool`;
the host hears about an answer on the GUI thread: ``BridgeHost.question_answered``, optional)
and, with a ``threads`` store, ``reply_review_thread``
(:mod:`~untitled3000.services.review.thread_tool`; ``BridgeHost.thread_replied``, optional;
``answer_review_question`` then also answers the id of a thread).
A call runs on the
loop thread (it only reads files inside the project and fills the
:class:`~untitled3000.services.review.guides.GuideStore`); the host hears about a kept guide
on the GUI thread (``BridgeHost.guide_received``, optional). ``guide_enabled()`` (the setting)
is asked per request.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
import http
import itertools
import json
import logging
import secrets
import socket
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from untitled3000.core.async_bridge import AsyncRuntime, Dispatcher
from untitled3000.core.claude_hooks import (
    HELD,
    PROMPT_ANSWER_CAP_S,
    TOOL_KINDS,
    HookEvent,
    hook_root,
    tool_file,
)
from untitled3000.core.claude_target import (
    AUTH_HEADER,
    IDE_NAME,
    WS_SUBPROTOCOL,
    BridgeEndpoint,
    ClaudeTarget,
    lock_file_content,
)
from untitled3000.core.paths import PathMapper
from untitled3000.services.claude_bridge import lockfile
from untitled3000.services.claude_bridge import protocol as P
from untitled3000.services.claude_bridge.hook_server import HookServer
from untitled3000.services.claude_bridge.mcp_http import McpServer
from untitled3000.services.claude_bridge.placement import Placement
from untitled3000.services.review import ask_tool, guide_tool, thread_tool

if TYPE_CHECKING:
    from collections.abc import Awaitable, Collection

    from websockets.asyncio.server import Server, ServerConnection
    from websockets.http11 import Request as HttpRequest
    from websockets.http11 import Response as HttpResponse
    from websockets.typing import Subprotocol

    from untitled3000.core.review.ask import Question
    from untitled3000.services.review.guides import GuideStore, StoredGuide
    from untitled3000.services.review.questions import QuestionStore
    from untitled3000.services.review.thread_store import ThreadStore

log = logging.getLogger(__name__)

#: Seconds the editor has to answer a non-blocking tool call.
TOOL_TIMEOUT = 30.0
#: Largest WebSocket message accepted (openDiff carries a whole file).
MAX_MESSAGE = 64 * 1024 * 1024
#: Seconds between checks that the lock file is still there.
LOCK_CHECK = 2.0

type ToolReply = Callable[[dict[str, Any] | P.ToolError], None]


def new_token() -> str:
    """A per-session auth token: 128 bits from the OS CSPRNG as 32 lowercase hex digits."""
    return secrets.token_hex(16)


@dataclass(frozen=True, slots=True)
class ClientInfo:
    """One connected ``claude`` (a snapshot for the GUI thread)."""

    id: int
    endpoint: str  # Endpoint.key
    name: str = ""
    version: str = ""
    pid: int | None = None  # from ide_connected (a Linux pid for WSL targets)
    initialized: bool = False


@dataclass(frozen=True, slots=True)
class ToolCall:
    """A ``tools/call`` for the GUI side: validated arguments + how to map its paths."""

    tool: P.ToolSpec
    arguments: dict[str, Any]
    client: ClientInfo
    mapper: PathMapper
    cwd: str  # the project root as the target sees it (relative paths)

    @property
    def name(self) -> str:
        return self.tool.name

    def host_path(self, path_or_uri: str) -> Path:
        """A path (or ``file://`` URI) ``claude`` sent → the editor's path
        (``PathNotMappable`` when it has none)."""
        return self.mapper.to_host(P.uri_path(path_or_uri), cwd=self.cwd)

    def target_path(self, path: str | Path) -> str:
        return self.mapper.to_target(path)


class BridgeHost(Protocol):
    """The editor's side of a :class:`Bridge` (GUI thread)."""

    def call_tool(self, bridge: Bridge, call: ToolCall, reply: ToolReply) -> None:
        """Answer ``call``: ``reply(result)`` / ``reply(ToolError)`` exactly once (may be
        later — openDiff waits for the user)."""
        ...

    def clients_changed(self, bridge: Bridge) -> None:
        """A client connected, initialized or disconnected (status field)."""
        ...

    def client_gone(self, bridge: Bridge, client: ClientInfo) -> None:
        """``client`` disconnected: its pending calls were cancelled (close its diffs)."""
        ...


#: ``hook_event(bridge, terminal_id, project_root, event, done)`` — the optional method of a
#: :class:`BridgeHost` receiving Claude Code hook events (GUI thread); ``done()`` (any
#: thread, once) lets the listener answer the hook request.
type HookEventFn = Callable[[Bridge, str, Path, HookEvent, Callable[[], None]], None]


@dataclass(eq=False)
class Endpoint:
    """One listening socket of a bridge for one target environment."""

    placement: Placement
    port: int
    sock: socket.socket
    cwd: str
    workspace_folders: list[str]
    lock_path: Path
    lock_text: str
    targets: set[str] = field(default_factory=set)  # terminal ids served
    hooks: HookServer | None = None  # the Claude Code hook listener (started with the server)
    hooks_events: bool = True  # the listener serves the hook events
    guide: bool = False  # ... and the MCP endpoint of the review guide
    hook_cwd_warned: bool = False  # GUI thread: a hook from outside the project was logged
    # loop thread only:
    server: Server | None = None
    connections: dict[int, _Conn] = field(default_factory=dict)
    closed: bool = False
    keeper: asyncio.Task[None] | None = None

    @property
    def key(self) -> str:
        return self.placement.key

    @property
    def mapper(self) -> PathMapper:
        return self.placement.mapper


@dataclass(eq=False)
class _Conn:
    ws: ServerConnection
    info: ClientInfo
    tasks: set[asyncio.Task[None]] = field(default_factory=set)


class Bridge:
    """The bridge of one workspace (see the module docstring)."""

    def __init__(
        self,
        runtime: AsyncRuntime,
        dispatcher: Dispatcher,
        host: BridgeHost,
        *,
        project_root: Path,
        editor_pid: int,
        server_version: str = "0",
        token: str | None = None,
        hooks_token: str | None = None,
        ide_name: str = IDE_NAME,
        alive: Callable[[int], bool] | None = None,
        guides: GuideStore | None = None,
        guide_turns: Callable[[Path], Awaitable[Collection[str]]] | None = None,
        guide_enabled: Callable[[], bool] = lambda: True,
        questions: QuestionStore | None = None,
        question_scope: str = "",
        threads: ThreadStore | None = None,
    ) -> None:
        self.runtime = runtime
        self.dispatcher = dispatcher
        self.host = host
        self.project_root = project_root
        self.editor_pid = editor_pid
        self.server_version = server_version
        self.token = token or new_token()
        #: the token of the hook listeners (never the WebSocket token: this one is in the
        #: environment of ``claude`` and its child processes)
        self.hooks_token = hooks_token or new_token()
        #: seconds a prompt hook is held at most while its checkpoint is taken
        self.hook_answer_cap = PROMPT_ANSWER_CAP_S
        self.ide_name = ide_name
        #: the review guide: where guides are kept, how a checkpoint id is verified, and the
        #: setting (asked for every request)
        self.guides = guides
        self.guide_turns = guide_turns
        self.guide_enabled = guide_enabled
        #: where the questions asked about hunks wait for their answers (None: no such tool)
        self.questions = questions
        #: the window this bridge belongs to (terminal ids are per window)
        self.question_scope = question_scope
        #: the review threads (None: no ``reply_review_thread``; ``answer_review_question``
        #: also answers a thread id when the question store knows none by that id)
        self.threads = threads
        self._alive = alive
        self.endpoints: dict[str, Endpoint] = {}
        self._clients: dict[int, ClientInfo] = {}  # GUI thread copy
        self._ids = itertools.count(1)
        self.stopped = False

    # -- GUI thread -------------------------------------------------------------------------
    def clients(self) -> list[ClientInfo]:
        return list(self._clients.values())

    @property
    def connected(self) -> bool:
        return bool(self._clients)

    def endpoint_for(self, key: str) -> Endpoint | None:
        return self.endpoints.get(key)

    def open_endpoint(
        self,
        placement: Placement,
        target: ClaudeTarget,
        *,
        port: int = 0,
        hooks: bool = False,
        hooks_port: int = 0,
        guide: bool = False,
    ) -> Endpoint:
        """The endpoint for ``placement`` (created and bound now if new) serving
        ``target``; the lock file is written in the background. ``port`` asks for a port
        (a restart keeps it; a random one when it is taken). ``hooks``: also bind a Claude
        Code hook listener on the same host (``hooks_port`` when free, else a random one);
        ``guide``: the listener also serves the review guide's MCP endpoint (it is bound
        for ``guide`` alone as well; its hook paths then answer 404)."""
        ep = self.endpoints.get(placement.key)
        if ep is not None:
            ep.targets.add(target.terminal_id)
            return ep
        if self.stopped:
            raise RuntimeError("the bridge was stopped")
        sock = _listen(placement.bind_host, port)
        sock.setblocking(False)
        port = int(sock.getsockname()[1])
        lock_path = placement.lock_dir / f"{port}{lockfile.LOCK_SUFFIX}"
        endpoint = BridgeEndpoint(port, self.token, placement.bind_host, placement.connect_host)
        bound = target.with_bridge(endpoint, lock_path)
        content = lock_file_content(bound, editor_pid=self.editor_pid, ide_name=self.ide_name)
        content.update(placement.lock_extra)
        ep = Endpoint(
            placement,
            port,
            sock,
            cwd=placement.mapper.to_target(self.project_root),
            workspace_folders=list(content["workspaceFolders"]),
            lock_path=lock_path,
            lock_text=json.dumps(content),
            targets={target.terminal_id},
        )
        guide = guide and self.guides is not None
        if hooks or guide:
            try:
                hsock = _listen(placement.bind_host, hooks_port)
                hsock.setblocking(False)
            except OSError as e:
                log.warning("no Claude Code hook listener on %s: %s", placement.bind_host, e)
            else:
                ep.hooks_events, ep.guide = hooks, guide
                ep.hooks = HookServer(
                    hsock,
                    self.hooks_token,
                    functools.partial(self._hook, ep),
                    events=hooks,
                    mcp=self._mcp(ep) if guide else None,
                    mcp_enabled=self.guide_enabled,
                    hosts=(placement.bind_host, placement.connect_host),
                )
        self.endpoints[placement.key] = ep
        self.runtime.submit(self._start(ep))
        return ep

    def bridge_endpoint(self, ep: Endpoint) -> BridgeEndpoint:
        return BridgeEndpoint(
            ep.port,
            self.token,
            ep.placement.bind_host,
            ep.placement.connect_host,
            hooks_port=ep.hooks.port if ep.hooks is not None else None,
            hooks_token=self.hooks_token if ep.hooks is not None else "",
            hooks_events=ep.hooks_events,
            guide=ep.guide and ep.hooks is not None,
        )

    def _mcp(self, ep: Endpoint) -> McpServer:
        from untitled3000 import __version__

        async def call(terminal: str, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
            # a request without a terminal (or of one that is gone) counts for the endpoint's
            # first terminal, like a hook
            tid = terminal if terminal in ep.targets else min(ep.targets, default="")
            if name == guide_tool.TOOL_NAME and self.guides is not None:
                ctx = guide_tool.GuideContext(
                    self.project_root,
                    ep.mapper.to_host,
                    ep.cwd,
                    tid,
                    self.guides,
                    turns=self.guide_turns,
                    received=lambda stored: self.dispatcher.post(
                        lambda: self._guide_received(ep, stored)
                    ),
                    scope=self.question_scope,
                )
                result = await guide_tool.handle(arguments, ctx)
            elif name == thread_tool.TOOL_NAME and self.threads is not None:
                result = thread_tool.handle(arguments, self._thread_ctx(ep, tid))
            elif (
                name == ask_tool.TOOL_NAME
                and self.threads is not None
                and self._is_thread_id(arguments)
            ):
                result = thread_tool.handle(arguments, self._thread_ctx(ep, tid), legacy=True)
            elif name == ask_tool.TOOL_NAME and self.questions is not None:
                ask_ctx = ask_tool.AskContext(
                    self.project_root,
                    ep.mapper.to_host,
                    ep.cwd,
                    tid,
                    self.questions,
                    scope=self.question_scope,
                    answered=lambda question: self.dispatcher.post(
                        lambda: self._question_answered(ep, question)
                    ),
                )
                result = ask_tool.handle(arguments, ask_ctx)
            else:
                return "Unknown tool.", True
            return result.text, result.is_error

        tools = [guide_tool.definition()]
        if self.questions is not None:
            tools.append(ask_tool.definition())
        if self.threads is not None:
            tools.append(thread_tool.definition())
        return McpServer(tools, call, version=__version__)

    def _thread_ctx(self, ep: Endpoint, terminal: str) -> thread_tool.ThreadContext:
        return thread_tool.ThreadContext(
            self.project_root,
            ep.mapper.to_host,
            ep.cwd,
            terminal,
            self.threads,  # type: ignore[arg-type]
            scope=self.question_scope,
            replied=lambda thread: self.dispatcher.post(lambda: self._thread_replied(ep, thread)),
        )

    def _is_thread_id(self, arguments: object) -> bool:
        qid = arguments.get("question_id") if isinstance(arguments, dict) else None
        return isinstance(qid, str) and self.threads is not None and self.threads.has(qid.strip())

    def _thread_replied(self, ep: Endpoint, thread: Any) -> None:
        """GUI thread: a thread got the agent's reply -> the host."""
        tell = getattr(self.host, "thread_replied", None)
        if tell is None or self.stopped or self.endpoints.get(ep.key) is not ep:
            return
        try:
            tell(self, thread)
        except Exception:
            log.exception("handling a review thread reply failed")

    def _question_answered(self, ep: Endpoint, question: Question) -> None:
        """GUI thread: a question was answered → the host."""
        tell = getattr(self.host, "question_answered", None)
        if tell is None or self.stopped or self.endpoints.get(ep.key) is not ep:
            return
        try:
            tell(self, question)
        except Exception:
            log.exception("handling a review answer failed")

    def _guide_received(self, ep: Endpoint, stored: StoredGuide) -> None:
        """GUI thread: a guide was kept → the host."""
        tell = getattr(self.host, "guide_received", None)
        if tell is None or self.stopped or self.endpoints.get(ep.key) is not ep:
            return
        try:
            tell(self, stored)
        except Exception:
            log.exception("handling a review guide failed")

    def _deliver_hook(self, ep: Endpoint, event: HookEvent, done: Callable[[], None]) -> None:
        """GUI thread: hand a hook event to the host (``done()`` at once when nobody takes
        it, the endpoint is gone or the event's ``cwd`` is outside the project)."""
        deliver: HookEventFn | None = getattr(self.host, "hook_event", None)
        if deliver is None or self.stopped or self.endpoints.get(ep.key) is not ep:
            done()
            return
        try:
            root = hook_root(event.cwd, ep.mapper.to_host, self.project_root)
        except Exception:
            root = None
        if root is None:
            if not ep.hook_cwd_warned:  # once per endpoint (its claude keeps its cwd)
                ep.hook_cwd_warned = True
                log.warning(
                    "Claude Code hook of %s ignored: its cwd %s is not in the project %s",
                    ep.key,
                    event.cwd,
                    self.project_root,
                )
            done()
            return
        if event.kind in TOOL_KINDS:
            # the file the tool writes, as the editor names it; outside the project (or no
            # path at all): nothing for the review
            try:
                file = tool_file(event, ep.mapper.to_host, self.project_root)
            except Exception:
                file = None
            if file is None:
                log.debug("Claude Code %s hook of %s ignored: %r", event.kind, ep.key, event.path)
                done()
                return
            event = replace(event, path=str(file))
        # the terminal the hook's path names; a hook without one (or of a terminal that
        # is gone) counts for the endpoint's first terminal, as before the path named any
        tid = event.terminal if event.terminal in ep.targets else min(ep.targets, default="")
        try:
            deliver(self, tid, root, event, done)
        except Exception:
            log.exception("handling a Claude Code hook failed")
            done()

    def release(self, terminal_id: str) -> list[str]:
        """``terminal_id`` is gone: close the endpoints nobody uses any more (their keys)."""
        closed: list[str] = []
        for key, ep in list(self.endpoints.items()):
            ep.targets.discard(terminal_id)
            if not ep.targets:
                self.close_endpoint(key)
                closed.append(key)
        return closed

    def close_endpoint(self, key: str) -> concurrent.futures.Future[None] | None:
        ep = self.endpoints.pop(key, None)
        if ep is None:
            return None
        for cid in [c.id for c in self._clients.values() if c.endpoint == key]:
            self._clients.pop(cid, None)
        return self.runtime.submit(self._close(ep))

    def stop(self) -> concurrent.futures.Future[None]:
        """Close every endpoint (connections, sockets, lock files)."""
        self.stopped = True
        futs = [f for key in list(self.endpoints) if (f := self.close_endpoint(key)) is not None]
        self._clients.clear()

        async def all_closed() -> None:
            for f in futs:
                with contextlib.suppress(Exception):
                    await asyncio.wrap_future(f)

        return self.runtime.submit(all_closed())

    def broadcast(self, build: Callable[[Endpoint], str | None]) -> None:
        """Send a notification to every initialized client; ``build(endpoint)`` makes the
        message for that endpoint's targets (its paths) or ``None`` to skip it."""
        messages: list[tuple[Endpoint, str]] = []
        for ep in self.endpoints.values():
            if not any(c.endpoint == ep.key for c in self._clients.values()):
                continue
            try:
                msg = build(ep)
            except Exception:
                log.exception("building a Claude Code notification failed")
                continue
            if msg is not None:
                messages.append((ep, msg))
        if messages:
            self.runtime.submit(self._send_all(messages))

    # -- loop thread ------------------------------------------------------------------------
    async def _hook(self, ep: Endpoint, event: HookEvent) -> None:
        """A hook request: post it to the GUI thread; the answer of a prompt and of a
        ``PreToolUse`` waits for ``done()`` (``core.claude_hooks.HELD``: at most
        :attr:`hook_answer_cap` s for a prompt, a shorter fixed time before a tool call)."""
        loop = asyncio.get_running_loop()
        answered: asyncio.Future[None] = loop.create_future()
        event = replace(event, received=time.monotonic())

        def finish() -> None:
            if not answered.done():
                answered.set_result(None)

        def done() -> None:
            with contextlib.suppress(RuntimeError):  # the loop is gone: nobody waits
                loop.call_soon_threadsafe(finish)

        self.dispatcher.post(lambda: self._deliver_hook(ep, event, done))
        cap = self.hook_answer_cap if event.kind == "prompt" else HELD.get(event.kind)
        if cap is None:
            return
        try:
            await asyncio.wait_for(answered, cap)
        except TimeoutError:
            log.info(
                "Claude Code %s hook of %s answered after %g s unhandled", event.kind, ep.key, cap
            )

    async def _start(self, ep: Endpoint) -> None:
        from websockets.asyncio.server import serve

        if ep.hooks is not None and not ep.closed:
            try:
                await ep.hooks.start()
            except Exception:
                # nobody would accept: every prompt of that claude would wait for the hook's
                # timeout; a closed port fails fast (a non-blocking hook error)
                log.exception("cannot start the Claude Code hook listener: closing its port")
                hooks, ep.hooks = ep.hooks, None
                with contextlib.suppress(Exception):
                    await hooks.close()
        try:
            ep.server = await serve(
                functools.partial(self._serve_connection, ep),
                sock=ep.sock,
                process_request=self._check_auth,
                select_subprotocol=_select_subprotocol,
                max_size=MAX_MESSAGE,
                ping_interval=30,
                ping_timeout=60,
                server_header=None,
            )
        except Exception:
            log.exception("cannot start the Claude Code bridge on port %d", ep.port)
            with contextlib.suppress(OSError):
                ep.sock.close()
            return
        if ep.closed:  # closed while starting
            await self._shutdown_server(ep)
            return
        loop = asyncio.get_running_loop()
        alive = self._alive
        try:
            await loop.run_in_executor(None, lockfile.write_lock, ep.lock_path, ep.lock_text)
            lockfile.track(ep.lock_path)
            if alive is not None:
                await loop.run_in_executor(
                    None,
                    functools.partial(
                        lockfile.remove_stale,
                        ep.lock_path.parent,
                        alive,
                        ide_name=self.ide_name,
                        keep=frozenset({ep.lock_path}),
                    ),
                )
        except OSError as e:
            log.error("cannot write the Claude Code lock file %s: %s", ep.lock_path, e)
        if ep.closed:
            await self._remove_lock(ep)
            return
        ep.keeper = asyncio.create_task(self._keep_lock(ep))

    async def _keep_lock(self, ep: Endpoint) -> None:
        """Re-create the lock file when it disappears: ``claude`` deletes lock files it
        thinks are stale (e.g. a ``claude`` in a NAT-mode distribution deletes a Windows
        lock whose bridge only listens on 127.0.0.1 — verified, 2.1.332)."""
        loop = asyncio.get_running_loop()
        while not ep.closed:
            await asyncio.sleep(LOCK_CHECK)
            if ep.closed:
                return
            try:
                there = await loop.run_in_executor(None, ep.lock_path.exists)
                if not there and not ep.closed:
                    log.info("Claude Code lock file %s vanished: writing it again", ep.lock_path)
                    await loop.run_in_executor(
                        None, lockfile.write_lock, ep.lock_path, ep.lock_text
                    )
            except OSError as e:
                log.warning("cannot check the Claude Code lock file %s: %s", ep.lock_path, e)

    async def _close(self, ep: Endpoint) -> None:
        ep.closed = True
        if ep.keeper is not None:
            ep.keeper.cancel()
        if ep.hooks is not None:
            await ep.hooks.close()
        await self._shutdown_server(ep)
        await self._remove_lock(ep)

    async def _shutdown_server(self, ep: Endpoint) -> None:
        server = ep.server
        if server is None:
            with contextlib.suppress(OSError):
                ep.sock.close()
            return
        for conn in list(ep.connections.values()):
            for t in list(conn.tasks):
                t.cancel()
        server.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(server.wait_closed(), 5)

    async def _remove_lock(self, ep: Endpoint) -> None:
        lockfile.untrack(ep.lock_path)
        await asyncio.get_running_loop().run_in_executor(None, lockfile.remove_lock, ep.lock_path)

    def _check_auth(
        self, connection: ServerConnection, request: HttpRequest
    ) -> HttpResponse | None:
        given = request.headers.get(AUTH_HEADER)
        if given is None or not secrets.compare_digest(given.encode(), self.token.encode()):
            log.warning("Claude Code bridge: refused a connection without the right token")
            return connection.respond(http.HTTPStatus.UNAUTHORIZED, "Unauthorized\n")
        return None

    async def _serve_connection(self, ep: Endpoint, ws: ServerConnection) -> None:
        from websockets.exceptions import ConnectionClosed

        conn = _Conn(ws, ClientInfo(next(self._ids), ep.key))
        ep.connections[conn.info.id] = conn
        self._publish(conn.info)
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    try:
                        raw = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        await self._send(conn, P.error_response(None, P.PARSE_ERROR, "Not UTF-8"))
                        continue
                await self._receive(ep, conn, raw)
        except ConnectionClosed:
            pass
        finally:
            for t in list(conn.tasks):
                t.cancel()
            ep.connections.pop(conn.info.id, None)
            gone = conn.info
            self.dispatcher.post(lambda: self._gone(gone))

    async def _receive(self, ep: Endpoint, conn: _Conn, raw: str) -> None:
        try:
            msg = P.parse_message(raw)
        except P.ProtocolError as e:
            await self._send(conn, P.error_response(e.msg_id, e.code, str(e)))
            return
        if isinstance(msg, P.Response):
            return  # we send no requests
        if isinstance(msg, P.Notification):
            self._notification(conn, msg)
            return
        task = asyncio.create_task(self._request(ep, conn, msg))
        conn.tasks.add(task)
        task.add_done_callback(conn.tasks.discard)

    def _notification(self, conn: _Conn, msg: P.Notification) -> None:
        if msg.method == P.INITIALIZED:
            conn.info = replace(conn.info, initialized=True)
            self._publish(conn.info)
        elif msg.method == P.IDE_CONNECTED:
            pid = msg.params.get("pid")
            if isinstance(pid, int) and not isinstance(pid, bool):
                conn.info = replace(conn.info, pid=pid)
                self._publish(conn.info)
        else:
            log.debug("Claude Code notification %s ignored", msg.method)

    async def _request(self, ep: Endpoint, conn: _Conn, msg: P.Request) -> None:
        try:
            result = await self._answer(ep, conn, msg)
        except P.ToolError as e:
            await self._send(conn, P.error_response(msg.id, e.code, e.message, e.data))
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("Claude Code request %s failed", msg.method)
            await self._send(conn, P.error_response(msg.id, P.INTERNAL_ERROR, str(e)))
            return
        await self._send(conn, P.response(msg.id, result))

    async def _answer(self, ep: Endpoint, conn: _Conn, msg: P.Request) -> Any:
        method = msg.method
        if method == P.INITIALIZE:
            name, version = P.client_info(msg.params)
            conn.info = replace(conn.info, name=name, version=version)
            self._publish(conn.info)
            return P.initialize_result(msg.params, self.server_version)
        if method == P.TOOLS_LIST:
            return P.tools_list()
        if method == P.TOOLS_CALL:
            return await self._call_tool(ep, conn, msg.params)
        if method == P.PROMPTS_LIST:
            return {"prompts": []}
        if method == P.RESOURCES_LIST:
            return {"resources": []}
        if method == P.PING:
            return {}
        raise P.ToolError("Method not found", code=P.METHOD_NOT_FOUND, data=method)

    async def _call_tool(self, ep: Endpoint, conn: _Conn, params: dict[str, Any]) -> Any:
        name = params.get("name")
        spec = P.TOOLS_BY_NAME.get(name) if isinstance(name, str) else None
        if spec is None:
            raise P.ToolError(f"Tool not found: {name}", code=P.METHOD_NOT_FOUND)
        args = P.validate_arguments(spec, params.get("arguments"))
        call = ToolCall(spec, args, conn.info, ep.mapper, ep.cwd)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any] | P.ToolError] = loop.create_future()

        def settle(value: dict[str, Any] | P.ToolError) -> None:
            if not fut.done():
                fut.set_result(value)

        def reply(value: dict[str, Any] | P.ToolError) -> None:  # any thread, once
            with contextlib.suppress(RuntimeError):  # loop already closed
                loop.call_soon_threadsafe(settle, value)

        def ask() -> None:
            try:
                self.host.call_tool(self, call, reply)
            except P.ToolError as e:
                reply(e)
            except Exception as e:
                log.exception("Claude Code tool %s failed", call.name)
                reply(P.ToolError(f"{call.name} failed: {e}"))

        self.dispatcher.post(ask)
        timeout = None if spec.blocking else TOOL_TIMEOUT
        try:
            value = await asyncio.wait_for(fut, timeout)
        except TimeoutError:
            raise P.ToolError(f"{call.name}: the editor did not answer in time") from None
        if isinstance(value, P.ToolError):
            raise value
        return value

    async def _send(self, conn: _Conn, text: str) -> None:
        from websockets.exceptions import ConnectionClosed

        with contextlib.suppress(ConnectionClosed):
            await conn.ws.send(text)

    async def _send_all(self, messages: list[tuple[Endpoint, str]]) -> None:
        for ep, text in messages:
            for conn in list(ep.connections.values()):
                if conn.info.initialized or conn.info.name:
                    await self._send(conn, text)

    def _publish(self, info: ClientInfo) -> None:
        def update() -> None:
            if self.stopped or info.endpoint not in self.endpoints:
                return
            self._clients[info.id] = info
            self.host.clients_changed(self)

        self.dispatcher.post(update)

    # -- GUI thread (posted) ----------------------------------------------------------------
    def _gone(self, info: ClientInfo) -> None:
        known = self._clients.pop(info.id, None)
        self.host.client_gone(self, known or info)
        self.host.clients_changed(self)


def _select_subprotocol(
    connection: ServerConnection, offered: Sequence[Subprotocol]
) -> Subprotocol | None:
    """``mcp`` when the client offers it (Claude Code does), else none — a client that
    offers no subprotocol is accepted too."""
    return next((s for s in offered if s == WS_SUBPROTOCOL), None)


def _family(host: str) -> socket.AddressFamily:
    return socket.AF_INET6 if ":" in host else socket.AF_INET


def _listen(host: str, port: int) -> socket.socket:
    """A listening socket on ``host`` (never all interfaces): ``port`` if it is free, else a
    random one from the OS."""
    if host in ("", "0.0.0.0", "::"):
        raise ValueError("the bridge never listens on all interfaces")
    if port:
        try:
            return socket.create_server((host, port), family=_family(host))
        except OSError:
            pass
    return socket.create_server((host, 0), family=_family(host))
