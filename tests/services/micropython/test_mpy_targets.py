"""Several targets in one project: parsing, fallbacks, names, the active target, writes."""

from __future__ import annotations

from typing import Any

from untitled3000.services.micropython import target_from, targets_from
from untitled3000.services.micropython.config import (
    active_target,
    packages_value,
    parse_targets,
    resolve_active_name,
    target_names,
    with_target_value,
)


def _get(values: dict[str, Any] | None = None) -> Any:
    values = values or {}
    return lambda k, d: values.get(k, d)


PROJECT = {
    "sync_root": "common",
    "board": "pico",
    "mpy_compile": True,
    "targets": [
        {"name": "esp", "sync_root": "esp", "board": "esp32", "port": "COM7"},
        {"name": "pico", "device_root": "/app", "sync_exclude": ["*.md"]},
    ],
}


def test_flat_keys_alone_are_the_implicit_default_target() -> None:
    ts = targets_from(_get(), {"sync_root": "fw", "board": "pico"})
    assert [t.name for t in ts] == ["default"]
    assert ts[0].sync_root == "fw" and ts[0].board == "pico"
    assert target_names({"sync_root": "fw"}) == ()


def test_entries_fall_back_to_flat_keys_then_defaults() -> None:
    esp, pico = targets_from(_get(), PROJECT)
    assert (esp.name, esp.sync_root, esp.board, esp.port) == ("esp", "esp", "esp32", "COM7")
    assert esp.mpy_compile is True  # flat key as the default
    assert (pico.name, pico.sync_root, pico.board) == ("pico", "common", "pico")  # flat keys
    assert pico.device_root == "/app" and pico.sync_exclude == ("*.md",)
    assert pico.port == "auto"  # the built-in default


def test_user_settings_are_below_the_flat_project_keys() -> None:
    ts = targets_from(
        _get({"micropython.port": "COM1"}),
        {"targets": [{"name": "a"}, {"name": "b", "port": "COM2"}]},
    )
    assert [t.port for t in ts] == ["COM1", "COM2"]


def test_invalid_entries_are_skipped_with_a_problem() -> None:
    project = {
        "targets": [
            "nope",
            {"sync_root": "x"},
            {"name": "  "},
            {"name": 3},
            {"name": "Esp", "board": "esp32"},
            {"name": "ESP", "board": "other"},  # duplicate (case-insensitive)
            {"name": "ok"},
        ]
    }
    problems: list[str] = []
    ts = targets_from(_get(), project, problems)
    assert [t.name for t in ts] == ["Esp", "ok"]
    assert len(problems) == 5 and "used twice" in problems[-1]


def test_all_invalid_or_not_a_list_falls_back_to_default() -> None:
    problems: list[str] = []
    assert [t.name for t in targets_from(_get(), {"targets": [1]}, problems)] == ["default"]
    assert [t.name for t in targets_from(_get(), {"targets": "x"}, problems)] == ["default"]
    assert len(problems) == 2


def test_invalid_value_in_an_entry_keeps_the_fallback() -> None:
    t = targets_from(_get(), {"board": "pico", "targets": [{"name": "a", "board": 5}]})[0]
    assert t.board == "pico"


def test_active_name_resolution() -> None:
    assert resolve_active_name(PROJECT, "pico") == "pico"
    assert resolve_active_name(PROJECT, "PICO") == "pico"
    assert resolve_active_name(PROJECT, "gone") == "esp"  # removed: the first
    assert resolve_active_name(PROJECT, None) == "esp"
    assert resolve_active_name({"board": "x"}, "pico") is None  # no explicit targets
    ts = targets_from(_get(), PROJECT)
    assert active_target(ts, "pico").name == "pico"
    assert active_target(ts, "gone").name == "esp"
    assert target_from(_get(), PROJECT, "pico").board == "pico"


def test_parse_targets_keeps_raw_index() -> None:
    entries, _ = parse_targets({"targets": [1, {"name": "a"}, {"name": "b"}]})
    assert [(e.index, e.name) for e in entries] == [(1, "a"), (2, "b")]


def test_with_target_value_writes_into_the_right_entry() -> None:
    new = with_target_value(PROJECT, "pico", "board", "rp2")
    assert new is not None and new[1]["board"] == "rp2" and new[0]["board"] == "esp32"
    assert PROJECT["targets"][1].get("board") is None  # the input is untouched
    assert with_target_value(PROJECT, "gone", "board", "x") is None
    assert with_target_value({"board": "x"}, "esp", "board", "y") is None
    assert with_target_value(PROJECT, None, "board", "y") is None
    skipped = {"targets": ["junk", {"name": "a"}]}
    out = with_target_value(skipped, "a", "board", "pico")
    assert out == ["junk", {"name": "a", "board": "pico"}]


def test_packages_nest_per_target_with_the_flat_list_as_default() -> None:
    flat = [{"name": "x"}]
    own = [{"name": "y"}]
    project = {"packages": flat, "targets": [{"name": "a"}, {"name": "b", "packages": own}]}
    assert packages_value(project, "a") is flat
    assert packages_value(project, "b") is own
    assert packages_value(project, None) is flat
    assert packages_value(None, "a") is None


def test_invalid_value_in_an_entry_is_reported_not_logged(caplog: Any) -> None:
    problems: list[str] = []
    with caplog.at_level("WARNING"):
        ts = targets_from(_get(), {"targets": [{"name": "a", "mpy_opt_level": 9}]}, problems)
    assert ts[0].mpy_opt_level == -1
    assert len(problems) == 1 and "targets[0] (a)" in problems[0] and "mpy_opt_level" in problems[0]
    assert "invalid value" not in caplog.text  # the caller says it once
