"""Outline providers (Plugin API 1.9.0) — re-exported by ``untitled3000.api``; see
:meth:`untitled3000.api.PluginContext.outline_provider`."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "OUTLINE_KINDS",
    "OUTLINE_VISIBILITIES",
    "OutlineItem",
    "OutlineProvider",
    "OutlineSource",
]

OUTLINE_KINDS: tuple[str, ...] = (
    "module",
    "namespace",
    "package",
    "class",
    "interface",
    "trait",
    "enum",
    "enum_member",
    "struct",
    "method",
    "constructor",
    "function",
    "property",
    "field",
    "variable",
    "constant",
    "event",
    "type_parameter",
    "key",
    "string",
    "array",
    "object",
)
"""The kinds an :class:`OutlineItem` may have (the badge in the Outline pane follows
them). ``"trait"`` is shown like an ``"interface"``. Added in API 1.9.0."""

OUTLINE_VISIBILITIES: tuple[str, ...] = ("", "public", "protected", "private")
"""The visibilities of an :class:`OutlineItem` (``""``: unknown or not applicable)."""


@dataclass(frozen=True, slots=True)
class OutlineSource:
    """What an outline provider gets: the ``text`` of the tab (a copy, safe to keep), its
    ``syntax`` id and its ``path`` (None for an unsaved tab). Added in API 1.9.0."""

    text: str
    syntax: str
    path: Path | None = None


@dataclass(frozen=True, slots=True)
class OutlineItem:
    """One entry of an outline. Offsets are **character** offsets into
    :attr:`OutlineSource.text` (like :class:`Region`): ``start`` / ``end`` span the whole
    definition (body included — the Outline pane follows the caret by them),
    ``name_start`` / ``name_end`` the name (where a click lands). ``detail`` is shown
    after the name when it starts with ``(`` (a signature), ``": "`` (a type) or
    ``" = "`` (a value), e.g. ``"(int $a, int $b): int"``. ``visibility`` is one of
    :data:`OUTLINE_VISIBILITIES` (a coloured dot on the kind badge); ``children`` nest.
    An unknown ``kind`` or ``visibility`` raises ``ValueError`` when the item is built.
    Added in API 1.9.0."""

    name: str
    kind: str
    start: int
    end: int
    name_start: int
    name_end: int
    detail: str = ""
    visibility: str = ""
    children: Sequence[OutlineItem] = ()

    def __post_init__(self) -> None:
        if self.kind not in OUTLINE_KINDS:
            raise ValueError(f"unknown outline kind {self.kind!r} (see api.OUTLINE_KINDS)")
        if self.visibility not in OUTLINE_VISIBILITIES:
            raise ValueError(
                f"unknown outline visibility {self.visibility!r} (see api.OUTLINE_VISIBILITIES)"
            )


type OutlineProvider = Callable[[OutlineSource], Sequence[OutlineItem] | None]
"""``provider(source) -> [OutlineItem, …] | None`` — a plain function, called in a
**worker thread**: it must not call the plugin API (or touch the UI)."""
