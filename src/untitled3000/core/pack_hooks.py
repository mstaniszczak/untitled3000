"""Calling the Python hooks of language packs (API 1.8.0; ``docs/dev/language-packs.md``,
"Python hooks"). Pure: no wx, no I/O of its own.

The plugin host (``ui/plugins/hooks.py``) **publishes** the functions of an activated pack
(:meth:`PackHooks.publish`, keyed by their ``"module:function"``), says when a pack cannot
give them (:meth:`PackHooks.fail`: activation failed, environment missing) and takes them
back when the pack stops (:meth:`PackHooks.retract`). It also keeps each pack's settings
(:meth:`PackHooks.set_settings`), read by the callers from any thread.

Callers — the LSP manager, the debug adapter of a pack, the launch templates — run in
worker threads and :meth:`PackHooks.call` a hook there: it asks the host to activate the
pack when its hooks are not published yet (:attr:`PackHooks.activator`, which posts to the
GUI thread) and waits for that (``activation_limit``), then runs the hook in a thread of
its own (``pack-hook-<plugin>``, a daemon) for at most ``limit`` seconds — one thread per
call, so a pack whose hooks hang can never take the threads another pack's hooks need. A
hook past its limit keeps its thread (Python cannot stop it); a pack has at most
:data:`MAX_RUNNING` calls running and :data:`MAX_STUCK` past their limit: beyond that its
calls fail at once. Both counts outlive :meth:`PackHooks.retract`, so a reloaded pack whose
old calls still hang stays capped until they end. Every failure is a
:class:`HookFailure` with the text the user sees; unexpected exceptions go to the
:attr:`PackHooks.reporter` (the Plugins log) with their traceback.

``check_*`` turn what a hook returned into the editor's own values, refusing wrong types
with a precise message.
"""

from __future__ import annotations

import concurrent.futures
import copy
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from untitled3000.api.packs import (
    AdapterLaunch,
    AdapterStart,
    HookError,
    ServerLaunch,
    ServerStart,
    Templates,
)

log = logging.getLogger(__name__)

MAX_RUNNING = 3  # hook calls of one pack running at once (stuck ones included)
START_LIMIT = 5.0  # s: a server's / an adapter's start hook
ACTIVATION_LIMIT = 10.0  # s: waiting for the pack's activation before a start hook
TEMPLATES_LIMIT = (
    2.0  # s: a templates hook, activation included (``shared_limit``; delays the picker)
)
MAX_STUCK = 2  # hook calls of one pack past their limit and still running: no more calls

type Reporter = Callable[[str, str, BaseException | None], None]


class HookFailure(Exception):
    """A hook could not give its result; ``str()`` is the message for the user.
    ``refused``: the hook refused on purpose (``api.HookError``)."""

    def __init__(self, message: str, *, refused: bool = False) -> None:
        super().__init__(message)
        self.refused = refused


class PackHooks:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ready: dict[str, Mapping[str, Callable[..., Any]]] = {}
        self._failed: dict[str, str] = {}  # plugin → why its hooks are not available
        self._waiting: dict[str, concurrent.futures.Future[bool]] = {}
        # per plugin, kept across retract(): calls running in their thread / past the limit
        self._running: dict[str, int] = {}
        self._stuck: dict[str, int] = {}
        self._settings: dict[str, Mapping[str, Any]] = {}
        #: ``activator(plugin)``: start the pack (any thread; the host posts to the GUI)
        self.activator: Callable[[str], None] | None = None
        #: ``reporter(plugin, message, exception)``: the Plugins log
        self.reporter: Reporter | None = None

    # == the host (GUI thread) ===================================================================
    def publish(self, plugin: str, hooks: Mapping[str, Callable[..., Any]]) -> None:
        """``plugin`` is active: its hooks by ``"module:function"``."""
        with self._lock:
            self._ready[plugin] = dict(hooks)
            self._failed.pop(plugin, None)
            waiting = self._waiting.pop(plugin, None)
        if waiting is not None and not waiting.done():
            waiting.set_result(True)

    def fail(self, plugin: str, message: str) -> None:
        """``plugin``'s hooks cannot be had (``message``: why) until it is published."""
        with self._lock:
            self._ready.pop(plugin, None)
            self._failed[plugin] = message
            waiting = self._waiting.pop(plugin, None)
        if waiting is not None and not waiting.done():
            waiting.set_result(False)

    def retract(self, plugin: str) -> None:
        """``plugin`` stopped (deactivated, disabled, reloaded, removed): its hooks are
        gone; a later call activates it again. Calls still running finish in their thread."""
        with self._lock:
            self._ready.pop(plugin, None)
            self._failed.pop(plugin, None)

    def forget(self, plugin: str) -> None:
        """``plugin`` is no longer a pack with hooks (disabled / removed): settings too."""
        self.retract(plugin)
        with self._lock:
            self._settings.pop(plugin, None)
            waiting = self._waiting.pop(plugin, None)
        if waiting is not None and not waiting.done():
            waiting.set_result(False)

    def set_settings(self, plugin: str, values: Mapping[str, Any]) -> None:
        """The pack's own settings by declared key (as resolved now)."""
        frozen = MappingProxyType(copy.deepcopy(dict(values)))
        with self._lock:
            self._settings[plugin] = frozen

    def settings(self, plugin: str) -> Mapping[str, Any]:
        """Any thread: the pack's settings (an empty mapping before the host set them)."""
        with self._lock:
            return self._settings.get(plugin, MappingProxyType({}))

    def is_ready(self, plugin: str) -> bool:
        with self._lock:
            return plugin in self._ready

    # == callers (worker threads) ================================================================
    def call(
        self,
        plugin: str,
        ref: str,
        arg: Any,
        *,
        point: str,
        limit: float = START_LIMIT,
        activation_limit: float = ACTIVATION_LIMIT,
        shared_limit: bool = False,
    ) -> Any:
        """Blocking — never on the GUI thread (the activation needs it): ``ref`` of
        ``plugin`` called with ``arg``; ``point`` names the call point in messages
        (``"start"``). ``shared_limit``: ``limit`` covers the activation and the hook
        together (one deadline). Raises :class:`HookFailure`."""
        if threading.current_thread() is threading.main_thread():
            raise RuntimeError("pack hooks are not called on the GUI thread")
        t0 = time.monotonic()
        if shared_limit:
            activation_limit = min(activation_limit, limit)
        fn = self._resolve(plugin, ref, activation_limit)
        if shared_limit:
            limit = max(limit - (time.monotonic() - t0), 0.05)
        with self._lock:
            stuck, running = self._stuck.get(plugin, 0), self._running.get(plugin, 0)
            if stuck >= MAX_STUCK:
                raise HookFailure(
                    f"the plugin {plugin}'s hooks do not answer: {stuck} calls still running "
                    "past their time limit (they must end, or restart the editor)"
                )
            if running >= MAX_RUNNING:
                raise HookFailure(
                    f"the plugin {plugin} already has {running} hook calls running: try again"
                )
            self._running[plugin] = running + 1
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        abandoned = threading.Event()

        def run() -> None:
            try:
                fut.set_result(fn(arg))
            except BaseException as e:  # delivered to the caller (or dropped when abandoned)
                fut.set_exception(e)
            finally:
                with self._lock:
                    self._running[plugin] -= 1
                    if not self._running[plugin]:
                        del self._running[plugin]
                    if abandoned.is_set():
                        self._stuck[plugin] -= 1
                        if not self._stuck[plugin]:
                            del self._stuck[plugin]

        threading.Thread(target=run, name=f"pack-hook-{plugin}", daemon=True).start()
        try:
            return fut.result(timeout=limit)
        except concurrent.futures.TimeoutError:
            with self._lock:
                if not fut.done():  # still running: counted until its thread ends
                    abandoned.set()
                    self._stuck[plugin] = self._stuck.get(plugin, 0) + 1
            raise HookFailure(
                f"the hook {point} of the plugin {plugin} did not answer in {limit:g} s"
            ) from None
        except HookError as e:
            raise HookFailure(str(e), refused=True) from None
        except Exception as e:
            message = f"the hook {point} of the plugin {plugin} failed: {type(e).__name__}: {e}"
            self._report(plugin, f"hook {point} ({ref}) failed", e)
            raise HookFailure(message) from None

    def _resolve(self, plugin: str, ref: str, activation_limit: float) -> Callable[..., Any]:
        ask = False
        with self._lock:
            hooks = self._ready.get(plugin)
            failed = self._failed.get(plugin)
            waiting: concurrent.futures.Future[bool] | None = None
            if hooks is None and failed is None:
                waiting = self._waiting.get(plugin)
                if waiting is None:
                    waiting = self._waiting[plugin] = concurrent.futures.Future()
                    ask = True
        if waiting is not None:
            if ask:
                activator = self.activator
                if activator is None:
                    self.fail(plugin, "plugins are not running")
                else:
                    activator(plugin)
            try:
                waiting.result(timeout=activation_limit)
            except concurrent.futures.TimeoutError:
                raise HookFailure(
                    f"the plugin {plugin} did not start in {activation_limit:g} s"
                ) from None
            with self._lock:
                hooks = self._ready.get(plugin)
                failed = self._failed.get(plugin)
        if hooks is None:
            raise HookFailure(f"the plugin {plugin} is not ready: {failed or 'not active'}")
        fn = hooks.get(ref)
        if fn is None:
            raise HookFailure(f"the plugin {plugin} has no hook {ref} (see the Plugins log)")
        return fn

    def _report(self, plugin: str, message: str, exc: BaseException | None) -> None:
        reporter = self.reporter
        if reporter is None:
            log.warning("plugin %s: %s", plugin, message, exc_info=exc)
            return
        try:
            reporter(plugin, message, exc)
        except Exception:
            log.exception("reporting a hook failure of %s failed", plugin)


#: the editor's one registry
HOOKS = PackHooks()


# == checking results ==========================================================================
@dataclass(frozen=True, slots=True)
class ServerPlan:
    """A server start as the editor will do it (a checked :class:`ServerLaunch`)."""

    command: tuple[str, ...]
    settings: dict[str, Any]
    initialization_options: Any
    env: dict[str, str | None]
    search_dirs: tuple[Path, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AdapterPlan:
    """An adapter start as the editor will do it (a checked :class:`AdapterLaunch`)."""

    command: tuple[str, ...]
    arguments: dict[str, Any]
    env: dict[str, str | None] = field(default_factory=dict[str, str | None])
    search_dirs: tuple[Path, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TemplatesPlan:
    configurations: tuple[dict[str, Any], ...] | None = None
    inputs: dict[str, str] = field(default_factory=dict[str, str])
    values: dict[str, str] = field(default_factory=dict[str, str])


def _wrong(point: str, plugin: str, what: str) -> HookFailure:
    return HookFailure(f"the hook {point} of the plugin {plugin} returned {what}")


def _json(value: Any, point: str, plugin: str, name: str) -> Any:
    try:
        return json.loads(json.dumps(value))
    except (TypeError, ValueError) as e:
        raise _wrong(point, plugin, f"{name} that is not JSON ({e})") from None


def _argv(value: Any, point: str, plugin: str) -> tuple[str, ...]:
    if (
        isinstance(value, str)
        or not isinstance(value, Sequence)
        or not value
        or not all(isinstance(a, str) for a in value)
        or not value[0]
    ):
        raise _wrong(point, plugin, f"a command that is not a non-empty list of strings: {value!r}")
    return tuple(value)


def _env(value: Any, point: str, plugin: str) -> dict[str, str | None]:
    if not isinstance(value, Mapping) or not all(
        isinstance(k, str) and k and (v is None or isinstance(v, str)) for k, v in value.items()
    ):
        raise _wrong(point, plugin, f"an env that is not names to strings / None: {value!r}")
    return dict(value)


def _dirs(value: Any, point: str, plugin: str) -> tuple[Path, ...]:
    if isinstance(value, (str, Path)) or not isinstance(value, Sequence):
        raise _wrong(point, plugin, f"search_dirs that are not a list of folders: {value!r}")
    out: list[Path] = []
    for d in value:
        if not isinstance(d, (str, Path)) or not Path(d).is_absolute():
            raise _wrong(point, plugin, f"a search dir that is not an absolute folder: {d!r}")
        out.append(Path(d))
    return tuple(out)


def _notes(value: Any, point: str, plugin: str) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise _wrong(point, plugin, f"notes that are not a list of strings: {value!r}")
    if not all(isinstance(n, str) for n in value):
        raise _wrong(point, plugin, f"notes that are not a list of strings: {value!r}")
    return tuple(value)


def check_server_launch(result: Any, start: ServerStart, point: str = "start") -> ServerPlan:
    """``result`` of a server start hook (``None`` = no change) as a :class:`ServerPlan`."""
    plugin = start.plugin
    if result is None:
        result = start.launch()
    if not isinstance(result, ServerLaunch):
        raise _wrong(point, plugin, f"{type(result).__name__}, not api.ServerLaunch")
    settings = _json(result.settings, point, plugin, "settings")
    if not isinstance(settings, dict):
        raise _wrong(point, plugin, "settings that are not an object")
    return ServerPlan(
        command=_argv(result.command, point, plugin),
        settings=settings,
        initialization_options=_json(
            result.initialization_options, point, plugin, "initialization_options"
        ),
        env=_env(result.env, point, plugin),
        search_dirs=_dirs(result.search_dirs, point, plugin),
        notes=_notes(result.notes, point, plugin),
    )


def check_adapter_launch(result: Any, start: AdapterStart, point: str = "start") -> AdapterPlan:
    """``result`` of a debugger start hook (``None`` = no change) as an :class:`AdapterPlan`."""
    plugin = start.plugin
    if result is None:
        result = start.launch()
    if not isinstance(result, AdapterLaunch):
        raise _wrong(point, plugin, f"{type(result).__name__}, not api.AdapterLaunch")
    arguments = _json(result.arguments, point, plugin, "arguments")
    if not isinstance(arguments, dict):
        raise _wrong(point, plugin, "arguments that are not an object")
    return AdapterPlan(
        command=_argv(result.command, point, plugin),
        arguments=arguments,
        env=_env(result.env, point, plugin),
        search_dirs=_dirs(result.search_dirs, point, plugin),
        notes=_notes(result.notes, point, plugin),
    )


def check_templates(result: Any, plugin: str, point: str = "templates") -> TemplatesPlan:
    """``result`` of a templates hook (``None`` = no change) as a :class:`TemplatesPlan`."""
    if result is None:
        return TemplatesPlan()
    if not isinstance(result, Templates):
        raise _wrong(point, plugin, f"{type(result).__name__}, not api.Templates")
    configs: tuple[dict[str, Any], ...] | None = None
    if result.configurations is not None:
        raw = _json(list(result.configurations), point, plugin, "configurations")
        if not all(
            isinstance(c, dict) and isinstance(c.get("name"), str) and c["name"] for c in raw
        ):
            raise _wrong(point, plugin, "configurations that are not objects with a name")
        configs = tuple(raw)
    for name, mapping in (("inputs", result.inputs), ("values", result.values)):
        if not isinstance(mapping, Mapping) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in mapping.items()
        ):
            raise _wrong(point, plugin, f"{name} that are not names to strings")
    return TemplatesPlan(configs, dict(result.inputs), dict(result.values))
