"""One trigger per retired Plugin API name (``api/_deprecation.py``): a function that uses the
old spelling once, so ``tests/test_api_deprecation.py`` can check that every row of the table
warns exactly once. A row whose detector is not built yet is in ``PENDING`` with the stream
that builds it (its trigger moves to ``TRIGGERS`` there). The attribute rows read a name of
a fake implementation through its facade; ``tests/ui/test_plugin_facade_real.py`` does the same
with the editor's real classes.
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


def fake_impl(abc_cls: type) -> Any:
    """An object of a minimal implementation of ``abc_cls`` that has one public name outside the
    API (``leak``), as the editor's own classes have (``rt``, ``host`` ...)."""
    stubs = {n: (lambda self, *a, **k: None) for n in getattr(abc_cls, "__abstractmethods__", ())}
    obj = type(f"Impl{abc_cls.__name__}", (abc_cls,), stubs)()
    obj.leak = object()
    return obj


def _internals(owner: str) -> Callable[[], None]:
    """A plugin reads a name of the editor's object that is not in the API."""
    from untitled3000.ui.plugins.facade import FACADED, expose

    abc_cls = next(a for a, row in FACADED if _deprecation.by_id(row).owner == owner)

    def trigger() -> None:
        expose(fake_impl(abc_cls)).leak  # noqa: B018

    return trigger


def _view_editor() -> None:
    from untitled3000.ui.plugins.wx_view import WxView

    class Impl(WxView):
        __slots__ = ()

        @property
        def _widget(self) -> Any:  # type: ignore[override]
            return "widget"

    Impl(None, None).editor  # type: ignore[arg-type]  # noqa: B018


def _window_frame() -> None:
    from untitled3000.ui.plugins.wx_window import WxWindow

    WxWindow("frame", None).frame  # type: ignore[arg-type]  # noqa: B018


#: row id -> a function that makes the deprecated use once
TRIGGERS: dict[str, Callable[[], None]] = {
    "window.open_file.then": _open_file_then,
    "plugin_context.on_will_save.languages": _on_will_save_languages,
    "tab_group.views": _mutation("tab_group.views"),
    "stopped_event.frames": _mutation("stopped_event.frames"),
    "view.editor": _view_editor,
    "window.frame": _window_frame,
    **{
        d.id: _internals(d.owner)
        for d in _deprecation.DEPRECATIONS
        if d.kind == "attribute" and d.name == "*"
    },
}

#: row id -> the stream that builds the detector
PENDING: dict[str, str] = {}
