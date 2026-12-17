"""What we tell servers we support (``initialize``) and how we read what they support.

Client capabilities are *honest*: only what the client + UI actually handle. Notes:

* ``positionEncodings`` offers utf-8 first (no conversion needed), then utf-16, utf-32.
* No ``linkSupport``: definition-like results are normalised to ``Location`` lists anyway.
* No ``insertReplaceSupport``: the manager turns a stray ``InsertReplaceEdit`` into a
  ``TextEdit`` (insert range). ``completionList.itemDefaults`` *is* supported: the manager
  folds the defaults into every item before the UI sees them.
* Only ``didChangeWatchedFiles`` uses dynamic registration; other registrations a server
  sends anyway are stored and honoured for routing (``supports``).

Feature names (also the values of ``ServerSpec.disabled_features``) are in :data:`FEATURES`.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any, Literal

from untitled3000 import __version__
from untitled3000.core.paths import normalize_path
from untitled3000.core.positions import Encoding
from untitled3000.services.lsp import types as T
from untitled3000.services.lsp.uris import name_of, path_to_uri

type Feature = Literal[
    "completion",
    "completion_resolve",
    "hover",
    "signature_help",
    "definition",
    "declaration",
    "type_definition",
    "implementation",
    "references",
    "rename",
    "prepare_rename",
    "formatting",
    "range_formatting",
    "code_actions",
    "code_action_resolve",
    "execute_command",
    "document_symbols",
    "workspace_symbols",
    "diagnostics",
]

# feature → (server capability key, request method, option flag inside the capability)
_FEATURE_CAPS: dict[str, tuple[str, str, str | None]] = {
    "completion": ("completionProvider", "textDocument/completion", None),
    "completion_resolve": ("completionProvider", "textDocument/completion", "resolveProvider"),
    "hover": ("hoverProvider", "textDocument/hover", None),
    "signature_help": ("signatureHelpProvider", "textDocument/signatureHelp", None),
    "definition": ("definitionProvider", "textDocument/definition", None),
    "declaration": ("declarationProvider", "textDocument/declaration", None),
    "type_definition": ("typeDefinitionProvider", "textDocument/typeDefinition", None),
    "implementation": ("implementationProvider", "textDocument/implementation", None),
    "references": ("referencesProvider", "textDocument/references", None),
    "rename": ("renameProvider", "textDocument/rename", None),
    "prepare_rename": ("renameProvider", "textDocument/rename", "prepareProvider"),
    "formatting": ("documentFormattingProvider", "textDocument/formatting", None),
    "range_formatting": ("documentRangeFormattingProvider", "textDocument/rangeFormatting", None),
    "code_actions": ("codeActionProvider", "textDocument/codeAction", None),
    "code_action_resolve": ("codeActionProvider", "textDocument/codeAction", "resolveProvider"),
    "execute_command": ("executeCommandProvider", "workspace/executeCommand", None),
    "document_symbols": ("documentSymbolProvider", "textDocument/documentSymbol", None),
    "workspace_symbols": ("workspaceSymbolProvider", "workspace/symbol", None),
}

FEATURES: tuple[str, ...] = (*_FEATURE_CAPS, "diagnostics")

# requests of a feature that are not its capability's main method
_EXTRA_METHODS: dict[str, str] = {
    "completionItem/resolve": "completion_resolve",
    "textDocument/prepareRename": "prepare_rename",
    "codeAction/resolve": "code_action_resolve",
    "textDocument/diagnostic": "diagnostics",
    "workspace/diagnostic": "diagnostics",
    "textDocument/switchSourceHeader": "switch_source_header",  # clangd's, no capability
}


def method_disabled(method: str, disabled: Collection[str]) -> str | None:
    """The entry of ``disabled`` (a server's ``disabled_features``) that switches the
    request ``method`` off — a feature name (or its parent's) or the method itself —, or
    None."""
    if method in disabled:
        return method
    features = {f for f, (_cap, m, flag) in _FEATURE_CAPS.items() if m == method and not flag}
    if method in _EXTRA_METHODS:
        features.add(_EXTRA_METHODS[method])
    for f in sorted(features):
        for name in (f, _PARENT.get(f)):
            if name is not None and name in disabled:
                return name
    return None


# A disabled feature also disables its sub-features.
_PARENT: dict[str, str] = {
    "completion_resolve": "completion",
    "prepare_rename": "rename",
    "code_action_resolve": "code_actions",
}

CODE_ACTION_KINDS = [
    T.CodeActionKind.Empty,
    T.CodeActionKind.QuickFix,
    T.CodeActionKind.Refactor,
    T.CodeActionKind.RefactorExtract,
    T.CodeActionKind.RefactorInline,
    T.CodeActionKind.RefactorRewrite,
    T.CodeActionKind.Source,
    T.CodeActionKind.SourceOrganizeImports,
    T.CodeActionKind.SourceFixAll,
]

POSITION_ENCODINGS: list[str] = ["utf-8", "utf-16", "utf-32"]
_MARKUP = [T.MarkupKind.Markdown, T.MarkupKind.PlainText]


def client_capabilities() -> T.ClientCapabilities:
    symbol_kinds: T.ClientSymbolKindOptions = {"valueSet": list(range(1, 27))}
    return {
        "general": {"positionEncodings": list(POSITION_ENCODINGS)},
        "workspace": {
            "applyEdit": True,
            "workspaceEdit": {"documentChanges": True},
            "didChangeConfiguration": {"dynamicRegistration": False},
            "didChangeWatchedFiles": {"dynamicRegistration": True, "relativePatternSupport": True},
            "symbol": {"dynamicRegistration": False, "symbolKind": symbol_kinds},
            "executeCommand": {"dynamicRegistration": False},
            "workspaceFolders": True,
            "configuration": True,
            "diagnostics": {"refreshSupport": True},
        },
        "window": {
            "workDoneProgress": True,
            "showMessage": {"messageActionItem": {"additionalPropertiesSupport": False}},
        },
        "textDocument": {
            "synchronization": {
                "dynamicRegistration": False,
                "willSave": False,
                "willSaveWaitUntil": False,
                "didSave": True,
            },
            "completion": {
                "dynamicRegistration": False,
                "completionItem": {
                    "snippetSupport": True,
                    "commitCharactersSupport": False,
                    "documentationFormat": list(_MARKUP),
                    "deprecatedSupport": True,
                    "preselectSupport": True,
                    "tagSupport": {"valueSet": [T.CompletionItemTag.Deprecated]},
                    "insertReplaceSupport": False,
                    "resolveSupport": {"properties": ["documentation", "detail"]},
                    "labelDetailsSupport": True,
                },
                "completionItemKind": {"valueSet": list(range(1, 26))},
                "contextSupport": True,
                "completionList": {
                    "itemDefaults": [
                        "commitCharacters",
                        "editRange",
                        "insertTextFormat",
                        "insertTextMode",
                        "data",
                    ]
                },
            },
            "hover": {"dynamicRegistration": False, "contentFormat": list(_MARKUP)},
            "signatureHelp": {
                "dynamicRegistration": False,
                "signatureInformation": {
                    "documentationFormat": list(_MARKUP),
                    "parameterInformation": {"labelOffsetSupport": True},
                    "activeParameterSupport": True,
                },
                "contextSupport": True,
            },
            "declaration": {"dynamicRegistration": False, "linkSupport": False},
            "definition": {"dynamicRegistration": False, "linkSupport": False},
            "typeDefinition": {"dynamicRegistration": False, "linkSupport": False},
            "implementation": {"dynamicRegistration": False, "linkSupport": False},
            "references": {"dynamicRegistration": False},
            "documentSymbol": {
                "dynamicRegistration": False,
                "symbolKind": symbol_kinds,
                "hierarchicalDocumentSymbolSupport": True,
                "tagSupport": {"valueSet": [T.SymbolTag.Deprecated]},
            },
            "codeAction": {
                "dynamicRegistration": False,
                "codeActionLiteralSupport": {
                    "codeActionKind": {"valueSet": list(CODE_ACTION_KINDS)}
                },
                "isPreferredSupport": True,
                "disabledSupport": True,
                "dataSupport": True,
                "resolveSupport": {"properties": ["edit"]},
            },
            "formatting": {"dynamicRegistration": False},
            "rangeFormatting": {"dynamicRegistration": False},
            "rename": {
                "dynamicRegistration": False,
                "prepareSupport": True,
                "prepareSupportDefaultBehavior": T.PrepareSupportDefaultBehavior.Identifier,
            },
            "diagnostic": {"dynamicRegistration": False, "relatedDocumentSupport": False},
            "publishDiagnostics": {
                "relatedInformation": True,
                "tagSupport": {
                    "valueSet": [T.DiagnosticTag.Unnecessary, T.DiagnosticTag.Deprecated]
                },
                "versionSupport": True,
                "codeDescriptionSupport": True,
                "dataSupport": True,
            },
        },
    }


def workspace_folders(root: Path) -> list[T.WorkspaceFolder]:
    root = normalize_path(root)
    return [{"uri": path_to_uri(root), "name": name_of(root)}]


def initialize_params(
    root: Path,
    *,
    initialization_options: Any = None,
    process_id: int | None = None,
    single_file: bool = False,
) -> T.InitializeParams:
    """``single_file``: no workspace (``rootUri`` / ``workspaceFolders`` null, the spec's
    "no folder open"): the server works on the open documents only — for loose files in a
    folder too broad to index, such as the home folder (``core.paths.is_broad_folder``)."""
    params: T.InitializeParams = {
        "processId": os.getpid() if process_id is None else process_id,
        "clientInfo": {"name": "Untitled 3000", "version": __version__},
        "rootUri": None if single_file else path_to_uri(root),
        "capabilities": client_capabilities(),
        "trace": "off",
        "workspaceFolders": None if single_file else workspace_folders(root),
    }
    if initialization_options is not None:
        params["initializationOptions"] = initialization_options
    return params


# -- reading server capabilities ---------------------------------------------------------------
def negotiated_encoding(caps: T.ServerCapabilities) -> Encoding:
    enc = caps.get("positionEncoding")
    if enc == "utf-8":
        return "utf-8"
    if enc == "utf-32":
        return "utf-32"
    return "utf-16"  # the LSP default, also for unknown values


def sync_kind(caps: T.ServerCapabilities) -> int:
    sync = caps.get("textDocumentSync")
    if isinstance(sync, int):
        return sync
    if isinstance(sync, dict):
        change = sync.get("change")
        return change if isinstance(change, int) else T.TextDocumentSyncKind.None_
    return T.TextDocumentSyncKind.None_


def wants_open_close(caps: T.ServerCapabilities) -> bool:
    sync = caps.get("textDocumentSync")
    if isinstance(sync, dict):
        return bool(sync.get("openClose", False))
    return isinstance(sync, int) and sync != T.TextDocumentSyncKind.None_


def save_options(caps: T.ServerCapabilities) -> tuple[bool, bool]:
    """``(send didSave, include text)``."""
    sync = caps.get("textDocumentSync")
    if isinstance(sync, int):
        # Number form: the spec leaves didSave unspecified; servers using it expect saves.
        return sync != T.TextDocumentSyncKind.None_, False
    if not isinstance(sync, dict):
        return False, False
    save = sync.get("save")
    if isinstance(save, dict):
        return True, bool(save.get("includeText", False))
    return bool(save), False


def supports(
    caps: Mapping[str, Any],
    feature: str,
    registrations: Mapping[str, T.Registration] | None = None,
    disabled: frozenset[str] | set[str] = frozenset(),
) -> bool:
    """Whether a server offers ``feature`` (statically or by dynamic registration)."""
    if feature in disabled or _PARENT.get(feature) in disabled:
        return False
    if feature == "diagnostics":
        return True
    key, method, flag = _FEATURE_CAPS[feature]
    if _offers(caps.get(key), flag):
        return True
    for reg in (registrations or {}).values():
        if reg.get("method") == method and _offers(reg.get("registerOptions") or True, flag):
            return True
    return False


def _offers(value: Any, flag: str | None) -> bool:
    if value is None or value is False:
        return False
    if flag is None:
        return True
    return isinstance(value, dict) and bool(value.get(flag))


def pulls_diagnostics(caps: Mapping[str, Any]) -> str | None:
    """The ``identifier`` to send (possibly ``""``) when the server answers
    ``textDocument/diagnostic`` (``diagnosticProvider``, static only: dynamic registration is
    not offered), else None."""
    opts = caps.get("diagnosticProvider")
    if opts is None or opts is False:
        return None
    ident = opts.get("identifier") if isinstance(opts, dict) else None
    return ident if isinstance(ident, str) else ""


def trigger_characters(caps: T.ServerCapabilities) -> tuple[list[str], list[str]]:
    """``(completion triggers, signature help triggers + retriggers)``."""
    comp = caps.get("completionProvider") or {}
    sig = caps.get("signatureHelpProvider") or {}
    return list(comp.get("triggerCharacters") or []), [
        *(sig.get("triggerCharacters") or []),
        *(sig.get("retriggerCharacters") or []),
    ]
