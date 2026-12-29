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
`ui/plugins/wx_api.py` (the API implementation; see the module map below),
`ui/plugins/decor.py` (decorations),
`ui/plugins/save_run.py` + `core/save_participants.py` + `core/minimal_edit.py` (save
participants),
`services/plugin_manager.py` + `ui/plugins/manager.py` (install / update),
`core/plugin_manifest.py`, `core/plugin_store.py`, `core/plugin_source.py` (install spec,
per-plugin tags), `core/semver.py`,
`core/plugin_imports.py`.

### Module map of the host side (`ui/plugins/`)

| Module | Holds |
| --- | --- |
| `host.py` | `PluginHost`: startup / shutdown, activation / deactivation, enable / disable / reload, install / uninstall, env ready / failed, error reporting, the lazily made services (`manager`, `envs`, `backends`, `storages`, ...). Owns one of each collaborator below. Also re-exports the names of `records.py`. |
| `loader.py` | `PluginLoader` (`host.loader`): discovery, reading / checking a manifest (`read_manifest`), importing the entry module, the background import check, `purge_modules`. |
| `contributions.py` | `PluginContributions` (`host.contributions`): keymap / settings `plugins` layers and machine keys (`rebuild_layers`), menu entries, declared panes, tree-view context menus, `restore_declared_panes`. `host.declared_panes` delegates here. |
| `host_commands.py` | `PluginCommands` (`host.commands`): manifest command stubs (`contribute` / `uncontribute`), running a contributed command, `ctx.commands.register` (`register`). |
| `event_hub.py` | `PluginEvents` (`host.event_hub`): `ctx.events` handlers, the editor-bus listeners, `emit_view_event`, `emit_trust_changed`, `on_syntax` activation (`activate_syntax`). |
| `save_hub.py` | `PluginSaves` (`host.saves`): save participants (`add`, `participants`, `limits`, `will_save`). |
| `provider_hub.py` | `PluginProviders` (`host.provider_hub`): hover / definition / completion providers (`registry`, `add`, `entries`, `run`, `note`). |
| `outlines.py` | `OutlineRunner` (`host.provider_hub.outlines`): runs outline providers (API 1.9.0) in daemon worker threads: timeout, busy gate, once-per-kind logging. |
| `records.py` | `PluginRecord`, `State`, `CONTRIBUTING`, the module package names, `builtin_plugins_dir`. |
| `wx_api.py` | A façade only: re-exports every name of the `wx_*` modules below (importers may use either). |
| `wx_runtime.py` | `PluginRuntime`, the `api.PluginContext` of one activation: guard, tasks, site-packages, dispose. |
| `wx_decorations.py` | `RuntimeDecorations` (`rt.decorations`): one activation's highlight indicators, decorated views, caret styles and open undo groups, undone by `PluginRuntime.dispose`. |
| `wx_view.py` | `WxView` (`api.View` on an editor tab). |
| `wx_window.py` | `WxWindow` (`api.Window` on a main frame): files, groups, quick panel, dialogs. |
| `wx_context.py` | `ctx.commands`, `ctx.events`, `ctx.settings`, `ctx.log`, `_Task`, the `SystemExit` containment. |
| `wx_fields.py` | Status bar fields and text input hooks. |
| `wx_positions.py` | Character <-> UTF-8 byte offset conversion (`to_byte`, `to_char`, ...). |

New code imports from the defining module; `wx_api` / `host` stay for existing importers
(tests patch names where they are looked up: `wx_runtime.WxView`, not `wx_api.WxView`).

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

JSONC (comments and trailing commas are fine; a manifest is read as plain JSON first, which
is faster). Every problem is reported at once, one per
wrong value, with keys and values written as in JSON (`"name": "Bad Name" must be lower
case …`, `"version" must be a string, not true`); unknown keys are warnings, so a newer
manifest still loads in an older editor.

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | `[a-z][a-z0-9_]*`, ≤ 64 chars; must equal the folder name; the namespace of your settings and (by convention) your command ids. Must not clash with a built-in plugin or an editor settings section (a top-level key of `default_settings.jsonc`: `editor`, `git`, `lsp`, `terminal` …): such a manifest is refused at install and an already installed plugin with that name is not loaded (it would own the editor's namespace). |
| `version` | yes | semantic version `x.y.z` (pre-release `-rc.1` allowed) |
| `entry` | yes, unless the plugin is data only | `"module:function"` — a module of the plugin folder (`main` → `main.py` or `main/__init__.py`, dotted `pkg.mod` allowed) and its activation function. Optional since API 1.8.0: a plugin without `entry` has no code (a [language pack](language-packs.md) made only of data); it then cannot contribute commands, activation events or backends |
| `min_editor_version` | no | the oldest editor that can run it (default `0.0.0`); older editors refuse to install / load it |
| `api` | no | the Plugin API major the plugin is written for (API 1.11.0, editor 0.11.0): a whole number, missing = `1` (anything else is a manifest warning and reads as 1). `2` says "I am migrated": the retired names below are **errors** for this plugin already (the others only warn). Newer than `2` is refused ("this editor understands \"api\" up to 2"). Older editors only warn "unknown key". See [Retiring names](#retiring-names-before-api-20-api-1110) |
| `display_name`, `description`, `author` | no | shown in **Plugins: Manage Installed Plugins** |
| `activation` | no | extra activation events, see below |
| `requires` | no | Python packages the plugin needs: PEP 508 requirements (`["requests>=2.31", "psycopg[binary]>=3.2"]`), each package once; no options (`-e`, `--index-url`). See [Python packages](#python-packages-requires-env) |
| `env` | no | where `requires` come from: `"plugin"` (default) = a private environment the editor creates at install time; `"project"` = the project's own environment |
| `web` | no | options of your [web views](#web-views-api-120) (API 1.2.0): `{"wasm": true}` lets your pages compile WebAssembly (adds `'wasm-unsafe-eval'` to their CSP; default `false`) |
| `permissions` | no | `["settings.write_any"]` (API 1.6.0): what your plugin asks the user for beyond its own things — see [Permissions](#permissions-api-160). An unknown name, a non-string or a duplicate refuses the manifest |
| `backends` | no | `{"<name>": {"module": "backend.server", "envs": ["plugin", "project"]}}` — modules that run as [plugin backends](plugin-backends.md) in their own Python process (API 1.2.0); `envs` default `["plugin"]`. Their package is skipped by the import check below |
| `contributes.commands` | no | `[{id, title, description, kind, when, aliases}]` — `kind` = `window` (default) / `text` / `application`; no `title` = hidden from the palette. `aliases` (API 1.8.0): ids of editor commands this one replaces — key bindings, menu entries and `commands.execute` of such an id run it while the editor has no command of that id ([details](language-packs.md#settings-and-commands-of-a-pack)) |
| `contributes.keymap` | no | `[{keys, command, args, when}]` — same format as the user keymap ([Key bindings](../user/keybindings.md)); the user's keymap wins |
| `contributes.settings` | no | `{key: {default, description, scope}}` — defaults of `<name>.<key>`; the user overrides them in settings.jsonc (`"hello": {"greeting": "Hi"}`). `scope` (API 1.4.0): `"project"` (default) or `"machine"` — a setting that names a program, its arguments or environment, or an interpreter must be `"machine"`: a project folder's `project.json` can set it only when the folder is trusted ([Running programs from a plugin](#running-programs-from-a-plugin-api-140)); any other value refuses the manifest. A key cannot also be the group of another (`a` and `a.b`): the manifest is refused. `aliases` (API 1.8.0): retired editor keys read as this setting in every settings layer ([details](language-packs.md#settings-and-commands-of-a-pack)) |
| `contributes.menu` | no | `[{menu, command, args, caption, after, before}]` — appended (after a separator) to the top-level menu with that caption (`"Edit"`, `"View"` …); an unknown caption makes a new menu before Preferences and Help (they always close the menu bar). `after` / `before` (API 1.8.0): a command id whose entry is in that menu or a submenu of it — the entry goes right next to it, without a separator (appended as usual when there is no such entry) |
| `contributes.panes` | no | `[{id, title, entry, placement, width}]` — [web panes](#web-views-api-120) known before your code runs (API 1.2.0): a *View* menu entry each, `plugins.toggle_pane` starts your plugin; `entry` default `"web/index.html"`, `placement` `"right"` (default) / `"left"` / `"bottom"`; `width`: first width in DIPs of a side pane (API 1.10.0, see below) |
| `contributes.tree_views` | no | `[{id, title, placement, width}]` — [tree views](#tree-views-api-130) known before your code runs (API 1.3.0), like declared panes; `placement` `"left"` (default) / `"right"` / `"bottom"`; `width`: first width in DIPs of a `"right"` view (API 1.10.0); an id is a pane's or a tree view's, not both |
| `contributes.menus` | no | `{"tree/<plugin>.<view id>": [{command, caption, args, when, group}]}` — the context menu of a [tree view](#tree-views-api-130)'s items (API 1.3.0); other menu names are warnings (ignored) |
| `contributes.languages`, `.lexers`, `.lsp_servers`, `.debuggers`, `.formatters` | no | a **language pack** (API 1.8.0, `"min_editor_version": "0.10.0"`): file detection, syntax highlighting, language servers, debug adapters and formatters, all data — see [Language packs](language-packs.md) |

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

## The API (`untitled3000.api`, `VERSION = "1.11.0"`)

The module docstrings are the reference; the overview. **1.11.0** (editor 0.11.0) starts the
move to API 2.0.0: names that go in 2.0.0 keep working and **warn** —
[Retiring names](#retiring-names-before-api-20-api-1110); the manifest takes `"api"`. What to
change, and when old plugins stop running (compatibility mode in 0.12.0, gone in 0.13.0): the
[migration guide](plugin-api-2.md).
**1.10.0** (editor 0.10.2) added the
`can_pause` key of a pack debugger ([`contributes.debuggers`](language-packs.md#contributesdebuggers)).
The same version added `width=` (DIPs) to `ctx.web_pane` / `ctx.tree_view` and a `"width"`
key to `contributes.panes` / `tree_views`: a `"right"` pane that asks for one
opens in a **column of its own** that wide (120..1200, and at most half the window's width).
Only a `"right"` pane gets this: a `"left"` pane (it would sit beside the Files tree) and a
`"bottom"` pane ignore `width`. Without it a right pane shares the minimap's narrow column
(about 110 DIP) — that was why a plugin's right pane had to be widened by hand. `width` is
used when the layout has no saved place for the pane yet; after that the saved layout wins
(*View: Reset Pane Layout* applies the built-in layout again). Older
editors raise `TypeError` for the keyword, so a plugin that also runs there uses the manifest
key (an unknown key is only a warning) or checks `api.VERSION` first.
**1.1.0** (editor 0.3.0) added save
participants (`ctx.on_will_save`, `WillSave`), `View.set_text` and `ctx.environment`
(`Environment`); a plugin that also runs on older editors checks
`hasattr(ctx, "on_will_save")` first (or sets `"min_editor_version": "0.3.0"`). What changed in which version: the
[changelog](../../CHANGELOG.md) (*Plugin API* entries). **1.9.0** (editor 0.10.1) added
outline providers (`ctx.outline_provider`), the project's file index (`ctx.project_files`)
and fallback definition providers (`definition_provider(..., fallback=True)`) — [below](#outline-providers-project-files-and-fallback-definitions-api-190);
check `hasattr(ctx, "outline_provider")` or `api.VERSION` on older editors.

**`PluginContext`** (`ctx`) — `name`, `version`, `path` (your folder), `subscriptions`,
`commands`, `events`, `settings`, `log`, `window` (active window or None),
`command(id, *, title, kind, when, description)` (decorator),
`run_async(work, *, on_done, on_error) -> Task`, `on_dispose(fn)`,
`on_will_save(participant, *, order=100, syntaxes=None, timeout=None) -> Disposable`
(1.1.0; `syntaxes=` 1.11.0, was `languages=`, [below](#save-participants-api-110)),
`set_context(key, value, *, view=None)` (1.1.0, [context keys](#context-keys-of-your-own-api-110)),
`status_field(name, *, width=150, order=100, collapse_when_empty=False, on_click=None,
menu=None) -> StatusField` (1.1.0, [status bar fields](#status-bar-fields-api-110)),
`on_text_input(handler, *, when=None) -> Disposable` (1.1.0, [typed text](#typed-text-the-key-map-cannot-express-api-110)),
`environment -> Environment` (1.1.0,
[Python packages](#python-packages-requires-env)),
`hover_provider(fn, *, syntaxes=None, globs=None, timeout=1.0)` /
`definition_provider(fn, *, syntaxes=None, globs=None, timeout=2.0) -> Disposable` (1.2.0,
[hover and definition providers](#hover-and-definition-providers-api-120); values
`Hover(markdown, region=None)`, `Location(path, line, column=0, title=None)`),
`definition_provider(..., fallback=False)` (1.9.0: `True` = asked only when nobody else found a
target), `outline_provider(fn, *, syntaxes, prefer=False, timeout=5.0) -> Disposable` and
`project_files(root=None) -> ProjectFiles | None` (1.9.0, [below](#outline-providers-project-files-and-fallback-definitions-api-190)),
`completion_provider(fn, *, syntaxes=None, globs=None, trigger_characters=(),
timeout=1.0) -> Disposable` (1.3.0, [completion providers](#completion-providers-api-130);
values `CompletionItem(label, kind="text", detail=None, documentation=None,
insert_text=None, replace=None, sort_text=None, filter_text=None)`),
`web_pane(pane_id, *, title=None, entry=None, placement=None, width=None) -> WebSurface`
(1.2.0 / `width` 1.10.0, [web views](#web-views-api-120)),
`preview_provider(provider_id, *, title, entry="web/index.html", syntaxes=None, globs=None,
placement="side", mode="toggle", factory, debounce_ms=300) -> PreviewProvider` (a
`Disposable` before 1.3.0; [1.3.0 additions](#preview-providers-layout-content-preview-only-tabs-api-130)) and
`tab_toolbar(toolbar_id, *, syntaxes=None, globs=None, items) -> TabToolbar` (1.2.0,
[preview providers and tab toolbars](#preview-providers-and-tab-toolbars-api-120)),
`secrets -> Secrets` (1.2.0, [secrets](#secrets-api-120)),
`diagnostics(name) -> DiagnosticCollection` (1.3.0,
[diagnostics](#diagnostics-api-130)),
`storage -> Storage`, `project_storage -> Storage | None`,
`project_storage_for(project_root) -> Storage` (1.3.0, [storage](#storage)),
`clipboard -> Clipboard` (1.3.0, [the clipboard](#the-clipboard)),
`watch(paths_or_globs, fn, *, root=None, debounce_ms=200, recursive=True) -> Disposable`
(1.3.0, [file watching](#file-watching-api-130)), `debug -> Debug` (1.3.0,
[debug sessions](#debug-sessions-api-130)),
`tree_view(view_id, *, title=None, provider, placement=None, show_filter=False, width=None) -> TreeView`
(1.3.0 / `width` 1.10.0, [tree views](#tree-views-api-130)),
`lsp -> Lsp` (1.8.0: requests to the language servers of a view's file —
`servers(view) -> list[LspServerInfo]`, `request(view, method, params=None, *, server=None, position=None,
timeout=None) -> Pending[LspResponse]`, failures `LspError`; see
[language server requests](language-packs.md#language-server-requests-ctxlsp)).
Language packs' Python hooks get `ServerStart` / `ServerLaunch`, `AdapterStart` /
`AdapterLaunch`, `TemplatesQuery` / `Templates` and raise `HookError` (1.8.0,
[Python hooks](language-packs.md#python-hooks)).

**`CommandContext`** (first argument of a command) — `window: Window | None`,
`view: View | None` (always set for `kind="text"`), `source` (`"palette"`, `"key"`,
`"menu"`, `"toolbar"` (1.2.0), `"gutter"` (1.3.0: a click on a margin marker), `"api"` …). Further keyword parameters are the command's JSON `args`; wrong or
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
| `text_changed` (1.2.0) | `view`, `path` — once per pause in typing ([editor events](#editor-events-api-120)) |
| `caret_moved` (1.2.0) | `view`, `path`, `pos` (the main caret's character offset; throttled) |
| `text_edited` (1.7.0) | `view`, `path`, `edit` (a `TextEdit`: one insert / delete; [editor events](#editor-events-api-120)) |

**`Settings`** — `get(key, default=None, *, syntax=None)` (any setting, as the user sees
it), `get_own(key, default=None)` (`<your name>.<key>`; defaults from the manifest);
`set(key, value, *, scope="user") -> Pending[None]`, `unset(key, *, scope="user") ->
Pending[None]`, `inspect(key) -> SettingLayers` (1.3.0, your own settings only — [writing your own
settings](#writing-your-own-settings), [layer by layer](#your-settings-layer-by-layer)).

**`Window`** — `project_root`, `active_view()`, `views()`,
`open_file(path, *, line=None, column=0) -> Pending[View]` (asynchronous; since 1.11.0 it
returns a `Pending`: `.then(fn, on_error)` runs `fn(view)` once the tab is there, or
`on_error(exc)` with `FileNotFoundError` / `PermissionError` / another `OSError`,
`ValueError` (binary file), `IsADirectoryError` (a folder: it still opens as the project) or
`RuntimeError` (the window closed); the old `then=` argument is deprecated), `new_file(text="", *, title=None, syntax=None, state=None) -> View` (`state`:
1.2.0, [per-tab state](#per-tab-state-api-120)),
`status_message(text, timeout=4.0)`, `show_error(text)`,
`quick_panel(items: [QuickItem], on_select, *, placeholder="", on_cancel=None)`,
`web_dialog(entry, *, title, size=(640, 480), data=None) -> WebDialog` (1.2.0,
[web views](#web-views-api-120)), `groups() -> [TabGroup]`, `active_group() -> int`,
`focus_group(target) -> bool` (1.2.0, [tab groups](#tab-groups-api-120)),
`save_file_dialog(*, title="Save As", default_path=None, filters=None) -> Pending[Path |
None]`, `open_file_dialog(*, title="Open", default_path=None, filters=None,
multiple=False) -> Pending[Path | list[Path] | None]` (1.3.0, [file dialogs](#file-dialogs)).

**`View`** — `id`, `path`, `syntax`, `is_dirty`, `is_alive`; `text()`,
`substr(region)`, `length()`, `line_count()`, `line_of(pos)`, `line_region(line)`;
`selections() -> [Region]` (main first), `set_selections(regions, main=0)`;
`insert(pos, text)`, `replace(region, text)`, `edit()` (context manager: one undo step),
`apply_edits(edits, *, selections=None)` (1.8.0: several `(start, end, text)` edits in character
offsets, any order, one undo step; overlapping edits raise `ValueError` and change nothing;
without `selections` the current ones follow the edits — a caret inside a replaced range ends
at the end of the replacement, one at a pure insertion after the inserted text — otherwise
`selections` are positions in the new text),
`set_text(text, *, minimal=True) -> bool` (1.1.0: the whole text in one undo step, only
the differing parts replaced — carets, selections, folds and scroll stay);
`set_caret(style=None, *, overtype=None)` (1.1.0: `"line"` / `"block"` caret, overtype on /
off for this view; restored when your plugin stops);
`begin_undo_group() -> Disposable` (1.1.0: one undo step across events until you dispose of
the handle — [below](#undo-groups-across-events-api-110));
scrolling (1.1.0, [below](#scrolling-by-lines-api-110)): `visible_lines() -> (first, last)`,
`scroll_to_line(line, *, at="top"|"center"|"bottom")`, `scroll_lines(n)`, `page_lines()`,
`shift_line(line, n) -> line`; `point_of(pos) -> ViewPoint | None` (1.7.0, where a position is
on screen: [below](#where-a-position-is-on-screen-api-170));
decorations `highlight(key, regions, *, style="box"|"underline"|"squiggle"|"fill"|"text",
color=None)`, `mark_lines(key, lines, *, color=None)`, `annotate(key, line, text)`,
`clear_decorations(key=None)`; `get_state() -> dict`, `set_state(state)` (1.2.0,
[per-tab state](#per-tab-state-api-120)); `set_margin_markers(key, markers)`,
`clear_margin_markers(key=None)`, `set_region_markers(key, regions)`,
`clear_region_markers(key=None)` (1.3.0,
[margin and region markers](#margin-markers-and-region-markers-api-130)); `window ->
Window | None`, `project_root -> Path | None` (1.3.0, [the view's window and
project](#a-views-window-and-project)); `activate(*, focus=True) -> bool` (1.3.0,
[bringing a tab to the front](#bringing-a-tab-to-the-front)).

**Values** — `Region(a, b)` (`begin`, `end`, `empty`, `len()`), `QuickItem(text, hint,
payload)`, `Event`, `Disposable`, `Task` (`cancel()`, `done`), `Logger`
(`debug/info/warning/error/exception`), `WillSave(view, path, text, syntax, reason,
project_root)` (1.1.0), `Environment(kind, ready, python, bin_dir, site_packages)`
(1.1.0), the types `SaveReason` (`"manual"` / `"auto"` / `"close"`) and
`SaveParticipant`; 1.1.0 also: `StatusField`, `TextInput(view, text)`, `TextInputHandler`,
`ContextValue` (bool / number / string), `CaretStyle` (`"line"` / `"block"`), `ScrollAt`
(`"top"` / `"center"` / `"bottom"`); 1.2.0: `WebSurface`, `WebDialog`, `PanePlacement`
(`"right"` / `"left"` / `"bottom"`), `MAX_MESSAGE_BYTES`, `MAX_STATE_BYTES`,
`PreviewSession`, `PreviewFactory`, `PreviewPlacement` (`"side"` / `"bottom"`),
`PreviewMode` (`"toggle"` / `"always"`), `TabToolbar`, `ToolbarButton`, `ToolbarChoice`,
`ToolbarLabel`, `ToolbarToggle`, `ToolbarItem`,
`TabGroup(index, views, active_view, rect)`, `GroupDirection` (`"left"` / `"right"` /
`"up"` / `"down"` / `"next"` / `"previous"`), `Event.pos`; 1.3.0: `Diagnostic`,
`DiagnosticCollection`, `DiagnosticSeverity` (`"error"` / `"warning"` / `"info"` /
`"hint"`), `MarginMarker`, `MarginIcon`, `MARGIN_ICONS`, `RegionMarker`, `RegionStyle`
(`"band"` / `"box"` / `"separator"`), `Pending`, `Storage`, `MAX_STORAGE_BYTES`,
`SettingScope` (`"user"` / `"project"`), `SettingLayers`, `SettingLayer` (`"default"` /
`"user"` / `"project"`), `Clipboard`, `MAX_CLIPBOARD_BYTES`, `FileFilter`, `MAX_BLOB_BYTES`,
`WebSurface.on_blob`, `Backend.local_path` / `remote_path`
([host services](#host-services-api-130)), `FileEvent`, `FileEventKind`, `MAX_WATCHES`
([file watching](#file-watching-api-130)), `Debug`, `DebugSession`, `DebugSessionState`,
`StoppedEvent`, `StackFrame`, `EvalResult`, `EvalContext`, `Scope`, `Variable`,
`DebugError` ([debug sessions](#debug-sessions-api-130)),
`TreeItem`, `TreeDataProvider`, `TreeView`,
`TreeIcon`, `TREE_ICONS` ([tree views](#tree-views-api-130)),
`CompletionItem`, `CompletionKind`,
`COMPLETION_KINDS`, `CompletionProvider` ([completion](#completion-providers-api-130)).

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
  the line, not a gutter icon — for the gutter use margin markers (1.3.0, a column of its
  own). Annotations (text below a line) give way to pull-request review threads on the
  same line; since 1.3.0 they follow edits like margin markers (lines inserted above move
  them, joining their line with the next one removes them).
- **Errors never break the editor**: an exception from your code (activate, a command, a
  handler, a callback) is written with its traceback to the **Plugins log**
  (`Plugins: Show Log`) and shown once in the status bar. If `activate` raises, the plugin
  is marked *failed* until it is reloaded.
- **Disposal**: everything registered through `ctx` (commands, handlers, `on_dispose`
  callbacks, tasks, decorations; 1.1.0: context keys, status fields, text input hooks;
  1.2.0: web panes, open web dialogs; 1.3.0: diagnostic collections, margin and region
  markers) is
  undone on disable / reload / uninstall / exit — carets you changed are restored, undo
  groups you left open are ended. Module
  globals survive only until then — the modules are removed from `sys.modules`.

### Retiring names before API 2.0 (API 1.11.0)

The table of retired spellings is one list, `src/untitled3000/api/_deprecation.py`
(`DEPRECATIONS`); each row has the replacement text, `since` / `removed_in` and an anchor in
the [migration guide](plugin-api-2.md). Three detectors read it: **keywords** (the api ABCs
`View`, `Window`, `PluginContext` wrap the methods a subclass defines, so the editor's own
class and a plugin's test fake both report), **attributes** (the facades, below) and **mutation** (`WarnList`, a `list` that reports when it is changed).

`_deprecation.report(dep, stacklevel)` reports once per `(deprecation, file, line)` to the
sink the host installed (`ui/plugins/api_warnings.py`): a `warning` in the Plugins log
(mirrored to the editor log under `untitled3000.plugins.<name>`) and an entry in
`host.api_warnings` (`core/plugin_api_warnings.py`, in memory for the session). Nothing reaches
the status bar. The hooks for the UI:

- `host.api_warnings.count(plugin)`: how many different deprecations a plugin used (the manager's
  line); `.entries(plugin)` / `.plugins()` / `.text()` (the report of *Plugins: Show API
  Warnings*); `.listeners` (called with the plugin's name after a change); `.clear(plugin)`.
- A hit from an editor file (not a plugin) is an editor-log `debug` line only.
- `U3K_PLUGIN_API_DEPRECATIONS=error` (or `"api": 2` in a plugin's manifest) makes every use raise
  `api.PluginApiDeprecationWarning` at the call site; without a sink (a plugin's unit tests on
  fakes) the default is a `warnings` warning (Python hides it unless run under pytest or with
  `-W default`), so `filterwarnings = ["error::untitled3000.api.PluginApiDeprecationWarning"]`
  does the same in pytest.
- `_deprecation.forget(folder)` and `host.api_warnings.clear(plugin)` run together when a plugin
  is deactivated, reloaded or removed (`PluginHost._forget_api_warnings`).
- **Facades** (`ui/plugins/facade.py`, F1-F3): `activate(ctx)` gets a facade of the runtime, and
  every other object the API hands out (debug sessions, `ctx.debug`, diagnostic collections,
  `Pending`, web surfaces and dialogs, preview provider handles, tree views, tab toolbars,
  tasks, status fields) is one too. A facade class is built once per API type from the ABC: it
  forwards exactly the ABC's public names (methods, properties with setters, annotated
  attributes, `__await__` ...), is registered as a virtual subclass (`isinstance(x, api.TreeView)`
  holds) and has one slot, `_impl`. Any **other public** name of the implementation (`ctx.host`,
  `tree_view.rt`, `pending.set_result`) is reported (the row `<type>.internals`) and **still
  returns the real attribute** in 1.11.0; a name the implementation lacks is a plain
  `AttributeError`, so `getattr(ctx, "x", None)` probes stay quiet. Underscore names are not API
  either: in 1.11.0 a read, write or delete of one the implementation has is forwarded and
  reported like any other (2.0.0 refuses it); dunders are never forwarded. A facade can be
  weakly referenced, a name set on it lands on the implementation (reported unless it is an API
  name), `vars(f)` is the implementation's, `copy.copy(f)` is a facade over the same object,
  and `callable(f)` is false unless the ABC defines `__call__`. A facade method binds when it is read, like a plain bound method
  (`real = f.m; f.m = wrapper` keeps `real` calling the original), and equal reads compare equal. One facade per implementation object (cached on it), so `is`, `==` and
  `hash` hold. The editor's own code hands objects out with `facade.expose(obj)` where a plugin
  gets one without calling a facade (a callback, a result of a view or window method); a result
  of a facade method is exposed automatically. Views and windows are **not** wrapped (the
  per-key path): `View.editor` / `Window.frame` are warning properties, and the editor reads
  the widget and the frame with `wx_view.widget_of(view)` / `wx_window.frame_of(window)`.
  `_deprecation.TRANSPARENT_MODULES` makes `report` skip the facade's own frames, so the
  warning names the plugin's line. Not wrapped yet: `Storage` and `Backend` (services objects
  with a few public extras).
- The new spellings that go with them: `Window.open_file` returns a `Pending[View]` (the editor
  keeps `then=` in 1.11, so its timing is unchanged); `WebDialog` is a `Pending` (`then(fn,
  on_error=None)`, `fn` runs soon after the call, never inside it, also for a closed dialog; the
  shielded `await` stays); `on_will_save(syntaxes=)`; `api` re-exports the backend error codes
  (`BACKEND_CRASHED`, `BACKEND_STOPPED`, `HANDLER_ERROR`, `METHOD_NOT_FOUND`,
  `REQUEST_CANCELLED`, `START_FAILED`). Every plugin gets its own `StoppedEvent` (and its own
  `TabGroup` per call), so a plugin that changed `frames` no longer changed what the others
  see; the editor copies the `args` of a toolbar button / toggle and of a margin marker when it
  takes them. Inside the editor an open request carries an error path (`OpenRequest.on_error`,
  `DocumentController.open_file(on_error=)`); merged reads (D-24) settle every waiter.
- Tests: `tests/api_deprecations.py` has one trigger per table row (`TRIGGERS`; rows whose
  detector is not built yet are in `PENDING`), `tests/test_api_deprecation.py` checks the table.

### Save participants (API 1.1.0)

`ctx.on_will_save(participant, *, order=100, syntaxes=None, timeout=None)` registers a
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

    ctx.on_will_save(sort_imports, order=10, syntaxes=["python"], timeout=5.0)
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

### Context keys of your own (API 1.1.0)

`ctx.set_context(key, value, *, view=None)` sets a **context key** that the `when` clauses
of your manifest's key bindings, menu entries and commands can test — a modal plugin binds
plain letters only outside its insert mode:

```jsonc
"keymap": [
  {"keys": ["j"], "command": "vim.feed", "args": {"key": "j"},
   "when": "editor_focus && vim.on && vim.mode != 'insert'"}
]
```

```python
ctx.set_context("vim.on", True)                     # global: every window
ctx.set_context("vim.mode", "normal", view=view)    # this tab only
```

- The key is in **your namespace**: `<plugin name>.<name>` (letters, digits, `_`, dots:
  `vim.ctrl.r`). The value is a bool, a number or a string; `None` removes the key. A key
  outside your namespace or another value raises `ValueError`.
- **Per view**: with `view=`, the value applies while that tab is the focused editor (or the
  active tab of its window while the focus is in a panel or the palette) and overrides a
  global value of the same key; it is forgotten when the tab closes.
- The editor reads the stored values on every key press — **no plugin code runs then**, so
  set the key when your state changes. A missing key is `None` (falsy) in `when`.
- Your keys vanish when the plugin stops. Document them in your README; the editor's key
  reference lists plugin keys only as `<plugin>.*`.

### Status bar fields (API 1.1.0)

`ctx.status_field(name, *, width=150, order=100, collapse_when_empty=False, on_click=None,
menu=None)` adds a field of your own to the status bar of every editor window (windows
opened later get it too) and returns an `api.StatusField`: `set(text, *, window=None)`,
`text`, `name`, `dispose()`.

```python
mode = ctx.status_field("mode", width=170, order=5)
cmdline = ctx.status_field("cmdline", width=420, order=6, collapse_when_empty=True)
mode.set("-- INSERT --")                      # every window
mode.set("NORMAL", window=c.window)           # one window
```

- `name`: letters, digits and `_`, unique among your fields (`ValueError` otherwise).
- `width` in pixels is **fixed**: the text stays readable however narrow the window is (the
  editor's message field gives way). With `collapse_when_empty` the field takes no room
  while its text is empty.
- `order` places it among the fields after the editor's own (message … git); lower is
  further left. The editor uses MicroPython board 10, debug session 20, Claude Code 40,
  review requests 50; ties keep creation order.
- A click on the field (while it shows text) calls `on_click()` or, with `menu`, pops up
  `menu()` = `[(label, command id), …]` — give one of them. Errors in them go to the
  Plugins log like any other callback.
- A window opened later starts with the text last set. The field is removed when the plugin
  stops (or with `dispose()`). For a short message use `window.status_message` instead.

### Undo groups across events (API 1.1.0)

`with view.edit(): …` groups the edits of one function. A modal editor needs more: in Vim
everything typed between `i` and `Esc` — many key presses, each its own event — is undone
at once. `view.begin_undo_group()` opens a group that stays open until you dispose of the
returned handle:

```python
self.insert_group = view.begin_undo_group()   # entering insert mode
...                                           # the user types; commands run
self.insert_group.dispose()                   # Esc: everything above is one undo step
```

- Every change of that view while the group is open — the user's typing, your edits,
  commands — becomes **one undo step**. Groups nest (`edit()`, `kind="text"` commands
  inside are fine); a handle ends exactly its own group, a second `dispose()` does nothing.
- Groups still open when your plugin stops are ended by the editor; a closed tab needs
  nothing. Close the group as soon as the session ends (another tab activated, the plugin
  switched off): an Undo while it is open takes back everything since it began.

### Typed text the key map cannot express (API 1.1.0)

Key bindings see keys (`ctrl+r`, `shift+;`, `j`). Some typed characters have no key a
binding could name: letters typed with **AltGr** (Windows / Linux) or **Option** (macOS) such
as `ą` or `å`, **dead-key** compositions (`´` then `e` = `é`), letters of other layouts. A
modal plugin must still stop them from being inserted in its normal mode — or use them (a
command line, a search pattern, Vim's `f` / `r` + a character).
`ctx.on_text_input(handler, *, when=None)` sees them:

```python
def typed(inp: api.TextInput) -> bool:
    eng = engines[inp.view.id]
    if eng.accepts_text():            # a command line, f / t / r waiting for a character
        eng.feed(inp.text)
        return True                   # consumed: nothing is inserted
    return eng.mode != "insert"       # normal mode: swallow it; insert mode: let it in

ctx.on_text_input(typed, when="vim.on")
```

- The handler gets **one character** (`inp.text`) typed into the **focused editor** that no
  key binding took, just before the editor inserts it; `True` consumes it, anything else
  lets the editor insert it.
- Not offered: keys with a binding, Enter, Tab, Backspace, Escape, Ctrl / Command
  combinations (bind those in the manifest), pasted text, input-method (IME) composition.
- `when` (a `when` clause over the window's context keys, yours included) keeps the editor
  from calling you for every character in modes you do not care about; a bad clause raises
  `ValueError`.
- It runs on the GUI thread for every character: decide at once, never wait. Handlers of all
  plugins run in registration order and the first `True` wins; an exception goes to the
  Plugins log and the character is inserted.
- If you can name the key, prefer a key binding (it shows in menus and the key reference).

### Scrolling by lines (API 1.1.0)

Lines in the API are **document lines**. On screen a wrapped line takes several **display
rows** and the lines of a closed fold take none, so scrolling speaks rows where it has to:

| Method | |
|---|---|
| `view.visible_lines() -> (first, last)` | the first and last document line on screen |
| `view.scroll_to_line(line, *, at="top")` | `line` at the top / in the `"center"` / at the `"bottom"` (its last row on the last row) — Vim's `zt` / `zz` / `zb` |
| `view.scroll_lines(n)` | scroll by `n` display rows, negative = up — Ctrl-E / Ctrl-Y |
| `view.page_lines() -> int` | display rows the view shows at once (≥ 1) |
| `view.shift_line(line, n) -> int` | the document line `n` display rows below (above) `line`'s first row, folds skipped, clamped |

None of them moves the caret. Ctrl-D (half a page down, the cursor moving as far as the
text) needs the last two — the page size and the row arithmetic across folds and wraps:

```python
def half_page_down(view: api.View, cursor_line: int, count: int = 1) -> int:
    delta = count * max(view.page_lines() // 2, 1)
    target = view.shift_line(cursor_line, delta)   # independent of the scroll position
    view.scroll_lines(delta)
    first, last = view.visible_lines()
    return min(max(target, first), last)           # the line to put the cursor on
```

### Hover and definition providers (API 1.2.0)

Two functions put your knowledge next to the language servers': what shows in the **hover
tip** (the mouse resting over text, or *LSP: Show Hover Info*, Ctrl+K Ctrl+I) and where
**Go to Definition** (F12, the editor's context menu) goes. Both work in files without a
language server too.

```python
import re
from untitled3000 import api

ISSUE = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")


def activate(ctx: api.PluginContext) -> None:
    def hover(view: api.View, pos: int) -> api.Hover | None:
        line = view.line_region(view.line_of(pos))           # GUI thread: read what you need
        text = view.substr(line)
        for m in ISSUE.finditer(text):
            if line.begin + m.start() <= pos <= line.begin + m.end():
                key = m.group()
                region = api.Region(line.begin + m.start(), line.begin + m.end())

                async def fetch() -> api.Hover:                 # the editor's asyncio loop
                    issue = await jira_issue(key)                 # no API calls in here
                    return api.Hover(f"**{key}** {issue.title}\n\n_{issue.status}_", region)

                return fetch()
        return None

    ctx.hover_provider(hover, globs=["*.py", "*.md"], timeout=2.0)

    def definition(view: api.View, pos: int) -> list[api.Location]:
        name = route_name_at(view, pos)                           # e.g. reverse('user-list')
        view_fn = ROUTES.get(name) if name else None
        if view_fn is None:
            return []
        return [api.Location(view_fn.path, view_fn.line, title=f"{name} → {view_fn.qualname}")]

    ctx.definition_provider(definition, syntaxes=["python", "html"])
```

- **`fn(view, pos)`** — `pos` is the character offset hovered (or at the caret). A hover
  provider returns `api.Hover(markdown, region=None)` or None; a definition provider a
  list of `api.Location(path, line, column=0, title=None)` (0-based line, column in
  characters) or None / `[]`. Either may return an **awaitable** instead.
- **Which files** — `syntaxes` (syntax ids) and `globs`: a glob without `/` matches the
  file name (`"*.html"`, `"urls.py"`), one with `/` the path relative to the project root
  (`"templates/**/*.html"`); `"**/templates/*.html"` matches anywhere. None = no
  restriction, both = both must hold; an untitled tab matches no glob. Case is ignored on
  Windows.
- **Threads and time** — `fn` runs on the GUI thread: return at once (a call over 50 ms is
  noted in the Plugins log). **Prefer async** for anything slow — a request, a query, a
  file scan: read what you need from `view` first, then return a coroutine; it runs on the
  editor's asyncio loop, where you must not call the API. All providers that apply are
  asked side by side, with the language server, and nothing waits on the GUI thread.
- **Timeouts and errors** — after `timeout` seconds (default 1 s for hovers, 2 s for
  definitions) a coroutine is cancelled and the provider skipped; so is one that raises or
  returns something else. Skips go to the **Plugins log** only (*Plugins: Show Log*),
  never to the status bar: a hover is not worth an error message.
- **Stale answers** — an answer is dropped when the mouse moved on, the caret moved, the
  text changed or another tab became active before it arrived.
- **How hovers merge** — the language server's text first, then each plugin's in
  plugin-name order; when there are several sources each gets a `── title ──` header (the
  manifest's title). Problems at that spot come before all of them. Markdown is shown as
  plain text exactly like a language server's (code blocks kept; emphasis, links and HTML
  entities reduced to text) — nothing is ever rendered as HTML, so text from issue
  trackers or databases is safe to pass on. `region` (character offsets) places the tip
  at its start when no language server answered.
- **How definitions merge** — the union of the language server's targets and the
  plugins' (server first, then plugin-name order), each file + line once (a plugin's
  title is kept for a target the server found too). One target opens at once, several are
  listed with your titles (and the place as a hint, previewed as you move), none says
  *No definition found*.
- **Mouse watching costs nothing** in tabs no hover provider applies to: the editor
  decides per tab when you register or dispose of a provider and when a tab's file or
  syntax changes.

### Outline providers, project files and fallback definitions (API 1.9.0)

Three additions for a plugin that understands a language the editor has no server for (the
PHP pack is the model). Everything is additive.

**Outline provider** — `ctx.outline_provider(fn, *, syntaxes, prefer=False, timeout=5.0)`
gives the Outline pane, Goto Anything `@` and the "you are here" marker an outline of your
own. `fn(source: OutlineSource) -> Sequence[OutlineItem] | None`; `OutlineSource` has
`text`, `syntax` and `path`; an `OutlineItem` has `name`, `kind` (one of
`api.OUTLINE_KINDS`: `class`, `interface`, `trait` (shown as an interface), `enum`,
`method`, `function`, `property`, `constant`, … — an unknown kind raises `ValueError` when
the item is built), `start` / `end` (the whole definition) and `name_start` / `name_end`
(where a click lands) as **character offsets** into `source.text`, `detail`,
`visibility` (`""`, `"public"`, `"protected"`, `"private"`) and nested `children`.

```python
def outline(source: api.OutlineSource) -> list[api.OutlineItem]:
    items = []
    for m in re.finditer(r"^class (\w+)", source.text, re.M):
        items.append(api.OutlineItem(m.group(1), "class", m.start(), m.end(),
                                     m.start(1), m.end(1)))
    return items

ctx.outline_provider(outline, syntaxes=["php"], prefer=True)
```

- **Thread** — `fn` runs in a **worker thread**, never on the GUI thread, so it may take a
  while — but it must not call the plugin API (`ctx`, `view`, `window`); work on the text it
  was given. It is not asked for large files.
- **Order** — the language server first, then the plugins' providers (plugin-name order, the
  first non-empty answer wins), then the editor's own outlines (Python, Markdown). A server
  that fails or answers with no symbols hands over to the next. `prefer=True` puts your
  provider *before* the server — for a parser that knows more than the server (visibility,
  signatures). `supports` for the pane is true wherever a provider matches.
- **Labels** — the pane shows the name followed by `detail` when it starts with `(` (a
  signature), `": "` (a type) or `" = "` (a value) — the same rule for language servers'
  symbols; other details are left out. `visibility` draws a coloured dot on the kind badge
  (green public, amber protected, red private).
- **Trouble** — an exception, a result that is not a list of `OutlineItem`, or a timeout skips
  your provider for that answer (the next source is asked) and is noted in the Plugins log
  once per kind. While you type, calls are **coalesced**: at most one call runs per file and
  one waits with the newest text, so a slow provider never makes the pane empty and an older
  answer never replaces a newer one; the `timeout` counts from the start of a call. A thread
  cannot be stopped: a provider that timed out is not asked again for that file while its old
  call still runs, so threads never pile up. At most 20000 items and
  64 nesting levels are used; offsets outside the text are clamped.
- **Refresh** — registering and disposing (the plugin is enabled, disabled, reloaded) drop
  the cached outlines and refresh a visible Outline pane; an answer for an older text is
  dropped.

**Project files** — `ctx.project_files(root=None) -> ProjectFiles | None` is the file index
the editor already keeps for Goto Anything, so a plugin never walks the disk again. It is
cheap, GUI thread, and returns at once: `ProjectFiles(root, paths, version, ready)` where
`paths` are relative with `/` (the index's own tuple, immutable: safe to hand to a worker
thread), `version` changes with the set of files and `ready` is False while the first scan
runs. Files the project ignores (`.gitignore`, `exclude`) are not listed, so `vendor/` and
`node_modules` usually are not. A window has one project folder; `root` defaults to the
active window's and may name the folder of another open window. None: no such project. While
a project is still opening the answer is empty with `ready=False`.

**Fallback definitions** — `ctx.definition_provider(fn, fallback=True)` is asked only after
the language server and the ordinary providers have all answered with nothing (or there are
none); its `timeout` starts then, and the usual staleness rules apply (caret moved, tab
changed, text edited: dropped). Use it for a cheap search of your own that must not add
targets next to a server's exact answer.

### Completion providers (API 1.3.0)

`ctx.completion_provider` puts your words into the editor's **completion list** — the
same popup as the language server's, one list filtered and sorted as the user types — also
in files without a language server. The provider is asked when the user starts a word
(with `lsp.auto_complete` on), on *LSP: Show Completions* (Ctrl+Space) and after one of
your `trigger_characters`. An SQL client offering the table names of the connected
database, and the columns after `table.`, from its backend:

```python
import re
from untitled3000 import api

TABLE_DOT = re.compile(r"(\w+)\.\w*$")


def activate(ctx: api.PluginContext) -> None:
    backend = ctx.backend("main")

    def complete(view: api.View, pos: int):
        line = view.line_region(view.line_of(pos))
        before = view.substr(api.Region(line.begin, pos))  # GUI thread: read what you need
        m = TABLE_DOT.search(before)

        async def ask():                                    # the editor's asyncio loop
            if m:                                           # users.| → its columns
                cols = await backend.request("columns", {"table": m.group(1)})
                return [api.CompletionItem(c["name"], "field", detail=c["type"]) for c in cols]
            tables = await backend.request("tables")
            return [
                api.CompletionItem(
                    t["name"],
                    "class",
                    detail="view" if t["is_view"] else "table",
                    documentation=f"`{t['schema']}.{t['name']}` — **{t['rows']}** rows",
                )
                for t in tables
            ]

        return ask()

    ctx.completion_provider(complete, syntaxes=["sql"], trigger_characters=["."], timeout=2.0)
```

- **`fn(view, pos)`** — `pos` is the caret's character offset. Return a list of
  `api.CompletionItem` (or None / `[]`: nothing here), or an **awaitable** of it. Keep
  the synchronous part cheap — it runs on the GUI thread whenever the user starts a word
  (a call over 50 ms is noted in the Plugins log); a coroutine runs on the editor's
  asyncio loop, where awaiting your `Backend.request` is fine but no other API call is.
- **`CompletionItem(label, kind="text", detail=None, documentation=None,
  insert_text=None, replace=None, sort_text=None, filter_text=None)`** (frozen) —
  `kind` picks the badge the language server's items use (`api.COMPLETION_KINDS`:
  `"keyword"`, `"function"`, `"method"`, `"field"`, `"variable"`, `"class"`, `"module"`,
  `"property"`, `"value"`, `"snippet"`, `"file"`, … the protocol's kinds); `detail` is
  shown right of the label, `documentation` (Markdown, shown as plain text) in the box
  below the list, followed by `— <your plugin's title>`. `insert_text` defaults to the
  label; with `kind="snippet"` it is snippet syntax (`count(${1:column})`: the
  placeholder is selected after inserting). `filter_text` is what the typed text is
  matched against (default: the label).
- **What is replaced** — the identifier characters before the caret (letters, digits,
  `_`), unless `replace` gives a `Region` (character offsets) on the caret's line that
  contains the caret: then that whole region, also the part after the caret — e.g.
  `Region(start_of_quote, end_of_word)` for `"my ta|ble"`. The typed text is matched from
  the region's start. A region elsewhere is ignored (the word is replaced; noted in the
  Plugins log once).
- **Which files** — `syntaxes` / `globs` as for hover providers.
- **Triggers** — `trigger_characters` are single characters (`["."]`, `[" "]` …); after
  one only the providers that declared it (and the language server, if it did) are asked.
  Typing on filters the list without asking again; the list (and any question still open)
  ends when the caret leaves the word — another line, before the word's start, a
  character that is neither a word character nor a trigger — another tab or Esc.
- **How the lists merge** — the language server's items and every provider's (in
  plugin-name order) form one list; a plugin item with the label and inserted text of an
  item before it is left out. It is ranked by how well each item matches the typed text,
  then by `sort_text` (default: the label) — compared with the language server's sort
  texts, so your items interleave with its; give `sort_text="0…"` to come first among
  equal matches. Nothing typed yet (after a trigger character, or Ctrl+Space): sort text
  alone.
- **Slow, failing, stale** — the list shows what has arrived and takes later answers as
  they come; nothing waits on the GUI thread. A provider that raises, returns something
  else than a list of `CompletionItem` or exceeds `timeout` (seconds, default 1) is
  skipped for that request — noted in the Plugins log **once** per kind of trouble (it is
  asked as the user types), never in the status bar. When the list ends before your
  coroutine finished, the coroutine is cancelled (a backend request with it) and its
  answer dropped. At most 5000 items of one answer are used.

### Web views (API 1.2.0)

Your own HTML / JS UI — a results grid, a form, a 3D viewer, a waveform on a canvas — in a
**dockable pane** or a **modal dialog**. The pages come from your plugin's `web/` folder
only, served by the editor (ES modules, `fetch` of your own JSON / wasm files work), with
**no network** and no `eval` (a strict CSP the editor adds to every page). Design and
internals: [web views](webviews.md).

```
myplugin/
  plugin.json
  main.py
  web/
    index.html        <script type="module" src="main.js"></script>
    main.js           import { grid } from "./lib/grid.js";
    lib/grid.js
    connect.html
```

```python
def activate(ctx: api.PluginContext) -> None:
    results = ctx.web_pane("results", title="SQL Results", placement="bottom")

    def from_page(msg: dict) -> None:           # u3k.post(...) in the page
        if msg.get("kind") == "rerun":
            run_query(msg["sql"])

    results.on_message(from_page)

    def show_rows(rows: list) -> None:
        results.post({"kind": "rows", "rows": rows})   # → u3k.onMessage in the page
        results.focus()

    @ctx.command("sql_client.connect", title="SQL: Connect…")
    def connect(c: api.CommandContext) -> None:
        dialog = c.window.web_dialog("web/connect.html", title="Connect",
                                     size=(480, 320), data={"hosts": ["db1", "db2"]})
        dialog.then(lambda result: result and open_connection(result))
```

```js
// web/main.js — window.u3k is always there, before your scripts run
u3k.onMessage((msg) => { if (msg.kind === "rows") render(msg.rows); });
document.querySelector("#rerun").onclick = () => u3k.post({ kind: "rerun", sql: editor.value });
u3k.setState({ sql: editor.value });     // comes back as u3k.state after a restart

// web/connect.js (dialog)
form.onsubmit = () => u3k.close({ host: form.host.value });   // Escape → null
```

- **`ctx.web_pane(pane_id, *, title=None, entry=None, placement=None, width=None)`** →
  `WebSurface`. `pane_id`: `[a-z][a-z0-9_]*`, unique among your panes; `title` is required
  unless the pane is declared (below); `entry` default `"web/index.html"`; `placement`:
  `"right"` (default), `"left"` or `"bottom"` — where it docks the first time (hidden at
  first); `width` (API 1.10.0): the first width of a right pane (see [The API](#the-api-untitled3000api-version-1100) overview).
  Every window gets the pane (dock, float, stack it like the editor's panes; the layout
  keeps its place, also while your plugin is off) and a **View** menu entry. The command
  **`plugins.toggle_pane`** with `{"pane": "<your name>.<pane_id>"}` shows / hides it —
  bind it in your manifest's `keymap`; it starts your plugin first if it is not running.
  The page loads when the pane is first shown (a web view costs ~0.4 s once), never at
  startup otherwise.
- **Declared panes** (`contributes.panes` in `plugin.json`): a pane made only in
  `activate` has no *View* entry until your plugin runs. Declare it and its entry (and the
  row in *Plugins: Toggle Pane…*) is there from the start; showing it starts your plugin.
  Right after `activate` the editor makes every declared pane you did not make yourself, so
  `ctx.web_pane("results")` (no other arguments) just returns it — the manifest's title /
  entry / placement unless you pass others when you make it first. A window whose saved
  layout shows a declared pane starts your plugin shortly after startup, so the pane comes
  back where it was.

  ```jsonc
  "contributes": {
    "panes": [{"id": "results", "title": "SQL Results", "entry": "web/results.html",
               "placement": "bottom"}]
  }
  ```
- **`window.web_dialog(entry, *, title, size=(640, 480), data=None)`** → `WebDialog`,
  returned at once: the dialog is modal for the user (the editor's windows take no input)
  but nothing waits. The page reads `u3k.data` and ends with `u3k.close(result)`; Escape,
  the close button or your plugin stopping give `None`. Get the result with
  `dialog.then(fn, on_error=None)` (GUI thread; the dialog is a `Pending` since 1.11.0, so `fn`
  runs soon after the call, never inside it) or `result = await dialog` in a coroutine you run with
  `ctx.run_async(...)`. `dialog.done`, `dialog.result()`, `dialog.close(result)`.
  Cancelling the coroutine that awaits it (`asyncio.wait_for`, `Task.cancel()`) does not
  close the dialog — the user still answers it; call `dialog.close()` yourself if you give
  up. Cancelling `dialog.future()` closes it with `None`.
- **`WebSurface`** (panes and dialogs): `id`, `post(message)` (any JSON value; waits until
  the page has loaded — the newest 1000; a pane's goes to its page in every window),
  `on_message(fn) -> Disposable`, `state` / `set_state(obj)` (JSON, ≤ 512 KB; a pane's is saved in the
  window's session — the page reads it as `u3k.state`), `reload()`, `focus()` (show the pane
  and put the keyboard into the page), `visible`, `on_visible(fn) -> Disposable` (1.3.0,
  [below](#visibility-of-a-page-api-130)). Messages from a page are limited to 4 MB
  (`api.MAX_MESSAGE_BYTES`); bigger ones are dropped and logged — binary data up to 64 MB
  goes with `u3k.postBlob(name, blob)` → `on_blob(fn(name, data: bytes)) -> Disposable`
  (1.3.0: a screenshot of a big 3D view, an exported file; sent in chunks over the bridge).
- **The page** (`window.u3k`): `post(msg)`, `onMessage(fn)` (returns an unsubscribe
  function; messages wait for the first handler, which gets them at once, inside the
  `onMessage` call — register it after the document is parsed: a module script, `defer`,
  or `DOMContentLoaded`), `state`, `setState(obj)`, `data`,
  `close(result)`, `isDialog`, `theme` (`{name, dark, vars}`), `onTheme(fn)` and (1.3.0)
  `postBlob(name, blob)` (a `Blob`, `ArrayBuffer` or typed array; a promise that resolves
  once it is sent, rejects over 64 MiB or for a bad name). Style with
  the CSS variables the editor sets on `<html>` and keeps in step with its theme:
  `--u3k-bg`, `--u3k-fg`, `--u3k-muted`, `--u3k-border`, `--u3k-accent`,
  `--u3k-selection`, `--u3k-hover`, `--u3k-panel-bg` / `-fg`, `--u3k-input-bg` / `-fg`,
  `--u3k-error`, `--u3k-warning`, `--u3k-info`, `--u3k-success`, `--u3k-font`,
  `--u3k-font-size`, `--u3k-mono`, `--u3k-mono-size`; `<html data-theme="dark|light">`.
- **What a page may do**: load anything from your `web/` folder (relative URLs; `../`
  never leaves it) — scripts, ES modules, styles, images, fonts, JSON, wasm; inline styles;
  workers and `blob:` / `data:` images. **Not**: the network (`fetch("https://…")` is
  blocked — do HTTP in Python and `post` the result), inline `<script>` code or `onclick=`
  attributes (put code in `.js` files), `eval` / `new Function`, frames. **WebAssembly**:
  add `"web": {"wasm": true}` to `plugin.json`. Links to `http(s)` / `mailto` the user
  clicks open in the browser; `window.open` or `location = …` from script without a click
  opens nothing (refused, logged).
- **Keys**: a focused page gets typing, Tab, Enter, Escape, arrows and Ctrl+A / C / V / X /
  Z / Y; the editor's other shortcuts (Ctrl+Shift+P, Ctrl+K …, Ctrl+W, Ctrl+Tab, F-keys)
  still work. To keep one of them in your page, call `event.preventDefault()` in your own
  `keydown` handler.
- Errors in the page (uncaught exceptions, CSP violations) go to the **Plugins log**. To
  inspect a page, set `"plugins.web_dev_tools": true`: the right-click menu then has
  *Inspect* (developer tools, console).
- Without a web view engine (Linux without WebKitGTK, Windows without WebView2) the pane or
  dialog says what is missing; your calls still work, messages are dropped (logged once).
- Everything goes when your plugin stops: panes are removed (their place is kept), open
  dialogs close with `None`.

### Visibility of a page (API 1.3.0)

A page nobody sees does not need fresh data: `surface.visible` is true while the page is on
screen, and `surface.on_visible(fn)` calls `fn(visible: bool)` each time that changes —
on the GUI thread, once things settled (one call per event-loop turn), only for real
changes. Added to your subscriptions; `dispose()` removes the handler.

- **A pane**: shown, not hidden behind another tab of its dock, its window not minimised
  (in any window).
- **A tab's preview** (its surface): the preview is shown in its tab (not collapsed, not on
  *Edit*), the tab is the selected one of its group, the window is not minimised.
- **A dialog**: until it closes (then `False`).

```python
pane = ctx.web_pane("monitor", title="Serial Monitor", placement="bottom")
pending: list[str] = []

def got_line(line: str) -> None:              # from your backend, many per second
    if pane.visible:
        pane.post({"lines": [line]})
    else:
        pending.append(line)                  # keep it (bounded) for later

def visible(now: bool) -> None:
    if now and pending:
        pane.post({"lines": pending[-5000:]})
        pending.clear()

pane.on_visible(visible)
```

Before 1.3.0 `visible` was true for a pane shown in a minimised window, and for a preview
whose tab was in the background.

### Tree views (API 1.3.0)

A **native tree** in a dockable pane — a database browser (connection → schema → tables →
columns), a list of signals, issues — drawn by the editor like its own side-bar trees
(the same control as *Files* and *Outline*: arrow keys, Enter, theme colours,
icons sharp at every display scale, an optional filter box). You only say what the items
are; the editor asks for them **lazily** (a level when it is first shown) and keeps the
expanded rows, the selection and the scroll position — across refreshes and, per window,
in the session.

```python
class Databases(api.TreeDataProvider):
    def children(self, parent: api.TreeItem | None):
        if parent is None:                       # the top level
            return [api.TreeItem(c.name, c.name, icon="database", collapsible=True,
                                 context="connection") for c in connections()]
        if parent.context == "connection":       # slow: a coroutine, "Loading…" meanwhile
            return self.tables(parent)
        return [api.TreeItem(f"{parent.id}/{c.name}", c.name, description=c.type,
                             icon="key" if c.pk else "column") for c in columns(parent)]

    async def tables(self, parent: api.TreeItem) -> list[api.TreeItem]:
        rows = await fetch_tables(parent.id)     # on the editor's asyncio loop
        return [api.TreeItem(f"{parent.id}/{t}", t, icon="table", collapsible=True,
                             context="table", data={"conn": parent.id, "table": t})
                for t in rows]

    def on_activate(self, item: api.TreeItem) -> None:   # double-click / Enter
        if item.context == "table":
            open_select(item.data)


def activate(ctx: api.PluginContext) -> None:
    tree = ctx.tree_view("databases", title="Databases", provider=Databases(),
                         show_filter=True)

    @ctx.command("sql.drop_table", title="SQL: Drop Table…")
    def drop_table(c: api.CommandContext, item: dict | None = None) -> None:
        if item:                                 # from the tree's context menu
            drop(item["data"]["conn"], item["data"]["table"])
            tree.refresh(item["data"]["conn"])  # its parent: the tables again
```

```jsonc
"contributes": {
  "tree_views": [{"id": "databases", "title": "Databases", "placement": "left"}],
  "menus": {
    "tree/sql.databases": [
      {"command": "sql.new_query", "caption": "New Query"},
      {"command": "sql.drop_table", "caption": "Drop Table…",
       "when": "tree_item_context == 'table'", "group": "danger"}
    ]
  }
}
```

- **`ctx.tree_view(view_id, *, title=None, provider, placement=None, show_filter=False,
  width=None)`**
  → `TreeView`. `view_id`: `[a-z][a-z0-9_]*`, unique among your panes and tree views (both
  are panes: key `<plugin>.<view_id>`); `title` is required unless the view is declared in
  `contributes.tree_views` (whose `title` / `placement` are then the defaults);
  `placement`: `"left"` (default), `"right"` or `"bottom"` — where it docks the first time
  (hidden at first); `width` (API 1.10.0, DIPs): the first width of a `"right"` view, as for
  a web pane. Like a web pane: every window gets it and a *View* menu entry,
  **`plugins.toggle_pane`** with `{"pane": "<plugin>.<view_id>"}` shows / hides it, the
  layout keeps its place while your plugin is off; a declared view's entry is there before
  your plugin runs and showing it starts the plugin — **make the declared view in
  `activate`** (the editor cannot make it without your provider; a missing one is logged).
  The provider is first asked when the pane is first shown.
- **`TreeItem(id, label, *, description=None, icon=None, tooltip=None, collapsible=False,
  expanded=False, context=None, data=None)`** (frozen). `id` must be unique **in the whole
  view** and stable across refreshes — the state, `reveal` and the session go by it (a
  path like `"db1/public/users"` is a good id). `description` is shown after the label
  (`users — 1,204 rows`); `icon` is a name of `api.TREE_ICONS`: `folder`, `file`,
  `database`, `schema`, `server`, `table`, `view`, `column`, `key`, `index`, `sequence`,
  `function`, `trigger`, `user`, `lock`, `signal`, `bus`, `issue`, `bug`, `task`,
  `warning`, `error`, `info`, `check`, `circle`, `dot`, `star`, `play` (drawn in colours
  that suit the theme); `collapsible`: it has (or may have) children, asked for when it is
  first expanded; `expanded`: shown expanded the first time (afterwards the user's choice
  wins); `context`: a string for `when` clauses of the context menu; `data`: a JSON value
  (≤ 64 KB), given back to commands. A bad item (wrong type, unknown icon, two siblings
  with one id) turns its level into an error row and is logged.
- **`TreeDataProvider`** — subclass it: `children(parent) -> Sequence[TreeItem] |
  Awaitable[...]` (None = the top level). A list is shown at once; an awaitable (a
  coroutine) runs on the editor's asyncio loop with a *Loading…* row meanwhile — never
  block the GUI thread here, use a coroutine (or `asyncio.to_thread` inside one) for
  anything slow. An exception shows `Error: <message>` under the parent and goes to the
  Plugins log; expanding the item again (after a collapse) asks again. Optional hooks, on
  the GUI thread: `on_select(item)` (also after `reveal(select=True)`),
  `on_activate(item)` (double-click / Enter; a collapsible item also expands / collapses),
  `on_expand(item)` (the user expanded it — not the editor restoring the state).
- **`TreeView`** — `id`, `title` (settable: the pane's caption), `refresh(item=None)`
  (`item`: a `TreeItem` or its id; None: everything) asks again for the children of
  `item` — the rows stay until the answer is there, rows with the same id keep their
  place, expansion and selection; expanded rows below are asked again too, collapsed ones
  when next expanded; to change an item's own label, refresh its parent. It returns a
  [`Pending[None]`](#host-services-api-130), done once `item`'s new children are shown
  (at once when nothing was loaded). `reveal(item, *, select=True, expand=True)` shows the
  pane in the active window, expands the ancestors and scrolls to the item — `item` is a
  loaded `TreeItem` / id, or the **path of ids** from the top (`["db1", "db1/public",
  "db1/public/users"]`), whose levels are asked for on the way; it returns a
  `Pending[TreeItem | None]`: the item once it is shown, None when it is not there (or a
  newer reveal came first) — `tree.refresh(conn).then(lambda _: tree.reveal(path))`.
  `selection` (the active window's selected `TreeItem` or None), `set_message(text |
  None)` (a line above the tree: an empty state, "Not connected"), `focus()`, `visible` /
  `on_visible(fn)` (like a [web pane](#visibility-of-a-page-api-130)), `dispose()`.
- **Context menu** (right-click): the entries of
  `contributes.menus` → `"tree/<plugin>.<view_id>"` — of your manifest or another
  plugin's — whose `when` holds; `when` sees the window's keys plus `tree_view` (the
  view's key) and `tree_item_context` (the item's `context`). `caption` defaults to the
  command's title; entries of one `group` stand together, separators between groups. The
  command runs with the entry's `args` plus **`item`** = `{"id", "label", "context",
  "data", "view"}` — declare an `item` parameter (`c.source == "context_menu"`).
- **Filter box** (`show_filter=True`): shows the loaded items whose label contains the
  typed text (case ignored) with their ancestors, expanded; it does not load anything.
  Down / Enter go into the tree, Escape clears it.
- **State**: expanded ids, items collapsed by the user although `expanded=True`, the
  selection and the first visible row, per window, by id — kept while your plugin is off
  and in the window's session (`misc.tree_views`, up to 5000 ids per view). After a
  restart the rows expand again as their levels arrive.

### Preview providers and tab toolbars (API 1.2.0)

A **preview provider** shows a page of your plugin next to the editor (or below it) in the
tabs it applies to — exactly like the editor's Markdown preview, which is one too: a 3D
view of a CAD script, the plan of a SQL query, a rendered diagram. The editor does the
layouts, the bar at the bottom of the tab, the keys, the sash and the memory per tab; you
supply the page (from `web/`, as for [web views](#web-views-api-120)) and a session object
that hears the tab.

```python
from untitled3000 import api


class ModelView(api.PreviewSession):
    def __init__(self, view: api.View, surface: api.WebSurface) -> None:
        self.surface = surface
        surface.on_message(self.picked)              # u3k.post({...}) from the page
        self.text_changed(view)

    def text_changed(self, view: api.View) -> None:  # debounced, only while shown
        self.surface.post({"model": compile_model(view.text())})

    def caret_moved(self, view: api.View, pos: int) -> None:
        self.surface.post({"highlight": part_at(view, pos)})

    def picked(self, msg: object) -> None: ...


def activate(ctx: api.PluginContext) -> None:
    ctx.preview_provider(
        "model",
        title="Model",
        entry="web/viewer.html",
        globs=["*.scad"],
        placement="side",            # or "bottom": the preview below the editor
        mode="always",               # or "toggle" (default): shown on request
        factory=ModelView,           # factory(view, surface) -> session | None
        debounce_ms=300,
    )
```

- **Modes** — `"toggle"`: the tab gets the bar *Edit* | *<title>* at the bottom;
  *View: Toggle Preview* (Ctrl+K, Ctrl+V) switches between the editor and the preview,
  *View: Toggle Side-by-Side Preview* (Ctrl+K, Ctrl+Shift+V) shows both — split side by
  side (`placement="side"`) or one above the other (`"bottom"`). `"always"`: split from
  the start; *View: Toggle Preview Panel* (Ctrl+K, Ctrl+Alt+V — or Ctrl+K, Ctrl+V, or the
  bar's *Hide* / *Show* button) collapses / expands the preview.
- **Memory per tab** — layout, which side is shown, the sash, collapsed and the page's own
  state (`u3k.setState` / `surface.set_state`) are kept with the tab in the session, also
  for untitled tabs. While your plugin is off the tab shows the editor and keeps that
  state for when it comes back.
- **Lazy** — nothing is created when a file is opened: `factory(view, surface)` runs (and
  the web view is made, ~0.4 s for the first one) the first time a tab shows the preview;
  an `always` preview of a tab opened in the background waits until the tab is shown.
- **The session** (`api.PreviewSession` — subclass it or return any object with some of
  these methods; all optional, all on the GUI thread, exceptions to the Plugins log):
  `text_changed(view)` — `debounce_ms` (0..10000, default 300) after the last edit, only
  while the preview is shown, and once when it is shown again after edits;
  `caret_moved(view, pos)` — at most every 100 ms, the newest character offset, only while
  shown; `saved(view)`; `shown()` (also right after the factory) / `hidden()`;
  `dispose()` — the tab closed, the user chose another preview or your plugin stopped.
  Return None from the factory when you only need the surface.
- **The surface** is a `WebSurface` per tab (`id` = `<plugin>.<provider id>.<view id>`):
  `post`, `on_message`, `state` (the tab's, kept in the session), `reload()`, `focus()`
  (shows the tab and the preview and puts the keyboard into it), `visible`. The page is a
  normal plugin page (`u3k.post`, `u3k.onMessage`, theme variables, editor keys handed
  back).
- **Several providers for one tab** (yours and the Markdown preview for `*.md`, say): the
  tab shows the one the user picked with *View: Choose Preview…*, else the editor's own
  first, then by plugin name. Selectors (`syntaxes`, `globs`) as for
  [hover providers](#hover-and-definition-providers-api-120).

A **tab toolbar** is a row of native controls above the editor of matching tabs — the
connection and database of a SQL file, Run / Cancel, a read-only flag:

```python
def activate(ctx: api.PluginContext) -> None:
    def connections(view: api.View) -> list[str]:
        return [c.name for c in load_connections()]

    def use(view: api.View, name: str) -> None:
        CONNECTION[view.id] = name
        bar.set_value(view, "state", f"connected to {name}")

    bar = ctx.tab_toolbar("sql", globs=["*.sql"], items=[
        api.ToolbarChoice("conn", choices=connections, on_change=use, tooltip="Connection"),
        api.ToolbarButton("run", "Run", command="sql_client.run", icon="web/run.svg",
                          when="sql_client.connected"),
        api.ToolbarButton("cancel", "Cancel", command="sql_client.cancel",
                          when="sql_client.running"),
        api.ToolbarToggle("ro", "Read-only", command="sql_client.toggle_read_only",
                          checked=lambda view: READ_ONLY.get(view.id, True)),
        api.ToolbarLabel("state", "not connected"),
    ])
```

- Items (frozen dataclasses; ids lower case letters, digits, `_`, unique in the bar):
  `ToolbarButton(id, label, *, command, args=None, icon=None, tooltip=None, when=None)` —
  runs `command` for its tab (the tab becomes the active one; `ctx.source == "toolbar"`),
  disabled while `when` (a [context-key](#context-keys-of-your-own-api-110) expression)
  does not hold; `icon`: a `.png` / `.svg` of your plugin (path relative to its folder).
  `ToolbarChoice(id, *, choices, on_change, tooltip=None, width=None)` — `choices` a list
  or `fn(view) -> list`, `on_change(view, value)` when the user picks.
  `ToolbarLabel(id, text)`. `ToolbarToggle(id, label, *, command, checked, args=None,
  tooltip=None)` — pressed while `checked(view)`; a click runs `command`.
- `TabToolbar.set_value(view, item_id, value)` — per tab: a label's / button's text, the
  choice's selected entry (kept while it is not among the choices), a toggle's state
  (until `checked` is read again). `update(view=None)` re-reads callable `choices`,
  `checked` and the `when` clauses (they are also re-read when the tab is shown, after a
  toolbar action and when you call `ctx.set_context`). `dispose()` removes the bar.
- Themed with the editor's chrome colours; Tab moves through the controls, Escape returns
  to the editor. Built one moment after the tab (never slowing down opening a file).

### Preview providers: layout, content, preview-only tabs (API 1.3.0)

**The layout of a tab's preview, read and changed by the plugin.** `ctx.preview_provider`
returns a `PreviewProvider` (still a `Disposable`: `dispose()` removes the provider as
before). Its methods take the tab's `View` and act only where the tab shows *this*
provider's preview (not where it does not apply or the user chose another one: None /
False):

- `state(view) -> PreviewLayoutState | None` — readable before the preview was ever shown;
- `show(view, *, layout=None) -> bool` — `toggle` mode: the preview side of the tabs layout,
  or both when the tab is split (`layout="split"` / `"tabs"` also picks the layout);
  `always` mode: expand a collapsed preview. Never takes the keyboard focus
  (`surface.focus()` does);
- `hide(view) -> bool` — back to the editor alone (`always`: collapsed; a split goes back
  to the tabs layout on *Edit*).

`PreviewLayoutState` (frozen): `provider` (your key), `mode`, `layout` (`"tabs"` /
`"split"`, the one in effect — always `"split"` for `always`), `shown` (`"edit"` /
`"preview"`: the side of the tabs layout), `collapsed`, `editor_visible`,
`preview_visible` (what the tab shows when it is selected — a background tab keeps its
layout; `surface.visible` says whether the page is on screen) and `preview_only`.

The session hears every change — the user's keys, menu and bar, and your own
`show` / `hide` (not a drag of the divider) — in **`layout_changed(state)`**, after
`shown()` / `hidden()`. The change that shows the preview for the first time comes right
after the factory, so the session hears it too.

A SQL client with an `always` results panel below the query, a *Results* toggle in its tab
toolbar that shows whether the panel is open, and the panel opening when a query runs:

```python
class Results(api.PreviewSession):
    def __init__(self, view: api.View, surface: api.WebSurface) -> None:
        self.view = view

    def layout_changed(self, state: api.PreviewLayoutState) -> None:
        bar.update(self.view)                  # the toggle reads `checked` again


def activate(ctx: api.PluginContext) -> None:
    global bar
    results = ctx.preview_provider("results", title="Results", globs=["*.sql"],
                                   placement="bottom", mode="always", factory=Results)

    def is_open(view: api.View) -> bool:
        state = results.state(view)
        return state is not None and state.preview_visible

    bar = ctx.tab_toolbar("sql", globs=["*.sql"], items=[
        api.ToolbarButton("run", "Run", command="sql_client.run"),
        api.ToolbarToggle("results", "Results", command="sql_client.toggle_results",
                          checked=is_open),
    ])

    @ctx.command("sql_client.toggle_results", title="SQL: Toggle Results", kind="text")
    def toggle_results(c: api.CommandContext) -> None:
        """Show / hide the results panel of this tab."""
        view = c.view
        if is_open(view):
            results.hide(view)
        else:
            results.show(view)

    @ctx.command("sql_client.run", title="SQL: Run", kind="text")
    def run(c: api.CommandContext) -> None:
        """Run the query and show the results."""
        results.show(c.view)                   # expands a collapsed panel; keeps the focus
        ...
```

**Content conditions** — a provider for some files of a syntax only: a CAD preview for the
Python files that import `cadquery` or `build123d`, a diagram for the YAML files that are
CI pipelines. On top of `syntaxes` / `globs`:

```python
def mentions_parts(view: api.View) -> bool:      # cheap: the first 4 KB only
    head = view.substr(api.Region(0, min(view.length(), 4096)))
    return "show_object(" in head or "export_" in head

ctx.preview_provider(
    "model", title="Model", syntaxes=["python"], placement="side", mode="always",
    content=r"^\s*(import|from)\s+(cadquery|build123d)\b",   # searched in the first 64 KB
    applies=mentions_parts,                                    # optional, after `content`
    factory=ModelView,
)
```

- `content`: a regular expression (`str`, ≤ 1000 characters, compiled with
  `re.MULTILINE`) searched in the first 64 KB of the text; `applies(view) -> bool`: your
  own check. Both given: both must hold (`applies` is asked only when `content` matched).
- **Cost rule**: both run on the GUI thread, for every tab the selectors match — keep
  `applies` well under a millisecond (the start of the text, never a parse of the whole
  file); a call slower than 50 ms is logged once. An exception counts as "does not apply"
  (logged once).
- **When**: on opening the tab (and when a provider is added or the tab's syntax changes),
  after every save, and 500 ms after the last edit. The answer is kept in between, so
  typing costs nothing. When it flips, the bar and the preview come or go (the session is
  disposed of; the tab keeps its layout for when it comes back); *View: Toggle Preview*
  in a tab where nothing applies says *No preview for this tab*, as before.

**Preview-only tabs** — files your preview *is* the tab of: a waveform dump, a binary
model, a database file. Such a file is never read into the editor (any size, binary
too):

```python
class Waves(api.PreviewSession):
    def __init__(self, view: api.View, surface: api.WebSurface) -> None:
        self.surface = surface
        self.load(view)

    def load(self, view: api.View) -> None:
        path = view.path                               # view.text() is "" here
        ctx.run_async(lambda: parse_vcd(path),         # read it off the GUI thread
                      on_done=lambda model: self.surface.post({"model": model}))

    def file_changed(self, view: api.View) -> None:    # rewritten by the simulator
        self.load(view)


ctx.preview_provider("waves", title="Waves", preview_only=["*.vcd", "*.fst"],
                     factory=Waves)
```

- `preview_only`: globs, as `globs`. Opening a matching file (*File: Open*, the sidebar,
  Goto Anything, `window.open_file`) gives a tab with your preview alone — no editor, no
  bar; it has the file's title and path, its place in the session, *Reveal in Sidebar*,
  closes as usual, is never dirty and never saved (*Save* does nothing). The layout
  commands do nothing there; `PreviewProvider.state(view).preview_only` is true and
  `hide` returns False.
- `PreviewSession.file_changed(view)` — the file changed on disk (or *File: Reload* ran):
  read it again. A preview-only tab gets no `text_changed`, `saved` or `caret_moved`.
- *File: Reopen as Text* (`file.reopen_as_text`) puts the file into the editor instead,
  in the same place; your provider then applies to it as to any tab its selectors match
  (the `preview_only` files included). With `preview_only` and neither `syntaxes` nor
  `globs` your provider applies only to those files. Content conditions are not checked
  for them.
- The session remembers a preview-only tab (`"preview_only": "<plugin>.<id>"`): restored
  while your plugin is not running yet (or after it was uninstalled), the tab says which
  plugin shows it, offers *Open as Text*, and shows the preview as soon as your provider
  is registered. A file opened *before* your plugin runs is opened as text — activate on
  `on_startup` when files may be opened right at startup.

### Per-tab state (API 1.2.0)

Remember something **per tab** — the connection a SQL console runs against, a Vim mark —
across restarts: `view.set_state({...})` stores a JSON object with the tab, the session
saves it (hot exit included, **untitled tabs too**: an empty untitled tab you keep state for
comes back as well, clean), `view.get_state()` returns a copy (`{}` when none).

```python
@ctx.command("sql_client.new_console", title="SQL: New Console")
def new_console(c: api.CommandContext) -> None:
    c.window.new_file(title="SQL console", syntax="sql", state={"connection": "dev"})

def run_query(c: api.CommandContext) -> None:
    conn = c.view.get_state().get("connection")      # what this tab runs against
```

- **Your own namespace**: each plugin sees and changes only its own object of a tab.
  `set_state({})` removes it. A JSON object (dict with string keys, JSON values; no NaN),
  at most 512 KB as JSON (`api.MAX_STATE_BYTES`) — else `TypeError` / `ValueError`. A copy
  is stored: change your dict and set it again.
- `window.new_file(..., state={...})` sets it **before** anyone hears of the tab
  (`file_opened`); a tab restored from the session has it before its `file_opened` too.
- It stays with the tab (moved to another group, *Save As*), survives disabling your plugin
  and is removed when your plugin is **uninstalled**.
- Session format: `"plugin_state": {"<plugin>": {...}}` per tab ([sessions](sessions.md#plugins-state-per-tab)).

### Editor events (API 1.2.0)

`ctx.events.on("text_changed", fn)` and `ctx.events.on("caret_moved", fn)` follow typing
in every tab of every window:

- **`text_changed`** — a tab's text changed: `event.view`, `event.path`. **Debounced** per
  tab: one event when typing pauses for `plugins.text_changed_delay_ms` (default 300 ms),
  not one per key. Re-lint, re-parse or refresh a preview here.
- **`caret_moved`** — a tab's caret or selection moved: `event.view`, `event.path`,
  `event.pos` (the main caret's character offset). **Throttled** per tab: at most one per
  50 ms; the last position of a burst always arrives. An update that moved nothing is not
  reported.
- **No cost while nobody listens**: the editor watches its editors for these only from the
  first `on(...)` to the last subscription disposed. Handlers run after the edit / move
  (never inside it) on the GUI thread — keep them quick, do slow work with `run_async`.

- **`text_edited`** (API 1.7.0) — **every edit**, one event each, in order: `event.view`,
  `event.path`, `event.edit`, an `api.TextEdit(kind, pos, length, lines, origin)`:
  `kind` `"insert"` / `"delete"` (a replacement is a delete and an insert), `pos` the
  character offset where it happened **at that moment** (later edits may have moved the
  text: use it for where and what kind, do not read the text back at `pos`), `length` the
  characters inserted / removed (the UTF-8 **bytes** instead when the editor cannot count the
  characters of a deleted text: Scintilla gave none, or it is not valid UTF-8), `lines` the
  change of the document's line count Scintilla reports (>= 0: an Enter is
  `kind == "insert" and lines == 1`; deleting a line break is `kind == "delete"` with
  `lines >= 1`; it is not a count of `
` characters: typing `
` after a lone `
`, or
  deleting half of a CRLF, reports 0), `origin` `"undo"` / `"redo"` when Scintilla's undo / redo made the edit,
  else `"user"`. Unlike `text_changed` there is **no debounce**, so deletes, Enter and
  every key are visible without scanning the text — meant for effects, statistics, sound.
  - **When it fires**: for typing, deleting, the editor's commands (indent, join lines,
    paste, auto-pairs, ...) and plugins' own edits (`view.insert`, `replace`, `set_text`);
    one key can make several events (Enter with auto-indent inserts the break and the
    indentation). In **large files too** (like the other two events). Events come after
    the edit, on the next turn of the event loop, never inside Scintilla's notification.
  - **When it does not**: while the editor loads a document into a tab — opening a file,
    reloading it from disk, restoring a hot-exit buffer, replaying its undo history —
    nothing is delivered (those are not edits of the user's; read the text on
    `file_opened` / `text_changed` if you need it).
  - **Cost**: nothing is hooked until the first `on("text_edited", ...)`. Per edit the
    editor converts the byte offset to a character offset by counting only the characters
    between the edit and the nearest of up to 8 remembered places (the ends of recent
    edits). Typing, backspace, delete next to the caret and each caret of a multi-caret
    edit count **nothing**; what costs a count (linear in the distance, inside the
    notification) is the first edit after listening starts or after a file load (counts from
    the start of the text once), an edit at a new place far from the remembered ones (a
    jump, a click elsewhere) and, with more than 8 carets typing together, each key.
    Then the edit is queued. At most 256 edits per tab wait for one delivery; a
    burst beyond that (a plugin's replace-all of thousands of ranges) delivers the first
    256, and the last of them has `edit.dropped` = how many were left out (otherwise 0). After
    `dropped > 0` anything you derived from the stream is wrong: read `view.text()` again
    (and `text_changed` follows as usual). A handler that raises is reported in the plugin's log and does not affect the
    others or typing; a slow one delays the following events and the UI, like any handler
    on the GUI thread — keep it quick.

### Where a position is on screen (API 1.7.0)

`view.point_of(pos) -> ViewPoint | None` answers "where is this character on screen" (for
effects drawn near the caret, a popup next to a word):

```python
p = view.point_of(view.selections()[0].b)      # the caret
if p is not None:
    x, y, line_height = p.x, p.y, p.line_height   # pixels, client coordinates of the editor
```

`pos` is a character offset like everywhere in the API. `x` / `y` is the top-left corner of
the character cell in the **editor widget's client coordinates** (device pixels; the
margins on the left are inside, so `x` is already past them). `None` when the position is
not visible: its row is not fully inside the view (scrolled out vertically or sideways), the
line is inside a closed fold, the tab is not shown, or `pos` is outside the text (a `pos`
equal to the text length is the end of the text and is fine). With word wrap the
position's own display row is used. It costs a few Scintilla calls plus one character-offset
conversion, which is linear in `pos` (counted from the start of the text): fine near the
caret, a scan of the text for a position far into a huge file — do not ask for thousands of
far positions; call it per event, not per pixel. The sticky-scroll header and the minimap
are separate windows: a position under the header counts as visible here.

### Plugin effects setting

The user setting `editor.plugin_effects` (default `true`) is the one switch for everything
plugins draw, shake or play on top of the editor (the effect layer, view shake and sounds of
the editor-side API; nothing reads it in 1.7.0 yet). With the operating system's "reduce
motion" preference on (Windows: *Animation effects* off) drawn effects and shaking stay off
even when the setting is `true`; sounds are not affected. The decision lives in
`core/plugin_effects.py` (`policy(enabled, reduce_motion)`), the OS query in
`platform.prefers_reduced_motion()` (`True` / `False` on Windows, `None` = unknown on macOS
and Linux, where the setting alone decides), and `ui/plugins/effects_policy.current(settings)`
combines them.

### Tab groups (API 1.2.0)

The editor area can be split into **tab groups** side by side / stacked (*View: Split
Right / Down*, dragging a tab to an edge). For a modal editor's `Ctrl-W` moves:

```python
w = c.window
w.focus_group("left")          # Ctrl-W h   (also "right", "up", "down")
w.focus_group("next")          # Ctrl-W w   (display order, wraps around)
w.focus_group("previous")      # Ctrl-W p   (the group active before)
w.focus_group(0)               # by index
for g in w.groups():           # [TabGroup(index, views, active_view, rect, window)]
    print(g.index, g.rect, g.active_view)
```

- `window.groups()` — display order (left to right, top to bottom); `views`: the group's
  editor tabs in tab order; `active_view`: the tab it shows (None: another kind of tab);
  `rect`: `(x, y, width, height)` relative to the editor area — compare them to see which
  group is where. `window.active_group()` — the active one's index.
- `window.focus_group(target) -> bool`: activates the group and puts the keyboard focus into
  its shown tab; False when there is no such group (nothing changes). Directions use the
  groups' real positions: the nearest group on that side; when several are equally near
  (the other side is split into rows), the one level with the caret; no wrap-around. A bad
  direction raises `ValueError`.
- **Floating windows (API 1.5.0).** `TabGroup.window` is 0 for the main window and n for
  floating window n. `groups()` lists the main window's groups first (same indexes as
  before), then those of the floating windows by id; `index` counts over all of them and
  `rect` is relative to the group's own window (compare only groups with the same
  `window`). `active_group()` is the active window's active group, `focus_group(index)`
  reaches a floating window's group (the window is raised), and directions move inside the
  active window. A plugin that must run on 1.0-1.4 checks `api.VERSION` before reading
  `window`.

### Secrets (API 1.2.0)

`ctx.secrets` keeps passwords and tokens (a database password, a Jira API token) in the
**OS credential store** — never put them in settings, files of the project or logs:

| OS | Store | Where the user sees it |
|---|---|---|
| Windows | Credential Manager (generic credential `untitled3000/plugin/<plugin>/<key>`, upper-case letters written `^` + lower case: `Prod` → `^prod`) | *Control Panel → Credential Manager → Windows Credentials* |
| macOS | Keychain (generic password, service `untitled3000`, account `plugin/<plugin>/<key>`) | *Keychain Access* |
| Linux | Secret Service via libsecret (schema `org.untitled3000.Secret`, attributes `plugin`, `key`) | *Passwords and Keys* (Seahorse), KWallet |

| Member | |
|---|---|
| `await secrets.get(key) -> str \| None` | the value (None: none saved) |
| `await secrets.set(key, value)` | save / replace it |
| `await secrets.delete(key) -> bool` | forget it (False: there was none) |
| `await secrets.prompt(key, title, *, message="", remember=True) -> str \| None` | ask the user in a password dialog; None = cancelled |
| `secrets.available -> bool` | False: no store — values live in memory for the session |

```python
async def connect(c: api.CommandContext) -> None:
    password = await ctx.secrets.get("db.prod") or await ctx.secrets.prompt(
        "db.prod", "Password for prod", message="postgres://app@db1:5432/app"
    )
    if password is None:
        return                       # the user cancelled
    try:
        ...                          # connect
    except AuthenticationError:
        await ctx.secrets.delete("db.prod")   # a wrong one: ask again next time

@ctx.command("sql.connect", title="SQL: Connect")
def connect_cmd(c: api.CommandContext) -> None:
    ctx.run_async(connect(c))
```

- **Coroutines**: every method calls the store in a worker thread (macOS and Linux may show
  their unlock prompt meanwhile) — await them from a coroutine (`ctx.run_async(coro)`, a
  save participant's awaitable, your backend code), never block the GUI thread on them.
- **Your keys only**: the editor prefixes them with your plugin's name; another plugin
  cannot read them. Keys are 1 to 128 characters — ASCII letters, digits and `_ . - @ :`,
  starting with a letter or digit — and **case-sensitive** on every OS (`"Token"` and
  `"token"` are two secrets; Windows, whose credential names ignore case, gets upper-case
  letters encoded as `^` + the lower-case letter: `Prod` → `^prod`). A value is a `str` of at most
  **2560 bytes** in UTF-8 (Windows' limit, applied everywhere) without NUL. Anything else
  raises `ValueError` at once.
- **`prompt`** always asks (call `get` first to use a saved value). The dialog says which
  plugin asks; *Remember in the system keychain* starts as `remember`. Ticked: the value is
  saved like `set`. Unticked: it is kept in memory until the editor quits (`get` returns
  it) and a value saved earlier is deleted. A plugin that stops while the dialog is open
  gets None.
- **No store** (Linux without a keyring daemon — headless, WSLg, a bare window manager):
  values are kept in memory for the session, `available` is False, the user is warned once
  (status bar + Plugins log) and the dialog's check box is disabled. `available` is exact
  once the editor has checked the store (it starts when you first touch `ctx.secrets`;
  every method awaits the check).
- **Errors**: the store refusing (the user did not unlock the keychain, no permission)
  raises `api.SecretsError`; its message never contains the value. A value that could not
  be saved is still kept for the session.
- **Never log a secret** yourself: the editor keeps them out of its logs, the Plugins log,
  exceptions and `repr`, but `ctx.log.info(f"token {token}")` would write it.
- **Uninstalling** does not delete secrets silently: the editor keeps the *names* (never
  values) of saved keys in `plugin-secrets.json` in its data folder and, after an
  uninstall, asks *Also remove the plugin's saved secrets?*; *Plugins: Forget Saved
  Secrets…* deletes them any time. Reinstalling a plugin finds the ones kept.
- A plugin that also supports older editors checks `hasattr(ctx, "secrets")`.

### From editor internals to API 1.1 (the Vim plugin's shim)

Before 1.1 the [Vim plugin](https://github.com/mstaniszczak/untitled3000-plugins/tree/main/vim)
reached into the editor (`WxWindow.frame`, `WxView.editor`) through `vim/host/shim.py`. Each
of those uses has an API now (editor 0.3.0, `"min_editor_version": "0.3.0"`):

| Shim (editor internals) | What it was for | API 1.1.0 |
|---|---|---|
| `add_context_keys(window, provider)`, `buffer_id_of(focus)`, the `active_mode` fallback | `vim.on`, `vim.mac`, `vim.ctrl.<letter>`, `vim.mode` of the focused buffer for the bindings' `when` | `ctx.set_context("vim.on", enabled)`, `ctx.set_context("vim.mac", MAC)`, `ctx.set_context(f"vim.ctrl.{c}", on)` when the settings are read; `ctx.set_context("vim.mode", mode, view=view)` on every mode change (also for a new engine). The editor picks the focused tab — or the active one while the focus is elsewhere — so no provider and no fallback. Nothing to remove on stop. |
| `add_status_slot(window, "vim", 170)`, `StatusSlot.set` / `dispose` | the mode (`-- INSERT --`, recording …) | `mode = ctx.status_field("mode", width=170, order=5)`, `mode.set(text)`; every window, removed on stop |
| `add_status_slot(window, "vim_cmd", 420, order=6, collapse=True)` | the `:` command line / search being typed | `ctx.status_field("cmdline", width=420, order=6, collapse_when_empty=True)` |
| `set_caret_style(view, block)` | block caret outside insert mode | `view.set_caret("block" if block else "line")`; restored on stop (the explicit reset in `stop()` can go) |
| `set_overtype(view, on)` | `R` (replace mode) | `view.set_caret(overtype=on)` |
| `begin_undo_group(view)` / `end_undo_group(view)` + the `insert_group` set | an insert session = one undo step | `groups[view.id] = view.begin_undo_group()` on entering insert mode, `groups.pop(view.id).dispose()` on leaving it; groups still open are ended when the plugin stops |
| `install_key_guards(…)`: the **macOS Control** part (`RawControlDown` → `MetaDown`) | Control+R arrived as a plain `r` | **nothing**: since editor 0.2.3 the physical Control key is `super` on macOS (`ui/keys.py`), so the `super+…` bindings match by themselves |
| `install_key_guards(…)`: the **EVT_CHAR** part (`blocks_typing`, `on_text`) | Option / AltGr letters and dead keys typed in normal mode were inserted; the command line, a search and `f` / `t` / `r` need them | one `ctx.on_text_input(handler, when="vim.on")` for all views: `handler(inp)` feeds `inp.text` to the engine of `inp.view.id` and returns `True` when the engine took it, else `True` outside insert mode (swallowed) and `False` in insert mode |
| `visible_lines(view)` | the lines on screen (keeping the cursor there) | `view.visible_lines()` |
| `scroll(view, "top" / "center" / "bottom", n, line)` | `zt` / `zz` / `zb` | `view.scroll_to_line(line, at="top" / "center" / "bottom")`; the cursor stays on `line`. (`zb` puts a wrapped line's *last* row at the bottom; the shim put its first row there.) |
| `scroll(view, "lines", n, line)` | Ctrl-E / Ctrl-Y | `view.scroll_lines(n)` (negative: up), then keep the cursor on screen: `first, last = view.visible_lines()`, `min(max(line, first), last)` |
| `scroll(view, "half" / "page", n, line)` | Ctrl-D / U (half a page), Ctrl-F / B (a page minus 2) | `page = view.page_lines()`, `delta = n * max(page // 2, 1)` (or `max(page - 2, 1)`), `target = view.shift_line(line, delta)`, `view.scroll_lines(delta)`, then clamp `target` to `view.visible_lines()` — see [scrolling](#scrolling-by-lines-api-110) |
| `diagnostics(…)`, `watch_raw_keys(…)`, `GUARD_LOG` | *Vim: Diagnose*, `debug_keys` | not in the API (diagnostics of editor internals); keep them optional or report the plugin's own state |

### Backends (API 1.2.0)

`ctx.backend(name="main", *, module=None, env="plugin", args=(), restart=True) ->
api.Backend` runs a module of your plugin in **its own Python process** — your private
environment (`env="plugin"`) or the project's interpreter (`env="project"`, also inside WSL
or the project's Docker container) — and talks to it with JSON-RPC: `await
backend.request(method, params, timeout=…, on_progress=…)`, `backend.notify(…)`,
`backend.on_notification(…)`, `cancel_all()`, `await stop()`. Use it for libraries that
must not run in the editor's process (database drivers, CAD kernels, the project's Django):
a hang times out, a crash is restarted, the editor keeps working. The module defines
`setup(server)` and registers handlers with `@server.method("name")`; it runs under the
editor's stdlib-only runner (Python ≥ 3.10). Declare it in `plugin.json`
(`"backends": {"main": {"module": "backend.server", "envs": ["plugin"]}}`): its package may
then import anything without the import warning. The whole story — protocol, lifecycle,
errors, transports — is in **[Plugin backends](plugin-backends.md)**.

```python
backend = ctx.backend("main")
ctx.run_async(backend.request("query", {"sql": sql}, timeout=60), on_done=show_rows)
```

### Diagnostics (API 1.3.0)

Problems your plugin finds (a linter, a database rejecting a query, a
test run) shown **exactly like a language server's**: squiggles (red errors, yellow
warnings, dotted info / hints), the dot in the gutter, the hover tip (the mouse, *LSP: Show
Hover Info*), F8 / Shift+F8 (*Go to Next / Previous Problem*), the **Problems** pane and the
`✕ 1  ⚠ 2` counts in the status bar — merged with the language server's for the same file,
and in files without a server too (plain text, untitled tabs).

```python
import re

from untitled3000 import api

def activate(ctx: api.PluginContext) -> None:
    lint = ctx.diagnostics("sqlcheck")  # one collection per name; in ctx.subscriptions

    def check(event: api.Event) -> None:
        view = event.view
        text = view.text()
        problems = []
        for m in re.finditer(r"\bSELEC\b", text):
            problems.append(api.Diagnostic(
                "unknown keyword SELEC", region=api.Region(m.start(), m.end()), code="S001"))
        if "WHERE" not in text:
            problems.append(api.Diagnostic("no WHERE clause", "warning", line=0))
        lint.set(view, problems)  # replaces what this collection showed in the tab

    ctx.events.on("text_changed", check)
```

- `ctx.diagnostics(name) -> DiagnosticCollection` — `name`: letters, digits, `_`, `.`, `-`;
  it is the default `source` (shown as `source(code)` in the Problems pane and the hover).
  Asking for the same name again gives the same collection. Collections never touch each
  other's diagnostics, nor the language server's.
- `collection.set(target, items)` — `target` is a `View` (untitled tabs too) or an
  **absolute path** (`Path` / `str`) of a file, open or not: a file opened later shows them
  then. `items`: `[api.Diagnostic(message, severity="error", region=None, line=None,
  source=None, code=None)]` with a `region` (character offsets, like the rest of the API)
  or a whole `line` (0-based; squiggled from its first non-blank character) — one of them.
  `[]` clears the target. Regions are offsets into the target's text **as it is now**: the
  tab's text, or — for a path that is not open — the file on disk, read in the background
  (the squiggles appear a moment later; a newer `set` / `clear` wins over a read still on
  its way). After that the squiggles **follow the user's edits** until you set them again,
  the same way a language server's do.
- `collection.clear(target=None)` (None: every file), `collection.dispose()` (removes all;
  also when your plugin stops). An untitled tab's diagnostics go when it is closed or saved
  under a name.
- Bad items raise `TypeError` / `ValueError` before anything changes (unknown severity,
  both or neither of region / line, a negative line, a relative path …).
- Call it on the GUI thread; for slow checks compute in `ctx.run_async(…)` (or a
  [backend](#backends-api-120)) and call `set` in `on_done` — take the view's text first,
  and ignore a result when the text changed meanwhile (`text_changed`), or your offsets
  point at old text.

### Margin markers and region markers (API 1.3.0)

**Margin markers** — a **plugin gutter column** between the line numbers and the
diagnostics' dots: per line a short text (1 to 3 characters — an execution counter
`"12"`, `"*"` while running) or an icon (`MARGIN_ICONS`: `dot`, `circle`, `square`,
`diamond`, `play`, `check`, `cross`, `warning`, `info`, `star`, `arrow`, `refresh`), in a
colour, with a tooltip and a command run on a click.

```python
@ctx.command("cells.run_cell", title="Cells: Run Cell")
def run_cell(c: api.CommandContext, line: int = 0) -> None:
    ...  # c.source == "gutter" for a click; line = the marker's line now

view.set_margin_markers("exec", {
    4: api.MarginMarker("12", tooltip="Ran in 0.3 s", command="cells.run_cell"),
    9: api.MarginMarker(icon="refresh", color="#e5c07b", tooltip="Running…"),
})
view.clear_margin_markers("exec")  # or set_margin_markers("exec", {})
```

- `view.set_margin_markers(key, {line: MarginMarker(text=None, icon=None, color=None,
  tooltip=None, command=None, args=None)})` replaces your markers of `key` in that tab.
  `color`: `"#rrggbb"` / `"#rgb"` (default: the line numbers' colour). A click runs
  `command` with `args` plus `line` — the tab becomes the active one first, `c.source` is
  `"gutter"`.
- The column appears while any plugin has a marker (or a region bar) in the tab and is as
  wide as its widest line. Several keys / plugins on one line show side by side (plugins
  by name, your keys in the order you first set them), in the colour of the first one;
  the tooltip lists every marker's tooltip.
- Markers **stay on their lines while the user edits**: lines inserted above move them
  down (also text inserted at the very start of their line); when a line break is deleted
  (lines joined, lines deleted) the marker of that line goes and the next line's moves up.
  Re-set them when you know better (e.g. after re-parsing the cells).

**Region markers** — ranges of whole lines, e.g. the cells of a `# %%` script:

```python
# parse(view) -> [(first line, last line, title)] of the cells: yours
cells = [api.RegionMarker(a, b, "separator", label=title) for a, b, title in parse(view)]
cells[current] = dataclasses.replace(cells[current], style="box", color="#4fa6ff")
view.set_region_markers("cells", cells)
```

- `view.set_region_markers(key, [RegionMarker(start_line, end_line, style="band",
  color=None, label=None)])` (0-based, inclusive lines) replaces your regions of `key`.
  Styles: `"band"` — a bar in `color` along the lines in the plugin gutter column (like
  a notebook's current-cell bar; `label` is its tooltip); `"separator"` — a full-width
  rule above the first line: a thin tinted row with `label` in it (none above line 0);
  `"box"` — the rule above (with the label), one below the last line and the bar. Default
  colour: the theme's accent.
- A rule is a row of its own between two lines — nothing can be typed there; on a line
  with a pull-request review thread it is not shown. Rules between the same two lines (a
  box's bottom and the next region's top) are drawn in the first one's colour. A rule
  shares the rows below its line with your `annotate` notes (notes first).
- Regions **follow edits**: lines inserted inside a region or at the end of its last line
  join it; a region whose lines were all deleted goes.

Both kinds of markers are removed by `clear_decorations(key)` too and when your plugin
stops; a bad key, line or marker raises `TypeError` / `ValueError` (nothing changes). Why
a column of its own and annotation rows: Scintilla's 32 gutter markers (and so full-width
line backgrounds) are all in use by the editor — breakpoints, diagnostics, git, merge
conflicts, review threads, folding.

### Host services (API 1.3.0)

Services plugins used to build themselves: writing (and inspecting) their settings, the
clipboard, native file dialogs, a view's window and project, bringing a tab to the front, persistent storage, a backend's paths and large binary data
from a page. A plugin that also runs on older editors checks `hasattr(ctx, "storage")` (or
`api.VERSION`) first.

**`api.Pending[T]`** — what the calls that finish later return (settings writes, file
dialogs). The call itself never waits; take the result on the GUI thread with
`pending.then(fn, on_error=None)` (failure without `on_error`: the Plugins log), await it in
a coroutine (`path = await pending`), or ignore it. Also `done`, `result()` (`RuntimeError`
before it is there) and `future()` (a `concurrent.futures.Future`). Callbacks never run
after your plugin stopped.

#### Writing your own settings

`ctx.settings.set(key, value, *, scope="user")` and `ctx.settings.unset(key, *,
scope="user")` write **your plugin's settings** — `key` is the full key
(`"sql_client.connections"`, only `<your name>.<name>…` is allowed) or, without a dot, the
short one as `get_own` takes it (`"connections"`) — into the user settings
file or, with `scope="project"`, into the active project's `.untitled/project.json`
(`"settings"`, created when missing):

```python
def remember(conn: dict) -> None:
    conns = ctx.settings.get_own("connections", []) + [conn]
    ctx.settings.set("sql_client.connections", conns).then(
        lambda _: ctx.window and ctx.window.status_message("Connection saved"),
        on_error=lambda e: ctx.window and ctx.window.show_error(f"Not saved: {e}"),
    )
```

- The file is **edited in place** (`core/jsonc_edit`): comments, layout and every other
  key stay; an existing value is replaced in every spelling (`"sql_client": {"x": …}` and
  `"sql_client.x": …`), a new one goes into your namespace's object; long objects / lists
  are written over several lines in the file's indentation. `unset` removes the member
  with its trailing comment; your manifest's default applies again.
- Written **in the background**, in order per file; then it takes effect like a save by
  the user (`settings_changed` fires). When the `Pending` is done, `get` returns the new
  value — unless a higher layer hides it (a project value hides a user one). A tab with
  the file and unsaved changes gets the usual "changed on disk" question.
- **At once** (nothing written): `ValueError` for a key outside your namespace or with
  other characters than letters, digits, `_` and `-` between the dots, for
  `scope="project"` without a project, for a value over 256 KB as JSON; `TypeError` for a
  value that is not JSON data. **Later** (the `Pending` fails): a file that is not valid
  JSONC right now (`JsoncError`; the file is left alone) or cannot be written (`OSError`).
- Settings are for what the user chooses and may edit by hand; keep other data in
  [storage](#storage), passwords in [secrets](#secrets-api-120). Declare your keys in
  `contributes.settings` so the settings check knows them.

#### Your settings layer by layer

`ctx.settings.inspect(key) -> api.SettingLayers` shows one of your settings in each layer
(`key` as for `set`: full or short; another namespace raises `ValueError`) — for a form
that edits a list the user may keep in either file. `get` cannot tell: it returns the
project's list alone when the project sets one, and an object merged over the layers.

```python
layers = ctx.settings.inspect("connections")
# SettingLayers(key="sql_client.connections", value=[...], default=[], user=[...],
#               project=[...], has_default=True, has_user=True, has_project=True)

def save(entry: dict, scope: api.SettingScope) -> None:
    layers = ctx.settings.inspect("connections")
    mine = (layers.project if scope == "project" else layers.user) or []
    others = [c for c in mine if c["name"] != entry["name"]]
    ctx.settings.set("connections", [*others, entry], scope=scope)  # that file's list
```

- `default` (your `contributes.settings` default), `user` (the user settings file) and
  `project` (the active window's `project.json`, `"settings"`) are **that layer's own
  value** — an object is not merged with the layers below. `value` is what `get` returns.
- `has_default` / `has_user` / `has_project`: whether the layer sets the key at all — a
  key set to `null` in a file is `has_user=True, user=None`, a missing one `False, None`.
  `source`: the highest layer that sets it (`"project"`, `"user"`, `"default"`) or None.
- Instant (the loaded settings); after `set` the new value is there once its `Pending`
  is done. The values are copies. Per-syntax sections are not layers here.

#### The settings schema (API 1.6.0)

`ctx.settings.schema() -> Sequence[api.SettingInfo]` lists **every setting** — for a
settings form, a search over settings, a "reset to default" button. No permission needed.

```python
for info in ctx.settings.schema():
    # SettingInfo(key="editor.font_size", default=11, type="integer",
    #             description="editor font size in points (…)", section="appearance",
    #             scope="any", source="core", docs={})
    ...
```

- Order: the editor's settings as in its default settings file, then the settings of the
  enabled plugins (`contributes.settings`), by plugin name, each in manifest order.
- `type`: the JSON type of the default — `"boolean"`, `"integer"`, `"number"`, `"string"`,
  `"array"`, `"object"`, `"null"` (a `null` default takes any value). `scope`: `"machine"`
  when a project's `project.json` sets it only in a trusted folder (also `lsp.servers`,
  which holds commands), else `"any"`. `source`: `"core"` or the plugin's name. `section`:
  the heading in the default settings file (`""` for plugin settings).
- **One setting** = a value the default settings file writes on one line (a scalar, a
  list, `{}`, an inline object) — the rows of the
  [settings reference](../user/reference/settings.md) — except `lsp.servers` and
  `terminal.profiles`: their keys are names the user chooses, so each is **one** entry of
  type `object`, and `docs` holds the descriptions of its parts, keyed by the path below
  it (`{"basedpyright.command": "server command line; …", "basedpyright.settings": "the
  server's own settings, …"}`; a `.` inside a key is written `\.`, a `\` as `\\`).
  Namespaces (`editor`, `files.watch`) are the prefixes of `key`, not entries.
- Every call returns new copies; the editor's part is parsed once per process. Per-syntax
  sections are not listed.

#### Permissions (API 1.6.0)

A plugin works with its own things; for more it asks the user in `plugin.json`:

```json
"permissions": ["settings.write_any"]
```

The only permission so far is **`settings.write_any`**: `ctx.settings.set`, `unset` and
`inspect` then take any `key` of `schema()` — the editor's settings and other plugins' —
not only `<your name>.…`:

```python
ctx.settings.set("editor.font_size", 14)                        # user settings
ctx.settings.set("lsp.servers", servers, scope="project")       # a whole object
ctx.settings.unset("editor.font_size")                          # back to the default
```

- **The user decides.** Installing your plugin shows the permission and what it allows and
  installs only after the user agreed; an update that **adds** a permission asks the same
  before it replaces the old version (also with `plugins.auto_update`). `plugins.json`
  records the answer, and the editor grants a permission only when the installed
  manifest asks for it **and** the user accepted it — editing `plugin.json` on disk gives
  nothing. A plugin put into the plugins folder by hand gets it when the user adds
  `"permissions": ["settings.write_any"]` to its entry in `plugins.json`. Built-in plugins
  get what they ask for. The plugin list shows *may change any setting*.
- **Checked at once** (nothing written): a key not in the schema — also a namespace
  (`"editor"`), a key inside a setting (`"lsp.servers.ruff"`: write `"lsp.servers"`
  whole) or `"syntax.…"` (per-syntax settings are not writable in 1.6) — raises
  `ValueError`; a value of another JSON type than the default's `TypeError` (any number
  for a number setting; the extra types the settings check accepts, e.g. `true` for
  `claude.enabled`; `null` only for a `null` default — use `unset` to restore a default);
  `scope="project"` in a folder that is **not trusted** with a `"machine"` setting
  (`git.path`), or an object with such parts (`lsp.servers.<name>.command`), raises
  `ValueError` naming them — the editor would ignore it there. `unset` works in any
  folder. A dotless key stays short for one of yours, except a top-level editor setting
  (`"theme"`) you do not declare yourself.
- A plugin named like an editor section (refused since 0.8.0; a built-in is exempt) owns no
  namespace: all its keys, `git.path` and `path` alike, are the editor's and need the
  permission.
- Your own settings keep the rules of [Writing your own settings](#writing-your-own-settings)
  either way. Without the permission any other key raises `ValueError` naming the
  permission; `inspect("editor.font_size")` is a cheap way to ask whether you have it.
- Writes go through the same in-place writer as your own settings (comments and layout
  kept, `settings_changed`, a `Pending`).

**For plugin authors — why it is a permission.** A setting can choose a program the editor
runs (`git.path`, `search.rg_path`, `lsp.servers.*.command`, terminal profiles), so a plugin
that may write any setting can make the editor run anything. A plugin already runs Python
inside the editor, so this is not more power than it has — but it is *visible*: the user
sees it before installing and no update adds it silently. Ask for it only when your plugin
is about editing settings; write machine-scoped settings only when the user asked for that
very change, never on your own.

#### The clipboard

`ctx.clipboard` is the system clipboard as text — shared with the editor's copy / paste
and other programs:

```python
@ctx.command("sql_client.copy_as_insert", title="SQL: Copy Rows as INSERT")
def copy_as_insert(c: api.CommandContext) -> None:
    ctx.clipboard.set_text(render_inserts(current_rows()))

pasted = ctx.clipboard.get_text()  # None: no text there (empty, an image, files …)
```

- `set_text(text)` replaces what is there; `get_text() -> str | None`. GUI thread only
  (`RuntimeError` elsewhere).
- `TypeError` for a non-str, `ValueError` for more than `api.MAX_CLIPBOARD_BYTES` (16 MiB
  as UTF-8). Another program may hold the clipboard for a moment after each change (a
  clipboard history, WSLg's clipboard sync): both calls try again for up to a quarter of a
  second, then raise `OSError` — report it, the user can try again.
- On Windows the text is rendered into the clipboard at once (it outlives the editor and
  no program waits for the editor to hand it over); elsewhere it may be gone when the
  editor exits, as with any program's copy without a clipboard manager.

#### File dialogs

`window.save_file_dialog(*, title="Save As", default_path=None, filters=None)` and
`window.open_file_dialog(*, title="Open", default_path=None, filters=None, multiple=False)`
show the system's Save / Open dialog over `window` and return a `Pending` at once — the
dialog opens after your code has returned to the editor, never inside your call:

```python
@ctx.command("cad.export_step", title="CAD: Export STEP…")
def export_step(c: api.CommandContext) -> None:
    assert c.window is not None
    pending = c.window.save_file_dialog(
        title="Export STEP", default_path="out/model.step",
        filters=[("STEP", "*.step;*.stp"), ("All files", "*")],
    )
    pending.then(lambda path: path and backend.notify("export", {"path": backend.remote_path(path)}))
```

- The result: a `Path`, a `list[Path]` with `multiple=True`, or `None` (cancelled, or your
  plugin stopped). The save dialog asks before replacing a file; writing it is up to you.
- `default_path`: a file (its folder opens, its name is filled in) or a folder; relative to
  the window's project folder (else the home folder) — also the start without one. In a
  project inside WSL a Linux path (`/home/me/out`) is the distribution's.
- `filters`: `(label, pattern)` pairs (`api.FileFilter`), a pattern `"*.a;*.b"` or a list;
  the first is selected; none = every file. A save name typed without an extension gets
  the chosen filter's when it has a single `*.<ext>` pattern.
- Modal to the window — or to a plugin dialog open over it. Bad arguments raise
  `TypeError` / `ValueError` at once.

#### A view's window and project

`view.window` (the `Window` the tab is in, None while it closes) and `view.project_root`
(the folder of the tab's project — also for a tab of a project the window keeps ready
in the background while it shows another) — e.g. a formatter that looks for its
configuration, or `ctx.project_storage_for(view.project_root)`.

#### Bringing a tab to the front

`view.activate(*, focus=True) -> bool` selects the tab in its tab group and makes that
group the active one — e.g. the console of the connection the user double-clicked in your
tree view, an untitled tab as well as a file:

```python
def on_activate(item: api.TreeItem) -> None:
    console = consoles.get(item.id)
    if console is None or not console.activate():  # closed meanwhile: open a new one
        consoles[item.id] = ctx.window.new_file(title=item.label, syntax="sql")
```

- `focus=True` (default) also raises the tab's window (restored when minimised) and puts
  the keyboard focus into the tab; `focus=False` only shows it — the window is not brought
  up and the focus stays where it was (a tree, a pane), unless it was in that window's
  editor area.
- False when the tab was closed, or it belongs to a project its window keeps ready in the
  background while it shows another one (nothing changes then); True otherwise.

#### Storage

`ctx.storage` (global) and `ctx.project_storage` (the active window's project; None
without one) — or `ctx.project_storage_for(root)` — are an `api.Storage`: small JSON values
by key that survive restarts and plugin updates.

```python
recent = ctx.storage.get("recent", [])
ctx.storage.set("recent", [path, *recent][:10])
if ctx.project_storage is not None:
    ctx.project_storage.set("last_connection", "prod")
```

- `get(key, default=None)` (a copy), `set(key, value)`, `delete(key) -> bool`, `keys()`.
  Keys: 1 to 256 characters, no control characters; values: JSON data (`TypeError`
  otherwise); the whole store at most `api.MAX_STORAGE_BYTES` (1 MiB) as JSON
  (`ValueError`, nothing changes).
- Read once, then kept in memory (instant on the GUI thread); changes are written in the
  background, atomically, several in a row as one write; the editor waits for the last
  ones when it exits.
- Where: `<data folder>/plugin-storage/<plugin>.json`. A project's (0.7.1): in a
  **trusted** project on a local disk or inside WSL `<project>/.untitled/local/plugin-storage/<plugin>.json`
  (the folder ignores itself for git, so the store travels with the folder but is never
  committed); otherwise — untrusted folders, network shares, a read-only folder —
  `<data folder>/sessions/<project>/plugin-storage/<plugin>.json` as before; also when
  `.untitled`, `.untitled/local` or `plugin-storage` is a link or junction. A store
  written by an older version is moved into the project by its first write. Once a folder is
  trusted, a project file that is already there (force-added, pulled) **shadows** the data
  folder copy: trusting a folder also means using its stored plugin state. A store file
  larger than 2 MB, or one that does not parse, reads as empty (set aside as `.bak`).
  **Uninstalling**
  the plugin deletes the files of the stores used in that run; disabling or updating does not.
- **Treat project storage as input you did not write.** Even in a trusted folder the file
  sits in the project: it is copied with the folder, and a repository can ship one
  (`git add -f`). Validate what you read (types, ranges) and never run a command, open a URL
  or load code because a stored value says so without the user confirming it. In an
  untrusted folder the editor serves the data folder copy, never the project's file.

#### A backend's paths, a page's large data

- `backend.local_path(remote) -> Path | None` and `backend.remote_path(local) -> str | None`
  map paths between the editor and a [backend](plugin-backends.md#paths-api-130) running in
  WSL or a Docker container (bind mounts) — no more guessing for tracebacks or "go to".
- `surface.on_blob(fn(name, data: bytes))` receives `await u3k.postBlob(name, blob)` from a
  page — up to `api.MAX_BLOB_BYTES` (64 MiB), sent in chunks over the bridge (no network,
  the CSP stays). See [web views](#web-views-api-120) and
  [webviews.md](webviews.md#the-bridge-datawebviewu3kjs).

### File watching (API 1.3.0)

`ctx.watch(paths_or_globs, fn, *, root=None, debounce_ms=200, recursive=True) ->
Disposable` calls `fn(events)` on the GUI thread with what changed on disk — a list of
`api.FileEvent(path, kind, dest)`, `kind` one of `"created"`, `"modified"`, `"deleted"`,
`"moved"` (`dest`: the new path). A plugin that also runs on older editors checks
`hasattr(ctx, "watch")` first.

```python
from pathlib import Path
from untitled3000 import api


def activate(ctx: api.PluginContext) -> None:
    script: Path | None = None
    watch: api.Disposable | None = None

    def rebuild(events: list[api.FileEvent]) -> None:
        ctx.log.info(f"{len(events)} change(s): {[e.path.name for e in events]}")
        ...  # run the script again (off the GUI thread: ctx.run_async / a backend)

    @ctx.command("cad.follow", title="CAD: Rebuild on Change")
    def follow(c: api.CommandContext) -> None:
        nonlocal script, watch
        if c.view is None or c.view.path is None:
            return
        script = c.view.path
        if watch is not None:
            watch.dispose()
        # the script itself + every module of the project (edited in another program)
        watch = ctx.watch([script, "**/*.py"], rebuild, debounce_ms=300)
```

- **What is watched**: a `Path` (or a string without `* ? [ {`) is a file or a folder — a
  file need not exist yet, a folder reports everything inside it (`recursive=False`: only
  its direct entries). Other strings are globs (`*`, `**`, `?`, `[a-z]`, `{a,b}`): without
  `/` they match file names in every folder below the root (`recursive=False`: only
  directly in it), with `/` the path relative to the root (`src/*.py`: only `src`'s own
  files, `src/**/*.py`: everything below). Relative paths and globs are relative to `root`
  — default: the active window's project (`ValueError` when there is none); an absolute
  glob is relative to its leading folders without glob characters.
- **Batches**: changes are collected until none came for `debounce_ms` (0..10000; at the
  latest `max(1 s, 4 * debounce_ms)` after the first) and **coalesced per path**: a file
  created and deleted meanwhile is not reported, one deleted and created again (another
  program's atomic save) is `"modified"`, a rename nothing else touched is one `"moved"`.
  Never an empty call; at most 10 000 events per batch (the rest of a flood is dropped and
  noted in the Plugins log). When the OS loses events you get `"modified"` for the folder
  concerned: read it again.
- **macOS**: FSEvents merges what happened to a path within a moment, so the kinds are
  less exact there — a rename may arrive as `"deleted"` + `"created"` instead of
  `"moved"`, a changed file (created not long before, or replaced by another program) as
  `"created"` instead of `"modified"`, a
  file created and deleted meanwhile as `"deleted"`. Treat the kinds alike when all you
  need is "something changed" (a rebuild).
- **Not reported**: the editor's own saves of a tab (listen to `file_saved` for those);
  under the project root, what a glob matches in the project's excludes (`"exclude"` in
  `project.json`, `.git`, `__pycache__`, tool caches — `.gitignore` does not count); the
  editor's temporary files of an atomic save. Everything else is: other programs, your own
  writes, the editor's file operations (new file, rename, delete in the Files pane).
- **Cost**: the editor's file watcher does the work — files you name are watched like open
  tabs, folders and globs share one OS watch per folder with the editor's own (the project
  index). Watching starts a moment after the call (the paths are looked at off the GUI
  thread). **Network shares and WSL** (`\\wsl.localhost\…`): files you name are polled
  (`files.watch.poll_background_ms`, 5 s by default; the active tab's file every second);
  folders and globs there are not watched at all (noted once in the Plugins log) — name the
  files you need.
- **Limits**: `api.MAX_WATCHES` (64) watches per plugin, 256 paths / globs per watch
  (`ValueError`). `dispose()` stops a watch; all of them stop with the plugin. An exception
  in `fn` goes to the Plugins log, the watch goes on.

### Debug sessions (API 1.3.0)

`ctx.debug` (`api.Debug`) runs a program under the editor's debugger and lets you look
into it when it stops. A session you start is an **ordinary session** of the window: the
Debug UI shows it (breakpoints in the gutter, stepping, Variables, Call Stack, the Debug
Console), *Debug: Stop* ends it, `debug.save_before_start` saves modified tabs first. You
see the user's sessions too. A plugin that also runs on older editors checks
`hasattr(ctx, "debug")`.

```python
from untitled3000 import api


def activate(ctx: api.PluginContext) -> None:
    runtime = ctx.path / "runtime"  # cad_runner.py: defines show_object(), runs argv[1]

    def shapes_at_stop(session: api.DebugSession, stop: api.StoppedEvent) -> None:
        # evaluate in the stopped frame: the shapes shown so far, the frame's locals
        session.evaluate(
            "show_object.__globals__['shapes']", frame_id=stop.frame_id, context="clipboard"
        ).then(lambda r: ctx.log.info(f"shapes: {r.value}"))
        session.scopes(stop.frame_id).then(
            lambda scopes: session.variables(scopes[0].variables_reference).then(
                lambda vs: ctx.log.info(", ".join(f"{v.name}={v.value}" for v in vs))
            )
        )

    @ctx.command("cad.debug", title="CAD: Debug Model")
    def debug_model(c: api.CommandContext) -> None:
        if c.view is None or c.view.path is None:
            return
        script = c.view.path

        def started(session: api.DebugSession) -> None:
            session.on_stopped(lambda stop: shapes_at_stop(session, stop))
            session.on_ended(lambda: ctx.log.info(f"exit code {session.exit_code}"))

        ctx.debug.start(
            {"type": "python", "module": "cad_runner", "args": [str(script)],
             "cwd": str(script.parent)},
            name=f"CAD: {script.name}",
            python_path=[runtime],
        ).then(started, on_error=lambda e: c.window and c.window.show_error(str(e)))
```

- **`start(config, *, name=None, project_root=None, python_path=None) ->
  Pending[DebugSession]`**: `config` is a `launch.json` configuration as a mapping (keys:
  [debugger.md](debugger.md#launchjson) — `type` (default `"python"`), `program` |
  `module`, `args`, `cwd`, `env` (`None` unsets), `python` (default: the project's
  interpreter), `justMyCode`, `stopOnEntry`, debugpy's own keys such as `rules`, a
  `"docker"` block …). `${workspaceFolder}`, `${file}` (the active tab's file) … work;
  `${input:…}` raises `ValueError` — put the value in. `name`: the session's name
  (default: the configuration's `"name"`, else `"<plugin>: debug"`). `project_root`: the
  window showing that project (default: the active window).
- **Your own code in the program** (`show_object()` for a CAD script, a test harness):
  `python_path` puts absolute folders in front of the program's `PYTHONPATH` (the
  configuration's `env` value, else the editor's). Run a runner module from there with
  `"module"` and the script as an argument; the runner injects what the script expects
  (e.g. into `builtins`) and runs it with `runpy.run_path(script, run_name="__main__")`.
  The user's breakpoints in the script bind as usual; the runner's frames show in the
  call stack (hide them with debugpy's `"rules": [{"path": "<runner folder>", "include":
  false}]` if you like). The program does not need debugpy installed (the editor's copy is
  used).
- **The result** arrives once the session runs (or stopped on entry). It fails with
  `api.DebugError` when a session already runs in that window (one per window — `stop()`
  it, start the next from its `on_ended`), the interpreter is missing, the debugger could
  not start. A configuration that is not JSON data or fails the debugger's checks raises
  `TypeError` / `ValueError` at once.
- **Following sessions**: `ctx.debug.sessions` (not ended, every window, oldest first),
  `on_session_started(fn(session))` — called before the session can stop: register
  `on_stopped` there to see its first stop — and `on_session_ended(fn(session))`.
  `session.started_by` is the plugin that started it (None: the user), `session.config`
  its configuration (the user's as written in `launch.json`).
- **`DebugSession`**: `id`, `name`, `config`, `started_by`, `project_root`, `state`
  (`"running"` — also while starting and in the moment between the program's exit and the
  session's end —, `"stopped"`, `"ended"`), `exit_code`, `last_stop`. Callbacks on the GUI
  thread, added to your subscriptions: `on_stopped(fn(StoppedEvent))` (also called for
  the current stop when you register while stopped), `on_continued(fn())`,
  `on_ended(fn())`. `stop()` ends it like *Debug: Stop*.
- **`StoppedEvent(reason, thread_id, frame_id, frames)`**: `frames` are the top 20
  `StackFrame(id, name, path, line)` (0-based `line`; `path` / `line` None when unknown),
  `frame_id` the frame the stop is at — the top one with a source file, the one the editor
  shows.
- **Requests** return a `Pending` (`then` on the GUI thread, or `await` in a coroutine —
  they may be called from there too): `stack_trace(thread_id=None) -> [StackFrame]` (all
  frames), `evaluate(expression, *, frame_id=None, context="repl") -> EvalResult(value,
  type, variables_reference)` (`frame_id=None`: the current stop's frame; `"repl"` runs
  statements like the Debug Console, debugpy shortens long values except with
  `"clipboard"`), `scopes(frame_id=None) -> [Scope(name, variables_reference)]` (Locals
  first with debugpy), `variables(reference) -> [Variable(name, value, type,
  variables_reference)]` (`variables_reference > 0`: it has children). Frame ids and
  references are valid while the program stays stopped there. Failures — the
  expression's error (`"name 'x' is not defined"`), a session that ended — are
  `api.DebugError`.
- **WSL and Docker**: the debugger runs the program with a Windows / local interpreter; a
  project in WSL cannot be debugged in place (no WSL debug transport — the same as for
  the user's sessions). A configuration with a `"docker"` block starts the container
  under debugpy and attaches, as for the user ([docker](docker.md#debugging-in-a-container));
  `python_path` is for local launches only (`ValueError` with `"docker"` or an `attach`)
  — mount your runner into the container and set its `PYTHONPATH` in the compose file.

## Running programs from a plugin (API 1.4.0)

A project folder can be somebody else's (a cloned repository, a downloaded archive), and
its `.untitled/project.json` can set your plugin's settings. The editor therefore treats a
folder as **trusted** only after the user said so (*Project: Trust This Folder*); until then
it ignores the folder's settings that name something to run
([trusted folders](../user/settings.md#trusted-folders)). A plugin that starts programs
must follow the same rule:

- **Mark program settings `"scope": "machine"`.** A setting that holds a program, a
  command line, its arguments or environment, or an interpreter (`vice`, `makeprg`,
  `compiler`, `args`, `python`) goes into `plugin.json` like this:

  ```json
  "contributes": {
    "settings": {
      "vice": {"default": "x64sc", "description": "VICE emulator", "scope": "machine"},
      "tab_width": {"default": 4, "description": "Tab width"}
    }
  }
  ```

  `scope` is `"machine"` or `"project"` (the default); anything else refuses the manifest.
  A `"machine"` key (and everything below it, `"vice.args"` for `"vice"`) is **held back**
  from the project layer of an untrusted folder, also from its per-syntax settings: the
  Problems pane lists it (*`my_plugin.vice` is ignored: this folder is not trusted ...*) and
  `ctx.settings.get_own("vice")` returns the user's value or your default. When the user
  trusts the folder the project's value applies (and is held back again when the trust is
  withdrawn). The user's own settings file is never affected. The keys are registered when
  the plugin is discovered, installed or enabled and forgotten when it is removed.
- **Never run what a project file names.** `compile_commands.json` holds a command line
  per file (`"arguments"` / `"command"`): do not execute its `args[0]` (or the string) -
  take the include paths and defines out of it, run your own configured tool. The same for
  makefile targets, `tasks.json`, a `.venv`'s `python`, a `package.json` script.
- **Run with an argument list, no shell.** `subprocess.run([program, *args])` with a list
  (`shell=False`); never build a command string from file names or project data. Take
  `program` from a `"machine"` setting or a name looked up on `PATH`, not from a path
  relative to the project.
- **Ask `ctx.is_trusted()` before you run anything the project influences.**
  `ctx.is_trusted(path=None) -> bool`: `None` is the active window's project folder
  (`True` when the window has none - nothing a folder could name); a folder is trusted
  when it, or a folder above it, was trusted; a file counts by its folder. It never blocks
  and is cheap, so ask right before you start the program (an open project is not
  necessarily a trusted one). Answer *not trusted* with a message that names the command
  *Project: Trust This Folder*, not with a silent failure.
- **`trust_changed`**: `ctx.events.on("trust_changed", fn)` fires (no fields) when the user
  trusts or stops trusting a folder - refresh what depends on it (a status field, a
  disabled toolbar button).

```python
def run_assembler(ctx: api.PluginContext, source: Path) -> None:
    window = ctx.window
    if not ctx.is_trusted(source):
        if window is not None:
            window.status_message("Not run: folder not trusted (Project: Trust This Folder)")
        return
    program = ctx.settings.get_own("assembler")  # "scope": "machine" in plugin.json
    ctx.run_async(lambda: subprocess.run([program, str(source)], check=False, timeout=60))
```

A plugin that also runs on older editors checks `hasattr(ctx, "is_trusted")` (or
`api.VERSION`); there, treat every folder as untrusted for what a project names.

## Imports (v1)

Only the standard library (of Python 3.15: `sys.stdlib_module_names` is the allow-list) and
`untitled3000.api`. Your folder is imported as the package `u3k_plugins.<name>` (built-ins:
`untitled3000.plugins.<name>`) and is **not** on `sys.path`: import your own modules
relatively (`from . import helpers`). Importing other
`untitled3000` modules or `wx` works today but is not a stable contract — the host logs a
warning for user plugins, and a lint test (`tests/core/test_plugin_lint.py`, AST scan)
fails for built-ins. Packages from PyPI: declare them in `requires` and use them as
described below (the import warning also names them: it cannot tell them from editor
internals).

## Python packages (`requires`, `env`)

A plugin that needs packages from PyPI lists them in `plugin.json`; the editor creates an
environment for them **when the plugin is installed** (in the background, with progress in
the status bar; the user can cancel and retry), with **uv** (bundled with the editor) and
the **editor's own Python version**:

```jsonc
{
  "name": "sql_client",
  "version": "0.1.0",
  "entry": "main:activate",
  "min_editor_version": "0.3.0",
  "requires": ["psycopg[binary]>=3.2", "sqlparse>=0.5"],   // PEP 508, each package once
  "env": "plugin"                                           // default; or "project"
}
```

- **`env: "plugin"`** (default) — a private virtual environment of the plugin in the user
  cache (`<cache>/plugin-envs/<name>/<key>/`). Until it is ready the plugin is
  *environment missing*: its commands, keys and menus are registered, but `activate` is
  **not called** — so your code can rely on its packages being installed. An update
  rebuilds the environment only when `requires` (or the lock below) changed; uninstall
  deletes it.
- **Repeatable versions: `uv.lock`.** Put a `pyproject.toml` (with your dependencies in
  `[project] dependencies`) and its `uv.lock` (`uv lock`) into the plugin's folder: the
  editor then runs `uv sync --frozen --no-dev --no-install-project` instead of installing
  `requires` (keep `requires` as the readable list; the lock wins). Mind `requires-python`:
  the environment uses the editor's Python (3.15 today).
- **`env: "project"`** — the packages must come from the **project's** environment (its
  `.venv`), e.g. a tool that must import the project's own code. The editor checks the
  project when the plugin starts and when the user switches projects, and **asks** when
  something is missing (install into the project's environment, or use a private
  environment of the plugin — remembered per project); it never installs into a project
  silently. Your plugin is activated either way: check `ctx.environment.ready`.

**Using the environment** — `ctx.environment` (`api.Environment`, read it when you need
it; it can change, e.g. becoming ready, or another project):

| field | meaning |
|---|---|
| `kind` | `"none"` (no `requires`), `"plugin"` (private) or `"project"` |
| `ready` | complete and usable (`"none"` is always ready) |
| `python` | the environment's interpreter (`Path`; None while not ready) |
| `bin_dir` | its scripts folder (`Scripts` on Windows, `bin` elsewhere): the tools the packages install |
| `site_packages` | its packages (private environments only) |

1. **Recommended: run tools as subprocesses** from the environment — no conflicts with the
   editor or other plugins, any package works:

   ```python
   import asyncio, sys

   async def run_sqlfluff(ctx: api.PluginContext, path: str) -> bytes:
       env = ctx.environment                       # read on the GUI thread
       if not env.ready or env.python is None:
           raise RuntimeError("the plugin's environment is not ready")
       proc = await asyncio.create_subprocess_exec(
           str(env.python), "-m", "sqlfluff", "lint", path,
           stdout=asyncio.subprocess.PIPE,
       )
       out, _ = await proc.communicate()
       return out
   ```

   (`env.bin_dir / ("black.exe" if sys.platform == "win32" else "black")` for a tool's
   own executable.) Start it with `ctx.run_async(...)` so the GUI never waits.
2. **Allowed, with care: import in-process.** While your plugin is active, a ready private
   environment's `site-packages` is **appended** to `sys.path` (with its `.pth` files), so
   `import sqlparse` works in your modules. But you share the editor's process: the editor's
   own packages win over yours (same name → the editor's version), packages of *all*
   plugins share one interpreter (two plugins needing different versions of a package
   conflict — whichever is imported first stays in `sys.modules`), compiled extensions
   (`.pyd` / `.so`) stay loaded until the editor exits (and on Windows keep the
   environment's folder locked until then), and a crash in a C extension takes the editor
   down. Prefer pure-Python packages for this; anything heavy or compiled belongs in a
   subprocess. Never do it for `env: "project"` (another interpreter version).

## Developing and testing a plugin

1. Put the folder into the user plugins folder (**Plugins: Open Plugins Folder**,
   `%APPDATA%\Untitled3000\plugins\<name>\`) and register it in `plugins.json` next to that
   folder (one level up), e.g. `{ "hello": { "enabled": true } }` — or install it from a
   local repository: **Plugins: Install from URL…** accepts a local path / `file:///…` URL
   of a git repository with a version tag.
2. Edit the code, then **Plugins: Reload Plugin…** — the plugin is stopped, its manifest and
   code re-read and (if it was running) started again.
3. Errors, your `ctx.log` lines and why a plugin did not load: **Plugins: Show Log**.
   Retired Plugin API names your plugin used (once per call site, with what to use instead):
   **Plugins: Show API Warnings**, a read-only tab that follows new hits; the plugin manager
   shows one line for a plugin that has some. Nothing reaches the status bar.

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
  layer `plugins` (`default → plugins → user → …`), menu entries (`contributions.extend_menu` →
  `core/plugin_manifest.merge_menu`, used by `MenuController.build` (`ui/menus.py`, `MainFrame.build_menu`); the window's
  subsystems contribute menu entries the same way — [extension points](extensions.md)). `on_startup` plugins and the background update check run after
  the first idle.
- Install safety (`services/plugin_manager.py`): `default_fetch` downloads `https://`
  only and follows redirects only to `https://` (`_HttpsOnlyRedirects`); a `file:` archive
  is read by `read_local_archive`; both stop at `MAX_ARCHIVE_BYTES`. `unpack_zip` refuses
  more than `MAX_ARCHIVE_ENTRIES` entries or `MAX_UNPACKED_BYTES` (the declared sizes
  first, then the bytes really written). Every git command of the manager goes through
  `PluginManager._git`: never the editor's current folder (`cwd` = the plugins folder, or
  the plugin / staging folder), `GIT_CEILING_DIRECTORIES` so git never finds a repository
  above the plugins folder, and `GitRunner.run(own=True)` (the editor's own folder: no
  trust check, so local `file://` plugin repositories still clone).
- Recorded code (`plugins.json` `commit` for git, `tree` = `tree_hash()` = `sha256:<hex>`
  of the files for zip installs): `install(expect=(ref, digest))` raises `CodeChanged`
  (old / new digest) before `_finish` when the install resolves to that ref and the code
  differs; `recorded(entry)` builds `expect` (None for a branch). `restore_missing` and
  `update()` of the entry's own tag pass it; `PluginManagerUI.ask_code_changed` asks
  (`dialogs.confirm`), and a yes installs again with `expect=(ref, new)`.
- A stub runs `_run_contributed`: activate if needed, then call the implementation with an
  `api.CommandContext` built from the core one; the registry already wraps `text` commands
  in an undo group.
- Activation imports through `importlib` with a synthetic package per user plugin
  (`types.ModuleType` with `__path__ = [folder]`, or the folder's `__init__.py`);
  deactivation purges those modules so a reload re-imports from disk.
- `PluginRuntime.guard` wraps every call into plugin code; `report()` writes the Plugins
  log and shows one status message per plugin until it is reloaded / re-enabled.
- Save participants: `host.saves.add` (`PluginSaves`) keeps the registrations
  (`WillSaveEntry`: runtime, function, `ParticipantSpec`, timeout);
  `MainFrame.save_view` asks `host.saves.will_save(...)` for a `SaveRun` (None when no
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
- Environments (`requires` / `env`): the pure planning is `core/plugin_env.py` (key =
  hash of mode, requires, lock / pyproject digests and the editor's `major.minor`; plan =
  create / keep / none + folders to remove; vectors `tests/vectors/plugin_env/`), uv runs in
  `services/plugin_env.py` (`PluginEnvs.ensure` / `remove` / `installed` /
  `install_into`; `find_uv`: bundled → `plugins.uv_path` → `PATH`), the GUI side is
  `ui/plugins/envs.py` (`PluginEnvsUI`: one job per plugin, its asyncio task cancelled
  through the runtime; progress lines coalesced with `post_latest`; `env: "project"`
  answers in `<data>/plugin_envs.json`). `PluginLoader.read_manifest` marks a plugin whose
  private environment is not ready `env_missing` (contributed, never activated);
  `env_ready` loads it again. `PluginManagerUI` calls `envs.ensure` after an install /
  `_move` and `envs.remove` after an uninstall; `restore_missing` re-installs what
  `plugins.json` lists but the disk lacks. `PluginRuntime.add_site_packages` appends a
  ready private environment's site-packages (`site.addsitedir`) before the import; `dispose`
  removes those `sys.path` entries.
- API 1.1.0 window parts: `PluginHost.ui` (`ui/plugins/plugin_ui.py`), installed in every
  window by the subsystem `ui/plugins/subsystem.py` (also windows opened later). Context
  keys: the pure `core/plugin_context.ContextStore` (global + per buffer id, namespace and
  value checks; vectors `tests/vectors/plugin_context/`), returned by a context provider for
  the focused editor or else the active tab; `BufferClosed` drops a view's keys, the runtime's
  `dispose` a plugin's. Status fields: `wx_fields._StatusField` = one `extensions.StatusField`
  `plugin:<plugin>.<name>` per window (that is the key of the field in `frame.ext.status`, e.g.
  `plugin:vim.mode` — what a test reading the status bar asks for). Typed text: `EditorView._on_char` (EVT_CHAR, bound
  before Scintilla's own handler) → `on_text_input` (set in `MainFrame._add_view`) →
  `PluginUI.text_input` → the hooks in order, each behind its compiled `when`. Caret and undo
  groups: `WxView.set_caret` / `begin_undo_group`; the runtime remembers each view's caret
  style + overtype before its first change and the open group handles, and restores / ends
  them in `dispose` (after the subscriptions). Scrolling: `WxView.visible_lines` /
  `scroll_to_line` / `scroll_lines` / `page_lines` / `shift_line` over Scintilla's display
  rows (`GetFirstVisibleLine`, `LinesOnScreen`, `DocLineFromVisible`, `VisibleFromDocLine`,
  `WrapCount`, `SetFirstVisibleLine`); the arithmetic (`zt` / `zz` / `zb` rows, clamping)
  is the pure `core/view_scroll.py` (vectors `tests/vectors/view_scroll/`).
- Secrets (API 1.2.0): `PluginRuntime.secrets` → `ui/plugins/secrets.PluginSecrets` (the
  `api.Secrets`; validation first, then the blocking `services/secrets.SecretService` in
  the loop's executor; `prompt` posts `dialogs.ask_secret` to the GUI thread through the
  dispatcher and gets the answer back with `call_soon_threadsafe`). `PluginHost.secrets`
  (one per editor) holds the OS store (`platform/secrets.native_store()`: `wincred.py`,
  `mackeychain.py`, `libsecret.py` — [platform modules](platform.md)), the session memory,
  one lock for every store call, the once-per-session warning and the index
  `<data>/plugin-secrets.json` (names only). Naming, key / value rules and the index
  operations are the pure `core/secrets_naming.py` (vectors `tests/vectors/secrets/`).
  `plugins.forget_secrets` and the question after `plugins.uninstall` use
  `secrets.forget` / `offer_forget_after_uninstall`.
- Trust (API 1.4.0): `SettingContribution.scope` (`core/plugin_manifest.py`), the registry
  `core/settings_scope.set_plugin_machine_keys` fed by `PluginContributions.update_machine_keys`
  (from `rebuild_layers`), `PluginRuntime.is_trusted` -> `app.trust.is_trusted`,
  `host.event_hub.emit_trust_changed` called from `WorkspaceTrust.changed`.
- Host services (API 1.3.0): `api/host.py` (`Pending`, `Storage`); the pure rules in
  `core/plugin_host.py` (setting keys and the file edit, storage keys / format / limit,
  dialog filters / start / extension; vectors `tests/vectors/plugin_host/`).
  `ui/plugins/host_services.py`: `PendingResult` (a `concurrent.futures.Future`, callbacks
  through the dispatcher, guarded, none after the plugin stopped), `write_setting`
  (`PluginHost.settings_writer` = `services/settings_writer.SettingsWriter`: an asyncio lock
  per file, I/O in the executor, the layer read back in the same worker and applied on the
  GUI thread — see [settings-themes](settings-themes.md#editing-jsonc-files-in-place-corejsonc_editpy))
  and `file_dialog` (`os.path.isdir` of the start in a worker, then
  `dialogs.ask_file_paths` from the dispatcher; parent: a dialog open over the frame, else
  the frame). `PluginHost.storages` = `services/plugin_storage.PluginStorages` (one
  `PluginStore` per file, shared by every activation; read once, one writer job at a time
  per store through `runtime.run_blocking`, atomic writes; `flush()` in
  `PluginHost.shutdown`, `remove_plugin` from `remove_user_plugin`). `WxView.window` /
  `project_root` look the editor up in every window's shown and warm workspaces.
  Backend paths: `Launch.paths` (`core/plugin_backend.BackendPaths`) from each launch,
  kept by `PluginBackend.paths` (env `"plugin"`: set when the handle is made). Blobs:
  `ui/plugins/web._Base.on_blob` / `_blob_event` over `core/webview.BlobAssembler` (one per
  page).
- File watching (API 1.3.0): `api/watching.py`; the pure rules (targets, base folders,
  matching, coalescing, debounce) in `core/plugin_watch.py`. `ui/plugins/watch.py`:
  `PluginHost.watches` (`PluginWatches`, made with the first watch) on top of
  `app.watcher` — named files through `watch_file` (their events arrive through
  `Application._on_disk_event` → `PluginHost.disk_event`), folders / globs through
  `watch_tree(base, …, moves=True)` with the `Matcher` as the `ignore` predicate (runs on
  watchdog's thread); `moves=True` also makes the tree report renames (`Moved`) and
  replacements precisely. Setup (`stat`, `watch_tree`) runs in the executor. Each watch
  coalesces into an `EventBatch` and drops the editor's own saves with
  `FileWatcher.is_own_write` when the batch goes out.
- Debug sessions (API 1.3.0): `api/debug.py`; the pure rules (configuration, `python_path`,
  states, the stop's frame) in `core/plugin_debug.py`. `ui/plugins/debug.py`:
  `PluginHost.debug` (`PluginDebug`, made on the first `ctx.debug`) is one of every
  window's `DebugBridge.listeners` (called after the bridge handled a manager event;
  `None` when the window closes) and keeps a `_Record` per session (id `"<window>:<session
  id>"`) with a `_Session` handle per plugin; a stop fetches 20 frames once when some
  plugin holds a handle. `start` checks the configuration, then
  `DebugBridge.start_config` runs it like a picked one; the bridge's next `initializing`
  session is the plugin's. Requests go to the window's `DebugManager` with the session id
  (`PendingResult` from `host_services.py`).
- Tree views (API 1.3.0): `ui/plugins/trees.py` — `TreeViews` (`PluginUI.trees`, made on
  first use) holds a `PluginTreeView` per `<plugin>.<id>` (the `api.TreeView`), which owns
  the pure `core/tree_view.TreeModel` (loaded levels per parent id, one generation per
  load, stale levels after a refresh; shared by every window) and calls the provider: a
  list arrives at once, an awaitable runs through `run_async`; arrivals reach the windows
  through `dispatcher.post_latest` (never inside the call that asked). Each window has a
  `TreePanel` (an AUI pane `plugin.<key>` added with `frame.ext.add_pane`, like a web pane:
  a `wx.TreeCtrl` + optional `wx.SearchCtrl` + a message line) that merges an arrived level
  into the shown rows with `core/tree_view.reconcile` (longest common subsequence of ids
  stays, O(n log n)) and keeps its own `TreeState` (expanded / collapsed ids, selection,
  first visible row). The states of a window are `PluginUI.tree_states[id(frame)]` while
  the view is not live there, saved in the session as `misc.tree_views`
  (`PluginUI.tree_session` / `restore_tree_session`). Icons: `ui/tree_icons.py` (SVG
  drawings → `wx.BitmapBundle.FromSVG`, a dark and a light set, `TreeCtrl.SetImages`).
  `PluginHost.declared_panes` lists declared tree views with the web panes (View menu,
  `restore_declared_panes`); `PluginUI.toggle_pane` / `pane_titles` serve
  `plugins.toggle_pane` for both kinds; `host.contributions.tree_menu` collects the
  `contributes.menus` entries of `"tree/<key>"`. The web surfaces' visibility handlers are
  the shared base `ui/plugins/web.Visibility`.
- Decorations: `ui/plugins/decor.py` (indicator pool 16-23, annotation style offset + 7;
  `ui/forge/decor.py` calls `reapply` after painting review threads). The number registry
  is in `ui/editor/styling.py`.
- Plugins log: `PluginLog.write` from another thread queues the entry and posts ONE flush per
  burst; `batch_listeners` get the whole batch (the log tab appends it in one call), `listeners`
  still get entries one by one.
