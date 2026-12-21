# Untitled 3000 — Architecture

Status: living design document — the current architecture; parts not built yet are marked
*planned*. The throwaway experiments behind early decisions are in `spikes/`.

## 1. Principles

1. **The GUI thread never blocks.** I/O, indexing, git, LSP, DAP, subprocesses run on a
   background asyncio loop. Results come back via one tested bridge (`core/async_bridge.py`).
2. **Everything is a command.** Keys, menus, the palette and plugins all go through one
   registry of named commands with JSON-serialisable args.
3. **`core/` and `services/` never import `wx`.** They are unit-tested headless. `ui/` is a thin
   wx layer that adapts core models to widgets. (Enforced by a test that imports `core`/`services`
   with `wx` blocked in `sys.modules`.)
4. **Built-in features are internal plugins** that use the same `untitled3000.api` as user
   plugins (markdown preview, git gutter, outline, micropython…).
5. **Measure, don't guess.** Every performance budget has a script in `bench/`.

## 2. Package layout

```
src/untitled3000/
  __main__.py            # entry point: parse args, create App, start bridge, open window
  api.py                 # public plugin API (re-exports a stable, small surface)
  platform/              # tiny OS-specific helpers (ctypes on Windows) behind portable functions;
                         # the only place allowed to call win32 APIs
  core/                  # NO wx imports
    async_bridge.py      # AsyncRuntime (loop thread) + Dispatcher protocol (GUI marshalling)
    commands.py          # Command, CommandRegistry, CommandContext, when-clause evaluation
    keymap.py            # key chords, keymap layering, resolution (pure logic)
    events.py            # EventBus: typed events, debounce, error isolation
    settings.py          # JSONC loader, layered Settings, change notifications
    jsonc.py             # tolerant JSONC parser (comments + trailing commas)
    selection.py         # multi-selection semantics (Alt+F3, Ctrl+D, skip, undo step)
    buffer.py            # Buffer metadata (path, encoding, EOL, dirty, version), TextSource protocol
    project.py           # Project (folder + optional .untitled/), ProjectConfig
    session.py           # Session model + store (user data dir, keyed by project path), hot exit
    file_index.py        # background file index (rg / scandir), ignore rules, change tracking
    fuzzy.py             # subsequence prefilter + scorer, incremental narrowing
    paths.py             # platformdirs locations, path normalisation, local/remote classification
    watch.py             # FileWatcher: native (watchdog) + polling backends, per-path choice
    log.py
  services/              # NO wx imports; asyncio-based
    process.py           # async subprocess helper (Windows-safe, no console windows)
    rpc/                 # stream transport + pending requests shared by the LSP/DAP clients
    search/              # find in files: rg backend + Python fallback
    lsp/                 # generic LSP client, server registry, per-project server pool
    dap/                 # generic DAP client, debugpy adapter config
    git/                 # git CLI service (status, diff, hunks, blame, branches)
    forge/               # PRs/MRs + review threads: github (gh CLI), gitlab (glab CLI)
    micropython/         # mpremote service (REPL, run, sync, fs)
  ui/                    # wx layer
    app.py               # wx.App, WxDispatcher (implements core Dispatcher), theme loading
    main_frame.py        # single main window, layout, menus generated from commands
    extensions.py        # the window's extension points (frame.ext): panes, status fields,
                         # context keys, workspace hooks, menus
    subsystems.py        # feature areas installed through them (micropython/subsystem.py …)
    editor/              # EditorView (STC wrapper), lexer/style mapping, selection adapter
    minimap.py
    tabs.py              # editor tabs: owner-drawn tab bar + split groups (core/tab_layout)
    sidebar.py           # file tree, outline host
    palette.py           # shared quick-panel widget: command palette, Goto Anything, switcher
    find_panel.py, results_panel.py, status_bar.py, panels.py (bottom panel host)
  plugins/               # built-in internal plugins
    markdown_preview/, git_gutter/, outline/, micropython/, ...
  data/                  # shipped defaults: default_settings.jsonc, default_keymap.jsonc,
                         # themes/, mermaid.min.js (later)
tests/                   # pytest; mirrors src layout; GUI-free except tests/ui (optional)
bench/                   # perf scripts with budgets
spikes/                  # throwaway experiments (kept for reference, not imported)
```

## 3. Threading model

```
 GUI thread (wx main loop)                 Async thread ("u3k-async")
 ─────────────────────────                 ──────────────────────────
 widgets, STC, commands (sync part)  ──►   asyncio loop: LSP/DAP/git/gh/mpremote
                                    submit  subprocess pipes, file watching,
                                   (coro)   index building, search
                                    ◄──    results via Dispatcher.post(channel, fn)
                                           (coalesced, time-sliced)
                                           │
                                           └► ThreadPoolExecutor for blocking/CPU work
                                              (file reads, fuzzy scoring, ast parsing)
```

- `AsyncRuntime` owns the loop thread: `submit(coro) -> concurrent.futures.Future`,
  `call_soon(fn)`, `shutdown()`. Started once in `__main__`.
- `Dispatcher` (protocol in core, `WxDispatcher` in ui) moves work to the GUI thread:
  - `post(fn)` — ordered, coalesced into batches; each flush runs ≤ ~6 ms, then reschedules the
    rest (S4: one `CallAfter` per message drowns the loop; one giant batch stalls it).
  - `post_latest(key, fn)` — latest-value-wins (diagnostics for a file, blame line, outline).
  - Tests use a `ManualDispatcher` that runs callbacks on demand.
- Services are `async` and never touch the GUI; UI code awaits nothing — it submits and receives
  callbacks. Helper: `api.run_async(coro, on_done=…, on_error=…)`.
- CPU-bound Python (fuzzy, ast outline) still holds the GIL. Keep each call short
  (incremental narrowing, cancel on new query). Escalation path if it hurts: a worker process.
- Cancellation: every request gets a token; new Ctrl+P query / new keystroke cancels stale work.

## 4. Commands and keybindings

```python
@command("editor.select_all_occurrences", title="Selection: Select All Occurrences")
def select_all_occurrences(ctx: TextContext, *, whole_word: bool | None = None) -> None: ...
```

- Command ids: dotted, `area.verb_object` (`editor.*`, `window.*`, `project.*`, `git.*`, …).
- Three kinds: **application** (no window), **window** (gets `WindowContext`),
  **text** (gets `TextContext` for the active view; all edits inside one undo group).
- Registry stores metadata (title, category, args schema, `when` clause, `is_enabled`).
  Palette = all commands with a title; menus = declarative menu spec referencing command ids.
- Args are JSON-serialisable → keymaps, macros, palette history, and plugin calls use the same
  format: `{"command": "editor.select_all_occurrences", "args": {}}`.
- **Keymap** (`default_keymap.jsonc` → user → project): list of
  `{"keys": ["ctrl+k", "ctrl+d"], "command": "...", "args": {...}, "when": "editor_focus && has_multiple_selections"}`.
  Chord state machine and `when` evaluation live in `core/keymap.py` (pure, tested);
  `ui` only translates wx key events to normalised key strings.
- Last matching binding with a true `when` wins (later layers override earlier ones).

## 5. Event bus

- `EventBus.emit(event)` with typed dataclass events: `BufferOpened`, `BufferSaved`,
  `BufferModified`, `SelectionChanged`, `ActiveViewChanged`, `ProjectSwitched`,
  `SettingsChanged`, `WindowClosing`, …
- Subscribers: `bus.on(BufferSaved, handler, debounce_ms=None)`. Handlers run on the thread
  that emits (GUI for editor events). Exceptions are caught, logged, and reported once per
  plugin (no editor crash).
- High-frequency events (`BufferModified`, `SelectionChanged`) are debounced per subscriber;
  LSP `didChange` uses its own change accumulator instead of per-keystroke events.

## 6. Settings

- Format: JSONC (comments + trailing commas). Read with our small `core/jsonc.py` (strip
  comments/trailing commas, then `json.loads`; keeps error line/column). Written back with
  stdlib `json` (only for files the app owns: sessions, state).
- Shape: **nested namespaces** —
  `{"editor": {"font_size": 11}}`, addressed as `get("editor.font_size")`. Top-level dotted
  keys (`"editor.font_size": 11`) are accepted and merged into the tree. An object reached by
  a full key path (e.g. `files.associations`) is a value: higher layers replace it whole.
- Chain, low → high: default → user → default[syntax] → user[syntax] →
  project → project[syntax]. Syntax sections: `"syntax": {"python": {"editor": {...}}}`,
  `<user config>/syntax/python.jsonc`, project `"syntax"`. Views add view-local overrides
  (toggle commands) on top.
- `Settings.get(key, syntax=None)` resolves through layers; change notifications report leaf
  paths (`editor.font_size`).
- Hot reload: settings files are watched by the shared file watcher (§9a), reparse, diff keys,
  emit `SettingsChanged(keys)`. Parse error → keep the old values and show an error with
  line/column.

## 7. Projects, sessions, hot exit

- **Project** = a folder. Optional `.untitled/project.json` (+ `launch.json`). No config →
  defaults. Recent projects list in user data.
- **Session** per project. Since 0.7.1 `session.json` lives **in the project**:
  `<project>/.untitled/local/session.json` — a self-ignoring folder (its `.gitignore` is
  `*`), signed with a per-installation key, hidden from tree / index / search / watchers
  (`core/project_state.py`, docs/dev/sessions.md). Shares, mapped network drives,
  drive roots / home, folders that cannot be written, a `.untitled` / `.untitled/local`
  that is a link or junction, and documents that cannot be signed keep it in the user data
  folder. The signature is checked **before** anything in a project copy is believed: a
  foreign (unverified) copy never beats the user's data copy (which is then kept); of two own
  copies the newer wins (a time stamp from the future counts as the oldest). A foreign copy
  restores views only in an untrusted folder; in a trusted one also layout / debug / plugin
  state, but never tabs outside the project, UNC / device paths or `buffers_key`. Loading
  never raises (size / nesting caps; a bad project copy is ignored, not renamed). Full
  decision table: docs/dev/sessions.md. The rest stays in
  `<user data>/sessions/<slug>-<hash(normalised path)>/`:
  - `session.json` (no-project window, fallback): layout (groups/splits), tabs (path or
    untitled id), per-view caret & selections, first visible line, folds, sidebar state,
    active panel.
  - `buffers/<id>.txt` (+ meta): content of **unsaved/dirty buffers** (hot exit).
  - `buffers/<id>.undo`: that buffer's **undo/redo history** — Scintilla 5.0 has no undo
    export, so `core/undo_journal.py` mirrors it from modification notifications and the view
    replays it on restore (docs/dev/sessions.md).
  - Written atomically (temp file + `os.replace`), periodically on idle (dirty buffers) and on
    project switch / close. Buffers are never in the project (they may hold sensitive text);
    nothing of the session is ever committed. Plugins' per-project storage follows the
    session into `.untitled/local/plugin-storage/` in trusted folders only (trusting a
    folder also means using a storage file found there, e.g. one force-added to git).
- **Global session**: open projects, last active project, window geometry.
- **Project switch** (target < 200 ms warm; measured ~80 ms, independent of the tab count):
  every workspace owns its **own `EditorTabs`** (tabs, tab groups/splits, editors). Switching
  saves the session in the background, *parks* the current workspace (notebook + file tree
  hidden, not destroyed) and swaps in the target's notebook (`ui/workspace.py`,
  `MainFrame.park_workspace/resume_workspace`). Parked tabs still receive file-watcher
  events.
- **Several projects work at the same time**: switching must
  **never kill running terminal processes** — above all a Claude Code session in the middle
  of a conversation. A workspace's resources fall into two classes with different rules:
  1. **Parked UI + rebuildable caches** — the notebook/editors of a parked workspace, LSP
     servers, the file index (`Application.indexes`). Governed by `projects.keep_warm`
     (3, LRU): outside the warm set they may be put to sleep / freed and are rebuilt on
     return (UI cold from the session on disk, servers restarted, index rebuilt).
  2. **Pinned processes** — live terminal PTYs (later possibly other long-lived
     sessions, e.g. a debug session). A workspace with at least one live PTY is **pinned
     alive**: LRU never frees it, regardless of `keep_warm` and of how many projects are
     open. Its PTYs keep running in the background while it is parked; their output keeps
     going into their xterm.js instances (one web view per window holds every project's
     terminals, docs/dev/terminal.md), so the screen is current when the project comes back.
     Its rebuildable resources (class 1) may still be released.
  - Terminal processes die **only** on an explicit project close or app exit (with a
    confirmation when Claude Code is running in it), **never on a switch**.
  - Mechanism: a subsystem's workspace hook answers `keep_alive(root)`
    (`ui/extensions.py`, docs/dev/extensions.md); `WorkspaceManager` then parks the
    workspace even with `keep_warm` 0 and never evicts it (pinned workspaces don't count
    against `keep_warm`); `close_warnings()` lets the window ask before it closes. The
    terminal (`ui/terminal/subsystem.py`) pins every project with a live terminal and warns
    while Claude Code runs; workspaces without one are freed by keep_warm as before.

### Startup model

**Skeleton first, progressive fill; nothing on the GUI thread touches the file system during
restore.** `MainFrame` (no file access) → `Show()` → `workspace.load`: the session file
(local) → `open_folder(restore=False)` shows the project name and starts a background read of
`.untitled/project.json` + ignore rules (`ui/project_open.py`) → `restore()` adds **one
`TabPlaceholder` per tab in a single Freeze/Thaw batch** (no stat, no read) → **first paint**.
Then, as time-sliced dispatcher callbacks:
1. the **active tab** is read off the GUI thread and built (`active_tab_editable`);
2. minimap, outline, Markdown bar and LSP attach follow one turn later;
3. when project.json arrives: the project settings layer, the project index (built in the
   background), the file tree (listed in the background, remembered folders expanded) and
   git status;
4. hot-exit placeholders are realised one per turn; a background existence check drops tabs
   whose file is gone (an unreachable location keeps them);
5. language servers start for the active tab's language, off the GUI thread
   (starting → initializing → `$/progress` → ready in the status field; LSP features say
   "starting" meanwhile, the Outline uses its AST fallback);
6. any other tab is built the first time it is shown (or `open_file` / Goto Anything on its
   path).

`frame.pages()` / `views()` / `all_views()` list **built** tabs only (LSP, git, debug, forge,
watcher, minimap, outline never see a placeholder; a placeholder is never dirty); session
capture (written back unchanged), Goto Anything's open files, tab closing (incl. Reopen
Closed Tab), file-tree rename / delete and anything asking about unsaved changes also consult
`frame.lazy`. Measured with `bench/startup.py [--project P --tabs N --expand …]` and
`core/startup_trace.py` (marks, spans, stalls, `--stacks`); a test guards "no file-system
call on the GUI thread during restore". A splash screen is not used (first paint ~10 ms
after `Show()`).

## 8. Buffers, documents, editor views

- Scintilla owns the text (one `Document` per buffer, shared by every view and the minimap via
  `SetDocPointer`). `core.Buffer` holds metadata and a `TextSource` protocol (implemented by the
  ui adapter) for reading text/ranges, so core/services never import wx.
- The ui adapter translates STC modification notifications into core `TextChange(start, end,
  text, version)` events → LSP incremental sync, git gutter, outline invalidation.
- **Positions**: Scintilla uses UTF-8 byte offsets. LSP defaults to UTF-16 code units — the
  LSP layer negotiates `positionEncoding: "utf-8"` when the server supports it, otherwise converts
  per line (`core/positions.py`, tested with non-BMP characters).
- **Multi-selection**: `core/selection.py` implements the multi-selection rules over a minimal
  `SelectionTarget` protocol (text access, list of `(anchor, caret)` ranges, set ranges, main
  index). It keeps the selection-step history for Ctrl+U and the skip logic for Ctrl+K Ctrl+D.
  - Alt+F3, empty selection → word under caret, **whole-word + case-sensitive**.
  - Alt+F3 / Ctrl+D, non-empty selection → **literal, case-sensitive**.
  - Scintilla is configured for typing/pasting into all carets
    (`SetAdditionalSelectionTyping(True)`, `SetMultiPaste(EACH)`, rectangular modifier Alt).
  - Text-editing commands iterate selections in reverse order inside one undo group
    (`ReplaceSelection` only affects the main selection — S1).
- **Large files**: above `large_file_threshold` (default 5 MB) — no LSP, no minimap, lexing
  limited (idle styling `AFTERVISIBLE`); a status-bar badge says so. Loading > 1 MB happens off
  the GUI thread (read + decode in executor; `SetText` itself is ~150–250 ms for 10 MB and is
  shown with a progress indicator).
- Minimap: second STC sharing the document, zoom −10, own style definitions; input swallowed
  via event handlers — **never `SetReadOnly`** (it is a document flag, S2).

## 9. Services

All are asyncio classes with explicit lifecycle (`start/stop`), owned per project workspace
where relevant, and exposing results via events/callbacks — never wx.

- **process.py**: `asyncio.create_subprocess_exec` with `CREATE_NO_WINDOW` on Windows, line/
  framed readers, timeouts, kill-tree on shutdown.
- **rpc**: the transport mechanics of the LSP and DAP clients, written once and composed into
  each client: `StreamTransport` (spawned process or connected stream pair: read loop into a
  sans-IO connection, stderr drain, writes, end of stream, kill / close) and
  `PendingRequests` (request futures, timeouts, cancel hook, failing all at the end). The
  protocols (JSON-RPC envelope + LSP handshake; DAP `seq` envelope, reverse requests) stay
  in the clients. The plugin backend host (`plugin_backend.py`) keeps its own copy (restart
  per process, stderr to the plugin log).
- **search**: `rg --json` streaming into a results model; fallback: `os.scandir` walk + `re` in
  the executor. `rg` lookup: `search.rg_path` setting → PATH → fallback (+ one-time notice).
- **file_index**: initial list via `rg --files` (respects `.gitignore`) or scandir walk with
  ignore rules; updated incrementally by the file watcher (§9a); feeds Goto Anything.
- **lsp**: own client over stdio, in layers (decision 2026-11-27; was: "typed with
  `lsprotocol`"):
  - `core/jsonrpc.py` — sans-IO JSON-RPC 2.0: `Content-Length` framing, request id
    correlation, notifications, server→client requests, batches, `$/cancelRequest`. Knows
    nothing about LSP types (payloads are plain JSON values).
  - `services/lsp/types.py` — hand-written `TypedDict`s for the LSP 3.17 subset we use,
    copied from the spec (lsprotocol is the reference; a dev-only test checks our shapes
    against it). Plain dicts at runtime: no dependency, no import cost.
  - client / server registry / per-project pool on top, talking to the types module only
    through its names, so swapping it for `lsprotocol` stays a one-module change.

  Server definitions by language in settings (basedpyright, ruff server; language packs add
  theirs, e.g. clangd). One server pool per project, kept warm with the workspace.
- **dap**: same JSON-RPC framing, DAP protocol; debugpy adapter; launch configs from
  `.untitled/launch.json`.
- **git**: `git` CLI (`status --porcelain=v2 -z`, `diff -U0`, `blame --porcelain`, `apply
  --cached` for hunk staging). `pygit2` only if status proves too slow.
- **forge**: one provider interface for code review hosting, picked per repository from
  the git remote URL — **GitHub** via `gh api` / `gh pr`, **GitLab** (gitlab.com and
  self-hosted, added 2026-11-27) via `glab api` / `glab mr`. Always the user's existing CLI
  auth; no tokens stored. Shared model: change request (PR/MR), thread, comment, diff position.
  Review inbox (M9, `services/forge/reviews.py`): one background query per logged-in host
  (GitHub search, GitLab `merge_requests?scope=all`) for the requests waiting for my review,
  conditional (ETag) where the API allows, back-off per host; shown as a status-bar counter
  and at the top of the Pull / Merge Requests list.
- **micropython**: `mpremote` subprocesses; REPL as a long-running process.

## 9a. File watching and auto-reload

Externally changed files must auto-reload **also on WSL (`\\wsl.localhost\…`, `\\wsl$\…`),
UNC paths and network drives** — a watcher that relies on `ReadDirectoryChangesW` alone misses
these, because it does not deliver notifications across the WSL 9P bridge or network shares.

- `core/watch.py` (no wx): `FileWatcher` facade with two backends, chosen **per path**:
  - **native** (local disks): `watchdog` observer (ReadDirectoryChangesW on Windows, inotify on
    Linux). Events are debounced/coalesced, then verified by `stat`.
  - **polling** (remote paths): `mtime + size` comparison on the async runtime. Interval
    ~1 s for the active file, slower (e.g. 5 s, configurable) for other open buffers, project
    tree polling much slower / on focus. Stats run in the executor (network `stat` can block).
- Path classification `core/paths.classify(path) -> Local | Remote`: UNC prefix (`\\server\`,
  incl. `\\wsl.localhost\`, `\\wsl$\`), or a drive letter whose `GetDriveType == DRIVE_REMOTE`.
  The Windows call lives in a small platform package outside core (`untitled3000/platform/windows.py`, `ctypes`), behind
  a portable function — core logic stays OS-neutral; Linux later: network filesystems from
  `/proc/mounts` (nfs, cifs, 9p, fuse.sshfs).
- Settings: `files.watch.poll_active_ms`, `files.watch.poll_background_ms`,
  `files.watch.force_polling` (glob list).
- Also on window activation: re-`stat` all open buffers (cheap safety net for both backends).
- **Manual refresh**, independent of the watcher — for
  cases the watcher misses (network share, WSL) or to force it:
  - `sidebar.refresh_folder` (args: `{"path": "<folder>"}`, default = folder selected in the
    tree): recursive rescan of that folder, rebuild of that tree branch (keeping expansion and
    selection state), update of the file index for that subtree, re-`stat` of open buffers under
    it (normal reload/conflict policy applies). Context menu on a folder: **Refresh Folder**.
  - `project.refresh`: same for the whole project root (whole tree + whole index). Context menu
    on the project root: **Refresh**.
  - Both are ordinary named commands → in the palette and bindable; default key `F5` when the
    sidebar has focus (refreshes the selected folder, or the whole project on the root).
  - Rescan runs on the async runtime (scandir/rg in the executor), results applied via the
    Dispatcher; a spinner on the branch while it runs; a new refresh of the same path cancels
    the previous one.
- Behaviour (in `core/buffer.py` reload policy, pure and tested):
  - buffer **clean** + file changed → silent reload preserving carets/selections, scroll and folds
    (map by line; keep positions clamped);
  - buffer **dirty** + file changed → **conflict**: non-modal bar "File changed on disk" with
    *Reload* / *Keep mine* / *Show diff*. **Never silently overwrite** either side;
    saving while in conflict asks again.
  - file deleted → mark buffer as "deleted on disk" (keep contents, dirty), never close the tab.
  - our own saves are ignored (record mtime/size/hash after write).
- Change detection compares content hash when mtime/size match is ambiguous (coarse mtime
  resolution on some shares): `core/textfile.read_snapshot` takes the stat from the open
  handle *before* reading (a write during the read leaves a newer state than the recorded
  one), and for a snapshot within one coarse tick of the file's mtime (`mtime_ambiguous`,
  2 s) keeps `LoadedText.digest`; `MainFrame._recheck_fresh_load` hashes the disk file once
  the tick is over and feeds both hashes to `reload.decide` (same reload / conflict policy).
- A silent reload (`reload_view(silent=True)`) remembers the buffer's `change_counter`
  before the background read; if the user typed meanwhile, the read goes to the conflict
  bar instead of replacing the text.

## 9b. Claude Code integration (terminal + IDE bridge — planned; their seam is built)

- **We host the real `claude` CLI** in the integrated terminal (planned: xterm.js in WebView2 +
  ConPTY, a profile next to PowerShell / WSL); subscription auth stays in the CLI, no tokens
  in the editor, we never call the API ourselves.
- **The IDE bridge = the bridge Claude Code already looks for**, not a generic MCP server of our own
  (redesigned 2026-11-28): an MCP server over a **localhost WebSocket** (127.0.0.1, random
  port, per-session token) announced through Claude Code's lock-file discovery, exactly
  like the VS Code / JetBrains integrations. **Built** (not as a plugin first — the plugin
  API migration comes later; `docs/dev/claude-bridge.md`).
  - Layers: `services/claude_bridge/` (wx-free: WebSocket server on `websockets`, MCP
    JSON-RPC, lock files, placement per environment, protocol shapes in `protocol.py` —
    **one module to patch** when Claude Code changes the protocol) → `ui/bridge/` (a
    subsystem: tools answered from the editor — open file, diff tab with Accept / Reject,
    selection, open editors, dirty / save, diagnostics from the LSP store — and
    notifications: selection changed, at_mention). One `Bridge` per workspace, one endpoint
    per target environment (Windows / posix / each WSL distribution: own address, port,
    lock file, path mapper), one token per session.
  - When the editor starts `claude` itself it sets `CLAUDE_CODE_SSE_PORT` /
    `ENABLE_IDE_INTEGRATION`, so the CLI connects without `/ide`; one bridge per workspace,
    tied to the project's pinned-alive terminal (§7).
  - "Ask Claude about this symbol": symbol range from LSP `documentSymbol` → at_mention over
    the bridge + a preset prompt typed into that project's Claude Code PTY (only when it is
    idle at its prompt; otherwise queue / warn).
- **Projects inside WSL (planned):** the project root decides where shells
  and Claude Code run. A pure resolver (`core/terminal_profiles.py`, wx-free) takes the
  project root + settings + `.untitled/project.json` overrides and returns the profile to
  start: for `\\wsl.localhost\<distro>\…` / `\\wsl$\<distro>\…` (`core/paths.wsl_parts` →
  `(distro, linux_cwd)`, `core/claude_target.make_target`) the default is
  `wsl.exe -d <distro> --cd <linux_cwd>` and Claude Code is the distro's own CLI and auth,
  started through the user's login shell so the PATH from `~/.profile` / nvm applies
  (`claude_target.launch_spec`, see the seam below); for Windows drives PowerShell / the
  Windows `claude`. The
  distribution always comes from the path, never from `wsl.exe`'s default. Overrides in
  `.untitled/project.json` (`terminal.default_profile`, `terminal.claude_profile`) win over
  the auto-default. Same rule as the git service (git runs inside the distro for WSL
  repos): one path-translation module (`core/paths`) used by git, terminal and the
  bridge, both directions, both UNC spellings.
- **Bridge across WSL2** (measured, details and evidence in `docs/dev/wsl-networking.md`):
  a Claude Code inside WSL2 talks to the bridge in the Windows process over the WSL2 ↔
  Windows network boundary. **NAT mode** (WSL's default): 127.0.0.1 does *not* cross
  WSL → Windows (`localhostForwarding` is Windows → WSL only); the Windows host address is
  the VM's default gateway (= the `vEthernet (WSL …)` adapter's address) and a listener
  there is reachable only through an **inbound Windows firewall allow rule** for the editor
  (no rule → the SYN is dropped; the first `listen()` shows Windows' firewall prompt).
  **Mirrored mode**: 127.0.0.1 both ways. Detection is wx-free and async:
  `services/wsl_env.ENVIRONMENT.detect(distro)` → `core/wsl_env.WslNetwork` (`$HOME`,
  mode from `wslinfo` / `.wslconfig` / default, gateway, "gateway is a local address"
  bind test; one `wsl.exe` call, cached per run, never boots a stopped distribution
  unless asked) → `.transport()`; `probe_from_distro` tests a listener from inside the
  distribution (`open` / `refused` / `timeout` = firewall). Lock file in the distro's
  `~/.claude/ide/` with `runningInWindows: true`, Linux paths in the protocol,
  `CLAUDE_CODE_IDE_HOST_OVERRIDE` in the launch environment.
- **The seam terminal ↔ bridge** — written before either side is built, so neither has to
  reopen the other's design. The contract is `core/claude_target.py` (wx-free, unit-tested
  in `tests/core/test_claude_target.py`):
  - **Target.** `make_target(project_root, terminal_id, *, cwd, kind, distro)` →
    `ClaudeTarget` (frozen): project root and cwd (editor paths), terminal / PTY id, `kind`
    `windows` | `wsl` | `posix`, for WSL `distro` + `linux_cwd` (parsed **from the project
    path**; overrides: `kind="windows"` on a WSL path, `kind="wsl"` + `distro` for a drive
    path → `/mnt/<drive>`), `pid`, `bridge: BridgeEndpoint(port, auth_token, bind_host,
    connect_host)`, `lock_file`, `mapper`. The terminal creates it before spawning and adds
    it to the window's `TargetRegistry` (by terminal id, `for_project(root)`, change
    listeners); the bridge completes it (`with_bridge`), the terminal records the pid
    (`with_pid`). The token never appears in reprs or in the environment.
  - **Paths.** `PathMapper.to_target` / `to_host` for every protocol path (open file,
    diffs, at-mentions, diagnostics, workspace folders): UNC (`\\wsl.localhost\<distro>\…`,
    `\\wsl$\…`, `\\?\UNC\…`) ↔ Linux, drive paths ↔ `/mnt/<drive>` (configurable automount
    root), lexical `..`, another distribution / a network share → `PathNotMappable`;
    identity (normalisation only) for Windows / Linux / macOS targets. Built on
    `core/paths.wsl_parts` / `wsl_path` like the git transport.
  - **Environment.** `bridge_env(target)` → `CLAUDE_CODE_SSE_PORT=<port>`,
    `ENABLE_IDE_INTEGRATION=true`, for WSL targets also
    `CLAUDE_CODE_IDE_HOST_OVERRIDE=<connect_host>`; `launch_spec(target, argv, base_env, env, env_via,
    login)` → `LaunchSpec(argv, env block, cwd, display)`: the PTY environment block for
    Windows / posix; for WSL `wsl.exe -d <distro> --cd <linux cwd> --exec …` with the
    variables either as `env K=V …` on the command line (`env_via="argv"`, as the git
    transport) or through `WSLENV` (`"wslenv"`; always for the plain login-shell profile),
    the command run through the user's login shell (`LOGIN_SCRIPT`) so the PATH of an
    npm / nvm / native `claude` install applies.
  - **Lock file.** `lock_dir` / `lock_file_path(target, port, home, linux_home,
    config_dir)` → `<home>/.claude/ide/<port>.lock`: `%USERPROFILE%` on Windows, `~` on
    Linux / macOS, the distribution's `$HOME` through `\\wsl.localhost\<distro>\…` for WSL
    (the `$HOME` lookup itself boots the distro, so it is the caller's async job).
    `lock_file_content(target, editor_pid, running_in_windows=None)` writes the fields
    Claude Code reads — `pid`, `workspaceFolders` (target paths: Linux for WSL), `ideName`,
    `transport: "ws"`, `authToken`, and `runningInWindows: true` for WSL targets; the
    WebSocket handshake (path `/`, subprotocol `mcp`) carries the token in
    `X-Claude-Code-Ide-Authorization`.
  - **Transport.** `choose_transport(kind, networking_mode, host_ip)` → `Transport(bind,
    connect, reason)`: 127.0.0.1 for Windows / posix targets and WSL mirrored networking;
    for NAT (and unknown modes) the Windows host address on the WSL virtual network, bound
    on that interface only; unspecified (`0.0.0.0`, `::`), loopback, multicast and
    broadcast addresses are refused, as is a distribution without networking. The auth
    token is mandatory in every case. Detecting the mode and the address is not part of the
    contract (`services/wsl_env`, above).
  - **Prompt injection.** `PromptSink.send_when_idle(target, text, queue=True) ->
    SendResult("sent" | "queued" | "refused", reason)` — implemented by the terminal (type
    into the PTY only while `claude` is idle at its prompt, as one bracketed paste); the
    only way the action UI reaches a running `claude`. `RefusingPromptSink` stands in until
    a terminal exists.
  - **Claude Code's side, verified against 2.1.332** (its bundled JavaScript + end-to-end
    probes with a throwaway WebSocket server and a credential-less temporary
    `CLAUDE_CONFIG_DIR`; the module docstring and `docs/dev/wsl-networking.md` have the
    details): lock directories `$CLAUDE_CONFIG_DIR/ide` **and** `~/.claude/ide`; a WSL
    `claude` also scans `$USERPROFILE/.claude/ide` and `/mnt/c/Users/*/.claude/ide`. No
    host field: the host is `CLAUDE_CODE_IDE_HOST_OVERRIDE`, else 127.0.0.1, except a WSL
    `claude` reading a `runningInWindows` lock (default gateway if it answers in 500 ms).
    Stale locks are *deleted* by `claude` (dead `pid` outside WSL; inside WSL only when the
    port does not answer either) — so the bridge re-creates a vanished lock file (a NAT
    distribution's `claude` deletes Windows-side locks whose bridge is loopback-only).
    After the handshake: MCP `initialize`, `notifications/initialized`, `ide_connected`
    `{pid}`, `tools/list`. `ENABLE_IDE_INTEGRATION` is not read. With `runningInWindows`
    `openDiff` paths arrive as Windows paths (`PathMapper.to_host` accepts host paths).
  - **Unknowns** (marked `UNVERIFIED` in the module): the `-i` login shell and non-POSIX
    login shells; mirrored networking end to end (derived from the code only).
  - **Packages.** `services/terminal/` + `ui/terminal/` (terminal),
    `services/claude_bridge/` + `ui/bridge/` (bridge, action UI); both join the window as
    subsystems through its extension points (§11) — panes, status fields, context keys,
    workspace hooks (a live PTY pins its workspace, §7), menus — instead of editing
    `main_frame.py`.

## 9c. Docker support (planned)

- **No Docker SDK**: `services/docker/` drives the `docker` / `docker compose` CLI on the
  AsyncRuntime (detect, `compose config` / `ps` / `events` / `logs -f` / `up` / `exec`),
  like `services/git` and the forge CLIs; long-running streams (events, logs) are child
  processes with back-off restarts and kill-tree on close (the terminal's job objects /
  process groups). For WSL projects the CLI runs inside the distribution
  (`wsl.exe -d … --cd …`).
- **Paths**: a `ContainerMapper` (`core/`, pure) built from the compose bind mounts maps
  host ↔ container paths; for WSL projects it composes with `PathMapper`
  (UNC → Linux → container). Used for debugpy `pathMappings`, the `compose` terminal
  profile's working folder and (later) language-server URI mapping.
- **Debugging**: no new adapter — the DAP client attaches to debugpy in the container;
  Docker support adds launch templates, mapping proposals / checks and an optional generated
  compose override (in the user cache, never the project's compose file).
- **Terminal**: a `compose` profile kind in `core/terminal_profiles`.
- **Language servers**: the container's site-packages copied to a per-image cache
  (`core/docker_packages.py` rules, `services/docker/sitepackages.py` copy through
  `docker cp <ctr>:<dir> -`, `ui/docker_packages/` controller) and passed to basedpyright as
  `extraPaths` through an LSP settings overlay (`LspManager.set_overlay`, no restart); the
  LSP manager stays on the host — for WSL projects too (docker runs in the distribution,
  the cache is on Windows). The cache also maps container library paths to local files for
  the debugger (`frame.ext.get("docker_sitepackages").local_path`).
- **UI**: a `ui/docker/` subsystem (dockable pane, `docker.*` commands, context keys) through
  the window extension points.

## 10. Plugin system

- Location: `<user data>/plugins/<name>/` (a git clone of the plugin's repository) with a
  manifest **`plugin.json`** in the repo root (JSONC tolerated):
  `{"name", "version" (semver), "entry": "module:activate", "min_editor_version",
  "activation": ["on_command:x", "on_syntax:python", "on_startup"], "contributes":
  {"commands": [...], "keymap": [...], "settings": {...}}}`. v1: no external dependencies
  (see the plugin manager below).
- Lazy loading: contributions (command titles, keybindings) are read from the manifest
  without importing the code; the module is imported on the first activation event.
- `activate(api: PluginContext)`; everything registered through the context is disposed on
  deactivate/reload (`ctx.subscriptions`).
- `untitled3000.api` surface (v0, kept small): `command` decorator, `commands.execute`,
  `events.on`, `settings.get`, `window` (active view, open file, show panel, status item,
  quick panel), `view` (text, selections, insert/replace via text commands, gutter markers,
  indicators, annotations), `run_async`, `log`.
- Built-in plugins live in `untitled3000/plugins/` and use only `api` (enforced by an import
  lint test).
- Isolation: every plugin call is wrapped; errors go to a "Plugins" log panel. Plugins run
  in-process (trusted, it's my editor); no sandbox.
- Save participants (API 1.1.0, `ctx.on_will_save`): before a file is written the
  participants that apply to its syntax run one after another (order: `plugins.save_order`,
  then `order`, plugin name); each may return the new full text, synchronously or as a
  coroutine on the async loop. Per-participant timeout + an overall budget; a failure or
  timeout skips the participant, the save always happens; a buffer edited meanwhile is
  saved as it is; otherwise the result is applied as a minimal edit in one undo step
  (`core/minimal_edit.py`). No participants = the unchanged save path. Saves that must
  finish first (closing) wait at most `plugins.save_close_budget_ms` with input disabled.
- Plugin backends (API 1.2.0, `ctx.backend`): the out-of-process escape hatch from
  "plugins run in-process" — a module of the plugin runs in its own Python (the plugin's
  environment, or the project's: locally, in its WSL distribution or its Docker container)
  under a stdlib-only runner shipped with the editor (`api/backend_runtime/`, Python ≥ 3.10),
  spoken to with JSON-RPC 2.0 over stdio (`core/jsonrpc.py`, the LSP framing). Lazy start,
  restart with backoff (given up after 3 crashes in 60 s), `$/shutdown` + 2 s + process
  tree kill on stop; all on the async loop (`services/plugin_backend*.py`). Details:
  `docs/dev/plugin-backends.md`.
- Preview providers and tab toolbars (API 1.2.0, `ctx.preview_provider`,
  `ctx.tab_toolbar`): a tab's preview is generic — `ui/editor/previews.py` (`PagePreview`:
  the split side / bottom, modes toggle / always, the bar, the commands `view.*_preview*`,
  the per-tab memory in `ViewState.preview`) over providers in `app.previews`
  (`ui/editor/preview_registry.py`); the Markdown preview is the first, built-in provider
  (an adapter around `MarkdownPreview`), plugins' providers show a `WebPage` per tab
  (`ui/plugins/previews.py`). Tab toolbars: `app.tab_toolbars` + native panels above the
  editor (`ui/editor/tab_toolbar.py`). Pure rules: `core/previews.py`. Details:
  `docs/dev/markdown-preview.md`, `docs/dev/plugins.md`.
- Margin markers and region markers (API 1.3.0, `View.set_margin_markers` /
  `set_region_markers`): a text margin of their own between the line numbers and the
  diagnostics' dots (`MARGIN_PLUGIN`, `ui/plugins/margins.py`) for the markers and the
  region bars; region rules are annotation rows (`ui/plugins/decor.py`). Their lines follow
  edits with the semantics of Scintilla's own per-line data. Pure rules:
  `core/plugin_marks.py`.
- Diagnostics (API 1.3.0, `ctx.diagnostics`): one app-wide `DiagnosticStore` for every
  plugin (a server per collection, `ui/plugins/diagnostics.py`), watched by every window
  like the settings problems — an *extra store* of the LSP bridge (squiggles, gutter dots,
  hover, edits shift the ranges, status counts) and of the Problems pane; F8 walks a merged
  snapshot of the stores (`DiagnosticStore.merged`).
- Host services (API 1.3.0): what plugins used to build themselves goes through the
  editor — their own settings written into the user file / `project.json` in place
  (`core/jsonc_edit`, `services/settings_writer.py`, applied like a save), native file
  dialogs opened after the call returns (`api.Pending`), persistent key / value storage
  outside the projects (`services/plugin_storage.py`: read once, written atomically in
  the background, deleted on uninstall), a backend's paths ↔ the editor's
  (`core/plugin_backend.BackendPaths`: WSL, Docker bind mounts) and binary data from a
  page in chunks over the bridge (`u3k.postBlob`, `core/webview.BlobAssembler`). Pure
  rules: `core/plugin_host.py`; GUI glue: `ui/plugins/host_services.py`.
- File watching (API 1.3.0, `ctx.watch`): no watcher of its own — named files are
  `app.watcher` file watches (polled on remote paths), folders / globs its tree watches
  with `moves=True` (shared OS watch per folder; remote folders unwatched), events
  coalesced per debounce window (`core/plugin_watch.py`, `ui/plugins/watch.py`); the
  editor's own saves are dropped (`FileWatcher.is_own_write`).
- Debug sessions (API 1.3.0, `ctx.debug`): plugins start sessions in a window's debugger
  (`DebugBridge.start_config`, shown in the Debug UI like the user's) and follow every
  session through `DebugBridge.listeners` (`ui/plugins/debug.py`; pure rules
  `core/plugin_debug.py`); requests go to the window's `DebugManager`.

### Plugin manager (designed 2026-11-28 — minimal, git as the mechanism, no marketplace)

- **Installed list**: `<user data>/plugins.json` — `{name: {"repo_url", "ref" (pinned tag or
  branch), "enabled"}}`; the code lives in `<user data>/plugins/<name>/`. Enable / disable
  without uninstalling (a disabled plugin's manifest isn't even read for contributions).
- **Install** (`plugins.install_from_url`): `git clone` of the repo at a **pinned semver
  tag** (default: the newest tag; a branch only when asked explicitly — never the moving
  HEAD of the default branch). Fallback without git: download the release / tag **zip**
  (GitHub / GitLab archive URL) and unpack. Validate the manifest (`name` matches,
  `min_editor_version` ≤ ours, entry point exists) before enabling; on failure nothing is
  left behind.
- **Updates** (`plugins.check_updates`): after startup, **in the background**
  (AsyncRuntime), `git ls-remote --tags` (or the GitHub API for zip installs) — no change to
  any working tree — compare with the pinned tag (semver). **Never update silently**: a
  notification "N plugins have updates" + an *Update* action (fetch + checkout of the new
  tag, reload the plugin). Auto-update only as an explicit opt-in setting.
- **Monorepo plugins** (0.3.0): a plugin in a folder of a repository of several plugins,
  versioned by per-plugin tags `<folder>/vX.Y.Z` (install spec `<url>#<folder>` /
  `<url> path:<folder>`, pure parser `core/plugin_source.py`). Install = a separate clone
  per plugin (`--filter=blob:none --no-checkout --depth 1 --branch <tag>`, sparse checkout
  of the folder) into staging; the folder is validated and **moved up** to
  `plugins/<name>/`, so the host sees the same layout for every plugin. Checks and updates
  filter tags by the plugin's prefix. `plugins.json` adds `subdir`, `tag_prefix`, `commit`,
  `pinned` (written only when set).
- **Versions** (0.3.0): *Choose Version* (update / downgrade to any version tag; any but the
  newest pins), pin / unpin (no notices, skipped by *Update all* / auto update), *Update
  all*; a periodic check every `plugins.check_interval_hours` while the editor runs; the
  clickable notice opens the list `old → new` with CHANGELOG links.
- **Uninstall**: deactivate, remove the directory (to the Recycle Bin), drop the entry.
- **Dependencies (v1)**: a plugin may import **only the standard library +
  `untitled3000.api`** — the same rule as built-in plugins (import lint at load time warns)
  — plus the packages of its own environment.
- **Environments** (0.3.0): `plugin.json` `requires` (PEP 508) + `env` (`"plugin"` /
  `"project"`). `env: "plugin"` = a private venv per plugin in the user cache
  (`plugin-envs/<name>/<key>`, key = hash of requires / `uv.lock` + `pyproject.toml` / the
  editor's `major.minor`), built with the bundled uv after the install / update (background,
  progress, cancellable, Retry); until it is ready the plugin is *environment missing*
  (contributed, not activated). `env: "project"` = the project's `.venv`, never changed
  without asking (answer remembered per project). Plugin code gets `ctx.environment` (run
  tools from its `bin_dir`; its site-packages is also on `sys.path` while the plugin runs).
  Pure planning `core/plugin_env.py`, uv `services/plugin_env.py`, GUI `ui/plugins/envs.py`.
- **Restore**: plugins listed in `plugins.json` but missing on disk are installed again
  after startup (recorded ref, with their environments).
- **Trust**: a plugin is someone else's code with the editor's full rights → explicit
  install, a pinned ref, no silent code updates; a permission / capability model later.
  Optional central catalogue (one JSON in a repo listing available plugins + URLs) for
  browsing — separate from the installed list; nice-to-have.
- UI: commands `plugins.install_from_url`, `plugins.list` (pane: installed plugins,
  enable / disable, update, uninstall), `plugins.check_updates` — palette, docstrings,
  generated docs.

## 11. UI composition

- One `MainFrame`. **Layout = `wx.aui.AuiManager` with dockable panes**: the *center pane* is the editor area
  (`ui/tabs.py` `EditorTabs`: our owner-drawn tab bar + tab groups, drag to split —
  docs/dev/editor-tabs.md) + the find panel; every side panel is a
  separate AUI pane — **file tree**, **code outline** (classes/methods/fields), **minimap**
  (follows the active editor), **problems**, **git**, **find results**, **terminal**.
  Each pane: dockable left / right / bottom, detachable as a floating window, hideable; panes
  docked on the same side can be stacked as tabs (file tree and outline are independent panes —
  e.g. files left, outline right, or one tab stack).
- **Pane layout is saved on two levels** (`ui/layout_keeper.py`, docs/dev/sessions.md):
  - **Project open → per project**: `AuiManager.SavePerspective()` in the project's session
    (`misc.pane_layout`, in `<project>/.untitled/local/session.json` — §7), applied with
    `LoadPerspective()` on project switch / start-up. A foreign session in an untrusted
    folder does not bring its layout: the global default is used.
  - **No project → global default**: the layout of the no-project window is saved in the
    user data dir (`<user data>/layout/default.perspective`), not in the scratch session.
  - **Inheritance**: a project without its own saved layout is **seeded from the global
    default** (not from hard-coded defaults); the hard-coded layout (`PaneManager`
    `remember_default`) is only the seed of the global default itself (first run, or a
    missing / unreadable file). "View: Reset Pane Layout" → back to the global default
    (a separate command can reset the global default to the built-in one).
  - **Full AUI state**: docking side / layer / row / position, sizes, tab stacks, visibility
    **and floating windows' screen position, size and state** (the perspective string has
    `floatx/floaty/floatw/floath`). On restore every floating window is validated against
    the monitors connected *now* (`wx.Display`): a window that isn't on any monitor
    (disconnected screen, lower resolution) is pulled back onto the primary display —
    never restored off-screen.
  - **When**: on every layout change (pane shown/hidden/docked/floated/moved/resized,
    debounced ~1 s) and on project switch / close / app exit.
  - Unknown or missing panes in a perspective are ignored, so saved layouts survive new
    panes being added (new panes keep their default placement).
- Every pane has a named toggle command (`view.toggle_<pane>`) in the palette with a key
  binding; pane registration goes through one place (`ui/panes.py`) so plugins can add panes
  later via the plugin API.
- **Extension points** (`ui/extensions.py`, `frame.ext`): a feature area plugs into the
  window as a *subsystem* (`ui/subsystems.py`: a module with `install(frame)` and its
  documented `CONTEXT_KEYS`) — panes (`add_pane`), status-bar fields after the built-in
  ones (`add_status_field`), context-key providers, workspace hooks (shown / parked /
  discarded / keep alive / close warnings), menu contributions (merged like plugin
  manifests' `menu`), theme / layout / close callbacks, named per-window services.
  MicroPython (`ui/micropython/subsystem.py`) and the debug session's status field use
  them; new areas (terminal, Claude Code bridge) add files in their own packages instead
  of editing `main_frame.py` (docs/dev/extensions.md). A later plugin API for panes /
  status items is meant to sit on top of the same registry.
- Panes built so far: AUI frame layout, file tree, minimap, find results, per-project
  perspective, outline, problems, git, debugger, code review, MicroPython, terminal.
- Quick panel (palette, Goto Anything, project switcher) = one reusable borderless popup with a
  text field + owner-drawn virtual list.
- Themes: JSON colour scheme (TextMate-style scopes) mapped to STC styles per lexer; dark default.
- DirectWrite rendering (`SetTechnology(STC_TECHNOLOGY_DIRECTWRITE)`) on Windows.

## 12. Errors, logging, safety

- `logging` to `<user log dir>/untitled3000.log` (rotating). Unhandled exceptions in wx handlers
  are logged and shown non-modally, not crashing the app.
- Hot-exit autosave of dirty buffers on idle (debounced) → even a crash loses at most seconds.
- No secrets stored anywhere; GitHub through `gh`, GitLab through `glab`.

## 13. Testing

- `pytest` for core/services (no wx). Services tested against fakes (fake LSP server script,
  temp git repos, fake `mpremote`).
- A guard test asserts `core`/`services` import without wx.
- UI features: manual click-test checklists; a few smoke tests that create
  the frame headlessly where practical.
- `bench/` scripts print measured values vs budgets.

## 14. Decisions taken (2026-11-27)

1. **wxPython 4.3.2** (wxWidgets 3.3.4, Scintilla 5.0.0); policy: newest stable dependencies.
2. ripgrep is user-installed; app resolves `search.rg_path` → PATH → Python fallback.
3. Alt+F3 / Ctrl+D on a non-empty selection: literal, always case-sensitive, not whole-word.
