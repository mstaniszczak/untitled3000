"""OwnedRegistry: registrations by owners, the first by rank wins, snapshots."""

from __future__ import annotations

from untitled3000.core.owned_registry import OwnedRegistry


def test_first_by_rank_wins_and_dispose_brings_the_next_back() -> None:
    reg: OwnedRegistry[str] = OwnedRegistry("lexer")
    seen: list[int] = []
    reg.subscribe(lambda: seen.append(reg.generation))
    hb = reg.register("toy", "b's", "pack_b")
    ha = reg.register("toy", "a's", "pack_a")
    assert reg.get("toy") == "a's" and reg.owner("toy") == "pack_a"
    assert [(c.kind, c.key, c.winner, c.loser) for c in reg.conflicts()] == [
        ("lexer", "toy", "pack_a", "pack_b")
    ]
    before = reg.snapshot()
    ha.dispose()
    assert reg.get("toy") == "b's" and reg.conflicts() == ()
    assert before["toy"].value == "a's"  # an old snapshot never changes
    hb.dispose()
    hb.dispose()  # twice: harmless
    assert reg.get("toy") is None and reg.owner("toy") == ""
    assert seen == [1, 2, 3, 4]


def test_an_explicit_rank_beats_the_name() -> None:
    reg: OwnedRegistry[int] = OwnedRegistry("debugger type")
    reg.register("d", 1, "aaa", rank=(1, "aaa"))
    reg.register("d", 2, "zzz", rank=(0, "zzz"))  # e.g. first in plugins.pack_order
    assert reg.get("d") == 2
    assert reg.values() == [2]
