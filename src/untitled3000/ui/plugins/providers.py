"""Hover and definition providers of plugins (``ctx.hover_provider`` /
``ctx.definition_provider``, API 1.2.0) and completion providers
(``ctx.completion_provider``, API 1.3.0): the registry and one run of the providers.

* :class:`ProviderRegistry` (``host.provider_hub.registry``) — the registered providers;
  which apply to a file (``core/providers.py``: syntaxes / globs), in plugin-name order.
  Cheap when there are none.
* :class:`ProviderRun` — asks the given providers for one position: each is called on the
  GUI thread (a call slower than ``SLOW_SYNC_MS`` is reported through ``on_slow``); an
  awaitable result runs on the editor's asyncio loop and comes back through the
  :class:`~untitled3000.core.async_bridge.Dispatcher`, with a timer of the dispatcher for
  its timeout. An exception, a timeout or a wrong result skips that provider (``on_skip``).
  ``on_done(answers)`` runs once, when every provider answered or was skipped, unless the
  run was :meth:`~ProviderRun.cancel`-led — the providers run side by side, the GUI never
  waits. ``on_answer(answer)`` (optional) gets each answer as it arrives (completion: the
  list takes a fast provider's items without waiting for a slow one).

No wx here: ``ui/lsp/features.py`` merges the answers with the language server's and shows
them; tests drive a run with a ``ManualDispatcher``.
"""

from __future__ import annotations

import inspect
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from untitled3000.core.async_bridge import AsyncRuntime, Cancellable, Dispatcher, run_async
from untitled3000.core.disposable import Disposable
from untitled3000.core.plugin_completion import MAX_COMPLETION_ITEMS, check_trigger_characters
from untitled3000.core.providers import (
    SLOW_SYNC_MS,
    Selector,
    check_timeout,
    make_selector,
    selector_matches,
)

if TYPE_CHECKING:
    import concurrent.futures

    from untitled3000.ui.plugins.wx_runtime import PluginRuntime

type Kind = Literal["hover", "definition", "completion", "outline"]
KINDS: tuple[Kind, ...] = ("hover", "definition", "completion", "outline")
# an outline provider (API 1.9.0) is registered here but never run by a ProviderRun: it runs
# in a worker thread (``ui/plugins/outlines.py``)


@dataclass(eq=False)
class ProviderEntry:
    """One registered provider."""

    runtime: PluginRuntime
    kind: Kind
    fn: Callable[..., Any]
    selector: Selector
    timeout_s: float
    seq: int
    label: str = ""  # the plugin's title (hover headers, completion's source)
    trigger_characters: tuple[str, ...] = ()  # completion: typed characters that ask it
    logged: set[str] = field(default_factory=set)  # completion: skip reasons logged once
    fallback: bool = False  # definition (API 1.9.0): asked only when nobody else found a target
    prefer: bool = False  # outline (API 1.9.0): asked before the language server

    @property
    def plugin(self) -> str:
        return self.runtime.name

    @property
    def alive(self) -> bool:
        return not self.runtime.stopped


class ProviderRegistry:
    def __init__(self, on_change: Callable[[Kind], None] | None = None) -> None:
        self.entries: list[ProviderEntry] = []
        self.on_change = on_change
        # syntaxes of the outline providers that came or went since the host last looked
        self.outline_changed: set[str] = set()
        self._seq = 0

    def add(
        self,
        rt: PluginRuntime,
        kind: Kind,
        fn: Any,
        *,
        syntaxes: Any = None,
        globs: Any = None,
        timeout: Any,
        label: str = "",
        trigger_characters: Any = (),
        fallback: Any = False,
        prefer: Any = False,
    ) -> Disposable:
        """Validate and register a provider (``TypeError`` / ``ValueError`` for bad
        arguments); disposing of the result removes it."""
        if kind not in KINDS:
            raise ValueError(f"unknown provider kind {kind!r}")
        if not callable(fn):
            raise TypeError(f"a {kind} provider must be a function")
        selector = make_selector(syntaxes, globs)
        triggers = check_trigger_characters(trigger_characters)
        if not isinstance(fallback, bool):
            raise TypeError(f"fallback must be a bool, not {type(fallback).__name__}")
        if fallback and kind != "definition":
            raise ValueError("only a definition provider can be a fallback")
        if not isinstance(prefer, bool):
            raise TypeError(f"prefer must be a bool, not {type(prefer).__name__}")
        if kind == "outline" and not selector.syntaxes:
            raise ValueError("an outline provider needs syntaxes")
        self._seq += 1
        entry = ProviderEntry(
            rt,
            kind,
            fn,
            selector,
            check_timeout(timeout),
            self._seq,
            label,
            triggers,
            fallback=fallback,
            prefer=prefer,
        )
        self.entries.append(entry)
        self._changed(kind, entry)

        def remove() -> None:
            if entry in self.entries:
                self.entries.remove(entry)
                self._changed(kind, entry)

        return Disposable(remove)

    def _changed(self, kind: Kind, entry: ProviderEntry | None = None) -> None:
        if kind == "outline" and entry is not None:
            self.outline_changed.update(entry.selector.syntaxes or ())
        if self.on_change is not None:
            self.on_change(kind)

    def has(self, kind: Kind) -> bool:
        return any(e.kind == kind and e.alive for e in self.entries)

    def matching(
        self,
        kind: Kind,
        *,
        syntax: str,
        path: Path | None,
        root: Path | None,
        case_sensitive: bool,
    ) -> list[ProviderEntry]:
        """The live providers of ``kind`` for a file, by plugin name then registration."""
        if not self.entries:
            return []
        p = str(path) if path is not None else None
        r = str(root) if root is not None else None
        chosen = [
            e
            for e in self.entries
            if e.kind == kind
            and e.alive
            and selector_matches(
                e.selector, syntax=syntax, path=p, root=r, case_sensitive=case_sensitive
            )
        ]
        return sorted(chosen, key=lambda e: (e.plugin, e.seq))


# -- answers -------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Answer:
    """A provider's checked result: an ``api.Hover`` (hover), a tuple of
    ``api.Location`` (definition) or of ``api.CompletionItem`` (completion; never
    empty)."""

    entry: ProviderEntry
    value: Any


def check_hover(value: Any) -> Any:
    """An ``api.Hover`` or None; ``TypeError`` (the reason, user-facing) otherwise."""
    from untitled3000 import api

    if value is None:
        return None
    if not isinstance(value, api.Hover):
        raise TypeError(f"returned {type(value).__name__}, not an api.Hover or None")
    if not isinstance(value.markdown, str):
        raise TypeError(f"Hover.markdown is {type(value.markdown).__name__}, not a str")
    if value.region is not None and not isinstance(value.region, api.Region):
        raise TypeError(f"Hover.region is {type(value.region).__name__}, not an api.Region")
    return value


def _location(item: Any) -> Any:
    from untitled3000 import api

    if not isinstance(item, api.Location):
        raise TypeError(f"returned a {type(item).__name__} in the list, not an api.Location")
    path = item.path
    if isinstance(path, str):
        path = Path(path)
    if not isinstance(path, Path):
        raise TypeError(f"Location.path is {type(item.path).__name__}, not a Path")
    for what, v in (("line", item.line), ("column", item.column)):
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise TypeError(f"Location.{what} must be an int >= 0, not {v!r}")
    if item.title is not None and not isinstance(item.title, str):
        raise TypeError(f"Location.title is {type(item.title).__name__}, not a str")
    return item if path is item.path else api.Location(path, item.line, item.column, item.title)


def check_definitions(value: Any) -> tuple[Any, ...] | None:
    """A tuple of ``api.Location`` (None when empty); one ``Location`` alone is accepted.
    ``TypeError`` (the reason) for anything else."""
    from untitled3000 import api

    if value is None:
        return None
    if isinstance(value, api.Location):
        value = [value]
    if isinstance(value, str | bytes) or not isinstance(value, Sequence):
        raise TypeError(f"returned {type(value).__name__}, not a list of api.Location or None")
    out = tuple(_location(item) for item in value)
    return out or None


def _completion_item(item: Any) -> Any:
    from untitled3000 import api

    if not isinstance(item, api.CompletionItem):
        raise TypeError(f"returned a {type(item).__name__} in the list, not an api.CompletionItem")
    if not isinstance(item.label, str) or not item.label:
        raise TypeError(f"CompletionItem.label must be a non-empty str, not {item.label!r}")
    if item.kind not in api.COMPLETION_KINDS:
        raise TypeError(f"CompletionItem.kind {item.kind!r} is not one of api.COMPLETION_KINDS")
    for what in ("detail", "documentation", "insert_text", "sort_text", "filter_text"):
        v = getattr(item, what)
        if v is not None and not isinstance(v, str):
            raise TypeError(f"CompletionItem.{what} is {type(v).__name__}, not a str")
    r = item.replace
    if r is not None and not (
        isinstance(r, api.Region)
        and all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in (r.a, r.b))
    ):
        raise TypeError(f"CompletionItem.replace must be an api.Region or None, not {r!r}")
    return item


def check_completions(value: Any) -> tuple[Any, ...] | None:
    """A tuple of ``api.CompletionItem`` (None when empty; at most
    ``MAX_COMPLETION_ITEMS``, the rest dropped). ``TypeError`` (the reason) for anything
    else — one bad item skips the whole answer."""
    if value is None:
        return None
    if isinstance(value, str | bytes) or not isinstance(value, Sequence):
        raise TypeError(
            f"returned {type(value).__name__}, not a list of api.CompletionItem or None"
        )
    out = tuple(_completion_item(item) for item in value[:MAX_COMPLETION_ITEMS])
    return out or None


CHECKS: dict[str, Callable[[Any], Any]] = {
    "hover": check_hover,
    "definition": check_definitions,
    "completion": check_completions,
}


def _message(exc: BaseException) -> str:
    if exc.args and isinstance(exc.args[0], str) and exc.args[0]:
        return exc.args[0]
    return str(exc) or type(exc).__name__


# -- one run -------------------------------------------------------------------------------------
class ProviderRun:
    """The providers ``entries`` asked once (see the module doc); ``call(entry)`` calls the
    provider with its arguments (the editor builds the plugin's view)."""

    def __init__(
        self,
        entries: Sequence[ProviderEntry],
        call: Callable[[ProviderEntry], Any],
        *,
        runtime: AsyncRuntime,
        dispatcher: Dispatcher,
        on_done: Callable[[list[Answer]], None],
        on_skip: Callable[[ProviderEntry, str, BaseException | None], None] | None = None,
        on_slow: Callable[[ProviderEntry, float], None] | None = None,
        on_answer: Callable[[Answer], None] | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self.entries = list(entries)
        self.call = call
        self.runtime = runtime
        self.dispatcher = dispatcher
        self.on_done = on_done
        self.on_skip = on_skip
        self.on_slow = on_slow
        self.on_answer = on_answer
        self.clock = clock
        self.done = False
        self.started = False
        self._calling = False  # inside start(): answers must not finish the run yet
        self._answers: dict[int, Answer] = {}  # index in entries → answer
        self._pending: dict[int, tuple[concurrent.futures.Future[Any], Cancellable]] = {}

    def start(self) -> None:
        """Call every provider; ``on_done`` may run before this returns (no awaitables)."""
        if self.started or self.done:
            return
        self.started = True
        self._calling = True
        try:
            for i, entry in enumerate(self.entries):
                if self.done:
                    return
                if entry.alive:
                    self._call(i, entry)
        finally:
            self._calling = False
        self._maybe_finish()

    def _call(self, i: int, entry: ProviderEntry) -> None:
        t0 = self.clock()
        try:
            result = self.call(entry)
        except (Exception, SystemExit) as e:  # sys.exit() in a plugin
            self._skip(entry, _message(e), e)
            return
        elapsed_ms = (self.clock() - t0) * 1000
        if elapsed_ms > SLOW_SYNC_MS and self.on_slow is not None:
            self.on_slow(entry, elapsed_ms)
        if inspect.isawaitable(result):
            self._await(i, entry, result)
        else:
            self._accept(i, entry, result)

    def cancel(self) -> None:
        """Stop without ``on_done``: pending coroutines are cancelled, late answers dropped."""
        if self.done:
            return
        self.done = True
        pending, self._pending = self._pending, {}
        for fut, timer in pending.values():
            timer.cancel()
            fut.cancel()

    # -- steps ---------------------------------------------------------------------------
    def _await(self, i: int, entry: ProviderEntry, awaitable: Awaitable[Any]) -> None:
        coro = awaitable if inspect.iscoroutine(awaitable) else _wrap(awaitable)
        try:
            fut = run_async(
                self.runtime,
                self.dispatcher,
                coro,
                on_done=lambda r: self._arrived(i, entry, r),
                on_error=lambda e: self._failed(i, entry, e),
            )
        except RuntimeError as e:  # the loop is gone (shutting down)
            if inspect.iscoroutine(coro):
                coro.close()
            self._skip(entry, "the editor's background loop is not running", e)
            return
        timeout = entry.timeout_s
        timer = self.dispatcher.call_later(timeout, lambda: self._timed_out(i, entry, timeout))
        self._pending[i] = (fut, timer)

    def _settle(self, i: int) -> bool:
        """The provider at ``i`` finished: stop its timer; False if it was settled already
        (timed out, cancelled)."""
        got = self._pending.pop(i, None)
        if got is None or self.done:
            return False
        got[1].cancel()
        return True

    def _arrived(self, i: int, entry: ProviderEntry, result: Any) -> None:
        if not self._settle(i):
            return
        if entry.alive:
            self._accept(i, entry, result)
        self._maybe_finish()

    def _failed(self, i: int, entry: ProviderEntry, exc: BaseException) -> None:
        if not self._settle(i):
            return
        self._skip(entry, _message(exc), exc)
        self._maybe_finish()

    def _timed_out(self, i: int, entry: ProviderEntry, timeout: float) -> None:
        got = self._pending.pop(i, None)
        if got is None or self.done:
            return
        got[0].cancel()  # a coroutine is cancelled on the loop
        self._skip(entry, f"timed out after {timeout:.1f} s")
        self._maybe_finish()

    def _accept(self, i: int, entry: ProviderEntry, result: Any) -> None:
        try:
            value = CHECKS[entry.kind](result)
        except TypeError as e:
            self._skip(entry, _message(e))
            return
        if value is not None:
            answer = self._answers[i] = Answer(entry, value)
            if self.on_answer is not None:
                self.on_answer(answer)

    def _skip(self, entry: ProviderEntry, why: str, exc: BaseException | None = None) -> None:
        if self.on_skip is not None:
            self.on_skip(entry, why, exc)

    def _maybe_finish(self) -> None:
        if self.done or self._pending or self._calling or not self.started:
            return
        self.done = True
        self.on_done([self._answers[i] for i in sorted(self._answers)])


async def _wrap(awaitable: Awaitable[Any]) -> Any:
    return await awaitable
