"""Launch templates of language pack debuggers (API 1.8.0): offered by language or by a
project marker, a templates hook's configurations / input defaults / values, and the
pack's starter_file for a new launch.json."""

from __future__ import annotations

import concurrent.futures
import importlib.util
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from untitled3000.core import jsonc
from untitled3000.core.language_packs import (
    MAX_STARTER_BYTES,
    DebuggerContribution,
    ToolCommand,
    ToolPaths,
)
from untitled3000.core.launch import default_configs, has_marker, starter_text
from untitled3000.core.pack_hooks import HOOKS
from untitled3000.core.pack_tools import PACK_DEBUGGERS, PackDebugger

PACK = Path(__file__).parents[2] / "plugin_fixtures" / "hook_pack"


def _hooks() -> Any:
    spec = importlib.util.spec_from_file_location("hook_pack_hooks_tpl", PACK / "hooks.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _worker[R](fn: Callable[..., R], *args: Any, **kw: Any) -> R:
    with concurrent.futures.ThreadPoolExecutor(1) as ex:  # hooks never run on the GUI thread
        return ex.submit(fn, *args, **kw).result(30)


@pytest.fixture
def register(tmp_path: Path) -> Iterator[Callable[..., Any]]:
    made: list[Any] = []

    def make(plugin_dir: Path = PACK, hooked: bool = True, **kw: Any) -> None:
        spec = DebuggerContribution(
            type="hooky-dbg",
            label="Hooky",
            command=ToolCommand({"default": (sys.executable,)}),
            languages=("hooky",),
            project_markers=("hooky.toml", "src/*.hky"),
            inputs=({"id": "program", "description": "Program", "default": "a.out"},),
            launch_templates=({"name": "Hooky: Launch", "program": "${input:program}"},),
            hooks={"templates": "hooks:templates"} if hooked else {},
            **kw,
        )
        paths = ToolPaths("node", sys.executable, str(plugin_dir))
        pd = PackDebugger("hook_pack", paths, spec)
        made.append(PACK_DEBUGGERS.register("hooky-dbg", pd, "hook_pack"))
        HOOKS.publish("hook_pack", {"hooks:templates": _hooks().templates})

    yield make
    HOOKS.forget("hook_pack")
    for d in made:
        d.dispose()


def _default(cfg: Any) -> str:
    return cfg.input_defs["program"].default


def _names(configs: Any) -> list[str]:
    return [c.name for c in configs if c.type == "hooky-dbg"]


def test_markers_offer_the_templates_without_the_language(
    register: Callable[..., Any], tmp_path: Path
) -> None:
    register(hooked=False)
    assert _names(default_configs(tmp_path, None)) == []
    assert _names(default_configs(None, "hooky")) == ["Hooky: Launch"]
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.hky").write_text("")
    assert _names(default_configs(tmp_path, None)) == ["Hooky: Launch"]


def test_marker_forms(tmp_path: Path) -> None:
    assert not has_marker(tmp_path, ["hooky.toml", "src/*.hky"])
    (tmp_path / "hooky.toml").write_text("")
    assert has_marker(tmp_path, ["hooky.toml"])
    assert not has_marker(tmp_path, ["*.hky", "lib/*.hky"])  # a missing folder is no error
    (tmp_path / "x.HKY").write_text("")
    assert has_marker(tmp_path, ["*.HKY"]) and not has_marker(tmp_path, ["deep/**/x.HKY"])


def test_the_templates_hook_gives_concrete_values(
    register: Callable[..., Any], tmp_path: Path
) -> None:
    register()
    (tmp_path / "game.hky").write_text("")
    cfg = next(c for c in _worker(default_configs, tmp_path, "hooky") if c.type == "hooky-dbg")
    assert cfg.extra["program"] == "${workspaceFolder}/game.hky"  # concrete, no ${input:}
    assert _default(cfg) == "game.hky"
    # nothing to say (no program): the manifest's templates, the input's own default
    cfg = next(c for c in _worker(default_configs, None, "hooky") if c.type == "hooky-dbg")
    assert cfg.extra["program"] == "${input:program}" and _default(cfg) == "a.out"


def test_on_the_gui_thread_the_hook_is_skipped(
    register: Callable[..., Any], tmp_path: Path
) -> None:
    register()
    (tmp_path / "game.hky").write_text("")
    cfg = next(c for c in default_configs(tmp_path, "hooky") if c.type == "hooky-dbg")
    assert _default(cfg) == "a.out"


def test_the_starter_file_is_inserted_as_written(
    register: Callable[..., Any], tmp_path: Path
) -> None:
    register(starter_file="starter.jsonc")
    (tmp_path / "game.hky").write_text("")
    text = _worker(starter_text, tmp_path, "hooky")
    assert "commented example, kept as written" in text
    assert "${workspaceFolder}/game.hky" in text and "${value:" not in text
    data = jsonc.loads(text)
    hooky = [c for c in data["configurations"] if c["type"] == "hooky-dbg"]
    assert [c["name"] for c in hooky] == ["Hooky: Launch"]
    assert [i["default"] for i in data["inputs"] if i["id"] == "program"] == ["game.hky"]


def test_a_value_is_json_escaped() -> None:
    from untitled3000.core.launch import _fill_values  # pyright: ignore[reportPrivateUsage]

    text = '"p": "${value:a}", "q": "${value:missing}"'
    assert _fill_values(text, {"a": 'C:\\x "y"'}) == '"p": "C:\\\\x \\"y\\"", "q": ""'


def test_a_too_large_starter_file_falls_back_to_the_templates(
    register: Callable[..., Any], tmp_path: Path
) -> None:
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "big.jsonc").write_text("// x\n" * (MAX_STARTER_BYTES // 4))
    register(plugin_dir=pack, hooked=False, starter_file="big.jsonc")
    data = jsonc.loads(starter_text(None, "hooky"))
    hooky = [c for c in data["configurations"] if c["type"] == "hooky-dbg"]
    assert [c["program"] for c in hooky] == ["${input:program}"]
