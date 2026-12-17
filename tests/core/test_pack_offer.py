from __future__ import annotations

from untitled3000.core.pack_catalogue import parse_catalogue
from untitled3000.core.pack_offer import (
    MAX_IGNORED,
    STATE_KEY,
    add_ignored,
    decide,
    read_ignored,
    target_of,
)

CAT = parse_catalogue(
    {
        "version": 1,
        "packs": [
            {
                "name": "toy",
                "display_name": "Toy",
                "description": "Toy files.",
                "url": "https://example.com/p#toy",
                "extensions": ["toy"],
                "filenames": ["Toyfile"],
                "shebangs": ["toyrun"],
            }
        ],
    }
)


def test_offered_for_a_plain_file() -> None:
    o = decide(CAT, "a/x.toy", None, "plain", [])
    assert o is not None and o.pack.name == "toy"
    assert (o.target, o.label) == ("ext:toy", ".toy")


def test_targets_by_kind() -> None:
    p = CAT.packs[0]
    assert target_of(p, "Toyfile", None).target == "name:toyfile"
    assert target_of(p, "run", "#!/usr/bin/env toyrun").target == "shebang:toy"


def test_no_offer_when_a_syntax_handles_it_or_it_is_off_or_installed() -> None:
    assert decide(CAT, "x.toy", None, "python", []) is None
    assert decide(CAT, "x.toy", None, "plain", [], enabled=False) is None
    assert decide(CAT, "x.toy", None, "plain", ["toy"]) is None
    assert decide(CAT, "x.txt", None, "plain", []) is None


def test_never_and_once_per_session() -> None:
    assert decide(CAT, "x.toy", None, "plain", [], ignored=["ext:toy"]) is None
    assert decide(CAT, "x.toy", None, "plain", [], offered={"ext:toy"}) is None
    assert decide(CAT, "x.toy", None, "plain", [], ignored=["ext:other"]) is not None


def test_forced_ignores_setting_syntax_never_and_session() -> None:
    o = decide(
        CAT, "x.toy", None, "python", [], enabled=False, ignored=["ext:toy"],
        offered={"ext:toy"}, forced=True,
    )  # fmt: skip
    assert o is not None
    assert decide(CAT, "x.toy", None, "plain", ["toy"], forced=True) is None  # installed


def test_ignored_state_roundtrip() -> None:
    assert read_ignored({}) == [] and read_ignored({STATE_KEY: "x"}) == []
    assert read_ignored({STATE_KEY: ["a", 3, "", "b"]}) == ["a", "b"]
    assert add_ignored(["a", "b"], "a") == ["b", "a"]
    big = [str(i) for i in range(MAX_IGNORED)]
    assert len(add_ignored(big, "new")) == MAX_IGNORED


def test_installed_is_asked_last_and_only_for_a_match() -> None:
    calls: list[int] = []

    def installed() -> set[str]:
        calls.append(1)
        return set()

    assert decide(CAT, "x.txt", None, "plain", installed) is None
    assert calls == []  # nothing matched: the plugins were not walked
    assert decide(CAT, "x.toy", None, "plain", installed) is not None
    assert calls == [1]
