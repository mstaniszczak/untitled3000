"""Docker debugging passes the folder's real trust to the language packs' templates hooks
when it creates launch.json (API 1.8.0). No windows."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


@pytest.mark.parametrize("trusted", [True, False])
def test_a_new_launch_json_gets_the_folders_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted: bool
) -> None:
    from untitled3000.core import launch
    from untitled3000.ui.docker_debug import controller

    seen: list[Any] = []

    def starter(root: Path | None = None, language: str | None = None, **kw: Any) -> str:
        seen.append(kw.get("trusted"))
        return '{"configurations": [], "inputs": []}'

    monkeypatch.setattr(launch, "starter_text", starter)
    entry = SimpleNamespace(config={"name": "Docker: x", "type": "python"})
    monkeypatch.setattr(
        "untitled3000.core.docker_debug.entry_jsonc", lambda e: '{"name": "Docker: x"}'
    )
    path = tmp_path / ".untitled" / "launch.json"
    controller._append_entry(path, tmp_path, entry, trusted)  # pyright: ignore[reportPrivateUsage]
    assert seen == [trusted] and path.is_file()
