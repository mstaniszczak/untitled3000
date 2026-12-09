"""LSP 3.17 shapes used by the client, as ``TypedDict``\\ s (plain dicts at runtime).

Copied from the official specification; the dev-only package ``lsprotocol`` (generated from
the spec's meta model) is the reference, and ``tests/services/lsp/test_types_vs_lsprotocol.py``
checks every class here that has a same-named lsprotocol class: our keys are a subset of the
spec's, and required keys are required in both directions. Nested anonymous structures of the
3.17 spec use the names the meta model gives them (``ClientCompletionItemOptions`` …).

Rules for this module:

* Only the subset the editor uses — add fields from the spec when needed, never guess.
* Keys that the spec declares as required but nullable (``processId: integer | null``) are
  declared ``NotRequired`` here, because lsprotocol models them with a ``None`` default.
* No runtime logic beyond constants: the rest of the LSP stack refers to these names only,
  so replacing this module by lsprotocol later stays a one-module change.

Deliberately **no** ``from __future__ import annotations`` here: with postponed annotations
``TypedDict`` cannot see ``NotRequired`` (``__required_keys__`` would be wrong).
"""

from typing import Any, Literal, NotRequired, TypedDict

type LSPAny = Any
type DocumentUri = str
type URI = str
type ProgressToken = int | str
type PositionEncodingKind = Literal["utf-8", "utf-16", "utf-32"]


# -- enumerations (plain int/str constants: values arrive as plain JSON) -----------------------
class DiagnosticSeverity:
    Error = 1
    Warning = 2
    Information = 3
    Hint = 4


class DiagnosticTag:
    Unnecessary = 1
    Deprecated = 2


class CompletionItemKind:
    Text = 1
    Method = 2
    Function = 3
    Constructor = 4
    Field = 5
    Variable = 6
    Class = 7
    Interface = 8
    Module = 9
    Property = 10
    Unit = 11
    Value = 12
    Enum = 13
    Keyword = 14
    Snippet = 15
    Color = 16
    File = 17
    Reference = 18
    Folder = 19
    EnumMember = 20
    Constant = 21
    Struct = 22
    Event = 23
    Operator = 24
    TypeParameter = 25


class CompletionItemTag:
    Deprecated = 1


class CompletionTriggerKind:
    Invoked = 1
    TriggerCharacter = 2
    TriggerForIncompleteCompletions = 3


class SignatureHelpTriggerKind:
    Invoked = 1
    TriggerCharacter = 2
    ContentChange = 3


class InsertTextFormat:
    PlainText = 1
    Snippet = 2


class InsertTextMode:
    asIs = 1
    adjustIndentation = 2


class SymbolKind:
    File = 1
    Module = 2
    Namespace = 3
    Package = 4
    Class = 5
    Method = 6
    Property = 7
    Field = 8
    Constructor = 9
    Enum = 10
    Interface = 11
    Function = 12
    Variable = 13
    Constant = 14
    String = 15
    Number = 16
    Boolean = 17
    Array = 18
    Object = 19
    Key = 20
    Null = 21
    EnumMember = 22
    Struct = 23
    Event = 24
    Operator = 25
    TypeParameter = 26


class SymbolTag:
    Deprecated = 1


class TextDocumentSyncKind:
    None_ = 0
    Full = 1
    Incremental = 2


class FileChangeType:
    Created = 1
    Changed = 2
    Deleted = 3


class WatchKind:
    Create = 1
    Change = 2
    Delete = 4


class MessageType:
    Error = 1
    Warning = 2
    Info = 3
    Log = 4
    Debug = 5


class MarkupKind:
    PlainText = "plaintext"
    Markdown = "markdown"


class CodeActionKind:
    Empty = ""
    QuickFix = "quickfix"
    Refactor = "refactor"
    RefactorExtract = "refactor.extract"
    RefactorInline = "refactor.inline"
    RefactorRewrite = "refactor.rewrite"
    Source = "source"
    SourceOrganizeImports = "source.organizeImports"
    SourceFixAll = "source.fixAll"


class CodeActionTriggerKind:
    Invoked = 1
    Automatic = 2


class PrepareSupportDefaultBehavior:
    Identifier = 1


class LSPErrorCodes:
    """Error codes defined by LSP (JSON-RPC's own codes live in ``jsonrpc.ErrorCode``)."""

    ServerNotInitialized = -32002
    UnknownErrorCode = -32001
    RequestFailed = -32803
    ServerCancelled = -32802
    ContentModified = -32801
    RequestCancelled = -32800


# -- basic structures ---------------------------------------------------------------------------
class Position(TypedDict):
    line: int
    character: int


class Range(TypedDict):
    start: Position
    end: Position


class Location(TypedDict):
    uri: DocumentUri
    range: Range


class LocationLink(TypedDict):
    originSelectionRange: NotRequired[Range]
    targetUri: DocumentUri
    targetRange: Range
    targetSelectionRange: Range


class LocationUriOnly(TypedDict):
    uri: DocumentUri


class TextEdit(TypedDict):
    range: Range
    newText: str


class AnnotatedTextEdit(TypedDict):
    range: Range
    newText: str
    annotationId: str


class ChangeAnnotation(TypedDict):
    label: str
    needsConfirmation: NotRequired[bool]
    description: NotRequired[str]


class TextDocumentIdentifier(TypedDict):
    uri: DocumentUri


class VersionedTextDocumentIdentifier(TypedDict):
    uri: DocumentUri
    version: int


class OptionalVersionedTextDocumentIdentifier(TypedDict):
    uri: DocumentUri
    version: NotRequired[int | None]  # required-but-nullable in the spec


class TextDocumentItem(TypedDict):
    uri: DocumentUri
    languageId: str
    version: int
    text: str


class TextDocumentEdit(TypedDict):
    textDocument: OptionalVersionedTextDocumentIdentifier
    edits: list[TextEdit | AnnotatedTextEdit]


class CreateFileOptions(TypedDict):
    overwrite: NotRequired[bool]
    ignoreIfExists: NotRequired[bool]


class RenameFileOptions(TypedDict):
    overwrite: NotRequired[bool]
    ignoreIfExists: NotRequired[bool]


class DeleteFileOptions(TypedDict):
    recursive: NotRequired[bool]
    ignoreIfNotExists: NotRequired[bool]


class CreateFile(TypedDict):
    kind: Literal["create"]
    uri: DocumentUri
    options: NotRequired[CreateFileOptions]
    annotationId: NotRequired[str]


class RenameFile(TypedDict):
    kind: Literal["rename"]
    oldUri: DocumentUri
    newUri: DocumentUri
    options: NotRequired[RenameFileOptions]
    annotationId: NotRequired[str]


class DeleteFile(TypedDict):
    kind: Literal["delete"]
    uri: DocumentUri
    options: NotRequired[DeleteFileOptions]
    annotationId: NotRequired[str]


type DocumentChange = TextDocumentEdit | CreateFile | RenameFile | DeleteFile


class WorkspaceEdit(TypedDict):
    changes: NotRequired[dict[DocumentUri, list[TextEdit]]]
    documentChanges: NotRequired[list[DocumentChange]]
    changeAnnotations: NotRequired[dict[str, ChangeAnnotation]]


class MarkupContent(TypedDict):
    kind: Literal["plaintext", "markdown"]
    value: str


class MarkedStringWithLanguage(TypedDict):
    language: str
    value: str


type MarkedString = str | MarkedStringWithLanguage


class Command(TypedDict):
    title: str
    command: str
    tooltip: NotRequired[str]
    arguments: NotRequired[list[LSPAny]]


class WorkspaceFolder(TypedDict):
    uri: URI
    name: str


# -- diagnostics --------------------------------------------------------------------------------
class CodeDescription(TypedDict):
    href: URI


class DiagnosticRelatedInformation(TypedDict):
    location: Location
    message: str


class Diagnostic(TypedDict):
    range: Range
    severity: NotRequired[int]
    code: NotRequired[int | str]
    codeDescription: NotRequired[CodeDescription]
    source: NotRequired[str]
    message: str
    tags: NotRequired[list[int]]
    relatedInformation: NotRequired[list[DiagnosticRelatedInformation]]
    data: NotRequired[LSPAny]


class PublishDiagnosticsParams(TypedDict):
    uri: DocumentUri
    version: NotRequired[int]
    diagnostics: list[Diagnostic]


# pull diagnostics (textDocument/diagnostic)
class DocumentDiagnosticParams(TypedDict):
    textDocument: TextDocumentIdentifier
    identifier: NotRequired[str]
    previousResultId: NotRequired[str]


class FullDocumentDiagnosticReport(TypedDict):
    kind: Literal["full"]
    resultId: NotRequired[str]
    items: list[Diagnostic]


class UnchangedDocumentDiagnosticReport(TypedDict):
    kind: Literal["unchanged"]
    resultId: str


type DocumentDiagnosticReport = FullDocumentDiagnosticReport | UnchangedDocumentDiagnosticReport


class DiagnosticServerCancellationData(TypedDict):
    retriggerRequest: bool


# -- requests: params ---------------------------------------------------------------------------
class TextDocumentPositionParams(TypedDict):
    textDocument: TextDocumentIdentifier
    position: Position


class CompletionContext(TypedDict):
    triggerKind: int
    triggerCharacter: NotRequired[str]


class CompletionParams(TypedDict):
    textDocument: TextDocumentIdentifier
    position: Position
    context: NotRequired[CompletionContext]


class HoverParams(TypedDict):
    textDocument: TextDocumentIdentifier
    position: Position


class DefinitionParams(TypedDict):
    textDocument: TextDocumentIdentifier
    position: Position


class DeclarationParams(TypedDict):
    textDocument: TextDocumentIdentifier
    position: Position


class TypeDefinitionParams(TypedDict):
    textDocument: TextDocumentIdentifier
    position: Position


class ImplementationParams(TypedDict):
    textDocument: TextDocumentIdentifier
    position: Position


class ReferenceContext(TypedDict):
    includeDeclaration: bool


class ReferenceParams(TypedDict):
    textDocument: TextDocumentIdentifier
    position: Position
    context: ReferenceContext


class PrepareRenameParams(TypedDict):
    textDocument: TextDocumentIdentifier
    position: Position


class RenameParams(TypedDict):
    textDocument: TextDocumentIdentifier
    position: Position
    newName: str


class FormattingOptions(TypedDict):
    tabSize: int
    insertSpaces: bool
    trimTrailingWhitespace: NotRequired[bool]
    insertFinalNewline: NotRequired[bool]
    trimFinalNewlines: NotRequired[bool]


class DocumentFormattingParams(TypedDict):
    textDocument: TextDocumentIdentifier
    options: FormattingOptions


class DocumentRangeFormattingParams(TypedDict):
    textDocument: TextDocumentIdentifier
    range: Range
    options: FormattingOptions


class CodeActionContext(TypedDict):
    diagnostics: list[Diagnostic]
    only: NotRequired[list[str]]
    triggerKind: NotRequired[int]


class CodeActionParams(TypedDict):
    textDocument: TextDocumentIdentifier
    range: Range
    context: CodeActionContext


class ExecuteCommandParams(TypedDict):
    command: str
    arguments: NotRequired[list[LSPAny]]


class DocumentSymbolParams(TypedDict):
    textDocument: TextDocumentIdentifier


class WorkspaceSymbolParams(TypedDict):
    query: str


class SignatureHelpParams(TypedDict):
    textDocument: TextDocumentIdentifier
    position: Position
    context: NotRequired[SignatureHelpContext]


class CancelParams(TypedDict):
    id: int | str


# -- requests: results --------------------------------------------------------------------------
class CompletionItemLabelDetails(TypedDict):
    detail: NotRequired[str]
    description: NotRequired[str]


class InsertReplaceEdit(TypedDict):
    newText: str
    insert: Range
    replace: Range


class CompletionItem(TypedDict):
    label: str
    labelDetails: NotRequired[CompletionItemLabelDetails]
    kind: NotRequired[int]
    tags: NotRequired[list[int]]
    detail: NotRequired[str]
    documentation: NotRequired[str | MarkupContent]
    deprecated: NotRequired[bool]
    preselect: NotRequired[bool]
    sortText: NotRequired[str]
    filterText: NotRequired[str]
    insertText: NotRequired[str]
    insertTextFormat: NotRequired[int]
    insertTextMode: NotRequired[int]
    textEdit: NotRequired[TextEdit | InsertReplaceEdit]
    textEditText: NotRequired[str]
    additionalTextEdits: NotRequired[list[TextEdit]]
    commitCharacters: NotRequired[list[str]]
    command: NotRequired[Command]
    data: NotRequired[LSPAny]


class EditRangeWithInsertReplace(TypedDict):
    insert: Range
    replace: Range


class CompletionItemDefaults(TypedDict):
    commitCharacters: NotRequired[list[str]]
    editRange: NotRequired[Range | EditRangeWithInsertReplace]
    insertTextFormat: NotRequired[int]
    insertTextMode: NotRequired[int]
    data: NotRequired[LSPAny]


class CompletionList(TypedDict):
    isIncomplete: bool
    itemDefaults: NotRequired[CompletionItemDefaults]
    items: list[CompletionItem]


class Hover(TypedDict):
    contents: MarkupContent | MarkedString | list[MarkedString]
    range: NotRequired[Range]


class ParameterInformation(TypedDict):
    label: str | list[int]  # a string, or [start, end) offsets into the signature label
    documentation: NotRequired[str | MarkupContent]


class SignatureInformation(TypedDict):
    label: str
    documentation: NotRequired[str | MarkupContent]
    parameters: NotRequired[list[ParameterInformation]]
    activeParameter: NotRequired[int]


class SignatureHelp(TypedDict):
    signatures: list[SignatureInformation]
    activeSignature: NotRequired[int]
    activeParameter: NotRequired[int]


class SignatureHelpContext(TypedDict):
    triggerKind: int
    triggerCharacter: NotRequired[str]
    isRetrigger: bool
    activeSignatureHelp: NotRequired[SignatureHelp]


class PrepareRenamePlaceholder(TypedDict):
    range: Range
    placeholder: str


class PrepareRenameDefaultBehavior(TypedDict):
    defaultBehavior: bool


type PrepareRenameResult = Range | PrepareRenamePlaceholder | PrepareRenameDefaultBehavior


class CodeActionDisabled(TypedDict):
    reason: str


class CodeAction(TypedDict):
    title: str
    kind: NotRequired[str]
    diagnostics: NotRequired[list[Diagnostic]]
    isPreferred: NotRequired[bool]
    disabled: NotRequired[CodeActionDisabled]
    edit: NotRequired[WorkspaceEdit]
    command: NotRequired[Command]
    data: NotRequired[LSPAny]


class DocumentSymbol(TypedDict):
    name: str
    detail: NotRequired[str]
    kind: int
    tags: NotRequired[list[int]]
    deprecated: NotRequired[bool]
    range: Range
    selectionRange: Range
    children: NotRequired[list[DocumentSymbol]]


class SymbolInformation(TypedDict):
    name: str
    kind: int
    tags: NotRequired[list[int]]
    deprecated: NotRequired[bool]
    location: Location
    containerName: NotRequired[str]


class WorkspaceSymbol(TypedDict):
    name: str
    kind: int
    tags: NotRequired[list[int]]
    containerName: NotRequired[str]
    location: Location | LocationUriOnly
    data: NotRequired[LSPAny]


# -- document synchronisation -------------------------------------------------------------------
class DidOpenTextDocumentParams(TypedDict):
    textDocument: TextDocumentItem


class TextDocumentContentChangePartial(TypedDict):
    range: Range
    text: str


class TextDocumentContentChangeWholeDocument(TypedDict):
    text: str


type TextDocumentContentChangeEvent = (
    TextDocumentContentChangePartial | TextDocumentContentChangeWholeDocument
)


class DidChangeTextDocumentParams(TypedDict):
    textDocument: VersionedTextDocumentIdentifier
    contentChanges: list[TextDocumentContentChangeEvent]


class DidSaveTextDocumentParams(TypedDict):
    textDocument: TextDocumentIdentifier
    text: NotRequired[str]


class DidCloseTextDocumentParams(TypedDict):
    textDocument: TextDocumentIdentifier


class FileEvent(TypedDict):
    uri: DocumentUri
    type: int


class DidChangeWatchedFilesParams(TypedDict):
    changes: list[FileEvent]


class DidChangeConfigurationParams(TypedDict):
    settings: LSPAny


# -- server → client ----------------------------------------------------------------------------
class ConfigurationItem(TypedDict):
    scopeUri: NotRequired[URI]
    section: NotRequired[str]


class ConfigurationParams(TypedDict):
    items: list[ConfigurationItem]


class Registration(TypedDict):
    id: str
    method: str
    registerOptions: NotRequired[LSPAny]


class RegistrationParams(TypedDict):
    registrations: list[Registration]


class Unregistration(TypedDict):
    id: str
    method: str


class UnregistrationParams(TypedDict):
    unregisterations: list[Unregistration]  # sic: the spec keeps this typo


class RelativePattern(TypedDict):
    baseUri: WorkspaceFolder | URI
    pattern: str


class FileSystemWatcher(TypedDict):
    globPattern: str | RelativePattern
    kind: NotRequired[int]


class DidChangeWatchedFilesRegistrationOptions(TypedDict):
    watchers: list[FileSystemWatcher]


class LogMessageParams(TypedDict):
    type: int
    message: str


class ShowMessageParams(TypedDict):
    type: int
    message: str


class MessageActionItem(TypedDict):
    title: str


class ShowMessageRequestParams(TypedDict):
    type: int
    message: str
    actions: NotRequired[list[MessageActionItem]]


class ApplyWorkspaceEditParams(TypedDict):
    label: NotRequired[str]
    edit: WorkspaceEdit


class ApplyWorkspaceEditResult(TypedDict):
    applied: bool
    failureReason: NotRequired[str]
    failedChange: NotRequired[int]


class WorkDoneProgressCreateParams(TypedDict):
    token: ProgressToken


class ProgressParams(TypedDict):
    token: ProgressToken
    value: LSPAny


class WorkDoneProgressBegin(TypedDict):
    kind: Literal["begin"]
    title: str
    cancellable: NotRequired[bool]
    message: NotRequired[str]
    percentage: NotRequired[int]


class WorkDoneProgressReport(TypedDict):
    kind: Literal["report"]
    cancellable: NotRequired[bool]
    message: NotRequired[str]
    percentage: NotRequired[int]


class WorkDoneProgressEnd(TypedDict):
    kind: Literal["end"]
    message: NotRequired[str]


# -- initialize: server side --------------------------------------------------------------------
class SaveOptions(TypedDict):
    includeText: NotRequired[bool]


class TextDocumentSyncOptions(TypedDict):
    openClose: NotRequired[bool]
    change: NotRequired[int]
    willSave: NotRequired[bool]
    willSaveWaitUntil: NotRequired[bool]
    save: NotRequired[bool | SaveOptions]


class CompletionOptions(TypedDict):
    triggerCharacters: NotRequired[list[str]]
    allCommitCharacters: NotRequired[list[str]]
    resolveProvider: NotRequired[bool]
    workDoneProgress: NotRequired[bool]


class SignatureHelpOptions(TypedDict):
    triggerCharacters: NotRequired[list[str]]
    retriggerCharacters: NotRequired[list[str]]
    workDoneProgress: NotRequired[bool]


class CodeActionOptions(TypedDict):
    codeActionKinds: NotRequired[list[str]]
    resolveProvider: NotRequired[bool]
    workDoneProgress: NotRequired[bool]


class DiagnosticOptions(TypedDict):
    identifier: NotRequired[str]
    interFileDependencies: bool
    workspaceDiagnostics: bool


class RenameOptions(TypedDict):
    prepareProvider: NotRequired[bool]
    workDoneProgress: NotRequired[bool]


class ExecuteCommandOptions(TypedDict):
    commands: list[str]
    workDoneProgress: NotRequired[bool]


class WorkspaceFoldersServerCapabilities(TypedDict):
    supported: NotRequired[bool]
    changeNotifications: NotRequired[str | bool]


class WorkspaceOptions(TypedDict):
    workspaceFolders: NotRequired[WorkspaceFoldersServerCapabilities]


class ServerCapabilities(TypedDict):
    """The subset we read; ``*Provider`` values that are option objects are only checked for
    truthiness or the keys typed in the option classes above."""

    positionEncoding: NotRequired[str]
    textDocumentSync: NotRequired[TextDocumentSyncOptions | int]
    completionProvider: NotRequired[CompletionOptions]
    hoverProvider: NotRequired[bool | dict[str, Any]]
    signatureHelpProvider: NotRequired[SignatureHelpOptions]
    declarationProvider: NotRequired[bool | dict[str, Any]]
    definitionProvider: NotRequired[bool | dict[str, Any]]
    typeDefinitionProvider: NotRequired[bool | dict[str, Any]]
    implementationProvider: NotRequired[bool | dict[str, Any]]
    referencesProvider: NotRequired[bool | dict[str, Any]]
    documentSymbolProvider: NotRequired[bool | dict[str, Any]]
    codeActionProvider: NotRequired[bool | CodeActionOptions]
    workspaceSymbolProvider: NotRequired[bool | dict[str, Any]]
    documentFormattingProvider: NotRequired[bool | dict[str, Any]]
    documentRangeFormattingProvider: NotRequired[bool | dict[str, Any]]
    renameProvider: NotRequired[bool | RenameOptions]
    diagnosticProvider: NotRequired[DiagnosticOptions]
    executeCommandProvider: NotRequired[ExecuteCommandOptions]
    workspace: NotRequired[WorkspaceOptions]
    experimental: NotRequired[LSPAny]


class ServerInfo(TypedDict):
    name: str
    version: NotRequired[str]


class InitializeResult(TypedDict):
    capabilities: ServerCapabilities
    serverInfo: NotRequired[ServerInfo]


# -- initialize: client side --------------------------------------------------------------------
class ClientInfo(TypedDict):
    name: str
    version: NotRequired[str]


class GeneralClientCapabilities(TypedDict):
    positionEncodings: NotRequired[list[str]]


class WorkspaceEditClientCapabilities(TypedDict):
    documentChanges: NotRequired[bool]
    resourceOperations: NotRequired[list[str]]
    failureHandling: NotRequired[str]
    normalizesLineEndings: NotRequired[bool]


class DidChangeConfigurationClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]


class DidChangeWatchedFilesClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    relativePatternSupport: NotRequired[bool]


class ClientSymbolKindOptions(TypedDict):
    valueSet: NotRequired[list[int]]


class ClientSymbolTagOptions(TypedDict):
    valueSet: list[int]


class WorkspaceSymbolClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    symbolKind: NotRequired[ClientSymbolKindOptions]
    tagSupport: NotRequired[ClientSymbolTagOptions]


class ExecuteCommandClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]


class DiagnosticWorkspaceClientCapabilities(TypedDict):
    refreshSupport: NotRequired[bool]


class WorkspaceClientCapabilities(TypedDict):
    applyEdit: NotRequired[bool]
    workspaceEdit: NotRequired[WorkspaceEditClientCapabilities]
    didChangeConfiguration: NotRequired[DidChangeConfigurationClientCapabilities]
    didChangeWatchedFiles: NotRequired[DidChangeWatchedFilesClientCapabilities]
    symbol: NotRequired[WorkspaceSymbolClientCapabilities]
    executeCommand: NotRequired[ExecuteCommandClientCapabilities]
    workspaceFolders: NotRequired[bool]
    configuration: NotRequired[bool]
    diagnostics: NotRequired[DiagnosticWorkspaceClientCapabilities]


class ClientShowMessageActionItemOptions(TypedDict):
    additionalPropertiesSupport: NotRequired[bool]


class ShowMessageRequestClientCapabilities(TypedDict):
    messageActionItem: NotRequired[ClientShowMessageActionItemOptions]


class WindowClientCapabilities(TypedDict):
    workDoneProgress: NotRequired[bool]
    showMessage: NotRequired[ShowMessageRequestClientCapabilities]


class TextDocumentSyncClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    willSave: NotRequired[bool]
    willSaveWaitUntil: NotRequired[bool]
    didSave: NotRequired[bool]


class ClientCompletionItemResolveOptions(TypedDict):
    properties: list[str]


class CompletionItemTagOptions(TypedDict):
    valueSet: list[int]


class ClientCompletionItemOptions(TypedDict):
    snippetSupport: NotRequired[bool]
    commitCharactersSupport: NotRequired[bool]
    documentationFormat: NotRequired[list[str]]
    deprecatedSupport: NotRequired[bool]
    preselectSupport: NotRequired[bool]
    tagSupport: NotRequired[CompletionItemTagOptions]
    insertReplaceSupport: NotRequired[bool]
    resolveSupport: NotRequired[ClientCompletionItemResolveOptions]
    labelDetailsSupport: NotRequired[bool]


class ClientCompletionItemOptionsKind(TypedDict):
    valueSet: NotRequired[list[int]]


class CompletionListCapabilities(TypedDict):
    itemDefaults: NotRequired[list[str]]


class CompletionClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    completionItem: NotRequired[ClientCompletionItemOptions]
    completionItemKind: NotRequired[ClientCompletionItemOptionsKind]
    contextSupport: NotRequired[bool]
    completionList: NotRequired[CompletionListCapabilities]


class HoverClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    contentFormat: NotRequired[list[str]]


class ClientSignatureParameterInformationOptions(TypedDict):
    labelOffsetSupport: NotRequired[bool]


class ClientSignatureInformationOptions(TypedDict):
    documentationFormat: NotRequired[list[str]]
    parameterInformation: NotRequired[ClientSignatureParameterInformationOptions]
    activeParameterSupport: NotRequired[bool]


class SignatureHelpClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    signatureInformation: NotRequired[ClientSignatureInformationOptions]
    contextSupport: NotRequired[bool]


class DefinitionClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    linkSupport: NotRequired[bool]


class DeclarationClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    linkSupport: NotRequired[bool]


class TypeDefinitionClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    linkSupport: NotRequired[bool]


class ImplementationClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    linkSupport: NotRequired[bool]


class ReferenceClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]


class DocumentSymbolClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    symbolKind: NotRequired[ClientSymbolKindOptions]
    hierarchicalDocumentSymbolSupport: NotRequired[bool]
    tagSupport: NotRequired[ClientSymbolTagOptions]


class ClientCodeActionKindOptions(TypedDict):
    valueSet: list[str]


class ClientCodeActionLiteralOptions(TypedDict):
    codeActionKind: ClientCodeActionKindOptions


class ClientCodeActionResolveOptions(TypedDict):
    properties: list[str]


class CodeActionClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    codeActionLiteralSupport: NotRequired[ClientCodeActionLiteralOptions]
    isPreferredSupport: NotRequired[bool]
    disabledSupport: NotRequired[bool]
    dataSupport: NotRequired[bool]
    resolveSupport: NotRequired[ClientCodeActionResolveOptions]


class DocumentFormattingClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]


class DocumentRangeFormattingClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]


class RenameClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    prepareSupport: NotRequired[bool]
    prepareSupportDefaultBehavior: NotRequired[int]


class ClientDiagnosticsTagOptions(TypedDict):
    valueSet: list[int]


class PublishDiagnosticsClientCapabilities(TypedDict):
    relatedInformation: NotRequired[bool]
    tagSupport: NotRequired[ClientDiagnosticsTagOptions]
    versionSupport: NotRequired[bool]
    codeDescriptionSupport: NotRequired[bool]
    dataSupport: NotRequired[bool]


class DiagnosticClientCapabilities(TypedDict):
    dynamicRegistration: NotRequired[bool]
    relatedDocumentSupport: NotRequired[bool]
    relatedInformation: NotRequired[bool]
    tagSupport: NotRequired[ClientDiagnosticsTagOptions]
    codeDescriptionSupport: NotRequired[bool]
    dataSupport: NotRequired[bool]


class TextDocumentClientCapabilities(TypedDict):
    synchronization: NotRequired[TextDocumentSyncClientCapabilities]
    completion: NotRequired[CompletionClientCapabilities]
    hover: NotRequired[HoverClientCapabilities]
    signatureHelp: NotRequired[SignatureHelpClientCapabilities]
    declaration: NotRequired[DeclarationClientCapabilities]
    definition: NotRequired[DefinitionClientCapabilities]
    typeDefinition: NotRequired[TypeDefinitionClientCapabilities]
    implementation: NotRequired[ImplementationClientCapabilities]
    references: NotRequired[ReferenceClientCapabilities]
    documentSymbol: NotRequired[DocumentSymbolClientCapabilities]
    codeAction: NotRequired[CodeActionClientCapabilities]
    formatting: NotRequired[DocumentFormattingClientCapabilities]
    rangeFormatting: NotRequired[DocumentRangeFormattingClientCapabilities]
    rename: NotRequired[RenameClientCapabilities]
    publishDiagnostics: NotRequired[PublishDiagnosticsClientCapabilities]
    diagnostic: NotRequired[DiagnosticClientCapabilities]


class ClientCapabilities(TypedDict):
    workspace: NotRequired[WorkspaceClientCapabilities]
    textDocument: NotRequired[TextDocumentClientCapabilities]
    window: NotRequired[WindowClientCapabilities]
    general: NotRequired[GeneralClientCapabilities]


class InitializeParams(TypedDict):
    processId: NotRequired[int | None]  # required-but-nullable in the spec
    clientInfo: NotRequired[ClientInfo]
    locale: NotRequired[str]
    rootUri: NotRequired[DocumentUri | None]  # required-but-nullable in the spec
    initializationOptions: NotRequired[LSPAny]
    capabilities: ClientCapabilities
    trace: NotRequired[Literal["off", "messages", "verbose"]]
    workspaceFolders: NotRequired[list[WorkspaceFolder] | None]


class InitializedParams(TypedDict):
    pass
