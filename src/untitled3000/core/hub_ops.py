"""What the git and the code review hubs share: a single-flight reload with a "once more"
flag, and the skeleton of a user-started operation (finish once, then the caller's
callbacks). No GUI imports; the hubs (``ui/git/hub.py``, ``ui/forge/hub.py``) bring their own
state and notifications."""

from __future__ import annotations

import concurrent.futures
from collections.abc import Callable, Coroutine
from typing import Any

from untitled3000.core.async_bridge import AsyncRuntime, Dispatcher, run_async


class ReloadGate:
    """One reload at a time per state: a request made while one runs is remembered
    (``again``) and answered by one more run after it finished."""

    __slots__ = ("again", "running")

    def __init__(self) -> None:
        self.running = False
        self.again = False

    def request(self) -> bool:
        """Ask for a run: True when it may start now; False when one is running (then one
        more follows ``finish``)."""
        if self.running:
            self.again = True
            return False
        return True

    def start(self) -> None:
        self.running = True

    def end(self) -> None:
        """The run ended (its result is not handled yet)."""
        self.running = False

    def take_again(self) -> bool:
        """True when a request came in meanwhile (run once more); clears it."""
        again, self.again = self.again, False
        return again

    def finish(self) -> bool:
        """``end`` and ``take_again`` in one."""
        self.end()
        return self.take_again()


def run_operation[T](
    runtime: AsyncRuntime,
    dispatcher: Dispatcher,
    coro: Coroutine[Any, Any, T],
    *,
    finish: Callable[[], None],
    on_done: Callable[[T], None] | None,
    on_error: Callable[[BaseException], None],
) -> tuple[concurrent.futures.Future[T], Callable[[], None]]:
    """Run ``coro``; when it ends call ``finish`` (once — also for whoever else ends the
    operation, e.g. a cancel) and then ``on_done(result)`` or ``on_error(exc)`` on the GUI
    thread. Returns the future and the once-only ``finish``."""
    finished = False

    def finish_once() -> None:
        nonlocal finished
        if finished:
            return
        finished = True
        finish()

    def done(result: T) -> None:
        finish_once()
        if on_done is not None:
            on_done(result)

    def failed(exc: BaseException) -> None:
        finish_once()
        on_error(exc)

    fut = run_async(runtime, dispatcher, coro, on_done=done, on_error=failed)
    return fut, finish_once
