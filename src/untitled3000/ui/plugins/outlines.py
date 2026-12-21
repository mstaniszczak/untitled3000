"""Running the plugins' outline providers (``ctx.outline_provider``, API 1.9.0).

A provider is a plain function called in a **worker thread** of its own (a daemon thread:
a provider that never returns must not keep the editor from closing). :meth:`OutlineRunner.ask`
returns a future that always resolves — with the converted symbols, or ``[]`` after
trouble (an exception, a wrong result, a timeout, a provider still busy with an earlier
call), noted in the Plugins log once per kind of trouble — so the caller simply moves on to
its next source. The timeout is a timer of the dispatcher (GUI thread); the thread cannot
be killed, so a provider that timed out is not asked again for the same document while its
old call still runs: no pile-up of threads. No wx here.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import threading
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from untitled3000.core.plugin_outline import outline_symbols
from untitled3000.core.symbols import Symbol

if TYPE_CHECKING:
    from untitled3000.core.async_bridge import Dispatcher
    from untitled3000.ui.plugins.provider_hub import PluginProviders
    from untitled3000.ui.plugins.providers import ProviderEntry


class OutlineRunner:
    def __init__(self, hub: PluginProviders) -> None:
        self.hub = hub
        self._lock = threading.Lock()
        self._running: set[tuple[int, int]] = set()  # (provider seq, id of the document)

    @property
    def dispatcher(self) -> Dispatcher:
        return self.hub.host.app.dispatcher

    def busy(self, entry: ProviderEntry, doc: object) -> bool:
        with self._lock:
            return (entry.seq, id(doc)) in self._running

    def ask(
        self, entry: ProviderEntry, doc: object, text: str, syntax: str, path: Any
    ) -> concurrent.futures.Future[list[Symbol]]:
        """Ask ``entry`` for the outline of ``doc`` (GUI thread). The future resolves in
        a worker thread or, after a timeout, on the GUI thread."""
        from untitled3000 import api

        fut: concurrent.futures.Future[list[Symbol]] = concurrent.futures.Future()
        key = (entry.seq, id(doc))
        with self._lock:
            if key in self._running:
                busy = True
            else:
                busy = False
                self._running.add(key)
        if busy:
            self.hub._skipped(entry, "its previous call for this file is still running", None)
            fut.set_result([])
            return fut
        source = api.OutlineSource(text, syntax, path)

        def settle(symbols: list[Symbol]) -> None:
            with contextlib.suppress(concurrent.futures.InvalidStateError):
                fut.set_result(symbols)  # (it is settled already after a timeout)

        def work() -> None:
            symbols: list[Symbol] = []
            try:
                result = entry.fn(source)
                try:
                    symbols, cut = self._check(text, result)
                except TypeError as e:  # a wrong result: a warning, no traceback
                    why = _message(e)
                    self.dispatcher.post(lambda: self.hub._skipped(entry, why, None))
                else:
                    if cut:  # the Plugins log is written on the GUI thread
                        note = f"outline cut: {cut}"
                        self.dispatcher.post(lambda: self.hub.note(entry, "capped", note))
            except (Exception, SystemExit) as e:  # sys.exit() in a plugin
                why, exc = _message(e), e  # ``e`` is gone when the callback runs
                self.dispatcher.post(lambda: self.hub._skipped(entry, why, exc))
            finally:
                with self._lock:
                    self._running.discard(key)
                settle(symbols)

        timer = self.dispatcher.call_later(entry.timeout_s, lambda: self._timed_out(entry, settle))
        fut.add_done_callback(lambda _f: self.dispatcher.post(timer.cancel))
        thread = threading.Thread(target=work, name=f"outline-{entry.plugin}", daemon=True)
        thread.start()
        return fut

    def _timed_out(self, entry: ProviderEntry, settle: Any) -> None:
        self.hub._skipped(entry, f"timed out after {entry.timeout_s:.1f} s", None)
        settle([])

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


def _message(exc: BaseException) -> str:
    if exc.args and isinstance(exc.args[0], str) and exc.args[0]:
        return exc.args[0]
    return str(exc) or type(exc).__name__
