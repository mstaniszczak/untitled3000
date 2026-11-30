# Writing plugins (plugin API v1)

A plugin is a folder with a `plugin.json` manifest and Python code that imports only the
standard library and **`untitled3000.api`**. It runs inside the editor's process with the
editor's rights (no sandbox), on the editor's own **Python 3.15** — the same interpreter in
the installed editor and when running from source; a user's project Python does not matter.
Users install it from a git repository ([Plugins](../user/plugins.md)); the editor's own
built-in plugins (`src/untitled3000/plugins/`) are written the same way — `line_tools` is a
complete example.

Python 3.15 runs in UTF-8 mode: `open()` / `Path.read_text()` without `encoding=` use UTF-8
on every OS (pass `encoding=` anyway; `locale.getencoding()` still names the ANSI code page).

Design: [ARCHITECTURE.md §10](../../ARCHITECTURE.md). Code: `src/untitled3000/api/`
(the contract), `ui/plugins/host.py` (loading, activation, isolation),
`ui/plugins/wx_api.py` (the API implementation), `ui/plugins/decor.py` (decorations),
`ui/plugins/save_run.py` + `core/save_participants.py` + `core/minimal_edit.py` (save
participants),
`services/plugin_manager.py` + `ui/plugins/manager.py` (install / update),
`core/plugin_manifest.py`, `core/plugin_store.py`, `core/plugin_source.py` (install spec,
per-plugin tags), `core/semver.py`,
`core/plugin_imports.py`.

## A minimal plugin

```
hello/
  plugin.json
  main.py
```

`plugin.json`:

```jsonc
{
  "name": "hello",
  "version": "1.0.0",
  "display_name": "Hello",
  "description": "Says hello.",
  "entry": "main:activate",
  "min_editor_version": "0.0.1",
  "contributes": {
    "commands": [
      { "id": "hello.say_hello", "title": "Hello: Say Hello",
        "description": "Show a greeting in the status bar." }
    ],
    "settings": {
      "greeting": { "default": "Hello", "description": "the word Hello: Say Hello uses" }
    }
  }
}
```

`main.py`:

```python
from untitled3000 import api


def activate(ctx: api.PluginContext) -> None:
    @ctx.command("hello.say_hello")
    def say_hello(c: api.CommandContext, name: str = "world") -> None:
        """Show a greeting in the status bar."""
        greeting = ctx.settings.get_own("greeting")      # "hello.greeting"
        c.window.status_message(f"{greeting}, {name}!")
```

Run it from the palette (**Hello: Say Hello**), bind it in the keymap
(`{ "keys": ["ctrl+alt+h"], "command": "hello.say_hello", "args": {"name": "Marcin"} }`)
or from another plugin (`ctx.commands.execute("hello.say_hello", {"name": "x"})`).

## The manifest (`plugin.json`)

JSONC (comments and trailing commas are fine). Every problem is reported at once, one per
wrong value, with keys and values written as in JSON (`"name": "Bad Name" must be lower
case …`, `"version" must be a string, not true`); unknown keys are warnings, so a newer
manifest still loads in an older editor.

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | `[a-z][a-z0-9_]*`, ≤ 64 chars; must equal the folder name; the namespace of your settings and (by convention) your command ids. Must not clash with a built-in plugin or an editor settings namespace (`editor`, `git` …). |
| `version` | yes | semantic version `x.y.z` (pre-release `-rc.1` allowed) |
| `entry` | yes | `"module:function"` — a module of the plugin folder (`main` → `main.py` or `main/__init__.py`, dotted `pkg.mod` allowed) and its activation function |
| `min_editor_version` | no | the oldest editor that can run it (default `0.0.0`); older editors refuse to install / load it |
| `display_name`, `description`, `author` | no | shown in **Plugins: Manage Installed Plugins** |
| `activation` | no | extra activation events, see below |
| `contributes.commands` | no | `[{id, title, description, kind, when}]` — `kind` = `window` (default) / `text` / `application`; no `title` = hidden from the palette |
| `contributes.keymap` | no | `[{keys, command, args, when}]` — same format as the user keymap ([Key bindings](../user/keybindings.md)); the user's keymap wins |
| `contributes.settings` | no | `{key: {default, description}}` — defaults of `<name>.<key>`; the user overrides them in settings.jsonc (`"hello": {"greeting": "Hi"}`) |
| `contributes.menu` | no | `[{menu, command, args, caption}]` — appended (after a separator) to the top-level menu with that caption (`"Edit"`, `"View"` …); an unknown caption makes a new menu before Preferences and Help (they always close the menu bar) |

Contributions are registered **from the manifest, without importing your code**: the
palette, menus and key bindings work before the plugin ever runs.

## Activation

Your entry module is imported and `activate(ctx)` called on the first of:

- a contributed command is run (implicitly — always),
- `on_command:<id>` — another command id (rarely needed),
- `on_syntax:<name>` — a file with that syntax (`python`, `markdown` …) is opened or its
  tab is activated,
- `on_startup` — shortly after the editor window is up (costs startup work: use it only
  for plugins that must react to events from the start).

At activation the host first registers every module-level function marked with
`@api.command(...)` of the entry module, then calls `activate(ctx)`. Optional
`deactivate()` in the entry module is called when the plugin stops.

A command listed in the manifest must be **implemented** at activation (with
`ctx.command` / `ctx.commands.register` / `@api.command`); the manifest's title, kind and
`when` win. A command registered at activation but *not* in the manifest becomes a normal
command of yours (visible only after activation).

## The API (`untitled3000.api`, `VERSION = "1.1.0"`)

The module docstrings are the reference; the overview. **1.1.0** (editor 0.3.0) added save
participants (`ctx.on_will_save`, `WillSave`) and `View.set_text`; a plugin that also runs
on older editors checks `hasattr(ctx, "on_will_save")` first (or sets
`"min_editor_version": "0.3.0"`). What changed in which version: the
[changelog](../../CHANGELOG.md) (*Plugin API* entries).

**`PluginContext`** (`ctx`) — `name`, `version`, `path` (your folder), `subscriptions`,
`commands`, `events`, `settings`, `log`, `window` (active window or None),
`command(id, *, title, kind, when, description)` (decorator),
`run_async(work, *, on_done, on_error) -> Task`, `on_dispose(fn)`,
`on_will_save(participant, *, order=100, languages=None, timeout=None) -> Disposable`
(1.1.0, [below](#save-participants-api-110)).

**`CommandContext`** (first argument of a command) — `window: Window | None`,
`view: View | None` (always set for `kind="text"`), `source` (`"palette"`, `"key"`,
`"menu"`, `"api"` …). Further keyword parameters are the command's JSON `args`; wrong or
unknown args are reported as a configuration error.

**`Commands`** — `execute(id, args=None) -> bool` (any command, in the active window),
`exists(id)`, `register(id, fn, *, title, kind, when, description) -> Disposable`.

**`Events`** — `on(name, handler) -> Disposable`; `handler(event: api.Event)`:

| Event | Fields |
|---|---|
| `file_opened` | `view`, `path` (None for a new untitled tab) |
| `file_saved` | `view`, `path` |
| `file_closed` | `path` |
| `view_activated` | `view` (None: no tab left), `path` |
| `settings_changed` | `keys` (dotted keys, e.g. `{"hello.greeting"}`) |

**`Settings`** — `get(key, default=None, *, syntax=None)` (any setting, as the user sees
it), `get_own(key, default=None)` (`<your name>.<key>`; defaults from the manifest).

**`Window`** — `project_root`, `active_view()`, `views()`,
`open_file(path, *, line=None, column=0, then=None)` (asynchronous: `then(view)` once it is
loaded), `new_file(text="", *, title=None, syntax=None) -> View`,
`status_message(text, timeout=4.0)`, `show_error(text)`,
`quick_panel(items: [QuickItem], on_select, *, placeholder="", on_cancel=None)`.

**`View`** — `id`, `path`, `syntax`, `is_dirty`, `is_alive`; `text()`,
`substr(region)`, `length()`, `line_count()`, `line_of(pos)`, `line_region(line)`;
`selections() -> [Region]` (main first), `set_selections(regions, main=0)`;
`insert(pos, text)`, `replace(region, text)`, `edit()` (context manager: one undo step),
`set_text(text, *, minimal=True) -> bool` (1.1.0: the whole text in one undo step, only
the differing parts replaced — carets, selections, folds and scroll stay);
decorations `highlight(key, regions, *, style="box"|"underline"|"squiggle"|"fill"|"text",
color=None)`, `mark_lines(key, lines, *, color=None)`, `annotate(key, line, text)`,
`clear_decorations(key=None)`.

**Values** — `Region(a, b)` (`begin`, `end`, `empty`, `len()`), `QuickItem(text, hint,
payload)`, `Event`, `Disposable`, `Task` (`cancel()`, `done`), `Logger`
(`debug/info/warning/error/exception`), `WillSave(view, path, text, syntax, reason,
project_root)` (1.1.0), the types `SaveReason` (`"manual"` / `"auto"` / `"close"`) and
`SaveParticipant`.

### Rules worth knowing

- **Positions are character offsets** into `view.text()` (Python string indices), lines
  are 0-based — not Scintilla's UTF-8 byte offsets (the API converts).
- A `kind="text"` command is **one undo step** as a whole. Elsewhere, group edits with
  `with view.edit(): …`. When you replace several regions, go from the end of the text to
  the start so earlier offsets stay valid.
- **GUI thread only**: commands, handlers and callbacks run on it; call the API only there.
  Anything slow (files, network, subprocesses, heavy computation) goes into
  `ctx.run_async(fn)` (a function runs in a worker thread, a coroutine on the editor's
  asyncio loop); `on_done` / `on_error` come back on the GUI thread. Results that arrive
  after your plugin stopped are dropped.

  ```python
  def count_words(c: api.CommandContext) -> None:
      text = c.view.text()
      ctx.run_async(lambda: len(text.split()),
                    on_done=lambda n: c.window.status_message(f"{n} words"))
  ```
- **Decorations** are keyed by your own names (`"todo"`); calling `highlight` again with
  the same key replaces the old ranges. They vanish when the plugin stops. Highlights and
  line marks share a pool of 8 indicator numbers among *all* plugins (each key takes one);
  Scintilla's 32 gutter markers are all used by the editor, so a "line mark" is a box over
  the line, not a gutter icon. Annotations (text below a line) give way to pull-request
  review threads on the same line and stay on their line number (re-set them after edits).
- **Errors never break the editor**: an exception from your code (activate, a command, a
  handler, a callback) is written with its traceback to the **Plugins log**
  (`Plugins: Show Log`) and shown once in the status bar. If `activate` raises, the plugin
  is marked *failed* until it is reloaded.
- **Disposal**: everything registered through `ctx` (commands, handlers, `on_dispose`
  callbacks, tasks, decorations) is undone on disable / reload / uninstall / exit. Module
  globals survive only until then — the modules are removed from `sys.modules`.

### Save participants (API 1.1.0)

`ctx.on_will_save(participant, *, order=100, languages=None, timeout=None)` registers a
function that may change a file's text **just before it is written** — a formatter, an
import sorter. `participant(save: api.WillSave)` returns the **new full text**, or `None`
for "no change"; for anything slow it returns an **awaitable** (a coroutine) instead.

```python
import asyncio
import sys

from untitled3000 import api


class FormatError(Exception):
    """FormatError(message, detail): the editor shows the message, the log gets both."""


def activate(ctx: api.PluginContext) -> None:
    def sort_imports(save: api.WillSave):
        if not ctx.settings.get_own("on_save", True):
            return None                       # no change
        # read everything you need here, on the GUI thread …
        text, path, root = save.text, save.path, save.project_root
        cwd = str(root or path.parent)

        async def run() -> str:               # … the coroutine runs on the editor's loop
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "isort", "--filename", str(path), "-",
                cwd=cwd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await proc.communicate(text.encode("utf-8"))
            except asyncio.CancelledError:    # timed out: the editor cancels us
                proc.kill()
                raise
            if proc.returncode != 0:
                raise FormatError("isort failed", err.decode("utf-8", "replace"))
            return out.decode("utf-8")

        return run()

    ctx.on_will_save(sort_imports, order=10, languages=["python"], timeout=5.0)
```

(A real plugin runs the *project's* tool, not the editor's Python — see the
`isort_format` / `black_format` plugins.)

- **Order**: the participants that apply to the file run **one after another**, each
  getting the previous one's text (`save.text`). Plugins listed in the user's
  `plugins.save_order` go first, in that order; then ascending `order` (isort 10 before
  black 20), ties by plugin name, then registration order. `languages` = syntax ids
  (`["python"]`; None = every file).
- **Threads**: the participant itself is called on the GUI thread — return quickly. A
  coroutine runs on the editor's asyncio loop, **not** the GUI thread: it must not call the
  API (`save.view` included); copy what you need from `save` before.
- **Time**: `timeout` (seconds; None = `plugins.save_participant_timeout_ms`, 5 s), capped
  by what is left of the save's budget (`plugins.save_budget_ms`, 10 s; while closing
  `plugins.save_close_budget_ms`, 5 s). A coroutine that takes longer is **cancelled**
  (`CancelledError` — kill your subprocess) and skipped. A participant that blocks the GUI
  thread cannot be interrupted: do slow work in the coroutine.
- **Failures** skip only that participant: an exception (its first argument, if a string,
  is shown in the status bar; the traceback goes to the Plugins log) or a result that is
  not a `str` / `None`. **The file is always saved** — with the text of the participants
  that succeeded.
- **The result**: if the user typed while the participants ran, their result is dropped and
  the buffer is saved as it is. Otherwise the editor converts the final text to the
  file's line endings (when the file uses one kind — a tool printing `\r\n` on Windows does
  not rewrite every line), applies it as a **minimal edit in one undo step** (carets,
  selections, folds, scroll kept) and writes the file. Return the *whole* text, never a
  diff.
- **`save.reason`**: `"manual"` (the user saved), `"auto"` (the editor saved on its own:
  before a debug session, for Claude Code), `"close"` (saving while a tab or the window
  closes — the editor waits for you, so a plugin may skip slow work then).
  `save.path` is the file being written (the new name for *Save As*), `save.syntax` its
  syntax (a first save of an untitled tab as `x.py` is already `"python"`),
  `save.project_root` the window's folder (where tools find their configuration).
- Hot exit (closing the window with unsaved tabs kept in the session) writes no files, so
  no participant runs then.

For a manual command (*Format File*), apply your result with
`view.set_text(new_text)` — the same minimal edit, one undo step:

```python
@ctx.command("my_fmt.format_file", kind="text")
def format_file(c: api.CommandContext) -> None:
    c.view.set_text(my_format(c.view.text()))
```

## Imports (v1)

Only the standard library (of Python 3.15: `sys.stdlib_module_names` is the allow-list) and
`untitled3000.api`. Your folder is imported as the package `u3k_plugins.<name>` (built-ins:
`untitled3000.plugins.<name>`) and is **not** on `sys.path`: import your own modules
relatively (`from . import helpers`). Importing other
`untitled3000` modules or `wx` works today but is not a stable contract — the host logs a
warning for user plugins, and a lint test (`tests/core/test_plugin_lint.py`, AST scan)
fails for built-ins. Third-party packages from PyPI are not supported yet.

## Developing and testing a plugin

1. Put the folder into the user plugins folder (**Plugins: Open Plugins Folder**,
   `%APPDATA%\Untitled3000\plugins\<name>\`) and register it in `plugins.json` next to that
   folder (one level up), e.g. `{ "hello": { "enabled": true } }` — or install it from a
   local repository: **Plugins: Install from URL…** accepts a local path / `file:///…` URL
   of a git repository with a version tag.
2. Edit the code, then **Plugins: Reload Plugin…** — the plugin is stopped, its manifest and
   code re-read and (if it was running) started again.
3. Errors, your `ctx.log` lines and why a plugin did not load: **Plugins: Show Log**.

Automated tests: keep the logic in pure functions in your own modules (no API, plain
pytest — see `untitled3000/plugins/line_tools/lines.py` and `tests/core/test_line_tools.py`).
For end-to-end tests the editor's own suite shows the pattern: a fixture plugin
(`tests/plugin_fixtures/sample_tools/`) published to a local bare git repository with tags
(`tests/plugin_helpers.py: PluginRepo`), installed through the manager and driven with
`frame.run_command(...)` (`tests/ui/test_plugins.py`, fixture `u3k` + `pump`).

## Publishing

A plugin is a **git repository** with `plugin.json` at its root and **semver tags**
(`v1.2.3` or `1.2.3`; the tag should match `version`). Users install the newest tag that is
not a pre-release (`v2.0.0-rc.1` is only taken when asked for explicitly), and the update
check compares tags — so release by bumping `version`, committing and pushing a new tag.
GitHub / GitLab repositories also work for users without git (archive download).

### Several plugins in one repository (monorepo)

One repository can hold many plugins — ours,
[untitled3000-plugins](https://github.com/mstaniszczak/untitled3000-plugins), does:

```
untitled3000-plugins/
  README.md
  black_format/          ← one folder per plugin, named exactly like its "name"
    plugin.json
    main.py
    README.md
    CHANGELOG.md         ← linked from the editor's update list
  vim/
    plugin.json
    …
```

- **Per-plugin tags** `<folder>/vX.Y.Z` (`black_format/v0.2.0`, `vim/v0.1.0`): each plugin
  is released on its own; the editor looks only at the tags with its prefix (default: the
  folder's last component + `/`; a deeper folder `plugins/vim` still uses `vim/…`). Users
  who need another prefix type `prefix:<p>`.
- Users install with `<repo-url>#<folder>` (or `<repo-url> path:<folder>`), optionally with
  `tag:vX.Y.Z` / `branch:<name>`. The editor makes a separate minimal clone per plugin
  (`--filter=blob:none --depth 1` at the plugin's tag, sparse checkout of the folder) and
  installs **the folder's contents** as `plugins/<name>/` — exactly what a single-plugin
  repository would give, so the plugin's code needs nothing special. Files outside the
  folder (the repository's README, other plugins, shared tooling) are not installed, so
  a plugin must not import from sibling folders.
- The folder name must equal the manifest's `name` (install fails otherwise).
- Keep a `CHANGELOG.md` in the plugin's folder: the update list links to
  `<repo>/blob/<new tag>/<folder>/CHANGELOG.md` on GitHub / GitLab.
- Release: bump `version` in the plugin's `plugin.json`, stamp its CHANGELOG, commit, then
  an annotated tag `<folder>/vX.Y.Z` matching that version, and push the tag.

## How the host works (editor internals)

- `PluginHost.start()` (from `__main__`, after the built-in commands): reads
  `plugins.json`, discovers the built-in and user plugins, registers *stub* commands
  (`CommandInfo` with `owner="plugin:<name>"`), the keymap layer `plugins` and the settings
  layer `plugins` (`default → plugins → user → …`), menu entries (`extend_menu` →
  `core/plugin_manifest.merge_menu`, used by `MainFrame.build_menu`; the window's
  subsystems contribute menu entries the same way — [extension points](extensions.md)). `on_startup` plugins and the background update check run after
  the first idle.
- A stub runs `_run_contributed`: activate if needed, then call the implementation with an
  `api.CommandContext` built from the core one; the registry already wraps `text` commands
  in an undo group.
- Activation imports through `importlib` with a synthetic package per user plugin
  (`types.ModuleType` with `__path__ = [folder]`, or the folder's `__init__.py`);
  deactivation purges those modules so a reload re-imports from disk.
- `PluginRuntime.guard` wraps every call into plugin code; `report()` writes the Plugins
  log and shows one status message per plugin until it is reloaded / re-enabled.
- Save participants: `PluginHost.add_will_save` keeps the registrations
  (`WillSaveEntry`: runtime, function, `ParticipantSpec`, timeout);
  `MainFrame.save_view` asks `PluginHost.will_save(...)` for a `SaveRun` (None when no
  participant applies — the save then runs exactly the old code path). The run
  (`ui/plugins/save_run.py`, no wx) calls each participant on the GUI thread, runs an
  awaitable through `run_async` (results via the dispatcher) and enforces its timeout with
  `dispatcher.call_later`; ordering and timeouts are the pure `core/save_participants.py`.
  When it ends, the frame applies the text with `EditorView.replace_all_text`
  (`core/minimal_edit.py`: line diff → trimmed hunks → UTF-8 replacements, applied from
  the end in one undo group) unless `change_counter` moved, then writes (`_write_view`).
  An async save keeps its run in `MainFrame._save_runs` (a second Ctrl+S waits; a sync
  save or closing the window cancels it). A **sync** save (`_confirm_discard` while
  closing, Save before a rename / debug run, Save with Encoding) waits in
  `_run_participants_blocking`: a `wx.WindowDisabler` + busy cursor, polling
  `SaveRun.check_timeout()` and `WxDispatcher.run_pending()` and yielding for paint, at
  most `plugins.save_close_budget_ms` for all files of one close (`_close_deadline`).
- Decorations: `ui/plugins/decor.py` (indicator pool 16-23, annotation style offset + 7;
  `ui/forge/decor.py` calls `reapply` after painting review threads). The number registry
  is in `ui/editor/styling.py`.
