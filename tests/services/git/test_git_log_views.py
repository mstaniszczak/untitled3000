"""What the Git Log remembers per project (``services/git/log_views.py``): pure file logic."""

from __future__ import annotations

import json
from pathlib import Path

from untitled3000.services.git import log_views as lv


def test_an_entry_round_trips_and_merges_parts(tmp_path: Path) -> None:
    f = tmp_path / lv.FILE_NAME
    assert lv.read_entry(f, "p") == {}
    filters = {"text": "fix", "regex": True, "since": "2 weeks ago", "refs": ["refs/heads/x"]}
    lv.write_entry(f, "p", {"filters": filters})
    lv.write_entry(f, "p", {"favorites": ["refs/tags/v1", "refs/tags/v1", "junk"]})
    got = lv.read_entry(f, "p")
    assert got["filters"]["text"] == "fix" and got["filters"]["regex"] is True
    assert got["filters"]["since"] == "2 weeks ago" and got["filters"]["refs"] == ["refs/heads/x"]
    assert got["favorites"] == ["refs/tags/v1"]  # a duplicate and a non-ref are dropped
    assert lv.read_entry(f, "other") == {}


def test_damaged_or_hostile_content_gives_defaults(tmp_path: Path) -> None:
    f = tmp_path / lv.FILE_NAME
    bad = {
        "filters": {
            "text": 5,
            "regex": "yes",
            "since": "banana",
            "until": "2026-01-31",
            "refs": ["--output=x", 3, "HEAD", "refs/heads/ok"],
            "all_branches": 1,
        },
        "favorites": "refs/heads/x",
    }
    f.write_text(json.dumps({"projects": {"p": bad, "q": 7}}), encoding="utf-8")
    got = lv.read_entry(f, "p")
    flt = got["filters"]
    assert (flt["text"], flt["regex"], flt["since"], flt["all_branches"]) == ("", False, "", False)
    assert flt["until"] == "2026-01-31"
    assert flt["refs"] == ["HEAD", "refs/heads/ok"]  # an option-looking "ref" never survives
    assert got["favorites"] == []
    assert lv.read_entry(f, "q") == {}
    f.write_text("not json", encoding="utf-8")
    assert lv.read_entry(f, "p") == {}


def test_the_file_keeps_the_newest_projects(tmp_path: Path) -> None:
    f = tmp_path / lv.FILE_NAME
    for i in range(lv.MAX_PROJECTS + 5):
        lv.write_entry(f, f"p{i}", {"favorites": ["refs/heads/a"]})
    assert lv.read_entry(f, "p0") == {}
    assert lv.read_entry(f, f"p{lv.MAX_PROJECTS + 4}")["favorites"] == ["refs/heads/a"]
