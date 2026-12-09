"""The risk provider's project context: rules read from project.json, cached, never fatal."""

from __future__ import annotations

import os
from pathlib import Path

from untitled3000.core.review.risk import Risk
from untitled3000.services.review.risk import ContextSource, to_annotations
from untitled3000.services.review.state_store import ReviewService, ReviewStore


def source(tmp_path: Path, root: Path) -> ContextSource:
    return ContextSource(ReviewService(ReviewStore(tmp_path / "review"), lambda: [root]))


def test_rules_are_read_cached_and_reread_on_change(tmp_path: Path) -> None:
    root = tmp_path / "shop"
    (root / ".untitled").mkdir(parents=True)
    (root / "app").mkdir()
    cfg = root / ".untitled" / "project.json"
    cfg.write_text('{"review": {"critical_paths": ["a/**"]}}', encoding="utf-8")
    src = source(tmp_path, root)
    rel, ctx = src.of(root / "app" / "x.py", "x.py")
    assert rel == "app/x.py"
    assert ctx.rules.critical_paths == ("a/**",)
    assert "app" in ctx.first_party
    src.of(root / "app" / "x.py", "x.py")
    assert src.loads == 1
    cfg.write_text('{"review": {"critical_paths": ["b/**", "c"]}}', encoding="utf-8")
    os.utime(cfg, ns=(1, 1))
    assert src.of(root / "app" / "x.py", "x.py")[1].rules.critical_paths == ("b/**", "c")
    assert src.loads == 2


def test_broken_or_missing_project_json_means_no_rules(tmp_path: Path) -> None:
    root = tmp_path / "shop"
    (root / ".untitled").mkdir(parents=True)
    (root / ".untitled" / "project.json").write_text("{nope", encoding="utf-8")
    src = source(tmp_path, root)
    assert src.of(root / "x.py", "x.py")[1].rules.empty
    assert src.of(tmp_path / "elsewhere" / "y.py", "y.py")[1].rules.empty


def test_no_badge_for_cosmetic_and_text_is_bounded() -> None:
    anns = to_annotations([Risk(0, "cosmetic", ("a",)), Risk(1, "api", ("removes `f`",))])
    assert [a.hunk for a in anns] == [1]
    assert anns[0].badges[0].kind == "risk-api"
    assert anns[0].collapsed is None
