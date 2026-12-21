"""The plugins' hover / definition (API 1.2.0) and completion (API 1.3.0) providers on the
host's side (``host.provider_hub``): registering them, picking those for a tab, running
them and noting their trouble in the Plugins log. The registry and the run live in
``ui/plugins/providers.py``; nothing of it is created or imported until a plugin
registers a provider."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from untitled3000.core.disposable import Disposable
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.plugins.host import PluginHost
    from untitled3000.ui.plugins.providers import (
        Answer,
        Kind,
        ProviderEntry,
        ProviderRegistry,
        ProviderRun,
    )
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime


class PluginProviders:
    """The providers of every plugin (one per host)."""

    def __init__(self, host: PluginHost) -> None:
        self.host = host
        self._registry: ProviderRegistry | None = None

    @property
    def registry(self) -> ProviderRegistry:
        """The registered providers (created on first use: no cost without them)."""
        if self._registry is None:
            from untitled3000.ui.plugins.providers import ProviderRegistry

            self._registry = ProviderRegistry(self._changed)
        return self._registry

    def add(
        self,
        rt: PluginRuntime,
        kind: Kind,
        fn: Any,
        *,
        syntaxes: Any,
        globs: Any,
        timeout: Any,
        trigger_characters: Any = (),
        fallback: Any = False,
    ) -> Disposable:
        """``ctx.hover_provider`` / ``ctx.definition_provider`` /
        ``ctx.completion_provider``: validate and register."""
        label = rt.record.title if getattr(rt, "record", None) is not None else rt.name
        return self.registry.add(
            rt,
            kind,
            fn,
            syntaxes=syntaxes,
            globs=globs,
            timeout=timeout,
            label=label,
            trigger_characters=trigger_characters,
            fallback=fallback,
        )

    def _changed(self, kind: Kind) -> None:
        """Hover providers came or went: the windows decide again which tabs watch the
        mouse (coalesced: a plugin usually registers several at once)."""
        if kind != "hover":
            return
        app = self.host.app

        def resync() -> None:
            for frame in list(getattr(app, "windows", ())):
                if frame:
                    frame.lsp.plugin_hover_changed()

        app.dispatcher.post_latest(("plugins", "hover-providers"), resync)

    def entries(self, kind: Kind, ed: EditorView, root: Path | None) -> list[ProviderEntry]:
        """The providers of ``kind`` for the tab ``ed`` in a window whose project is
        ``root`` (``[]`` at once when no plugin registered one)."""
        if self._registry is None or not self._registry.entries:
            return []
        return self._registry.matching(
            kind,
            syntax=ed.buffer.syntax,
            path=ed.buffer.path,
            root=root,
            case_sensitive=os.name != "nt",
        )

    def run(
        self,
        entries: list[ProviderEntry],
        ed: EditorView,
        pos: int,
        on_done: Callable[[list[Answer]], None],
        on_answer: Callable[[Answer], None] | None = None,
    ) -> ProviderRun:
        """A run (not started) asking ``entries`` about character offset ``pos`` of ``ed``;
        skipped and slow providers are noted in the Plugins log (never in the window) —
        a completion provider's once per kind of trouble (it is asked as the user types)."""
        from untitled3000.ui.plugins.providers import ProviderRun

        app = self.host.app
        return ProviderRun(
            entries,
            lambda e: e.fn(e.runtime.view(ed), pos),
            runtime=app.runtime,
            dispatcher=app.dispatcher,
            on_done=on_done,
            on_skip=self._skipped,
            on_slow=self._slow,
            on_answer=on_answer,
        )

    @staticmethod
    def _first_time(e: ProviderEntry, key: str) -> bool:
        """Log this trouble? Always for hovers / definitions (asked on demand), once per
        kind of trouble for a completion provider."""
        if e.kind != "completion":
            return True
        if key in e.logged:
            return False
        e.logged.add(key)
        return True

    def note(self, e: ProviderEntry, key: str, message: str) -> None:
        """A warning about provider ``e`` in the Plugins log (completion: once per
        ``key``)."""
        if self._first_time(e, key):
            self.host.log.write(e.plugin, "warning", f"{e.kind} provider: {message}")

    def _skipped(self, e: ProviderEntry, why: str, exc: BaseException | None) -> None:
        if exc is not None:
            key = type(exc).__name__
        else:
            key = "timeout" if why.startswith("timed out") else "result"
        if not self._first_time(e, key):
            return
        level = "error" if exc is not None else "warning"
        once = " (logged once)" if e.kind == "completion" else ""
        self.host.log.write(e.plugin, level, f"{e.kind} provider skipped{once}: {why}", exc)

    def _slow(self, e: ProviderEntry, ms: float) -> None:
        if not self._first_time(e, "slow"):
            return
        self.host.log.write(
            e.plugin,
            "warning",
            f"{e.kind} provider took {ms:.0f} ms on the GUI thread — return an awaitable "
            "(a coroutine) for slow work",
        )
