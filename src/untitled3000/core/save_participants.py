"""Save participants: which run for a file, in which order, with how much time (pure).

A plugin registers a participant with ``ctx.on_will_save(fn, order=…, languages=…,
timeout=…)``; on a save the editor runs the participants that apply to the file's syntax
**one after another**, each getting the previous one's text (``ui/plugins/save_run.py``).

* :func:`applies` / :func:`run_order` — the participants for a syntax, in run order:
  plugins named in the setting ``plugins.save_order`` first, in that list's order; then the
  others by ascending ``order``, ties by plugin name; within one plugin, the order of
  registration breaks the remaining ties.
* :func:`participant_timeout` — how long one participant may take: its own timeout or the
  editor default, never more than what is left of the save's overall budget (0 = no time
  left: skipped).
* :func:`save_limits` / :func:`parse_save_order` — the settings, validated.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

DEFAULT_ORDER = 100
DEFAULT_TIMEOUT_MS = 5000
DEFAULT_BUDGET_MS = 10000
DEFAULT_CLOSE_BUDGET_MS = 5000
MIN_MS = 100  # smaller (or invalid) settings are raised to this


@dataclass(frozen=True, slots=True)
class ParticipantSpec:
    """What the ordering needs to know about one registered participant."""

    plugin: str
    order: int = DEFAULT_ORDER
    languages: tuple[str, ...] | None = None  # syntax ids; None = every file
    seq: int = 0  # registration order (unique per host)


def applies(spec: ParticipantSpec, syntax: str) -> bool:
    """Does the participant run for a file of ``syntax``?"""
    return spec.languages is None or syntax in spec.languages


def sort_key(spec: ParticipantSpec, save_order: Sequence[str]) -> tuple[Any, ...]:
    if spec.plugin in save_order:
        return (0, save_order.index(spec.plugin), 0, "", spec.order, spec.seq)
    return (1, 0, spec.order, spec.plugin, 0, spec.seq)


def run_order[T](
    items: Sequence[T],
    spec: Callable[[T], ParticipantSpec],
    syntax: str,
    save_order: Sequence[str] = (),
) -> list[T]:
    """The items whose participant applies to ``syntax``, in run order (module doc)."""
    chosen = [i for i in items if applies(spec(i), syntax)]
    return sorted(chosen, key=lambda i: sort_key(spec(i), save_order))


def participant_timeout(
    own_s: float | None, default_s: float, budget_s: float, elapsed_s: float
) -> float:
    """Seconds the next participant may take (0 = none: skip it). ``own_s`` (the
    participant's own timeout; None / ≤ 0 = the default) capped by what is left of
    ``budget_s`` after ``elapsed_s``."""
    want = own_s if own_s is not None and own_s > 0 else default_s
    return max(0.0, min(want, budget_s - elapsed_s))


@dataclass(frozen=True, slots=True)
class SaveLimits:
    timeout_s: float  # a participant's default timeout
    budget_s: float  # all participants of one save together
    close_budget_s: float  # a save that must finish first (closing, before a rename …)


def _ms(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float) or value != value:
        return default
    return max(MIN_MS, int(value))


def save_limits(timeout_ms: Any, budget_ms: Any, close_budget_ms: Any) -> SaveLimits:
    """The three time settings in seconds; a missing or invalid value is its default, a
    value below :data:`MIN_MS` is raised to it."""
    return SaveLimits(
        _ms(timeout_ms, DEFAULT_TIMEOUT_MS) / 1000,
        _ms(budget_ms, DEFAULT_BUDGET_MS) / 1000,
        _ms(close_budget_ms, DEFAULT_CLOSE_BUDGET_MS) / 1000,
    )


def parse_save_order(value: Any) -> tuple[str, ...]:
    """``plugins.save_order``: the plugin names of a list (other entries and duplicates
    ignored); anything else is ``()``."""
    if not isinstance(value, list | tuple):
        return ()
    out: list[str] = []
    for v in value:
        if isinstance(v, str) and v and v not in out:
            out.append(v)
    return tuple(out)
