"""The plugins' save participants (``ctx.on_will_save``, API 1.1.0) on the host's side
(``host.saves``): registering them, picking those for a file in run order, the time
limits from the settings and a :class:`~.save_run.SaveRun` for one save (``ui/documents.py``
starts it)."""

from __future__ import annotations

import itertools
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.disposable import Disposable

if TYPE_CHECKING:
    from untitled3000 import api
    from untitled3000.api import SaveReason
    from untitled3000.core.save_participants import SaveLimits
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.plugins.host import PluginHost
    from untitled3000.ui.plugins.save_run import SaveRun, Skipped, WillSaveEntry
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime


class PluginSaves:
    """The save participants of every plugin (one per host)."""

    def __init__(self, host: PluginHost) -> None:
        self.host = host
        self._will_save: list[WillSaveEntry] = []
        self._will_save_seq = itertools.count()

    def add(
        self,
        rt: PluginRuntime,
        fn: Callable[[api.WillSave], Any],
        *,
        order: int,
        languages: Any,
        timeout: float | None,
        keyword: str = "syntaxes",
    ) -> Disposable:
        """``ctx.on_will_save``: validate and register a participant (``keyword``: the name the
        plugin used for the syntax list, for the error message)."""
        if not callable(fn):
            raise TypeError("a save participant must be a function")
        if isinstance(order, bool) or not isinstance(order, int):
            raise TypeError(f"order must be an int, not {type(order).__name__}")
        langs: tuple[str, ...] | None = None
        if languages is not None:
            if isinstance(languages, str) or not all(isinstance(x, str) for x in languages):
                raise TypeError(f'{keyword} must be a list of syntax ids, e.g. ["python"]')
            langs = tuple(languages)
        if timeout is not None and (
            isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0
        ):
            raise ValueError("timeout must be a positive number of seconds (or None)")
        from untitled3000.core.save_participants import ParticipantSpec
        from untitled3000.ui.plugins.save_run import WillSaveEntry

        spec = ParticipantSpec(rt.name, order, langs, next(self._will_save_seq))
        entry = WillSaveEntry(rt, fn, spec, float(timeout) if timeout is not None else None)
        self._will_save.append(entry)

        def remove() -> None:
            if entry in self._will_save:
                self._will_save.remove(entry)

        return Disposable(remove)

    def participants(self, syntax: str) -> list[WillSaveEntry]:
        """The participants for a file of ``syntax``, in run order (cheap when none): the
        plugins' and the ``on_save`` formatters (``format.formatters``, API 1.8.0)."""
        formatters = self.host.formatters.save_entries(syntax)
        if not self._will_save and not formatters:
            return []
        from untitled3000.core.save_participants import parse_save_order, run_order

        live = [e for e in self._will_save if e.alive] + formatters
        order = parse_save_order(self.host.app.settings.get("plugins.save_order"))
        return run_order(live, lambda e: e.spec, syntax, order)

    def limits(self) -> SaveLimits:
        from untitled3000.core.save_participants import save_limits

        get = self.host.app.settings.get
        return save_limits(
            get("plugins.save_participant_timeout_ms"),
            get("plugins.save_budget_ms"),
            get("plugins.save_close_budget_ms"),
        )

    def will_save(
        self,
        ed: EditorView,
        *,
        path: Path,
        reason: SaveReason,
        project_root: Path | None,
        on_done: Callable[[str], None],
        closing: bool = False,
        syntax: str | None = None,
    ) -> SaveRun | None:
        """A :class:`SaveRun` (not started) for saving ``ed`` to ``path``; None when no
        participant applies — the save then goes on exactly as without plugins.
        ``closing``: the save must finish before the editor goes on: the close budget.
        ``syntax``: the file's syntax when it differs from the view's (a first save)."""
        syntax = syntax or ed.buffer.syntax
        entries = self.participants(syntax)
        if not entries:
            return None
        from untitled3000.api import WillSave
        from untitled3000.ui.plugins.save_run import SaveRun

        limits = self.limits()

        def make_save(entry: WillSaveEntry, text: str) -> api.WillSave:
            return WillSave(entry.runtime.view(ed), path, text, syntax, reason, project_root)

        budget = min(limits.close_budget_s, limits.budget_s) if closing else limits.budget_s
        app = self.host.app
        return SaveRun(
            entries,
            make_save,
            runtime=app.runtime,
            dispatcher=app.dispatcher,
            default_timeout_s=limits.timeout_s,
            budget_s=budget,
            on_done=on_done,
            on_skip=self._skipped,
        )

    def _skipped(self, entry: WillSaveEntry, skipped: Skipped) -> None:
        level = "error" if skipped.exc is not None else "warning"
        self.host.log.write(
            entry.plugin, level, f"save participant skipped: {skipped.why}", skipped.exc
        )
