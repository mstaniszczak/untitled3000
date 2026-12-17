"""The plugin host's language packs (API 1.8.0) without a window: registration from a
real manifest (the fixture pack), the settings layer, conflicts, dispose."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.core.disposable import DisposableGroup
from untitled3000.core.pack_tools import PACK_DEBUGGERS, PACK_FORMATTERS, PACK_SERVERS
from untitled3000.core.plugin_manifest import load_manifest
from untitled3000.core.settings import Settings
from untitled3000.core.syntax import REGISTRY, detect_syntax, get_syntax
from untitled3000.ui.editor import lexers
from untitled3000.ui.plugins.languages import PluginLanguages
from untitled3000.ui.plugins.records import PluginRecord

FIXTURE = Path(__file__).parents[1] / "plugin_fixtures" / "toy_pack"


class _Log:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str, str]] = []

    def write(self, name: str, level: str, text: str, exc: Any = None) -> None:
        self.lines.append((name, level, text))


def _host(order: list[str] | None = None) -> Any:
    settings = Settings()
    if order is not None:
        from untitled3000.core.settings import LayerData

        settings.set_layer("user", LayerData(general={"plugins": {"pack_order": order}}))
    app = SimpleNamespace(settings=settings, windows=[])
    envs = SimpleNamespace(environment=lambda rec, root: None)
    return SimpleNamespace(app=app, log=_Log(), records={}, envs=envs)


def _record(path: Path, name: str | None = None) -> PluginRecord:
    rec = PluginRecord(name or path.name, path, builtin=False)
    rec.manifest = load_manifest(path)
    return rec


def _pack_copy(tmp_path: Path, name: str, edit: Any = None) -> Path:
    d = tmp_path / name
    shutil.copytree(FIXTURE, d)
    obj = json.loads((d / "plugin.json").read_text(encoding="utf-8"))
    obj["name"] = name
    if edit is not None:
        edit(obj)
    (d / "plugin.json").write_text(json.dumps(obj), encoding="utf-8")
    return d


@pytest.fixture
def groups() -> Any:
    made: list[DisposableGroup] = []
    yield made
    for g in made:
        g.dispose()


def test_the_fixture_pack_registers_everything_and_dispose_removes_it(groups: Any) -> None:
    host = _host()
    langs = PluginLanguages(host)
    rec = _record(FIXTURE)
    host.records[rec.name] = rec
    assert langs.check(rec) == []
    group = DisposableGroup()
    groups.append(group)
    langs.contribute(rec, group)

    assert detect_syntax("a.toy") == "toy"
    assert detect_syntax("run", first_line="#!/usr/bin/env toy") == "toy"
    assert get_syntax("css").name == "CSS (toy pack)"  # replaces the editor's css
    assert detect_syntax("a.scss") == "plain"  # its css lists no scss
    assert lexers.lexer_for("toy") is not None
    assert lexers.lexer_for("toy").lexer == "STC_LEX_BASH"  # type: ignore[union-attr]
    assert PACK_DEBUGGERS.get("toy") is not None
    assert PACK_FORMATTERS.get("toyfmt") is not None

    tree, machine = langs.settings_layer()
    server = tree["lsp"]["servers"]["toy_ls"]
    assert server["command"][1] == f"{FIXTURE}/server.py"  # ${plugin_dir} filled in
    assert server["languages"] == ["toy"] and server["settings"] == {"toy": {"strict": True}}
    assert tree["lsp"]["servers"]["typescript"] == {"enabled": False}  # "replaces"
    fmt = tree["format"]["formatters"]["toyfmt"]
    assert fmt["command"][-1] == "--path=${file}"  # run variables stay for the run
    assert fmt["on_save"] is True and fmt["order"] == 10
    assert machine == {
        "toy_pack": [
            "lsp.servers.toy_ls.settings",
            "lsp.servers.toy_ls.initialization_options",
        ]
    }

    group.dispose()
    assert detect_syntax("a.toy") == "plain"
    assert get_syntax("css").name == "CSS"  # the editor's own is back
    assert detect_syntax("a.scss") == "css"
    assert lexers.lexer_for("toy") is None
    assert PACK_SERVERS.get("toy_ls") is None and PACK_DEBUGGERS.get("toy") is None
    assert langs.settings_layer() == ({}, {})


def test_two_packs_first_by_name_wins_and_both_get_notes(tmp_path: Path, groups: Any) -> None:
    host = _host()
    langs = PluginLanguages(host)
    for name in ("toy_b", "toy_a"):
        rec = _record(_pack_copy(tmp_path, name))
        host.records[name] = rec
        g = DisposableGroup()
        groups.append(g)
        langs.contribute(rec, g)
    langs.after_change()
    assert REGISTRY.owner("toy") == "toy_a"
    assert PACK_SERVERS.owner("toy_ls") == "toy_a"
    assert any(
        "language 'toy': toy_a's is used, toy_b's is skipped" in n
        for n in host.records["toy_b"].notes
    )
    assert host.records["toy_a"].notes  # the winner sees the conflict too
    assert ("toy_b", "warning") in [(n, lvl) for n, lvl, _ in host.log.lines]


def test_pack_order_beats_the_name(tmp_path: Path, groups: Any) -> None:
    host = _host(order=["toy_b"])
    langs = PluginLanguages(host)
    for name in ("toy_a", "toy_b"):
        rec = _record(_pack_copy(tmp_path, name))
        g = DisposableGroup()
        groups.append(g)
        langs.contribute(rec, g)
    assert REGISTRY.owner("toy") == "toy_b"


def test_an_unknown_lexer_is_a_problem(tmp_path: Path) -> None:
    def bad(obj: dict[str, Any]) -> None:
        obj["contributes"]["lexers"][0]["lexer"] = "STC_LEX_TOYTOY"

    host = _host()
    rec = _record(_pack_copy(tmp_path, "toy_bad", bad))
    assert PluginLanguages(host).check(rec) == [
        'lexers (toy): "lexer": "STC_LEX_TOYTOY" is not a lexer of this editor\'s Scintilla'
    ]


# -- R7: a pack's programs end before its folder is touched ---------------------------------
def _quiesce_host(waits: list[Any], types: set[str]) -> Any:
    import concurrent.futures

    from untitled3000.core.async_bridge import ManualDispatcher

    host = _host()
    disp = ManualDispatcher()
    host.app.dispatcher = disp

    class _Mgr:
        def wait_stopped(self, names: Any, timeout: float) -> concurrent.futures.Future[bool]:
            f: concurrent.futures.Future[bool] = concurrent.futures.Future()
            waits.append((set(names), f))
            return f

    host.app.lsp = SimpleNamespace(projects={"p": SimpleNamespace(manager=_Mgr())})
    stopped: list[str] = []
    debug_mgr = SimpleNamespace(types_running=lambda: frozenset(types))
    debug = SimpleNamespace(manager_if_started=debug_mgr, stop=lambda: stopped.append("stop"))
    host.app.windows = [SimpleNamespace(debug=debug)]
    host.formatters = SimpleNamespace(
        running={}, cancel=lambda name: stopped.append(f"cancel {name}")
    )
    host.stopped = stopped
    return host


def test_quiesce_waits_for_servers_and_debug_sessions() -> None:
    waits: list[Any] = []
    types = {"toy"}
    host = _quiesce_host(waits, types)
    rec = _record(FIXTURE)
    done: list[bool] = []
    PluginLanguages(host).quiesce(rec, lambda: done.append(True))
    assert host.stopped == ["stop", "cancel toy_pack"]  # debug session, formatter runs
    assert waits[0][0] == {"toy_ls"} and not done
    waits[0][1].set_result(True)
    host.app.dispatcher.advance(0.1)
    assert not done  # the debug session is still there
    types.clear()
    host.app.dispatcher.advance(0.1)
    assert done == [True]
    assert host.log.lines == []


def test_quiesce_gives_up_after_the_timeout_and_logs_it() -> None:
    import time as time_mod

    waits: list[Any] = []
    host = _quiesce_host(waits, set())
    rec = _record(FIXTURE)
    done: list[bool] = []
    PluginLanguages(host).quiesce(rec, lambda: done.append(True), timeout=0.05)
    time_mod.sleep(0.06)
    host.app.dispatcher.advance(0.1)
    assert done == [True]
    assert host.log.lines == [
        (
            "toy_pack",
            "warning",
            "still running after 0.05 s: language servers; the folder is changed anyway",
        )
    ]


def test_a_plugin_without_programs_is_not_waited_for(tmp_path: Path) -> None:
    def no_tools(obj: dict[str, Any]) -> None:
        for k in ("lsp_servers", "debuggers", "formatters"):
            del obj["contributes"][k]

    rec = _record(_pack_copy(tmp_path, "toy_quiet", no_tools))
    done: list[bool] = []
    PluginLanguages(_host()).quiesce(rec, lambda: done.append(True))
    assert done == [True]
