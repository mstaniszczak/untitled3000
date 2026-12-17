"""External formatters (``format.formatters``: the user's and the language packs', API
1.8.0) in the editor: ``host.formatters``.

* :meth:`PluginFormatters.for_syntax` — the enabled formatters of a language (or of the
  language it extends), from the settings (packs add theirs through the ``plugins`` layer);
* :meth:`PluginFormatters.save_entries` — the ``on_save`` ones as save participants (run
  with the plugins' ones, ordered by ``plugins.save_order`` / ``order``, the pack's name
  standing for the plugin);
* :meth:`PluginFormatters.format_view` — **Format: Format File** for one tab.

A formatter runs on the editor's asyncio loop (``services/formatting.py``); its result comes
back through the dispatcher. :attr:`PluginFormatters.running` counts the runs per plugin, so
an update / uninstall can wait for them (R7).
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core import bundled
from untitled3000.core.async_bridge import run_async
from untitled3000.core.language_packs import FormatterContribution, parse_formatter_setting
from untitled3000.core.pack_tools import PACK_FORMATTERS, os_key
from untitled3000.core.save_participants import ParticipantSpec, save_limits
from untitled3000.core.syntax import REGISTRY
from untitled3000.services.formatting import FormatFailed, FormatterMissing, run_formatter

if TYPE_CHECKING:
    from untitled3000 import api
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.plugins.host import PluginHost
    from untitled3000.ui.plugins.save_run import WillSaveEntry

log = logging.getLogger(__name__)


class _FormatterRuntime:
    """What a save run needs of a participant's runtime (a formatter has no plugin code)."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.stopped = False

    def view(self, ed: EditorView) -> Any:
        return None


class PluginFormatters:
    def __init__(self, host: PluginHost) -> None:
        self.host = host
        self.running: Counter[str] = Counter()  # plugin (or formatter) name → runs
        self._tasks: dict[str, set[asyncio.Task[Any]]] = {}  # the runs, for cancel()
        self._missing: set[str] = set()  # programs reported missing this session
        self._seq = itertools.count(1 << 30)  # after every plugin participant

    # -- which ------------------------------------------------------------------------------
    def all(self) -> list[FormatterContribution]:
        raw = self.host.app.settings.get("format.formatters") or {}
        if not isinstance(raw, dict):
            return []
        out: list[FormatterContribution] = []
        for name, obj in raw.items():
            problems: list[str] = []
            f = parse_formatter_setting(str(name), obj, problems, [])
            if problems:
                log.debug("format.formatters.%s skipped: %s", name, "; ".join(problems))
            elif f is not None:
                out.append(f)
        return out

    def for_syntax(self, syntax: str) -> list[FormatterContribution]:
        family = REGISTRY.family(syntax)
        return [f for f in self.all() if f.enabled and any(x in f.languages for x in family)]

    def owner(self, fmt: FormatterContribution) -> str:
        """The plugin a formatter belongs to (its own name for the user's)."""
        pack = PACK_FORMATTERS.get(fmt.name)
        return pack.plugin if pack is not None else fmt.name

    # -- running ----------------------------------------------------------------------------
    def _tools(self, fmt: FormatterContribution) -> dict[str, str]:
        pack = PACK_FORMATTERS.get(fmt.name)
        if pack is not None:
            p = pack.paths
            tools = {"node": p.node, "python": p.python, "plugin_dir": p.plugin_dir}
            if p.plugin_python and p.plugin_bin:
                tools |= {"plugin_python": p.plugin_python, "plugin_bin": p.plugin_bin}
            return tools
        node, python = bundled.program("node"), bundled.program("python")
        return {
            "node": node[0] if node else "node",
            "python": python[0] if python else sys.executable,
        }

    async def run(
        self, fmt: FormatterContribution, text: str, path: Path, project_root: Path | None
    ) -> str:
        """The formatted text (``FormatFailed`` with a user-facing message otherwise)."""
        pack = PACK_FORMATTERS.get(fmt.name)
        app = self.host.app
        trusted = app.trust.is_trusted(project_root or path.parent)
        title = fmt.title or fmt.name
        if fmt.trusted_only and not trusted:  # "trusted_only": false only in user settings
            raise FormatFailed(f"{title} runs only in a trusted folder")
        argv = fmt.command.for_os(os_key())
        if not argv:
            raise FormatFailed(f"{title}: no command for this system")
        limits = save_limits(app.settings.get("plugins.save_participant_timeout_ms"), None, None)
        timeout = fmt.timeout_ms / 1000 if fmt.timeout_ms else limits.timeout_s
        owner = self.owner(fmt)
        self.running[owner] += 1
        task = asyncio.current_task()
        if task is not None:
            self._tasks.setdefault(owner, set()).add(task)
        try:
            return await run_formatter(
                fmt,
                argv,
                text,
                path=path,
                project_root=project_root,
                trusted=trusted,
                timeout_s=timeout,
                tools=self._tools(fmt),
                project_dirs=pack.spec.command.project_dirs if pack is not None else (),
                install_hint=pack.spec.install_hint if pack is not None else "",
            )
        finally:
            self.running[owner] -= 1
            if self.running[owner] <= 0:
                del self.running[owner]
            if task is not None:
                self._tasks.get(owner, set()).discard(task)

    def cancel(self, plugin: str) -> None:
        """Cancel the running formatter runs of ``plugin`` (its pack is being removed or
        updated): their process trees are killed, a save goes on without their result."""
        tasks = list(self._tasks.get(plugin, ()))
        if tasks:
            self.host.app.runtime.call_soon(lambda: [t.cancel() for t in tasks])

    # -- on save ----------------------------------------------------------------------------
    def save_entries(self, syntax: str) -> list[WillSaveEntry]:
        settings = self.host.app.settings
        if not settings.get("format.on_save", True, syntax=syntax):
            return []
        from untitled3000.ui.plugins.save_run import WillSaveEntry

        out: list[WillSaveEntry] = []
        for fmt in self.for_syntax(syntax):
            if not fmt.on_save:
                continue
            owner = self.owner(fmt)
            spec = ParticipantSpec(owner, fmt.order, None, next(self._seq))
            timeout = fmt.timeout_ms / 1000 if fmt.timeout_ms else None
            rt: Any = _FormatterRuntime(owner)
            out.append(WillSaveEntry(rt, self._participant(fmt), spec, timeout))
        return out

    def _participant(self, fmt: FormatterContribution) -> Callable[[api.WillSave], Any]:
        async def run(ws: api.WillSave) -> str | None:
            try:
                return await self.run(fmt, ws.text, ws.path, ws.project_root)
            except FormatterMissing as e:
                if e.program in self._missing:
                    return None  # told once per session; the save goes on
                self._missing.add(e.program)
                raise

        return run

    # -- Format: Format File ----------------------------------------------------------------
    def format_view(
        self,
        view: EditorView,
        fmt: FormatterContribution,
        project_root: Path | None,
        on_done: Callable[[str], None],
    ) -> None:
        """Run ``fmt`` on the tab's text in the background; the result replaces the text as
        one minimal undo step unless the user typed meanwhile. ``on_done(message)``."""
        path = view.buffer.path
        if path is None:
            on_done("Format: save the file first (the formatter needs its name)")
            return
        before, counter = view.get_text(), view.change_counter
        title = fmt.title or fmt.name

        def done(text: str) -> None:
            if not view or view.change_counter != counter:
                on_done(f"{title}: the text changed meanwhile, not applied")
                return
            from untitled3000.core.minimal_edit import match_line_endings

            if text != before:
                view.replace_all_text(match_line_endings(before, text))
            on_done(f"Formatted with {title}")

        def failed(exc: BaseException) -> None:
            on_done(str(exc.args[0]) if exc.args else f"{title} failed")

        app = self.host.app
        run_async(
            app.runtime,
            app.dispatcher,
            self.run(fmt, before, path, project_root),
            on_done=done,
            on_error=failed,
        )
