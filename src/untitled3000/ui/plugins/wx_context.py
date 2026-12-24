"""The small API objects of a plugin's context: ``ctx.commands``, ``ctx.events``,
``ctx.settings``, ``ctx.log``, background tasks and the ``SystemExit`` containment
(``ui/plugins/wx_api.py`` re-exports them).
"""

from __future__ import annotations

import concurrent.futures
import copy
import sys
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

from untitled3000 import api
from untitled3000.core.commands import CommandContext as CoreContext
from untitled3000.core.disposable import Disposable
from untitled3000.ui.plugins.facade import expose

if TYPE_CHECKING:
    from untitled3000.ui.plugins.wx_runtime import PluginRuntime


# -- the rest of the context -----------------------------------------------------------------
class _Commands(api.Commands):
    def __init__(self, rt: PluginRuntime) -> None:
        self._rt = rt

    def execute(self, command_id: str, args: dict[str, Any] | None = None) -> bool:
        app = self._rt.host.app
        frame = app.active_window()
        if frame is not None:
            return frame.run_command(command_id, args, "api")
        return app.registry.execute(command_id, args, CoreContext(app=app))

    def exists(self, command_id: str) -> bool:
        return command_id in self._rt.host.app.registry

    def register(
        self,
        command_id: str,
        fn: Callable[..., Any],
        *,
        title: str | None = None,
        kind: api.CommandKind = "window",
        when: str | None = None,
        description: str | None = None,
    ) -> Disposable:
        d = self._rt.host.commands.register(
            self._rt.record,
            command_id,
            fn,
            title=title,
            kind=kind,
            when=when,
            description=description,
        )
        return self._rt.subscriptions.add(d)


class _Events(api.Events):
    def __init__(self, rt: PluginRuntime) -> None:
        self._rt = rt

    def on(self, name: str, handler: Callable[[api.Event], None]) -> Disposable:
        if name not in api.EVENTS:
            raise ValueError(f"unknown event {name!r} (one of {', '.join(api.EVENTS)})")
        d = self._rt.host.event_hub.add_handler(self._rt, name, handler)
        return self._rt.subscriptions.add(d)


class _Settings(api.Settings):
    def __init__(self, rt: PluginRuntime) -> None:
        self._rt = rt

    def get(self, key: str, default: Any = None, *, syntax: str | None = None) -> Any:
        return self._rt.host.app.settings.get(key, default, syntax=syntax)

    def get_own(self, key: str, default: Any = None) -> Any:
        return self._rt.host.app.settings.get(f"{self._rt.name}.{key}", default)

    # -- API 1.3: writing
    def set(self, key: str, value: Any, *, scope: api.SettingScope = "user") -> api.Pending[None]:
        from untitled3000.ui.plugins.host_services import write_setting

        return expose(write_setting(self._rt, key, value, scope=scope, remove=False))

    def unset(self, key: str, *, scope: api.SettingScope = "user") -> api.Pending[None]:
        from untitled3000.ui.plugins.host_services import write_setting

        return expose(write_setting(self._rt, key, None, scope=scope, remove=True))

    def inspect(self, key: str) -> api.SettingLayers:
        from untitled3000.ui.plugins.host_services import setting_target

        full = setting_target(self._rt, key).key  # TypeError / ValueError
        settings = self._rt.host.app.settings
        layers = settings.layer_values(full)
        return api.SettingLayers(
            full,
            value=copy.deepcopy(settings.get(full)),
            default=layers.get("default"),
            user=layers.get("user"),
            project=layers.get("project"),
            has_default="default" in layers,
            has_user="user" in layers,
            has_project="project" in layers,
        )

    # -- API 1.6: the settings schema
    def schema(self) -> list[api.SettingInfo]:
        from untitled3000.ui.plugins.host_services import setting_infos

        return setting_infos(self._rt)


def _no_exit(e: BaseException) -> BaseException:
    """A plugin's ``SystemExit`` as an ordinary error (it must not end the editor)."""
    if isinstance(e, SystemExit):
        err = RuntimeError(f"the plugin called sys.exit({e.code!r}); ignored")
        err.__traceback__ = e.__traceback__
        return err
    return e


async def _contained[T](coro: Coroutine[Any, Any, T]) -> T:
    """``coro`` with a ``SystemExit`` turned into an error: it would stop the editor's
    async runtime (the loop thread)."""
    try:
        return await coro
    except SystemExit as e:
        raise _no_exit(e) from None


class _Logger(api.Logger):
    def __init__(self, rt: PluginRuntime) -> None:
        self._rt = rt

    def _w(self, level: str, message: str, exc: BaseException | None = None) -> None:
        self._rt.host.log.write(self._rt.name, level, str(message), exc)

    def debug(self, message: str) -> None:
        self._w("debug", message)

    def info(self, message: str) -> None:
        self._w("info", message)

    def warning(self, message: str) -> None:
        self._w("warning", message)

    def error(self, message: str) -> None:
        self._w("error", message)

    def exception(self, message: str) -> None:
        self._w("error", message, sys.exc_info()[1])


class _Task(api.Task):
    def __init__(self, fut: concurrent.futures.Future[Any]) -> None:
        self.fut = fut
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True
        self.fut.cancel()

    @property
    def done(self) -> bool:
        return self.fut.done()
