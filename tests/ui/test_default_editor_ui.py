"""``app.set_default_editor`` end to end through the command registry: the Settings page is
opened (a fake — never the real Settings app) or a message says why nothing happens."""

from __future__ import annotations

from typing import Any

import pytest

from tests.ui.conftest import pump
from untitled3000 import platform
from untitled3000.ui import dialogs


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    seen: dict[str, list[Any]] = {"opened": [], "messages": []}
    monkeypatch.setattr(platform, "open_default_apps_settings", seen["opened"].append)
    monkeypatch.setattr(
        dialogs, "inform", lambda parent, message, error=False: seen["messages"].append(message)
    )
    return seen


def _run(u3k: Any, seen: dict[str, list[Any]]) -> None:
    assert u3k.run_command("app.set_default_editor")
    assert pump(lambda: bool(seen["opened"] or seen["messages"]))


def test_registered_windows_opens_the_page_of_the_editor(
    u3k: Any, seen: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(platform, "IS_WINDOWS", True)
    monkeypatch.setattr(platform, "default_apps_registered", lambda exe: True)
    monkeypatch.setattr(platform, "windows_build", lambda: 26200)
    _run(u3k, seen)
    assert seen["opened"] == ["ms-settings:defaultapps?registeredAppUser=Untitled3000"]
    assert seen["messages"] == []


def test_older_windows_opens_the_general_page(
    u3k: Any, seen: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(platform, "IS_WINDOWS", True)
    monkeypatch.setattr(platform, "default_apps_registered", lambda exe: True)
    monkeypatch.setattr(platform, "windows_build", lambda: 19045)
    _run(u3k, seen)
    assert seen["opened"] == ["ms-settings:defaultapps"]


def test_unregistered_copy_gets_a_message_and_nothing_opens(
    u3k: Any, seen: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(platform, "IS_WINDOWS", True)
    monkeypatch.setattr(platform, "default_apps_registered", lambda exe: False)
    monkeypatch.setattr(platform, "windows_build", lambda: 26200)
    _run(u3k, seen)
    assert seen["opened"] == []
    assert len(seen["messages"]) == 1 and "not registered" in seen["messages"][0]


def test_other_systems_get_a_message(
    u3k: Any, seen: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(platform, "IS_WINDOWS", False)
    _run(u3k, seen)
    assert seen["opened"] == []
    assert len(seen["messages"]) == 1 and "only supports Windows" in seen["messages"][0]
