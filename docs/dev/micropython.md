# MicroPython service

Talks to MicroPython boards over USB serial: REPL, run the current file, filesystem, sync,
soft / hard reset, tracebacks mapped to project files, board stubs. wx-free
(`services/micropython/`, pure helpers in `core/mpy_*.py`); the UI (REPL pane, file
browser, commands) sits on top of `DeviceSession` — see *UI side* below.

## Layers

| Module | Role |
|---|---|
| `core/mpy_paths.py` | board paths (`normpath`, `join`, `relative_to`) and `DevicePathMapper` (board path ↔ local file, `<stdin>` → the file being run) |
| `core/mpy_traceback.py` | `parse_tracebacks` / `parse_traceback` / `parse_frame_line` / `map_traceback` — pure |
| `core/mpy_sync.py` | `scan_local` (ignore rules), `make_plan` (pure compare), `SyncPlan` / `SyncItem` |
| `services/micropython/rawrepl.py` | `Link` protocol, `RawRepl`: the raw REPL protocol (blocking, chunked reads, cancel flag, idle timeouts) |
| `services/micropython/ops.py` | board operations as small MicroPython scripts (probe, ls, walk, stat, hash, read, write, mkdir, rm, rename, hard reset) |
| `core/mpy_probe.py` | the device probe: `probe_code()` (script for the board) and `parse_probe()` → `BoardFacts`; `decode_mpy`, `parse_modules` — pure |
| `services/micropython/probe.py` | `probe(session)` and the per-board cache (`<data>/micropython/boards/`) |
| `services/micropython/ports.py` | port discovery (`list_ports`, VID/PID → board guess, `resolve_port("auto")`), `open_link` (serial, `socket://`, `fake:`), fake registry |
| `services/micropython/session.py` | `DeviceSession`: device thread, REPL pump, operation queue, async API |
| `services/micropython/events.py` | events to the sink |
| `services/micropython/models.py` | `PortInfo`, `DeviceInfo`, `RemoteEntry`, `ExecResult`, `RunResult`, `SyncResult` |
| `services/micropython/errors.py` | `MpyError` and subclasses |
| `services/micropython/config.py` | `MicroPythonSettings` / `settings_from(get, project)` |
| `services/micropython/stubs.py` | `stub_advice(info)`: stub package + basedpyright wiring (text only, installs nothing) |
| `tests/fake_micropython.py` | test double, not shipped: `FakeBoard`, `FakeSerial`, `FakeDeviceServer`, CLI (`tools/fake_mpy_board.py`); `ports.register_fake` takes any `FakeBoardLike` |

## Decision: in-process device thread, own protocol client (not mpremote subprocesses)

Measured with `spikes/mpy_transport_bench.py` against the fake board over TCP (same
"firmware" for all three; medians):

| | ls | exec `print(1)` | upload 64 KiB | download 64 KiB |
|---|---|---|---|---|
| `mpremote` CLI, one subprocess per command | 557 ms | 558 ms | 3539 ms | 4108 ms |
| mpremote `SerialTransport` in-process | 11 ms | 11 ms | 3032 ms | 3651 ms |
| `DeviceSession` (ours) | 8 ms | 15 ms | 260 ms | 46 ms |

Why not subprocesses: ~0.55 s per command (interpreter start, imports, port open, raw REPL
entry); the CLI soft-resets the board on its first raw-REPL entry unless `resume` is given;
the port is exclusive, so a long-running `mpremote repl` process would have to be killed for
every file operation; and on Windows `mpremote repl` reads keys with `msvcrt` from the
*console* — it cannot be driven through pipes from a GUI process at all.

Why not mpremote's transport in-process: it reads one byte per call and sleeps 10 ms when
nothing is waiting, `print()`s on errors, has no cancellation (only timeouts), uploads one
256-byte `exec` per round trip with a prompt check each, and its API is explicitly
unstable ("is going to change significantly"). Our `RawRepl` speaks the same protocol
(including raw-paste flow control and the classic fallback), reads everything available at
once, checks a cancel flag in every wait and streams downloads in one `exec`.

mpremote stays useful as the **reference**: `tests/.../test_mpy_fake.py` runs mpremote's own
`SerialTransport` against the fake board, so the fake speaks the real protocol, and our
client is tested against the same fake. mpremote is also handy on the command line
(`mpremote connect COM5 ...`) while the editor is disconnected.

## Threading

- One **device thread** per connected session owns the link (pyserial must have a single
  reader). Idle, it pumps the friendly REPL: queued input (`repl_write`, any thread, never
  blocks) is written, board output becomes `OutputEvent("repl")`, latency ≤ 10 ms (`POLL`).
- **Operations** are queued (`queue.Queue`) and run one at a time on that thread —
  serialisation by construction. Per operation: `BusyEvent(True)`, Ctrl+C + enter the raw
  REPL (skipped when the previous queued op left it in raw mode), work, back to the friendly
  REPL when the queue is empty (a fresh `>>> ` is emitted if the REPL showed output since
  the last op), `BusyEvent(False)`, then the result. Events are queued to the loop before the
  result, so when `await session.x()` returns, every event of that op has been delivered.
- The public coroutines run on the AsyncRuntime loop (`run_async(runtime, dispatcher,
  session.listdir("/"), on_done=…)`). The **sink is called on the loop thread** (wrap with
  `dispatcher.post`). Opening a port / listing ports happen in `asyncio.to_thread`.
- **Cancellation**: cancelling the awaiting task sets the op's cancel flag; the thread
  notices within 10 ms, sends Ctrl+C if code is running (never in the middle of a code
  transfer: the board would wait for the rest), re-enters the raw REPL and returns to the
  friendly REPL. The task raises `CancelledError` at once; the clean-up finishes in the
  background and the next queued op runs after it. `cancel_operation()` does the same
  without cancelling the task (sync then returns a partial `SyncResult`).
- **Disconnects**: any `OSError` from the link (pyserial's `SerialException` is one) →
  `DeviceDisconnected` for the running and queued ops, the link is closed, the thread ends,
  `ConnectionStateEvent("disconnected", unexpected=True, message=…)`. `connect()` again to
  reconnect (new thread).

## Protocol notes (pyexec.c)

- Ctrl+C (`\x03`) is handled by the board's USB/UART interrupt handler while code runs
  (KeyboardInterrupt); at a prompt it is just a character (clears the line).
- Enter raw: `\x03`, then `\r\x01` → `raw REPL; CTRL-B to exit\r\n>` (retried once with
  `\x03\x03`; then `DeviceTimeout` "the board does not answer Ctrl+C"). Text printed before
  the banner (output of the interrupted program) is forwarded to the REPL without our
  prompt noise.
- Waits (`read_until`, `read_exact`) have an idle timeout that restarts with every byte
  *and* an absolute limit, `rawrepl.wait_limit(timeout)` = max(3 × timeout, timeout + 2 s):
  a board whose program keeps printing (and survives Ctrl+C) fails with `DeviceTimeout`
  instead of hanging connect and every operation. While looking for a marker only the last
  `MAX_SEARCH_BUFFER` (1 MiB) bytes are kept. The recovery after a cancelled / timed-out
  operation (`DeviceSession._recover`) goes through the same bounded `enter`; a link that
  drops there fails the operation with `DeviceDisconnected` (tests: `_Chatty`,
  `_BreaksWhileRecovering`).
- Raw-paste: `\x05A\x01` → `R\x01` + window (u16 LE); host sends ≤ window bytes, `\x01` from
  the board adds a window; `\x04` ends, the board acks `\x04`. Ctrl+C during the transfer
  makes the board end it (`\x04`) and report KeyboardInterrupt. `R\x00` / no answer →
  classic: source in 256-byte chunks, `\x04`, `OK`.
- Output: `stdout \x04 stderr \x04` then `>`; stdout is "cooked" (`\n` → `\r\n`).
- `\x04` at an empty raw prompt = soft reset (`OK\r\nMPY: soft reboot\r\n`, comes back in the
  raw REPL, `main.py` not run); in the friendly REPL Ctrl+D soft-resets and runs
  `boot.py`/`main.py`. `\r\x02` → friendly REPL, which prints the banner and `>>> `.
- Scripts in `ops.py`: no f-strings / walrus, `_u3k_` names (the raw REPL shares globals with
  the user's REPL), `os` falls back to `uos`, `hashlib` objects only have `update`/`digest`,
  `ilistdir` tuples may lack the size (stat fallback). Downloads print `repr(chunk)` per line
  in one exec (≤ 4× expansion for binary, ~1× for text); uploads are one exec of
  `_u3k_w(b'…')` per 512 bytes (raw-paste makes that cheap). An upload writes
  `<path>.u3k-part` (`ops.PART_SUFFIX`) and renames it over the target when complete (FAT's
  rename does not replace a file: remove + rename there); a cancelled / failed upload
  removes the part file and leaves the target as it was.
- Errors: board output `OSError: [Errno 2] ENOENT` or `OSError: 2` → `RemoteOSError` with
  `errno_name` / `errno` (MicroPython numbers are Linux numbers); other exceptions →
  `RemoteError(exc_type, message, traceback)`.

## API (what the UI codes against)

```python
from untitled3000.services.micropython import (
    DeviceSession, settings_from, list_ports_async, resolve_port, register_fake, stub_advice,
    ConnectionStateEvent, OutputEvent, BusyEvent, TransferProgressEvent,
)

s = DeviceSession(port="auto", sink=fn, baudrate=115200, link_factory=None,
                  interrupt_on_connect=True, reconnect_timeout=10.0)
s.state            # "disconnected" | "connecting" | "connected" | "resetting"
s.connected, s.busy, s.info (DeviceInfo | None), s.resolved_port

await s.connect() -> DeviceInfo | None          # PortError, DeviceTimeout
await s.disconnect()
s.repl_write(str | bytes)                        # thread-safe, non-blocking
s.interrupt()                                    # Ctrl+C: stop run() / the REPL program
s.cancel_operation()                             # stop the running op (sync: partial result)

await s.run(source, *, local_path=None, mapper=None, timeout=None, soft_reset=False) -> RunResult
await s.exec(code, *, timeout=10.0) -> ExecResult
await s.eval(expr) -> Any
await s.probe() -> DeviceInfo

await s.listdir(path="/") -> list[RemoteEntry]   # dirs first, then by name
await s.walk(path="/") -> list[RemoteEntry]      # recursive, sorted by path
await s.stat(path) -> RemoteEntry | None
await s.read_file(path) -> bytes                 # TransferProgressEvent("download")
await s.write_file(path, data, *, make_dirs=True)  # TransferProgressEvent("upload")
await s.download(path, local) -> Path            # atomic local write
await s.upload(local, path)
await s.mkdir(path, *, parents=False)
await s.remove(path, *, recursive=False)         # refuses "/"
await s.rename(src, dst)
await s.hash_files(paths) -> dict[str, bytes | None] | None   # None: no hashlib

await s.plan_sync(local_root, *, device_root="/", excludes=(), delete_remote=False,
                  force=False, use_ignore_files=True) -> SyncPlan      # dry run
await s.apply_sync(plan) -> SyncResult           # TransferProgressEvent("sync")

await s.soft_reset(*, run_main=True)             # Ctrl+D semantics; False: clean raw reset
await s.hard_reset() -> DeviceInfo | None        # machine.reset(), waits, reopens the port
```

Events (`events.py`, frozen dataclasses, all carry `port`):

- `ConnectionStateEvent(state, info, message, unexpected)`
- `OutputEvent(text, stream)` — `stream` is `"repl"` (interactive REPL, `main.py` output),
  `"stdout"` / `"stderr"` (a `run`). Text is decoded incrementally (no broken UTF-8 across
  reads) and is **terminal output**: `\r\n`, backspace + `ESC [ K` when the user deletes,
  other VT100 sequences the board's line editor uses (cursor movement, history recall). The
  REPL pane needs a small terminal emulation (`\r`, `\b`, `ESC[K`, `ESC[nD`/`C`).
- `BusyEvent(busy, operation)` — the REPL is paused while busy.
- `TransferProgressEvent(operation, path, done, total, file_index, file_count,
  overall_done, overall_total)` — throttled to ~20/s per file.

Models: `DeviceInfo(implementation, version, machine, platform, sys_version, sysname,
nodename, release, uname_version, has_hashlib, mpy)` + `.version_str`, `.port_name`,
`.summary` (status bar); `RemoteEntry(path, is_dir, size, mtime)` + `.name`;
`RunResult(stdout, stderr, interrupted, timed_out, duration, traceback, local_path)` +
`.ok`; `SyncPlan(local_root, device_root, items, mkdirs, compare, excluded_remote)` with
`.uploads/.deletes/.unchanged/.kept/.conflicts/.upload_bytes/.is_noop/.summary()`;
`SyncItem(rel, action, reason, local_path, device_path, size)` (`action`: `upload`,
`unchanged`, `delete`, `keep`, `conflict`); `SyncResult(uploaded, deleted, created_dirs,
failed, cancelled, bytes_sent, duration, skipped)`; `PortInfo(device, description, vid, pid,
serial_number, manufacturer, product, hwid, board, score)` + `.likely_micropython`,
`.label`.

Errors (`MpyError`): `NotConnected`, `PortError(port, reason)`, `DeviceDisconnected`,
`DeviceTimeout`, `ProtocolError`, `OperationCancelled`, `RemoteError(traceback, exc_type,
message)`, `RemoteOSError(errno, errno_name, .not_found, .exists)`.

Tracebacks: `RunResult.traceback` is already mapped. For REPL output use
`parse_tracebacks(text)` + `map_traceback(tb, settings.mapper(project_root))`, or
`parse_frame_line(line)` to make single `File "…", line N` lines clickable. `MpyTraceback`
has `.frames` (outermost first), `.innermost`, `.location` (innermost frame with a local
file), `.summary`, `first_line`/`last_line` (line indexes in the parsed text).

Settings: `settings_from(settings.get, project.config.micropython)` → `MicroPythonSettings`
with `.local_root(project_root)` (sync root), `.mapper(project_root, stdin_path)`,
`.run_timeout` (None = no limit). Project overrides: `.untitled/project.json`
`{"micropython": {"port": "COM7", "sync_root": "firmware"}}`; an invalid project value keeps
the user's value.

Ports: `await list_ports_async()` → `list[PortInfo]` (registered fakes first, then most
likely boards); `resolve_port("auto", ports)`.

Stubs: `stub_advice(info)` → `StubAdvice(port, version, package, requirement,
board_package, target_dir, install_commands, pyright_settings, text)`. Show `text`; never
install anything automatically.

## Device probe (`core/mpy_probe.py`, `services/micropython/probe.py`)

One raw-REPL round trip answers what later features need (import check, `mip`, the
resource budget): `await probe(session, modules=True, interrupt=False)` returns a
`ProbeResult` whose `facts` is a frozen `BoardFacts`. Every field is optional (`None` = the
board could not answer, or was not asked):

| Field | From |
|---|---|
| `version`, `release`, `build` | `sys.implementation.version[:3]`, `os.uname().release`, `os.uname().version` (build date, preview tag) |
| `machine`, `platform` | `sys.implementation._machine` (else `os.uname().machine`), `sys.platform` |
| `mpy`, `mpy_version`, `mpy_sub`, `arch_index`, `arch`, `arch_flags` | `sys.implementation._mpy`: bits 0-7, 8-9, 10-15 (name from `ARCH_NAMES`; `None` for index 0 = no native emitter), 16+ |
| `modules` | `help('modules')`: names, `pkg/__init__` -> `pkg`, `pkg/sub` -> `pkg` and `pkg.sub`; the footer is dropped |
| `fs_total`, `fs_free`, `fs_block` | `os.statvfs('/')`: fragment size (`f_frsize`, else block size) x blocks / free blocks; the fragment size itself (an old two-item answer leaves `fs_block` `None`) |
| `mem_free`, `mem_alloc` | `gc.mem_free()` / `gc.mem_alloc()` after `gc.collect()` |
| `freq` | `machine.freq()` (first item of a tuple) |

- **The script** (`probe_code`) is under 1.6 KB, uses no f-strings, reads each fact inside
  its own `try` (ESP8266 and old firmware answer what they can), prints one `repr((key,
  value))` line per fact, then `#modules` + the raw listing + `#end` (`#fail` when
  `help('modules')` raised: a partial listing is never used), and deletes its `_u3k_` names. `modules=False` leaves the listing out. The parser ignores lines it does
  not understand and never raises; a listing without the `#end` marker (cut off) gives
  `modules=None`, because a cut list would report present modules as missing.
- **Bounded**: `DeviceSession.exec(..., max_output=, total_timeout=)` keeps the first
  `max_output` bytes (256 KiB for the probe) and sends Ctrl+C when the board prints more or
  runs past the total timeout (60 s); the result says `interrupted`. `ProbeResult` then has
  `truncated` (cap or timeout; `timed_out` for the timeout), `cancelled` for a cancel, and
  `error` (the traceback tail) when the script died on the board; `ok` is false for the last
  two. The idle timeout of `RawRepl.follow` alone would never end a board that keeps
  printing.
- **Refusals** (a result, not an exception): `refused="busy"` while an operation holds the
  board (a run, a transfer); `refused="program"` when the session attached with
  `interrupt_on_connect=False` and has not entered the raw REPL yet (`session.raw_entered`;
  any operation or a probe with `interrupt=True` sets it, so later probes are not refused;
  entering the raw REPL would stop a program that may be running).
  `interrupt=True` probes anyway (and stops a running
  `session.run` first). Connection errors are raised like for any session operation.
- **Cache**: keyed by `machine` + version + `_mpy` + build string (`uname().version`, so a
  preview or rebuilt firmware of the same version differs); taken from `session.info`, known
  after connect. One JSON file per key under `<data>/micropython/boards/` named
  `<machine>-<version>-<hash of the key>.json`, written atomically, read with a 1 MiB cap.
  It keeps `modules` and the key only, never `fs_*` / `mem_*` / `freq`. On a hit the script
  asks without the listing (`from_cache=True`); the live figures are always read. A corrupt,
  oversized, foreign (other `kind` / `format`), mismatching or empty file is ignored and
  rewritten. When the board answers with another identity than `session.info` (re-flashed
  after connect) the cached modules are dropped, the listing is asked in a second round trip
  and the cache is rewritten for the real identity. A
  session without `info` (silent attach, then `interrupt=True`) always asks for the listing
  and writes the cache.
- **Fake board**: `FakeBoard(mpy=None, has_statvfs=False, help_modules=<text>|None,
  help_flood=True)` model a board without `_mpy` / `statvfs` / `help`, a huge listing and a
  board that never stops printing.

## Resource budget and Board Info (`core/mpy_budget.py`)

- `SyncPlan.budget` (`FlashFacts`: total, free, block) is read by `DeviceSession.plan_sync` with
  one more probe round trip (`ops.board_facts`: the probe script without `help('modules')`);
  `None` when the board has no `os.statvfs`. `SyncItem.old_size` is the board size an upload
  replaces (`None` = new file).
- `SyncPlan.flash_estimate()` -> `estimate_flash(...)` (pure): every file rounded up to the
  block (unknown block = 4096, `approximate`), one block per created directory, then the order
  of `apply_sync`: uploads (`peak` = the old and the new copy together, because a file is
  written as `.u3k-part` and renamed over the old one), then deletes. `fits` is `peak <= total`.
  It is computed from the items, so `model.filter_plan` results get their own figure; the sync
  dialog refreshes it on every checkbox and asks for a confirmation on **Sync** when it does
  not fit (`dialogs.confirm`).
- `micropython.board_info` -> `DeviceBridge.board_info`: `probe(session, modules=False)`; a
  `refused` answer (a run in progress, or a silent attach) becomes a confirmation, then
  `interrupt=True`. The text is `mpy_budget.describe_board(facts)`, shown with
  `dialogs.show_info` (tests monkeypatch both dialogs).

## Compiling to .mpy at sync (`core/mpy_compile.py`, `services/micropython/mpycross.py`)

- **Settings** `micropython.mpy_compile` / `mpy_exclude` / `mpy_opt_level` (-1 = default) are
  read by `settings_from` and exposed as one value, `MicroPythonSettings.compile_options`
  (`MpyCompileOptions`); a later per-target layout only has to nest them there.
- **Environment**: `MpyCrossEnv(version)` is the esptool pattern (`PluginEnvs`, bundled uv,
  `<cache>/mpy-tools/mpy-cross/<X.Y>/`), requirement `mpy-cross>=X.Y.0,<X.(Y+1).0`; run as
  `[python, -m, mpy_cross]`, never imported. mpy-cross is MIT, a third-party wheel; the
  package is not a dependency of the editor.
- **`make_compiler(info, options, allow_download=)`** returns `ToolNeeded` while the
  environment is missing and no download was allowed (the UI confirms and asks again), else a
  `SyncCompiler`: it ran `--version` (cache key) and compiled a probe file whose header
  (`M`, format, sub-version | arch << 2) must match the board's `_mpy` format
  (`MpyCrossError` naming both). A board without `_mpy` or without facts refuses.
- **`SyncCompiler.build(local)`** compiles `select_sources` (`.py`, not excluded, no `.mpy`
  beside) into `<cache>/mpy-build/<sha256>-<tool hash>-O<n>.mpy` (written as `.tmp`, renamed;
  every cached file's header is checked again), runs `-s <rel> -o <tmp> [-O<n>] <src>`, and
  returns `BuildResult`: the listing with `graft`ed `.mpy` entries (`LocalFile.source` = the
  `.py`), `superseded` (`x.py` -> `x.mpy`) and `blocked` / `problems` for sources mpy-cross
  refused.
- **Cache eviction** (`prune_build_cache`, run in a thread at the start of every `build`, before
  its own files are touched): files whose last use (mtime; a cache hit refreshes it with
  `os.utime`) is older than `CACHE_MAX_AGE_S` (30 days) go, then the least recently used ones
  until the folder is within `CACHE_MAX_BYTES` (256 MB). Nothing younger than
  `CACHE_MIN_AGE_S` (1 hour) is ever deleted, so a compile running now (`.tmp`, a fresh result)
  is safe. Constants, no setting; a deleted entry is just recompiled.
- **`DeviceSession.plan_sync(compiler=)`** scans locally first (off the device thread), builds,
  then `make_plan(superseded=, blocked=, problems=)`: stale `x.py` on the board -> a `delete`
  item (not for protected / excluded board files), a blocked file -> a `conflict` item.
  `SyncItem.source` makes the dialog say `x.py → x.mpy`.
- **Stale source**: the delete of `x.py` carries `SyncItem.replaced_by = "x.mpy"`; it exists only
  when the `.mpy` is an upload / unchanged item, `filter_plan` drops it with an unticked upload
  and `apply_sync` skips it unless the `.mpy` was uploaded (or unchanged). The root `main.py` /
  `boot.py` are never compiled (`ALWAYS_SOURCE`); a blocked `x.py` keeps the board's `x.mpy`.
- **Cache key and names**: `<sha256 of source>-<hash of tool version + board path>-O<n>`; the
  board path (`mpy_paths.join(device_root, rel)`) is the `-s` source name. `check_header` also
  refuses a newer sub-version than the board's and native code; the cache-hit path re-checks.
  `select_sources` honours the sync's ignore rules for the `.mpy` name; `CompileProblem.end_col`
  is read in the worker.
- **Install**: `UV_NO_BUILD=1` (binary wheels only); `explain_env_failure` turns uv's text into
  connection / no platform build / no mpy-cross for this firmware line.
- **UI**: `DeviceBridge.sync(download_ok=)` (clears the `mpy-cross` diagnostics first);
  `upload_files` asks (`_confirm_async`, the question on the GUI thread) when a folder does not
  fit; errors go to the pin checks' diagnostic store
  under the source name `mpy-cross` (`_publish_compile_problems`; cleared when the file
  compiles again).
- **Tests**: `tests/fake_mpy_cross.py` (CPython `compile` for the syntax check, header with
  `FAKE_MPY_FORMAT`, `FAKE_MPY_LOG`); the managed environment with `tests/fake_uv.py`; no
  real tool is ever downloaded.

## Targets (`services/micropython/config.py`)

The `"micropython"` settings are two values. `MicroPythonSettings` holds what is the same
for every board of a project (`baudrate`, `interrupt_on_connect`, `run_timeout_s`,
`soft_reset_before_run`, `reconnect_timeout_s`, `pin_checks`, `check_imports`). `Target`
holds what differs per board: `name`, `port`, `board`, `sync_root`, `device_root`,
`sync_exclude`, `sync_delete_remote` and the three `mpy_*` keys, plus `local_root()`,
`mapper()` and `compile_options` (the only place that reads the mpy keys).

Without `targets` there is one implicit target, named `"default"`, built from the flat keys
(user settings, then the project's `micropython` object); it is never written anywhere.

**Format (a contract).** `"micropython": {"targets": [{"name": "esp", "sync_root": ..., ...}]}`
in `.untitled/project.json`. `parse_targets(project)` returns the valid entries
(`RawTarget(index, name, entry)`) and one problem line per skipped one (not an object, no /
empty name, a duplicate name compared with `casefold`); `targets_from(get, project, problems)`
builds one `Target` per entry, every key falling back to the flat project key, the user
setting, the default. No valid entry: the implicit target. `active_target(targets, name)`
picks by name (case-insensitive), else the first; `target_from(...)` is the two together;
`resolve_active_name(project, stored)` names the active target (`None` = no explicit
targets); `with_target_value(project, name, key, value)` returns the `targets` list to write
back with one key changed (the JSONC editor addresses object keys only, so the whole array is
written); `packages_value(project, name)` is the per-target packages list with the flat list
as the default (`mip.py` reads and writes through it; a write into a target with no list of
its own starts from the flat one).

**Active target.** Local state, never project.json: `PortMemory` (`ui/micropython/model.py`,
`<user data>/micropython.json`) keeps `active_target` per project and the remembered port per
project and target (the implicit target keeps the plain project key). `DeviceBridge` reads it
together with the project's object (`_load_project_board`), exposes `active_target_name()`,
`target_names`, `active_target()`, `in_active_target(path)` and `on_target_changed(cb)`
(pin / import checks look again), and every reader builds its target with the active name
(`_resolve`, `_board_target`, the import check). `select_target` asks before leaving a
connection for a target on another port; two targets on one port share the session. The
status field (`target`, shown with 2+ targets), the pane captions and the "[name]" tags of the
sync / run messages come from `target_label()`. An operation takes
the active name into its settings snapshot (`ACTIVE_KEY`, `_snapshot()`), so a worker never
reads bridge state and a sync / run keeps its target (and its label) even if the user selects
another one; a switch is refused while anything is running (`_operation_in_progress`) and
stops a pending reconnect. The board and the packages are written by read-modify-write against
the file as it is (`mip.write_target_key`, `mip._write_records`, one lock per project). Invalid
values inside an entry are not logged by `targets_from`; its `problems` list is said once by the
bridge. Skipped entries and a vanished remembered name
are said once (`_target_notes`).

## Fake board

`FakeBoard(files={...}, platform="rp2", machine="…", version=(1, 24, 0), has_hashlib=True,
raw_paste=True, run_main=True, reset_delay=0.3, reset_keeps_port=False)` runs a MicroPython
"firmware" in a thread: friendly REPL (echo, backspace, continuation lines, Ctrl+C/D/E,
paste mode), raw REPL + raw-paste exactly as above, CPython `exec` with fake `os`/`uos`
(in-memory `FakeFS`), `sys`, `machine` (`reset()` drops the connection for `reset_delay`
s like a native-USB board, or keeps it with `reset_keeps_port`), `time` (interruptible),
`micropython`, `gc`, optional `hashlib`, `open`/`print`/`input`, imports from the fake
filesystem (`sys.path = ['', '/lib']`) and a few real stdlib modules (`json`, `struct`,
`re`, `math`, `random`, `binascii` …). Ctrl+C interrupts any device code (a line tracer),
tracebacks are MicroPython-formatted (`OSError: [Errno 2] ENOENT`). `board.fs.put/get/
snapshot`, `board.executed` (raw-REPL sources), `board.soft_resets`, `board.hard_resets`,
`board.unplug()` / `plug()` for assertions and disconnect tests. Not a security sandbox.

Using it:

```python
board = FakeBoard(files={"/main.py": "print('hi')\n"})
s = DeviceSession("fake", sink=events.append, link_factory=board.open)   # unit tests

unregister = register_fake("demo", board)      # GUI tests: port "fake:demo" works
settings["micropython.port"] = "fake:demo"     # everywhere a port name does, also in
...                                            # list_ports() (listed first)
unregister(); board.close()
```

Over TCP (also for mpremote): `FakeDeviceServer(board)` → `server.url` =
`socket://127.0.0.1:<port>`. From a shell, to try the UI without hardware:

```
uv run python tools/fake_mpy_board.py --port 7777 --seed path/to/files
# then "micropython.port": "socket://127.0.0.1:7777"
```

## Testing

`tests/core/test_mpy_traceback.py`, `tests/core/test_mpy_sync.py` (pure),
`tests/services/micropython/`: `test_mpy_rawrepl.py` (protocol: raw mode, raw-paste with
flow control, classic fallback, interrupts, soft reset, disconnect mid-operation,
timeouts), `test_mpy_fake.py` (friendly REPL, mpremote's transport against the fake, TCP),
`test_mpy_session.py` (REPL streaming + Ctrl+C, split UTF-8, serialisation of concurrent
ops and REPL input, run with streamed output / mapped traceback / interrupt / timeout /
cancel / stdin, fs round trip incl. binary + Polish names, sync plan/apply/delete/excludes/
no-hashlib/missing device root/cancel, soft + hard reset, unplug and reconnect, old firmware),
`test_mpy_ports_config_stubs.py`. Each test gets its own `FakeBoard`; ~10 s in total.
Helpers: `mpy_helpers.py` (`run(coro)`, `Recorder` sink with `wait_for`, `make_session`).

Only real hardware can verify: timing of real USB-CDC / UART links, CP210x/CH340 DTR/RTS
behaviour on open/close (ESP32 auto-reset), port re-enumeration after `machine.reset()`,
Windows `SerialException` texts on unplug, very small boards (ESP8266 RAM with 512-byte
upload chunks), firmware without raw-paste, real VT100 output of the board's line editor.

## UI side (`ui/micropython/`)

| Module | Role |
|---|---|
| `subsystem.py` | plugs MicroPython into the window through its [extension points](extensions.md): both panes, the `device` status field (+ its menu), the context keys `repl_focus` / `micropython_connected`, theme and shutdown; provides the bridge as `frame.ext.get("micropython")` |
| `bridge.py` | `DeviceBridge`, one per window (`frame.micropython`): lazy session, settings resolution, event drain, connect / reconnect / port picker, run, sync, file operations, edit on device, traceback links, status field + its menu |
| `repl.py` | `ReplPane` (pane `repl`, bottom): header + buttons, `ReplView` (read-only Scintilla rendering the terminal model; key handling; links), run spans for `<stdin>` |
| `terminal.py` | `Terminal`: pure VT100 subset (overwrite, `\r` `\n` `\b` `\t`, `ESC[nD/C/A/B/G`, `ESC[K`/`1K`/`2K`, other sequences swallowed, split across feeds), one style per character, capped scrollback, `Damage` (rows to redraw) |
| `files.py` | `DeviceFilesPane` (pane `device_files`, left, position 3): lazy tree, actions, progress gauge |
| `model.py` | pure helpers: REPL key ownership + `KEY_BYTES`, paste payloads, status text, edit cache paths, `PortMemory`, `filter_plan` |
| `dialogs.py` | every modal question (tests monkeypatch these): confirm, ask_text, file dialogs, `review_sync` (`SyncDialog`), `show_text` |
| `ui/commands/micropython_cmds.py` | the `micropython.*` commands |

**Lazy.** The window imports only the UI modules (≈ 6 ms; `pathspec`, `mpy_traceback`,
`mpy_sync` and the service are imported on first use — a test guards it). Both panes are
plain panels until first shown (`ensure_built` from `MainFrame.after_layout_change`); the
`Terminal` model exists from the start, so output that arrives before the pane is built is
rendered when it is.

**Settings per operation.** `_snapshot()` (GUI thread) copies the effective `micropython`
section and the project root; `_resolve()` (loop) reads `.untitled/project.json`
(`load_project_config`) and the remembered port (`PortMemory`, `<data>/micropython.json`,
keyed by `path_key(project root)`), then `settings_from(get, project.micropython)`. Port
precedence: explicit (picker / command arg) > remembered > settings (project > user).
`_connect_coro()` creates the one `DeviceSession` of the window lazily (on the loop) or
updates its `port` / `baudrate` / `interrupt_on_connect` / `reconnect_timeout` while
disconnected; every operation goes through `_with_session(what, fn)` which connects first
when needed. Errors land in `report()` (status bar, `MpyError` texts as they are).

**Events.** The session's sink (loop thread) appends to a deque and posts one
`post_latest(("micropython", id(bridge)), _drain)`; `_drain` processes the events in
order, joining consecutive output of one stream into a single `ReplPane.write`. Since the
service queues every event of an operation before its result, the drain always runs before
the operation's `on_done`.

**Key routing.** `MainFrame._on_char_hook` asks the focused window's `owns_key(key)` (duck
typed; only `ReplView` has it) before the keymap, unless a chord is pending. The REPL owns
every key without Ctrl/Alt except F-keys and Escape, plus `model.REPL_CTRL_KEYS` (Ctrl+C/D/E/
U/A/L/V, copy / paste variants). `ReplView` turns named keys into VT100 bytes
(`KEY_BYTES`), characters come from `EVT_CHAR` (AltGr letters included), unbound
Ctrl+letters that reach `EVT_CHAR` are forwarded as control bytes. Context keys:
`repl_focus`, `micropython_connected`.

**Rendering.** `Terminal.feed()` returns `Damage(first_row, trimmed)`; `ReplView.render`
deletes `trimmed` lines from the top, replaces the document from `first_row` to the end
(normally the last line), styles it per character run (`STYLE_OUT`/`ERR`/`INFO`/`LINK`; the
REPL has its own document, so these numbers do not collide with the editor's registry),
puts the caret at the terminal cursor unless the user has a selection, and follows the end
only when the view was already scrolled to the bottom. Lines matching
`mpy_traceback.FRAME_RE` get the hotspot `STYLE_LINK`; a click maps the frame with
`settings.mapper(project_root, stdin_path)` where `stdin_path` comes from the run span
(`begin_run` / `end_run`, absolute rows) that printed the line.

**Reconnect.** On `ConnectionStateEvent(unexpected=True)` the bridge retries
(`RECONNECT_DELAYS` 0.5 → 5 s) until `micropython.reconnect_auto_s` runs out, attaching with
`interrupt=False` (a Ctrl+C would stop `main.py` again, e.g. re-arming a watchdog reset
loop). State events of failed attempts are not echoed into the REPL. Manual connect /
disconnect stops the loop.

**Edit on device.** `model.cache_path(root, port, device_path)` = `<data>/micropython/
device-files/<board key>/<path…>` (board names Windows cannot store — device names like
`con.py` too — are refused); `board_key(port, unique_id)` = the port slug plus
`machine.unique_id()` in hex (the probe reads it; `DeviceInfo.unique_id`). `BufferSaved` of
a path under that root → `cache_device_path` → upload only if `same_board` (same port and
the same board id): after a restart another board on that port does not get the tab.
Stateless: works for tabs restored after a restart.

**Tests.** `tests/ui/test_micropython_model.py` (terminal, keys, paste, status, cache,
port memory, plan filter, import guard; < 1 s) and `tests/ui/test_micropython_ui.py`
(fake board through `register_fake`, one per test; ≈ 20 s): banner / header / status,
typing, Ctrl+C, key routing, paste mode, run + stop, traceback links (`<stdin>` and a
synced module), sync with a `sync_root` subfolder + unticked file, upload current file,
Device Files list / upload / download / mkdir / rename / delete, edit-on-device round trip,
unplug → auto reconnect / manual reconnect, port picker memory, resets, stub help.

## Boards and pin analysis (`core/mpy_boards/`, `core/mpy_pins.py`; pure, wx-free)

**Board data.** `mpy_boards.BOARDS` maps an id (`esp32`, `esp32-wrover`, `esp32s2`, `esp32s3`,
`esp32c3`, `esp32c6`, `esp32c5`, `esp8266`, `rp2040` = Pico, `rp2040w` = Pico W, `rp2350` =
Pico 2, `rp2350w` = Pico 2 W) to a `Board`: `pins` (`gpio -> PinInfo`: `adc` label such
as `ADC1_CH4` / `ADC2_CH0`, `touch`, `dac`, `rtc`, `input_only`, `no_pull`, `notes`),
`named` (`Pin("LED")`; `None` = a name that is not a GPIO), rp2 ADC channel maps, and the
flashing facts (`esptool_chip`, `firmware_offset`, `write_flash_args` = extra `write-flash`
options, `--flash-size detect` for the ESP8266) and `firmware_board`, the board's name on
micropython.org/download (`RPI_PICO2`, `ESP32_GENERIC_C6` ...). A `Note` has a severity (`error` = does
not work / crashes, `warning` = works under conditions, `info` = only worth knowing) and a
tag; the tags `flash`, `psram`, `strap`, `uart0`, `usb`, `wifi` (CYW43) back the
`PinInfo.flash` / `.psram` / `.strapping` / `.uart0` / `.usb` / `.cyw43` properties.
`find_board(name)` accepts ids and aliases (`s3`, `pico_w` ...).

`esp32` is the WROOM (GPIO 16 / 17 free); `esp32-wrover` is the same chip with the PSRAM
warning on 16 / 17 - the board resolution (B2) should pick it when the device reports SPIRAM.
Only the pins that crash or break something are warnings; strapping pins that are usually
harmless (ESP32 GPIO 12, C3 GPIO 8) are `info` notes, shown on hover but not as diagnostics.

A board is a **spec dict** (`mpy_boards/data.py`; pin lists as `"0-19,21-23"`), built by
`board_from_spec` and added with `register(spec)` - another board is data, not code. A label
or note on a GPIO outside `gpios` raises `ValueError`. Tests (`tests/core/test_mpy_boards.py`)
pin datasheet facts per board; when you add a board add the same kind of spot checks. The pin
tables are based on ESP Pin Doctor by Piotr Stankiewicz (used with permission); the module
docstring of `data.py` lists the datasheets.

**Analysis.** `analyze_pins(text, board, previous=None) -> PinAnalysis` reads the text with
`ast` (nothing runs) and returns `uses` (`PinUse`: pin, role such as `pin` / `adc` /
`i2c.scl`, whether it drives the pin, pull, position) and `diagnostics` (`PinDiagnostic`:
severity `ERROR` / `WARNING`, message, `code` = note tag or `input-only`, `no-adc`,
`no-touch`, `no-dac`, `no-gpio`, `no-pull`, `adc2-wifi`, `duplicate`, `unknown-name`).
Only files importing `machine` are analysed; pins are literals, module-level constants
assigned once, board names, or a nested `Pin(...)`; anything computed is skipped. Calls are
matched by name (`Pin` and `machine.Pin` alike).

Positions: `range` = 0-based line + UTF-8 byte columns (the `core.textpos.Span` the
diagnostics store and Scintilla use), `char_range` = the same places in characters;
`PinDiagnostic.to_diagnostic()` gives a `core.diagnostics.Diagnostic` (`source="micropython"`).
While the text does not parse, pass the last result as `previous`: it comes back with
`stale=True` (re-checked against the new board if the board changed). Work is bounded in AST
nodes (`MAX_NODES`, source order; `truncated=True`) and text size (`MAX_CHARS`, then the
result is stale / empty) - never in wall-clock time.

## Board resolution (`core/mpy_board_resolve.py`; `ui/micropython/bridge.py`)

One answer to "which board applies to this file" (consumers: pin diagnostics, hover, a pinout
pane): `bridge.board_for(view) -> Resolution(board, source, problem)`.

**Pure part** (wx-free, `tests/core/test_mpy_board_resolve.py`): `board_comment(text)` ->
`(name, line)` (first 30 lines, `# board: x` / `# board=x`), `imports_machine(text)`,
`board_from_machine(machine)` (the chip after `with` decides; `spiram` -> `esp32-wrover`;
`Pico W` -> `rp2040w`, `Pico2 W` / `Pico 2 W` -> `rp2350w`, `ESP module with ESP8266` ->
`esp8266`; None for chips without data), `resolve_board(comment=, setting=,
machine=)`. Precedence: comment, setting, device, `DEFAULT_BOARD` (`source == "default"`,
`is_fallback`). An unknown name (`find_board` fails) adds `unknown board 'x' in …` to
`Resolution.problem` and resolution continues; `describe()` / `field_text()` give the tooltip
and status text.

**Setting.** `micropython.board` (`MicroPythonSettings.board`, `""` = not set). The bridge
reads the project's `project.json` `"micropython"` object in the background (`""` there
overrides a user value, i.e. means "detect again") over the merged user settings.
`bridge.set_board_setting(board)` writes `["micropython", "board"]` with
`services.settings_writer` (shared `app.plugins.settings_writer`): to the project file when a
project is open, else the user file (`""` removes it there).

**Refreshing** (`bridge.refresh_board()`, GUI thread, no I/O): on `ActiveViewChanged`,
`BufferOpened`, `BufferSaved`, `SettingsChanged`, `ProjectConfigChanged` and connect /
disconnect. Edits are noticed by a 0.6 s timer that runs only while a Python file is
active and compares the document's `change_counter` - the head (first 200 lines, 16 kB) is read
again only after a change. The field (`ext.status`, name `board`, hidden while empty) is
shown when the file imports `machine`, a board is connected or the setting is set; its
tooltip comes from the new `StatusFields.set_tip` (status bar `EVT_MOTION`).
`bridge.on_board_changed(cb)` -> `Disposable`: `cb(view, resolution)` when the active Python
view's resolution changes. Command: `micropython.select_board`.

## Pin diagnostics and pin hover (`ui/micropython/pins.py`; `core/mpy_pin_sched.py`, `core/mpy_pin_hover.py`)

`PinChecks` (one per window, `frame.micropython.pins`, created by `subsystem.install`) shows
`analyze_pins` results for the active Python files. API for other features (the Pinout pane):
`pins.analysis_for(view) -> PinAnalysis | None` (None: not analysed: not Python, checks off,
never active) and `pins.on_analysis_changed(cb) -> Disposable` with `cb(view, analysis)`;
`analysis=None` when a view's analysis was dropped (checks off, closed, no longer Python).
`pins.check(view)` forces a check; `pins.enabled()` is the `micropython.pin_checks` value.

**Diagnostics path.** The controller owns a `DiagnosticStore` (server and source
`micropython`, one URI per tab: the file's, or `untitled:<buffer id>`) and registers it the way
the plugins' diagnostics are: `frame.lsp.watch_store(store, counted=True)` (squiggles, gutter,
hover on a squiggle, F8, edits move the ranges, status counts) and
`frame.problems.add_store(store)` (Problems pane). Nothing else is needed for those.

**Scheduling.** `core/mpy_pin_sched.py`: `RunKey(buffer, change counter, board id, generation)`
says what a run was made for; `needs_run(done, current)` / `is_current(started, current)`;
`Settle(2)` is the typing debounce. A 0.25 s `dispatcher.call_later` tick (alive only while a
Python file is active and checks are on) feeds the active view's counter to `Settle`; two quiet
ticks and a moved key start a check. Opening, saving, `ActiveViewChanged`, `on_board_changed`
(fires for the active view only) and settings changes call `check` at once; a view that is not
active is checked when it becomes active (its `RunKey.board` is compared then). `check`
snapshots `GetText()` on the GUI thread (a text without the word `machine`, or over
`MAX_CHARS`, gets an empty analysis without a worker), runs `analyze_pins(text, board, previous)`
with `app.runtime.run_blocking` and the future's callback posts the result through
`dispatcher.post`. One run per buffer at a time; a result whose key is no longer current is
dropped (`state.key = None` -> the next tick runs again). A `stale` result of the same board
leaves the store alone (the store's `shift` already moved the squiggles with the edits), and
the hover ignores a stale analysis or one older than the view's text.

**Setting.** `micropython.pin_checks` (`MicroPythonSettings.pin_checks`, default true); the
project's `project.json` `"micropython"` object overrides it (read once per project in the
background and again on `ProjectConfigChanged`). Switching it off drops every state and clears
the store; on, it checks the active view.

**Hover.** `LspBridge.add_native_hover(source)`: an in-process hover source (not a plugin) with
`label`, `applies(view)` and `hover_markdown(view, byte_offset)` (GUI thread, cheap).
`LspFeatures.hover` converts its Markdown to plain text and merges it with the server's and the
plugins' hovers (`merge_hovers`; the source's text first; with several sources each gets a
`── label ──` header); `sync_plugin_hover` binds the mouse dwell for a tab with a native source
that applies, even without diagnostics. The text is built by the pure
`core.mpy_pin_hover.pin_hover(analysis, board, pos)` (GPIO, capabilities, the board's notes with
severity, other uses of the same GPIO).

**Tests.** `tests/core/test_mpy_pin_hover.py` (hover text, `RunKey`, `Settle`);
`tests/ui/test_micropython_pins_ui.py` (GUI: diagnostics, `# board:` change, the setting,
hover, untitled tab, closing).

## Firmware flashing (`services/micropython/flash/`, `core/mpy_flash.py`; wx-free)

The non-GUI part of "Flash Firmware…" (the dialog / command / status-bar progress, closing and
reopening the device session are the UI step's job). Two methods, chosen by
`core.mpy_flash.flash_method(board)`: `Board.esptool_chip` set (ESP32 family) -> **esptool**;
`None` (RP2040 / RP2350) -> copy a **`.uf2`** to the BOOTSEL drive.

| Module | Role |
|---|---|
| `core/mpy_flash.py` | pure: `plan_esptool` (argv steps), `check_firmware` (extension, size <= 32 MB, UF2 structure + family (RP2350: one "absolute" / "data" block set + exactly one RP2350 family; an RP2040 file for an RP2350 board and the reverse are errors), ESP magic byte as a *warning*, the ESP chip id of the image header (bytes 12-13) as an *error* when it names another chip; the ESP8266 header has none), `EsptoolProgress` (output chunks -> `ProgressEvent`), `classify_failure` (short user message), `find_uf2_drives` / `drives_for_board` (`INFO_UF2.TXT`) |
| `flash/env.py` | `EsptoolEnv`: managed environment, `ESPTOOL_VERSION` (the ONE pin) |
| `flash/esp.py` | `flash_esp(...)` |
| `flash/uf2.py` | `list_uf2_drives()`, `flash_uf2(...)` |
| `flash/firmware.py` | `validate_firmware(board, path)` (reads the file in a worker thread) |
| `core/mpy_firmware_index.py` | pure: `parse_download_page(html, BOARD)` (strict regex on `/resources/firmware/{BOARD}[-{VARIANT}]-{YYYYMMDD}-v{X.Y.Z}[-preview...].{uf2|bin}` hrefs), `releases`, `variants_of`, `page_url`, `is_official_firmware_url` |
| `flash/download.py` | `list_firmware` / `download_firmware` (+ `_async`), `Http` seam, `UrllibHttp` (https, host `micropython.org` only, same-host redirects, size cap), cache `<cache>/mpy-firmware/<BOARD>/<file>` + `<file>.sha256` pin, `checks_text` |
| `flash/models.py` | `FlashProgress`, `FlashResult`, `FlashCancel`, `SessionHook` |
| `platform/__init__.py` | `removable_roots()`: drive letters (Windows, `GetLogicalDrives`) / FAT mount points (Linux `/proc/self/mounts`, macOS `getmntinfo`), read fresh |

**API the UI calls** (all `async`, on the AsyncRuntime loop; callbacks run on the loop thread):

```python
await validate_firmware(board, path) -> FirmwareCheck            # errors block, warnings are shown
EsptoolEnv().ready / await EsptoolEnv().ensure(progress) -> argv # prefix; FlashEnvError on failure
await flash_esp(board, port, firmware, *, env, progress=None, erase=False, baud=460800,
                cancel=None, before=None, after=None) -> FlashResult
await list_uf2_drives() -> list[Uf2Drive]                        # core.mpy_flash.drives_for_board filters
await flash_uf2(board, firmware, drive, *, progress=None, cancel=None, before=None, after=None)
```

`FlashProgress(phase, percent|None, text, step, steps)`, phases `preparing` (env build) /
`connecting` / `erasing` / `writing` / `verifying` / `resetting`. `FlashResult(status, message,
log, warnings)`: `status` is `ok` / `cancelled` / `failed`; `message` is short and readable,
`log` is esptool's raw output tail. `FlashCancel().cancel()` works from any thread; cancelling
the task also kills esptool (and re-raises). `before()` / `after()` are the seam to the device
session: `before` closes it once the file and the environment are ready (a bad file never
touches the session), `after` always runs afterwards, also after a failure or a cancel.
One esptool flash per port at a time (a second one gets a `failed` result).

**The esptool environment.** `<user cache>/mpy-tools/esptool/<key>/` (`U3K_HOME/cache/...` in
tests): a virtual environment made by the *bundled uv* through `PluginEnvs` (the plugin
environment machinery - same uv lookup, kill-on-cancel, no half-built folder), with
`esptool==ESPTOOL_VERSION` installed. The key hashes the requirement, so bumping the pin builds
a new environment and deletes the old one; an interrupted build is never "ready". Offline / uv
missing -> `FlashEnvError` with a readable text; calling `ensure` again retries. Never a
system-wide install and never the project's `.venv`. esptool is GPL-2.0-or-later: it is
only *run* (`python -m esptool ...`, argv list, no shell) from that environment, never imported or
bundled.

**CLI.** Pinned: esptool 5.7.0 (verified with `python -m esptool --help`, `write-flash --help`,
`erase-flash --help`). Global options go *before* the command: `--chip <esptool_chip> --port P
--baud B erase-flash` / `write-flash 0x<firmware_offset> <file>` (v5 spelling; `erase_flash` /
`write_flash` are deprecated aliases). Output is run with `PYTHONUNBUFFERED`, `PYTHONUTF8`,
`NO_COLOR`; piped (no TTY) v5 prints one "Writing at 0x... NN%" line per update, v4 and TTY
runs redraw with `
` - `EsptoolProgress` accepts both (`(NN %)` and `NN.N%`). When bumping the
pin, re-check: the command names, the output strings the parser and `classify_failure` match,
and that `tests/fake_esptool.py` still looks like the real thing.

**UF2.** `flash_uf2` copies in 64 KiB chunks in a worker thread (progress is marshalled back to
the loop). The board reboots when the last block lands, so an error *after* the last byte (the
drive vanished) is success; an error before it is a failure; cancelling removes the partial
file (the board stays in BOOTSEL - copy again). The target must contain `INFO_UF2.TXT`.

**Tests.** `tests/core/test_mpy_flash.py` (pure), `tests/services/micropython/test_mpy_flash_service.py`
with `tests/fake_uv.py` (the environment), `tests/fake_esptool.py` (output with `
` progress,
failures, slow modes for cancelling) and a temp folder as the BOOTSEL drive. Nothing touches a
serial port, the network or a real uv; `U3K_TEST_REAL_UV=1` adds one test that builds the real
environment (downloads esptool from PyPI into a temp uv cache).

## Pinout pane (`core/mpy_pinout.py`, `ui/micropython/pinout.py`, `data/webview/pinout/`)

Command `micropython.toggle_pinout`, AUI pane `pinout` (right dock, hidden by default), one
`WebPage` (label `pinout`) created on first show. **Free while hidden**: no web view, no
timer, no analysis; `PinoutPane.layout_changed` (`ext.on_layout_change`) activates it when
shown and deactivates it when hidden (also checked by its own timer, for the pane's close
button).

**Model** (`build_pinout(board, analysis | None, resolution | None, *, setting, file_active)`,
pure, JSON-able; the page only renders and filters it). Top level: `type: "model"`, `board`
(`id`, `name`, `chip`), `source` / `problem` (the `Resolution`), `setting` (the current
`micropython.board`), `boards` (`id`, `name` of every board, for the picker), `filters`
(the capability chips the board has data for: `adc`, `touch`, `dac`, `pwm`), `file`
(`analysed`, `stale`, `hint`), `rows`, `unmapped`, `counts` (`total`, `used`, `errors`,
`warnings`, `free`, `unmapped`). A row: `gpio`; `caps` (`{k, t}`); `notes` (`{sev, tag, text}`);
`names` (`Board.named` of the pin); `uses` (`{i, role, line, pin}`, `i` = index into
`analysis.uses`, `line` 1-based); `diags` (`{sev, code, message, line}`); `mark` (worst
diagnostic); `worst` (worst note); `has` (filters matched; `pwm` = output-capable and no
error note); `used`; `safe` (no error / warning note); `free` (safe and unused); `search`
(lower-case text of GPIO, capabilities, tags, names). Uses / diagnostics whose pin is not a
GPIO of the board (`Pin("LED")` on a Pico W, unknown names) go to `unmapped`. Page text
is set with `textContent` only.

**Messages.** Host -> page: the model (`u3k.onMessage`). Page -> host (`u3k.post`, validated
by `mpy_pinout.parse_command`, handled after the callback via `Dispatcher.post`):
`{type: "jump", use: <index>}` (selects the use's pin expression in the active editor, the
editor gets the focus; ignored when that tab is no longer active) and `{type: "board",
board: <id | "">}` (`bridge.set_board_setting`). The model is not re-sent when its JSON is
unchanged (keeps the page's focus). `filter.js` (pure, `tests/core/test_pinout_js.py` under
node) holds the client-side filtering.

**Updates.** While active a 0.25 s timer compares `(active view, change_counter,
micropython.board, connected machine)`; a change re-resolves the board (`board_for(view)`,
else `resolve_board(setting, machine)` for a non-Python tab), asks the analysis source and
sends the model. `ActiveViewChanged` refreshes at once. Analysis results arrive through
`on_analysis_changed`; an analysis made for another board than the resolved one is not
shown until the new one arrives.

**The analysis source.** The pane codes against `AnalysisSource` (a Protocol:
`analysis_for(view) -> PinAnalysis | None`, `on_analysis_changed(cb) -> Disposable`, `cb(view,
analysis | None)`). `PinoutPane.source` is resolved on every use (the pane is created before
the bridge and `PinChecks`): the shared controller `frame.micropython.pins` while
`micropython.pin_checks` is on - a file is analysed once for the squiggles and the pane, the
pane never asks for a run - else the pane's own `LocalAnalysisSource` (`request(view,
board_id)` debounces 0.4 s, snapshots the text on the GUI thread, runs `analyze_pins` on a
worker via `AsyncRuntime`, latest wins, the last analysis of up to 8 views is kept), because
with the setting off the controller produces nothing. The source being the local one is part
of the pane's refresh stamp, so toggling the setting re-fills the pane. The pane subscribes to
both sources while shown; an analysis whose `board_id` differs from the board the pane resolved
(`bridge.board_for`) is not shown until the matching one arrives (the controller reports it via
`on_analysis_changed`); `None` (analysis dropped) empties the use marks.

Tests: `tests/core/test_mpy_pinout.py`, `tests/core/test_pinout_js.py`, GUI
`tests/ui/test_micropython_pinout_ui.py` (model for an ESP32 file, jump, picker, hidden = no
work; the page's own DOM is not driven).

## Live chart (`core/mpy_chart.py`, `ui/micropython/chart.py`, `data/webview/chart/`)

Commands `micropython.toggle_live_chart`, `micropython.export_chart_csv`,
`micropython.clear_live_chart` (the last two enabled while the pane is shown), setting
`micropython.chart_max_points` (20000, clamped to 100..200000 by `clamp_max_points`; read
again every tick). AUI pane `mpy_chart` (bottom, hidden by default), one `WebPage` (label
`mpy-chart`).

**Pure part** (`tests/core/test_mpy_chart.py`): `parse_line(line)` -> `[(series, value)]` or
None (columns `1`, `2` ... or `name:value` / `name=value` pairs; ANSI sequences removed, a
leading `>>> ` / `... ` (with its space) skipped, ASCII digits, `nan` / `inf` / beyond 1e300 = a gap, a line with nothing finite is dropped, a comma always separates). `ChartBuffer`:
`feed(text)` is incremental (the unfinished last line is carried, over-long lines skipped to
their end, at most `MAX_FEED_CHARS` read per call - the older text of a flood is dropped and
counted in `dropped`), stable series list (`MAX_SERIES` = 32, new name = new column, missing
value = NaN gap), columnar lists with a lazy trim (`_start`) so the ring costs O(1) per
sample, per-sample time (seconds since the first sample; samples of one chunk are spread over
at most `SPREAD_S` before the chunk's arrival, never backwards), `snapshot(kind, value,
buckets)` (window `all` / `seconds` / `samples`, min / max per bucket, raw when the window
has at most `buckets` samples), `rows()`, `to_csv()` / `format_csv()`, `clear()`, `version`
(bumps on every change). `parse_command(data)` validates the page's messages.

**Tap**: `DeviceBridge.output_taps` (list of `tap(text, stream)`) is called from the bridge's
event drain for every `OutputEvent`, next to the REPL write (the REPL is untouched). `ChartPane`
registers `on_output` only in `activate()` (pane shown) and removes it in `deactivate()`; it
takes the streams `repl` and `stdout`, never `stderr`. **Free while hidden**: no tap, no
`ChartBuffer`, no timer (`layout_changed` via `ext.on_layout_change`, also checked by the
tick for the pane's close button); showing starts an empty buffer.

**Frame batching**: the tap only queues the text (a bounded deque, `PENDING_CHARS`; the oldest
is dropped and counted in `buffer.dropped`); a 0.12 s tick parses the queue (`flush()`, one
`feed()` capped at `MAX_FEED_CHARS`) and builds the data message only when `buffer.version`
changed and the pane is not paused: the window and plot width the page asked for, decimated
by `snapshot` (`hi` is sent only when `decimated`), values rounded to 7 digits. The tick
lengthens itself (x5 of the build time, up to 2 s) while building takes over 30 ms (a
200000-sample buffer takes ~17 ms). While paused the buffer still parses; `snapshot(until_total=)`
keeps the page's window on what was shown at pause.

**Page messages** (page -> host, `type: "message"`): `{op: "view", window, value, width}`,
`{op: "pause", on}`, `{op: "clear"}`, `{op: "export"}`. Host -> page: `{type: "data", names, t,
lo, hi, count, buffered, total, dropped, max_points, paused}`. Export: the pane takes a
snapshot of `rows()` on the GUI thread, asks `_ask_path()` (the native save dialog; tests
replace it) and formats / writes on a worker thread (`run_async`). `chart.js` draws on a
canvas (own renderer: grid, nice ticks, min / max bars, hover read-out), series names reach
the DOM through `textContent` only.

Tests: `tests/core/test_mpy_chart.py` (parser, buffer, decimation, speed),
`tests/core/test_chart_js.py` (the page's script under node with a DOM stub, skipped without
node), GUI `tests/ui/test_micropython_chart_ui.py` (fake board prints numbers, hidden pane =
no parsing, pause / clear / view, CSV export, the real page loads). Not done: zoom / pan.

## Firmware flashing UI (`ui/micropython/flash.py`, `core/mpy_flash_ui.py`)

Commands `micropython.flash_firmware` / `micropython.cancel_flash`, context key
`micropython_flashing` (documented in the subsystem's `CONTEXT_KEYS`). Pure part
(`core/mpy_flash_ui.py`, tests `tests/core/test_mpy_flash_ui.py`): `can_flash(FlashForm)` ->
reasons the Flash button is off, `preselect_board(source, id)` (nothing for the default
fallback), `progress_text`, `confirm_text`, `troubleshooting_hint(message)`, and `LOCK`
(`FlashLock`: one flash per application; the Flash command is disabled while it is held).

`FlashController` (one per window, `bridge.flash_controller()`; `bridge.flashing` = it holds the
lock): `start()` -> `dialogs.flash_firmware` (the modal `FlashDialog`; ports / BOOTSEL drives /
the firmware check run on the AsyncRuntime, results through the dispatcher, a sequence number
drops stale checks) -> `dialogs.confirm` -> `begin(request)`. `begin` runs one coroutine on the
loop: UF2 -> `flash_uf2`; esptool -> `EsptoolEnv.ensure` (so an environment failure is told
apart and offers *Retry*) then `flash_esp`. Progress goes through `post_latest` to
`set_status_action` ("... - click to cancel"). Cancel: confirm -> `FlashCancel.cancel()` (+ the
task is cancelled while the environment is being built). Test seams on the controller: `env`,
`esptool_cmd`, `extra_env`, `drive_roots`.

**Firmware download.** `FlashDialog` has *Download…* (enabled when the board has a
`Board.firmware_board`): `ui/micropython/firmware_download.py` (`FirmwareDownloadDialog`) lists
releases / variants through `ctl.firmware_list_coro`, downloads through
`ctl.firmware_download_coro` and returns a `DownloadedFirmware`; `FlashDialog.use_download` puts
the cached path into the firmware box (so the usual validation runs) and shows `checks_text`.
No checksum is published, hence: fixed host + https + size cap + image checks + a sha256 pinned
on first download. A page without a link of the known shape raises `DownloadError(layout=True)`
and the dialog offers the page in the browser. Seams on the controller: `http` (a fake in tests:
`tests/fake_firmware_http.py`, pages under `tests/fixtures/micropython_org/`), `firmware_cache`.

**Session.** `before` (service hook) disconnects the session when it was connected to the flashed
port (a UF2 board: when the bridge had a port, connected / reconnecting / lost) and the bridge's
auto-reconnect is stopped. The session is reopened from the result handler, not `after`: only
there is the outcome known. After success - or a failure / cancel before esptool wrote anything -
`_reconnect` retries `_connect_coro(..., flash_ok=True)` with the usual backoff for
`max(10 s, micropython.reconnect_timeout_s)` (native-USB boards re-enumerate); after a failure
that touched the flash the REPL stays disconnected and the message says so. While `bridge.flashing`
`_connect_coro` raises `UiError` (so run / sync / file operations report "being flashed"), and
`connect`, `run_source`, `repl_send`, `interrupt` refuse with a status message.

**Closing.** `WorkspaceHook(close_warnings=...)` makes the window ask before closing during a
flash; `DeviceBridge.close()` then cancels it (esptool is killed by the service, a UF2 copy stops
between chunks). A project switch does not touch the flash: it belongs to the window, not the
project. The last browsed folder is `app.state.misc["micropython.flash_folder"]`.

**Tests.** `tests/ui/test_micropython_flash_ui.py` (GUI): fake esptool (`FAKE_ESPTOOL_MODE`),
fake uv, a temp folder as the BOOTSEL drive, the fake board for the session close / reopen.

## Packages: mip (`core/mpy_packages.py`, `services/micropython/mip.py`, `ui/micropython/packages.py`)

Host-side `mpremote mip install`: resolve on the computer, write to `<sync root>/lib/`, let the
normal sync upload. Formats are taken from mpremote 1.29's `mip.py` and pinned by recorded
shapes in `tests/fixtures/mip/` (index.json `v` 2; package.json `v` 1 with `hashes` /
`urls` / `deps`; only the flavours `"6"` and `"py"` exist in the index).

**Pure part (`core/mpy_packages.py`).** `parse_spec` -> `PackageSpec` (`index` / `json` /
`file`); `rewrite_url` (`github:` / `gitlab:` / `codeberg:` -> https raw URL, `http://` refused);
`index_package_url` / `index_file_url`; `mpy_flavour(bytecode, no_mpy)` ("6" or "py");
`validate_package_json`; `check_target_path` (the one gate for every path from a package or
from a project.json record: relative, `/` only, no `..` / drive / `:` / Windows device names,
length and depth caps). `resolve(spec, fetch_json=...)` walks dependencies (dependencies first,
a package seen before is taken once = cycle guard, `MAX_DEPTH` 8, `MAX_PACKAGES` 40, `MAX_FILES_TOTAL`
800, the same path from two sources is an error; paths are compared case-folded and a file may not
be a folder prefix of another) and falls back to the `py` flavour only when the package's *own*
JSON is a 404 (a missing dependency is an error). `pins` (name -> version) make restore resolve
recorded dependencies at their recorded version. Relative `urls` resolve against the package.json's folder
(`..` and `\` are refused). `PackageRecord` / `parse_records` read the project.json list
defensively (an entry with an unsafe path or a bad hash is skipped and reported, so a hostile
file cannot make `remove` delete outside `lib/`).

**Service (`services/micropython/mip.py`).** `Mip(http=, index=, cache=)`: `install`, `restore`,
`remove`, `check_installed`, `list_packages`, `index_entries` / `find_in_index` / `search`.
Blocking work runs in `asyncio.to_thread`; one operation at a time per `Mip` (project.json is
read-modify-written). `Http.get(url, max_bytes, cancel)` is the injectable layer (`UrllibHttp`:
https only incl. redirects, size cap, socket timeout + total deadline; the CA bundle comes from
`update_check._ssl_context`). Order of an install: read the records (a broken project.json fails
before any download) -> resolve -> download everything into memory, verifying the published
short hash (index) or the recorded sha256 (restore) -> conflict check (a file that exists, differs
and is not the recorded file of the same package fails the whole install; targets are also
checked after `realpath` so a symlink cannot lead out of `lib/`) -> atomic writes -> drop files
of the older version that the new one no longer has (only when unchanged) -> write
`micropython.packages` with `services.settings_writer.write_setting` through
`mp.update_raw_records`: only the touched records change, entries that fail validation and
unknown keys inside records stay as they are, as do the file's comments and layout.
`_checked_lib` refuses a `lib/` whose realpath is not inside the project folder (every
operation); `_file_sha` / `_delete_file` re-check each path with `realpath` (links, junctions).
One `threading.Lock` per project folder (`_project_lock`, module level) serialises writers
across `Mip` instances and windows; cancel is checked before the writes. Restore enforces
the pins: a planned package that is not recorded, or a file that is not in its record, fails
before anything is written. `UrllibHttp` has a `ProxyHandler`; `read_body` is the testable
reader. The index URL is checked only where it is used (`Mip.index_url()`: install of an
index package, search). `find_in_index(name)` (module-level, shared session cache) is what the import check
calls.

**UI (`ui/micropython/packages.py`, `bridge.packages()`).** Commands `micropython.install_package`
(`spec` argument skips the picker) / `remove_package` / `restore_packages` / `list_packages`.
The board's bytecode version is `core.mpy_probe.decode_mpy(bridge.info.mpy)[0]` when connected
(`info.mpy` is filled at connect), else `.py` is chosen and the message says why (no board / the
board reports none). Restore in a folder where `app.trust.is_trusted(root)` is false shows
`dialogs.confirm` with every source first. `PackagesController.http` is the test seam.

**Tests.** `tests/core/test_mpy_packages.py` (specs, URLs, malicious package.json / records,
resolver), `tests/services/micropython/test_mpy_mip.py` with `fake_mip_site.FakeSite` (index,
dependencies, cycle, hash mismatch, oversize, http redirect, conflicts, restore, remove),
`tests/ui/test_micropython_packages_ui.py` (GUI scenarios: picker -> install -> list -> remove,
other source -> restore, untrusted restore asks).

## Import check (`core/mpy_imports.py`, `services/micropython/imports.py`, `ui/micropython/imports.py`)

**Pure (`core/mpy_imports.py`, `ast` only).** `collect_imports(text)` -> `ImportScan(refs, stale)`:
absolute `import` / `from x import` and `__import__("x")` literals with UTF-8 byte ranges
(an `import a.b` alias range; a `from` statement's whole range). Skipped: relative imports, the
`try` *body* of a `try` whose handlers catch `ImportError` / `ModuleNotFoundError` / `Exception` /
`BaseException` / bare (handlers, `else`, `finally` are checked), `if TYPE_CHECKING:` / `if False:`
bodies, and every branch of an `if` whose test reads `sys.platform` / `sys.implementation`. `check_imports(scan, ImportEnv(modules, local, label, port))` -> `ImportDiagnostic`s: the
top-level name must be in `modules` (the board's list; `None` = `builtin_modules(port)`, result
`approximate`), `local`, `ALWAYS_THERE`, or be a `u` alias of one of them. `to_diagnostic()` is a
WARNING (exact list) or HINT (approximate), code `unknown-import`, `raw={"module","top"}`.
`port_of(board_id)` maps a board id to `rp2` / `esp32` / `esp8266`. The built-in lists are
hand-written (the stubs module has no module names) and approximate by design.

**Service side.** `services/micropython/imports.py`: `local_module_names(sync_root)` (blocking
`scandir`, 5000 names per folder: `lib/` and the sync root only; a folder is a package when it
holds a `.py` / `.mpy`; dot folders and `__pycache__` are skipped), `cached_modules(DeviceInfo)` (the probe cache, `probe.load_cache`; never asks the board),
`board_label`. `mip.cached_index(index)` returns the package index only when it is already cached
(no download).

**UI (`ui/micropython/imports.py`).** `ImportChecks` (`bridge.imports`, created after `PinChecks`)
mirrors the pin checks' scheduling (`RunKey`, `Settle`, two quiet ticks) and writes into
**`bridge.pins.store`** under the server key `micropython-imports` (the pin checks use
`micropython`; both clear only their own key). Scope: file under the local sync root
(`settings_from(...).local_root`, read with `project.json` in the background and again on
`ProjectConfigChanged`, which also fires after a mip install), not a `.pyi`, and - unless
`sync_root` is set explicitly - a file that imports `machine` or has a `# board:` comment. The
worker also applies the sync's own rules (`mpy_sync.make_rules` with the project `exclude` +
`micropython.sync_exclude`): an ignored file gets no diagnostics. The module
list comes from `DeviceBridge.board_modules` (`BoardModules(label, names, port)`; used only for
a file whose board resolves to that port or to no board of its own): loaded from the cache at connect
(`_load_cached_modules`), set by `micropython.read_board_modules` (`probe(session)`, never
interrupting), kept after a disconnect, dropped when another board connects with no stored list;
`on_modules_changed` re-checks every open Python file. The quick fix is an in-process code-action
source: `LspBridge.add_native_actions(source)` with `source.code_actions(view, start, end) ->
[(title, run)]`, merged first into `LspFeatures.code_actions` (works without a language server).
Its actions run `micropython.install_package` (with `spec`, or the picker).

Tests: `tests/core/test_mpy_imports.py`, `tests/services/micropython/test_mpy_imports_service.py`,
`tests/ui/test_micropython_imports_ui.py` (GUI scenarios incl. the fake mip site and fake board).

## Tests on the unix port (`core/mpy_unix.py`, `core/mpy_unittest.py`, `services/micropython/unix_tests.py`, `ui/micropython/unit_tests.py`, `data/micropython/unix_runner.py.txt`)

**Settings and targets.** `unix_runner`, `unix_image`, `unix_command`, `test_glob` and
`test_timeout_s` are the same for every board: they live on `MicroPythonSettings`, not on
`Target` (the first four are machine scope; a project's `micropython` object cannot set
them, `_NOT_FROM_PROJECT_OBJECT` in `config.py`). The one per-board read is the sync root: the
controller reads it from `Resolved.target.local_root(project)` of the target captured when the
run starts (`_Run.snap` / `_Run.label`; also kept across the image download), so picking
another target while a run works does not change it. With 2+ targets the console title, the
first output line and the status say which target runs.

**Why a runner script.** The unix port has no `unittest` and `unittest.main()` always exits 0
(and prints no stable format). `unix_runner.py` (MicroPython code, shipped as `.py.txt` so no
CPython tool reads it) drives **micropython-lib's own machinery** per `TestCase` class
(`TestSuite.addTest(cls)`, `suite.run(TestResult())`), so `subTest`, `expectedFailure`,
cleanups, hooks and skips behave as upstream, and converts the `TestResult` lists (`failures`,
`errors`: `(current_test, ex_str)`; `skipped`: `(current_test, reason)`; `current_test` =
`(name, class)` + subTest details) into `U3K-RESULT <token> {json}` lines; tests that are in no
list are `passed`. unittest times nothing: `duration` is the class's time averaged over its
tests. `U3K-SUMMARY <token> {json}` ends the run, `U3K-FATAL <token> <text>` when `unittest` /
`json` are missing. Every marker starts a line (the runner writes `\n` first) and carries the
per-run random token (`--token`, `Request.token` fixes it in tests); the parser takes only
such lines, so output that merely looks like a marker is plain text (empty plain lines are
dropped for that reason). Exit code 1 when a test failed or errored. Arguments: `--token`,
`--path <folder>` (repeatable, put in front of `sys.path` in the order given: the sync root, its
`lib/`, the tools `lib/`), then the files. A file that cannot be imported is one `error` result
named after the module. The upstream API surface was taken from the micropython-lib source
(manifest 0.11.0) as described to us; the CPython test uses a stand-in with those shapes
(`tests/fixtures/mpy_unix/fake_mp_unittest/`). The result shapes follow micropython-lib's
unittest (checked 2026-12-31): entries are `(current_test, text)`; `current_test` is
`(name, <class object>)` outside a subTest and `(name, "(Suite.Name)")` plus `" [msg]"` /
`" (k=v)"` extras inside one (the stand-in and `test_the_stand_in_has_the_shapes_...` pin them).
The runner clips `message` (2000 chars) and the traceback (6000: header + the **end**, long lines
to 500) before `json.dumps`, so a result line stays far below the host's 64 KB line cap;
`resolve_result` clips the same way. The test files are passed in a file (`--files`,
`<tools>/files-<token>.txt`, removed after the run), not on the command line. unittest's own
`name (Class) ... ok` lines are stripped from the plain output (`strip_chatter`, display only):
each test is shown once, as the editor's result line.

**Limits.** `Request.timeout` (`micropython.test_timeout_s`) stops the run and sets
`RunReport.fatal`; output is read by `_merged` with a line cap (64 KB, rest of the line
dropped), a bounded queue and a total cap (16 MB, `OutputLimit`); `RunParser` keeps the last
2000 plain lines (`RunReport.dropped` counts the rest); the pane's pending text is capped like
the coverage run's. The JUnit write is best effort (a warning in the pane). `docker run` has
`--pull never`; an image name that starts with `-` or has blanks is refused. The sync root and
test files must be inside the project. The command route needs POSIX paths (Linux / macOS /
`wsl -e`); the unittest cache has a `.complete` marker so a partial download is repaired.

**Record contract** (what `MpyTestResult.to_json()` and the JUnit file carry; do not rename):
`id` (`module.Class.test`), `file` (local path; the container path when unmapped), `line`
(1-based failing line, 0 unknown), `outcome` (`passed` | `failed` | `error` | `skipped`),
`message` (`AssertionError: 3 != 4`, a skip reason), `duration` (seconds). The runner's own line
also has `traceback` (board-style text); the host picks `file` / `line` from the **innermost
frame that maps into the project** (frames of `unittest` live in the tools folder: skipped).
JUnit: one `testsuite` `micropython-unix`, `classname` = id without its last part, `name` = the
last part, `file`, `line`, `time`, `failure` / `error` / `skipped` children - written to
`<project>/.untitled/local/mpy-tests.xml` for the later pytest explorer.

**Routes** (`core/mpy_unix.py`, pure). `container_layout` + `docker_run_args`: `docker run --rm
--name u3k-mpy-<id> --network none --cap-drop ALL --security-opt no-new-privileges --read-only
--tmpfs /tmp --mount type=bind,...,readonly` (project at `/proj`, a sync root outside the project
at `/sync`, the tools folder at `/u3k`), `-w <sync root>`, `--entrypoint micropython <image>
/u3k/unix_runner.py --path ... files`; `--platform linux/amd64` on arm64 hosts. The docker CLI
is `configured_cli(...)` (`DockerCli`), so a project inside WSL uses the distribution's docker
and `core.docker.cli_path` spells the mounts. `command_layout` + `command_argv`: the program
words of `micropython.unix_command`; for `wsl` / `wsl.exe` drive paths become `/mnt/<drive>/...`
(a UNC / WSL project is refused: use docker). Container paths map back through
`DevicePathMapper(project, "/proj")`.

**Tools folder** `<user cache>/mpy-unix/`: `unix_runner.py` (rewritten when it differs) and
`lib/unittest/` fetched by `Mip.fetch_to("unittest", ...)` (host-side mip code: https only, hash
and path checks, `.py` files, nothing recorded in a project). The download is the only network
use and happens on a run; the container itself has none.

**Rules.** The image is never pulled by `run_tests`: `ImageMissing` goes to the UI, which asks and
calls `pull_image`; tests never pull. Cancelling the awaiting task kills the process tree and
`docker kill <name>`. The three program settings are machine scope and are not read from the
project.json `micropython` object (`settings_from`). The sync root is read in one place
(`UnitTestsController._work`: `settings.local_root(root)`).

**UI.** `bridge.unit_tests()` -> `UnitTestsController`: trust question, Debug Console output
(refused while a debug session owns the console), Problems rows in `bridge.pins.store` under
the server key `micropython-tests` (cleared when the next run starts), the image question
(`dialogs.confirm`), status text. Commands: `micropython.run_tests`, `run_test_file`,
`cancel_tests`.

Tests: `tests/core/test_mpy_unittest.py` (recorded output in `tests/fixtures/mpy_unix/`),
`tests/core/test_mpy_unix.py`, `tests/services/micropython/test_unix_runner.py` (the runner under
CPython with a `sys.print_exception` shim), `test_unix_tests_service.py` (fake docker, fake
package site), `tests/ui/test_micropython_tests_ui.py` (GUI scenarios). No test needs Docker,
MicroPython or the network. **Not verified against a real interpreter / image**: the exact
`unittest` API surface of micropython-lib versions (the runner uses only `TestCase`, `SkipTest`,
`setUp` / `tearDown` / `setUpClass` / `tearDownClass` and the `__unittest_expecting_failure__`
attribute) and the image's entrypoint (`--entrypoint micropython` is passed explicitly).

## Mount a folder (`services/micropython/mount.py`; wx-free)

The board side is **mpremote's own hook** (`mpremote.transport_serial.fs_hook_code`, command
numbers `fs_hook_cmds`, mount point `SerialTransport.fs_hook_mount` = `/remote`), read from the
installed package at runtime by `hook_protocol()`; nothing is copied into our tree (mpremote is
MIT, already a dependency, listed in `THIRD-PARTY-NOTICES.md`). `tests/services/micropython/
test_mpy_mount.py::test_pin_the_protocol_we_rely_on` fails when a newer mpremote changes the
numbers, the mount point or the shape of the hook. What is ours is the host side,
`MountServer`: the board writes `0x18` + a command byte into stdout, the host answers `0x18`,
then parameters and replies follow (all little endian).

**Reader demultiplexing.** `RawRepl.mount` holds the server; `RawRepl.fill` (the one byte-level
read) passes every chunk through `MountServer.filter`, which answers requests on the spot
(blocking on the device thread, the board waits; a request split over reads is completed with
`link.read_some`, a silent board is abandoned after 2 s) and returns the rest: program output for
the REPL, Run and the taps. The filter is off inside `RawRepl.send` (the raw-paste window bytes
are not requests) and the buffer is filtered once afterwards (a program may already have asked
for a file). Because answering happens on the device thread, a Ctrl+C write never lands in the
middle of a request. The hook switches interrupts off during a request, so a board that only
reads never sees Ctrl+C: while the host interrupts (`follow`, `enter`) the server answers new
requests with EIO (`interrupting`; fd requests get no answer, so the board's own 1 s timeout
raises) until the program is gone. `repl_write` of a Ctrl+C sets it for the REPL too.
Resets the session did not perform are found in the REPL output (`_check_reset`): "soft reboot"
→ mount again, a bare banner → look for `RemoteFS` and drop the mount when it is gone. A clean
disconnect unmounts; `_install_mount` unmounts first; `ops.walk` / `listdir` / `remove` always skip
the mount point.

**Session.** `DeviceSession.mount(root, writable)` (raw REPL): installs the hook unless
`RemoteFS` is already in the globals, sets `repl.mount`, runs `__mount()` (mounts at `/remote` and
`chdir`s into it). `unmount()` does `chdir('/')` + `os.umount`. A soft reset forgets the hook:
`_enter_raw(soft_reset=True)` and the Ctrl+D path of `soft_reset` call `_remount`; a hard reset
or teardown calls `_drop_mount`. `MountStateEvent` reports every change; `ops.walk(skip=)` and
`listdir` hide the mount point. Refused for `ws://` ports and links with `supports_mount=False`
(the WebREPL link of MP6 must set it).

**Safety.** Paths with `..` are refused; Windows device names and `:` in a name are refused;
the deny list (`DENY_NAMES` at any depth, the secrets file, the sync's `IgnoreRules`) answers ENOENT
(read) / EPERM (write) and is left out of listings; only regular files are opened (checked with
`stat` before and `fstat` after `open`); text-mode reads end on a character boundary
(`complete_prefix`); listing types come from `lstat`; a writable mount takes 64 MiB in total; ignore files (`IGNORE_FILES`) are read-only and folders
cannot be renamed (path-based denies would be bypassed); listings judge entries by the realpath too; the resolved path (`realpath`: symlinks, junctions) must
stay inside the resolved root; read-only refuses open-for-write, remove, rename, mkdir, rmdir with
EROFS; the root itself cannot be removed or renamed; caps: 16 MiB per file, 1024 path characters,
32 open files. The UI side (`bridge.mount` / `unmount`, status field `mount`, context key
`micropython_mounted`) mounts the active target's `local_root`; `micropython.mount_writable` is a
machine-scope setting.

**Tests.** `tests/mount_device.py` plays the board in protocol unit tests; the session tests
(`test_mpy_mount_session.py`) run the real hook on the fake board (CPython executes it; the fake
gained `os.mount`, `select.poll`, `stdin.buffer.readinto` and imports through mounts), GUI:
`tests/ui/test_micropython_mount_ui.py`. Only a real board can show the timing over a UART, the
USB CDC buffering and the real `os.mount` of each port.

## Board secrets (`core/mpy_secrets.py`, `core/mpy_secret_scan.py`, `services/micropython/secrets.py`)

**Pure.** `core/mpy_secrets.py`: `check_name` (Python identifier, ASCII, not a keyword),
`scope(project_root, target)` (12 hex of SHA-256 over the normalised folder + `\0` + target
name: the store shows no path, every project / target has its own set), `key(scope, name)` =
`<scope>:<NAME>`, `generate(values)` (`NAME = repr(value)` lines, sorted, LF, UTF-8),
`mask`, `valid_device_file`. `core/mpy_secret_scan.py`: `scan_text(text)` -> `SecretHit`s from
the `ast`: `Assign` / `AnnAssign` targets (Name, Attribute, a string subscript) and keyword
arguments whose name contains one of `WORDS` and whose value is a non-empty `str` constant;
per-line `# mpy: allow-secret` (any line of the statement); columns converted from UTF-8 byte
offsets to characters; a file that does not parse gives no hits.

**Store.** `BoardSecrets(SecretService, project_root, target_name)` reuses the plugin secrets
service (`services/secrets.py`, constructed by `make_board_service` with
`name_factory=core.mpy_secrets.board_secret_name` and `memory_fallback=False`) under the one
pseudo-plugin `board`: **its own store namespace** (`BoardSecretName`: Windows
`untitled3000/board/<key>`, macOS service `untitled3000.board`, libsecret `plugin=@board`) and
**its own index file** `board-secrets.json` - not the plugins' `plugin-secrets.json`, so
*Forget Saved Secrets* and the uninstall offer never see them, and no plugin-style "kept in
memory" warning exists (`on_unavailable` is None). Limits and `SecretStoreError` hygiene are
those of `core/secrets_naming.py`; `names()` filters the index by scope, so nothing is kept
in the project. The one service of the app is created by `DeviceBridge._board_service()` on the
GUI thread (`app.board_secret_service`). It is built with `strict_index=True`: a failed index
write raises (a value stored just before is rolled back), an index file that exists but does
not parse is reported by `index_error()` and never quarantined or overwritten, and
`remember=False` is a `ValueError`. Blocking: call from a worker. Never "memory only": `set` / `delete`
raise `SecretStoreError` when `probe()` says the store is unusable (`edit_secrets` shows the
reason). `read()` -> `SecretRead(values, unreadable, unavailable)` does not touch the store when the
index has no name for the scope (a project without secrets never prompts the keychain); a
failed / missing read is listed in `unreadable`. `generated_file(rel)` -> `Generated(file,
note)`: `file` is a `GeneratedFile` (`core/mpy_sync.py`; `data` has `repr=False`) or None with
no secrets, and None with a `note` ("N of M secrets could not be read ...") when anything is
unreadable - never a partial file; the bridge then also sets `protect`. An invalid
`secrets_file` (`valid_device_file`: relative, `/`, `.py`, no `..` / `:`) writes nothing, adds a
note and protects `normalize_device_file(raw)`. `apply()` tries every change and returns the
failures per name.

**Sync.** `DeviceSession.plan_sync(generated=, protect=, scan_secrets=)`: a local file of the
same name is dropped from the listing before compiling (note in `SyncPlan.notes`), then a
`LocalFile(data=..., generated=label)` is added (hash precomputed, so the plan compares by
content like any file); `make_plan` turns it into a `SyncItem` with `local_path=None`, `data`
and `generated` (label shown by `SyncDialog`); `apply_sync` writes `item.data`. `protect` =
the secrets file when there are no secrets: never deleted (`is_excluded`). `scan_secrets`
fills `SyncPlan.secret_files` + notes via `secrets.scan_files` (the `.py` files of the sync
root, sources before compiling). `make_plan` gives a generated item the same `DIR_ON_DEVICE` / `FILE_ON_DEVICE` conflict checks
as any file. `filter_plan` keeps the data. The values appear only in
`SyncItem.data` / `GeneratedFile.data` (excluded from repr) and on the board.

**UI.** `DeviceBridge.edit_secrets` (`micropython.edit_secrets`; `dialogs.SecretsDialog`,
`dialogs.edit_secrets`, `dialogs.ask_secret`): loads in the background, applies the changes in
the background. `_publish_secret_warnings` writes WARNINGs (source `micropython`, server key
`micropython-secrets`) into `bridge.pins.store` after each plan (files that are clean lose
theirs; they are also cleared at the start of every sync, so a failed or cancelled plan leaves
none, and by `refresh_board` when the project or target changed). `DeviceBridge.download` asks
(`dialogs.confirm`) when the target is inside the project and the board path is the target's
secrets file; `edit_remote` refuses it (`_is_secrets_path`; only the **active** target's file
is known). The scan (`scan_files`, utf-8-sig; unparsable / oversize files become plan notes)
runs at sync only, not on typing. The dialog returns `SecretsEdit(changes, forget_all)`.

Tests: `tests/core/test_mpy_secrets.py`, `tests/services/micropython/test_mpy_board_secrets.py`
(fake store + fake board: nothing lands in the project, no value in log records / reprs),
`tests/ui/test_micropython_secrets_ui.py` (GUI scenarios).
