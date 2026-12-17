"""The plugins' commands in the editor's registry (``host.commands``): a manifest's
commands as *stubs* until the plugin runs (the first run activates it), the
implementations ``ctx.commands.register`` gives them, commands a plugin adds at run time,
and calling a plugin command with the arguments bound to its signature."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from untitled3000.core.commands import CommandArgsError, CommandContext, CommandInfo
from untitled3000.core.disposable import Disposable, DisposableGroup

if TYPE_CHECKING:
    from untitled3000 import api
    from untitled3000.ui.plugins.host import PluginHost
    from untitled3000.ui.plugins.records import PluginRecord

log = logging.getLogger(__name__)


class PluginCommands:
    """The commands of every plugin (one per host)."""

    def __init__(self, host: PluginHost) -> None:
        self.host = host

    # == contributed (manifest) commands =========================================================
    def contribute(self, rec: PluginRecord) -> None:
        assert rec.manifest is not None
        reg = self.host.app.registry
        group = DisposableGroup()
        for c in rec.manifest.commands:
            if c.id in reg:
                self.host.log.write(rec.name, "error", f"command {c.id} already exists — skipped")
                continue
            group.add(
                reg.register(
                    CommandInfo(
                        c.id,
                        self._stub(rec.name, c.id),
                        c.title,
                        c.kind,
                        c.when,
                        owner=rec.owner,
                        description=c.description,
                    )
                )
            )
            for old in c.aliases:  # API 1.8.0: an editor command it replaces
                handle = reg.alias(old, c.id)
                if handle is None:
                    log.debug("plugin %s: command alias %s unused (the id exists)", rec.name, old)
                else:
                    group.add(handle)
        self.host.languages.contribute(rec, group)  # language packs (API 1.8.0)
        rec.contributions = group
        rec.contributed = True
        self.host.hooks.contributed(rec)

    def uncontribute(self, rec: PluginRecord) -> None:
        rec.contributions.dispose()
        rec.contributions = DisposableGroup()
        rec.contributed = False
        self.host.hooks.uncontributed(rec)

    def _stub(self, name: str, command_id: str) -> Callable[..., None]:
        def run_plugin_command(ctx: CommandContext, **args: Any) -> None:
            self._run_contributed(name, command_id, ctx, args)

        return run_plugin_command

    def _run_contributed(
        self, name: str, command_id: str, ctx: CommandContext, args: dict[str, Any]
    ) -> None:
        host = self.host
        rec = host.records.get(name)
        if rec is None:
            return
        if rec.state == "env_missing":
            host.envs.notice_missing(rec)
            return
        if rec.state != "active":
            if rec.state == "failed":
                host._notice(f"Plugin {rec.title} failed to start — see Plugins: Show Log")
                return
            if not host.activate(name, f"on_command:{command_id}"):
                return
        fn = rec.impls.get(command_id)
        if fn is None:
            host.report(rec, f"{command_id}: the plugin did not register this command")
            return
        self._call(rec, command_id, fn, ctx, args)

    def _call(
        self,
        rec: PluginRecord,
        command_id: str,
        fn: Callable[..., Any],
        ctx: CommandContext,
        args: dict[str, Any],
    ) -> None:
        rt = rec.runtime
        if rt is None:
            self.host._notice(f"Plugin {rec.title} is not running")
            return
        api_ctx = rt.command_context(ctx)
        try:
            bound = inspect.signature(fn).bind(api_ctx, **args)
        except TypeError as e:
            raise CommandArgsError(f"{command_id}: {e}") from None
        rt.guard(f"command {command_id}", lambda: fn(*bound.args, **bound.kwargs))

    # == ctx.commands.register ===================================================================
    def register(
        self,
        rec: PluginRecord,
        command_id: str,
        fn: Callable[..., Any],
        *,
        title: str | None,
        kind: api.CommandKind,
        when: str | None,
        description: str | None,
    ) -> Disposable:
        """``ctx.commands.register``: a manifest command gets its implementation, any other
        id becomes a new command owned by the plugin."""
        if not callable(fn):
            raise TypeError("a command must be a function")
        if rec.manifest is not None and any(c.id == command_id for c in rec.manifest.commands):
            rec.impls[command_id] = fn

            def drop() -> None:
                if rec.impls.get(command_id) is fn:
                    del rec.impls[command_id]

            return Disposable(drop)
        registry = self.host.app.registry
        if command_id in registry:
            raise ValueError(f"command {command_id!r} already exists")

        def run_plugin_command(ctx: CommandContext, **args: Any) -> None:
            self._call(rec, command_id, fn, ctx, args)

        return registry.register(
            CommandInfo(
                command_id,
                run_plugin_command,
                title,
                kind,
                when,
                owner=rec.owner,
                description=description or inspect.getdoc(fn) or None,
            )
        )
