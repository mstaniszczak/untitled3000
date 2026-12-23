"""Running the plugins' outline providers (``ctx.outline_provider``, API 1.9.0).

A provider is a plain function called in a **worker thread** of its own (a daemon thread:
a provider that never returns must not keep the editor from closing). :meth:`OutlineRunner.ask`
returns a future that always resolves — with the converted symbols, or ``[]`` after
trouble (an exception, a wrong result, a timeout, a provider that timed out earlier and is
still busy), noted in the Plugins log once per kind of trouble — so the caller simply
moves on to its next source.

Calls are coalesced per (provider, document): at most one call runs and one waits. While a
call runs, newer requests (the user keeps typing) join one waiting call that gets the
newest text; when the running call returns, the waiting one starts and answers all of
those requests. So a slow provider never answers ``[]`` just because it is busy, and
several requests never mean several threads. The timeout (a timer of the dispatcher)
starts when a call starts. The thread of a call that timed out cannot be killed: until it
returns, the provider is skipped for that document (a waiting call is answered as skipped
at once, and the next source is asked): no pile-up of threads. Everything but the
provider's own function runs on the GUI thread. No wx here.
"""

from __future__ import annotations

import concurrent.futures
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from untitled3000.core.plugin_outline import outline_symbols
from untitled3000.core.symbols import Symbol

if TYPE_CHECKING:
    from untitled3000.core.async_bridge import Cancellable, Dispatcher
    from untitled3000.ui.plugins.provider_hub import PluginProviders
    from untitled3000.ui.plugins.providers import ProviderEntry

type _Future = concurrent.futures.Future[list[Symbol]]


@dataclass(eq=False)
class _Call:
    text: str
    syntax: str
    path: Any
    futures: list[_Future] = field(default_factory=list)


@dataclass(eq=False)
class _Slot:
    """The state of one (provider, document)."""

    doc: object  # kept: the key is its id()
    running: _Call | None = None
    queued: _Call | None = None
    timer: Cancellable | None = None
    timed_out: bool = False  # its thread still runs, nobody waits for it


class OutlineRunner:
    def __init__(self, hub: PluginProviders) -> None:
        self.hub = hub
        self._slots: dict[tuple[int, int], _Slot] = {}  # (provider seq, id(doc)); GUI thread

    @property
    def dispatcher(self) -> Dispatcher:
        return self.hub.host.app.dispatcher

    def busy(self, entry: ProviderEntry, doc: object) -> bool:
        """Is a call of ``entry`` for ``doc`` running (or timed out and not yet back)?"""
        return (entry.seq, id(doc)) in self._slots

    def ask(self, entry: ProviderEntry, doc: object, text: str, syntax: str, path: Any) -> _Future:
        """Ask ``entry`` for the outline of ``doc`` (GUI thread); see the module doc."""
        fut: _Future = concurrent.futures.Future()
        if not entry.alive:  # its plugin stopped: nothing to call any more
            fut.set_result([])
            return fut
        key = (entry.seq, id(doc))
        slot = self._slots.get(key)
        if slot is None:
            slot = self._slots[key] = _Slot(doc)
            self._start(entry, key, slot, _Call(text, syntax, path, [fut]))
        elif slot.timed_out:
            self.hub._skipped(entry, "its previous call for this file is still running", None)
            fut.set_result([])
        elif slot.queued is None:
            slot.queued = _Call(text, syntax, path, [fut])
        else:  # newer text for the waiting call; the older requests are answered by it too
            slot.queued.text, slot.queued.syntax, slot.queued.path = text, syntax, path
            slot.queued.futures.append(fut)
        return fut

    # -- one call ----------------------------------------------------------------------
    def _start(self, entry: ProviderEntry, key: tuple[int, int], slot: _Slot, call: _Call) -> None:
        from untitled3000 import api

        slot.running = call
        source = api.OutlineSource(call.text, call.syntax, call.path)

        def work() -> None:
            symbols: list[Symbol] = []
            trouble: tuple[str, BaseException | None] | None = None
            cut = ""
            try:
                result = entry.fn(source)
                try:
                    symbols, cut = self._check(call.text, result)
                except TypeError as e:  # a wrong result: a warning, no traceback
                    trouble = (_message(e), None)
            except (Exception, SystemExit) as e:  # sys.exit() in a plugin
                trouble = (_message(e), e)
            finally:
                self.dispatcher.post(lambda: self._returned(entry, key, slot, call, symbols))
            if trouble is not None:
                why, exc = trouble
                self.dispatcher.post(lambda: self.hub._skipped(entry, why, exc))
            elif cut:
                self.dispatcher.post(lambda: self.hub.note(entry, "capped", f"outline cut: {cut}"))

        slot.timer = self.dispatcher.call_later(
            entry.timeout_s, lambda: self._timed_out(entry, slot, call)
        )
        threading.Thread(target=work, name=f"outline-{entry.plugin}", daemon=True).start()

    def _returned(
        self,
        entry: ProviderEntry,
        key: tuple[int, int],
        slot: _Slot,
        call: _Call,
        symbols: list[Symbol],
    ) -> None:
        """The provider's function returned (GUI thread)."""
        if slot.timer is not None:
            slot.timer.cancel()
            slot.timer = None
        if slot.timed_out:  # nobody waits for it: the thread is free again
            self._slots.pop(key, None)
            return
        _settle(call, symbols)
        nxt, slot.queued, slot.running = slot.queued, None, None
        if nxt is not None and entry.alive:
            self._start(entry, key, slot, nxt)
            return
        if nxt is not None:
            _settle(nxt, [])
        self._slots.pop(key, None)

    def _timed_out(self, entry: ProviderEntry, slot: _Slot, call: _Call) -> None:
        if slot.running is not call or all(f.done() for f in call.futures):
            return
        slot.timer = None
        slot.timed_out = True
        self.hub._skipped(entry, f"timed out after {entry.timeout_s:.1f} s", None)
        _settle(call, [])
        queued, slot.queued = slot.queued, None
        if queued is not None:  # no thread to give it: skipped, the next source is asked
            _settle(queued, [])

    @staticmethod
    def _check(text: str, result: Any) -> tuple[list[Symbol], str]:
        """The provider's answer as ``(symbols, why some items were dropped or "")``;
        ``TypeError`` when it is not a list of ``api.OutlineItem``."""
        from untitled3000 import api

        if result is None:
            return [], ""
        if isinstance(result, str | bytes) or not isinstance(result, Sequence):
            raise TypeError(
                f"returned {type(result).__name__}, not a list of api.OutlineItem or None"
            )
        for item in result:
            if not isinstance(item, api.OutlineItem):
                raise TypeError(f"returned a {type(item).__name__} in the list, not an OutlineItem")
        got = outline_symbols(text, result)
        return got.symbols, got.capped


def _settle(call: _Call, symbols: list[Symbol]) -> None:
    for f in call.futures:
        if not f.done():
            f.set_result(symbols)


def _message(exc: BaseException) -> str:
    if exc.args and isinstance(exc.args[0], str) and exc.args[0]:
        return exc.args[0]
    return str(exc) or type(exc).__name__
