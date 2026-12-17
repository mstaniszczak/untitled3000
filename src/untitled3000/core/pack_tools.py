"""The tools language packs register (API 1.8.0): language servers, debug adapters and
formatters, each with the pack it comes from and the values of its placeholders. The
plugin host registers them (``ui/plugins/languages.py``); the LSP manager, the debugger and
the formatter run read them — from any thread: the registries hand out immutable snapshots.

Servers and formatters are *also* settings (``lsp.servers.<name>``, ``format.formatters.
<name>``, the host's ``plugins`` layer): these registries keep what is not a setting — the
install hint, the project folders searched for the program, ``trusted_only``.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass

from untitled3000.core.language_packs import (
    DebuggerContribution,
    FormatterContribution,
    OsKey,
    ServerContribution,
    ToolPaths,
)
from untitled3000.core.owned_registry import OwnedRegistry


@dataclass(frozen=True, slots=True)
class PackServer:
    plugin: str
    paths: ToolPaths
    spec: ServerContribution


@dataclass(frozen=True, slots=True)
class PackDebugger:
    plugin: str
    paths: ToolPaths
    spec: DebuggerContribution


@dataclass(frozen=True, slots=True)
class PackFormatter:
    plugin: str
    paths: ToolPaths
    spec: FormatterContribution


PACK_SERVERS: OwnedRegistry[PackServer] = OwnedRegistry("server name")
PACK_DEBUGGERS: OwnedRegistry[PackDebugger] = OwnedRegistry("debugger type")
PACK_FORMATTERS: OwnedRegistry[PackFormatter] = OwnedRegistry("formatter name")


def os_key(platform: str | None = None) -> OsKey:
    """This OS as a tool command names it."""
    p = sys.platform if platform is None else platform
    if p.startswith("win"):
        return "windows"
    if p == "darwin":
        return "macos"
    return "linux"


def server_meta(name: str) -> PackServer | None:
    """The pack server registered as ``name`` (None: the editor's or the user's own)."""
    return PACK_SERVERS.get(name)
