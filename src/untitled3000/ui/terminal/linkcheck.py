"""Ctrl+click links in the terminal output (docs/dev/terminal.md): the page asks for the
links of one line, the candidates (``services/terminal/links.py``) are mapped the way the
terminal sees files (WSL / container paths) and checked for existence off the GUI thread
(cached). Part of the terminal manager;
:class:`~untitled3000.ui.terminal.manager.TerminalManager` keeps ``page_links`` and
delegates here.

GUI thread only.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import TYPE_CHECKING

from untitled3000.core.async_bridge import run_async

if TYPE_CHECKING:
    from untitled3000.ui.terminal.manager import TerminalManager

LINK_CACHE_S = 10.0  # s a "this file exists" answer for terminal links is reused


class LinkChecker:
    """Answers the page's link requests for the terminals of manager ``m``."""

    def __init__(self, manager: TerminalManager) -> None:
        self.m = manager
        self._link_cache: dict[str, tuple[bool, float]] = {}  # path -> (is a file, when)

    def answer(self, tid: str, req: int, text: str) -> None:
        """The page asks for the file links of one (logical) line: candidates
        (``services/terminal/links.py``) mapped the way this terminal sees files, checked
        for existence off the GUI thread (cached :data:`LINK_CACHE_S`), answered with
        ``U3KT.links(id, req, [{start, end, path, line, col}])``."""
        t = self.m.terminals.get(tid)
        view = self.m.view
        if t is None or view is None or self.m.closed:
            return
        from untitled3000.services.terminal.links import find_links, host_paths

        matches = find_links(text)
        if not matches:
            view.call("links", tid, req, [])
            return
        from untitled3000.core.paths import PathMapper, PathNotMappable

        target = t.target
        mapper = target.mapper if target is not None else PathMapper()
        cwds: list[str] = []
        if target is not None:
            cwds.append(target.target_cwd)
            try:
                root = mapper.to_target(target.project_root)
            except PathNotMappable:
                root = None
            if root is not None and root not in cwds:
                cwds.append(root)
        compose = t.compose
        container = compose.paths if compose is not None else None
        container_cwd = compose.container_cwd if compose is not None else ""
        # a network share is only looked at when the terminal works on it itself
        trusted = [p for p in (t.root, t.folder) if p is not None]
        if target is not None:
            trusted += [target.project_root, target.cwd]
        cands = [
            (
                m,
                host_paths(
                    m.path,
                    mapper=mapper,
                    cwds=cwds,
                    container=container,
                    container_cwd=container_cwd,
                    trusted=trusted,
                ),
            )
            for m in matches
        ]
        now = time.monotonic()
        cache = self._link_cache
        unknown = sorted(
            {
                str(p)
                for _, paths in cands
                for p in paths
                if now - cache.get(str(p), (False, -1e9))[1] > LINK_CACHE_S
            }
        )

        def answer() -> None:
            if self.m.closed or self.m.view is None:
                return
            items = []
            for m, paths in cands:
                hit = next((str(p) for p in paths if cache.get(str(p), (False, 0))[0]), None)
                if hit is not None:
                    items.append(
                        {"start": m.start, "end": m.end, "path": hit, "line": m.line, "col": m.col}
                    )
            self.m.view.call("links", tid, req, items)

        if not unknown:
            answer()
            return

        def check() -> dict[str, bool]:
            return {p: os.path.isfile(p) for p in unknown}

        async def job() -> dict[str, bool]:
            return await asyncio.to_thread(check)

        def checked(found: dict[str, bool]) -> None:
            stamp = time.monotonic()
            for p, ok in found.items():
                cache[p] = (ok, stamp)
            if len(cache) > 2000:  # forget the oldest half
                for k in sorted(cache, key=lambda k: cache[k][1])[:1000]:
                    del cache[k]
            answer()

        run_async(self.m.app.runtime, self.m.dispatcher, job(), on_done=checked)
