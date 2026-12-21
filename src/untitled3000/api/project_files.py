"""A snapshot of a project's file index (Plugin API 1.9.0) — re-exported by
``untitled3000.api``; see :meth:`untitled3000.api.PluginContext.project_files`."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

__all__ = ["ProjectFiles"]


@dataclass(frozen=True, slots=True)
class ProjectFiles:
    """The files of a project folder as the editor's own index knows them (the one behind
    *Goto Anything*). ``paths`` are relative to ``root``, with ``/`` on every system; the
    tuple is the index's own, never copied — and immutable, so it may be handed to a
    worker thread. ``version`` changes whenever the set of files does; ``ready`` is False
    while the first scan still runs (``paths`` is partial or empty then). Files the
    project ignores (``.gitignore``, the project's ``exclude``) are not in it, so
    ``vendor/`` or ``node_modules`` usually are not. Added in API 1.9.0."""

    root: Path
    paths: tuple[str, ...]
    version: int
    ready: bool
