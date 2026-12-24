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

**Versions**: 1.10.0 added the ``can_pause`` key of a pack debugger's manifest entry
(``contributes.debuggers[].can_pause``: ``false`` makes *Debug: Pause* unavailable (greyed
out, F6 explains) for adapters that cannot interrupt a running program; an editor without
it only warns about the unknown key and the pack keeps working) and the ``width`` (DIP) of a
plugin's ``"right"`` pane
(``web_pane(..., width=)``, ``tree_view(..., width=)``, ``"width"`` in ``contributes.panes`` /
``tree_views``; the safe way for a plugin that also runs on editors before 1.10.0 is the manifest
key — an unknown keyword argument is a ``TypeError`` there).

1.9.0 added outline providers (:meth:`PluginContext.outline_provider`,
:class:`OutlineSource`, :class:`OutlineItem`), the project's file index
(:meth:`PluginContext.project_files`, :class:`ProjectFiles`) and fallback definition
providers (``definition_provider(..., fallback=True)``); a plugin that also supports older
editors checks :data:`VERSION` (or ``hasattr(ctx, "outline_provider")``).

1.7.0 added the ``text_edited`` event (:class:`TextEdit`, :attr:`Event.edit`:
one event per edit, deletes and Enter included) and :meth:`View.point_of` (:class:`ViewPoint`:
where a text position is on screen). Both are additive; a plugin that also supports older
editors checks :data:`VERSION` (or ``hasattr(view, "point_of")``) before using them.
1.1.0 added save participants (:meth:`PluginContext.on_will_save`,
:class:`WillSave`), :meth:`View.set_text`, context keys of your own
(:meth:`PluginContext.set_context`), status bar fields
(:meth:`PluginContext.status_field`), the caret style (:meth:`View.set_caret`), undo
groups across events (:meth:`View.begin_undo_group`), a hook for typed text
(:meth:`PluginContext.on_text_input`), scrolling by lines (:meth:`View.visible_lines`,
:meth:`View.scroll_to_line`, :meth:`View.scroll_lines`, :meth:`View.page_lines`,
:meth:`View.shift_line`) and the plugin's Python environment
(:attr:`PluginContext.environment`, :class:`Environment`). 1.2.0 added out-of-process
backends (:meth:`PluginContext.backend`, :class:`Backend`), web views of a plugin's own
HTML / JS (:meth:`PluginContext.web_pane`, :meth:`Window.web_dialog`, :class:`WebSurface`,
:class:`WebDialog`), secrets in the OS credential store (:attr:`PluginContext.secrets`,
:class:`Secrets`), hover / definition providers (:meth:`PluginContext.hover_provider`,
:meth:`PluginContext.definition_provider`, :class:`Hover`, :class:`Location`), a plugin's
state per tab (:meth:`View.get_state`, :meth:`View.set_state`, ``new_file(state=...)``),
the events ``text_changed`` / ``caret_moved`` (:attr:`Event.pos`) and tab groups
(:meth:`Window.groups`, :meth:`Window.focus_group`, :class:`TabGroup`). A plugin
that also supports older editors checks ``hasattr(ctx, "on_will_save")`` (or
:data:`VERSION`) before using them.

1.6.0 added the settings schema (:meth:`Settings.schema`, :class:`SettingInfo`) and the
manifest's ``"permissions"``: with ``"settings.write_any"`` (granted when the user accepts
it at install / update) :meth:`Settings.set`, :meth:`Settings.unset` and
:meth:`Settings.inspect` work for every setting of the schema, not only the plugin's own.

1.5.0 added floating editor windows to the tab groups: :attr:`TabGroup.window`;
:meth:`Window.groups` now lists the groups of the floating windows too (after the main
window's), :meth:`Window.active_group` and :meth:`Window.focus_group` cover them. A plugin
checks :data:`VERSION` (or ``hasattr(group, "window")``) before using ``window``.

1.4.0 added trust for plugins: ``"scope": "machine"`` for contributed settings
(``plugin.json``), :meth:`PluginContext.is_trusted` and the ``trust_changed`` event.

1.3.0 added diagnostics (:meth:`PluginContext.diagnostics`, :class:`Diagnostic`), margin and
region markers (:meth:`View.set_margin_markers`, :meth:`View.set_region_markers`), the
layout of a tab's preview, content conditions and preview-only tabs
(:class:`PreviewProvider`, :class:`PreviewLayoutState`), page visibility
(:meth:`WebSurface.on_visible`), completion providers
(:meth:`PluginContext.completion_provider`, :class:`CompletionItem`), native tree views
(:meth:`PluginContext.tree_view`, :class:`TreeItem`, :class:`TreeView`), file watching
(:meth:`PluginContext.watch`, :class:`FileEvent`), debug sessions
(:attr:`PluginContext.debug`, :class:`DebugSession`) and these host services: writing your
own settings (:meth:`Settings.set`,
:meth:`Settings.unset`) and reading them layer by layer (:meth:`Settings.inspect`,
:class:`SettingLayers`), the clipboard (:attr:`PluginContext.clipboard`,
:class:`Clipboard`), native file dialogs (:meth:`Window.save_file_dialog`,
:meth:`Window.open_file_dialog`, :class:`Pending`), a view's window and project
(:attr:`View.window`, :attr:`View.project_root`), bringing a tab to the front
(:meth:`View.activate`), persistent storage
(:attr:`PluginContext.storage`, :attr:`PluginContext.project_storage`, :class:`Storage`),
a backend's paths (:meth:`Backend.local_path`, :meth:`Backend.remote_path`) and large
binary data from a page (``u3k.postBlob`` → :meth:`WebSurface.on_blob`).
"""

from __future__ import annotations

import abc
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

# -- API 1.2: backends
from untitled3000.api.backend import (
    BACKEND_CRASHED,
    BACKEND_STOPPED,
    HANDLER_ERROR,
    METHOD_NOT_FOUND,
    REQUEST_CANCELLED,
    START_FAILED,
    Backend,
    BackendCrashed,
    BackendEnv,
    BackendError,
    BackendState,
)

# -- API 1.8: language servers, language pack hooks
from untitled3000.api.lsp import Lsp, LspError, LspResponse, LspServerInfo, PositionEncoding
from untitled3000.api.outline import (
    OUTLINE_KINDS,
    OUTLINE_VISIBILITIES,
    OutlineItem,
    OutlineProvider,
    OutlineSource,
)
from untitled3000.api.packs import (
    AdapterLaunch,
    AdapterStart,
    HookError,
    OsName,
    ProgramFinder,
    ServerLaunch,
    ServerStart,
    Templates,
    TemplatesQuery,
)
from untitled3000.api.project_files import ProjectFiles
from untitled3000.api.providers import DefinitionProvider, Hover, HoverProvider, Location
from untitled3000.core.disposable import Disposable

# -- API 1.11: retiring names before 2.0.0
from . import _deprecation
from ._deprecation import PluginApiDeprecationWarning

# -- API 1.3: completion
from .completion import COMPLETION_KINDS, CompletionItem, CompletionKind, CompletionProvider

# -- API 1.3: debugging
from .debug import (
    Debug,
    DebugError,
    DebugSession,
    DebugSessionState,
    EvalContext,
    EvalResult,
    Scope,
    StackFrame,
    StoppedEvent,
    Variable,
)

# -- API 1.3: diagnostics
from .diagnostics import Diagnostic, DiagnosticCollection, DiagnosticSeverity

# -- API 1.2: groups
from .groups import GroupDirection, TabGroup

# -- API 1.3: host services
from .host import (
    MAX_CLIPBOARD_BYTES,
    MAX_STORAGE_BYTES,
    Clipboard,
    FileFilter,
    Pending,
    SettingInfo,
    SettingInfoScope,
    SettingLayer,
    SettingLayers,
    SettingScope,
    SettingType,
    Storage,
)

# -- API 1.3: margin and region markers
from .markers import MARGIN_ICONS, MarginIcon, MarginMarker, RegionMarker, RegionStyle

# -- API 1.2: previews (1.3: layout state, content conditions, preview-only tabs)
from .previews import (
    PreviewCondition,
    PreviewFactory,
    PreviewLayout,
    PreviewLayoutState,
    PreviewMode,
    PreviewPlacement,
    PreviewProvider,
    PreviewSession,
    PreviewShown,
    TabToolbar,
    ToolbarButton,
    ToolbarChoice,
    ToolbarItem,
    ToolbarLabel,
    ToolbarToggle,
)

# -- API 1.2: secrets
from .secrets import Secrets, SecretsError

# -- API 1.3: tree views
from .trees import TREE_ICONS, TreeDataProvider, TreeIcon, TreeItem, TreeView

# -- API 1.3: file watching
from .watching import MAX_WATCHES, FileEvent, FileEventKind

# -- API 1.2: web
from .web import (
    MAX_BLOB_BYTES,
    MAX_MESSAGE_BYTES,
    MAX_STATE_BYTES,
    PanePlacement,
    WebDialog,
    WebSurface,
)

__all__ = [
    "BACKEND_CRASHED",
    "BACKEND_STOPPED",
    "COMPLETION_KINDS",
    "EVENTS",
    "HANDLER_ERROR",
    "MARGIN_ICONS",
    "MAX_BLOB_BYTES",
    "MAX_CLIPBOARD_BYTES",
    "MAX_MESSAGE_BYTES",
    "MAX_STATE_BYTES",
    "MAX_STORAGE_BYTES",
    "MAX_WATCHES",
    "METHOD_NOT_FOUND",
    "OUTLINE_KINDS",
    "OUTLINE_VISIBILITIES",
    "REQUEST_CANCELLED",
    "START_FAILED",
    "TREE_ICONS",
    "VERSION",
    "AdapterLaunch",
    "AdapterStart",
    "Backend",
    "BackendCrashed",
    "BackendEnv",
    "BackendError",
    "BackendState",
    "CaretStyle",
    "Clipboard",
    "CommandContext",
    "CommandKind",
    "Commands",
    "CompletionItem",
    "CompletionKind",
    "CompletionProvider",
    "ContextValue",
    "Debug",
    "DebugError",
    "DebugSession",
    "DebugSessionState",
    "DefinitionProvider",
    "Diagnostic",
    "DiagnosticCollection",
    "DiagnosticSeverity",
    "Disposable",
    "EditKind",
    "EditOrigin",
    "Environment",
    "EvalContext",
    "EvalResult",
    "Event",
    "EventName",
    "Events",
    "FileEvent",
    "FileEventKind",
    "FileFilter",
    "GroupDirection",
    "HighlightStyle",
    "HookError",
    "Hover",
    "HoverProvider",
    "Location",
    "Logger",
    "Lsp",
    "LspError",
    "LspResponse",
    "LspServerInfo",
    "MarginIcon",
    "MarginMarker",
    "OsName",
    "OutlineItem",
    "OutlineProvider",
    "OutlineSource",
    "PanePlacement",
    "Pending",
    "PluginApiDeprecationWarning",
    "PluginContext",
    "PositionEncoding",
    "PreviewCondition",
    "PreviewFactory",
    "PreviewLayout",
    "PreviewLayoutState",
    "PreviewMode",
    "PreviewPlacement",
    "PreviewProvider",
    "PreviewSession",
    "PreviewShown",
    "ProgramFinder",
    "ProjectFiles",
    "QuickItem",
    "Region",
    "RegionMarker",
    "RegionStyle",
    "SaveParticipant",
    "SaveReason",
    "Scope",
    "ScrollAt",
    "Secrets",
    "SecretsError",
    "ServerLaunch",
    "ServerStart",
    "SettingInfo",
    "SettingInfoScope",
    "SettingLayer",
    "SettingLayers",
    "SettingScope",
    "SettingType",
    "Settings",
    "StackFrame",
    "StatusField",
    "StoppedEvent",
    "Storage",
    "Subscriptions",
    "TabGroup",
    "TabToolbar",
    "Task",
    "Templates",
    "TemplatesQuery",
    "TextEdit",
    "TextInput",
    "TextInputHandler",
    "ToolbarButton",
    "ToolbarChoice",
    "ToolbarItem",
    "ToolbarLabel",
    "ToolbarToggle",
    "TreeDataProvider",
    "TreeIcon",
    "TreeItem",
    "TreeView",
    "Variable",
    "View",
    "ViewPoint",
    "WebDialog",
    "WebSurface",
    "WillSave",
    "Window",
    "command",
]

VERSION = "1.11.0"
"""API version (semver): a new major number = a breaking change for plugins."""

type CommandKind = Literal["application", "window", "text"]
type EventName = Literal[
    "file_opened",
    "file_saved",
    "file_closed",
    "view_activated",
    "settings_changed",
    "text_changed",
    "caret_moved",
    "trust_changed",
    "text_edited",
]
type HighlightStyle = Literal["box", "underline", "squiggle", "fill", "text"]
type SaveReason = Literal["manual", "auto", "close"]
type CaretStyle = Literal["line", "block"]
type ScrollAt = Literal["top", "center", "bottom"]
type ContextValue = bool | int | float | str
"""A context key's value (:meth:`PluginContext.set_context`) — what ``when`` compares."""

EVENTS: tuple[str, ...] = (
    "file_opened",  # a file (or a new untitled tab) was opened: event.view, event.path
    "file_saved",  # a file was saved: event.view, event.path
    "file_closed",  # a tab was closed: event.path (event.view is None)
    "view_activated",  # another tab became the active one: event.view (None: no tab left)
    "settings_changed",  # settings changed: event.keys (dotted keys)
    # -- API 1.2: editor events (the editors are watched only while some plugin listens)
    "text_changed",  # a tab's text changed — once per pause in typing: event.view, event.path
    "caret_moved",  # a tab's caret / selection moved (throttled): event.view, event.pos
    # -- API 1.4: trusted folders
    "trust_changed",  # the user trusted / untrusted a folder: ask is_trusted() again
    # -- API 1.7: every edit
    "text_edited",  # one edit of a tab's text (not debounced): event.view, event.path, event.edit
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


type EditKind = Literal["insert", "delete"]
type EditOrigin = Literal["user", "undo", "redo"]


@dataclass(frozen=True, slots=True)
class TextEdit:
    """One edit of a view's text, the payload of the ``text_edited`` event
        (:attr:`Event.edit`). Added in API 1.7.0.

        * ``kind``: ``"insert"`` or ``"delete"`` (a replacement arrives as a delete and an insert).
        * ``pos``: the character offset where the text was inserted / removed, **as it was
          when the edit happened**. The view may have changed since (events are delivered after
          the edit, in order): do not read the text at ``pos`` back, use it for where and what
          kind.
        * ``length``: the number of characters inserted / removed (at least 1). Exception: when
          the editor cannot count the characters of a deleted text (Scintilla gave no text, or it
          is not valid UTF-8) ``length`` is the number of UTF-8 **bytes** instead.
        * ``lines``: the change of the document's **line count** that Scintilla reports for the
          edit, as a number >= 0 (``kind`` tells the direction): 1 for Enter or for a delete that
          joins two lines. It is *not* a count of ``
    `` characters: typing ``
    `` after a lone
          ``
    `` (which completes a CRLF) or deleting half of a CRLF reports 0.
        * ``origin``: ``"undo"`` / ``"redo"`` when the edit is Scintilla's undo / redo of an
          earlier one, else ``"user"`` (typing, deleting, a command, a plugin's own edit).
        * ``dropped``: normally 0. The editor delivers at most 256 edits of a tab per turn of the
          event loop; when more came (a replace-all of thousands of matches), the edits beyond
          the 256th are **not delivered** and the last delivered edit has ``dropped`` = how many
          were left out. Anything you derived from the stream is then wrong: read the view's
          text again (``view.text()``) instead of trusting it."""

    kind: EditKind
    pos: int
    length: int
    lines: int = 0
    origin: EditOrigin = "user"
    dropped: int = 0


@dataclass(frozen=True, slots=True)
class ViewPoint:
    """Where a text position is on screen (:meth:`View.point_of`). ``x`` / ``y``: the top
    left corner of the character cell in the view's **client** coordinates, in device
    pixels (the origin is the top left of the editor widget: the margins on the left
    count, so ``x`` is already past them; the minimap and the sticky-scroll header are not
    part of it); ``line_height``: the
    height of a line in pixels. Added in API 1.7.0."""

    x: int
    y: int
    line_height: int


@dataclass(frozen=True, slots=True)
class Event:
    """What an event handler gets; see :data:`EVENTS` for which fields each event fills."""

    name: str
    view: View | None = None
    path: Path | None = None
    keys: frozenset[str] = field(default_factory=frozenset)
    pos: int | None = None  # caret_moved: the main caret's character offset (API 1.2.0)
    edit: TextEdit | None = None  # text_edited: what was edited (API 1.7.0)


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


@dataclass(frozen=True, slots=True)
class Environment:
    """The Python environment of a plugin whose ``plugin.json`` lists packages in
    ``requires`` (see :attr:`PluginContext.environment`). Added in API 1.1.0.

    ``kind``: ``"none"`` (the plugin needs no packages), ``"plugin"`` (its private
    environment, created by the editor with uv when the plugin was installed) or
    ``"project"`` (``"env": "project"``: the project's own environment). ``ready``: it
    exists and has the packages (``"none"`` is always ready). ``python``: its interpreter;
    ``bin_dir``: its scripts folder (``Scripts`` on Windows, ``bin`` elsewhere) — run the
    tools a package installs (``black``, ``isort`` …) from there as subprocesses;
    ``site_packages``: its packages (a private environment only). The paths are None while
    it is not ready."""

    kind: Literal["none", "plugin", "project"] = "none"
    ready: bool = True
    python: Path | None = None
    bin_dir: Path | None = None
    site_packages: Path | None = None


@dataclass(frozen=True, slots=True)
class TextInput:
    """A character typed into the focused editor that no key binding took, just before
    the editor inserts it (see :meth:`PluginContext.on_text_input`). ``text`` is one
    character (``"ą"``, ``"å"``, ``"x"``). Added in API 1.1.0."""

    view: View
    text: str


type TextInputHandler = Callable[[TextInput], bool | None]
"""``handler(input) -> True`` (consumed: nothing is inserted) or anything else (the editor
inserts the text). See :meth:`PluginContext.on_text_input`."""

type SaveParticipant = Callable[[WillSave], Awaitable[str | None] | str | None]
"""``participant(save) -> new text | None``, or an awaitable of it (see
:meth:`PluginContext.on_will_save`)."""


# -- the context of a command run ---------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class CommandContext:
    """First argument of every plugin command. ``view`` is the active editor (always set
    for ``kind="text"`` commands), ``window`` the editor window (None only for
    ``kind="application"`` commands run without one). ``source``: ``"palette"``, ``"key"``,
    ``"menu"``, ``"context_menu"``, ``"toolbar"`` (a tab toolbar, API 1.2.0), ``"gutter"`` (a
    margin marker, API 1.3.0) or ``"api"``."""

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

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        _deprecation.adapt_subclass(cls, "View")  # retired spellings report (API 1.11.0)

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
    def apply_edits(
        self,
        edits: Iterable[tuple[int, int, str]],
        *,
        selections: Sequence[Region | tuple[int, int]] | None = None,
    ) -> None:
        """Apply several edits in **one undo step**. Each edit is ``(start, end, text)``
        (character offsets of the text as it is now, like every position of this class):
        ``[start, end)`` becomes ``text``, given as is (line endings are never converted).

        The edits may come in any order but must not overlap. Be strict: an offset that is
        not an ``int`` (a ``bool`` too) or ``text`` that is not a ``str`` raises ``TypeError``;
        an offset below 0 or past the end of the text, ``start > end``, an overlap, or empty
        ``selections`` raises ``ValueError``. Everything is checked first: a refused call
        changes neither the text nor the selections. Edits that only touch are fine, and so
        are several insertions at one position: they end up in the order given.

        ``selections=None``: the current selections follow the edits. A caret or an end of
        a selection that is before an edit, or at the start of a replaced range, stays
        where it is (shifted by the edits before it); at a pure insertion it ends up
        **after** the inserted text; inside a replaced range or at its end it ends up at the
        **end of the replacement**; the direction of a selection and the main one are kept.
        Otherwise ``selections`` (positions in the text **after** the edits, ``main`` is the
        first) replace the selections, like :meth:`set_selections`.

        Added in API 1.8.0."""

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

    @abc.abstractmethod
    def begin_undo_group(self) -> Disposable:
        """Start an **undo group** that stays open across commands and events until you
        dispose of the returned handle: every change of this view meanwhile — the user's
        typing included — becomes **one undo step** (a modal editor's insert session).
        Added in API 1.1.0.

        Groups nest (``edit()`` and ``kind="text"`` commands inside one are fine); the
        handle's ``dispose()`` ends exactly its own group and does nothing a second time.
        Groups still open when your plugin stops are ended then (a closed tab needs
        nothing). Within one function prefer ``with view.edit(): …``. Keep a group open
        only while you must: an Undo meanwhile takes back everything since it began."""

    @abc.abstractmethod
    def set_caret(self, style: CaretStyle | None = None, *, overtype: bool | None = None) -> None:
        """The caret of this view: ``style`` ``"line"`` (the editor's normal caret) or
        ``"block"`` (a box over the character after the caret, e.g. a modal editor's normal
        mode); ``overtype=True``: typing overwrites the character after the caret (Vim's
        replace mode; the Insert key toggles it too). ``None`` leaves that part as it is.

        Per view: set it for each view you handle (new tabs start with the line caret).
        What you change is **restored** when your plugin stops. A bad ``style`` raises
        ``ValueError``, a non-bool ``overtype`` ``TypeError``. Added in API 1.1.0."""

    # scrolling (API 1.1.0): "lines" are document lines; a wrapped line takes several
    # display rows on screen, the lines of a closed fold none
    @abc.abstractmethod
    def visible_lines(self) -> tuple[int, int]:
        """The first and last **document** line on screen (0-based; a line counts when one
        of its display rows is fully shown). Folds and wrapping are respected: lines inside
        a closed fold are skipped, a wrapped line may be cut at the top. Added in API
        1.1.0."""

    @abc.abstractmethod
    def scroll_to_line(self, line: int, *, at: ScrollAt = "top") -> None:
        """Scroll so that document ``line`` shows at the ``"top"`` of the view, in the
        ``"center"`` (its first display row half a page from the top) or at the
        ``"bottom"`` (its last display row on the last row) — Vim's ``zt`` / ``zz`` / ``zb``.
        The caret does not move; ``line`` is clamped to the text. Near the start of the text
        the view stops at the first line. A bad ``at`` raises ``ValueError``. Added in API
        1.1.0."""

    @abc.abstractmethod
    def scroll_lines(self, n: int) -> None:
        """Scroll by ``n`` **display rows** (negative: up) — Vim's Ctrl-E / Ctrl-Y; the caret
        does not move (keep it on screen with :meth:`visible_lines`). Added in API 1.1.0."""

    @abc.abstractmethod
    def page_lines(self) -> int:
        """How many display rows the view shows at once (at least 1) — the size of a page
        for Ctrl-F / Ctrl-B (a page) and Ctrl-D / Ctrl-U (half a page). Added in API 1.1.0."""

    @abc.abstractmethod
    def shift_line(self, line: int, n: int) -> int:
        """The document line ``n`` display rows below (negative: above) the first display
        row of ``line``: wrapped rows count, lines inside closed folds are skipped; clamped
        to the text. Where Ctrl-D moves the caret after ``scroll_lines(n)``. Added in API
        1.1.0."""

    @abc.abstractmethod
    def point_of(self, pos: int) -> ViewPoint | None:
        """Where character offset ``pos`` is on screen, in this view's client coordinates
        (see :class:`ViewPoint`), or ``None`` when it is not visible: its line row not fully
        in the view (scrolled out, or the position scrolled out sideways behind the
        margins), inside a closed fold, the tab not shown, or ``pos`` outside the text
        (a ``pos`` equal to the length is the end of the text and is fine). With word wrap
        the position's own display row counts. The character-offset
        conversion every position of this API needs is linear in ``pos`` (it counts from the
        start of the text), so a position far into a huge file costs a scan of the text up to
        it: call it for positions near the caret, not for thousands of far ones. Added in
        API 1.7.0."""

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
        """Remove your highlights, line marks and annotations of ``key`` (None: all) — and,
        since API 1.3.0, your margin and region markers of ``key``."""

    # -- API 1.2: view state
    @abc.abstractmethod
    def get_state(self) -> dict[str, Any]:
        """**Your plugin's state of this tab** (``{}`` when you set none): a copy — change
        it and pass it to :meth:`set_state`. Each plugin sees only its own. Added in API
        1.2.0."""

    @abc.abstractmethod
    def set_state(self, state: dict[str, Any]) -> None:
        """Keep ``state`` (a JSON object: a dict with string keys of JSON values) with this
        tab — e.g. the connection of a SQL console. The session saves it with the tab, so it
        comes back after a restart (untitled tabs too: an empty untitled tab you keep state
        for is restored as well). ``{}`` removes it. Added in API 1.2.0.

        * Not JSON data raises ``TypeError``, larger than :data:`MAX_STATE_BYTES` (512 KB) as
          JSON ``ValueError``. A copy is stored: change your dict later and set it again.
        * It stays while the tab is open (moving it to another group or saving it under a
          name keeps it) and when your plugin is disabled; it is removed when your plugin is
          uninstalled. Read it when your plugin starts or a tab opens (``file_opened``,
          ``view_activated``) — a restored tab has it before those events."""

    # -- API 1.3: the view's window and project
    @property
    @abc.abstractmethod
    def window(self) -> Window | None:
        """The editor window the tab is in (None while it is being closed). Added in API
        1.3.0."""

    @property
    @abc.abstractmethod
    def project_root(self) -> Path | None:
        """The folder of the project the tab belongs to (None: a window without a project)
        — where tools look for their configuration. A tab of a project that is not shown
        right now (the window switched to another project and keeps this one ready) has
        its own project's folder, not the window's current one. Added in API 1.3.0."""

    @abc.abstractmethod
    def activate(self, *, focus: bool = True) -> bool:
        """**Bring this tab to the front**: select it in its tab group and make that group
        the active one — e.g. the console of a connection the user picked in your tree.
        Added in API 1.3.0.

        * ``focus=True`` (default): also raise its window (restored when minimised) and put
          the keyboard focus into the tab (its editor, or the preview a preview-only tab
          shows). ``focus=False``: the tab is shown, its window is not brought up and the
          focus stays where it is — unless it was in that window's editor area, where it
          moves to the tab shown.
        * False when the tab was closed, or it belongs to a project its window keeps ready
          in the background while it shows another (nothing changes); True otherwise
          (also when it already was the active tab).
        * A non-bool ``focus`` raises ``TypeError``."""

    # -- API 1.3: margin and region markers
    @abc.abstractmethod
    def set_margin_markers(self, key: str, markers: Mapping[int, MarginMarker]) -> None:
        """Show ``markers`` (line → :class:`MarginMarker`, 0-based lines) in the **plugin
        gutter column** of this tab, replacing the earlier ones of ``key`` (``{}`` removes
        them). Added in API 1.3.0.

        * The column (between the line numbers and the diagnostics' dots) is shown while
          any plugin has a marker or a region bar in the tab, as wide as its widest line.
          Several keys / plugins on one line are shown side by side in the first one's
          colour (plugins by name, keys in the order you first set them).
        * Markers stay on their lines while the user edits: inserting lines above moves
          them down; when a line break is deleted (lines joined) the marker of that line
          goes and the next line's moves up. Set them again when you know better.
        * A bad key / line / marker raises ``TypeError`` / ``ValueError`` (nothing
          changes). Lines past the end of the text are kept but not shown.
        * Your markers are removed when your plugin stops; :meth:`clear_decorations`
          removes them too."""

    @abc.abstractmethod
    def clear_margin_markers(self, key: str | None = None) -> None:
        """Remove your margin markers of ``key`` (None: all of them) from this tab. Added in
        API 1.3.0."""

    @abc.abstractmethod
    def set_region_markers(self, key: str, regions: Sequence[RegionMarker]) -> None:
        """Mark ranges of lines of this tab (:class:`RegionMarker`: a bar in the plugin
        gutter column, full-width rules above / below), replacing the earlier ones of
        ``key`` (``[]`` removes them) — e.g. the cells of a ``# %%`` script. Added in API
        1.3.0.

        * Regions follow the user's edits: lines inserted inside a region or at the end of
          its last line join it, a region whose lines were all deleted goes.
        * A rule is a row of its own between two lines (no text can be typed there); on a
          line that shows a review thread of a pull request the rule is not shown.
        * A bad key / region raises ``TypeError`` / ``ValueError`` (nothing changes).
        * Your regions are removed when your plugin stops; :meth:`clear_decorations`
          removes them too."""

    @abc.abstractmethod
    def clear_region_markers(self, key: str | None = None) -> None:
        """Remove your region markers of ``key`` (None: all of them) from this tab. Added in
        API 1.3.0."""


class Window(abc.ABC):
    """An editor window."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        _deprecation.adapt_subclass(cls, "Window")  # retired spellings report (API 1.11.0)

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
    ) -> Pending[View]:
        """Open ``path`` (or show it if already open); the file is read in the background.
        ``line`` / ``column`` (0-based, characters) put the caret there.

        Returns a :class:`Pending` (API 1.11.0): ``window.open_file(p).then(fn, on_error)``
        runs ``fn(view)`` once the tab is there, or ``on_error(exc)`` when it cannot be
        opened: ``FileNotFoundError``, ``PermissionError`` or another ``OSError``,
        ``ValueError`` (a binary file), ``IsADirectoryError`` (a folder: it opens as the
        project, as before) or ``RuntimeError`` (the window was closed). Without ``on_error``
        a failure is only what the user sees in the status bar. Ignoring the result is fine.

        ``then=`` is deprecated since API 1.11.0 (removed in 2.0.0): it runs on success only,
        a failure never reaches the plugin. Use the returned :class:`Pending`."""

    @abc.abstractmethod
    def new_file(
        self,
        text: str = "",
        *,
        title: str | None = None,
        syntax: str | None = None,
        state: dict[str, Any] | None = None,
    ) -> View:
        """A new untitled tab with ``text`` (not marked as modified), its tab ``title``
        (default ``untitled-<n>``) and ``syntax`` id (default plain text). ``state``: your
        plugin's state of the tab (:meth:`View.set_state`), set before anyone hears of the
        tab — checked first, so a bad one raises without opening a tab (``state`` added in
        API 1.2.0)."""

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

    # -- API 1.2: web
    @abc.abstractmethod
    def web_dialog(
        self,
        entry: str,
        *,
        title: str,
        size: tuple[int, int] = (640, 480),
        data: Any = None,
    ) -> WebDialog:
        """Show a **modal dialog** with a page of your plugin and return at once; the
        result arrives later (await the returned :class:`WebDialog`, or ``.then(fn)``).
        Added in API 1.2.0.

        * ``entry``: the page, relative to your plugin folder, inside ``web/``
          (``"web/connect.html"``; ``ValueError`` otherwise). ``size``: the dialog's
          client size in pixels (scaled for the display). ``data``: any JSON value, the
          page reads it as ``u3k.data``.
        * The page ends the dialog with ``u3k.close(result)``; Escape and the close
          button end it with ``None``. While it is open the editor's windows take no
          input, but nothing waits: the call returns at once, the GUI keeps running.
        * The dialog is a :class:`WebSurface` too: ``post`` / ``on_message`` talk to the
          page while it is open (e.g. "test connection")."""

    # -- API 1.2: groups
    @abc.abstractmethod
    def groups(self) -> list[TabGroup]:
        """The window's **tab groups** in display order (left to right, top to bottom) — one
        when the editor area is not split. See :class:`TabGroup`. Added in API 1.2.0.

        Since API 1.5.0 the groups of the window's **floating editor windows** follow the
        main window's, floating windows in id order; :attr:`TabGroup.window` tells them
        apart and :attr:`TabGroup.index` counts over all of them. (A plugin that only
        knows the main window: its groups are still first, with the same indexes.)"""

    @abc.abstractmethod
    def active_group(self) -> int:
        """The index of the active group (the one whose tab is the active view); since API
        1.5.0 the active window's — a floating one's too. Added in API 1.2.0."""

    @abc.abstractmethod
    def focus_group(self, target: int | GroupDirection) -> bool:
        """Make a group the active one and put the keyboard focus into the tab it shows — a
        modal editor's ``Ctrl-W`` moves. False when there is no such group (nothing
        changes). Added in API 1.2.0.

        * ``target``: a group's index (:attr:`TabGroup.index`), or a direction from the
          active group: ``"left"`` / ``"right"`` / ``"up"`` / ``"down"`` — the nearest group
          on that side by the groups' positions on screen (when several are equally near,
          the one level with the caret; no wrap-around) —, ``"next"`` (display order,
          wrapping around: ``Ctrl-W w``) or ``"previous"`` (the group that was active
          before: ``Ctrl-W p``).
        * A bad direction raises ``ValueError``, a target of another type ``TypeError``.
        * The active group itself: True (the focus goes into its tab).
        * Since API 1.5.0 an index may name a group of a floating window: that window comes
          to the front and becomes the active one. Directions move inside the active
          window's groups (their rects are relative to that window)."""

    # -- API 1.3: file dialogs
    @abc.abstractmethod
    def save_file_dialog(
        self,
        *,
        title: str = "Save As",
        default_path: str | Path | None = None,
        filters: Sequence[FileFilter] | None = None,
    ) -> Pending[Path | None]:
        """Ask the user where to save a file — the system's **Save** dialog over this window
        — and return at once; the result is a :class:`Pending`: the chosen path, or None
        when the user cancelled (or the plugin stopped). The dialog asks before replacing
        an existing file; nothing is written — that is up to you. Added in API 1.3.0.

        * ``default_path``: where it starts — a file (its folder opens with its name filled
          in) or a folder; relative to the window's project folder (else the home folder),
          which is also the start without one. In a project inside WSL a Linux path
          (``/home/me/out.step``) is that distribution's.
        * ``filters``: ``[("STEP", "*.step;*.stp"), ("All files", "*")]`` (:data:`FileFilter`;
          the first is chosen; none = every file). A name typed without an extension gets
          the chosen filter's when it has a single ``*.<ext>`` pattern.
        * The dialog opens once your code has returned to the editor (never inside your
          call), modal to this window — or to a plugin dialog open over it.
        * Bad arguments raise ``TypeError`` / ``ValueError`` at once."""

    @abc.abstractmethod
    def open_file_dialog(
        self,
        *,
        title: str = "Open",
        default_path: str | Path | None = None,
        filters: Sequence[FileFilter] | None = None,
        multiple: bool = False,
    ) -> Pending[Path | list[Path] | None]:
        """Ask the user for an existing file — the system's **Open** dialog — like
        :meth:`save_file_dialog`. The result: the path, a list of paths with
        ``multiple=True`` (one or more), or None when the user cancelled. Added in API
        1.3.0."""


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

    # -- API 1.3: writing your own settings
    @abc.abstractmethod
    def set(self, key: str, value: Any, *, scope: SettingScope = "user") -> Pending[None]:
        """Write one of **your plugin's settings** (``key`` = ``"<plugin name>.<name>"``, the
        full key as :meth:`get` takes it, or — without a dot — the short one as
        :meth:`get_own` takes it: ``"connections"`` = ``"<plugin name>.connections"``)
        into the user settings file (``scope="user"``)
        or into the active project's ``.untitled/project.json`` (``"project"``, its
        ``"settings"`` object — created when missing). Added in API 1.3.0.

        * The file is edited in place: its comments, layout and every other setting stay as
          they are; an existing value of the key is replaced (also a dotted spelling such
          as ``"sql_client.last": …``), a new one goes into your namespace's object. Long
          objects / lists are written over several lines.
        * It is written in the background; the change then takes effect like a save of the
          file by the user: ``settings_changed`` fires, :meth:`get` returns the new value
          (when no layer above hides it — a project value hides a user one). The returned
          :class:`Pending` is done then (``None``), or failed: the file is not valid JSONC
          (the user is editing it — fix it first), it cannot be written (``OSError``).
          Writes to one file happen in the order they were made. A tab with the file and
          unsaved changes gets the editor's usual "changed on disk" question.
        * ``key`` outside your namespace (``"editor.font_size"``, another plugin's) or with
          other characters than letters, digits, ``_`` and ``-`` between the dots raises
          ``ValueError``; a value that is not JSON data (or over 256 KB as JSON)
          ``TypeError`` / ``ValueError``; ``scope="project"`` without a project
          ``ValueError`` — all at once, before anything is written.
        * **Any setting** (API 1.6.0) with ``"permissions": ["settings.write_any"]`` in your
          ``plugin.json``, once the user accepted it (at install / update): ``key`` may also
          be any ``key`` of :meth:`schema` — the editor's settings and other plugins' —
          written whole (``"lsp.servers"``, not ``"lsp.servers.ruff"``). Checked at once
          too: a key that is not in the schema (also a namespace such as ``"editor"``, a
          key inside a setting, ``"syntax.…"``) ``ValueError``; a value whose JSON type is
          not the default's ``TypeError`` (any number for a number; anything when the
          default is ``null``; ``null`` only then — :meth:`unset` restores a default);
          ``scope="project"`` in a folder that is **not trusted** with a ``"machine"``
          setting (or such parts of an object: ``lsp.servers.<name>.command``)
          ``ValueError`` — the editor would ignore it there. Your own settings keep the
          rules above. Without the permission another key raises ``ValueError`` naming it.
        * For what the user chooses and edits; keep other data in :attr:`PluginContext.storage`
          and secrets in :attr:`PluginContext.secrets`."""

    @abc.abstractmethod
    def unset(self, key: str, *, scope: SettingScope = "user") -> Pending[None]:
        """Remove one of your plugin's settings from the user settings file or the project's
        ``project.json`` (every spelling of the key there, with its trailing comment), like
        :meth:`set`; the default (``contributes.settings``) applies again. Nothing there:
        the file is left alone. Added in API 1.3.0. With ``settings.write_any`` (API 1.6.0)
        any ``key`` of :meth:`schema`, in any folder."""

    @abc.abstractmethod
    def inspect(self, key: str) -> SettingLayers:
        """One of **your plugin's settings layer by layer** (:class:`SettingLayers`): the
        default, the value in the user settings file and in the active project's
        ``project.json`` — each that file's own value — and whether each layer sets it (a
        key set to ``null`` is not a missing one). ``key`` as for :meth:`set` (full, or
        short without a dot); outside your namespace ``ValueError`` — with
        ``settings.write_any`` (API 1.6.0) any ``key`` of :meth:`schema` (a cheap way to
        ask whether you have the permission). Added in API 1.3.0.

        For a form that edits a list kept in either file: read the list of the file an
        entry comes from, change it, :meth:`set` it back with that ``scope`` — the rest of
        that file's list stays (:meth:`get` would hand you the project's list alone, or a
        merged object). Instant (the editor's loaded settings; a :meth:`set` is visible
        once its :class:`Pending` is done)."""

    # -- API 1.6: the settings schema
    @abc.abstractmethod
    def schema(self) -> Sequence[SettingInfo]:
        """**Every setting** (:class:`SettingInfo`: key, default, JSON type, description,
        section, scope, source): the editor's own in the order of its default settings
        file, then the settings the plugins contribute (``contributes.settings`` of every
        enabled plugin, by plugin name, each in its manifest's order). Needs no permission.
        Added in API 1.6.0.

        A new list of copies on every call (change them freely); quick (the editor's part
        is read once). Plugins enabled, disabled or installed later change the plugin part:
        ask again after ``settings_changed``. Per-syntax sections (``"syntax"``) are not
        listed."""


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


class StatusField(abc.ABC):
    """A status bar field of your own (:meth:`PluginContext.status_field`), shown in every
    editor window. Added in API 1.1.0."""

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """The name it was created with."""

    @property
    @abc.abstractmethod
    def text(self) -> str:
        """The text last set (in any window)."""

    @abc.abstractmethod
    def set(self, text: str, *, window: Window | None = None) -> None:
        """Show ``text`` ("" = empty) in every window, or only in ``window``. A window
        opened later starts with the text last set."""

    @abc.abstractmethod
    def dispose(self) -> None:
        """Remove the field from every window (it is removed anyway when the plugin
        stops); calling it again does nothing."""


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

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        _deprecation.adapt_subclass(cls, "PluginContext")  # retired spellings report (API 1.11.0)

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

    @property
    @abc.abstractmethod
    def environment(self) -> Environment:
        """The plugin's Python environment (``requires`` / ``env`` in ``plugin.json``), as
        it is now — read it when you need it, it can become ready later (``env:
        "project"``: the active window's project). Recommended use: run tools as
        subprocesses from ``environment.bin_dir`` (or ``python -m <tool>``). A ready private
        environment's ``site_packages`` is also on ``sys.path`` while the plugin is active,
        so its packages can be imported in-process — with care: they share the editor's
        process with every other plugin (see the author guide). Added in API 1.1.0."""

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
        syntaxes: Sequence[str] | None = None,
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
          ``syntaxes``: syntax ids to run for (``["python"]``; None = every file). Added in
          API 1.11.0 as the name every other selector uses; ``languages=`` is the same thing,
          deprecated since 1.11.0 (removed in 2.0.0). Giving both is a ``TypeError``.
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

    @abc.abstractmethod
    def set_context(
        self, key: str, value: ContextValue | None, *, view: View | None = None
    ) -> None:
        """Set a **context key** for ``when`` clauses — of your manifest's key bindings,
        menu entries and commands (``"when": "editor_focus && vim.mode != 'insert'"``).
        Added in API 1.1.0.

        * ``key`` is in your plugin's namespace: ``<plugin name>.<name>`` (``vim.mode``,
          ``vim.ctrl.r`` — letters, digits, ``_`` and dots). ``value`` is a bool, a number
          or a string; ``None`` removes the key. Anything else raises ``ValueError``.
        * Without ``view`` the key is **global** (every window). With ``view`` the value
          belongs to that tab: it applies while the tab is the focused editor — or the
          active tab of its window while the focus is elsewhere (a panel, the palette) —
          and overrides a global value of the same key. It is forgotten when the tab
          closes.
        * The editor reads the stored values on every key press; no plugin code runs then,
          so set a key when your state changes (a mode switch), not lazily.
        * Your keys are removed when the plugin stops. A missing key is ``None`` in
          ``when`` (falsy: ``!vim.on`` is true).
        """

    @abc.abstractmethod
    def status_field(
        self,
        name: str,
        *,
        width: int = 150,
        order: int = 100,
        collapse_when_empty: bool = False,
        on_click: Callable[[], None] | None = None,
        menu: Callable[[], Sequence[tuple[str, str]]] | None = None,
    ) -> StatusField:
        """A **status bar field** of your own in every editor window (windows opened later
        get it too); added to the plugin's subscriptions. Added in API 1.1.0.

        * ``name``: letters, digits and ``_``, unique among your fields (``ValueError``
          otherwise).
        * ``width`` in pixels, fixed: the text stays visible however narrow the window
          (the editor's message field gives way). ``collapse_when_empty``: the field takes
          no room while its text is empty (e.g. a command line shown only while typing).
        * ``order``: the position among the fields after the editor's own (message … git),
          lower = further left; the editor's: MicroPython board 10, debug session 20,
          Claude Code 40, review requests 50. Ties: creation order.
        * A click on the field while it shows text calls ``on_click()`` or, with ``menu``,
          pops up ``menu()`` = ``[(label, command id), …]`` (the command runs in that
          window).
        * ``field.set(text)`` changes the text, ``field.dispose()`` removes the field.
        """

    @abc.abstractmethod
    def on_text_input(self, handler: TextInputHandler, *, when: str | None = None) -> Disposable:
        """See **typed text the key map cannot express**: ``handler(input: TextInput)`` is
        called with each character typed into the focused editor that no key binding took,
        just before the editor inserts it; returning ``True`` consumes it (nothing is
        inserted). Added to the plugin's subscriptions; added in API 1.1.0.

        * For characters, not shortcuts: letters typed with AltGr (Windows / Linux) or
          Option (macOS) such as ``ą`` / ``å``, dead-key compositions (``é``), letters of
          any keyboard layout. Keys with a binding never get here (bind the keys you know
          in the manifest), nor do Enter, Tab, Backspace, Escape, Ctrl / Command
          combinations, pasted text or input-method (IME) composition.
        * ``when``: a ``when`` clause (``"vim.mode != 'insert'"``) — the handler is called
          only while it holds, so the editor does not run your code for every character
          typed in other modes. A bad clause raises ``ValueError``.
        * The handlers of all plugins run in registration order; the first that returns
          ``True`` wins. It runs on the GUI thread for each character: return at once (no
          I/O, no waiting). An exception goes to the Plugins log and the text is inserted.
        """

    # -- API 1.2: providers
    @abc.abstractmethod
    def hover_provider(
        self,
        fn: HoverProvider,
        *,
        syntaxes: Sequence[str] | None = None,
        globs: Sequence[str] | None = None,
        timeout: float = 1.0,
    ) -> Disposable:
        """Contribute **hover** text: ``fn(view, pos)`` returns a :class:`Hover` (Markdown)
        or None for the character offset ``pos`` — where the mouse rests, or the caret for
        *LSP: Show Hover Info*. Shown with the language server's hover (the server's first,
        then the plugins' by plugin name, each under a header when there are several), also
        in files without a language server. Added to the plugin's subscriptions; added in
        API 1.2.0.

        * ``syntaxes`` (syntax ids, ``["python", "html"]``) and ``globs`` (``["*.html"]``,
          ``["templates/**/*.html"]``: a glob with ``/`` is relative to the project root;
          ``**/`` matches anywhere) choose the files; None = no restriction, both = both
          must hold. The mouse is watched only in tabs some provider applies to.
        * It is called on the GUI thread: return at once. For slow work (a request, a
          query) return an **awaitable** — a coroutine runs on the editor's asyncio loop,
          not the GUI thread, so it must not call this API: read what you need from
          ``view`` first, then return the coroutine. A synchronous call over 50 ms is
          noted in the Plugins log.
        * ``timeout`` (seconds): a provider that takes longer is cancelled and skipped, as
          is one that raises or returns something else than a :class:`Hover` or None —
          noted in the Plugins log, never shown as an error. An answer that arrives after
          the mouse or the caret moved, or the text changed, is dropped.
        * A bad ``syntaxes`` / ``globs`` / ``timeout`` raises ``TypeError`` /
          ``ValueError``.
        """

    @abc.abstractmethod
    def definition_provider(
        self,
        fn: DefinitionProvider,
        *,
        syntaxes: Sequence[str] | None = None,
        globs: Sequence[str] | None = None,
        timeout: float = 2.0,
        fallback: bool = False,
    ) -> Disposable:
        """Contribute **go-to-definition** targets: ``fn(view, pos)`` returns a list of
        :class:`Location` (or None / ``[]``: nothing here) for the character offset ``pos``
        at the caret. *LSP: Go to Definition* (F12, the editor's context menu) merges them
        with the language server's — also in files without one: the server's first, then
        the plugins' by plugin name; the same file and line once. One target is opened at
        once, several are listed (with their titles), none says so. Added to the plugin's
        subscriptions; added in API 1.2.0.

        ``syntaxes``, ``globs``, ``timeout``, awaitables, errors and stale answers: as for
        :meth:`hover_provider` (an answer is dropped when the caret moved, the tab changed
        or the text was edited meanwhile).

        ``fallback=True`` (API 1.9.0): ask this provider only when the language server (if
        any) and every ordinary provider have answered with nothing — for a cheap search
        of your own that must not add targets next to a server's exact answer. Its
        ``timeout`` starts then; the staleness rules are the same. The default ``False`` is
        the behaviour described above.
        """

    # -- API 1.9: outline, project files
    @abc.abstractmethod
    def outline_provider(
        self,
        fn: OutlineProvider,
        *,
        syntaxes: Sequence[str],
        prefer: bool = False,
        timeout: float = 5.0,
    ) -> Disposable:
        """Contribute the **outline** of files of the given ``syntaxes`` — the Outline
        pane, *Goto Anything* ``@`` and the breadcrumb of symbols. ``fn(source)`` gets an
        :class:`OutlineSource` (the text, syntax id and path) and returns a list of
        :class:`OutlineItem` (nested through ``children``) or None / ``[]`` for "nothing".
        Added to the plugin's subscriptions; added in API 1.9.0.

        * ``fn`` is a plain function and runs in a **worker thread**, never on the GUI
          thread: it must not call this API (no ``ctx``, ``view`` or ``window`` calls) —
          work on the text it was given. It is not asked for large files (as the editor's
          own outlines are not).
        * Order: the language server first, then the providers (by plugin name; the first
          non-empty answer wins), then the editor's own outline (Python, Markdown). With
          ``prefer=True`` your provider comes **before** the language server — for a parser
          that knows more than the server (visibility, signatures). A server that fails or
          answers with no symbols at all falls through to the providers too.
        * ``timeout`` (seconds): a slower provider is skipped for this answer and the next
          source is asked; the thread cannot be stopped, so the provider is not asked
          again for that file until its old call returns. A provider that raises or
          returns something else than a list of :class:`OutlineItem` is skipped too —
          noted in the Plugins log (once per kind of trouble), never shown as an error.
        * At most 20000 items and 64 levels of nesting are used (the rest is dropped).
          Offsets out of range are clamped to the text.
        * Registering, disposing of it (the plugin is disabled, reloaded) and an edit of
          the text refresh the outline of the open tabs.
        * A bad ``syntaxes`` / ``timeout`` raises ``TypeError`` / ``ValueError``.
        """

    @abc.abstractmethod
    def project_files(self, root: Path | None = None) -> ProjectFiles | None:
        """The files of the project, from the editor's own file index — a plugin never
        needs to walk the disk again. Cheap, GUI thread: it returns the current snapshot
        at once (:class:`ProjectFiles`, safe to hand to a worker thread) and never scans.
        While the first scan runs the result has ``ready=False`` (and few or no paths):
        ask again later (e.g. on the ``file_opened`` event) or work with what is there.
        Files the project ignores (``.gitignore``, ``exclude``) are not listed, so
        ``vendor/`` and ``node_modules`` usually are not. Added in API 1.9.0.

        ``root``: default the active window's project folder (:attr:`Window.project_root`).
        Pass a path to ask about another window's project: it must be the **project
        folder itself** of a window (an absolute path; case and separators are compared
        as the editor compares paths) — not a sub-folder or parent of it, not a folder no
        window has open. None in every other case (and when no folder is open).
        """

    # -- API 1.3: completion
    @abc.abstractmethod
    def completion_provider(
        self,
        fn: CompletionProvider,
        *,
        syntaxes: Sequence[str] | None = None,
        globs: Sequence[str] | None = None,
        trigger_characters: Sequence[str] = (),
        timeout: float = 1.0,
    ) -> Disposable:
        """Contribute **completions**: ``fn(view, pos)`` returns a list of
        :class:`CompletionItem` (or None / ``[]``) for the caret's character offset
        ``pos``. They are shown in the editor's completion list together with the language
        server's — one list, filtered and sorted as the user types — also in files without
        a language server. Added to the plugin's subscriptions; added in API 1.3.0.

        * **When it is asked**: when the user starts typing a word (the first identifier
          character, with the ``lsp.auto_complete`` setting on), on *LSP: Show
          Completions* (Ctrl+Space) and after one of your ``trigger_characters`` (single
          characters, e.g. ``["."]``; then only the providers — and the language server —
          that declared it are asked). Typing on filters the list without asking again.
        * ``syntaxes`` / ``globs``: which files, as for :meth:`hover_provider`.
        * It is called on the GUI thread: return at once. For slow work (asking your
          backend for table names) return an **awaitable**: it runs on the editor's
          asyncio loop (awaiting :meth:`Backend.request` is fine there, other API calls
          are not); the list shows what has arrived and takes your items when they come.
          It is cancelled — and a late answer dropped — when the list closes (the caret
          left the word, another tab, Esc) or after ``timeout`` seconds.
        * Merging: the language server's items and every provider's (by plugin name)
          make one list, ranked by how well they match the typed text, then by
          ``sort_text``; an item with the label and inserted text of an earlier one is
          left out.
        * An exception, a timeout or a result that is not a list of
          :class:`CompletionItem` skips the provider for that request — noted in the
          Plugins log once per kind of trouble, never shown as an error. Typing is never
          blocked.
        * A bad ``syntaxes`` / ``globs`` / ``trigger_characters`` / ``timeout`` raises
          ``TypeError`` / ``ValueError``.
        """

    # -- API 1.2: web
    @abc.abstractmethod
    def web_pane(
        self,
        pane_id: str,
        *,
        title: str | None = None,
        entry: str | None = None,
        placement: PanePlacement | None = None,
        width: int | None = None,
    ) -> WebSurface:
        """A **dockable pane** with a page of your plugin, like the editor's own panes: it
        can be docked left / right / bottom, floated, stacked as a tab; the window's
        layout (also per project) keeps where it is. Added in API 1.2.0; added to the
        plugin's subscriptions (the pane goes when the plugin stops, its place is kept).

        * ``pane_id``: lower case letters, digits and ``_`` (``"results"``), unique among
          your panes (``ValueError`` otherwise). Its key is ``<plugin name>.<pane_id>``.
        * ``title``: required unless the pane is declared (below). ``entry``: the page,
          relative to your plugin folder, inside ``web/`` (default ``"web/index.html"``).
          ``placement``: where it docks the first time (``"right"`` — the default —,
          ``"left"``, ``"bottom"``); hidden at first. ``width`` (API 1.10.0): the first width
          of a ``"right"`` pane in DIPs (clamped to 120..1200 and to half the window; a
          ``"left"`` or ``"bottom"`` pane ignores it): the pane then docks in a column of
          its own, that wide, instead of sharing the minimap's narrow one. Used while the
          layout has no saved place for the pane yet; after that the saved layout wins
          (*View: Reset Pane Layout* applies the default again). On an editor before 1.10.0 the
          keyword is a ``TypeError``: a plugin that also runs there declares the width in
          ``contributes.panes`` (``"width"``: an older editor only warns) or checks
          :data:`VERSION` first.
        * Every window gets the pane and a *View* menu entry; the command
          ``plugins.toggle_pane`` with ``{"pane": "<plugin name>.<pane_id>"}`` shows / hides
          it (bind it in your manifest's ``keymap``; it also starts your plugin when it is
          not running yet). The page loads the first time the pane is shown — never at
          startup otherwise.
        * **Declared panes** (``contributes.panes`` in ``plugin.json``): their *View* menu
          entry and ``plugins.toggle_pane`` work before your plugin runs — showing the pane
          starts it, and right after your ``activate`` the editor makes each declared pane
          you did not make there. For a declared id this returns that pane, made with the
          manifest's ``title`` / ``entry`` / ``placement`` unless you pass them (once it
          exists, the arguments are ignored).
        * The returned :class:`WebSurface` stands for the pane in every window: ``post``
          reaches each window's page, ``on_message`` hears all of them, the state is one
          value (kept in the window's session)."""

    # -- API 1.2: backends
    @abc.abstractmethod
    def backend(
        self,
        name: str = "main",
        *,
        module: str | None = None,
        env: BackendEnv = "plugin",
        args: Sequence[str] = (),
        restart: bool = True,
    ) -> Backend:
        """A **plugin backend**: ``module`` of your plugin (``"backend.server"``, relative to
        the plugin folder; it defines ``setup(server)``) run in its own Python process and
        spoken to with JSON-RPC (:class:`~untitled3000.api.backend.Backend`). Added to the
        plugin's subscriptions (stopped when the plugin stops). Added in API 1.2.0; guide:
        ``docs/dev/plugin-backends.md``.

        * ``env``: ``"plugin"`` — the plugin's private environment (``requires`` in
          ``plugin.json``; a plugin without packages: the editor's Python); ``"project"``
          — the active window's project interpreter (``project.json`` ``"python"``, else
          its ``.venv`` / ``venv``; never installed). A project in WSL or a Docker
          container runs it there.
        * ``module`` may be left out when ``plugin.json`` declares the backend
          (``"backends": {"<name>": {"module": …, "envs": […]}}``); a declared backend
          must be asked for with its module and one of its ``envs`` (``ValueError``).
        * ``args``: extra command line arguments (``server.args`` in the backend).
          ``restart``: restart it after a crash (default).
        * One backend per (plugin, ``name``, project): asking again returns the same
          handle; asking with other arguments raises ``ValueError``. Nothing starts until
          the first request.
        """

    # -- API 1.2: secrets
    @property
    @abc.abstractmethod
    def secrets(self) -> Secrets:
        """The plugin's **secrets** in the OS credential store (Windows Credential Manager,
        the macOS Keychain, the Linux Secret Service): ``await ctx.secrets.get(key)``,
        ``set``, ``delete``, ``prompt`` (a password dialog). Only your own keys; values never
        appear in logs. See :class:`Secrets`; added in API 1.2.0."""

    # -- API 1.2: previews
    @abc.abstractmethod
    def preview_provider(
        self,
        provider_id: str,
        *,
        title: str,
        entry: str = "web/index.html",
        syntaxes: Sequence[str] | None = None,
        globs: Sequence[str] | None = None,
        placement: PreviewPlacement = "side",
        mode: PreviewMode = "toggle",
        factory: PreviewFactory,
        debounce_ms: int = 300,
        content: str | None = None,
        applies: PreviewCondition | None = None,
        preview_only: Sequence[str] | None = None,
    ) -> PreviewProvider:
        """A **preview** of the tabs it applies to, shown next to the editor (``placement``
        ``"side"``) or below it (``"bottom"``) — like the editor's Markdown preview: a page
        of your plugin (``entry``, inside ``web/``) in each tab. Added to the plugin's
        subscriptions (the previews go when the plugin stops; each tab keeps its layout for
        when it comes back). Added in API 1.2.0; returns a :class:`PreviewProvider` since
        1.3.0 (a :class:`Disposable` before — ``dispose()`` works as it did).

        * ``provider_id``: lower case letters, digits and ``_``, unique among your
          providers; its key is ``<plugin name>.<provider_id>``. ``title``: the bar's tab
          (*Edit* | *<title>*) and the *Choose Preview…* list.
        * ``syntaxes`` / ``globs``: which tabs — as for :meth:`hover_provider`.
        * ``mode``: ``"toggle"`` — shown on request: *View: Toggle Preview* (Ctrl+K,
          Ctrl+V) switches the tab between the editor and the preview, *View: Toggle
          Side-by-Side Preview* (Ctrl+K, Ctrl+Shift+V) shows both; ``"always"`` — both
          from the start, *View: Toggle Preview Panel* (Ctrl+K, Ctrl+Alt+V) collapses /
          expands the preview. The editor does the layouts, the bar, the sash and the
          memory per tab (kept in the session, also for untitled tabs).
        * ``factory(view, surface)`` is called the first time a tab shows the preview
          (never when a file is merely opened); ``surface`` is the tab's page — a
          :class:`WebSurface` (``post``, ``on_message``, ``state`` kept with the tab in the
          session, ``focus``, ``visible``). Return a :class:`PreviewSession` to hear
          ``text_changed`` (debounced by ``debounce_ms``, 0..10000), ``saved``,
          ``caret_moved``, ``shown``, ``hidden``, ``dispose``.
        * When several providers apply to a tab it shows the one the user chose
          (*View: Choose Preview…*), else the editor's own first, then by plugin name.
        * **Content conditions** (API 1.3.0) — only tabs whose text qualifies, on top of
          ``syntaxes`` / ``globs``: ``content``, a regular expression (``re.MULTILINE``)
          searched in the first 64 KB of the text, and / or ``applies(view) -> bool``
          (called on the GUI thread: keep it well under a millisecond, look at the start
          of the text only). Both given: both must hold; an exception counts as False
          (logged once). They are checked when a tab is opened (or the provider is
          added), after each save and 500 ms after the last edit — never for a tab the
          selectors already rule out; the bar comes and goes with the answer.
        * **Preview-only tabs** (API 1.3.0) — ``preview_only``: globs (as ``globs``) of
          the files your preview *is* the tab of (a waveform, a binary model). Opening one
          never reads it into the editor — any size, binary too: the tab shows your preview
          alone, ``view.text()`` is ``""`` and ``view.path`` the file (read it yourself,
          off the GUI thread with :meth:`run_async`); it keeps its title, path, session
          entry, *Reveal in Sidebar* and closes as usual, is never dirty and never saved;
          the layout commands do nothing there. :meth:`PreviewSession.file_changed` tells
          you when the file changes on disk. *File: Reopen as Text* opens it in the editor
          instead (your provider then applies to it as to any tab its selectors match —
          the ``preview_only`` files included). With ``preview_only`` and neither
          ``syntaxes`` nor ``globs`` the provider applies to those files only. Content
          conditions are not checked for them. The session remembers such a tab: restored
          while your plugin is not running yet, it waits for it; a file opened before your
          plugin runs opens as text (activate ``on_startup`` to have it from the start).
        * Bad arguments raise ``TypeError`` / ``ValueError``.
        """

    @abc.abstractmethod
    def tab_toolbar(
        self,
        toolbar_id: str,
        *,
        syntaxes: Sequence[str] | None = None,
        globs: Sequence[str] | None = None,
        items: Sequence[ToolbarItem],
    ) -> TabToolbar:
        """A **toolbar** of native controls above the editor of the tabs it applies to
        (``syntaxes`` / ``globs`` as for :meth:`hover_provider`): :class:`ToolbarButton`,
        :class:`ToolbarChoice`, :class:`ToolbarLabel`, :class:`ToolbarToggle` (ids: lower
        case letters, digits and ``_``, unique in the bar). It follows the colour theme;
        Tab moves through it, Escape returns to the editor. Added to the plugin's
        subscriptions; added in API 1.2.0.

        * Buttons and toggles run commands (``ctx.source == "toolbar"``) for their tab,
          which becomes the active one first.
        * Values the tab shows are yours: :meth:`TabToolbar.set_value` per tab,
          :meth:`TabToolbar.update` re-reads callable ``choices`` / ``checked`` and the
          ``when`` clauses (also when you call :meth:`set_context`).
        * ``toolbar_id`` unique among your toolbars; bad items raise ``TypeError`` /
          ``ValueError``.
        """

    # -- API 1.4: trusted folders
    @abc.abstractmethod
    def is_trusted(self, path: Path | str | None = None) -> bool:
        """Is the folder **trusted** (the user chose *Project: Trust This Folder*, or it lies
        inside a trusted folder)? Until it is, the editor itself runs nothing a folder's own
        files name — and neither should a plugin: check this before you run a program, a
        command line or an interpreter that came from the project (its ``project.json``,
        ``compile_commands.json``, a makefile …). Added in API 1.4.0.

        * ``path`` None: the active window's project folder; without a project there is
          nothing a folder could name, the answer is ``True``.
        * ``path`` a folder: that folder; a file: the folder it is in (a loose file is
          trusted only when that folder is). A folder inside a trusted folder is trusted.
        * Instant, never blocks (call it on the GUI thread, also in a handler). The answer
          can change while the editor runs: the ``trust_changed`` event
          (:data:`EVENTS`) says when to ask again.
        * Your own settings of ``"scope": "machine"`` (``contributes.settings`` in
          ``plugin.json``) are already held back by the editor in an untrusted folder:
          :meth:`Settings.get` then returns the user's or the default value. Use this
          method for what the settings layers do not cover.
        * A ``path`` that is not ``str`` / ``Path`` / None raises ``TypeError``."""

    # -- API 1.3: storage
    @property
    @abc.abstractmethod
    def storage(self) -> Storage:
        """Your plugin's **global storage**: JSON values by key that survive restarts and
        plugin updates (``ctx.storage.set("recent", [...])``). See :class:`Storage`; added in
        API 1.3.0."""

    @property
    @abc.abstractmethod
    def project_storage(self) -> Storage | None:
        """Your plugin's **storage for the active window's project** (None without a
        project), kept with the editor's per-project state — never in the project folder.
        Another project's: :meth:`project_storage_for`. Added in API 1.3.0."""

    @abc.abstractmethod
    def project_storage_for(self, project_root: Path) -> Storage:
        """Your plugin's storage for the project at ``project_root`` (e.g.
        :attr:`View.project_root`, :attr:`WillSave.project_root`) — the same object for
        every spelling of the folder. Added in API 1.3.0."""

    # -- API 1.3: clipboard
    @property
    @abc.abstractmethod
    def clipboard(self) -> Clipboard:
        """The **system clipboard** as text: ``ctx.clipboard.set_text(sql)``,
        ``ctx.clipboard.get_text() -> str | None`` — GUI thread only. See
        :class:`Clipboard`; added in API 1.3.0."""

    # -- API 1.3: diagnostics
    @abc.abstractmethod
    def diagnostics(self, name: str) -> DiagnosticCollection:
        """A **collection of diagnostics** (:class:`DiagnosticCollection`): problems your
        plugin finds — a linter's, a database's — shown **like a language server's**:
        squiggles, the dots in the gutter, the hover tip (and *LSP: Show Hover Info*),
        F8 / Shift+F8 (*Go to Next / Previous Problem*), the Problems pane and the error /
        warning counts in the status bar — merged with the language server's for the same
        file, in files without one too. Added to the plugin's subscriptions (its
        diagnostics go when the plugin stops); added in API 1.3.0.

        * ``name``: letters, digits, ``_``, ``.``, ``-`` (``"pylint"``); the default
          ``source`` of its diagnostics. Asking again for a name returns the same
          collection (a new one after it was disposed). A bad name raises ``TypeError`` /
          ``ValueError``.
        * Diagnostics of different collections (and plugins) for one file are shown
          together; each collection replaces only its own.
        """

    # -- API 1.3: debugging
    @property
    @abc.abstractmethod
    def debug(self) -> Debug:
        """The editor's **debugger**: start a program under it (:meth:`Debug.start`, shown
        in the Debug UI like the user's sessions), follow any session (:attr:`Debug.sessions`,
        :meth:`Debug.on_session_started`) and look into a stopped one
        (:meth:`DebugSession.on_stopped`, :meth:`DebugSession.evaluate`). See
        :class:`Debug`; added in API 1.3.0."""

    # -- API 1.8: language servers
    @property
    @abc.abstractmethod
    def lsp(self) -> Lsp:
        """Requests to the **language servers** of a view's file (:class:`Lsp`): a server's
        own extensions (``textDocument/switchSourceHeader``) or standard requests the editor
        has no command for. Added in API 1.8.0."""

    # -- API 1.3: file watching
    @abc.abstractmethod
    def watch(
        self,
        paths_or_globs: str | Path | Sequence[str | Path],
        fn: Callable[[Sequence[FileEvent]], None],
        *,
        root: str | Path | None = None,
        debounce_ms: int = 200,
        recursive: bool = True,
    ) -> Disposable:
        """**Watch files on disk**: ``fn(events)`` gets the changes — a batch of
        :class:`FileEvent` — on the GUI thread, e.g. to rebuild when a script or a module it
        imports is edited in another program. Added to the plugin's subscriptions
        (``dispose()`` stops it); added in API 1.3.0.

        * ``paths_or_globs``: one or a list. A ``Path`` (or a string without ``* ? [ {``) is a
          **file or folder** — a file need not exist yet (its creation is reported), a
          folder reports everything inside it (with ``recursive=False`` only its direct
          entries). Any other string is a **glob** (``"*.py"``, ``"src/**/*.py"``,
          ``"models/*.{step,stl}"``): one without ``/`` matches file names in every folder
          (``recursive=False``: only directly in the root), one with ``/`` matches the
          path relative to the root. Relative paths and globs are relative to ``root``
          (default: the active window's project; without one they raise ``ValueError``);
          an absolute glob is relative to its leading folders without glob characters.
        * Globs skip what the **project excludes** below its folder (``"exclude"`` in
          ``project.json`` and ``.git``, ``__pycache__``, tool caches — not
          ``.gitignore``); paths you name are always reported.
        * ``debounce_ms`` (0..10000): changes are collected until none came for that long
          (at the latest ``max(1 s, 4 * debounce_ms)`` after the first) and coalesced per
          path — a file created and deleted meanwhile is not reported at all. One call of
          ``fn`` per batch, never an empty one; at most 10 000 events per batch (the rest
          of a flood is dropped and noted in the Plugins log).
        * **macOS** (FSEvents merges what happened to a path): a rename may arrive as
          ``"deleted"`` + ``"created"`` instead of ``"moved"``, a changed file (one created
          not long before, or replaced) as ``"created"`` instead of ``"modified"``, and a
          file created and deleted meanwhile as ``"deleted"`` — treat the kinds alike when
          you only care that something changed.
        * **The editor's own saves of a tab are not reported** (like the editor's own
          reload, which ignores them; listen to ``file_saved`` for those). Everything else
          is: other programs, your own writes, the editor's file operations (new file,
          rename, delete in the Files pane).
        * Watching starts a moment after the call (the paths are looked at off the GUI
          thread). The editor shares one OS watch per folder between all its users.
          **Network shares and WSL** (``\\\\wsl.localhost\\…``): files you name are
          polled (``files.watch.poll_background_ms``, 5 s by default; the active tab's file
          every second); folders and globs there are not watched at all (noted once in the
          Plugins log).
        * At most :data:`MAX_WATCHES` (64) watches per plugin and 256 paths / globs per
          watch (``ValueError``); bad arguments raise ``TypeError`` / ``ValueError``.
          An exception in ``fn`` goes to the Plugins log; the watch goes on.
        """

    # -- API 1.3: tree views
    @abc.abstractmethod
    def tree_view(
        self,
        view_id: str,
        *,
        title: str | None = None,
        provider: TreeDataProvider,
        placement: PanePlacement | None = None,
        show_filter: bool = False,
        width: int | None = None,
    ) -> TreeView:
        """A **tree view** (:class:`TreeView`) in a dockable pane, drawn by the editor like
        its own side-bar trees (keyboard, theme colours, icons, a filter box): you give a
        :class:`TreeDataProvider`, it asks for the items lazily. Added in API 1.3.0; added
        to the plugin's subscriptions (the view goes when the plugin stops, its place in
        the layout is kept).

        * ``view_id``: lower case letters, digits and ``_``, unique among your panes and
          tree views (``ValueError`` otherwise); its key is ``<plugin name>.<view_id>``.
        * ``title``: required unless the view is declared in ``contributes.tree_views``
          (then the manifest's ``title`` / ``placement`` are the defaults);
          ``placement``: where it docks the first time — ``"left"`` (the default),
          ``"right"`` or ``"bottom"``; hidden at first. ``show_filter``: a filter box above
          the tree (it filters the loaded items by their label). ``width`` (API 1.10.0): the
          first width in DIPs of a ``"right"`` view, as for :meth:`web_pane`
          (also the ``"width"`` of a ``contributes.tree_views`` entry, which an older editor
          only warns about).
        * Every window gets the pane and a *View* menu entry; ``plugins.toggle_pane`` with
          ``{"pane": "<plugin name>.<view_id>"}`` shows / hides it (and starts your plugin
          for a declared view). The provider is first asked when the pane is first shown.
        * Expanded items, the selection and the scroll position are kept per window across
          refreshes and in the window's session (by item id).
        * Context menu: entries of ``contributes.menus`` → ``"tree/<plugin name>.<view_id>"``
          (``{"command", "caption", "args", "when", "group"}``; ``when`` sees
          ``tree_item_context``); the command gets ``item`` = ``{"id", "label", "context",
          "data", "view"}`` on top of the entry's ``args``.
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
