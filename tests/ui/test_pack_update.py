"""Updating a language pack that starts programs (R7) without windows: it is turned off
for the swap and the old version comes back when the update does not happen — also when
it fails after a retry the user accepted (changed code)."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from untitled3000.core.async_bridge import AsyncRuntime, ManualDispatcher
from untitled3000.core.plugin_store import InstalledPlugin
from untitled3000.services.plugin_manager import CodeChanged, PluginInstallError
from untitled3000.ui.plugins.manager import PluginManagerUI


class _Service:
    def __init__(self, errors: list[BaseException]) -> None:
        self.errors = errors
        self.calls: list[Any] = []

    async def update(self, entry: Any, to_ref: Any, **kw: Any) -> Any:
        self.calls.append(kw.get("expect"))
        raise self.errors.pop(0)


@pytest.fixture
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime("pack-update-test").start()
    yield rt
    rt.shutdown()


def _ui(runtime: AsyncRuntime, errors: list[BaseException]) -> Any:
    rec = SimpleNamespace(name="toy_pack", contributed=True, title="Toy")
    entry = InstalledPlugin("toy_pack", repo_url="https://example.invalid/toy.git", ref="v1.0.0",
                            ref_kind="tag", version="1.0.0", enabled=True)  # fmt: skip
    events: list[str] = []

    def unload(r: Any) -> None:
        r.contributed = False
        events.append("unload")

    def load(r: Any) -> None:
        r.contributed = True
        events.append("load")

    host = SimpleNamespace(
        records={"toy_pack": rec},
        store=SimpleNamespace(get=lambda name: entry),
        languages=SimpleNamespace(runs_processes=lambda r: True, quiesce=lambda r, then: then()),
        contributions=SimpleNamespace(rebuild_layers=lambda: None),
        log=SimpleNamespace(write=lambda *a, **k: None),
        _unload=unload,
        _load=load,
        editor_version="0.10.0",
    )
    disp = ManualDispatcher()
    host.app = SimpleNamespace(
        runtime=runtime, dispatcher=disp, active_window=lambda: None, paths=None
    )
    ui = PluginManagerUI(host)  # type: ignore[arg-type]
    ui._service = _Service(errors)  # type: ignore[assignment]
    return ui, rec, entry, events, disp


def _settle(ui: Any, disp: ManualDispatcher) -> None:
    import time

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        disp.run_pending()
        if not ui.busy:
            disp.run_pending()
            return
        time.sleep(0.01)
    raise AssertionError("the update did not settle")


def test_a_failed_update_turns_the_old_version_back_on(runtime: AsyncRuntime) -> None:
    ui, rec, entry, events, disp = _ui(runtime, [PluginInstallError("network down")])
    assert ui._move(entry, None, None, pinned=None, then=None)
    _settle(ui, disp)
    assert events == ["unload", "load"] and rec.contributed


def test_a_failed_retry_after_accepting_changed_code_turns_it_back_on(
    runtime: AsyncRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    changed = CodeChanged("https://example.invalid/toy.git", "v1.0.0", "a" * 64, "b" * 64)
    ui, rec, entry, events, disp = _ui(runtime, [changed, PluginInstallError("network down")])
    monkeypatch.setattr(ui, "ask_code_changed", lambda name, exc: True)
    assert ui._move(entry, None, None, pinned=None, then=None)
    _settle(ui, disp)
    _settle(ui, disp)
    assert ui.service.calls[1] == ("v1.0.0", "b" * 64)  # the retry accepted the new code
    assert events == ["unload", "load"] and rec.contributed


def test_declining_the_changed_code_turns_it_back_on(
    runtime: AsyncRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    changed = CodeChanged("https://example.invalid/toy.git", "v1.0.0", "a" * 64, "b" * 64)
    ui, rec, entry, events, disp = _ui(runtime, [changed])
    monkeypatch.setattr(ui, "ask_code_changed", lambda name, exc: False)
    assert ui._move(entry, None, None, pinned=None, then=None)
    _settle(ui, disp)
    assert events == ["unload", "load"] and rec.contributed
