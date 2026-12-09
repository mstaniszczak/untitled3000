"""Fixtures for the LSP tests: a running AsyncRuntime, an event recorder, fake servers."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from lsp_helpers import FAKE_SERVER, Recorder

from untitled3000.core.async_bridge import AsyncRuntime
from untitled3000.services.lsp.servers import ServerSpec


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "lsp_integration: tests against real language servers (deselect with -m)"
    )


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("U3K_HOME", str(tmp_path / "u3k-home"))


@pytest.fixture
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime("lsp-test").start()
    yield rt
    rt.shutdown()


@pytest.fixture
def recorder() -> Recorder:
    return Recorder()


@pytest.fixture
def fake_spec(tmp_path: Path) -> Callable[..., ServerSpec]:
    """``fake_spec(name="fake", languages=("python",), **config)`` → ServerSpec running the fake
    server; ``config["log"]`` defaults to ``tmp_path / f"{name}.jsonl"``."""

    def make(
        name: str = "fake",
        languages: tuple[str, ...] = ("python",),
        settings: dict[str, Any] | None = None,
        disabled_features: frozenset[str] = frozenset(),
        pull_diagnostics: bool = False,
        **config: Any,
    ) -> ServerSpec:
        config.setdefault("log", str(tmp_path / f"{name}.jsonl"))
        cfg = tmp_path / f"{name}.json"
        cfg.write_text(json.dumps(config), encoding="utf-8")
        return ServerSpec(
            name=name,
            command=(sys.executable, str(FAKE_SERVER), str(cfg)),
            languages=languages,
            settings=settings or {},
            disabled_features=disabled_features,
            pull_diagnostics=pull_diagnostics,
        )

    return make
