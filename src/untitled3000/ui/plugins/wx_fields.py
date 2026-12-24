"""The plugin UI objects a context hands out and ``PluginUI`` keeps: status bar fields
(``ctx.status_field``) and text input hooks (``ctx.on_text_input``)
(``ui/plugins/wx_api.py`` re-exports them).
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from untitled3000 import api
from untitled3000.core.disposable import Disposable
from untitled3000.ui.plugins.wx_window import WxWindow, frame_of

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime


class _StatusField(api.StatusField):
    """A plugin's status bar field: one ``ui/extensions.StatusField`` per window, named
    ``plugin:<plugin>.<name>`` (never clashes with the subsystems' fields)."""

    def __init__(
        self,
        rt: PluginRuntime,
        name: str,
        *,
        width: int,
        order: int,
        collapse_when_empty: bool,
        on_click: Callable[[], None] | None,
        menu: Callable[[], Sequence[tuple[str, str]]] | None,
    ) -> None:
        self._rt = rt
        self._name = name
        self.key = f"plugin:{rt.name}.{name}"
        self._width = width
        self._order = order
        self._collapse = collapse_when_empty
        self._on_click = on_click
        self._menu = menu
        self._text = ""
        self._frames: list[tuple[MainFrame, Disposable]] = []
        self.disposed = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def text(self) -> str:
        return self._text

    def attach(self, frame: MainFrame) -> None:
        """Add the field to ``frame`` (every window at creation, later ones on install)."""
        from untitled3000.ui.extensions import StatusField

        if self.disposed or any(f is frame for f, _ in self._frames):
            return
        spec = StatusField(
            self.key,
            self._width,
            order=self._order,
            collapse_when_empty=self._collapse,
            on_click=(lambda _pos: self._clicked()) if self._on_click is not None else None,
            menu=self._entries if self._menu is not None else None,
        )
        d = frame.ext.add_status_field(spec)
        self._frames.append((frame, d))
        if self._text:
            frame.ext.status.set(self.key, self._text)

    def _clicked(self) -> None:
        if self._on_click is not None:
            self._rt.guard(f"status field {self._name} click", self._on_click)

    def _entries(self) -> list[tuple[str, str]]:
        if self._menu is None:
            return []
        got = self._rt.guard(f"status field {self._name} menu", self._menu) or []
        try:
            return [(str(label), str(cmd)) for label, cmd in got]
        except (TypeError, ValueError) as e:
            self._rt.host.report(self._rt.record, f"status field {self._name} menu", e)
            return []

    def set(self, text: str, *, window: api.Window | None = None) -> None:
        if not isinstance(text, str):
            raise TypeError(f"a status field's text is a str, not {type(text).__name__}")
        if self.disposed or self._rt.stopped:
            return
        target = None
        if window is not None:
            if not isinstance(window, WxWindow):
                raise TypeError("window must be an api.Window of this editor")
            target = frame_of(window)
        self._text = text
        self._frames = [(f, d) for f, d in self._frames if f]  # closed windows
        for frame, _d in self._frames:
            if target is None or frame is target:
                with contextlib.suppress(KeyError, RuntimeError):  # the field / window is gone
                    frame.ext.status.set(self.key, text)

    def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed = True
        self._rt.host.ui.remove_field(self)
        frames, self._frames = self._frames, []
        for frame, d in frames:
            if frame:
                d.dispose()


class _TextInputHook:
    """One ``ctx.on_text_input`` registration (kept in ``PluginUI.text_hooks``)."""

    __slots__ = ("fn", "rt", "when")

    def __init__(
        self,
        rt: PluginRuntime,
        fn: api.TextInputHandler,
        when: Callable[[Mapping[str, Any]], bool] | None,
    ) -> None:
        self.rt = rt
        self.fn = fn
        self.when = when

    def __call__(self, ed: EditorView, text: str) -> bool:
        """True: the plugin consumed ``text``."""
        if self.rt.stopped:
            return False
        result = self.rt.guard("text input handler", self.fn, api.TextInput(self.rt.view(ed), text))
        return result is True
