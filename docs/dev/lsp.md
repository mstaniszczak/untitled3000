# Language servers (LSP client)

Own JSON-RPC client + hand-written `TypedDict`s (copied from the LSP specification; a dev-only
test compares them with `lsprotocol`).
Everything lives in `src/untitled3000/services/lsp/` and is wx-free.

## Layers

| Module | Role | Knows |
|---|---|---|
| `core/positions.py` | UTF-8 byte column ↔ utf-16 / utf-32 / utf-8 units within a line, `advance` over text, CR/LF-aware line splitting | nothing LSP |
| `core/jsonrpc.py` | sans-IO JSON-RPC 2.0: `Content-Length` framing, id correlation, server requests, batches, `$/cancelRequest` | plain JSON only (guard test: imports nothing of ours) |
| `types.py` | `TypedDict`s + constants for the LSP 3.17 subset we use | the spec (checked against lsprotocol, dev-only) |
| `capabilities.py` | client capabilities we announce, `initialize` params, reading server capabilities (`supports`, sync kind, encoding) | types |
| `uris.py` | `file:` URI ↔ path, `uri_key` (one key for every spelling) | — |
| `documents.py` | `DocumentMirror`: text copy fed with Scintilla edits; `Change.range(encoding)` | positions |
| `convert.py` | position (and URI) conversion of every shape we use, normalisation of results | types, positions |
| `globs.py` | LSP glob patterns (watched files), case-insensitive on Windows; a pattern that does not compile matches nothing (logged once) | `core/globs.py` (the pattern syntax) |
| `watched.py` | file watcher tree events → `(uri, FileChangeType)` (a move: deleted + created), `coalesce` (one change per file), `watch_match` (does a server's registered watcher want a change) | `core/watch.py` events |
| `servers.py` | `ServerSpec`, command resolution, `specs_from_settings`, `workspace/configuration` lookup, clangd options / `effective_command`, `wire_language_id` | `core/toolchain.py`, `core/cpp.py` |
| `services/rpc/` | shared with the DAP client: `StreamTransport` (spawn — no console window, job object —, read loop into a sans-IO connection, stderr drain into the client's logger + tail, writes, end of stream, kill / close) and `PendingRequests` (futures by id, timeout / cancel with an `on_abandon` hook, `fail_all`) | `services/process.py` only |
| `client.py` | `LanguageClient`: one server process on a `StreamTransport` + `PendingRequests` (composition): `initialize` / `initialized`, `$/cancelRequest` both ways, built-in server requests, `shutdown` / `exit` | jsonrpc, capabilities, rpc |
| `events.py` | event dataclasses for the UI sink | types |
| `manager.py` | `LspManager`: the UI-facing API and the stateful core — document sync (`didOpen` / `didChange` debounce / `didSave` / `didClose`), server lifecycle (start, crash backoff, give-up, trust, `update_specs`, settings overlays), diagnostics and progress notifications, `workspace/didChangeWatchedFiles` forwarding. Composes the five modules below; re-exports (`__all__`) `StaleEditError`, `LspError`, `missing_message`, `MAX_CRASHES` / `CRASH_WINDOW` / `RESTART_BACKOFF`, `ORIGINS_LIMIT`, `Sink`, `Triggers` | all of the above |
| `state.py` | `Doc` (open document: mirror, version, pending changes, stamps), `Server` (spec, client, crash history, opened docs, diagnostics per document), `Origin` (which server produced a converted result) | documents, client, servers |
| `mapping.py` | `Positions`: UI UTF-8 positions ↔ a server's encoding, `ui_uri`; reads closed files through a small mtime / size cache (`file_lines`) | convert, state |
| `routing.py` | `first` (first non-empty answer in configured order) and `gather` (concatenate) over several servers; soft errors (`RequestCancelled`, `ContentModified`) are not logged | client, state |
| `requests.py` | `Requests`: the fourteen UI requests (completion … `switch_source_header`), picking capable servers (`_capable`, waits for starting ones), the table remembering which server produced a result (`resolve`, code action diagnostics). Gets the manager's state through constructor callables, not the manager | routing, mapping, convert, state |
| `server_requests.py` | `ServerRequests`: `workspace/applyEdit` (with the stale-version checks, `StaleEditError`) and `window/showMessageRequest` answered through the event sink | mapping, events, state |

Swapping `types.py` for lsprotocol later touches `types.py` (and the places that build dicts
literally), not the transport: `jsonrpc.py` never sees LSP types and the rest refers to the
type names only.

## Threading

- All manager/client state lives on the `AsyncRuntime` loop thread.
- **Document sync calls** (`open`, `change`, `change_many`, `resync`, `save`, `close`,
  `files_changed`, `update_specs`) are made on the GUI thread. They only enqueue with
  `loop.call_soon_threadsafe` — non-blocking, thread-safe, order-preserving (one FIFO).
- **Requests** return `concurrent.futures.Future`. `future.cancel()` cancels the asyncio task,
  which sends `$/cancelRequest` for every outstanding server request. Wrap results for the GUI
  with `Future.add_done_callback` + `dispatcher.post` (or `run_async`-style helpers).
- **Events** go to the `sink` callable **on the loop thread**; the UI passes
  `lambda ev: dispatcher.post(lambda: handle(ev))`.
- Snapshots safe from any thread: `server_states()`, `trigger_characters(language_id)`.
- stderr of every server is drained continuously into the `untitled3000.services.lsp.client`
  logger (debug); the last 20 lines go into the "crashed" state message.

## Positions contract (UI ↔ manager)

Every position the UI sends or receives is **UTF-8 `(line, byte column)`** — Scintilla's
model — in the usual LSP shapes: `Position.character` is the UTF-8 byte column. The manager
converts per server with the negotiated `positionEncoding` (we offer
`["utf-8", "utf-16", "utf-32"]`; no answer = utf-16):

- open documents: from the mirror;
- files that are not open (definition targets, references, workspace edits, related
  diagnostic info): read from disk in the executor, once per request, only if the server
  does not speak UTF-8;
- columns past the end of a line are clamped; a column inside a character rounds down.

**Lines** are split in one place, `core/lines.py`: only `\n`, `\r\n` and `\r` break a line, as in
Scintilla and LSP. `split_lines(text)` follows the editor (a trailing break leaves one empty
last line, `""` is one line); `content_lines(text)` has no phantom last line (`""` is no
line) and is for comparing / rewriting whole lines; `keepends=True` keeps the terminators.
Never use `str.splitlines()` on document text whose line numbers matter: it also breaks on
`\x0b`, `\x0c`, `\x1c`-`\x1e`, `\x85`, U+2028 and U+2029, so numbers drift from the editor's
(`tests/core/test_no_splitlines.py` guards the modules that matter; it is fine for process
output, config text and logs).

Other normalisations the UI can rely on:

- URIs in results are the URI the document was opened with (servers answer with their own
  spelling, e.g. basedpyright's `file:///c%3A/…`), other files get `path_to_uri` spelling.
  Compare URIs with `uris.uri_key()` anyway.
- definition / declaration / type definition / implementation / references → `list[Location]`
  (a `LocationLink` becomes `{uri: targetUri, range: targetSelectionRange}`);
- completion → `CompletionList | None` with `itemDefaults` folded into every item and any
  `InsertReplaceEdit` turned into a `TextEdit` (its *insert* range);
- signature help: `ParameterInformation.label` offsets `[start, end]` are **UTF-8 byte
  offsets into the signature label** (what `CallTipSetHighlight` takes);
- `prepare_rename` → `Range | {range, placeholder} | {defaultBehavior: true} | None`
  (`defaultBehavior` also when the renaming server has no prepare support).

## API (`LspManager`)

```python
LspManager(runtime, root, specs, sink, *, change_debounce=0.1, request_timeout=10.0)

# GUI thread, non-blocking
open(uri, language_id, text, stamp=None)    # starts matching servers lazily
change(uri, line, col, deleted, inserted, stamp=None)   # one Scintilla modification
change_many(uri, [(line, col, deleted, inserted), ...])
resync(uri, text, stamp=None)           # whole text (reload, after ResyncNeededEvent)
save(uri, text=None)
close(uri)
files_changed([(uri, FileChangeType), ...])   # → didChangeWatchedFiles (registered globs)
update_specs(specs)                     # settings changed (see below)
set_overlay(name, settings | None, language="python")  # editor-added settings
configure(change_debounce=None, request_timeout=None)
server_states() -> dict[str, ServerState]
trigger_characters(language_id) -> (completion chars, signature chars)

# requests → concurrent.futures.Future
completion(uri, pos, context=None) -> CompletionList | None
completion_resolve(item) -> CompletionItem          # pass the item object you received
hover(uri, pos) -> Hover | None
signature_help(uri, pos, context=None) -> SignatureHelp | None
definition / declaration / type_definition / implementation(uri, pos) -> list[Location]
references(uri, pos, include_declaration=True) -> list[Location]
prepare_rename(uri, pos) -> PrepareRenameResult | None
rename(uri, pos, new_name) -> WorkspaceEdit | None
formatting(uri, options) -> list[TextEdit]
range_formatting(uri, range, options) -> list[TextEdit]
code_actions(uri, range, diagnostics=None, only=None, trigger_kind=None)
    -> list[CodeAction | Command]
code_action_resolve(action) -> CodeAction           # pass the action object you received
execute_command(command, arguments=None) -> Any
document_symbols(uri) -> list[DocumentSymbol] | list[SymbolInformation]
workspace_symbols(query) -> list[SymbolInformation | WorkspaceSymbol]
switch_source_header(uri) -> str | None   # clangd extension, see "clangd" below
stop() -> Future[None]                  # shutdown (≤ 2 s) → exit → kill tree
```

Errors: an error response raises `jsonrpc.ResponseError` (`manager.LspError`, with `code`,
`message`, `data`); `TimeoutError` after `request_timeout`; `client.ServerNotRunning` (a
`ConnectionError`) when the server died. Requests for which no server is capable resolve to
the empty value (`None` / `[]`), they do not fail.

`completion_resolve` / `code_action_resolve` find the originating server (and its original,
unconverted object) by the identity of the object the UI got — pass that same object back.
A copy is returned unchanged.

**Stamps and versions.** `stamp` is the UI's counter of the text after a change (the view's
`change_counter`). The manager keeps the last one per document and the one of the text it
last sent to the servers (`synced_stamp`). A `workspace/applyEdit` whose
`TextDocumentEdit.version` is not the document's current version (or that names a document
out of sync) is answered `applied: false` at once; otherwise `ApplyEditRequest.stamps`
carries `{uri: synced_stamp}` of the open documents it touches — the UI applies it only
while each view's counter still equals that stamp. `rename` and `code_action_resolve`
raise `manager.StaleEditError` (message *"… the file changed — run it again"*) for a
version mismatch.

## Events (`events.py`)

| Event | When | Fields |
|---|---|---|
| `DiagnosticsEvent` | `publishDiagnostics` of one server; replaces that server's list for the uri | `uri, server, version, diagnostics` |
| `ServerStateEvent` | `starting` → `running` → `stopped`; `crashed` (+ `will_restart`) | `server, state, message, will_restart` |
| `LogMessageEvent` / `ShowMessageEvent` | `window/logMessage` / `window/showMessage` | `server, type, message` |
| `ProgressEvent` | `$/progress` begin/report/end (status bar spinner) | `server, token, kind, title, message, percentage, cancellable` |
| `ResyncNeededEvent` | an edit did not match the mirror | `uri, reason` → call `resync(uri, text)` |
| `ApplyEditRequest` | `workspace/applyEdit` (already checked against the documents' versions) | `server, edit, label, stamps`, `reply(applied, failure=None)` |
| `ShowMessageRequest` | `window/showMessageRequest` | `server, type, message, actions`, `reply(action or None)` |

`reply` is thread-safe and one-shot. When a server crashes its diagnostics are withdrawn (an
empty `DiagnosticsEvent` per uri).

Handled without the UI: `workspace/configuration` (spec settings by dotted section),
`client/registerCapability` / `unregisterCapability` (stored; used for watched files and for
routing), `window/workDoneProgress/create`, `workspace/workspaceFolders`; anything else →
`MethodNotFound`.

## Document sync

- The manager keeps a `DocumentMirror` per open document (keyed by `uri_key`). Each
  `change` is verified (`deleted` must be the mirror's text at that position) and recorded
  as a `Change` that can produce its range in any encoding, computed against the text
  *before* the edit. Edits that split or join a CRLF are widened to the whole pair (a
  position between CR and LF has no LSP coordinates).
- Changes are debounced (`lsp.change_debounce_ms`, resets on each edit) and flushed
  immediately before any request on the document (before workspace requests and commands:
  all documents). One `didChange` per flush, version + 1; incremental when the server
  supports it, else the mirror's full text.
- A mismatch → warning in the log, the pending changes are flushed, the document is marked
  desynced (further edits ignored) and `ResyncNeededEvent` is emitted.
- A server that becomes ready (first start or restart) gets `didOpen` with the current text
  of every open document of its languages.
- **Watched files**: the project's tree watch (`ui/project_index.py`, the same events as the
  file index; ignored paths and remote roots send none) calls `LspHub.tree_event`, which
  queues `watched.file_changes(ev)` per project and sends them after `FS_EVENTS_DELAY`
  (0.3 s, one timer) through `watched.coalesce` to `manager.files_changed`. The manager
  sends each server the changes its `workspace/didChangeWatchedFiles` registrations match
  (glob + `kind`); a malformed watcher matches nothing. `Rescan` events (lost events) are
  not forwarded — the servers cannot be told what changed.

## Routing

- Servers are asked in **configured order** (`lsp.servers` order = `specs` order).
- Single-answer requests (completion, hover, signature help, definition…, rename,
  formatting, document symbols) go to all capable servers *at once*; the first non-empty
  answer in configured order wins, the rest are cancelled.
- Code actions and workspace symbols are merged (configured order).
- TypeScript: the built-in `typescript` server runs `tsc --lsp --stdio` (TypeScript 7). `resolve_command` searches the project's `node_modules/.bin` (trusted folders only, after the venv, before `PATH`; Windows finds `tsc.cmd` through `PATHEXT`). Before the first start the manager runs `tsc --version` once per resolved program in the async runtime (`_check_tsc`, `process.run`, cached in `LspManager._tsc_versions`); a major below `TSC_MIN_MAJOR` (7) becomes a `missing` state with `tsc_old_message`, an unreadable version is tried anyway. `missing_message` gives an npm hint for npm tools (`NPM_PACKAGES`). `wire_language_id` sends `typescript` / `typescriptreact` / `javascriptreact` / `javascript` by extension for the one `javascript` syntax. A server's `languages` may hold syntax ids or those wire ids: `ServerSpec.handles(language_id, uri)` matches a file by either (`["typescript"]` serves `.ts` only, `["javascript"]` every JS-family file as before); decisions made without a file (start triggers, settings overlays, `hub.handles`) use `ServerSpec.syntax_ids` (wire ids mapped back by `WIRE_SYNTAX`). `_check_tsc` resolves the command again after `tsc --version` (a trust change meanwhile must not start the program found under the old trust); `LspManager.retry_missing` (called by *LSP: Restart Language Servers*) clears the version cache and the give-up of missing servers. `trigger_characters(language_id, uri)` and `hub.handles(language, path)` match by file when it is known; the file-less forms (`hub.servers_for`, `trigger_characters(language_id)`) accept any server that can serve some file of the syntax. A `missing` server whose message contains `TSC_OLD_MARK` (tsc before 7) is shown by the status bar as `typescript: tsc older than 7` instead of `not installed`.
- Pull diagnostics (LSP 3.17): the client advertises `textDocument.diagnostic` (no dynamic registration, no related documents) and `workspace.diagnostics.refreshSupport`. For a server with a static `diagnosticProvider` (`capabilities.pulls_diagnostics`) the manager requests `textDocument/diagnostic` right after each `didOpen` / `didChange` (the existing debounce) / `didSave` / `resync` it sent (`LspManager._pull`), with `identifier` and the last `resultId` as `previousResultId` (`Server.pull_ids`). A `full` report goes through the same path as `publishDiagnostics` (`_publish`: `raw_diagnostics`, UTF-8 conversion, `DiagnosticsEvent`), skipped when it equals what that server already pushed (no duplicate for a server that does both); `unchanged` keeps the old items. A newer pull for the same document cancels the one in flight (`$/cancelRequest`, `Server.pull_tasks`); errors are logged and never fatal; `workspace/diagnostic/refresh` (answered in `server_requests.py`) pulls every open document again. A `ContentModified` or `ServerCancelled` (with `retriggerRequest`) answer is repeated once after `PULL_RETRY_DELAY` if the document is unchanged; any other error is only logged; a malformed report (not an object, no `kind`, no `items` list) is logged and ignored; an answer for older text (version moved, changes pending, document closed) is dropped without storing its `resultId`. Refresh requests are coalesced by `REFRESH_DEBOUNCE` (200 ms). `relatedDocuments` is not requested, so ignored; `workspaceDiagnostics` is not used. Push-only servers behave as before.
- Diagnostics are kept and emitted per (uri, server). `code_actions(diagnostics=None)` gives
  each server its own diagnostics overlapping the range; diagnostic objects from a
  `DiagnosticsEvent` are routed back (as the server's original) to the server that sent them.
- "Capable" = static capability or dynamic registration, minus `disabled_features`
  (`capabilities.FEATURES`: completion, completion_resolve, hover, signature_help,
  definition, declaration, type_definition, implementation, references, rename,
  prepare_rename, formatting, range_formatting, code_actions, code_action_resolve,
  execute_command, document_symbols, workspace_symbols, diagnostics). Disabling a feature
  disables its `*_resolve` / `prepare_*` sub-feature.
- `execute_command` goes to the server that advertises the command.

## Server lifecycle

- Lazy start on the first opened document of a matching language. At startup that is the
  active restored tab, built after the first paint (lazy tabs, `docs/dev/sessions.md`), so
  servers never compete with building the window; spawning runs on the loop thread.
- States (`ServerStateEvent`): `starting` (resolving + spawning) → `initializing` (the
  process runs, `ClientHooks.on_spawned`; message `pid N`; `initialize` pending) →
  `running` → `stopped`; `crashed` (+ `will_restart`). Requests to a server that is still
  starting wait inside the manager for at most `lsp.request_timeout_s` (`_wait_ready`).
- `describe()` → future of `ServerDetails` (state, pid, resolved command, server name /
  version, position encoding, stderr tail) for the details tab.
- `argv[0]` resolution (`servers.resolve_command`): a command with a directory part is used
  as is (never replaced) → project `.venv` / `venv` (`Scripts` / `bin`) → `PATH` → the
  programs **bundled** with an installed build (`core.bundled.program`: `ruff` →
  `<tools>/ruff/ruff[.exe]`, `basedpyright-langserver` → `<tools>/node/node[.exe]
  <tools>/basedpyright/langserver.index.js`, the configured arguments appended; nothing
  when running from source) → the editor's own environment (directory of `sys.executable`)
  → LLVM folders (clangd). Not found → `missing`, no retries. `ServerDetails.bundled` marks
  a server that runs from the bundle (details tab: `source: bundled with the editor`).
- **Settings overlays** (`set_overlay(name, tree, language=…)`): settings the editor
  adds for one project on top of the spec — Docker support puts the copied container
  packages into `basedpyright.analysis.extraPaths` this way
  ([docker](docker.md#language-servers-container-packages)).
  `servers.merge_overlay`: objects merge recursively, lists are concatenated (the
  spec's items first, no duplicates), for anything else the spec's value wins. An
  overlay's `basedpyright.analysis` goes to `python.analysis` when the spec uses only
  that older section (basedpyright reads `python.analysis` only without a
  `basedpyright.analysis`). Several overlays apply in name order. A change re-sends
  the settings with `workspace/didChangeConfiguration` (a server still starting gets
  them in its `workspace/configuration` answers) — no restart; basedpyright re-reads
  its configuration and re-resolves the imports.
- Python servers get `python.pythonPath` in their settings (unless set) — the key
  basedpyright reads via `workspace/configuration`: the project venv's interpreter; without
  one nothing when `python` is on `PATH` (the server finds it), else the bundled Python
  (`servers.fallback_python`).
- Crash (process exit, failed `initialize`, 30 s initialize timeout) → restart after
  0.5 s · 2^(n−1); at the 3rd crash within 60 s the server stays down (`crashed`,
  `will_restart=False`).
- `stop()`: `shutdown` (2 s) → `exit` → wait ≤ 1 s → kill the process tree (job object).
- Transport mechanics (`services/rpc/`, shared with the DAP client): a request's future lives
  in `PendingRequests` until its answer; a timeout or a cancelled awaiting task forgets it
  and sends `$/cancelRequest` (unless the server is gone); the end of stdout fails every
  pending request with `ServerNotRunning("<name> exited (code N)")` and — unless `stop()`
  asked for it — reports the exit with the stderr tail (`ClientHooks.on_exit`). A failing
  read loop is logged and treated as the end of the server; the transport kills its process
  tree first (`kill_on_reader_error=True`), so it cannot linger next to its restarted
  successor. Stop while the process is being spawned kills it as soon as the spawn returns
  (review D-12).

## Settings

`lsp.enabled`, `lsp.change_debounce_ms`, `lsp.request_timeout_s`, `lsp.servers` (see the
generated settings reference). `lsp.servers` is replaced as a whole by a higher settings
layer (like `files.associations`). Build specs with
`servers.specs_from_settings(settings.get("lsp.servers"))`; on a settings change call
`manager.update_specs(specs)` (+ `configure(...)` for the timing keys): settings-only changes
become `workspace/didChangeConfiguration`; command/env/languages/initialization option
changes restart the server; removed or disabled servers are stopped.

## clangd (C / C++)

Declared in `lsp.servers.clangd` (`command: ["clangd"]`, languages `cpp`, `c`). Everything
clangd-specific is in `servers.py`; the manager and client stay generic.

- **Finding it**: `resolve_command` tries the LLVM install folders
  (`core/toolchain.llvm_bin_dirs`: `%ProgramFiles%/LLVM/bin`, Scoop, Homebrew `llvm`, Xcode /
  CLT, `/usr/lib/llvm-N/bin`) after the usual places, for `clangd*` / `clang-format*` only.
- **Options** (`lsp.clangd`, a separate section so a project can set single keys without
  replacing `lsp.servers`): the hub calls `specs_from_settings(servers, clangd=...)`, which
  runs `apply_clangd_options` on every spec whose program stem starts with `clangd`:
  `path` replaces `argv[0]`; `--background-index[=false]`, `--header-insertion=`,
  `--clang-tidy`, `--query-driver=a,b`, `--compile-commands-dir=`, `args` are appended unless
  the command already has that flag (the user's command wins); `fallback_flags` →
  `initializationOptions.fallbackFlags`. A changed option changes the command → restart.
- **Per project** (`effective_command(spec, root)`, called by the manager before
  `resolve_command`): a relative `--compile-commands-dir` becomes absolute against the
  project; without one, `core/cpp.find_compile_commands_dir` looks for the newest
  `compile_commands.json` in build trees clangd does not search itself (`build/*`,
  `out/build/*`, `out/*`, `cmake-build-*`, `builddir`, …) — only when the root,
  `build/compile_commands.json` and `compile_flags.txt` are absent (then clangd's own
  per-file search, which supports nested projects, is better).
- **Positions**: clangd 21 answers `positionEncoding: "utf-8"` to our LSP 3.17
  `general.positionEncodings` offer → no conversion (the pre-3.17 `offsetEncoding`
  extension is not needed and not sent).
- **languageId**: the editor has one C/C++ syntax (`cpp`); `wire_language_id` announces
  `.c` files as `c` in `didOpen`. clangd ignores `languageId` (the compile command decides
  C vs C++: a `.c` file missing from the database inherits a neighbour's `clang++` command
  and is parsed as C++ — seen in `test_real_clangd.py`), other servers may not.
- **switchSourceHeader**: `textDocument/switchSourceHeader` (param: a
  `TextDocumentIdentifier`, result: a URI or null) is a clangd extension that no capability
  announces. `LspManager.switch_source_header(uri)` asks every ready server of the
  document's language (MethodNotFound = no answer, first non-null in configured order
  wins), unless `"switch_source_header"` is in the spec's `disabled_features` (accepted
  there although it is not in `capabilities.FEATURES`). The UI command
  `lsp.switch_header_source` (Alt+O, `features.switch_header_source`) falls back to
  `core/cpp.find_counterpart` (same stem in the same folder, then `include` ↔ `src`) in the
  executor when there is no server, no answer or an error.
- clangd's background index lives in `<project>/.cache/clangd/`.

Measured (Windows 11, clangd 21.1.4, the 3-file project of `test_real_clangd.py`): ready
≈ 0.15 s after spawn, first diagnostics < 1 s; the whole test module ≈ 1 s.

## Adding a server

1. Add an entry to `lsp.servers` in `data/default_settings.jsonc` (every key with a
   `// description`), run `uv run python tools/gen_docs.py`.
2. If it needs something non-generic (an interpreter path, special initialization
   options), put it in `servers.effective_settings` / the spec, not in the client.
3. Add an integration test to `tests/services/lsp/test_real_servers.py` that skips when the
   executable is missing.

## Testing

| Test | What |
|---|---|
| `tests/core/test_positions.py` | conversions incl. Polish letters, emoji, clamping |
| `tests/core/test_jsonrpc.py` | sans-IO: partial frames, several messages per chunk, batches, bad JSON, unknown ids, errors, cancel, import guard |
| `tests/services/lsp/test_types_vs_lsprotocol.py` | every TypedDict vs the same-named lsprotocol class; enum constants; payload and client-capability round trips through lsprotocol's converter; no runtime import of lsprotocol |
| `tests/services/lsp/test_documents.py` | mirror edits, CRLF widening, randomised edits replayed through the LSP ranges in all encodings |
| `tests/services/lsp/test_units.py` | globs, specs, command resolution, conversion shapes, URIs, default settings |
| `tests/services/lsp/test_manager.py` | the manager against `fake_server.py` (subprocess): lifecycle (incl. the `starting → initializing → running` phases and `describe()`), sync, every request, server requests, crash/restart/give-up, cancel/timeout, routing with two servers, `update_specs` |
| `tests/ui/test_lsp_status.py` | status field texts (phases, progress with / without %, ready → usual, crash) and the details text |
| `tests/core/test_workspace_edit.py` | edit grouping, the policy (project root, trust, confirmation), encoding round trip, links out of the project, atomic writes with restore, reading closed files for a preview |
| `tests/core/test_edit_preview.py`, `tests/core/test_edit_preview_session.py`, `tests/core/test_multi_edit_undo.py` | the edit preview's pure core: per-file diffs, selection, wire form; the pane's state machine and page-message validation; the undo check |
| `tests/ui/test_edit_preview_ui.py` | the Edit Preview pane (GUI): apply, unchecked files, stale text, replaced preview, every cancel path |
| `tests/services/lsp/test_client.py` | `LanguageClient`: stop while spawning / while initializing, reader failure kills the process, a crash fails the pending requests (stderr tail in the exit message), timeout / cancel send `$/cancelRequest`, graceful stop, server requests |
| `tests/services/test_rpc.py` | `services/rpc` without processes (in-memory stream + recording writer): dispatch and flush per chunk, end of stream once, reader failure / connection-error logging, write errors, close; `PendingRequests` resolve / reject / timeout / cancel / `fail_all` |
| `tests/services/lsp/test_watched.py`, `tests/ui/test_lsp_hub_files.py`, `tests/ui/test_lsp_hub_docs.py` | watched files (events, coalescing, the hub's batching), documents shown in two views, the window for a server's edit |
| `tests/ui/test_lsp_workspace_edit.py`, `tests/ui/test_lsp_completion_requests.py` (GUI) | applying edits in the editor; incomplete completion lists, accepting after Backspace |
| `tests/services/lsp/test_real_servers.py` | `basedpyright-langserver --stdio` and `ruff server` from the environment, marker `lsp_integration` (`-m "not lsp_integration"` to skip) |
| `tests/services/lsp/test_real_clangd.py` | real clangd on a temp C++ project with `build/debug/compile_commands.json` (found by the discovery): utf-8, diagnostics, hover / definition / declaration / references with Polish identifiers, completion, symbols, rename, formatting, switch header/source, a C file; marker `lsp_integration`, skipped without clangd |
| `tests/core/test_cpp.py`, `tests/core/test_toolchain.py` | compile_commands discovery, header/source pairs, LLVM / program lookup |

`fake_server.py` has its own framing and position arithmetic (independent of the client);
see its docstring for the config keys (encoding, sync kind, crash-on-start counter, …).

## UI side (`ui/lsp/`)

| Module | Role |
|---|---|
| `ui/lsp/hub.py` | `LspHub` (`Application.lsp`): one `ProjectLsp` per project root = `LspManager` + `DiagnosticStore` + open documents + server states / progress. Manager events arrive here on the GUI thread. A document shown in several views (`ProjectLsp.views`) closes on the servers with the last one (`doc_closed` sends `didClose`). A server's `workspace/applyEdit` goes to a window showing one of the project's documents, else the active window (`_window_for`; none left → `applied: false`). A project's servers stop when its last document closes (tab closed, or its parked workspace freed by `projects.keep_warm`, ARCHITECTURE §7). A file from outside the window's project uses the project's servers (`LspBridge.root_for` → `hub.servers_root`) unless it lies in a project of its own: `core.paths.find_project_folder` walks up from its folder to the nearest one holding a `PROJECT_MARKERS` entry (`.venv`, `pyproject.toml`, `setup.py`, `setup.cfg`, `package.json`, `Cargo.toml`, `go.mod`, `.git`, `.untitled/project.json`), stopping before the first broad folder, never below a `LIBRARY_FOLDERS` folder (`site-packages`, `node_modules`, `.rustup` …: definitions in libraries stay with the project); a found folder that holds the window's project does not count. That folder gets loose servers of its own (trust as for any folder: `trust.is_trusted(root)`, no prompt). The walk stats files, so it runs in the executor once per folder (`LspBridge._find_own_root`, cached in `_own_roots` for the window's life); `attach` returns early meanwhile and runs again for every waiting view when the answer arrives. Without a project, a file's folder gets its own servers (`ProjectLsp.loose`), which stop `LOOSE_RELEASE_S` (45 s) after its last document closes, so opening loose files one after another does not start and kill a set of servers each time. A loose file whose folder is too broad to index (`core.paths.is_broad_folder`: the home folder, a folder above it, a drive / file system / share root; WSL `/`, `/home`, `/home/<user>`, `/root`) gets *single-file* servers (`ProjectLsp.single_file`, `LspManager(single_file=True)`): `initialize` sends `rootUri` / `workspaceFolders` null and `workspace/workspaceFolders` answers null; the folder is only their working directory. They are keyed apart (`hub.project_key`) from a project opened at that folder. Position conversion for servers counting in UTF-16 / UTF-32 builds a column table per long line once per answer (`positions.LineColumns`), and closed files named in answers are read through a small cache checked by mtime and size (`mapping.file_lines`). The LSP stack is imported lazily (`warm_up` imports it in a background thread 1 s after the window shows) — it costs ~150 ms. |
| `ui/lsp/bridge.py` | `LspBridge` (`MainFrame.lsp`): `attach` / `detach` / `saved` / `reconfigured` called by the frame on open, restore, save, settings/syntax change, close, workspace free; forwards `EditorView.on_text_changed` (a list of (line, UTF-8 col, deleted, inserted)) to `manager.change` with the view's change counter as `stamp`, or to one `manager.change_many` for a batch (`EditorView.batched_text_changes`: Undo / Redo, Replace All, `replace_all_text`; one thread hop instead of one per modification); repaints diagnostics (`ui/editor/decorations.py`) per view — the project's and the *extra stores'* (`watch_store`: settings problems, plugins' diagnostics `ui/plugins/diagnostics.py`; untitled tabs as `untitled:<buffer id>`, `view_uri`); Problems pane store; status field `SB_LSP` (counts include the plugins' store); `problem_store()` = what F8 walks (a `DiagnosticStore.merged` snapshot when there are several). |
| `ui/lsp/features.py` | `LspFeatures` (`bridge.features`, created on first use): the facade the commands, the bridge and the hub talk to, plus what is too entangled to split: the plumbing shared by all features (`_doc`, `_when_done`, `_settled`, `_report`, `_stamp`), hover + signature help (call tips `ui/editor/tips.py`, `core/markup.py`; they share the tip with problem selection and with the completion list, hence they stay together), F8 problems, hover binding / dwell, the typing / caret / focus handlers that feed the controllers below, and `apply_workspace_edit` / `snapshot` (delegate to `ui/lsp/edits.py`, see *Workspace edits* below). Every public method of the controllers below is reachable through a thin delegate on `LspFeatures`. The controllers get what they need through their constructor (the frame, the bridge and bound helpers of `LspFeatures`); there are no mixins. |
| `ui/lsp/completion.py` | `Completion`: the completion session (popup `ui/completion_popup.py`, client-side filter `core/completion.py`, resolve for docs; a `_Request` asks the server and the plugins' completion providers side by side — every tab's typed characters reach `char_typed` through `LspBridge.char_typed` — and shows each answer as it arrives, merged by `core/plugin_completion.py`; leaving the word cancels what is still open). |
| `ui/lsp/navigation.py` | `Navigation`: go to definition / declaration (the server's targets merged with the plugins' definition providers), references (quick panel with preview), opening a target, C / C++ header <-> source. |
| `ui/lsp/code_edits.py` | `CodeEdits`: rename, formatting and code actions (the requests whose answer is an edit; applying goes through `LspFeatures.apply_workspace_edit`). |
| `ui/lsp/workspace_symbols.py` | `WorkspaceSymbols`: the Goto `#` workspace symbol request (debounced, results refresh the quick panel). |
| `ui/lsp/helpers.py` | LSP position / range dicts, the caret line's text, problem glyphs, selecting a location row's target. |
| `ui/lsp/status.py` | Pure: the status field text (`status()` → `StatusText(text, refresh_in)`) and the "Language Servers" tab (`details_text()`, plus `extra` lines). |
| `ui/commands/lsp_cmds.py` | `lsp.*` commands + `completion.*` keys (bound with the `completion_visible` context key at the end of the default keymap so they win while the list is open). |

### Workspace edits

`LspFeatures.apply_workspace_edit(edit, origin=, root=, snapshot=, stamps=, on_done=)`
(implemented by `WorkspaceEdits.apply` in `ui/lsp/edits.py`)
applies a rename, a code action's edit or a server's `workspace/applyEdit` as a whole or
not at all; `on_done(ok, failure, files)` runs on the GUI thread. The wx-free parts are in
`core/workspace_edit.py`:

1. `file_targets(plan)` — the `TextDocumentEdit`s per file (`path_key`, so every URI
   spelling of one file is one target; several edits of one file apply in order). File
   create / rename / delete → refused.
2. Policy (`refusal`): a closed file outside the project `root` → refused; a
   server-started edit (`origin="server"`) writes on disk only when `root` is trusted.
   Open tabs (any window, `WorkspaceEdits.open_views`) are edited wherever they are. An edit
   of **several files** goes to the Edit Preview pane (see *Edit preview* below); one file
   with a `changeAnnotations` entry that has `needsConfirmation` → `dialogs.confirm`;
   one plain file applies at once.
3. Freshness (`WorkspaceEdits._stale_views`): user-started requests take `features.snapshot()` (`path_key`
   → `(buffer id, change counter)` of every open file) when they start; server-started ones
   carry the manager's `stamps`. A touched tab that changed since → refused with
   `workspace_edit.STALE` (a status message, not a dialog); a tab opened later must be
   unmodified.
4. Closed files: `prepare_disk_edits` in the executor reads them, refuses binary data, a
   decode that would not round-trip (lossy fallback), a symlink leading out of the
   resolved root and overlapping edits; `write_disk_edits` (executor) writes atomically one
   by one, checks each file's mtime / size against the read, and restores the files already
   written when one fails. Then (still on the same text) the tabs change, one undo group
   each; a tab that changed during the writes puts the files back (`restore_disk_edits`).

### Edit preview

An edit of two or more files is shown before it is applied (`WorkspaceEdits._preview`):

- **Texts.** Open tabs give their `GetText()` with the `(buffer id, change counter)` it
  belongs to; closed files are read in the executor by `workspace_edit.read_closed_texts`
  (the checks of `prepare_disk_edits`: a link out of the project, binary, a lossy encoding),
  which keeps size, mtime and a hash of the bytes (`ClosedText`). `core/edit_preview.py`
  (`build_previews`, also in the executor) applies the edits with the one shared
  `workspace_edit.apply_target` and computes the diffs (`core/diffdoc.from_texts`, 3 context
  lines), the first changed line with `core/intraline` word spans, the counts and a
  fingerprint of the input text. Edit positions are UTF-8 byte columns, as everywhere in
  `core`; the word spans are UTF-16 offsets (the page's strings).
- **Pane.** `ui/lsp/edit_preview.py` `EditPreviewPane` (AUI pane `edit_preview`, bottom,
  hidden at start; `frame.edit_preview`) hosts a `WebPage` on `data/webview/diff/`
  (`edit_preview.html` / `.js` / `.css`; `diff.css` is reused, file text only reaches the
  DOM through `textContent`). The state — checked, expanded, stale notice — is
  `core/edit_preview_session.PreviewSession` (wx-free): `state_wire()` is the one
  host-to-page message, `parse_command` validates every page-to-host message
  (`toggle`, `expand`, `select`, `open`, `apply`, `cancel`, `refresh`; anything else is
  logged and ignored) and `handle` returns what the host must do. The diff rows of a file
  are sent only while it is expanded (`to_wire(expanded=…)`).
- **Apply** (`WorkspaceEdits._apply_preview`) limits the plan to the checked files
  (`edit_preview.select`) and proves nothing changed: a tab by buffer id + change counter
  (a file opened since: the fingerprint of its text), a closed file by `closed_unchanged`
  in the executor: same size **and** same mtime as when read → fresh; a different size →
  stale; the same size with another mtime → fresh only if the hash of its bytes is the one
  read for the preview. The tab check runs again right before the write (typing may have
  gone on during the disk check). The write itself then reads the files once more:
  `prepare_disk_edits(expected=…)` compares each file's `content_hash` with the digest of
  the preview and raises `EditRefused(STALE)` on a difference, so the bytes written are
  exactly the bytes shown. A stale file (at either point) changes nothing:
  `PreviewSession.mark_stale` names it and the pane offers Refresh (`rerun`: the request
  again; a server edit is answered not applied). Otherwise the usual `WorkspaceEdits._run`
  applies it (tabs one undo step each, closed files on disk). Once the checks passed the
  request is `committed`: a Cancel / replacement / window close after that is ignored by
  the pane (Apply answers by itself — one answer per request).
- **Partial apply.** When files were left unchecked, a *user-started* edit simply applies
  the rest; a *server* edit (`origin="server"`) is answered `applied: false` with
  `failureReason` "partially applied: the user left out N file(s)" — the checked files are
  changed, but the server asked for all of it and must not believe it got it.
- **Project binding.** `_preview` remembers the window's project; a preview built after the
  project switched is dropped. A request carries its `root` (and `server`):
  `server_stopped(server, root)` cancels only the preview of that server in that project,
  and the workspace hooks `parked` / `discarded` (`workspace_left(root)`) cancel only a
  preview of the workspace that was left. Annotations that ask for confirmation show their
  labels in the pane header (`notes`).
- **One preview at a time**; a new one replaces the open one. Every way out answers
  `on_done`, so a server waiting for `workspace/applyEdit` always gets its reply: Cancel,
  closing the pane (`EVT_AUI_PANE_CLOSE`), *View: Toggle Edit Preview Pane*, a project
  switch (workspace hook), the window closing, the server's `ServerStateEvent`
  crashed / stopped (`server_stopped`). The failure text for a user's "no" is
  `workspace_edit.DECLINED` (a status message, not an error dialog).
- **Undo** (`ui/lsp/edit_undo.py`, `core/multi_edit_undo.py`): `_run(on_applied=…)` reports the
  tabs the edit really changed (counter differs) and the `DiskEdit`s written; `remember`
  keeps an `AppliedEdit` (record + tab views + the bytes written) on
  `frame.edit_preview.applied` for edits of 2+ files — only the last — and offers the status
  action. `undo_last` reads the state now (tabs on the GUI thread, disk hash + stat in the
  executor), `check_undo` decides (all or nothing), disk files go back through
  `write_disk_edits` (its stat check + restore of the rest), then the tabs: `Undo()` once
  each while the counter matches; a tab that changed meanwhile puts the disk back
  (`restore_disk_edits`). A closed file opened in a tab since is compared by the tab's text
  (encoded as the file would be written); it is reverted in the tab (`apply_replacements`,
  one undo step) and the disk is left alone, so it stays modified. The record belongs to the
  project the edit ran in (`AppliedEdit.project`): `remember` keeps nothing if the window
  has left it meanwhile, `undo_last` re-checks, and `EditPreviewPane.workspace_left(root)`
  (project switch hook) drops only the record of its own project; closing the window drops
  it too. Tabs are held weakly (`AppliedEdit.view`). `undo_last` has an in-flight flag
  (`AppliedEdit.busy`, cleared on every way out — the posted callbacks are wrapped so one that
  raises clears it and tells the user, the synchronous setup clears it before re-raising; a
  run whose future was cancelled stops counting after `BUSY_TIMEOUT_S`): a second call is
  ignored. The disk writes
  of both Apply and Undo check `DiskEdit.expected_hash` (the hash of the bytes the file must
  hold) right before writing, besides mtime / size; `restore_disk_edits` only restores a file
  that still holds the bytes just written and returns a `RestoreReport`: `changed` (someone
  else changed it since: left as it is) and `failed` (I/O error) each get their own wording
  (`RestoreReport.describe`).
  `_read_closed` takes the stat before reading the bytes.
- Commands: `edit_preview.apply` / `cancel` / `select_all` / `select_none`,
  `view.toggle_edit_preview`, `edit.undo_multi_file_edit` (`ui/commands/edit_preview_cmds.py`); context key
  `edit_preview_focus`. Enter / Esc are handled by the page itself.

### Start model and the status field

- `ProjectLsp` keeps the last `ServerStateEvent` per server, active `$/progress` per token
  (`report` without a title inherits the `begin` title; `end` removes it), `ready_at`
  (monotonic time the last server became `running` with none still starting) and the last
  `LOG_LINES` log / message / state lines per server.
- `status()` precedence: a crash → progress (title — message + the server's percentage; no
  percentage → animated dots, never a made-up number) → `starting …` → `initializing …`
  (earliest phase first) → `LSP: ready` for `READY_SECONDS` → `LSP: <running servers>`. The
  bridge prefixes the error / warning counts and re-renders after `refresh_in` (one
  `dispatcher.call_later` timer; animation tick 0.4 s).
- While any server of a project is starting, `LspBridge.document_symbols` returns `None` so
  the Outline uses the editor's own parser (`SymbolSource` fallback); when the last one is up
  the bridge forgets the cached symbols and refreshes the Outline. Explicit requests
  (go to, references, rename, format, code actions, Ctrl+Space, keyboard hover) show
  "*name* is starting — the answer follows when it is ready" (`features._note_starting`);
  typing never waits.
- Warm projects (`projects.keep_warm`) keep their servers while parked; showing them again
  only re-renders the field (no restart), so it reads `LSP: <servers>` at once.
- Features outside the LSP stack add to a project through the hub: `hub.set_overlay(root,
  name, tree)` (kept per project and given to a manager created later),
  `hub.detail_providers` (`provider(root) -> lines` for the Language Servers tab) and
  `hub.menu_providers` (`provider(root) -> [(label, command)]` for the status menu) —
  Docker support's container packages use all three.
- Click on the field → menu: *Language Servers…* (`lsp.show_servers` → `bridge.show_details`:
  `manager.describe()` + hub logs → a read-only untitled tab), *Problems*, *Restart*.
- Why the profiled project's servers never reported "running" in the first profile: no restored tab was
  a Python file (the bench picked the largest files: TS, JSON, Rust, Markdown) and only
  basedpyright / ruff (Python) are configured — nothing to start. With a Python tab
  (`bench/startup.py --with backend/core/api.py`) they start right after the tab.

- Results are dropped when they arrive too late (another tab, a newer request, text changed
  for formatting).
- A formatter that replaces the whole document is trimmed to the changed middle
  (`ui/lsp/edits.trim_replacement`) so carets, folds and markers outside it stay put.
- GUI tests don't start real servers unless marked `@pytest.mark.lsp` (`tests/ui/conftest.py`
  patches `LspHub.enabled`); `tests/ui/test_lsp_ui.py` has end-to-end tests with basedpyright
  + ruff (also marked `lsp_integration`).

