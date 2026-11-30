"""``untitled3000.api`` — the plugin API (v1). The only editor module a plugin imports.

This module is a contract: built-in plugins, third-party plugins and (later) the Claude Code
bridge are written against it, so names here change only with :data:`VERSION`'s major
number. Author guide with examples: ``docs/dev/plugins.md``.

A plugin's entry function gets a :class:`PluginContext`::

    from untitled3000 import api

    def activate(ctx: api.PluginContext) -> None:
        @ctx.command("hello.say_hello", title="Hello: Say Hello")
        def say_hello(c: api.CommandContext, name: str = "world") -> None:
            \"\"\"Show a greeting in the status bar.\"\"\"
            c.window.status_message(f"Hello, {name}!")

Everything registered through the context (commands, event handlers, decorations,
background tasks, :meth:`PluginContext.on_dispose` callbacks) is undone when the plugin is
disabled, reloaded or uninstalled — ``ctx.subscriptions`` holds it.

**Positions** in this API are *character offsets* into the text as Python sees it
(``view.text()[a:b]``) — not Scintilla's UTF-8 byte offsets. Lines are 0-based.

**Threads**: every method here must be called on the GUI thread (where commands and event
handlers run). Do slow work with :meth:`PluginContext.run_async`; its callbacks come back
on the GUI thread.

**Versions**: 1.1.0 added save participants (:meth:`PluginContext.on_will_save`,
:class:`WillSave`) and :meth:`View.set_text`. A plugin that also supports older editors
checks ``hasattr(ctx, "on_will_save")`` (or :data:`VERSION`) before using them.
"""

from __future__ import annotations

import abc
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from untitled3000.core.disposable import Disposable

__all__ = [
    "EVENTS",
    "VERSION",
    "CommandContext",
    "CommandKind",
    "Commands",
    "Disposable",
    "Event",
    "EventName",
    "Events",
    "HighlightStyle",
    "Logger",
    "PluginContext",
    "QuickItem",
    "Region",
    "SaveParticipant",
    "SaveReason",
    "Settings",
    "Subscriptions",
    "Task",
    "View",
    "WillSave",
    "Window",
    "command",
]

VERSION = "1.1.0"
"""API version (semver): a new major number = a breaking change for plugins."""

type CommandKind = Literal["application", "window", "text"]
type EventName = Literal[
    "file_opened", "file_saved", "file_closed", "view_activated", "settings_changed"
]
type HighlightStyle = Literal["box", "underline", "squiggle", "fill", "text"]
type SaveReason = Literal["manual", "auto", "close"]

EVENTS: tuple[str, ...] = (
    "file_opened",  # a file (or a new untitled tab) was opened: event.view, event.path
    "file_saved",  # a file was saved: event.view, event.path
    "file_closed",  # a tab was closed: event.path (event.view is None)
    "view_activated",  # another tab became the active one: event.view (None: no tab left)
    "settings_changed",  # settings changed: event.keys (dotted keys)
)


# -- small value types -------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Region:
    """A range of text, ``a`` = anchor, ``b`` = caret (character offsets; ``a`` may be
    greater than ``b`` for a backwards selection)."""

    a: int
    b: int

    @property
    def begin(self) -> int:
        return min(self.a, self.b)

    @property
    def end(self) -> int:
        return max(self.a, self.b)

    @property
    def empty(self) -> bool:
        return self.a == self.b

    def __len__(self) -> int:
        return self.end - self.begin


@dataclass(frozen=True, slots=True)
class QuickItem:
    """One row of a quick panel: ``text`` (fuzzy-matched), ``hint`` (right-aligned, dim)
    and any ``payload`` you want back in ``on_select``."""

    text: str
    hint: str = ""
    payload: Any = None


@dataclass(frozen=True, slots=True)
class Event:
    """What an event handler gets; see :data:`EVENTS` for which fields each event fills."""

    name: str
    view: View | None = None
    path: Path | None = None
    keys: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True, slots=True)
class WillSave:
    """What a save participant gets (see :meth:`PluginContext.on_will_save`).

    ``text`` is the text to be written: the buffer's text, or the previous participant's
    result; ``path`` is the file being written (the new one for *Save As*); ``syntax`` the
    view's syntax id. ``reason``: ``"manual"`` (the user saved: *File: Save*, *Save All*,
    *Save As* …), ``"auto"`` (the editor saves on its own: before a debug session, for
    Claude Code …) or ``"close"`` (saving while closing a tab or the window — the editor
    waits for the participants, so be quick). ``project_root``: the window's open folder
    (None: no project) — where tools look for their configuration.

    Added in API 1.1.0."""

    view: View
    path: Path
    text: str
    syntax: str
    reason: SaveReason
    project_root: Path | None = None


type SaveParticipant = Callable[[WillSave], Awaitable[str | None] | str | None]
"""``participant(save) -> new text | None``, or an awaitable of it (see
:meth:`PluginContext.on_will_save`)."""


# -- the context of a command run ---------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class CommandContext:
    """First argument of every plugin command. ``view`` is the active editor (always set
    for ``kind="text"`` commands), ``window`` the editor window (None only for
    ``kind="application"`` commands run without one). ``source``: ``"palette"``, ``"key"``,
    ``"menu"``, ``"context_menu"`` or ``"api"``."""

    window: Window | None
    view: View | None
    source: str = "api"


# -- what the editor implements -----------------------------------------------------------------
class Logger(abc.ABC):
    """Writes to the **Plugins log** (``Plugins: Show Log``) and the editor's log file."""

    @abc.abstractmethod
    def debug(self, message: str) -> None: ...
    @abc.abstractmethod
    def info(self, message: str) -> None: ...
    @abc.abstractmethod
    def warning(self, message: str) -> None: ...
    @abc.abstractmethod
    def error(self, message: str) -> None: ...
    @abc.abstractmethod
    def exception(self, message: str) -> None:
        """Like :meth:`error`, plus the traceback of the exception being handled."""


class View(abc.ABC):
    """An editor tab's text. Methods that change the text are undoable; a ``kind="text"``
    command is one undo step as a whole, elsewhere group edits with :meth:`edit`."""

    @property
    @abc.abstractmethod
    def id(self) -> int:
        """Stable id of the buffer while it is open."""

    @property
    @abc.abstractmethod
    def path(self) -> Path | None:
        """The file (None for an untitled tab)."""

    @property
    @abc.abstractmethod
    def syntax(self) -> str:
        """Syntax id (``python``, ``markdown``, ``plain`` …)."""

    @property
    @abc.abstractmethod
    def is_dirty(self) -> bool:
        """Unsaved changes."""

    @property
    @abc.abstractmethod
    def is_alive(self) -> bool:
        """False once the tab was closed (every other call then raises ``RuntimeError``)."""

    @abc.abstractmethod
    def text(self) -> str:
        """The whole text."""

    @abc.abstractmethod
    def substr(self, region: Region) -> str:
        """The text of ``region``."""

    @abc.abstractmethod
    def length(self) -> int:
        """Length of the text in characters."""

    @abc.abstractmethod
    def line_count(self) -> int: ...

    @abc.abstractmethod
    def line_of(self, pos: int) -> int:
        """0-based line containing character offset ``pos``."""

    @abc.abstractmethod
    def line_region(self, line: int) -> Region:
        """The line's text without its line break."""

    @abc.abstractmethod
    def selections(self) -> list[Region]:
        """All selections (carets are empty regions); the main one first."""

    @abc.abstractmethod
    def set_selections(self, regions: Sequence[Region | tuple[int, int]], main: int = 0) -> None:
        """Replace every selection; ``main`` = index of the main one."""

    @abc.abstractmethod
    def insert(self, pos: int, text: str) -> None: ...

    @abc.abstractmethod
    def replace(self, region: Region, text: str) -> None:
        """Replace the text of ``region``."""

    @abc.abstractmethod
    def edit(self) -> AbstractContextManager[None]:
        """``with view.edit(): …`` — the changes inside are one undo step."""

    @abc.abstractmethod
    def set_text(self, text: str, *, minimal: bool = True) -> bool:
        """Make the whole text ``text`` in **one undo step** (e.g. a formatter's output).

        ``minimal`` (default): only the parts that differ are replaced — the texts are
        compared by lines, each changed block trimmed to the characters that differ — so
        carets, selections, folds and the scroll position outside them stay where they
        were. ``minimal=False`` replaces the whole text (carets move to its start). Line
        endings are taken as given. Returns False when the text already was ``text``.

        Added in API 1.1.0."""

    # decorations: keyed by your own names; a plugin's decorations vanish when it is disabled
    @abc.abstractmethod
    def highlight(
        self,
        key: str,
        regions: Iterable[Region],
        *,
        style: HighlightStyle = "box",
        color: str | None = None,
    ) -> None:
        """Highlight ``regions`` (replacing the earlier ones of ``key``); ``color`` like
        ``"#e5c07b"`` (default: the theme's accent)."""

    @abc.abstractmethod
    def mark_lines(self, key: str, lines: Iterable[int], *, color: str | None = None) -> None:
        """Mark whole lines (a box over the line's text) — replacing the earlier ones of
        ``key``."""

    @abc.abstractmethod
    def annotate(self, key: str, line: int, text: str | None) -> None:
        """Show ``text`` below ``line`` (None / "" removes it). Review threads of a pull
        request take precedence on the same line."""

    @abc.abstractmethod
    def clear_decorations(self, key: str | None = None) -> None:
        """Remove your highlights, line marks and annotations of ``key`` (None: all)."""


class Window(abc.ABC):
    """An editor window."""

    @property
    @abc.abstractmethod
    def project_root(self) -> Path | None:
        """The open folder (None: no project)."""

    @abc.abstractmethod
    def active_view(self) -> View | None: ...

    @abc.abstractmethod
    def views(self) -> list[View]:
        """Every tab of the shown project, in tab order."""

    @abc.abstractmethod
    def open_file(
        self,
        path: str | Path,
        *,
        line: int | None = None,
        column: int = 0,
        then: Callable[[View], None] | None = None,
    ) -> None:
        """Open ``path`` (or show it if already open); the file is read in the background,
        ``then(view)`` runs once it is there. ``line`` / ``column`` (0-based, characters)
        put the caret there."""

    @abc.abstractmethod
    def new_file(
        self, text: str = "", *, title: str | None = None, syntax: str | None = None
    ) -> View:
        """A new untitled tab with ``text`` (not marked as modified)."""

    @abc.abstractmethod
    def status_message(self, text: str, timeout: float = 4.0) -> None:
        """Show ``text`` in the status bar for ``timeout`` seconds (0 = until replaced)."""

    @abc.abstractmethod
    def show_error(self, text: str) -> None:
        """Report an error to the user (status bar; never a modal dialog)."""

    @abc.abstractmethod
    def quick_panel(
        self,
        items: Sequence[QuickItem],
        on_select: Callable[[QuickItem], None],
        *,
        placeholder: str = "",
        on_cancel: Callable[[], None] | None = None,
    ) -> None:
        """Show a fuzzy-filtered list (like the command palette); ``on_select(item)`` runs
        when the user picks one."""


class Commands(abc.ABC):
    @abc.abstractmethod
    def execute(self, command_id: str, args: dict[str, Any] | None = None) -> bool:
        """Run any command (built-in or a plugin's) in the active window; True if it ran."""

    @abc.abstractmethod
    def exists(self, command_id: str) -> bool: ...

    @abc.abstractmethod
    def register(
        self,
        command_id: str,
        fn: Callable[..., Any],
        *,
        title: str | None = None,
        kind: CommandKind = "window",
        when: str | None = None,
        description: str | None = None,
    ) -> Disposable:
        """Register ``fn(ctx: CommandContext, **args)`` (usually via
        :meth:`PluginContext.command`). A command listed in the manifest keeps the
        manifest's title / kind / when; ``description`` defaults to ``fn``'s docstring."""


class Settings(abc.ABC):
    @abc.abstractmethod
    def get(self, key: str, default: Any = None, *, syntax: str | None = None) -> Any:
        """Any editor setting by dotted key (``"editor.tab_size"``), as the user sees it
        (defaults → user → per-syntax → project)."""

    @abc.abstractmethod
    def get_own(self, key: str, default: Any = None) -> Any:
        """One of your plugin's settings (``"<plugin name>.<key>"``); defaults come from
        ``contributes.settings`` in the manifest."""


class Events(abc.ABC):
    @abc.abstractmethod
    def on(self, name: EventName | str, handler: Callable[[Event], None]) -> Disposable:
        """Call ``handler(event)`` for every event ``name`` (see :data:`EVENTS`); added to
        the plugin's subscriptions."""


class Task(abc.ABC):
    """A background job started with :meth:`PluginContext.run_async`."""

    @abc.abstractmethod
    def cancel(self) -> None:
        """Drop the result (callbacks won't run); a coroutine is cancelled."""

    @property
    @abc.abstractmethod
    def done(self) -> bool: ...


class Subscriptions:
    """Things to undo when the plugin stops (disposed in reverse order)."""

    def __init__(self) -> None:
        self._items: list[Disposable] = []

    def add(self, item: Disposable | Callable[[], None]) -> Disposable:
        d = item if isinstance(item, Disposable) else Disposable(item)
        self._items.append(d)
        return d

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Iterator[Disposable]:
        return iter(list(self._items))

    def dispose_all(self) -> list[BaseException]:
        """Dispose everything (newest first); returns the errors instead of raising."""
        items, self._items = self._items, []
        errors: list[BaseException] = []
        for d in reversed(items):
            try:
                d.dispose()
            except Exception as e:
                errors.append(e)
        return errors


class PluginContext(abc.ABC):
    """What ``activate(ctx)`` gets."""

    subscriptions: Subscriptions

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """The plugin's name (manifest ``name``)."""

    @property
    @abc.abstractmethod
    def version(self) -> str: ...

    @property
    @abc.abstractmethod
    def path(self) -> Path:
        """The plugin's folder (read your own data files from here)."""

    @property
    @abc.abstractmethod
    def commands(self) -> Commands: ...

    @property
    @abc.abstractmethod
    def events(self) -> Events: ...

    @property
    @abc.abstractmethod
    def settings(self) -> Settings: ...

    @property
    @abc.abstractmethod
    def log(self) -> Logger: ...

    @property
    @abc.abstractmethod
    def window(self) -> Window | None:
        """The active editor window (None while none is open)."""

    @abc.abstractmethod
    def run_async[T](
        self,
        work: Callable[[], T] | Coroutine[Any, Any, T],
        *,
        on_done: Callable[[T], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
    ) -> Task:
        """Run ``work`` in the background — a plain function runs in a worker thread, a
        coroutine on the editor's asyncio loop — and call ``on_done(result)`` /
        ``on_error(exc)`` on the GUI thread. Without ``on_error`` a failure goes to the
        Plugins log. Results that arrive after the plugin stopped are dropped."""

    def command(
        self,
        command_id: str,
        *,
        title: str | None = None,
        kind: CommandKind = "window",
        when: str | None = None,
        description: str | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator: register the function as a command (see :meth:`Commands.register`)."""

        def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
            self.commands.register(
                command_id, fn, title=title, kind=kind, when=when, description=description
            )
            return fn

        return deco

    def on_dispose(self, fn: Callable[[], None]) -> Disposable:
        """Run ``fn`` when the plugin stops."""
        return self.subscriptions.add(fn)

    @abc.abstractmethod
    def on_will_save(
        self,
        participant: SaveParticipant,
        *,
        order: int = 100,
        languages: Sequence[str] | None = None,
        timeout: float | None = None,
    ) -> Disposable:
        """Register a **save participant**: ``participant(save: WillSave)`` runs before a
        file is written and returns the new full text (or None: no change) — e.g. a
        formatter. Added to the plugin's subscriptions; added in API 1.1.0.

        * It is called on the GUI thread. Return the text (or None) directly for quick
          work; for anything slow return an **awaitable** (e.g. a coroutine — run a tool
          with ``asyncio.create_subprocess_exec``): it runs on the editor's asyncio loop,
          not the GUI thread, so it must not call this API — read what you need from
          ``save`` first.
        * The participants that apply run **one after another**, each getting the previous
          one's text: plugins named in the setting ``plugins.save_order`` first (in that
          order), then by ascending ``order`` (ties: plugin name, then registration).
          ``languages``: syntax ids to run for (``["python"]``; None = every file).
        * ``timeout`` (seconds; None = the setting ``plugins.save_participant_timeout_ms``,
          default 5 s) and the save's overall budget (``plugins.save_budget_ms``; closing
          ``plugins.save_close_budget_ms``): a participant that takes longer is cancelled
          (its coroutine gets ``CancelledError`` — stop your subprocess) and **skipped**.
          So is one that raises (the exception's first argument is shown in the status
          bar, the traceback goes to the Plugins log) or returns something else than a
          string or None. **The file is always saved.**
        * Its result is not applied when the user typed while the participants ran (the
          current text is saved as it is). Otherwise the final text is applied as a
          minimal edit in one undo step (see :meth:`View.set_text`), with the file's line
          endings when it uses one kind, and then written.
        """


# -- module-level command decorator ---------------------------------------------------------
COMMAND_ATTR = "__u3k_command__"


@dataclass(frozen=True, slots=True)
class _CommandMark:
    command_id: str
    title: str | None
    kind: CommandKind
    when: str | None
    description: str | None


def command(
    command_id: str,
    *,
    title: str | None = None,
    kind: CommandKind = "window",
    when: str | None = None,
    description: str | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Mark a module-level function of the entry module as a command; the editor registers
    it when the plugin activates (before ``activate`` runs). Same arguments as
    :meth:`PluginContext.command`."""

    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        setattr(fn, COMMAND_ATTR, _CommandMark(command_id, title, kind, when, description))
        return fn

    return deco
