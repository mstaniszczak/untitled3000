"""Central command registry ("everything is a command").

Commands are plain functions ``fn(ctx, **args)`` registered under a dotted id
(``area.verb_object``). Args must be JSON-serialisable so keymaps, menus, the palette and
plugins can all invoke commands the same way: ``{"command": "...", "args": {...}}``.

Kinds:
* ``application`` — needs nothing but the app;
* ``window`` — needs ``ctx.window``;
* ``text`` — needs ``ctx.view``; runs inside the view's undo group (one Ctrl+Z undoes it).
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from untitled3000.core import when as when_mod
from untitled3000.core.disposable import Disposable

log = logging.getLogger(__name__)

CommandKind = Literal["application", "window", "text"]
CommandFn = Callable[..., Any]


class CommandError(Exception):
    pass


class CommandNotFound(CommandError):
    pass


class CommandArgsError(CommandError):
    pass


@runtime_checkable
class UndoGroupable(Protocol):
    def undo_group(self) -> AbstractContextManager[None]: ...


@dataclass
class CommandContext:
    """What a command gets. ``app``/``window``/``view`` are ui objects (opaque to core)."""

    app: Any = None
    window: Any = None
    view: Any = None
    keys: Mapping[str, Any] = field(default_factory=dict)  # context keys for `when` clauses
    source: str = "api"  # "key" | "palette" | "menu" | "api"
    # what a context menu was opened on (ui object, e.g. the clicked tab), else None
    target: Any = None


def has_view(ctx: CommandContext) -> bool:
    """``is_enabled`` of the commands that act on the active editor view."""
    return ctx.view is not None


@dataclass(frozen=True)
class CommandInfo:
    id: str
    func: CommandFn
    title: str | None = None  # shown in palette/menus; None → hidden from the palette
    kind: CommandKind = "window"
    when: str | None = None
    is_enabled: Callable[[CommandContext], bool] | None = None
    is_checked: Callable[[CommandContext], bool] | None = None
    owner: str = "core"
    description: str | None = None

    @property
    def category(self) -> str | None:
        if self.title and ": " in self.title:
            return self.title.split(": ", 1)[0]
        return None

    @property
    def short_title(self) -> str | None:
        """Title without the ``Category: `` prefix (used in menus)."""
        if self.title and ": " in self.title:
            return self.title.split(": ", 1)[1]
        return self.title


class CommandSet:
    """Collects command definitions via a decorator; registered later in one go."""

    def __init__(self, owner: str = "core") -> None:
        self.owner = owner
        self.items: list[CommandInfo] = []

    def command(
        self,
        id: str,
        *,
        title: str | None = None,
        kind: CommandKind = "window",
        when: str | None = None,
        is_enabled: Callable[[CommandContext], bool] | None = None,
        is_checked: Callable[[CommandContext], bool] | None = None,
        description: str | None = None,
    ) -> Callable[[CommandFn], CommandFn]:
        def deco(fn: CommandFn) -> CommandFn:
            self.items.append(
                CommandInfo(
                    id,
                    fn,
                    title,
                    kind,
                    when,
                    is_enabled,
                    is_checked,
                    self.owner,
                    description or (inspect.getdoc(fn) or None),
                )
            )
            return fn

        return deco

    def __iter__(self) -> Iterator[CommandInfo]:
        return iter(self.items)


ErrorReporter = Callable[[str, BaseException], None]


class CommandRegistry:
    def __init__(self, on_error: ErrorReporter | None = None) -> None:
        self._commands: dict[str, CommandInfo] = {}
        self._aliases: dict[str, str] = {}  # old id → command id (plugins, API 1.8.0)
        self._on_error = on_error
        self._executed_listeners: list[Callable[[str, dict[str, Any], CommandContext], None]] = []

    # -- registration ----------------------------------------------------------------------
    def register(self, info: CommandInfo) -> Disposable:
        if info.id in self._commands:
            raise CommandError(f"command already registered: {info.id}")
        self._commands[info.id] = info

        def remove() -> None:
            if self._commands.get(info.id) is info:
                del self._commands[info.id]

        return Disposable(remove)

    def alias(self, old_id: str, command_id: str) -> Disposable | None:
        """``old_id`` runs ``command_id`` (a plugin's command replacing one the editor
        removed, API 1.8.0) while no command has that id: key bindings, menu entries and
        ``execute`` of the old id. None when the id is taken (a command or an alias)."""
        if old_id in self._commands or old_id in self._aliases:
            return None
        self._aliases[old_id] = command_id

        def remove() -> None:
            if self._aliases.get(old_id) == command_id:
                del self._aliases[old_id]

        return Disposable(remove)

    def resolve(self, command_id: str) -> str:
        """``command_id`` itself, or the command an alias of it names."""
        if command_id in self._commands:
            return command_id
        return self._aliases.get(command_id, command_id)

    def register_set(self, cmds: CommandSet) -> Disposable:
        handles = [self.register(c) for c in cmds]

        def remove() -> None:
            for h in reversed(handles):
                h.dispose()

        return Disposable(remove)

    def on_executed(self, fn: Callable[[str, dict[str, Any], CommandContext], None]) -> Disposable:
        self._executed_listeners.append(fn)
        return Disposable(lambda: self._executed_listeners.remove(fn))

    # -- queries ---------------------------------------------------------------------------
    def get(self, command_id: str) -> CommandInfo | None:
        return self._commands.get(self.resolve(command_id))

    def __contains__(self, command_id: object) -> bool:
        return command_id in self._commands or (
            isinstance(command_id, str) and self._aliases.get(command_id) in self._commands
        )

    def all(self) -> list[CommandInfo]:
        return list(self._commands.values())

    def palette_commands(self, ctx: CommandContext) -> list[CommandInfo]:
        return [c for c in self._commands.values() if c.title and self.is_available(c, ctx)]

    def is_available(self, info: CommandInfo, ctx: CommandContext) -> bool:
        if info.kind == "text" and ctx.view is None:
            return False
        if info.kind == "window" and ctx.window is None:
            return False
        if not when_mod.evaluate(info.when, ctx.keys):
            return False
        if info.is_enabled is not None:
            try:
                return bool(info.is_enabled(ctx))
            except Exception:
                log.exception("is_enabled failed for %s", info.id)
                return False
        return True

    def is_checked(self, command_id: str, ctx: CommandContext) -> bool:
        info = self.get(command_id)
        if info is None or info.is_checked is None:
            return False
        try:
            return bool(info.is_checked(ctx))
        except Exception:
            log.exception("is_checked failed for %s", command_id)
            return False

    # -- execution -------------------------------------------------------------------------
    def execute(
        self,
        command_id: str,
        args: Mapping[str, Any] | None = None,
        ctx: CommandContext | None = None,
    ) -> bool:
        """Run a command. Returns True if it ran (False: unavailable or it raised).

        Unknown ids and bad arguments raise (they are programming/config errors);
        exceptions from the command itself are logged and reported, never propagated.
        """
        info = self.get(command_id)
        if info is None:
            raise CommandNotFound(command_id)
        command_id = info.id
        ctx = ctx or CommandContext()
        args = dict(args or {})
        if not self.is_available(info, ctx):
            return False
        try:
            bound = inspect.signature(info.func).bind(ctx, **args)
        except TypeError as e:
            raise CommandArgsError(f"{command_id}: {e}") from None
        group: AbstractContextManager[None] = nullcontext()
        if info.kind == "text" and isinstance(ctx.view, UndoGroupable):
            group = ctx.view.undo_group()
        try:
            with group:
                info.func(*bound.args, **bound.kwargs)
        except Exception as e:
            log.exception("command %s failed", command_id)
            if self._on_error is not None:
                self._on_error(command_id, e)
            return False
        for fn in list(self._executed_listeners):
            try:
                fn(command_id, args, ctx)
            except Exception:
                log.exception("on_executed listener failed")
        return True
