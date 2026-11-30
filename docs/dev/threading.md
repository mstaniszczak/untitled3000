# Threading and the async bridge

- **GUI thread** — wx main loop: widgets, Scintilla, command execution.
- **Async thread** (`AsyncRuntime`, `core/async_bridge.py`) — one asyncio loop for I/O,
  subprocesses (later LSP/DAP/git), directory listing, search. Blocking calls go to its
  default executor (thread pool).
- **Never** block the GUI thread with file/network I/O or subprocesses — WSL and network paths
  can take seconds.

## Running work in the background

```python
from untitled3000.core.async_bridge import run_async

async def work() -> Result:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, blocking_function, arg)   # or real async I/O

def done(result: Result) -> None:      # runs on the GUI thread
    if not self:                       # the window/view may have been closed meanwhile
        return
    ...

def failed(exc: BaseException) -> None:  # GUI thread; omit → error is logged
    self.app.show_error(str(exc))

run_async(app.runtime, app.dispatcher, work(), on_done=done, on_error=failed)
```

`run_async` returns a `concurrent.futures.Future`; `cancel()` it to drop a stale request
(cancellation is silent — no callback). For "only the newest result matters" situations
(e.g. re-listing the same folder), keep a generation counter like `Sidebar._pending`.

## Dispatcher

`app.dispatcher` (`WxDispatcher`) moves callbacks to the GUI thread:

- `post(fn)` — FIFO, safe from any thread. Bursts are **coalesced** into one wake-up and
  drained in **≤ 6 ms slices** so floods of results never freeze the UI (spike S4).
- `post_latest(key, fn)` — keeps only the newest pending callback per key (diagnostics,
  blame…).
- `call_later(seconds, fn)` — GUI-thread timer (used for debouncing via the event bus).

Feature code must not call `wx.CallAfter` directly for background results — use the
dispatcher (it can be replaced by `ManualDispatcher` in tests).

`run_pending()` (`WxDispatcher` and `ManualDispatcher`) drains the queue right away. It is
for the rare code that must wait for a background result *before returning* — a save
while closing waits for the plugins' save participants (`MainFrame._run_participants_blocking`,
bounded by `plugins.save_close_budget_ms`, with a `wx.WindowDisabler` so no user input
arrives meanwhile). Everything else returns to the event loop and continues in a callback.

## Startup (skeleton first, progressive fill)

The window must be usable before anything slow finishes — on `\\wsl.localhost` every stat
or read is a 9P round trip (milliseconds), and a big project has many of them. The order:

1. `MainFrame` (menus, panes, status bar — no file access), `Show()`.
2. `workspace.load(root)`: the session file (local data folder) → `open_folder(root,
   restore=False)` shows the project *name* at once and starts `ui/project_open.py`
   (project.json + ignore rules in the executor) → `restore()` adds a placeholder per tab in
   one `Freeze()/Thaw()` batch (`docs/dev/sessions.md`). No file-system call on the GUI
   thread (guarded by `tests/ui/test_lazy_tabs.py`). **First paint.**
3. The active tab is read in the executor and built (trace mark `active_tab_editable`);
   minimap and outline follow it one dispatcher turn later, so do a Markdown tab's bar and
   the LSP attach of a restored tab (the first attach imports the LSP UI, ~60 ms); an
   `EditorPage` builds its conflict bar only when a conflict is shown.
4. In parallel, once project.json is in: settings layer, project index (rg lookup and the
   build in the background), file tree (root listing, then the remembered expanded folders,
   each listed off the GUI thread), git (`hub.locate` → status, async).
5. After the active tab: hot-exit buffers (one per dispatcher turn), the existence check of
   the other placeholders; language servers start for the active tab's language (spawn on
   the loop thread).

Every GUI-thread step is one dispatcher callback; `DispatchQueue` time-slices them, so the
window repaints and takes input between steps instead of freezing for the whole restore.

**Measuring:** `uv run python bench/startup.py [runs] [--project P --tabs N --expand DIRS
--with FILES --linger MS --stacks]` prints the trace of `core/startup_trace.py` per run:
marks (`first_paint`, `active_tab_editable`, `project_ready`, `tree_root_listed`,
`index_built`, `git_first_status`, `lsp_<state>_<server>`, `first_idle`), accumulated spans
and the longest GUI stalls (gaps of a 10 ms heartbeat timer). `--stacks`
(`U3K_TRACE_STACKS=1`) samples every thread's stack once per stall > 150 ms, which is how
the stalls below were found:

- **Many eager editors.** With 15 restored tabs built at start, the GUI thread was busy
  for seconds after the first idle in stalls of 100-700 ms; most samples show it in native
  code (`MainLoop`, no Python frame). One contributor is Scintilla idle styling
  (`STC_IDLESTYLING_ALL`): wx sends idle events to *all* windows, hidden pages too, and
  each editor styles up to ~20 ms of its document per idle event — an A/B with idle styling
  off cut the longest stall from 451 to 249 ms and the total by ~20 %, so it is not the only
  one (repaints and per-tab callbacks of 15 editors). Lazy tabs remove the whole class:
  after the change no stall over ~150 ms remains on the same project.
- The Outline's kind badges (35 `MemoryDC`s, 60-90 ms → one strip, ~1 ms), the minimap
  re-applying all styles on every tab switch (now only when theme / font / syntax change),
  the first Markdown bar and every tab's conflict bar (buttons + tooltips, the first ones
  of the process cost ~40-60 ms — deferred / built on demand).
- The heartbeat starts with the main loop; `__main__` seeds it right after `Show()`
  (`trace.tick(seed=True)`), and the gap to the first real tick is reported as the span
  `startup_busy` (mark `first_heartbeat`), not as a stall: timer messages only arrive once
  the startup callbacks have drained, while paint and input are handled between them, so
  the gap overstates the unresponsive time — the startup spans (`restore_sync`,
  `project_ready`, `lazy_tab_build`) are the real GUI-thread blocks.
- Not a stall: `ui/lsp/hub.warm_up` (imports the LSP stack in a worker 1 s after start,
  50-150 ms in the worker; the GIL is released between bytecodes, so the GUI thread only
  slows down slightly — no single gap > 100 ms in the traces).

## Event bus

`app.bus.on(EventType, handler, debounce=0.2)` / `app.bus.emit(event)`; handlers run on the
emitting thread (GUI for editor events), exceptions are isolated and reported. Events are
frozen dataclasses in `core/events.py`.

## Testing async code

`tests/core/test_async_bridge.py` shows the patterns: a real `AsyncRuntime` fixture +
`ManualDispatcher` (`run_pending()`, `advance(seconds)`) for deterministic delivery; in GUI
tests use `tests/ui/conftest.py::pump(condition)` to spin the wx loop until a background
result has arrived.
