"""One background job at a time for one question (no wx; GUI thread only).

The Agent changes list, the turn counter and the by-risk triage are each *single-flight*: a
job that is running is never started a second time. A request for the same question while
it runs is remembered and runs once after it (``again``); a request for another question
(another project, checkpoint or turn) cancels the running job and starts at once. The job's
callbacks carry the ``token`` that :meth:`SingleFlight.ask` handed to ``launch``: a result of
a job that is not the current one is dropped (:meth:`SingleFlight.live`).
"""

from __future__ import annotations

from collections.abc import Callable, Hashable
from typing import Any, Protocol


class Cancellable(Protocol):
    """What ``core.async_bridge.run_async`` returns: ``cancel()`` stops the coroutine and
    silences its callbacks."""

    def cancel(self) -> Any: ...


class SingleFlight:
    def __init__(self) -> None:
        self.key: Hashable | None = None
        self.token = 0
        self.running = False
        #: a request for the running job's own question came meanwhile
        self.again = False
        self._handle: Cancellable | None = None

    def ask(self, key: Hashable, launch: Callable[[int], Cancellable]) -> bool:
        """Ask the question ``key``. True: ``launch(token)`` ran now (nothing was running,
        or another question was: that job is cancelled). False: the same question runs
        already; it runs again once when it has ended."""
        if self.running:
            if key == self.key:
                self.again = True
                return False
            self.cancel()
        self.token += 1
        token = self.token
        self.key, self.running, self.again = key, True, False
        try:
            handle = launch(token)
        except BaseException:
            self.running = False  # it never started: the next request must not wait for it
            raise
        if self.token == token and self.running:
            self._handle = handle
        return True

    def live(self, token: int) -> bool:
        """``token`` is the running job's (it was not cancelled or replaced)."""
        return self.running and token == self.token

    def finish(self, token: int) -> tuple[bool, bool]:
        """The job ``token`` ended (answer or error). Returns ``(live, again)``: ``live``
        False = it was cancelled / replaced, drop its result; ``again``: the same question
        was asked meanwhile, ask it once more."""
        if not self.live(token):
            return False, False
        again = self.again
        self.running, self.again, self._handle = False, False, None
        return True, again

    def cancel(self) -> None:
        """Stop the running job (its coroutine is cancelled, its callbacks never run)."""
        handle, self._handle = self._handle, None
        self.token += 1  # whatever it posted already is dropped by ``live``
        self.running = self.again = False
        if handle is not None:
            handle.cancel()
