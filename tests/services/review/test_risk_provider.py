"""The risk provider's project context: rules read from project.json, cached, never fatal."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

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


def test_declared_dependencies_and_first_party_names_are_read(tmp_path: Path) -> None:
    from untitled3000.services.review import risk as mod

    root = tmp_path / "shop"
    (root / "src" / "shop").mkdir(parents=True)
    (root / "requirements").mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\ndependencies = ["numpy>=1"]\n', encoding="utf-8"
    )
    (root / "requirements" / "dev.txt").write_text("pytest\n", encoding="utf-8")
    (root / "requirements.txt").write_text("rich\n", encoding="utf-8")
    ctx = source(tmp_path, root).context(root)
    assert ctx.declared == {"numpy", "pytest", "rich"}
    assert "shop" in ctx.first_party
    assert mod.read_declared(tmp_path / "empty") is None


def test_first_party_scan_stops_at_the_visit_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from untitled3000.services.review import risk as mod

    root = tmp_path / "wide"
    root.mkdir()
    for i in range(30):
        (root / f"m{i}.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(mod, "MAX_VISITED", 10)
    assert len(mod.first_party_names(root)) == 10


def test_stamp_changes_with_the_rules_and_dependency_files(tmp_path: Path) -> None:
    root = tmp_path / "shop"
    (root / ".untitled").mkdir(parents=True)
    src = source(tmp_path, root)
    before = src.stamp(root)
    (root / ".untitled" / "project.json").write_text("{}", encoding="utf-8")
    assert src.stamp(root) != before
    again = src.stamp(root)
    (root / "requirements.txt").write_text("a\n", encoding="utf-8")
    assert src.stamp(root) != again


def test_files_the_triage_reads() -> None:
    from untitled3000.ui.review_assist import is_risk_input

    assert is_risk_input("/p/.untitled/project.json")
    assert is_risk_input("/p/pyproject.toml")
    assert is_risk_input("/p/requirements-dev.txt")
    assert not is_risk_input("/p/project.json")
    assert not is_risk_input("/p/notes.txt")


def test_the_provider_passes_the_users_critical_paths_on(tmp_path: Path) -> None:
    from tests.core.semantic_diff.helpers import facts as make_facts

    from untitled3000.services.review.risk import RiskProvider

    root = tmp_path / "shop"
    root.mkdir()
    provider = RiskProvider(ReviewService(ReviewStore(tmp_path / "review"), lambda: [root]))
    f = make_facts("a\n", "b\n", path="deploy.sh", context=0)
    assert provider.risks(f)[0].kind == "sensitive"  # the built-in list
    provider.default_critical = ()
    assert provider.risks(f)[0].kind == "logic"  # the user emptied it
    provider.default_critical = ("deploy.*",)
    assert provider.risks(f)[0].kind == "sensitive"
