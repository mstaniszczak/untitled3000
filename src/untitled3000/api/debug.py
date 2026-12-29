"""Debug sessions (Plugin API 1.3.0): start a program under the editor's debugger and look
into it when it stops — :attr:`untitled3000.api.PluginContext.debug`. Re-exported by
:mod:`untitled3000.api`; author guide: ``docs/dev/plugins.md``, "Debug sessions (API
1.3.0)".

A session a plugin starts is an ordinary session of the editor: the Debug UI shows it
(breakpoints, stepping, Variables, Call Stack, the Debug Console are the editor's own), the
user can stop it. Plugins see the user's sessions too. Results that take a round trip to
the debugger are :class:`~untitled3000.api.Pending` (``then`` on the GUI thread, or
``await`` in a coroutine)::

    def on_stop(ev: api.StoppedEvent) -> None:
        session.evaluate("len(parts)", frame_id=ev.frame_id).then(
            lambda r: ctx.window.status_message(f"{r.value} parts")
        )

This module is part of the plugin API contract (it imports only the standard library).
"""

from __future__ import annotations

import abc
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from untitled3000.api._deprecation import WarnList, by_id

if TYPE_CHECKING:
    from untitled3000.api.host import Pending
    from untitled3000.core.disposable import Disposable

__all__ = [
    "Debug",
    "DebugError",
    "DebugSession",
    "DebugSessionState",
    "EvalContext",
    "EvalResult",
    "Scope",
    "StackFrame",
    "StoppedEvent",
    "Variable",
]

type DebugSessionState = Literal["running", "stopped", "ended"]
type EvalContext = Literal["repl", "watch", "hover", "clipboard", "variables"]


class DebugError(RuntimeError):
    """A debug session could not start, or the debugger refused a request: the message
    says why (``"name 'x' is not defined"``, "the session has ended", "… is running in
    this window: stop it first", an interpreter that was not found …). Added in API
    1.3.0."""


@dataclass(frozen=True, slots=True)
class StackFrame:
    """A frame of a stopped thread: ``id`` (for :meth:`DebugSession.evaluate` /
    :meth:`DebugSession.scopes`; valid only while the session stays stopped there),
    ``name`` (the function), ``path`` (its file; None for frames without one) and ``line``
    (0-based; None when unknown). Added in API 1.3.0."""

    id: int
    name: str
    path: Path | None = None
    line: int | None = None


@dataclass(frozen=True, slots=True)
class StoppedEvent:
    """What :meth:`DebugSession.on_stopped` gets: the ``reason`` (``"breakpoint"``,
    ``"step"``, ``"exception"``, ``"pause"``, ``"entry"`` …), the ``thread_id`` that
    stopped, its ``frames`` (the top ones, at most 20; :meth:`DebugSession.stack_trace` for
    all) and ``frame_id``: the frame the stop is at — the top frame with a source file (the
    one the editor shows), else the top frame (None: no frames). Added in API 1.3.0.

    Every plugin gets its own event, so ``frames`` is yours; do not change it (since API
    1.11.0 it reports when you do; it is a tuple in 2.0.0)."""

    reason: str
    thread_id: int | None
    frame_id: int | None
    frames: list[StackFrame] = field(default_factory=list[StackFrame])

    def __post_init__(self) -> None:
        # your own copy of the list: do not change it (it reports when you do since API
        # 1.11.0 — a tuple in 2.0.0)
        object.__setattr__(self, "frames", WarnList.of(by_id("stopped_event.frames"))(self.frames))


@dataclass(frozen=True, slots=True)
class EvalResult:
    """The value of an expression: ``value`` (its text, as the debugger shows it), ``type``
    (the type's name; None when the debugger does not say) and ``variables_reference``
    (> 0: it has children — :meth:`DebugSession.variables`). Added in API 1.3.0."""

    value: str
    type: str | None = None
    variables_reference: int = 0


@dataclass(frozen=True, slots=True)
class Variable:
    """A named value (a local, an attribute, an item): ``name``, ``value``, ``type``,
    ``variables_reference`` (> 0: it has children). Added in API 1.3.0."""

    name: str
    value: str
    type: str | None = None
    variables_reference: int = 0


@dataclass(frozen=True, slots=True)
class Scope:
    """A frame's scope (``"Locals"``, ``"Globals"`` …): ``name`` and the
    ``variables_reference`` of its variables. Added in API 1.3.0."""

    name: str
    variables_reference: int


class DebugSession(abc.ABC):
    """A debug session — one a plugin started (:meth:`Debug.start`) or the user did. Added
    in API 1.3.0.

    * Callbacks (``on_stopped`` …) run on the GUI thread; an exception in one goes to the
      Plugins log. They are added to your plugin's subscriptions and dropped when the
      session ends.
    * Requests (:meth:`stack_trace`, :meth:`evaluate`, :meth:`scopes`, :meth:`variables`)
      return a :class:`~untitled3000.api.Pending`: ``then`` on the GUI thread, or ``await``
      it in a coroutine (they may be called there too — the request goes to the editor's
      loop). They fail with :class:`DebugError` (the debugger's message; also when the
      session has ended or is not stopped where it must be).
    """

    @property
    @abc.abstractmethod
    def id(self) -> str:
        """Unique while the editor runs (``"<window>:<n>"``)."""

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """The configuration's ``name`` (shown in the Debug UI and the status bar)."""

    @property
    @abc.abstractmethod
    def config(self) -> dict[str, Any]:
        """The launch configuration (a copy): the plugin's as given to :meth:`Debug.start`
        (with ``python_path`` merged into ``env``), or the ``launch.json`` entry the user
        started (``${…}`` variables as written)."""

    @property
    @abc.abstractmethod
    def started_by(self) -> str | None:
        """The plugin that started it (its name); None: the user."""

    @property
    @abc.abstractmethod
    def project_root(self) -> Path | None:
        """The project of the window the session runs in (None: no project)."""

    @property
    @abc.abstractmethod
    def state(self) -> DebugSessionState:
        """``"running"`` (also while starting, and in the moment between the program's exit
        and the session's end), ``"stopped"`` (a breakpoint, a step, an exception, a pause —
        requests about frames work now) or ``"ended"`` (for good)."""

    @property
    @abc.abstractmethod
    def exit_code(self) -> int | None:
        """The program's exit code once it is known (None before, or for an attach)."""

    @property
    @abc.abstractmethod
    def last_stop(self) -> StoppedEvent | None:
        """The current stop while :attr:`state` is ``"stopped"`` (once its frames are
        known), else None."""

    @abc.abstractmethod
    def on_stopped(self, fn: Callable[[StoppedEvent], None]) -> Disposable:
        """``fn(event)`` each time the program stops — after its frames were fetched. When
        the session is stopped already (and its frames are known), ``fn`` is called soon
        for that stop too, so registering late misses nothing."""

    @abc.abstractmethod
    def on_continued(self, fn: Callable[[], None]) -> Disposable:
        """``fn()`` each time the program runs again after a stop (continue, a step)."""

    @abc.abstractmethod
    def on_ended(self, fn: Callable[[], None]) -> Disposable:
        """``fn()`` once when the session ends (at once — soon — if it has ended already).
        A new session can be started from ``fn``."""

    @abc.abstractmethod
    def stack_trace(self, thread_id: int | None = None) -> Pending[list[StackFrame]]:
        """Every frame of ``thread_id`` (None: the thread that stopped last), the top one
        first. The session must be stopped."""

    @abc.abstractmethod
    def evaluate(
        self, expression: str, *, frame_id: int | None = None, context: EvalContext = "repl"
    ) -> Pending[EvalResult]:
        """Evaluate ``expression`` in ``frame_id`` (None: the current stop's frame, see
        :attr:`StoppedEvent.frame_id`). ``context``: ``"repl"`` (like the Debug Console;
        statements and side effects allowed), ``"watch"``, ``"hover"``, ``"clipboard"``
        (debugpy shortens long values except here) or ``"variables"``. A bad ``context``
        raises ``ValueError``; the debugger's error (``NameError`` …) fails the
        :class:`~untitled3000.api.Pending` with :class:`DebugError`."""

    @abc.abstractmethod
    def scopes(self, frame_id: int | None = None) -> Pending[list[Scope]]:
        """The scopes of ``frame_id`` (None: the current stop's frame) — ``Locals`` first
        with debugpy."""

    @abc.abstractmethod
    def variables(self, reference: int) -> Pending[list[Variable]]:
        """The children of a ``variables_reference`` (> 0) from :class:`Scope`,
        :class:`EvalResult` or :class:`Variable` — valid while the session stays stopped
        where it was fetched."""

    @abc.abstractmethod
    def stop(self) -> None:
        """End the session like the Debug UI's Stop (a launched program is terminated, an
        attached one keeps running). Nothing happens once it has ended."""


class Debug(abc.ABC):
    """The editor's debugger for plugins (:attr:`~untitled3000.api.PluginContext.debug`).
    Added in API 1.3.0."""

    @property
    @abc.abstractmethod
    def sessions(self) -> list[DebugSession]:
        """The sessions that have not ended, in every window, oldest first."""

    @abc.abstractmethod
    def start(
        self,
        config: Mapping[str, Any],
        *,
        name: str | None = None,
        project_root: str | Path | None = None,
        python_path: Sequence[str | Path] | None = None,
    ) -> Pending[DebugSession]:
        """Start ``config`` — a ``launch.json`` configuration as a mapping (``{"type":
        "python", "module": "my_runner", "args": [script], "cwd": …, "env": {…}, "python":
        …, "justMyCode": …, "stopOnEntry": …}``; see ``docs/dev/debugger.md``) — in the
        editor's debugger, exactly like a configuration the user picked: the Debug UI shows
        it, ``debug.save_before_start`` saves modified tabs first.

        * ``name``: the session's name (default: the configuration's ``"name"``, else
          ``"<plugin>: debug"``). ``${workspaceFolder}`` / ``${file}`` … work
          (``${file}``: the active tab's file); ``${input:…}`` raises ``ValueError``.
        * ``project_root``: the window to run in — the one showing that project (default:
          the active window); its project's interpreter is the default ``"python"``.
        * ``python_path``: absolute folders put in front of the program's ``PYTHONPATH``
          (the configuration's ``env`` value, else the editor's) — e.g. your plugin's
          folder with a runner module, run as ``"module"``. Local launches only.
        * The result arrives once the session runs (or stopped on entry): a
          :class:`DebugSession`. It fails with :class:`DebugError` when a session already
          runs in that window (one per window: stop it first), the configuration is
          refused, the interpreter is missing, the debugger could not start.
        * A configuration that is not JSON data, or a bad argument, raises ``TypeError`` /
          ``ValueError`` at once.
        """

    @abc.abstractmethod
    def on_session_started(self, fn: Callable[[DebugSession], None]) -> Disposable:
        """``fn(session)`` when any session starts (the user's too), before it can stop —
        register :meth:`DebugSession.on_stopped` there to see its first stop. Added to the
        plugin's subscriptions."""

    @abc.abstractmethod
    def on_session_ended(self, fn: Callable[[DebugSession], None]) -> Disposable:
        """``fn(session)`` when any session ends. Added to the plugin's subscriptions."""
