"""The plugin host's side of language pack hooks (API 1.8.0) without a window
(``ui/plugins/hooks.py``): hooks are published after activation, a failed activation or a
missing environment is published as the reason, activation on demand runs through the
dispatcher, the pack's settings reach ``HOOKS``."""

from __future__ import annotations

import sys
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.core.pack_hooks import HOOKS, HookFailure
from untitled3000.core.plugin_manifest import load_manifest
from untitled3000.core.settings import LayerData, Settings
from untitled3000.ui.plugins.hooks import PluginHooks
from untitled3000.ui.plugins.records import PluginRecord

FIXTURE = Path(__file__).parents[1] / "plugin_fixtures" / "hook_pack"
PKG = "u3k_plugins.hook_pack"


class _Log:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str, str]] = []

    def write(self, name: str, level: str, text: str, exc: Any = None) -> None:
        self.lines.append((name, level, text))


@pytest.fixture
def host() -> Iterator[Any]:
    settings = Settings()
    settings.set_layer("user", LayerData(general={"hook_pack": {"server": {"flag": "user-flag"}}}))
    posted: list[Callable[[], None]] = []
    app = SimpleNamespace(settings=settings, dispatcher=SimpleNamespace(post=posted.append))
    rec = PluginRecord("hook_pack", FIXTURE, builtin=False, manifest=load_manifest(FIXTURE))
    rec.contributed = True
    activations: list[str] = []
    h = SimpleNamespace(app=app, records={"hook_pack": rec}, log=_Log(), posted=posted)

    def activate(name: str, reason: str) -> bool:
        activations.append(reason)
        r = h.records[name]
        r.state = "active"
        h.hooks.activated(r)
        return True

    h.activate = activate
    h.activations = activations
    h.hooks = PluginHooks(h)  # type: ignore[arg-type]
    # the pack's package as the loader would make it
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [str(FIXTURE)]
    sys.modules.setdefault("u3k_plugins", types.ModuleType("u3k_plugins"))
    sys.modules[PKG] = pkg
    yield h
    HOOKS.forget("hook_pack")
    HOOKS.activator = HOOKS.reporter = None
    for m in [m for m in sys.modules if m == PKG or m.startswith(PKG + ".")]:
        del sys.modules[m]


def test_settings_by_declared_key(host: Any) -> None:
    host.hooks.contributed(host.records["hook_pack"])
    got = dict(HOOKS.settings("hook_pack"))
    assert got == {"server.flag": "user-flag", "server.log": "", "debug.program": ""}
    host.app.settings.set_layer("user", LayerData(general={}))
    host.hooks.settings_changed({"hook_pack.server.flag"})
    assert HOOKS.settings("hook_pack")["server.flag"] == ""


def test_activation_publishes_every_hook(host: Any) -> None:
    rec = host.records["hook_pack"]
    host.hooks.activated(rec)
    assert HOOKS.is_ready("hook_pack")
    assert host.log.lines == []


def test_a_missing_function_is_logged(host: Any) -> None:
    import dataclasses

    rec = host.records["hook_pack"]
    pack = rec.manifest.pack
    bad = dataclasses.replace(pack.servers[0], hooks={"start": "hooks:nope"})
    rec.manifest = dataclasses.replace(rec.manifest, pack=dataclasses.replace(pack, servers=(bad,)))
    host.hooks.activated(rec)
    assert any("hook hooks:nope cannot be loaded" in line[2] for line in host.log.lines)


def test_activation_on_demand_goes_through_the_dispatcher(host: Any) -> None:
    host.hooks.request_activation("hook_pack")
    assert host.activations == []  # posted, not run on the caller's thread
    for fn in host.posted:
        fn()
    assert host.activations == ["hook"] and HOOKS.is_ready("hook_pack")


@pytest.mark.parametrize(
    ("state", "error", "reason"),
    [
        ("env_missing", "", "its Python environment is not ready yet"),
        ("failed", "ImportError: x", "ImportError: x"),
    ],
)
def test_a_pack_that_cannot_run_says_why(host: Any, state: str, error: str, reason: str) -> None:
    import concurrent.futures

    rec = host.records["hook_pack"]
    rec.state, rec.error = state, error
    host.hooks._activate("hook_pack")
    with (
        concurrent.futures.ThreadPoolExecutor(1) as ex,
        pytest.raises(HookFailure, match=reason),
    ):
        ex.submit(HOOKS.call, "hook_pack", "hooks:server_start", None, point="start").result(10)


def test_deactivation_takes_the_hooks_back(host: Any) -> None:
    rec = host.records["hook_pack"]
    host.hooks.activated(rec)
    host.hooks.deactivated(rec)
    assert not HOOKS.is_ready("hook_pack")


def test_activation_retries_the_packs_servers(host: Any) -> None:
    retried: list[list[str]] = []
    manager = SimpleNamespace(retry_servers=retried.append)
    host.app.lsp = SimpleNamespace(projects={"p": SimpleNamespace(manager=manager)})
    host.hooks.activated(host.records["hook_pack"])
    assert retried == [["hook_ls"]]
