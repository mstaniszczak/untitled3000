from __future__ import annotations

import itertools

import pytest

from untitled3000.core.debug_lifecycle import Phase, SessionLifecycle


def at(phase: Phase) -> SessionLifecycle:
    life = SessionLifecycle()
    life.phase = phase
    return life


EVENTS = (
    "begin",
    "announced",
    "start_answered",
    "restart_requested",
    "restart_failed",
    "relaunching",
    "ended",
)


def test_starts_idle() -> None:
    life = SessionLifecycle()
    assert life.phase is Phase.IDLE
    assert not life.open and not life.starting and not life.restarting


def test_flags_of_every_phase() -> None:
    # (open, starting, restarting): only these six combinations exist
    expected = {
        Phase.IDLE: (False, False, False),
        Phase.STARTING: (True, True, False),
        Phase.LIVE: (True, False, False),
        Phase.RESTARTING: (True, False, True),
        Phase.RESTARTING_STARTING: (True, True, True),
        Phase.AWAITING_RESTART: (False, False, True),
    }
    assert set(expected) == set(Phase)
    for phase, flags in expected.items():
        life = at(phase)
        assert (life.open, life.starting, life.restarting) == flags


def test_plain_session() -> None:
    life = SessionLifecycle()
    assert life.begin() is Phase.STARTING
    assert life.start_answered() is Phase.LIVE
    assert life.ended() is Phase.IDLE


def test_adapter_dies_while_starting() -> None:
    life = at(Phase.STARTING)
    life.start_answered()  # the terminated event clears "starting" first ...
    assert life.ended() is Phase.IDLE  # ... then the session ends
    assert not life.open and not life.restarting
    life = at(Phase.STARTING)
    assert life.ended() is Phase.IDLE  # even when nobody answered the start


def test_restart_of_a_live_session() -> None:
    life = at(Phase.LIVE)
    assert life.restart_requested() is Phase.RESTARTING
    assert life.restarting and life.open  # the old session still counts
    assert life.ended() is Phase.AWAITING_RESTART  # the old one ends, the binding is kept
    assert life.restarting and not life.open
    assert life.announced() is Phase.LIVE  # the manager announces the new session
    assert not life.restarting


def test_restart_while_starting() -> None:
    life = at(Phase.STARTING)
    assert life.restart_requested() is Phase.RESTARTING_STARTING
    assert life.starting and life.restarting
    assert life.start_answered() is Phase.RESTARTING
    assert life.ended() is Phase.AWAITING_RESTART


def test_restart_while_starting_ends_before_the_answer() -> None:
    life = at(Phase.RESTARTING_STARTING)
    assert life.ended() is Phase.AWAITING_RESTART
    assert not life.starting


def test_restart_request_fails() -> None:
    assert at(Phase.RESTARTING).restart_failed() is Phase.LIVE
    assert at(Phase.RESTARTING_STARTING).restart_failed() is Phase.STARTING
    # the old session ended meanwhile: nothing continues it, let go
    assert at(Phase.AWAITING_RESTART).restart_failed() is Phase.IDLE


def test_stop_while_restarting() -> None:
    # the user stops while the restart is pending: the session ends, the restart still waits
    # for its new session (or its failure)
    life = at(Phase.RESTARTING)
    assert life.ended() is Phase.AWAITING_RESTART
    assert life.restart_failed() is Phase.IDLE


def test_docker_restart_starts_the_new_session_itself() -> None:
    life = at(Phase.LIVE)
    life.restart_requested()
    life.ended()
    assert life.begin() is Phase.STARTING  # _launch of the relaunch: not a restart any more
    assert not life.restarting


def test_relaunch_drops_a_pending_restart_before_its_setup() -> None:
    # A Docker relaunch clears the restart before its setup, as the old flag did, so a
    # failure in that setup leaves no restart pending.
    life = at(Phase.LIVE)
    life.restart_requested()
    life.ended()
    assert life.relaunching() is Phase.IDLE
    assert not life.restarting
    assert at(Phase.RESTARTING).relaunching() is Phase.LIVE
    assert at(Phase.RESTARTING_STARTING).relaunching() is Phase.STARTING
    for phase in (Phase.IDLE, Phase.STARTING, Phase.LIVE):
        assert at(phase).relaunching() is phase


def test_restart_requested_without_a_session() -> None:
    assert at(Phase.IDLE).restart_requested() is Phase.AWAITING_RESTART


def test_begin_from_every_phase_starts_cleanly() -> None:
    for phase in Phase:
        life = at(phase)
        assert life.begin() is Phase.STARTING
        assert life.open and life.starting and not life.restarting


def test_announced_only_moves_a_closed_session() -> None:
    assert at(Phase.IDLE).announced() is Phase.LIVE
    assert at(Phase.AWAITING_RESTART).announced() is Phase.LIVE
    for phase in (Phase.STARTING, Phase.LIVE, Phase.RESTARTING, Phase.RESTARTING_STARTING):
        assert at(phase).announced() is phase


@pytest.mark.parametrize(("phase", "event"), list(itertools.product(Phase, EVENTS)))
def test_every_event_is_defined_in_every_phase(phase: Phase, event: str) -> None:
    life = at(phase)
    result = getattr(life, event)()  # never raises, always lands in a known phase
    assert isinstance(result, Phase) and life.phase is result


@pytest.mark.parametrize(("phase", "event"), list(itertools.product(Phase, EVENTS)))
def test_unmoved_events_keep_the_flags(phase: Phase, event: str) -> None:
    before = at(phase)
    life = at(phase)
    if getattr(life, event)() is phase:
        assert (life.open, life.starting, life.restarting) == (
            before.open,
            before.starting,
            before.restarting,
        )


def test_ended_never_leaves_a_session_open() -> None:
    for phase in Phase:
        life = at(phase)
        life.ended()
        assert not life.open and not life.starting
