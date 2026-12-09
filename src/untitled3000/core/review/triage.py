"""Hunks grouped by risk class (pure, no wx): what the Agent changes pane lists in its "by
risk" mode. Input: one :class:`HunkRef` per changed hunk (:func:`refs_of`); output: the
page's groups in class order (:func:`build`), capped, with "N more" beyond the cap — nothing
is dropped silently and no hunk is hidden because of its class.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from untitled3000.core.review.annotations import DiffFacts
from untitled3000.core.review.risk import KINDS, TITLES, Risk

#: hunks listed in all (the most important classes first); the rest is counted
MAX_LISTED = 200
#: the two ways the pane lists the changes
BY_FILE = "file"
BY_RISK = "risk"
GROUPINGS = (BY_FILE, BY_RISK)


@dataclass(frozen=True, slots=True)
class HunkRef:
    """One hunk to list: where it is (``path`` the file, ``rel`` its shown name, the changed
    lines ``start``..``end`` on ``side`` ``new`` / ``old``), its class and first reason."""

    path: str
    rel: str
    hunk: int
    kind: str
    start: int
    end: int
    side: str
    reason: str


def refs_of(path: str, rel: str, facts: DiffFacts, risks: Iterable[Risk]) -> list[HunkRef]:
    """The :class:`HunkRef` of every classified hunk of one file's ``facts``."""
    out: list[HunkRef] = []
    for r in risks:
        h = facts.hunk(r.hunk)
        if h is None:
            continue
        lines, side = (h.added_at, "new") if h.added_at else (h.removed_at, "old")
        if not lines:
            continue
        reason = r.reasons[0] if r.reasons else ""
        out.append(HunkRef(path, rel, r.hunk, r.kind, min(lines), max(lines), side, reason))
    return out


def build(refs: Sequence[HunkRef], cap: int = MAX_LISTED) -> tuple[dict[str, Any], list[HunkRef]]:
    """``(wire, shown)``: the groups for the page (``{"groups": [{"kind", "title", "count",
    "more", "items": [{"i", "rel", "start", "end", "side", "reason"}]}]}``) and the listed
    hunks in the order of their ``i`` (what a click on item ``i`` opens)."""
    by_kind: dict[str, list[HunkRef]] = {k: [] for k in KINDS}
    for ref in refs:
        by_kind.setdefault(ref.kind, []).append(ref)
    shown: list[HunkRef] = []
    groups: list[dict[str, Any]] = []
    room = cap
    for kind in KINDS:
        items = sorted(by_kind.get(kind, ()), key=lambda r: (r.rel.lower(), r.start, r.hunk))
        if not items:
            continue
        take = items[: max(room, 0)]
        room -= len(take)
        entries: list[dict[str, Any]] = []
        for ref in take:
            entries.append(
                {
                    "i": len(shown),
                    "rel": ref.rel,
                    "start": ref.start,
                    "end": ref.end,
                    "side": ref.side,
                    "reason": ref.reason,
                }
            )
            shown.append(ref)
        groups.append(
            {
                "kind": kind,
                "title": TITLES[kind],
                "count": len(items),
                "more": len(items) - len(take),
                "items": entries,
            }
        )
    return {"groups": groups}, shown
