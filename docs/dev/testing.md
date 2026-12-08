# Testing and benchmarks

| Kind | Where | Notes |
|---|---|---|
| Unit (no wx) | `tests/core/` | pure logic; fast; write tricky logic test-first |
| Test vectors | `tests/vectors/<area>/<name>.json` | language-neutral JSON test cases for pure logic (fuzzy, jsonc, keymap, when, selection, semver, ignore, positions, textpos, plugin manifests, find, settings, diff rows): plain data any tool or language can run (the Python suite runs them through `test_vectors.py`); schema, units and loader: [`tests/vectors/README.md`](../../tests/vectors/README.md) — new / changed pure-logic behaviour gets vectors in the same commit |
| Architecture guard | `tests/test_no_wx.py` | imports every `core`/`services` module with wx blocked |
| API purity guard | `tests/test_api_purity.py` | the plugin API stays dependency-free and self-contained: `api/**` and `core/disposable.py` (plus the package `__init__`s on the way) import only the standard library and each other — every import read with `ast`, nested and relative ones included |
| GUI smoke | `tests/ui/test_smoke.py` | real `MainFrame` via the `u3k` fixture (isolated `U3K_HOME`) |
| Browser guard | `tests/test_external_guard.py` | only `ui/external.py` calls `wx.LaunchDefaultBrowser`; everything else uses `open_external` (http / https / mailto) |
| Workflow guard | `tests/test_workflows.py` | only the three allowed workflows, `contents: read` by default, no `pull_request_target` / secrets, every action pinned to one SHA; the facts kept in several files agree (uv + Python versions, Linux build packages, the wxPython cache key, the WebView2 check inline in `release.yml`) |
| Docs guard | `tests/ui/test_docs.py` | commands/settings/context keys documented; generated docs current |
| Manual e2e | `tests/manual/*.py` | real OS input (needs a focused window); run by hand |
| Doc screenshots | `tools/gen_screenshots.py` | regenerates `docs/user/images/`; run by hand ([screenshots](screenshots.md)) |
| Benchmarks | `bench/*.py` | print measured values vs budgets; exit code 2 when over budget; `bench/run_ci.py` runs them all (below) |

## Running the tests

| Command | Runs |
|---|---|
| `uv run pytest` | the logic tests only (`addopts = "-m 'not gui'"` in `pyproject.toml`): no window opens |
| `uv run pytest -m gui` | only the GUI tests, on purpose — with quiet windows (below) |
| `uv run pytest -m "gui or not gui"` | everything, as CI does (`-m ""` works too, but PowerShell 5.1 drops an empty argument) |

A `-m` on the command line replaces the default one, so a single GUI test needs it too:
`uv run pytest -m gui tests/ui/test_smoke.py::test_menu_items_register_no_accelerators`.

**The `gui` marker** is set at collection (`tests/conftest.py`) on every test that uses the
`wx_app` or `u3k` fixture, directly or through another fixture (`item.fixturenames` is the
whole closure). A test that opens wx windows some other way would need `@pytest.mark.gui`
by hand (none does today). Pure tests under `tests/ui/` — models, fakes, wx constants —
stay logic tests. Collecting (`--collect-only`) imports wx but never creates a `wx.App`.

**Quiet windows** (`U3K_TEST_QUIET_WINDOWS`: `1` is the default on Windows and macOS, `0` on
Linux):
the windows the fixtures open (`u3k`, `new_window`, `show()` in `tests/ui/conftest.py`) are

- moved below every display, at the primary display's left edge (the size stays; the DPI
  stays the primary display's);
- kept off the taskbar and out of Alt+Tab: Windows `platform.hide_from_taskbar` (a hidden
  owner window, the trick wx uses for `FRAME_NO_TASKBAR`, which wx applies only at
  creation); elsewhere wx's `FRAME_NO_TASKBAR` style;
- shown with `ShowWithoutActivating()`, so they don't take the focus from what you work in.

Child windows follow their main frame (the quick panel and floating panes are owned by it
and placed relative to it); the dialogs the code under test asks are answered by the
`answers` fakes and never shown. What can still appear: the two small frames of
`tests/ui/test_capture.py` (Windows; they keep their position, the popup menu test compares
screen coordinates) and the native popup menu that test opens; a completion popup is
clamped to a display horizontally but stays below it. `U3K_TEST_QUIET_WINDOWS=0` shows
everything as the editor would (to watch a test). On Linux quiet windows are opt-in: on a
bare X server (Xvfb) an off-screen window gets no Expose events and never paints. On macOS
they are the default because a plain `Show()` activates the window there: a floating window
opened by a test would become the active editor area, which the area tests do not expect
(Cocoa may keep the window on a display instead of below it; it is still not activated).

A test that really needs window activation (the OS focus, not just `SetFocus` inside the
window) is marked `gui_focus` — its windows are shown normally and may take the focus —
with a comment saying why. `SetFocus` / `FindFocus` are expected to work inside the test
process without the window taking the desktop's focus, and the Windows CI job runs every
GUI test with quiet windows to show it. On macOS they do not: `wx.Window.FindFocus` reads
the *key* window's first responder, and a quiet window is never the key window, so it
answers `None`. A test that asserts `FindFocus` is therefore marked
`gui_focus(platforms=("darwin",))`: shown normally on macOS only, quiet everywhere else.

**Memory cap** (`U3K_TEST_MEMORY_LIMIT_GB`, default `16`; `0` / `off` disables it): on
Windows every pytest process puts itself into a Job Object at start (`tests/_memory_guard.py`,
imported by `tests/conftest.py`): each process of the job — pytest and every program it
starts — may commit at most that much, the whole job twice that. Above it an allocation
fails, so a runaway test ends with `MemoryError` instead of exhausting the machine (a test
feeding an unbounded range into a loop once reached 150 GB and crashed a workstation). The
pytest header shows the cap. Not set on Linux / macOS (`RLIMIT_AS` would break WebKit, which
reserves a huge address range up front). Benchmarks (`bench/`) and scripts run outside
pytest are not capped — never run them unattended with untested inputs.

**`needs_webview`**: the test needs a web view runtime (WebView2 / WebKitGTK / WKWebView);
it is skipped without one, and is an error instead when `U3K_TEST_REQUIRE_WEBVIEW=1` (CI).

## CI

`.github/workflows/tests.yml`, on GitHub's standard runners (free for the public repository):

| job | runner | when | runs |
|---|---|---|---|
| Lint | `windows-latest` | push of a branch, pull request | `ruff check .`, `ruff format --check .`, `basedpyright` |
| Windows | `windows-latest` | push of a branch, pull request | `pytest -m "gui or not gui"` (quiet windows), WebView2 ensured, ripgrep = the release's pinned build (`bundle_tools.py --fetch-rg`) |
| Linux | `ubuntu-22.04` | push of a branch, pull request | `pytest -m "not gui"` (with `U3K_REAL_SECRETS=require`: the plugin secrets against gnome-keyring, unlocked in the job's D-Bus session), then `-m gui` **one process per test file** (`.github/scripts/gui-tests-per-file.sh`), each under `dbus-run-session -- xvfb-run -a` |
| Benchmarks | `windows-latest` | push of a branch, pull request | `bench/run_ci.py` with budgets × 2, report only ([below](#benchmarks-on-ci)) |
| macOS | `macos-latest` | push of a tag `v*`, or *Run workflow* with "macOS" ticked | `pytest -m "not gui"`, then `-m gui` one process per test file (the same script) |

All jobs can also be started by hand (*Actions → Tests → Run workflow*). A native crash
(SIGSEGV) kills the whole pytest process and the report of every test after it, so on
Linux each GUI test file runs in its own process; the job's summary names the files that
failed with their exit code (139 = SIGSEGV). (Such a crash came from web views: a page
message that arrived after its view was destroyed — fixed by removing the script handler
first, `ui/preview.py` `add_script_handler`.) The Windows runner starts at 1024x768; the job sets
1920x1080 (Windows clamps a window to the display, and the status bar tests need a frame
wider than 1024 px). Linux builds
wxPython from its sdist (no Linux wheels on PyPI) as the release builds do; the built wheel
is kept in the Actions cache under a key of the wxPython version (from `uv.lock`), the
Python version and the uv version, so only a change of one of them builds it again (tens of
minutes on the runner's 4 cores). The cache is saved right after `uv sync`, before the
tests, so a red test run keeps it — and only by a push to `main` (`U3K_SAVE_CACHE`): the
release builds restore it, so only `main`'s code may write it; `setup-uv`'s caches likewise
(a push to `main` or of a tag). A branch or pull request restores `main`'s caches and saves
nothing, so a branch that changes wxPython builds it on each run until it is merged. macOS runs only on release tags because its runners are
slower and limited to five at a time; it does not hold the release back (`release.yml`
builds the tag independently), so check its result next to the release run. Every test job
sets `U3K_HOME` to a temp folder (the fixtures do anyway), `-o faulthandler_timeout=600
-o faulthandler_exit_on_timeout=true` (a test hanging for 10 minutes prints every thread's
traceback and ends its pytest process — on Linux and macOS the GUI tests run one process
per file, so only that file is lost) and `-ra` (every skip with its reason in the log); each
test step also has its own timeout, a few times its usual length, for a hang outside a
test. A new
run on the same branch cancels the older one. A pull request from a branch of this
repository runs no job of its own (they all show *skipped*): the push of the branch runs
them, so they do not run twice; a pull request from a fork runs them all. Pull requests from first-time contributors
run only after a maintainer approves the workflow run in the Actions tab.

### Benchmarks on CI

The *Benchmarks* job runs `uv run python bench/run_ci.py` on a fresh `windows-latest`
runner with `U3K_BENCH_FACTOR=2` (every budget doubled: the runners are shared, slower than
a desktop and noisy). It is **report only** for now: the table goes to the run's summary
page, each value over its doubled budget becomes a warning annotation, the raw values are
kept as the `bench-results` artifact (30 days), and the job has `continue-on-error: true`,
so it never turns a run red. Compare the table between runs before blaming a change: one
slow run on a shared runner means little.

**Turning a gate on**, once a value has been stable for a while: in `tests.yml`, job
`bench`, put its id into `U3K_BENCH_GATE` (comma-separated `label/metric` as the table
prints them, `fnmatch` patterns allowed, e.g.
`U3K_BENCH_GATE: "startup/startup_to_idle_ms,keystroke-*/keystroke_p95_ms"`) and remove
`continue-on-error: true` from the job, so a gated value over budget fails it. Adjust
`U3K_BENCH_FACTOR` rather than the budgets in the scripts when the runners are the problem.

The release builds check the built app's start as well (`packaging/build_windows.ps1`,
`smoke_windows.ps1`, `build_macos.sh`): its `--bench-startup` must report a first idle
within `U3K_STARTUP_LIMIT_MS` (default 4500 ms, three times the budget: a cold, freshly
built app on a CI runner; ~0.6-0.75 s measured for 0.5.0), or the build fails. The
AppImage is not timed: on the runner it unpacks itself on every start.

## GUI test tips

- `u3k` fixture = a shown (quiet) `MainFrame` with built-in commands; `pump(lambda: cond)` runs the
  event loop until `cond()` (background results arrive via the dispatcher).
- Keyboard focus is unreliable in tests (the window may not be in the foreground) —
  monkeypatch `frame.context_keys` to force `editor_focus` (see `_editor_focused`), or call
  commands directly with `frame.run_command(...)`.
- Window **activation** is not the test's either: the quick panel closes when it is
  deactivated and the focus is elsewhere, and under load a late activation (the new main
  frame's own) can close it at a random point. Don't `pump` for state that is set
  synchronously (`palette.IsShown()` right after a command) — `pump` dispatches pending
  events before it checks — and when a test needs the panel to stay open, neutralise
  `QuickPanel._maybe_dismiss` (see `tests/ui/test_folder_picker.py`).
- Background results that a test wants to arrive *late* come from a gated fake (a
  `threading.Event` the fake waits on in an executor), released by the test, then
  `pump(until the result was handled)` — never a fixed `pump(lambda: False, timeout=…)`.
- Feed synthetic key events with `wx.KeyEvent(wx.wxEVT_CHAR_HOOK)` +
  `frame._on_char_hook(evt)` to test routing; real typing (incl. AltGr) only in
  `tests/manual/keys_typing.py`.
- Write test files with `write_bytes` when line endings matter (`write_text` converts `\n` to
  CRLF on Windows).
- Mark views clean (`view.SetSavePoint()`) at the end so closing doesn't prompt.
- Answer modal questions with the `answers` fixture (`Answers` in `tests/ui/conftest.py`
  monkeypatches `ui/dialogs.py`); the `trash` fixture replaces `send2trash.send2trash` with
  a recorder so tests never fill the real Recycle Bin. Inline tree edits: `sidebar.end_label_edit(text)` (None =
  Esc) closes the native label editor as a user would.

## Performance budgets

| Budget | Script | Target |
|---|---|---|
| Cold start → first idle (README, empty home) | `bench/startup.py` | < 1.5 s |
| Restored session: a generated project (~100 files, git) with 30 tabs and expanded folders → the active tab editable (`editable_ms`) and first idle | `bench/startup.py 3 --session 30` | < 1.5 s each |
| Keystroke → paint (1 MB / 5 MB file): lines typed through the editor's real key path (`EVT_CHAR_HOOK` key bindings → `EVT_KEY_DOWN` → `EVT_CHAR`) with the main loop and its timers running, a pause after each line; also prints the longest GUI stall (`gui_stall_ms`, typing and pauses) | `bench/keystroke.py [MB]` | p95 < 16 ms; stall < 100 ms (reported, not in the exit code) |
| Goto Anything per keystroke (50k files) | `bench/goto_anything.py` | < 50 ms |
| Project switch (warm) | `bench/project_switch.py` | < 200 ms |
| Replace All / Undo / Redo of 10 000 replacements (also prints 100 000) | `bench/replace_all.py [N ...]` | < 1 s each |
| Find panel search as you type (2 MB file); Enter on a runaway regex; Find in Files parsing of a minified line | `bench/find_search.py` | < 150 ms; < 1.5 s |
| `python_outline` of 5000 lines; Symbol Matcher cold match over 5000 symbols | `bench/lsp_models.py` | < 50 ms; < 10 ms |
| Reload line map (1 MB / 5 MB, many repeated lines); LSP conversion of 1000 positions on a 500 000-character line; Python outline (printed only) | `bench/big_files.py` | < 100 ms / < 500 ms; < 100 ms |
| Small hot paths without a window: undo journal step of 20 000 inserts; diagnostics counts during a 2000-file publish; 300 deleted folders out of a 100 000-file index | `bench/hot_paths.py [name ...]` | per case (printed) |

Every script prints its own lines (above) and, when `U3K_BENCH_RESULTS` names a file,
appends one JSON line per measured value to it (`bench/_results.py`: label, metric, value,
budget). **`uv run python bench/run_ci.py`** runs them all, one process each (the list is
its `SUITE`), and prints one table of every value against its budget:

```
uv run python bench/run_ci.py [--factor F] [--gate IDS] [--only LABELS] [--json FILE]
```

- `--factor` (env `U3K_BENCH_FACTOR`) multiplies every budget: shared CI runners are slower
  and far noisier than a desktop;
- `--gate` (env `U3K_BENCH_GATE`) lists the values that fail the run (exit code 1) when over
  their scaled budget: comma-separated ids `label/metric` as the table prints them, with
  `fnmatch` patterns (`startup/*`, `keystroke-*/keystroke_p95_ms`) or `all`. Everything
  else over budget is only reported (a `::warning` annotation on GitHub), and so is a
  benchmark that crashes, times out or records nothing — unless one of its ids is gated;
- `--only startup,keystroke-1mb` runs a subset; `--json FILE` keeps the raw results.

## Architecture guards

Static tests over the AST of `src/untitled3000` (they see function-level and `TYPE_CHECKING`
imports too):

- `tests/test_no_wx.py` — no `wx` import in `core/`, `services/`, `api/`, `platform/`; `core/`
  never imports `services/` or `ui/`; OS-specific modules (`ctypes`, `winreg`, `msvcrt`,
  `fcntl`, `termios`, `win32*`, …) only inside `platform/` (one allow-listed file with its
  reason: the stand-alone plugin backend runtime);
- `tests/test_no_raw_callafter.py` — no raw `wx.CallAfter` / `wx.CallLater` without a
  `# raw wx.CallAfter: <reason>` comment (see `threading.md`).
