"""Python hooks of language packs (Plugin API 1.8.0): what the editor passes to the functions a
pack names in ``"hooks"`` of its ``lsp_servers`` / ``debuggers`` entries, and what they return.
Re-exported by :mod:`untitled3000.api`; author guide: ``docs/dev/language-packs.md``, "Python
hooks".

A hook runs in a **worker thread** of the editor (never the GUI thread): it gets everything it
needs in its argument and must not call the GUI parts of the API (``ctx``, views, windows,
settings). It may read files and run short programs. ``raise HookError("…")`` refuses the
start with that message; returning ``None`` changes nothing::

    def server_start(start: api.ServerStart) -> api.ServerLaunch | None:
        if start.pack_settings.get("server.path"):
            return start.launch(command=[start.pack_settings["server.path"], *start.command[1:]])
        return None

This module is part of the plugin API contract (it imports only the standard library).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

__all__ = [
    "AdapterLaunch",
    "AdapterStart",
    "HookError",
    "OsName",
    "ProgramFinder",
    "ServerLaunch",
    "ServerStart",
    "Templates",
    "TemplatesQuery",
]

type OsName = Literal["windows", "macos", "linux"]
#: ``find_program(*names, extra_dirs=()) -> str | None``: the editor's lookup of a program
#: (see :attr:`ServerStart.find_program`)
type ProgramFinder = Callable[..., str | None]


class HookError(RuntimeError):
    """Raised by a hook to refuse a start on purpose: the message is shown to the user as
    it is (the server's state in the LSP status, the debug start's error). Added in API
    1.8.0."""


def _not_found(*_names: str, extra_dirs: Sequence[str | Path] = ()) -> str | None:
    return None


@dataclass(frozen=True, slots=True)
class ServerLaunch:
    """What a server ``start`` hook returns (make it with :meth:`ServerStart.launch`): the
    ``command`` to start (``argv[0]`` is still looked up when it is a bare name),
    ``search_dirs`` (absolute folders searched for a bare ``argv[0]`` after the usual
    places), its ``workspace/configuration`` ``settings``, ``initialization_options``, the
    ``env`` it adds to the editor's environment (``None`` removes a variable) and ``notes``
    (lines for the editor's log and the Language Servers tab). Added in API 1.8.0."""

    command: Sequence[str]
    settings: Mapping[str, Any]
    initialization_options: Any = None
    env: Mapping[str, str | None] = field(default_factory=dict[str, str | None])
    search_dirs: Sequence[str | Path] = ()
    notes: Sequence[str] = ()


@dataclass(frozen=True, slots=True)
class ServerStart:
    """What a server ``start`` hook gets, before the server's process starts. Added in API
    1.8.0.

    * ``server``: its name (the ``lsp.servers`` key); ``plugin``: the pack; ``plugin_dir``:
      the pack's folder; ``os``: ``"windows"`` / ``"macos"`` / ``"linux"``.
    * ``command``: the argv as configured (the user's ``lsp.servers.<name>.command``
      included, placeholders filled) — before its program is looked up. Add to it; do not
      drop what the user put there.
    * ``settings``, ``initialization_options``, ``env``: as configured (copies).
    * ``root``: the project folder (a file opened without a project: its folder);
      ``single_file``: started without a workspace; ``trusted``: the folder is trusted —
      when not, never run a program of the project or anything it configures.
    * ``pack_settings``: the pack's own settings by their declared keys (``"server.path"``),
      resolved over the settings layers (a ``"machine"`` key from an untrusted project is
      not there).
    * ``find_program(*names, extra_dirs=())``: the editor's lookup of a bare program name
      for this server (its ``project_dirs``, the project's environments, ``PATH``, the
      bundle, the editor's folder — trust rules included), then ``extra_dirs``; the
      absolute path of the first name found, or ``None``. Blocking.
    """

    server: str
    plugin: str
    command: tuple[str, ...]
    settings: Mapping[str, Any]
    initialization_options: Any
    env: Mapping[str, str]
    root: Path
    single_file: bool
    trusted: bool
    pack_settings: Mapping[str, Any]
    plugin_dir: Path
    os: OsName
    find_program: ProgramFinder = field(default=_not_found, repr=False, compare=False)

    def launch(self, **changes: Any) -> ServerLaunch:
        """A :class:`ServerLaunch` with ``changes`` (its field names) and everything else
        as it came."""
        base = ServerLaunch(
            command=self.command,
            settings=self.settings,
            initialization_options=self.initialization_options,
            env=dict(self.env),
        )
        return replace(base, **changes)


@dataclass(frozen=True, slots=True)
class AdapterLaunch:
    """What a debugger ``start`` hook returns (make it with :meth:`AdapterStart.launch`):
    the adapter's ``command`` and ``search_dirs`` (as for servers; a ``"tcp"`` adapter's
    command must still carry the port), ``env`` (changes to the adapter's environment — the
    editor's, which the debuggee usually inherits; ``None`` removes a variable, names
    compare without case on Windows), the ``arguments`` of the ``launch`` / ``attach``
    request (``name``, ``type`` and ``request`` are set again by the editor) and ``notes``
    for the editor's log. Added in API 1.8.0."""

    command: Sequence[str]
    arguments: Mapping[str, Any]
    env: Mapping[str, str | None] = field(default_factory=dict[str, str | None])
    search_dirs: Sequence[str | Path] = ()
    notes: Sequence[str] = ()


@dataclass(frozen=True, slots=True)
class AdapterStart:
    """What a debugger ``start`` hook gets, before the adapter process starts. Added in API
    1.8.0.

    * ``type``, ``label``: the debugger's; ``plugin``, ``plugin_dir``, ``os``,
      ``pack_settings``, ``find_program``: as in :class:`ServerStart` (``find_program``
      searches the debugger's ``project_dirs``).
    * ``request``: ``"launch"`` or ``"attach"``; ``arguments``: what the editor would send
      (every key of the configuration with its ``${…}`` variables substituted, the
      debugger's ``default_arguments`` merged, ``"noDebug": true`` for *Run Without
      Debugging*) — a copy.
    * ``command``: the adapter's argv (placeholders and ``${port}`` filled) before its
      program is looked up; ``transport``: ``"stdio"`` / ``"tcp"``; ``port``: the port of a
      ``"tcp"`` adapter (else ``None``).
    * ``root``: the project folder (``None`` without one); ``trusted``: the folder's trust as
      the session starts; ``stop_on_entry``: the user's ``debug.stop_on_entry``.
    * ``file``: the active tab's file as the session starts (``None`` without one) — e.g. a
      default working folder without a project.
    """

    type: str
    label: str
    plugin: str
    request: Literal["launch", "attach"]
    arguments: Mapping[str, Any]
    command: tuple[str, ...]
    transport: Literal["stdio", "tcp"]
    port: int | None
    root: Path | None
    trusted: bool
    stop_on_entry: bool
    pack_settings: Mapping[str, Any]
    plugin_dir: Path
    os: OsName
    file: str | None = None
    find_program: ProgramFinder = field(default=_not_found, repr=False, compare=False)

    def launch(self, **changes: Any) -> AdapterLaunch:
        """An :class:`AdapterLaunch` with ``changes`` and everything else as it came."""
        return replace(AdapterLaunch(command=self.command, arguments=self.arguments), **changes)


@dataclass(frozen=True, slots=True)
class Templates:
    """What a debugger ``templates`` hook returns (every field optional). Added in API 1.8.0.

    * ``configurations``: launch configurations offered **instead of** the manifest's
      ``launch_templates`` this time — with concrete values (``"program":
      "${workspaceFolder}/build/app"``); ``type`` defaults to the debugger's, ``request`` to
      ``"launch"``.
    * ``inputs``: ``{input id: default}`` — the defaults shown when an ``${input:ID}`` is
      asked and written into a new ``launch.json``.
    * ``values``: ``{NAME: text}`` for ``${value:NAME}`` in the debugger's ``starter_file``
      (written JSON-escaped, so a value can sit inside a string literal there).
    """

    configurations: Sequence[Mapping[str, Any]] | None = None
    inputs: Mapping[str, str] = field(default_factory=dict[str, str])
    values: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True, slots=True)
class TemplatesQuery:
    """What a debugger ``templates`` hook gets when the debugger's templates are offered
    (the picker of a project without ``launch.json``, a new ``launch.json``). Added in API
    1.8.0: ``type``, ``plugin``, ``plugin_dir``, ``os``, ``pack_settings`` as for the start
    hooks; ``root`` (``None`` without a project), ``language`` (the active tab's, ``None``
    without one), ``file`` (the active tab's file, ``None`` without one), ``trusted`` (the
    folder's actual trust: the picker is built before the trust question) and ``inputs``
    (each input's ``default`` from the manifest)."""

    type: str
    plugin: str
    root: Path | None
    language: str | None
    trusted: bool
    inputs: Mapping[str, str]
    pack_settings: Mapping[str, Any]
    plugin_dir: Path
    os: OsName
    file: str | None = None
