# Claude Code IDE bridge

The bridge is what Claude Code already looks for in an IDE: an MCP server on a local
WebSocket, announced by a lock file in `~/.claude/ide/`, exactly like the VS Code and
JetBrains integrations — not a generic MCP server of our own. User side:
[Claude Code](../user/claude-code.md). The seam with the terminal is `core/claude_target.py`
([extension points](extensions.md#the-terminal--claude-code-seam-coreclaude_targetpy)).

## Layers

```
services/claude_bridge/        wx-free (guard test), on the AsyncRuntime loop
  protocol.py                  every message shape — the ONE module to patch
  server.py                    Bridge (per workspace) → Endpoint (per environment) → connections
  placement.py                 where an endpoint listens / announces itself (loopback, WSL)
  lockfile.py                  ~/.claude/ide/<port>.lock: atomic write, removal, stale cleanup
ui/bridge/                     GUI thread
  subsystem.py                 install(frame): services, context keys, Claude menu, hooks
  commands.py                  claude.* commands (light: imported at startup)
  service.py                   ClaudeBridgeService: lifecycle, notifications, status, at_mention
  tools.py                     EditorTools: the tools answered from the editor
  diff.py                      openDiff: DiffController + DiffPage (Accept / Reject)
```

Only `ui/bridge/subsystem.py`, `commands.py` and the light top of `service.py` are imported
at startup; the server, `websockets` and the diff tab load with the first Claude Code
target (startup budget).

## Lifecycle

1. The terminal creates a `ClaudeTarget` (`make_target`) and adds it to the window's
   `TargetRegistry` (`frame.ext.get("claude_targets")` — provided by whichever subsystem is
   installed first; both check `ext.has` before `provide`).
2. `ClaudeBridgeService` listens (`on_change`). A new target without a bridge is *placed*
   (`Placer.place_now`): Windows / Linux / macOS — loopback and `~/.claude/ide` (always
   scanned by `claude`, also with `CLAUDE_CONFIG_DIR` set: 2.1.332's `ICo()` lists
   `$CLAUDE_CONFIG_DIR/ide`, then `~/.claude/ide` whenever `CLAUDE_CONFIG_DIR` is set, inside
   WSL also `$USERPROFILE/.claude/ide` and `/mnt/c/Users/*/.claude/ide` — so one lock there
   serves every configuration folder, `claude.config_dir` included), synchronously; WSL —
   `Placer.place` asks `services.wsl_env.ENVIRONMENT.detect(distro, boot=True)` (`$HOME`,
   networking mode, the Windows host address); `WslNetwork.transport()` decides; cached →
   synchronous for later targets of that distribution.
3. The project's `Bridge` is created on its first target (one per workspace, shared by its
   terminals), with a session token (`secrets.token_hex(16)`). `open_endpoint(placement,
   target)` returns the environment's endpoint, binding the listening socket **now** (port
   known synchronously) and serving + writing the lock file in the background.
4. The service completes the target: `registry.update(target.with_bridge(endpoint,
   lock_path))` — inside the terminal's `add` call when the placement was synchronous,
   else when the WSL detection is done. The terminal's spawn waits for it: the service
   registers `launch_hook(target, proceed)` with `frame.ext.get("terminal").add_launch_hook`
   (one dispatcher turn after install, so the subsystem order does not matter) and calls
   `proceed()` once the target has its bridge — or cannot get one (then `claude` starts
   without it); the terminal waits at most `terminal.claude.bridge_timeout_s`. At spawn
   time the terminal re-reads `registry.get(id)`, so `launch_spec` / `bridge_env` carry
   `CLAUDE_CODE_SSE_PORT`, `ENABLE_IDE_INTEGRATION=true` and, for WSL,
   `CLAUDE_CODE_IDE_HOST_OVERRIDE` (the token only in the lock file). Listeners should
   read `registry.get(id)` for the current target (the update happens inside `add`'s
   notification).
5. `registry.remove(id)` → `bridge.release(id)` closes endpoints nobody uses (connections,
   socket, lock file); the last endpoint gone → the bridge stops. Window close
   (`ext.on_close`) stops every bridge; lock files still tracked at interpreter exit are
   removed by an `atexit` hook; one left by a crash is removed by the next bridge starting
   in that directory (`lockfile.remove_stale`: only `ideName == "Untitled 3000"` whose
   `pid` is not running — `platform.pid_alive`). While an endpoint lives, its lock file is
   re-created when it vanishes (see WSL below).

**Endpoints** are keyed by environment **and terminal** (`windows/t1`, `posix/t2`,
`wsl:<distro>/t3` — the service appends the terminal id to the placement's key): each
Claude Code terminal has its own bind address, port, lock file, `PathMapper` and workspace
folders (Linux paths for WSL). A connection belongs to the endpoint it arrived on, which
decides how its paths are mapped **and which terminal's Claude Code it is** — the only
reliable identification (the `ide_connected` pid is the `claude` process, not the PTY's
child for npm shims or `wsl.exe`). All endpoints of a bridge share the token. Several
locks of one project are listed by a hand-started `claude`'s `/ide`; a terminal's own
`claude` picks its port (`CLAUDE_CODE_SSE_PORT`). Bind addresses come from
`choose_transport` — never `0.0.0.0` / `::` (`_listen` refuses them too).

## Claude Code hooks

For the agent changes review ([agent-changes.md](agent-changes.md#the-hooks-uiagent_changeshookspy))
the editor also gets Claude Code's **HTTP hooks** `UserPromptSubmit` (every prompt, also one
typed straight into the CLI — and the ones Claude Code injects itself: a background
subagent handing back, a finished background task), `Stop` (a turn ended) and `PreToolUse`
/ `PostToolUse` of the file-writing tools (`WRITE_TOOLS`: `Edit`, `Write`, `MultiEdit`,
`NotebookEdit`). Pure part: `core/claude_hooks.py`; listener:
`services/claude_bridge/hook_server.py`.

- **Only the session the editor starts.** `plan_launch` → `claude_hook_args` puts
  `--settings <inline JSON>` after a Claude Code profile's arguments when the target's
  `BridgeEndpoint.hooks_port` is set (after, not in front: a profile that starts Claude Code
  through a launcher — `command: ["npx"]`, `args: ["@anthropic-ai/claude-code"]` — must get
  the flag behind the launcher's own arguments; a real Claude Code was run only with the
  flag first, and the two orders are the same for a command line of options).
  Every hook URL ends with the terminal's id (`/prompt/t3`; `claude_hooks.hooks_settings(…,
  terminal)`, read back by `split_hook_path` → `HookEvent.terminal`): one listener serves
  all Claude Code terminals of a project and a hook's payload does not say which of them
  sent it, so `Bridge._deliver_hook` takes the terminal from the path (a path without an id,
  or the id of a terminal the endpoint no longer serves: the endpoint's first terminal).
  Nothing is written to any `.claude/settings*.json`. The
  JSON (one ASCII line) is `{"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "http", "url":
  "http://HOST:PORT/prompt/t3", "timeout": 20, "headers": {"Authorization": "Bearer
  $U3K_HOOK_TOKEN"}, "allowedEnvVars": ["U3K_HOOK_TOKEN"]}]}], "Stop": [… /stop …],
  "PreToolUse": [{"matcher": "Edit", "hooks": [… /pre-tool, "timeout": 5 …]}, {"matcher":
  "Write", …}, …], "PostToolUse": [… /post-tool …]}}` — about 2 kB. One matcher group per
  tool, each an exact name: the list form `Edit|Write` would put a `|` on the command line
  the document travels on (a `claude.cmd` shim goes through `cmd.exe`).
- **Token transport.** `U3K_HOOK_TOKEN` (the bridge's `hooks_token`, a second
  `secrets.token_hex(16)`, never the WebSocket token: it is in the environment of `claude`
  and of everything it starts) goes through `launch_spec(secret_env=…)`: the environment
  block natively, `WSLENV` for WSL whatever `claude.env_via` says — never on a command line,
  never in a file. Claude Code interpolates it into the header itself.
- **Inline JSON, not a file**, because it is proven: the opt-in real-WSL test
  (`tests/services/claude_bridge/test_e2e_wsl_hooks.py`) runs the exact launch
  (`plan_launch` → `windows_command` → `CreateProcess` → `wsl.exe` → login shell) with a
  stand-in for `claude` and gets the JSON byte-identical and the token through `WSLENV`
  (both `env_via` modes); `tests/services/terminal/test_terminal_pty.py` does the same
  through a `claude.cmd` npm shim (`cmd.exe` quoting). No file means nothing to clean up.
- **A profile with its own `--settings`** (or `--settings=…`) keeps it and gets no hooks
  (logged once per profile): how Claude Code merges two `--settings` flags is unknown.
- **The listener.** `Bridge.open_endpoint(…, hooks=True)` (the service passes
  `agent_changes.enabled and agent_changes.cli_hooks` — so the settings apply to terminals
  started afterwards) binds a second socket on the endpoint's `bind_host` (loopback
  natively, the WSL gateway address for NAT-mode WSL; the URL uses `connect_host`), started
  and closed with the endpoint. A listener that fails to start closes its socket and is dropped: the port is already in the launch, and a refused connection is a fast, non-blocking hook error where an open port nobody accepts on would hold every prompt for the 20 s hook timeout. Asyncio streams, one request per connection: `POST` to
  `/prompt`, `/stop`, `/pre-tool` or `/post-tool` only (`404` / `405`), `Authorization` compared with
  `secrets.compare_digest` (`401`), `Content-Length` (or chunked) required (`411`), caps
  16 KiB header / 1 MiB body (`413`) / 10 s to send the request / 16 connections. A refused client is drained before the close (else the reset loses the answer): for 1 s when it was authenticated, but only 0.2 s and **without holding a connection slot** when it was not (bad / missing token, refused `Host` / `Origin`, no HTTP, header over the cap), so a local process without the token cannot keep the 16 slots busy (it can still hold one while it is *sending* its header, up to the 10 s). The answer
  is always `200` with **no body** (also for a body it cannot parse): Claude Code waits for
  the answer before it works on the prompt and a body like `{"decision": "block"}` blocks it.
  Nothing raises into the loop.
- **Routing.** Endpoints are per terminal, so the endpoint names the terminal; the payload's
  `cwd` (a Linux path for WSL) is mapped with the endpoint's `PathMapper` and must lie in
  the project (`hook_root`), else the event is ignored (a WARNING with both paths, once per endpoint). The event is posted to the GUI
  thread → `ClaudeBridgeService.hook_event` → `on_hook(terminal_id, root, event, done)` (set
  by `AgentHooks` while the review is on). A `prompt`'s `200` is sent when `done()` is called
  or after `PROMPT_ANSWER_CAP_S` (8 s, well below the hook's 20 s timeout); a `pre_tool`'s
  likewise within `PRE_TOOL_ANSWER_CAP_S` (3 s; the hook's own timeout is 5 s — a tool call
  never waits long for the editor); `stop` and `post_tool` are answered at once
  (`core.claude_hooks.HELD`). `HookEvent.received` is the listener's `time.monotonic()` at
  arrival, so the host knows when a held answer goes out at the latest. *Claude: Restart
  Bridge* rebinds the hook port with the same token (the running `claude` keeps its URL).
- **Tool events.** `parse_hook` takes `tool_name` and the file from `tool_input`
  (`file_path`, for `NotebookEdit` `notebook_path`), `agent_id` when a subagent made the
  call. `Bridge._deliver_hook` maps the file with the endpoint's `PathMapper` (a relative
  path against the payload's `cwd`) — `tool_file` — and delivers the event only for a file
  inside the project, with `event.path` already the editor's path; a call naming no file or
  one outside the project is answered and dropped. The answer is always an empty `200`: no
  permission decision, the tool goes through Claude Code's normal permission flow.
- **Verified** (Claude Code 2.1.337 inside WSL, by hand): the document above given as a
  file path; the POST reaching a listener on the Windows side at the WSL gateway address;
  `$U3K_HOOK_TOKEN` interpolated from the `claude` process environment; the payload keys
  (`UserPromptSubmit`: `cwd`, `hook_event_name`, `permission_mode`, `prompt`, `prompt_id`,
  `session_id`, `transcript_path`; `Stop`: also `background_tasks`, `effort`,
  `last_assistant_message`, `session_crons`, `stop_hook_active`); Claude Code waiting for
  the answer (a 3 s delay delayed the turn) and a `block` body blocking the prompt.
- **Verified, tool hooks** (Claude Code 2.1.337 inside WSL, 2026-12-07: one headless run
  with the document of `hooks_settings_json` given inline, against a stand-in listener that
  held every `PreToolUse` answer for 1.5 s): the inline JSON with the four events and one
  matcher group per tool is accepted; `PreToolUse` and `PostToolUse` arrive for `Write` and
  `Edit` with `tool_name`, `tool_use_id`, `tool_input.file_path` (absolute; `Write`:
  `content`, `Edit`: `old_string` / `new_string` / `replace_all`), plus `cwd`, `effort`,
  `permission_mode`, `prompt_id`, `session_id`, `transcript_path`; **the write waits for the
  `PreToolUse` answer** (the file was unchanged — or still absent — after the hold, and
  changed when `PostToolUse` arrived); a subagent's `Write` sends both with `agent_id` and
  `agent_type`; the token is interpolated for every event. `PostToolUse` also carries
  `duration_ms` and `tool_response` (`filePath`, `originalFile` — the text before the
  write —, `structuredPatch`, `userModified`, …): unused so far; `originalFile` could
  back up a `PreToolUse` capture that came too late (it is decoded text, not bytes). A
  foreground subagent's result does **not** fire `UserPromptSubmit` (a background one's
  hand-back does).
- **Not verified, tool hooks**: `NotebookEdit`'s `notebook_path`; `PreToolUse` relative to
  an interactive permission prompt (the run used `acceptEdits`); a timeout / connection
  error being non-blocking for a tool call (documented). If a version sends none of these
  events, nothing breaks: the review falls back to the watcher / scan / `git status`.
- **Not verified**: Claude Code reading the *inline* JSON form (documented; the argv
  transport itself is proven, see above); a connection failure / non-2xx / timeout being a
  non-blocking error (documented); hooks held back in an untrusted folder (documented —
  then no events arrive and the review falls back to the gate + `TurnWatch`); old Claude
  Code versions meeting an unknown hook type; two `--settings` flags; whether `Stop` fires
  after an Esc interrupt.

## The review guide endpoint

The hook listener also serves an MCP endpoint (`/mcp/<terminal id>`, `mcp_http.py`) with two
tools, `submit_review_guide` and `answer_review_question` (ask the agent about a hunk); the launch adds an inline `--mcp-config` (server `untitled3000`,
`Authorization: Bearer ${U3K_HOOK_TOKEN}`) and `permissions.allow` in the `--settings`
document (`claude_argv`). Protocol subset, security and the tool contract:
[review-assist](review-assist.md#the-agents-review-guide). `--strict-mcp-config` is never
passed.

## The protocol (`protocol.py`)

Followed: coder/claudecode.nvim `PROTOCOL.md` and its `lua/claudecode/tools/*.lua` at
commit `c9fcdcd973571e6c53e5b44346da91dc4c954963` (2026-11-10) — `REFERENCE_COMMIT`;
checked against Claude Code `CHECKED_CLI_VERSION`.

- Handshake: WebSocket upgrade on `/` with `X-Claude-Code-Ide-Authorization: <token>` →
  HTTP 401 otherwise (`Bridge._check_auth`, constant-time compare); the subprotocol `mcp`
  is selected when offered (Claude Code 2.1.332 does), a client without one is accepted.
- JSON-RPC 2.0 text frames. Requests run as tasks (concurrently per connection);
  notifications are handled inline.
- MCP: `initialize` (echoes the client's `protocolVersion` when it is one of
  `MCP_VERSIONS`), `notifications/initialized`, `tools/list`, `tools/call`, `prompts/list`,
  `resources/list`, `ping`. Claude Code's own `ide_connected {pid}` is recorded.
- Tools (`TOOLS`): `openFile`, `openDiff` (blocking), `getCurrentSelection`,
  `getLatestSelection`, `getOpenEditors`, `getWorkspaceFolders`, `getDiagnostics`,
  `checkDocumentDirty`, `saveDocument`, `closeAllDiffTabs`; `close_tab` is callable but not
  listed (like claudecode.nvim). Not implemented: `executeCode` (Jupyter).
- Results: JSON as the text of one content item, except `openDiff` (`FILE_SAVED` + the
  final content, or `DIFF_REJECTED` + the tab name), `close_tab` (`TAB_CLOSED`),
  `closeAllDiffTabs` (`CLOSED_<n>_DIFF_TABS`). Errors: `ToolError` → JSON-RPC error
  (`-32000` tool error, `-32602` bad arguments, `-32601` unknown tool).
- What Claude Code 2.1.332 does with them (its bundle, read 2026-11-29): the model sees
  **only** `mcp__ide__getDiagnostics` and `mcp__ide__executeCode` — every other
  `mcp__ide__*` tool is filtered out of its tool list (`ig=[…executeCode, …getDiagnostics]`,
  `Mu(name)`); `openFile`, `getOpenEditors`, `saveDocument` are never called (its changelog:
  "Removed unused tools from the IDE connection (openFile, saveDocument, getOpenEditors and
  related)"); a request to open a file therefore cannot reach the editor. **`openDiff`** is
  called by Claude Code itself, in the permission question of an Edit / Write call, when
  (`it()`): an MCP client named `ide` is connected (no IDE-name allowlist, no capability or
  `tools/list` check, no `closeAllDiffTabs` precondition), the global config's `diffTool`
  is `"auto"` (the default; `/config` → *Diff tool*), the file is not on a non-WSL UNC path
  and not a notebook, and the call does not run on another machine. No question (auto /
  accept-edits mode, allow rules) = no diff. The tab name is `✻ [Claude Code] <file>
  (<6 hex>) ⧉`; after **every** answer Claude Code calls `close_tab(tab_name)`; an answer
  other than `FILE_SAVED` / `DIFF_REJECTED` / `TAB_CLOSED` is logged and the terminal
  question stays. Which IDE it connects to: the lock whose port is `CLAUDE_CODE_SSE_PORT`,
  whatever other locks (VS Code's) say — a VS Code lock for the same folder cannot take
  over a terminal the editor started.
- Notifications to Claude Code: `selection_changed` (text, `filePath`, `fileUrl`,
  `selection.start/end` 0-based, `end` exclusive, `character` in UTF-16 units like VS
  Code, `isEmpty`), `at_mentioned` (`filePath`, 0-based `lineStart` / `lineEnd`, the last
  line included).

**When Claude Code changes the protocol:** patch `protocol.py` (shapes, tool schemas,
result texts), adjust `tests/services/claude_bridge/test_bridge_protocol.py`, bump
`REFERENCE_COMMIT` / `CHECKED_CLI_VERSION`, run `tests/manual/claude_e2e.py` against the
new CLI. The server and the editor side use the module's functions and constants only.

## Threads

The WebSocket side runs on the AsyncRuntime loop. A `tools/call` becomes a `ToolCall`
(validated arguments, the endpoint's mapper and target cwd, the client) posted with the
`Dispatcher` to the GUI thread, where `BridgeHost.call_tool(bridge, call, reply)`
(`ClaudeBridgeService` → `EditorTools`) answers by calling `reply` once, from any thread.
Non-blocking tools must answer within `TOOL_TIMEOUT` (30 s); `openDiff` has no limit — the
GUI never blocks, the loop awaits a future. Client changes / disconnects reach the GUI as
`clients_changed` / `client_gone`; `Bridge.broadcast(build)` builds a message per endpoint
on the GUI thread (path mapping) and sends it on the loop.

## The editor side

- **Paths**: `call.host_path(p)` (accepts `file://` URIs; relative = against the target's
  project root) and `call.target_path(p)`; `PathNotMappable` → a tool error.
- **Workspace**: tools act on the bridge's workspace — the one shown, or a parked one (read
  tools answer from its tabs; `openFile` / `openDiff` in a parked workspace are reported in
  the status bar).
- **openFile** shows the tab without taking the keyboard focus from the terminal
  (`focus=False, select=makeFrontmost`); `startLine`/`endLine` (1-based), `startText` /
  `endText` / `selectToEndOfLine`.
- **Selections**: polled every `SELECTION_POLL` (0.15 s) while a client of the shown
  workspace is connected; sent when the selection was stable for one tick — only to the
  endpoint of the project's **active target** (`TargetRegistry.active_for`: the Claude Code
  terminal focused or used by an action last, else the newest; `selection_receivers`),
  to all with `claude.broadcast_selection`. When the active target changes
  (`on_active_change`) the current selection is sent again to the new one.
- **Diagnostics** come from the project's `DiagnosticStore` (`frame.lsp.hub.project_of`);
  columns are converted to UTF-16 for files open in the editor.
- **openDiff** (`diff.py`): reads the old file off the GUI thread, opens a `DiffPage`
  (not an `EditorPage`, so never saved in the session) with a unified diff and Accept /
  Reject. Accept → `FILE_SAVED` + the content; Claude Code writes the file; after
  `VERIFY_AFTER` seconds the file is checked and, if it does not hold the accepted text,
  that text goes into the file's tab as one undoable unsaved change. Reject / closing the
  tab / `close_tab` → `DIFF_REJECTED`. The same `tab_name` again replaces the diff. A
  disconnected client's pending diffs close.
- **at_mention** (`frame.ext.get("claude_bridge").at_mention(target, path, line_start,
  line_end)` → `"sent" | "queued" | "no_bridge"`): queued until that target's `claude` has
  initialized (60 s), sent to its endpoint only (= that terminal). Claude Code inserts
  `@<path relative to its cwd>#L<a>-<b> ` into its input and submits nothing — the Claude
  actions therefore no longer use it for prompts: they type the same reference as part of
  the prompt (`claude_target.mention_ref`) and submit it (docs/dev/terminal.md, PromptSink);
  only *Mention Selection* still sends `at_mentioned`.
- **The context chip**: with a selection reported, Claude Code 2.1.332 draws
  `[⧉ In views.py]` (caret only) or `[⧉ N lines selected]` at the start of its input line
  (RGB 71,130,200); the terminal's idle heuristic does not count it as typed text
  (`terminal.claude.context_chip_pattern`, docs/dev/terminal.md). Reproduced with
  `tests/manual/claude_tui_probe.py --chip-only` (the real `claude`, an empty temporary
  `CLAUDE_CONFIG_DIR`, this bridge sending `selection_changed`).

## WSL

Pluggable through `ClaudeBridgeService.placer` (a `Placer`: `place_now(target)` /
`async place(target)` → `Placement(key, bind_host, connect_host, lock_dir, mapper,
reason, lock_extra, check_from)`). `DefaultPlacer` follows the verified facts
([WSL networking](wsl-networking.md#what-the-bridge-does-for-a-wsl-target)):

1. `ENVIRONMENT.detect(distro, boot=True)` → `WslNetwork`; `transport()` not ok → the
   reason goes to the status bar / Bridge Status, no bridge for that terminal.
2. Bind `t.bind_host` (NAT: the Windows host address only — the first `listen()` there
   shows the Windows firewall prompt; mirrored: 127.0.0.1).
3. The lock file in the distribution's `~/.claude/ide` (`lock_dir(target,
   linux_home=net.home)` through `\\wsl.localhost`), content from `lock_file_content`:
   Linux `workspaceFolders`, `runningInWindows: true`. `CLAUDE_CODE_IDE_HOST_OVERRIDE`
   reaches `claude` through `bridge_env` / `launch_spec` (the terminal).
4. NAT (`check_from`): after binding, the service runs `ENVIRONMENT.probe_from_distro(distro,
   host, port)`; `timeout` = the firewall drops it → `Claude: blocked` and the fix in
   Bridge Status (`service.FIREWALL_HINT`). The editor never changes the firewall or
   `.wslconfig`.
5. `openDiff` paths from a WSL `claude` arrive as UNC paths; `PathMapper.to_host` accepts
   them.

Every lock file is watched (`LOCK_CHECK`, 2 s) and written again when it disappears:
`claude` deletes locks it thinks are stale (dead `pid` outside WSL; a NAT distribution's
`claude` deletes loopback-only Windows locks).

Automated tests never listen on the host address (firewall prompt): they fake the
detection (`tests/fake_claude.FakeEnvironment`) and simulate a blocked NAT endpoint on
loopback.

## Testing

- `tests/fake_claude.py` — `FakeClaude`: a WebSocket client on its own loop speaking the
  protocol (`connect(port, token)`, `initialize()`, `call` / `call_async`,
  `next_notification`, `drain_notifications`); `ThreadDispatcher` for service tests.
- `tests/services/claude_bridge/` — protocol shapes, placement (incl. a real WSL probe,
  `wsl_integration`), the server with a scripted host: handshake, 401 without / with a
  wrong token, routing and path mapping, blocking calls, timeouts, disconnects,
  broadcasts, lock files (content, permissions, stale cleanup), a WSL endpoint (fake
  distribution).
- `tests/ui/test_claude_bridge_ui.py` — a real window: lifecycle from the registry and the
  terminal's launch hook (a fake terminal), every
  tool, diff Accept / Reject / close / replace / disconnect, the not-written fallback,
  at-mentions, a WSL target with a fake distribution. GUI tests keep the wx loop running
  while a call waits: `fut = c.call_async(…)`; `pump(fut.done)`.
- Lock files never go to the real `~/.claude`: the `u3k` fixture sets `U3K_CLAUDE_HOME`
  (`placement.ENV_TEST_HOME`) to a temp dir.
- `tests/manual/claude_e2e.py` — the real `claude` in a pseudo console (Windows ConPTY /
  a pty) against the bridge, with an empty temporary `CLAUDE_CONFIG_DIR` seeded only with
  "onboarding done" / "folder trusted" (no credentials: it cannot reach a model); nothing
  is typed. Checked with 2.1.332: `initialize` (2025-11-25), `notifications/initialized`,
  `ide_connected`, `tools/list`, `prompts/list`.
