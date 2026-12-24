"""Plugin tab toolbars (``ctx.tab_toolbar``, Plugin API 1.2.0): the plugin's side.

:class:`PluginTabToolbar` is both the ``api.TabToolbar`` the plugin gets and the entry
``app.tab_toolbars`` (``ui/editor/toolbar_registry.py``) shows in matching tabs
(``ui/editor/tab_toolbar.py``): it checks the items when registered, keeps the values set
per tab (``set_value``; dropped when the tab's buffer closes) and calls the plugin's
``choices`` / ``checked`` / ``on_change`` behind ``rt.guard`` (an exception goes to the
Plugins log; ``choices`` then shows nothing, ``checked`` False).

No wx here: the panels are reached through ``attach_panel``.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000 import api
from untitled3000.core.disposable import Disposable
from untitled3000.core.previews import valid_provider_id
from untitled3000.core.providers import make_selector
from untitled3000.core.when import compile_when

if TYPE_CHECKING:
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime

ITEM_TYPES = (api.ToolbarButton, api.ToolbarChoice, api.ToolbarLabel, api.ToolbarToggle)
ICON_SUFFIXES = (".png", ".svg")


class Panel:
    """What the toolbar needs of a panel (``TabToolbarPanel``)."""

    page: Any

    def refresh(self) -> None: ...

    def refresh_item(self, item_id: str) -> None: ...


def _check_items(rt: PluginRuntime, items: Any) -> tuple[tuple[Any, ...], dict[str, Path]]:
    if isinstance(items, str | bytes) or not isinstance(items, Sequence):
        raise TypeError("items must be a list of ToolbarButton / ToolbarChoice / … items")
    if not items:
        raise ValueError("a tab toolbar needs items")
    seen: set[str] = set()
    icons: dict[str, Path] = {}
    taken: list[Any] = []
    for item in items:
        if not isinstance(item, ITEM_TYPES):
            raise TypeError(f"not a toolbar item: {item!r}")
        if not valid_provider_id(item.id):
            raise ValueError(f"item id {item.id!r}: use lower case letters, digits and _")
        if item.id in seen:
            raise ValueError(f"item id {item.id!r} is used twice")
        seen.add(item.id)
        if isinstance(item, api.ToolbarButton | api.ToolbarToggle):
            if not isinstance(item.label, str):
                raise TypeError(f"{item.id}: label must be a str")
            if not isinstance(item.command, str) or not item.command:
                raise TypeError(f"{item.id}: command must be a command id")
            if item.args is not None and not isinstance(item.args, Mapping):
                raise TypeError(f"{item.id}: args must be a dict")
            if item.args is not None:  # our own copy: the plugin may change its dict later
                item = dataclasses.replace(item, args=dict(item.args))
        if isinstance(item, api.ToolbarButton):
            if item.when is not None:
                compile_when(item.when)  # WhenError (a ValueError) for a bad clause
            if item.icon is not None:
                icons[item.id] = _icon_path(rt.path, item.id, item.icon)
        elif isinstance(item, api.ToolbarToggle):
            if not callable(item.checked):
                raise TypeError(f"{item.id}: checked must be a function checked(view)")
        elif isinstance(item, api.ToolbarChoice):
            if not callable(item.on_change):
                raise TypeError(f"{item.id}: on_change must be a function on_change(view, value)")
            choices = item.choices
            if not callable(choices) and (
                isinstance(choices, str)
                or not isinstance(choices, Sequence)
                or not all(isinstance(c, str) for c in choices)
            ):
                raise TypeError(f"{item.id}: choices must be a list of str or a function")
            if item.width is not None and (
                isinstance(item.width, bool) or not isinstance(item.width, int) or item.width <= 0
            ):
                raise ValueError(f"{item.id}: width must be a positive int")
        elif not isinstance(item.text, str):
            raise TypeError(f"{item.id}: text must be a str")
        taken.append(item)
    return tuple(taken), icons


def _icon_path(root: Path, item_id: str, icon: Any) -> Path:
    if not isinstance(icon, str) or not icon:
        raise TypeError(f"{item_id}: icon must be a path relative to the plugin folder")
    rel = icon.replace("\\", "/")
    if rel.startswith("/") or ".." in rel.split("/") or ":" in rel:
        raise ValueError(f"{item_id}: icon {icon!r} must be inside the plugin folder")
    path = root / rel
    if path.suffix.lower() not in ICON_SUFFIXES:
        raise ValueError(f"{item_id}: icon {icon!r} must be a .png or .svg file")
    if not path.is_file():
        raise ValueError(f"{item_id}: icon {icon!r} does not exist")
    return path


class PluginTabToolbar(api.TabToolbar):
    def __init__(
        self,
        rt: PluginRuntime,
        toolbar_id: Any,
        *,
        syntaxes: Any,
        globs: Any,
        items: Any,
    ) -> None:
        if not valid_provider_id(toolbar_id):
            raise ValueError(f"toolbar id {toolbar_id!r}: use lower case letters, digits and _")
        self.rt = rt
        self.key = f"{rt.name}.{toolbar_id}"
        self.plugin = rt.name
        self.seq = 0
        self.selector = make_selector(syntaxes, globs)
        self.items, self._icons = _check_items(rt, items)
        self._by_id = {item.id: item for item in self.items}
        self.values: dict[tuple[int, str], Any] = {}  # (buffer id, item id) -> value
        self.panels: list[Panel] = []
        self.registration: Disposable | None = None
        self.disposed = False

    @property
    def alive(self) -> bool:
        return not self.disposed and not self.rt.stopped

    # -- api.TabToolbar ------------------------------------------------------------------------
    @property
    def id(self) -> str:
        return self.key

    def update(self, view: api.View | None = None) -> None:
        ed = _editor(view) if view is not None else None
        for panel in self._live():
            if ed is None or panel.page.view is ed:
                self.forget_toggles(panel.page.view)
                panel.refresh()

    def set_value(self, view: api.View, item_id: str, value: Any) -> None:
        item = self._by_id.get(item_id)
        if item is None:
            raise ValueError(f"no item {item_id!r} in tab toolbar {self.key!r}")
        if isinstance(item, api.ToolbarToggle):
            if not isinstance(value, bool):
                raise TypeError(f"{item_id}: a toggle's value is a bool")
        elif not isinstance(value, str):
            raise TypeError(f"{item_id}: the value is a str")
        ed = _editor(view)
        self.values[(ed.buffer.id, item_id)] = value
        for panel in self._live():
            if panel.page.view is ed:
                panel.refresh_item(item_id)

    def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed = True
        if self.registration is not None:
            self.registration.dispose()

    # -- what the panels ask -------------------------------------------------------------------
    def attach_panel(self, panel: Panel) -> Callable[[], None]:
        self.panels.append(panel)

        def detach() -> None:
            if panel in self.panels:
                self.panels.remove(panel)

        return detach

    def _live(self) -> list[Panel]:
        self.panels = [p for p in self.panels if p]
        return list(self.panels)

    def value(self, ed: Any, item_id: str) -> Any:
        return self.values.get((ed.buffer.id, item_id))

    def icon(self, item: Any) -> Path | None:
        return self._icons.get(item.id)

    def choices(self, item: api.ToolbarChoice, ed: Any) -> list[str]:
        if not callable(item.choices):
            return list(item.choices)
        got = self.rt.guard(f"{self.key} {item.id} choices", item.choices, self.rt.view(ed))
        if isinstance(got, str) or not isinstance(got, Sequence):
            return []
        return [c for c in got if isinstance(c, str)]

    def checked(self, item: api.ToolbarToggle, ed: Any) -> bool:
        got = self.rt.guard(f"{self.key} {item.id} checked", item.checked, self.rt.view(ed))
        return got is True

    def changed(self, item: api.ToolbarChoice, ed: Any, value: str) -> None:
        self.values[(ed.buffer.id, item.id)] = value
        self.rt.guard(f"{self.key} {item.id} on_change", item.on_change, self.rt.view(ed), value)

    def forget_toggles(self, ed: Any) -> None:
        """A toggle's state set with ``set_value`` lasts until ``checked`` is read again."""
        for item in self.items:
            if isinstance(item, api.ToolbarToggle):
                self.values.pop((ed.buffer.id, item.id), None)

    def forget(self, buffer_id: int) -> None:
        for key in [k for k in self.values if k[0] == buffer_id]:
            del self.values[key]


def _editor(view: Any) -> Any:
    from untitled3000.ui.plugins.wx_view import WxView, widget_of

    if not isinstance(view, WxView):
        raise TypeError("view must be an api.View of this editor")
    return widget_of(view)
