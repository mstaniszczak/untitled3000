# Debugger (DAP client)

Own Debug Adapter Protocol client, wx-free and asyncio, in `src/untitled3000/services/dap/`;
the pure models it uses live in `core/`. Python debugging goes through **debugpy** (a
dependency of the editor); C / C++ through **lldb-dap** (or gdb's DAP) — see "C / C++"
below. The UI ("UI side" below) builds on the `DebugManager` API.

## Layers

| Module | Role |
|---|---|
| `core/breakpoints.py` | `Breakpoint` (0-based line, condition, hit condition, log message, enabled + session state), `FunctionBreakpoint`, `BreakpointStatus`, `BreakpointStore` (per project: add / toggle / update / `shift` on edits / `rename_path` / `apply_status` / JSON) |
| `core/watches.py` | `Watch`, `WatchList` (expressions; results are session state, kept by the UI) |
| `core/launch.py` | `.untitled/launch.json`: `LaunchConfig`, `parse_launch` / `load_launch_file` (validation with line/col), `default_configs`, `starter_text`, `${…}` `substitute` / `resolve` |
| `services/dap/protocol.py` | sans-IO DAP endpoint: `seq` / `request_seq` correlation, `DapError` (formatted `body.error`), events, reverse requests. Reuses `FrameParser` / `encode_frame` from `core/jsonrpc.py` (same `Content-Length` framing) |
| `services/dap/types.py` | `TypedDict`s for the DAP subset we use (1-based lines) |
| `services/dap/models.py` | frozen result dataclasses (`Thread`, `StackFrame`, `StackPage`, `Scope`, `Variable`, `EvaluateResult`, `ExceptionFilter`, `ExceptionInfo`, `Completion`, `Source`) + conversion from DAP (to **0-based** lines/columns) |
| `services/dap/python.py` | interpreter lookup for the debuggee, `debuggee_env` (swap the editor's venv for the project's) |
| `services/dap/adapters.py` | `DebugAdapter` protocol + registry by launch `type`; `PythonAdapter` (debugpy); `AdapterCommand` (process, stdio) / `AdapterSocket` (TCP); `PreparedLaunch` |
| `services/dap/native.py` | `LldbDapAdapter` (`lldb-dap`), `GdbAdapter` (`gdb`): lookup, launch / attach arguments, the Python DLL lldb needs on Windows; registered on first use of the registry |
| `services/dap/build.py` | the configuration's `"build"` command: run, stream output, stop (`run_build`) |
| `core/toolchain.py` | `find_program`, `llvm_bin_dirs`, `pe_imports` / `python_dll_needed` / `find_dll_dir` (shared with clangd) |
| `services/rpc/` | shared with the LSP client: `StreamTransport` (spawned process — stdout read loop, stderr drain + tail — or a connected TCP stream pair; writes, end of stream, kill / close) and `PendingRequests` (request futures, timeout / cancel hook, `fail_all`) |
| `services/dap/client.py` | `DebugAdapterClient`: one adapter connection on a `StreamTransport` + `PendingRequests` (composition): spawn or connect with retries, `seq` requests, `cancel`, events, reverse requests, wait-for-EOF then kill on stop |
| `services/dap/session.py` | `DebugSession`: handshake, state machine, breakpoints, execution control, inspection; `SessionInfo` snapshot |
| `services/dap/events.py` | event dataclasses for the UI sink |
| `services/dap/manager.py` | `DebugManager`: the UI-facing, thread-safe API |
| `services/dap/config.py` | `DebugSettings` / `settings_from(get)` for the `"debug"` settings section |

## Threading

- Session/client/manager state lives on the `AsyncRuntime` loop thread.
- Every `DebugManager` method can be called from the GUI thread and **never blocks**:
  `configure`, `set_breakpoints`, `set_all_breakpoints`, `set_function_breakpoints`,
  `set_exception_filters` only enqueue (`call_soon_threadsafe`, FIFO); everything else
  returns a `concurrent.futures.Future` (`future.cancel()` cancels the request and sends DAP
  `cancel` when the adapter supports it). Use `run_async`-style callbacks +
  `dispatcher.post` for results.
- Events go to the `sink` **on the loop thread**: pass
  `lambda ev: dispatcher.post(lambda: handle(ev))`.
- `sessions()` / `active_session()` return immutable `SessionInfo` snapshots, safe from any
  thread.
- `adapter.prepare()` (interpreter lookup: file checks) runs in a worker thread
  (`asyncio.to_thread`).

**One `DebugManager` per window**: breakpoints, watches and `launch.json` belong to the
project the window shows, and so do the debug panes. It allows `max_sessions` live sessions
(default 1 → `SessionActive` when starting a second; the UI asks "stop the running
session?" and calls `terminate()` first). Every method takes `session_id=None` (= the newest
live session), so several sessions later need no API change.

## Session lifecycle

```
initialize ─►                                ◄─ capabilities        → CapabilitiesEvent
launch/attach ─►                              (debugpy answers only after configurationDone)
                                             ◄─ initialized (event)
setBreakpoints per file, setFunctionBreakpoints, setExceptionBreakpoints ─►
configurationDone ─►                         ◄─ launch/attach response → "running"
```

`SessionState`: `initializing` → `running` ⇄ `stopped` → `exited` (debuggee ended, exit code
known; may be skipped, e.g. attach) → `terminated` (final; adapter gone). Each phase of the
start is bounded by `debug.adapter_timeout_s`; other requests by `debug.request_timeout_s`.
A failed start kills the adapter tree, emits `SessionStateEvent("terminated", error=True,
message=…)` and the `start()` future raises.

- Resume commands switch to `running` **before** the request goes out (a `stopped` that
  follows the response in the same read must win); an error response restores `stopped`.
- `terminated` from the adapter → `disconnect` → kill the adapter tree after 0.3 s.
- `terminate()`: launch → DAP `terminate` (graceful; debugpy kills the debuggee), then if the
  session is still alive after `adapter_timeout_s / 3`, `disconnect(terminateDebuggee=true)`;
  a second call goes straight to `disconnect`. Attach → `disconnect(terminateDebuggee=false)`
  (the program keeps running).
- Stop while the adapter is being spawned / connected: `client.stop()` sets `_stopping`
  before there is a process; `client.start()` checks it when the spawn returns, kills the
  new tree and raises `AdapterNotRunning` (the start future fails; the debuggee never
  launches).
- `restart()` is emulated (debugpy has no `restart` request): terminate, then start the same
  configuration with the same variables/inputs → a new session id.
- Adapter crash (EOF without us stopping it): pending requests fail with
  `AdapterNotRunning`; `SessionStateEvent("terminated", error=True)` carries the exit code
  and the last 20 stderr lines.
- The transport (`services/rpc/StreamTransport`, shared with the LSP client) is the same
  for a spawned adapter and a socket; two choices differ from the LSP client and are its
  parameters: a failing read loop is logged and reported like an exit but does **not** kill
  the adapter by itself (the session's `client.stop()` does), and a `ConnectionError` from
  the socket is a debug-level "connection lost", not a logged failure.
- Reverse requests: `runInTerminal` and `startDebugging` are answered with an error (we
  announce `supportsRunInTerminalRequest: false`, `supportsStartDebuggingRequest: false`).

Breakpoints change while running: the manager forwards `set_breakpoints(path, …)` to live
sessions, which send `setBreakpoints` for that file. Sends are serialised and coalesced per
file (only the newest list goes out after the one in flight).

## API (`untitled3000.services.dap`)

```python
DebugManager(runtime, sink, *, settings=None, root=None, project_python=None,
             search_path=None, max_sessions=1)

# non-blocking (enqueue only)
configure(*, settings=None, root=<unchanged>, project_python=<unchanged>)
set_breakpoints(path: str, breakpoints: Sequence[Breakpoint])      # all of one file; [] clears
set_all_breakpoints(by_path: Mapping[str, Sequence[Breakpoint]])  # BreakpointStore.snapshot()
set_function_breakpoints(breakpoints: Sequence[FunctionBreakpoint])
set_exception_filters(choices: Mapping[str, bool], conditions: Mapping[str, str] | None = None)

# snapshots (any thread)
sessions() -> list[SessionInfo]          # live ones, oldest first
active_session() -> SessionInfo | None   # newest live one
settings -> DebugSettings;  DebugManager.known_types() -> ("python", …)

# futures
start(config: LaunchConfig, variables: LaunchVariables | None = None) -> Future[int]  # session id
terminate(session_id=None) -> Future[None]            # no-op without a session
disconnect(session_id=None, *, terminate_debuggee=None) -> Future[None]
restart(session_id=None) -> Future[int]               # new session id
shutdown() -> Future[None]                            # window closing
continue_(thread_id=None, *, session_id=None) -> Future[None]
next / step_in / step_out(thread_id=None, *, granularity=None, session_id=None) -> Future[None]
pause(thread_id=None, *, session_id=None) -> Future[None]
threads(*, session_id=None) -> Future[list[Thread]]
stack_trace(thread_id=None, start=0, levels=20, *, session_id=None) -> Future[StackPage]
scopes(frame_id, *, session_id=None) -> Future[list[Scope]]
variables(variables_reference, *, start=None, count=None, filter=None, session_id=None)
    -> Future[list[Variable]]
evaluate(expression, frame_id=None, context="repl", *, session_id=None) -> Future[EvaluateResult]
set_variable(variables_reference, name, value, *, session_id=None) -> Future[Variable]
exception_info(thread_id=None, *, session_id=None) -> Future[ExceptionInfo]
completions(text, column, frame_id=None, *, session_id=None) -> Future[list[Completion]]
source(source_reference, path=None, *, session_id=None) -> Future[str]
```

`thread_id=None` means the thread that stopped last (else the first thread). `levels=0` asks
for all frames. Page big containers with `filter="indexed", start, count`
(`Variable.indexed_variables`).

Errors: `DapError` (failed response; `.message` is the formatted text, `.short` the raw
`message`, `.show_user`), `TimeoutError`, `AdapterNotRunning` (a `ConnectionError`: the
session ended), `NoSession` (`LookupError`), `SessionActive`, `LaunchError` (bad
configuration, `MissingInput` for an `${input:…}` without a value, interpreter not found),
`OSError` (adapter cannot be started / connected).

### Models (all frozen; lines and columns 0-based)

| Class | Fields |
|---|---|
| `Breakpoint` (core) | `id, path, line, condition="", hit_condition="", log_message="", enabled=True, verified=False, actual_line=None, message="", adapter_id=None`; `kind` (`line`/`conditional`/`hit_count`/`logpoint`), `display_line` |
| `FunctionBreakpoint` (core) | `name, condition="", hit_condition="", enabled=True` |
| `BreakpointStatus` (core) | `id` (ours), `verified, line=None, message="", adapter_id=None` |
| `Thread` | `id, name` |
| `Source` | `name, path, source_reference, presentation_hint, origin` |
| `StackFrame` | `id, name, source, line` (-1 = none), `column, end_line, end_column, presentation_hint, module_id`; `path` |
| `StackPage` | `frames, start, total` (None = unknown) |
| `Scope` | `name, variables_reference, expensive, presentation_hint` (`locals`, …), `named_variables, indexed_variables` |
| `Variable` | `name, value, type, variables_reference` (> 0: children), `named_variables, indexed_variables, evaluate_name, kind, attributes, visibility, lazy`; `expandable` |
| `EvaluateResult` | `result, type, variables_reference, named_variables, indexed_variables` |
| `ExceptionFilter` | `filter, label, description, default, supports_condition, condition_description` |
| `ExceptionInfo` | `exception_id, description, break_mode, type_name, message, stack_trace, evaluate_name` |
| `Completion` | `label, text, type, start` (0-based, UTF-16 units), `length` |
| `SessionInfo` | `id, name, request, state, capabilities, exception_filters, stopped_thread_id, exit_code, debuggee_pid, adapter_pid, timings`; `alive` |

Columns count characters (adapters use code points), **not** UTF-8 bytes — convert before
using them as Scintilla positions.

## Events (`events.py`, every one has `session_id`)

| Event | When | Fields |
|---|---|---|
| `SessionStateEvent` | every state change | `state, name, message, error, exit_code` |
| `CapabilitiesEvent` | after `initialize` (and adapter `capabilities` events) | `capabilities, exception_filters` |
| `BreakpointStatusEvent` | `setBreakpoints` answers, `breakpoint` events | `statuses` → `store.apply_status(...)` |
| `StoppedEvent` | `stopped` | `reason, thread_id, all_threads_stopped, hit_breakpoint_ids` (ours), `description, text, preserve_focus` |
| `ContinuedEvent` | adapter `continued` | `thread_id, all_threads` |
| `ThreadEvent` | `thread` | `reason` (`started`/`exited`), `thread_id` |
| `OutputEvent` | `output` (telemetry dropped) | `category` (`stdout`/`stderr`/`console`/`important`), `output, path, line, group, variables_reference` |
| `ExitedEvent` | debuggee exit | `exit_code` |
| `ProcessEvent` | `process` | `name, pid, start_method` |
| `InvalidatedEvent` | `invalidated` | `areas, thread_id, frame_id` |
| `AdapterEvent` | anything else (`module`, `loadedSource`, `debugpySockets` …) | `event, body` |

Typical UI reaction to `StoppedEvent`: `stack_trace()` → select the top frame with a path →
`scopes(frame.id)` → `variables(...)` on expand; evaluate watches with
`context="watch"`; on `SessionStateEvent("terminated")` call `store.clear_status()`.

Output arrives in small chunks (debugpy forwards stderr nearly character by character);
append, do not treat an event as a line. Logpoint messages come as `stdout` with `\r\n` on
Windows.

## launch.json

`.untitled/launch.json` (JSONC). Parse with `parse_launch(text, source=…, known_types=
DebugManager.known_types())` or `load_launch_file(project.launch_path, root=…)` (missing file
→ the defaults, `exists=False`). Invalid configurations are skipped and reported in
`LaunchFile.errors` (`LaunchError` with `line`, `col`, `config`); a syntax error yields no
configurations.

```jsonc
{
  "configurations": [
    {"name": "Run app", "type": "python", "request": "launch",
     "program": "${workspaceFolder}/app.py", "args": ["--debug"], "cwd": "${workspaceFolder}",
     "env": {"APP_ENV": "dev", "PYTHONWARNINGS": null}, "justMyCode": false},
    {"name": "Module", "module": "${input:module}"},
    {"name": "pytest: this file", "pytest": true, "args": ["${file}", "-x"]},
    {"name": "Django", "program": "${workspaceFolder}/manage.py",
     "args": ["runserver", "--noreload"], "django": true},
    {"name": "Attach", "request": "attach", "connect": {"host": "localhost", "port": 5678},
     "pathMappings": [{"localRoot": "${workspaceFolder}", "remoteRoot": "/app"}]}
  ],
  "inputs": [{"id": "module", "description": "Module to run", "default": "app"}]
}
```

Keys: `name` (required, unique), `type` (default `python`), `request` (`launch` default /
`attach`), `program` | `module` (launch; `pytest: true` defaults the module to `pytest`),
`args` (list of strings), `cwd` (default: project folder, else the file's folder; relative →
project), `env` (`null` unsets), `python` (interpreter: executable, command or venv folder),
`justMyCode`, `stopOnEntry` (default: the settings), `django`, `pytest`, `connect`
`{host, port}` (or top-level `host`/`port`). Every other key goes to the adapter unchanged.

Variables: `${workspaceFolder}`, `${workspaceFolderBasename}`, `${file}`,
`${fileBasename}`, `${fileBasenameNoExtension}`, `${fileDirname}`, `${fileExtname}`,
`${relativeFile}`, `${pathSeparator}`, `${env:NAME}`, `${input:ID}`. Before `start()`, the
UI checks `config.needs_file` (an active file is required) and asks for
`config.inputs` (`LaunchInput(id, description, default)`), then passes
`LaunchVariables(workspace_folder, file, env=os.environ, inputs={id: value})`.

Built-in defaults (`default_configs(root)`): Python: Current File, Python: Module (input
`module`), pytest: Current File, pytest: All Tests, Django: runserver (only when
`manage.py` is in the root), Attach (localhost:5678). `starter_text(root)` is the same as a
commented file for a "create launch.json" command.

## Adapters

`DebugAdapter` protocol: `type`, `adapter_id`, `label`, `prepare(config, settings, project)
-> PreparedLaunch(command, request, arguments, interpreter, notes)`. Register more with
`register_adapter()` — only a new class; session, manager and UI are adapter-agnostic (the
C / C++ adapters below needed no session or UI change besides the breakpoint margin for the
`cpp` syntax and `->` in hover expressions).

**Python / debugpy decision.** The adapter always runs from the *editor's* environment:
`sys.executable -m debugpy.adapter` over stdio — the debugpy version we ship and test,
whatever the project has installed. The debuggee runs with the *project's* interpreter via
the `python` launch argument; debugpy's launcher runs `<project python> <editor
site-packages>/debugpy --connect …`, i.e. pydevd is loaded from the editor's copy, so the
project needs **no debugpy** (tested with a bare venv). Requirement: a Python version
debugpy 1.8 supports (3.8+). Arguments sent: `console: internalConsole`, `redirectOutput`,
`justMyCode`, `stopOnEntry`, `showReturnValue`, `subProcess: false` (child processes would
need us to accept `startDebugging` / a client listener — not supported yet), `django`,
`env` (+ `VIRTUAL_ENV`/`PATH` of the project venv, the editor's venv removed), extras.

Interpreter lookup (`python.resolve_interpreter`): launch `"python"` → `project.json`
`"python"` (string or `{"interpreter": …}`) → `<root>/.venv`, `<root>/venv` → `python` on
PATH (the Windows Store alias in `WindowsApps` is skipped; `lsp.servers.path_python`) → the
Python bundled with an installed build (`core.bundled`, source `"bundled"`, no venv) → the
editor's interpreter (source builds only). An explicitly configured interpreter that does
not exist is an error, not a fallback.

**Attach** with `connect` uses `AdapterSocket`: the client connects over TCP (retrying for
5 s) to the adapter that `python -m debugpy --listen 5678 app.py` / `debugpy.listen()`
started in the debuggee's tree. debugpy's own stdio adapter cannot connect *out* to such a
listener (its "connect" mode expects the client to be connected to the listener's adapter).
Attach by `processId` (an extra key) uses the local stdio adapter. A `connect` attach also
sends **`clientOS`** (`"windows"` / `"unix"`; a configuration's own value wins): pydevd
otherwise assumes the client runs the debuggee's OS and never matches a Windows client's
breakpoint paths inside a Linux container ("Breakpoint in file that does not exist").
`pathMappings[*].localRoot` are normalised to the editor's spelling
(`adapters.normalize_path_mappings`). Unmapped frames (e.g. site-packages in a container)
come back with the debuggee's path in client separators and `sourceReference > 0`.
Debugging in docker compose containers: [docker](docker.md#debugging-in-a-container).

## C / C++ (`native.py`)

| `type` | Adapter process | Found via |
|---|---|---|
| `lldb-dap` | `lldb-dap` (stdio; `lldb-vscode` for LLVM ≤ 17) | `"debuggerPath"` → `debug.lldb_dap_path` → `PATH` → LLVM folders |
| `gdb` | `gdb --interpreter=dap --quiet` (GDB ≥ 14 with Python) | `"debuggerPath"` → `debug.gdb_path` → `PATH` |

A configured path is never a fallback: missing → `LaunchError`. Arguments sent: `name`,
`type`, `request`; launch: `program` (Windows: `.exe` appended when only that exists; must
exist → else "program not found … build it first"), `args`, `cwd`, `env` (only set values),
`stopOnEntry` (config, else `debug.stop_on_entry`); attach: `pid` (from `pid` /
`processId`, an int or a numeric string such as `${input:pid}`), `program`; then every
extra key unchanged (`initCommands`, `sourceMap`, `waitFor`, gdb's `target`,
`stopAtBeginningOfMainSubprogram` …) except ours (`debuggerPath`, `processId`). lldb-dap
attach needs `pid` or `waitFor`, gdb attach `pid` or `target`. `"env": {"X": null}` removes
`X` from the *adapter's* environment (`AdapterCommand.env`): both adapters start the
debuggee with their own environment plus `env`. `core/launch.py` skips the Python attach
check (`connect` / `processId`) for `NATIVE_TYPES`.

**Python DLL (Windows).** LLVM's Windows `liblldb.dll` imports `python310.dll` (LLVM 21.1.4;
the version changes with LLVM releases) — without it `lldb-dap.exe` exits with
0xC0000135 before speaking DAP (bash: "error while loading shared libraries"). `prepare`
reads `liblldb.dll`'s PE import table (`core/toolchain.pe_imports`, headers + import
directory only, cached per folder), then looks for the DLL: `debug.lldb_python_dir` (only
there when set) → `PATH` (nothing to do) → `%LOCALAPPDATA%/Programs/Python/Python3XY`,
`%ProgramFiles%/Python3XY` (not `C:/Python3XY`: any user can create a folder at the root of `C:`), uv-managed `%APPDATA%/uv/python/cpython-3.XY.*`,
pyenv-win, Scoop. Found → prepended to the adapter's `PATH`, and `PYTHONHOME` is set when the
folder is a regular install (`Lib/os.py`; an embeddable one with `python3XY._pth` finds its
zip itself). Not found → a `LaunchError` naming the DLL and the setting. Verified with an
embeddable 3.10; a python.org 3.10 install is the documented route for users.

**Debug info on Windows** (verified with lldb-dap 21.1.4, all stop at line breakpoints,
show locals / struct children / `std::string`, evaluate, step, exit code):

| Build | Debug info | Notes |
|---|---|---|
| `clang++ -g -O0` (MSVC target, link.exe) | CodeView → PDB | CMake + Ninja + clang default (`-g -Xclang -gcodeview`); CRT frames named |
| `clang-cl /Z7 /Od` | PDB | same |
| `cl /Zi /Od /EHsc` (MSVC) | PDB | same; lldb's native PDB reader handles MSVC PDBs |
| `clang++ -g -gdwarf -O0 -fuse-ld=lld` | DWARF in the PE | works, has column info; CRT frames without names (no DWARF for them) |

Limits seen with the MSVC STL (lldb 21 has no formatters for it beyond `std::string`):
`std::vector` shows `size=0` and no children, member calls (`v.size()`) fail ("couldn't look
up symbols"), `pts[1]` is an "ambiguous operator[]"; raw members work
(`v._Mypair._Myval2._Myfirst[1]`, `` `parray 3 … ``). Evaluating some expressions prints
NativePDB "does not have a complete definition" warnings as `important` output. Program
output arrives as `console` output events (no `runInTerminal`). lldb's `repl` evaluation
treats a leading backtick as an lldb command (`` `bt ``). lldb-dap 21 **ignores `noDebug`**
(Run Without Debugging still stopped at breakpoints), so `DebugSession` sends no
breakpoints, function breakpoints or exception filters at all when the launch arguments
have `noDebug` (for every adapter: debugpy needs none either).

Measured: `start()` → stopped at the first breakpoint ≈ 0.6 s; a step ≈ 1-5 ms; the five
`test_dap_lldb.py` tests incl. building two programs ≈ 8 s.

**gdb** is declared and unit-tested only (no gdb on the development machine). GDB's DAP:
launch `program`, `args`, `cwd`, `env`, `stopAtBeginningOfMainSubprogram`, `stopOnEntry`;
attach `pid`, `program`, `target` (passed to `target remote`: gdbserver, OpenOCD for ESP32).

## PHP and Node.js (`web.py`, `bridges/`)

Neither runtime speaks DAP, and the usual adapters (vscode-php-debug, vscode-js-debug) are
Node programs that are not published as packages one could depend on; js-debug also needs
`startDebugging` (one child session per target), which the client does not have. So the
editor ships **its own adapters**: small DAP servers in `services/dap/bridges/`, started as
`sys.executable -m untitled3000.services.dap.bridges.<name>` over stdio (an installed build
answers that itself: `__main__.FROZEN_PYTHON_MODULES`). To the session they are adapters
like any other — nothing in `session.py` / `manager.py` knows them.

| Module | Role |
|---|---|
| `bridges/server.py` | `DapServer`: stdin thread → loop, `on_<command>(args)` handlers (the returned dict is the response body, `DapFailure` a failed response), optional `after_<command>()` once the response is out, `event()`, `output()`, `spawn()` |
| `bridges/dbgp.py` | sans-IO DBGp: packet parser, command lines, `<property>` → `Property`, file URIs, `PathMap` |
| `bridges/php.py` | `PhpBridge`: Xdebug 3 |
| `bridges/node.py` | `NodeBridge`: V8 inspector (CDP over WebSocket, `websockets`) |
| `web.py` | `PhpAdapter` (`type: php`), `NodeAdapter` (`type: node`): find the runtime (`runtimeExecutable` → `debug.php_path` / `debug.node_path` → `PATH`; a configured path is never a fallback), build the arguments |

**PHP.** Xdebug connects *to* the bridge: it listens on `hostname`:`port` (127.0.0.1; a free
port for a launched script, 9003 otherwise) and every connection is a DAP thread. With
`program` it starts `php -dxdebug.mode=debug -dxdebug.start_with_request=yes
-dxdebug.client_host=127.0.0.1 -dxdebug.client_port=N program` (and `XDEBUG_MODE=debug`,
which would otherwise win over `-d`), forwards stdout / stderr as `output` events and ends
with the process (`exited`, `terminated`; a script Xdebug never joined gets a hint).
Without `program` the session lives until it is stopped; stopping detaches running requests
(`detach`), a launched script is killed. Both are sent as DAP `launch` (`core/launch.py`
lets a `php` configuration have no `program`). DBGp has one answer per command and `run` /
`step_*` answer at the *next stop*, so each connection runs them in a task
(`PhpBridge._run`): `status="break"` → `stopped` (reason from the command, `exception` when
the `<xdebug:message>` names one; a line with a logpoint prints and runs on),
`stopping` / `stopped` → the thread ends. Xdebug reads no commands while the script runs,
hence: breakpoints are synchronised per connection only in the break state (`_sync`, the
tuple of a file's breakpoints is the change marker), `pause` fails with an explanation,
and `breakpoint_resolved` notifications become `breakpoint` events. `eval` has no frame
(Xdebug ignores `-d` for it): an expression that only names a value (`_VARIABLE`) is read
with `property_get -d <level>`, which also makes it pageable and side-effect free — a
`hover` evaluates nothing else. Children are paged with `property_get -p`
(`max_children` 100 per page, at most 20 pages).

**Node.** `launch` runs `node --inspect-brk=127.0.0.1:0 …`, reads the WebSocket URL from
stderr (the inspector's own lines are filtered out of the output) and connects; `attach`
asks `http://host:port/json/list`. `initialized` is sent after the `launch` / `attach`
response — the inspector must be connected before breakpoints can be set — and
`configurationDone` sends `Runtime.runIfWaitingForDebugger`; the `--inspect-brk` pause is
resumed silently unless `stopOnEntry`. Breakpoints are `Debugger.setBreakpointByUrl` with a
`urlRegex` (Windows paths match case-insensitively), a logpoint is a condition that calls
`console.log` and is false. One thread (id 1); scopes are the frame's `scopeChain`,
variables `Runtime.getProperties`, a `hover` evaluates with `throwOnSideEffect`. Node's
own modules (`node:…`) are blackboxed for stepping and shown through `source`
(`Debugger.getScriptSource`). When the main context is destroyed the bridge closes the
socket (Node waits for the debugger to leave), then reports the exit code. Not done:
source maps, workers / child processes (`Target.*`), hit counts, path mapping for attach.

## "build" before the session (`build.py`)

`LaunchConfig.build` (`"build"` in launch.json: a shell command line, or a non-empty list =
program + arguments; variables substituted) runs in `DebugManager._start` **before**
`adapter.prepare` (so "program not found" is checked after building): the session id is
allocated first and the output is emitted as `OutputEvent`s of that id (`console` for the
`> command` header and "Build finished in …", `stdout` / `stderr` for the lines; the UI's
console shows them because the bridge has no session id yet). Shell: `process.spawn_shell`
(`asyncio.create_subprocess_shell`: `cmd.exe /c <line verbatim>` on Windows, job object,
no console window). `cwd` = the resolved configuration's `cwd`, env = editor env + `env`.
Lines are decoded as UTF-8, else the OEM code page (MSVC messages). Non-zero exit →
`LaunchError("the build failed (exit code N)")`, cannot start → `LaunchError("cannot run
the build command: …")`. `terminate()` while no session exists sets the stop events of
running builds: the build's tree is killed and the start fails with "the build was stopped"
(a `LaunchError`, so the UI's start-failed path runs; cancelling the start future would
leave the bridge in "starting").
`shutdown()` (window closing) stops running builds the same way, and `_start` checks
`_closed` after the build and after `prepare`: a closed window never gets an adapter.

## Measurements (Windows 11, Python 3.12, debugpy 1.8.22)

From `test_breakpoint_inspect_step_continue_exit_code` (`-s` prints them):
handshake done ≈ 0.8 s, **stopped at the first breakpoint ≈ 0.95 s** after `start()`
(adapter ≈ 0.3 s, debuggee start + pydevd ≈ 0.5 s), step over → `stopped` ≈ 1–5 ms,
`continue` → `terminated` ≈ 1 s (pydevd shutdown ≈ 0.5 s, then 0.3 s grace).

## Testing

- `tests/core/test_breakpoints.py`, `test_watches.py`, `test_launch.py` — pure models.
- `tests/services/dap/test_dap_protocol.py` — codec (partial frames, several messages per
  chunk, bad JSON, correlation, error formatting, reverse requests).
- `tests/services/dap/test_dap_units.py` — model conversion, interpreter lookup, venv env,
  debugpy arguments, settings.
- `tests/services/dap/test_dap_session.py` — `DebugManager` against `fake_adapter.py`
  (scriptable via a JSON config: moved / unverified breakpoints, paging, slow requests,
  crash, launch errors, missing `initialized`, reverse request; it logs what it received).
  The fake is registered as adapter type `fake` in `conftest.py`.
- `tests/services/dap/test_dap_client.py` — `DebugAdapterClient` alone: a crash fails the
  pending requests (stderr tail), timeout / cancel send `cancel` only when supported, stop
  (wait, then kill; no exit report), an adapter exiting by itself, events and reverse
  requests, reader failure, stop while spawning; the TCP transport against a tiny in-test
  adapter (round trip, connection closed, connect retry / give-up, stop while connecting).
  The transport itself: `tests/services/test_rpc.py`.
- `tests/services/dap/test_dap_debugpy.py` — real debugpy, marker `dap_integration`
  (skipped without debugpy; deselect with `-m "not dap_integration"`): breakpoint → stack →
  Polish locals → evaluate → step → exit code; logpoint + condition + hit count in a bare
  project venv; exception breakpoint; justMyCode on/off; terminate a running program;
  attach to `debugpy --listen`. ≈ 12 s in total.
- `tests/services/dap/test_dap_lldb.py` — real lldb-dap on programs built with `clang++ -g
  -O0` into a temp folder (marker `dap_integration`; skipped without clang++ / lldb-dap, or
  on Windows without the Python DLL: the adapter's lookup, then `U3K_TEST_LLDB_PYTHON_DIR`,
  then known bundles): breakpoint → stack → locals → watch / struct / `std::string` → lldb
  command → step / step out → exit code; condition + logpoint; stop on entry + terminate
  kills the debuggee; attach by pid + detach keeps it running; missing program. On macOS
  the four that stop a program in the debugger (and the C++ GUI test) skip when
  `DevToolsSecurity -status` says Developer Mode is disabled — lldb-dap may not control a
  process then, and they would only time out (`tests/lldb_helpers.py`, asked once per run).
- `tests/services/dap/test_dap_bridges.py` — the bridges without PHP or Node: DBGp packets
  / command lines / properties / path mappings, inspector URLs and value formatting, the
  adapters' arguments and errors, `launch.json` rules and built-in configurations.
- `tests/services/dap/test_dap_web.py` — real PHP + Xdebug and real Node through the
  bridges (marker `dap_integration`; skipped without `php -m` listing xdebug / without
  `node`): breakpoint → stack → locals → evaluate (also in an outer frame) → step → exit
  code; condition + logpoint + exception; PHP listening for a request under mapped paths;
  a PHP without Xdebug says so; Node attach → pause → detach keeps it running. ≈ 12 s.
- `tests/ui/test_debug_web_ui.py` — the GUI path for both: a composer / npm project's built-in
  *Current File* configuration → breakpoint margin → stop marks, Call Stack, Variables,
  Watch, step, continue, exit code in the console.
- `tests/services/dap/test_dap_units.py` (native part) — lookup order, launch / attach
  arguments, `env: null`, errors, gdb command line and `target`, the Python DLL logic
  (monkeypatched); `test_dap_session.py` — the `build` step with the fake adapter (output,
  shell line, failure, missing program, stop while building).
- `tests/ui/test_debug_cpp_ui.py` — the GUI path: launch.json with `build` (clang++) →
  breakpoint in the `.cpp` margin → stop marks, Call Stack, Variables, Watch, step, continue,
  exit code in the console.

## UI side (`src/untitled3000/ui/debug/`)

| Module | Role |
|---|---|
| `ui/debug/__init__.py` | `PANES` (pane names → titles); light, imported at startup by the commands |
| `ui/debug/model.py` | pure helpers (no wx, `tests/ui/test_debug_model.py`): `ProjectDebug` (per-project state + JSON), labels, status text, `hover_expression`, console `History`, paging `chunks` |
| `ui/debug/icons.py` | pure RGBA rasteriser of the gutter icons (circle, ring, "=", diamond, arrows), supersampled, sized to the line height |
| `ui/debug/gutter.py` | the breakpoint margin + markers on an `EditorView` (`define` / `paint` / `markers_on`) |
| `ui/debug/bridge.py` | `DebugBridge`, one per window (`frame.debug`): state, manager, events, launching, inspection, hover |
| `ui/debug/panes.py` | Variables / Watch / Call Stack / Breakpoints panes + `DebugPanes` (registration) |
| `ui/debug/console.py` | Debug Console pane (STC output by category, input with history / completion) |
| `ui/debug/dialogs.py` | modal dialogs (breakpoint editor, text input, confirm, launch.json problems) — tests monkeypatch them |
| `ui/commands/debug_cmds.py` | `debug.*` commands + `view.toggle_debug_*` |

**Lifetime.** `MainFrame` creates the bridge (cheap: five empty pane panels, one AUI
update); the `DebugManager` is created on the first start (`bridge.manager`), configured
(`root`, project interpreter from `project.json`, settings) before every start and shut down
in `close()` (window closing; waits up to 6 s only when a session is live). Nothing of
`services/dap` is imported at startup; the session's breakpoint data is parsed only when
first needed (`_raw` → `ProjectDebug`).

**Per-project state.** `ProjectDebug` = `BreakpointStore` + `WatchList` + last configuration
+ panes the user closed while debugging + the exception filters seen last (shown before a
session exists). Kept in the session's `misc["debug"]` (`workspace.capture` →
`bridge.capture()`, `workspace.restore` → `bridge.restore_state()`); a warm workspace keeps
its in-memory state. `project_changed()` (open / close folder, resume a warm workspace)
re-sends the shown project's breakpoints (`set_all_breakpoints`) and repaints.

**A session belongs to the project it started in.** `_launch` binds `_spd` (that
project's `ProjectDebug`) and `_sroot`; while they are set, `project_changed()` only
repaints and marks `_resync` — the manager keeps the session's root (Restart finds the
same interpreter) and breakpoints. Breakpoint statuses, the exit's `clear_status`, the
exception filters seen and the unmapped-files check use `session_store`. Each pending send
remembers its store (`_unsent: path → store`) and the run-to-cursor breakpoint is
`(store, id)` — ids start at 1 in every project. `_ended` unbinds (unless `debug.restart`
is replacing the session: `_restarting`) and, after a switch, configures the manager for
the shown project. A Docker restart relaunches with `root=` its own project
(`_Session.root`), also for `restore` / the after-stop question.

**Views.** The frame calls `attach(view)` after the text is loaded / restored (replaying a
hot-exit undo history must not move breakpoints), `detach`, `reconfigured`, `saved(view,
old_path)` (Save As moves breakpoints: `rename_path`); renames and deletes in the file
tree (`ui/file_ops.py`) call `files_renamed(old, new)` / `files_deleted(path)` on every
window's bridge (`BreakpointStore.rename_under` / `remove_under`, a file or a folder, in every
project's store — also files without a tab). `attach` binds on the view:
`EVT_STC_MODIFIED` (only modifications that add / remove lines → `BreakpointStore.shift`;
a whole-text replacement — load, reload, restore — is ignored), `EVT_STC_MARGINCLICK` /
`EVT_STC_MARGIN_RIGHT_CLICK` on `MARGIN_DEBUG`, `EVT_STC_ZOOM` (icon size), dwell start /
end (hover). Moved breakpoints are re-sent after 0.3 s (`SEND_DELAY`); explicit changes at
once. Markers are only defined for a view when there is something to show (no cost for a
Markdown file).

**Margins** (`ui/editor/styling.py`): `MARGIN_DEBUG = 0` (left of the numbers, like VS
Code), numbers 1, diagnostics 2, fold 3, git 4. Every margin's mask is explicit — Scintilla's
default mask of margin 1 shows every marker. Marker registry: 0–4 breakpoints (enabled,
disabled, conditional, logpoint, unverified = hollow while a session has not verified it),
5 / 6 execution arrow / line, 7 / 8 selected frame arrow / line, 9 / 22 smaller arrows drawn
over a breakpoint icon. Gotcha: Scintilla 5 draws a **translucent** background marker
(`MarkerSetAlpha`) in the text only if some margin's mask contains it, so the line markers
are in `MARGIN_DEBUG`'s mask (a background marker draws nothing in a margin).

**Events → UI** (`_on_event`, GUI thread; events of an older session id are dropped):

- `SessionStateEvent`: `initializing` (a restart's new session resets the UI state) →
  `running` (marks cleared at once; stack / variables only after 0.25 s, so a step does not
  flicker) → `stopped` → `exited` → `terminated` (exit code + error text in the console,
  `store.clear_status()`, panes kept, `_after_end` runs a pending "start again").
- `StoppedEvent` → `stack_trace(thread, 0, 20)` → the top frame with a source becomes the
  execution mark and the selected frame (`select_frame`: opens the file at the line unless
  `preserve_focus`, scopes → Variables, watches evaluated with `context="watch"`) → threads;
  `exception` → `exception_info` printed. Console input typed before the stack arrived waits
  for the frame. A generation counter (`_gen`, bumped on every stop / resume / end) drops
  late answers.
- `BreakpointStatusEvent` → `store.apply_status` → repaint (hollow → filled) + pane.
- `CapabilitiesEvent` → exception filters for the Breakpoints pane (remembered per project).
- `OutputEvent` → console (chunks appended as they come).

**Panes** are AUI panes built on first show (`ensure_built`): Variables / Watch / Call Stack
dock right in **layer 1** (outside the minimap; `PaneSpec.layer`), Debug Console + Breakpoints
at the bottom in **row 1** (above Problems / Find Results; `PaneSpec.row`). All hidden by
default; `_open_panes()` shows them when a session starts (`debug.open_panes_on_start`),
except the ones in `hidden_panes` (closed with the pane's × or a toggle command while a
session ran). They stay after the session; the layout is saved like every pane's.

**Keys** (`data/default_keymap.jsonc`, block `// debugger`): stepping / stop / restart are
`when: debug_active`, so **F11 stays full screen** and F10 reaches the menu bar without a
session (consuming F10 in `EVT_CHAR_HOOK` also stops Windows' menu activation — checked with
synthetic key presses); F5 is `!sidebar_focus` (the file tree keeps F5 = refresh). Context
keys: `debug_active`, `debug_stopped`, `debug_running`.

**Status bar**: the contributed field `debug` (`frame.ext.status`, after the MicroPython
board; [extension points](extensions.md)), `collapse_when_empty` — width 0 until the first
session; click → Call Stack.

**Hover** (`debug.hover`): while stopped, the bridge sets a dwell time on views that have
none (no language server) and evaluates the selection (only names, attributes and simple
indexes: `model.hoverable_selection`; never a call) / dotted name under the mouse
(`model.hover_expression`) with `context="hover"`. With LSP: `LspFeatures._show_hover`
prefixes `bridge.hover_prefix(view)` and the bridge appends `features.hover_text_for(view)`
when its answer comes second — the debugger value is on top, the server's text below.

**Launching** (`start()`): `load_launch_file` + `Project.open` in the executor → name / last
used / single config / quick panel (last used on top, "Show the problems", "Open / Create
launch.json") → `needs_file` check → `${input:…}` prompts → save modified files
(`debug.save_before_start`) → `noDebug` for Run Without Debugging → `configure` + `start`.
F5 while stopped = continue; while running = a hint; another configuration while a session
runs asks to stop it first.

**Before the session starts** (`_start_session`): an `attach` with `pathMappings` is
resolved and every file with an enabled breakpoint outside all `localRoot`s gets a console
line *"this breakpoint can't bind: the file is not mounted into the container"* + a status
message (`core.docker_debug.unmapped_files`; Windows / WSL UNC / POSIX aware). A
configuration with a `"docker"` block first goes to `frame.ext.get("docker_debug")`
(`prepare(config, variables, ready=…, failed=…)`) which starts the container; `stop()`
during that cancels it, `restart()` of such a session and the end of it (`_ended` →
`session_ended(name)`) are the controller's too — [docker](docker.md#debugging-in-a-container).

**Frames without a local file** (`_reveal_frame`): `source.source_reference > 0` → an
optional `frame.ext.get("docker_sitepackages").local_source(root, container_path)` (a local
copy), else `DebugManager.source()` into a reused read-only tab.

**Paths from the adapter are not trusted** (it may run in a container the user does not
control): `_reveal` opens a frame's file only when `core.paths.openable_from_remote` allows
it — a UNC or device path (`\\host\share\…`, `\\.\pipe\…`; WSL paths are fine) only inside
the project, the configuration's `cwd` or a `pathMappings` `localRoot`. Otherwise the
console gets a line and nothing is opened (no SMB connection with the user's credentials).

**Tests**: `tests/ui/test_debug_ui.py` — no session (margin clicks, F9, edits move
breakpoints, dialogs, persistence across a restart, keys, launch.json problems, picker);
the fake adapter (panes auto-show / hidden, variable paging, Set Value, re-send after an
edit, run to cursor, restart); real debugpy (marker `dap_integration`: stop → markers →
call stack → Polish locals → watch → console → hover → step → continue → exit code;
conditional breakpoint + logpoint; uncaught exception, exception filters, pause, stop ends
the debuggee process). ≈ 20 s.

## Plugins (API 1.3.0)

Plugins start and follow sessions through `ctx.debug` (guide: [plugins](plugins.md#debug-sessions-api-130)):

- `DebugBridge.start_config(config, *, ready, failed)` starts a `LaunchConfig` like a
  picked one — `debug.save_before_start`, the Debug UI, a `"docker"` block — without the
  picker or `${input:…}` prompts (`LaunchVariables(workspace_folder, file=the active tab's
  file)`); `ready(session id)` when the manager's `start()` future resolves, `failed(exc)`
  when a session already runs (one per window), saving failed or the start failed. Such a
  configuration does not become the project's "last used" one. `bridge.sconfig` is the
  running session's configuration.
- `DebugBridge.listeners`: `fn(bridge, event)` after the bridge handled each manager event
  (also events of an earlier session id, which the bridge itself drops), `fn(bridge, None)`
  when the window closes. `ui/plugins/debug.py` follows every session from there and maps
  the states (`core/plugin_debug.plugin_state`: `initializing` / `running` → running,
  `stopped`, `terminated` → ended; `exited` keeps the state until `terminated`), asks
  `stack_trace(thread, 0, 20)` once per stop and sends the plugins' requests
  (`stack_trace(levels=0)`, `evaluate`, `scopes`, `variables`, `terminate`) to the manager
  with the session id. A restart (emulated: a new session id) is a new session for
  plugins.
- A plugin's helper code reaches the debuggee through `python_path` → `env.PYTHONPATH`
  (`core/plugin_debug.session_config`; the configuration's value, else the editor's
  environment's, after the plugin's folders) — local launches only.

## Gaps / later

- Subprocess debugging (`subProcess`, `startDebugging`), `runInTerminal` /
  integrated-terminal console (not wired to the [terminal](terminal.md) yet), `restart` request (emulated), data breakpoints,
  `setExpression`, goto / step-in targets, modules / loaded sources views (events arrive as
  `AdapterEvent`), progress events.
- A frozen (packaged) editor has no `python -m debugpy.adapter`: packaging must ship an
  interpreter for the adapter (`PythonAdapter(adapter_python=…)` is the hook).
- C / C++: disassembly / instruction stepping, memory and register views, data breakpoints
  (lldb-dap supports them), a process picker for attach (`${input:pid}` asks for a number),
  `runInTerminal` (programs that read stdin), problem matchers for build output, gdb tested
  against a real GDB (≥ 14, e.g. in WSL or ESP-IDF's `xtensa-esp32-elf-gdb`).
- PHP / Node.js: see the end of [PHP and Node.js](#php-and-nodejs-webpy-bridges); the real
  bridges are tested on Linux with Xdebug 3.2 and Node 22 only.
- UI: switching projects while a session runs keeps the session but hands it the shown
  project's breakpoints; one session per window; no function-breakpoint editor (the store
  supports them); console results are text (no expandable tree); frames without a local
  file (`source_reference`) open read-only from the `source` request (no execution arrow
  there); breakpoints do not follow a reload from
  disk (only edits); hover evaluates names / selections, not arbitrary expressions under the
  mouse.

## Console output and stack refresh (performance)

`ConsolePane._write` only queues `(text, style)` runs; `flush()` (a `Dispatcher.call_later` of
`FLUSH_DELAY` = 60 ms, also run by `text()` and when the pane is built) joins neighbouring runs of
one style (`model.coalesce_runs`), appends them in one edit and trims with headroom
(`lines_to_drop(..., headroom)`: nothing until 10 % / 100 lines over `console_max_lines`, then back
to the limit). `DebugPanes.stack_changed` is folded with `post_latest`, so the frame, thread and
selection updates of one stop rebuild the Call Stack once. `DebugBridge.close` waits `CLOSE_WAIT`
(2 s) for the debuggee. Still synchronous: `save_before_start` saves dirty tabs on the GUI thread.
