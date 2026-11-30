"""Running the save participants of one save (``ctx.on_will_save``, API 1.1.0).

:class:`SaveRun` calls the participants one after another on the GUI thread; each gets the
previous one's text. A participant that returns an awaitable is run on the editor's asyncio
loop (:class:`~untitled3000.core.async_bridge.AsyncRuntime`) and its result comes back
through the :class:`~untitled3000.core.async_bridge.Dispatcher`, so the GUI never waits for
it; a timer of the dispatcher enforces its timeout (``core/save_participants``). An
exception, a timeout or a wrong result skips that participant (``on_skip``); the run always
ends with ``on_done(text)``, unless it was :meth:`cancel`-led.

No wx here: the editor window (``MainFrame.save_view``) decides what to do with the text and
how long to wait; tests drive a run with a ``ManualDispatcher``.
"""

from __future__ import annotations

import inspect
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import AsyncRuntime, Cancellable, Dispatcher, run_async
from untitled3000.core.save_participants import ParticipantSpec, participant_timeout

if TYPE_CHECKING:
    import concurrent.futures

    from untitled3000 import api
    from untitled3000.ui.plugins.wx_api import PluginRuntime


@dataclass(eq=False)
class WillSaveEntry:
    """One registered participant."""

    runtime: PluginRuntime
    fn: Callable[[api.WillSave], Any]
    spec: ParticipantSpec
    timeout_s: float | None = None

    @property
    def plugin(self) -> str:
        return self.spec.plugin

    @property
    def alive(self) -> bool:
        return not self.runtime.stopped


@dataclass(frozen=True, slots=True)
class Skipped:
    """A participant that did not contribute: ``why`` is short and user-facing."""

    plugin: str
    why: str
    exc: BaseException | None = None


def _message(exc: BaseException) -> str:
    """The user-facing text of a participant's exception: its first argument if that is a
    string (``FormatError("black: cannot parse line 3", detail)``), else ``str(exc)``."""
    if exc.args and isinstance(exc.args[0], str) and exc.args[0]:
        return exc.args[0]
    return str(exc) or type(exc).__name__


class SaveRun:
    """The participants of one save, run in the given order from :meth:`start`."""

    def __init__(
        self,
        entries: Sequence[WillSaveEntry],
        make_save: Callable[[WillSaveEntry, str], api.WillSave],
        *,
        runtime: AsyncRuntime,
        dispatcher: Dispatcher,
        default_timeout_s: float,
        budget_s: float,
        on_done: Callable[[str], None],
        on_skip: Callable[[WillSaveEntry, Skipped], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.entries = list(entries)
        self.make_save = make_save
        self.runtime = runtime
        self.dispatcher = dispatcher
        self.default_timeout_s = default_timeout_s
        self.budget_s = budget_s
        self.on_done = on_done
        self.on_skip = on_skip
        self.clock = clock
        self.text = ""
        self.done = False
        self.skipped: list[Skipped] = []
        self._idx = 0
        self._gen = 0
        self._t0 = 0.0
        self._current: WillSaveEntry | None = None
        self._future: concurrent.futures.Future[Any] | None = None
        self._timer: Cancellable | None = None
        self._due = 0.0  # clock() when the running participant times out
        self._due_timeout = 0.0

    # -- control ---------------------------------------------------------------------------
    def start(self, text: str) -> None:
        """Run from ``text`` (returns at once if a participant works in the background)."""
        self.text = text
        self._t0 = self.clock()
        self._next()

    def cancel(self) -> None:
        """Stop without ``on_done`` (a newer save took over, the window is going)."""
        if self.done:
            return
        self.done = True
        self._drop_pending()

    def check_timeout(self) -> None:
        """Enforce the running participant's timeout now (a caller that waits for the run
        polls this, in case the dispatcher's timers don't fire while it waits)."""
        if not self.done and self._current is not None and self.clock() >= self._due:
            self._timed_out(self._gen, self._due_timeout)

    def finish_now(self, why: str) -> None:
        """Out of time from the outside (closing): skip the running participant and the
        rest, then ``on_done`` with the text so far."""
        if self.done:
            return
        if self._current is not None:
            current = self._current
            self._drop_pending()
            self._skip(current, why)
        rest, self._idx = self.entries[self._idx :], len(self.entries)
        for entry in rest:
            if entry.alive:
                self._skip(entry, "no time left in the save budget")
        self._finish()

    # -- steps ---------------------------------------------------------------------------
    def _next(self) -> None:
        while not self.done and self._idx < len(self.entries):
            entry = self.entries[self._idx]
            self._idx += 1
            if not entry.alive:
                continue
            elapsed = self.clock() - self._t0
            timeout = participant_timeout(
                entry.timeout_s, self.default_timeout_s, self.budget_s, elapsed
            )
            if timeout <= 0:
                self._skip(entry, "no time left in the save budget")
                continue
            try:
                result = entry.fn(self.make_save(entry, self.text))
            except Exception as e:
                self._skip(entry, _message(e), e)
                continue
            if inspect.isawaitable(result):
                self._await(entry, result, timeout)
                return
            self._accept(entry, result)
        self._finish()

    def _await(self, entry: WillSaveEntry, awaitable: Awaitable[Any], timeout: float) -> None:
        self._gen += 1
        gen = self._gen
        self._current = entry
        coro = awaitable if inspect.iscoroutine(awaitable) else _wrap(awaitable)
        try:
            self._future = run_async(
                self.runtime,
                self.dispatcher,
                coro,
                on_done=lambda r: self._arrived(gen, entry, r),
                on_error=lambda e: self._failed(gen, entry, e),
            )
        except RuntimeError as e:  # the loop is gone (shutting down)
            self._current = None
            self._skip(entry, "the editor's background loop is not running", e)
            self._next()
            return
        self._due, self._due_timeout = self.clock() + timeout, timeout
        self._timer = self.dispatcher.call_later(timeout, lambda: self._timed_out(gen, timeout))

    def _arrived(self, gen: int, entry: WillSaveEntry, result: Any) -> None:
        if gen != self._gen or self.done:
            return
        self._settle()
        if entry.alive:
            self._accept(entry, result)
        self._next()

    def _failed(self, gen: int, entry: WillSaveEntry, exc: BaseException) -> None:
        if gen != self._gen or self.done:
            return
        self._settle()
        self._skip(entry, _message(exc), exc)
        self._next()

    def _timed_out(self, gen: int, timeout: float) -> None:
        if gen != self._gen or self.done or self._current is None:
            return
        entry = self._current
        self._drop_pending()
        self._skip(entry, f"timed out after {timeout:.1f} s")
        self._next()

    def _accept(self, entry: WillSaveEntry, result: Any) -> None:
        if result is None:
            return
        if isinstance(result, str):
            self.text = result
        else:
            self._skip(entry, f"returned {type(result).__name__}, not the text or None")

    def _skip(self, entry: WillSaveEntry, why: str, exc: BaseException | None = None) -> None:
        s = Skipped(entry.plugin, why, exc)
        self.skipped.append(s)
        if self.on_skip is not None:
            self.on_skip(entry, s)

    def _settle(self) -> None:
        """The running participant answered: stop its timer."""
        if self._timer is not None:
            self._timer.cancel()
        self._timer = None
        self._future = None
        self._current = None

    def _drop_pending(self) -> None:
        self._gen += 1  # late answers of the running participant are ignored
        if self._future is not None:
            self._future.cancel()  # a coroutine is cancelled on the loop
        self._settle()

    def _finish(self) -> None:
        if self.done:
            return
        self.done = True
        self.on_done(self.text)


async def _wrap(awaitable: Awaitable[Any]) -> Any:
    return await awaitable
