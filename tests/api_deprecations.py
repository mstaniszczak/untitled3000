"""One trigger per retired Plugin API name (``api/_deprecation.py``): a function that uses the
old spelling once, so ``tests/test_api_deprecation.py`` can check that every row of the table
warns exactly once. A row whose detector is not built yet is in ``PENDING`` with the stream
that builds it (its trigger moves to ``TRIGGERS`` there).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from untitled3000 import api
from untitled3000.api import _deprecation


class FakePending:
    """What a fake ``open_file`` returns: ``then`` runs at once."""

    def __init__(self, value: Any) -> None:
        self.value = value
        self.callbacks: list[Callable[[Any], None]] = []

    def then(self, fn: Callable[[Any], None], on_error: Any = None) -> None:
        self.callbacks.append(fn)
        fn(self.value)


class FakeWindowNoThen(api.Window):  # type: ignore[misc]
    """A 2.0-style fake: ``open_file`` has no ``then`` argument."""

    def open_file(self, path: Any, *, line: Any = None, column: int = 0) -> Any:  # type: ignore[override]
        return FakePending("view")


class FakeContext(api.PluginContext):  # type: ignore[misc]
    def on_will_save(  # pyright: ignore[reportIncompatibleMethodOverride]
        self,
        participant: Any,
        *,
        order: int = 100,  # type: ignore[override]
        languages: Any = None,
        timeout: Any = None,
    ) -> Any:
        return None


def _open_file_then() -> None:
    FakeWindowNoThen.open_file(None, "a.py", then=lambda view: None)  # type: ignore[arg-type,call-arg]


def _on_will_save_languages() -> None:
    FakeContext.on_will_save(None, lambda s: None, languages=["python"])  # type: ignore[arg-type]


def _mutation(dep_id: str) -> Callable[[], None]:
    def trigger() -> None:
        _deprecation.WarnList.of(_deprecation.by_id(dep_id))([1]).append(2)

    return trigger


#: row id -> a function that makes the deprecated use once
TRIGGERS: dict[str, Callable[[], None]] = {
    "window.open_file.then": _open_file_then,
    "plugin_context.on_will_save.languages": _on_will_save_languages,
    "tab_group.views": _mutation("tab_group.views"),
    "stopped_event.frames": _mutation("stopped_event.frames"),
}

#: row id -> the stream that builds the detector (the facade needs its own wiring)
PENDING: dict[str, str] = {
    d.id: "R10b facade" for d in _deprecation.DEPRECATIONS if d.kind == "attribute"
}
