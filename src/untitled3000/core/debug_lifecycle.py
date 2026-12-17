"""The lifecycle of the window's debug session as one state machine (wx-free).

The debugger bridge (``ui/debug/``) used to keep three booleans for it (``_open``,
``_starting``, ``_restarting``). Only six of their eight combinations ever occur; the others
(for example "starting but not open") are not representable here. The debuggee's own state
(``running`` / ``stopped`` / ``exited``, reported by the adapter) is data, not lifecycle, and
stays a separate field of the bridge.

Phases::

    IDLE ──begin──► STARTING ──start_answered──► LIVE ──ended──► IDLE
                       │                          │
              restart_requested          restart_requested
                       ▼                          ▼
             RESTARTING_STARTING ──start_answered──► RESTARTING ──ended──► AWAITING_RESTART
                       └────────────ended────────────────────────────────────┘      │
    AWAITING_RESTART ──announced──► LIVE      AWAITING_RESTART ──begin──► STARTING

Every event is defined for every phase (an event that makes no sense there leaves the phase
alone): the adapter and the user are not under our control, and a late event must never
raise.
"""

from __future__ import annotations

import enum


class Phase(enum.Enum):
    IDLE = "idle"  # no session; the next one is started by the user
    STARTING = "starting"  # a start was requested and has not been answered yet
    LIVE = "live"  # the session is open (the debuggee's state is the bridge's ``sstate``)
    RESTARTING = "restarting"  # open; a restart was asked: the next session continues this one
    RESTARTING_STARTING = "restarting_starting"  # a restart asked while still starting
    AWAITING_RESTART = "awaiting_restart"  # the old session ended; the new one is not announced


_OPEN = frozenset({Phase.STARTING, Phase.LIVE, Phase.RESTARTING, Phase.RESTARTING_STARTING})
_STARTING = frozenset({Phase.STARTING, Phase.RESTARTING_STARTING})
_RESTARTING = frozenset({Phase.RESTARTING, Phase.RESTARTING_STARTING, Phase.AWAITING_RESTART})

# phase → phase, per event. A phase missing from an event's table stays as it is.
_BEGIN = dict.fromkeys(Phase, Phase.STARTING)
_ANNOUNCED = {Phase.IDLE: Phase.LIVE, Phase.AWAITING_RESTART: Phase.LIVE}
_START_ANSWERED = {
    Phase.STARTING: Phase.LIVE,
    Phase.RESTARTING_STARTING: Phase.RESTARTING,
}
_RESTART_REQUESTED = {
    Phase.IDLE: Phase.AWAITING_RESTART,
    Phase.STARTING: Phase.RESTARTING_STARTING,
    Phase.LIVE: Phase.RESTARTING,
}
_RESTART_FAILED = {
    Phase.RESTARTING: Phase.LIVE,
    Phase.RESTARTING_STARTING: Phase.STARTING,
    Phase.AWAITING_RESTART: Phase.IDLE,
}
_ENDED = {
    Phase.STARTING: Phase.IDLE,
    Phase.LIVE: Phase.IDLE,
    Phase.RESTARTING: Phase.AWAITING_RESTART,
    Phase.RESTARTING_STARTING: Phase.AWAITING_RESTART,
}


class SessionLifecycle:
    """The current :class:`Phase` and the events that move it (all transitions in one place)."""

    __slots__ = ("phase",)

    def __init__(self) -> None:
        self.phase = Phase.IDLE

    # -- questions -----------------------------------------------------------------------
    @property
    def open(self) -> bool:
        """A session was started (or announced) and has not ended yet."""
        return self.phase in _OPEN

    @property
    def starting(self) -> bool:
        """The start request has not been answered (the adapter / container is coming up)."""
        return self.phase in _STARTING

    @property
    def restarting(self) -> bool:
        """The next session continues this one (the project binding and panes are kept)."""
        return self.phase in _RESTARTING

    # -- events --------------------------------------------------------------------------
    def begin(self) -> Phase:
        """A session is being started by the UI (also the new one of a Docker restart)."""
        return self._move(_BEGIN)

    def announced(self) -> Phase:
        """The manager announced a session the UI did not start itself (a restart's new one)."""
        return self._move(_ANNOUNCED)

    def start_answered(self) -> Phase:
        """The start succeeded, failed, or the session reached running / stopped / terminated."""
        return self._move(_START_ANSWERED)

    def restart_requested(self) -> Phase:
        """``debug.restart`` (or a Docker restart) asked for a new session."""
        return self._move(_RESTART_REQUESTED)

    def restart_failed(self) -> Phase:
        """The restart request failed: nothing continues this session."""
        return self._move(_RESTART_FAILED)

    def relaunching(self) -> Phase:
        """A Docker restart starts its new session itself: the old one no longer waits for it.

        Same table as :meth:`restart_failed`; called before the start's setup so that an
        exception there leaves no restart pending (as the old flag did)."""
        return self._move(_RESTART_FAILED)

    def ended(self) -> Phase:
        """The session ended (the start's answer, if still pending, was given before).

        Every caller answers a pending start first (:meth:`start_answered`), which is why
        STARTING / RESTARTING_STARTING never reach this event with the start unanswered."""
        return self._move(_ENDED)

    def _move(self, table: dict[Phase, Phase]) -> Phase:
        self.phase = table.get(self.phase, self.phase)
        return self.phase


__all__ = ["Phase", "SessionLifecycle"]
