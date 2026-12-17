# Settings, themes and syntaxes

## Adding a setting

1. Add the key with its default to `data/default_settings.jsonc` in the right namespace, with
   a trailing `// description` on the same line (the generated
   [settings reference](../user/reference/settings.md) is built from these comments; a test
   fails if one is missing). `// --- section ---` lines group keys in the reference.
2. Read it where it is used:
   - in an editor: `view.setting("editor.my_key", default)` — honours per-syntax settings and
     per-tab overrides;
   - elsewhere: `app.settings.get("ns.key", default, syntax=None)`.
3. React to changes: `EditorView.configure()` re-applies everything on `SettingsChanged`
   (through `EditorPage.configure_when_shown`: the tabs shown now at once, hidden tabs when
   they are shown next — restyling costs 20-80 ms per tab; zoom works the same way); for
   other consumers subscribe on the event bus (`app.bus.on(SettingsChanged, …)`) and check
   `evt.keys` (leaf paths such as `editor.font_size`).
4. Regenerate docs: `uv run python tools/gen_docs.py`.

Model (`core/settings.py`): each layer is a nested tree; `get("a.b.c")` walks it; top-level
dotted keys in files are normalised into the tree (`normalize_tree`). `get` returns the value
at the key in `effective()`: objects (namespaces, `files.associations`, `lsp.servers`,
`terminal.profiles`) are deep-merged over the layers and returned as a fresh copy; any other
value is the highest layer's, as is (don't mutate a list you got). Chain:
default → user → default[syntax] → user[syntax] → project → project[syntax]
(+ view overrides in `EditorView.overrides`). `SettingsLoader` knows the files and reloads the
right layer when one of them is saved (`Application.on_file_saved`). A parse error keeps the
previous layer and is reported. Every malformed input is a `SettingsError` (never an
exception out of the loader): unreadable or non-UTF-8 files, a project's `"settings"` that is
not an object, and nesting too deep for Python's recursion limit (`jsonc.loads` and
`parse_settings_object` turn `RecursionError` into `JsoncError`). `keymap.load_bindings`
likewise turns `OSError` / `UnicodeDecodeError` into `KeymapError`, so a broken
`keymap.jsonc` never stops the start.

## Settings validation

`core/settings_check.py` (no wx, no I/O) checks a settings file's *text* — the
`core/jsonc_edit` span tree, so every finding has a position:

- `build_schema(default_tree, plugin_tree=…, open_namespaces=…, syntaxes=…)` turns the
  default tree (`default_tree_from_text`: read from the text, an object that appears twice is
  merged rather than "last one wins") into `SchemaNode`s. Objects whose default is `{}` and
  `null` defaults are open; `MAP_SETTINGS` (`lsp.servers`, `terminal.profiles`) take free
  names checked against the union of the shipped entries' keys; `_OPEN` lists values that are
  not checked at all; `ALSO_TYPES` lists extra accepted types (`files.watch.force_polling`: a
  list too).
- `check_settings_text(text, schema, kind=…, theme_names=…)` → `SettingsProblem`s (message,
  key, char offsets, 0-based line / UTF-8 byte column, severity, code). `kind`:
  `"settings"`, `"syntax"` (a `<config>/syntax/<name>.jsonc` file), `"project"` (only
  `settings` / `syntax` of project.json; `PROJECT_KEYS` and plugin sections are project
  config). Unknown keys are relocated by searching the schema for the same name and scoring
  each place by how many of the value's settings fit there; else `difflib` finds a sibling.
- `ui/settings_problems.py` (`app.settings_problems`) reads the files on the executor after
  startup (`start()`), on save (`file_saved()`), on project changes and plugin-layer changes,
  and fills one app-wide `DiagnosticStore` (server `"settings"`). `ProblemsPane.add_store`
  lists it in every window; `LspBridge.watch_store` paints it on any view of those files
  (with or without a language server) and shifts it with edits until the next check.

**A new open section** (free keys) → add its path to `MAP_SETTINGS` / `_OPEN` or give it a `{}`
default; `tests/core/test_settings_check.py` runs the whole default file through the
checker in three layouts, so a false positive fails there.

## Setting scopes and trusted folders

A project's `.untitled/project.json` must never be able to make the editor run a program of
its choosing just because the folder was opened. Two pieces enforce that:

- **Scopes** (`core/settings_scope.py`, no wx): `MACHINE_SCOPE` lists the settings that name
  a program, its command line or arguments, its environment or an interpreter (dotted keys,
  `*` = one segment; a pattern covers its subtree, e.g. `terminal.profiles`).
  `NOT_MACHINE` lists the settings whose *names* look like that but are not, with the reason.
  `tests/core/test_settings_scope.py` fails when a new string / list / object setting whose
  name looks like a program (`*_path`, `*command*`, `args`, `env`, `*_dir`, `*driver*` …) is
  in neither list — **every new setting of that kind needs a scope decision**.
  Plugins add theirs at runtime: `"scope": "machine"` on a `contributes.settings` entry
  (`SettingContribution.scope`); `PluginContributions.rebuild_layers` registers them with
  `set_plugin_machine_keys(plugin, keys)` (a process-wide registry that `scope_of`,
  `split_tree` and the Problems check consult; tests reset it in `tests/conftest.py`) and
  applies the project layer again, so install / remove / reload take effect at once.
  `MACHINE_PROJECT_KEYS` are the project.json keys outside `"settings"` of the same kind
  (`"python"`, `"claude": {"config_dir"}`).
- **Trust** (`core/trust.py`, no wx): `TrustStore` (the trusted roots, `migrated` marker;
  `<data>/trusted_folders.json`, never a setting), containment (`path_key`: case-insensitive
  on Windows, one WSL spelling; a resolved real path counts too), `TrustNeeds` (what a
  folder would need trust for; its `fingerprint` decides when to ask again),
  `venv_programs`, `SessionDecisions` ("Keep Restricted" answers of the session).
  `ui/trust.py` (`app.trust`) ties it to the app: migration on the first start (recent and
  session projects become trusted once), the question (`dialogs.ask_trust_folder`, asked
  from `ProjectOpener` after the project is ready / its project.json changed), `ask_for`
  for explicit actions (debug start) and `changed()`, which re-applies the project layer
  and calls `trust_changed()` on the LSP / git / forge hubs.

`SettingsLoader(is_trusted=…)` applies the project layer **without** its machine settings
when the project root is not trusted (`split_tree`) and keeps their keys in `held_back`;
`reapply_project()` applies it again after a trust change. No `is_trusted` = untrusted.
`check_settings_text(..., trusted=False)` reports each held-back key in the project file
(code `untrusted`).

**The spawn rule for new code**: anything that takes a program, arguments, environment or
an interpreter from settings or from the project folder goes through the scope check:

1. a new setting of that kind → `MACHINE_SCOPE` (the loader then holds it back for you);
2. a program taken from the project folder itself (a `.venv`, a path relative to the
   project, a project.json key outside `"settings"`, a file such as launch.json) → only when
   `app.trust.is_trusted(root)` (or the `trusted=` parameter of the service function,
   default *untrusted*); otherwise fall back to `PATH` / the bundled tools or ask with
   `app.trust.ask_for` when the user started the action;
3. look programs up with `core.programs.which` (never `shutil.which`: on Windows it searches
   the current directory first) and start them through `services.process` (which resolves a
   bare name to an absolute path the same way). The editor also sets
   `NoDefaultCurrentDirectoryInExePath` and leaves its start directory at startup
   (`platform.leave_start_directory`); terminals get the environment without that variable
   (`platform.user_environment`).

A shell command line built from a template (launch.json `"build"` as a string) substitutes
variables with `core.launch.substitute_shell`, which quotes each value for where it lands
(cmd.exe or POSIX sh; unquoted, inside `"…"` or `'…'`). The cmd.exe rules live in
`core/cmd_quote.py` (`cmd_arg`, `cmd_segment`).

## Themes

`data/themes/<name>.jsonc` (user themes in `<config>/themes/`). Built in: `untitled-dark`
(the default) and `untitled-light`, its counterpart with the same keys and roles;
`core.theme.THEME_ALIASES` maps `"dark"` / `"light"` to them (`resolve_theme_name`,
used by `Application.load_theme`, which falls back to `DEFAULT_THEME` and leaves the
reporting to the settings check). `tests/core/test_theme.py` checks that the light theme
has every key and scope of the dark one and that text / background pairs of both reach
WCAG contrast (4.5 for text, 3 for secondary text and marks) — a new `ui` key goes into
both themes. Keys whose code fallbacks are tuned for dark backgrounds (`review_*`,
`plugin_highlight`) are set explicitly in the light theme.

```jsonc
{
  "name": "Untitled Dark",
  "dark": true,                 // also decides native dark mode with ui.dark_mode = "auto"
  "ui": { "background": "#1e1f22", "selection": "#264f78", … },   // chrome + editor colours
  "scopes": { "comment": { "fg": "#6a9955", "italic": true }, … } // syntax token classes
}
```

- `ui` keys used today: background, foreground, caret, selection, selection_inactive,
  selection_foreground (optional), additional_selection, line_highlight, gutter_*, fold_*, indent_guide, whitespace, brace_*, ruler, chrome_*,
  tab_*, palette_*, status_*, info_* (`info_background` / `info_foreground`: informational bars, e.g. the language pack offer), minimap_viewport, find_highlight, tree_ignored (ignored entries
  in the Files tree), sidebar_* (optional), diff_* (the diff view: `diff_added_background`,
  `diff_removed_background`, `diff_added_word`, `diff_removed_word`, `diff_filler`,
  `diff_hunk_background`; optional `diff_added_gutter`, `diff_removed_gutter`,
  `diff_selection` — sent to the page as `--diff-*` CSS variables, derived from `git_added` /
  `git_deleted` over `background` when missing: `core/diffview.diff_theme_vars`,
  [diffview](diffview.md#commands-keys-settings-context-theme)). Missing
  keys fall back to `background`/`foreground` where sensible (`Theme.color(key, fallback)`).
- Selections (`ui/editor/styling.apply_selection_colours`): `selection` /
  `additional_selection` while the editor has the focus, `selection_inactive` for all of them
  otherwise — `EditorView` swaps them on `EVT_SET_FOCUS` / `EVT_KILL_FOCUS`, because the
  Scintilla of wxPython 4.3 (5.0.0) has no inactive-selection colours of its own
  (`SCI_SETELEMENTCOLOUR` with `SC_ELEMENT_SELECTION_INACTIVE_*` and
  `SCI_SETSELECTIONLAYER` arrived in 5.0.1 and are ignored). The find panel keeps the view
  active while the focus is in it (`show_selection_active`): the current match is the
  selection. Selected text uses `selection_foreground`; without it the text keeps its
  syntax colours (wxSTC's own default, the system's white highlight text, is switched off).
  The importer only writes `selection_foreground` when the Sublime scheme sets it.
  `tests/core/test_theme.py` checks the selection and current-match (find highlight drawn
  over the selection) contrast.
- **Native controls** (`ui.dark_mode`, `ui/app.py`): `native_appearance(mode, theme.dark)`
  decides dark / light; `Application.sync_native_appearance` applies it — at startup
  (`live=False`, before the first window: `wx.App.MSWEnableDarkMode` on Windows,
  `SetAppearance` on macOS / GTK) and on every change of `theme` / `ui.dark_mode` (also a
  saved theme file) that flips it (`live=True`). wx on Windows themes a window only when it
  is created, so the live switch first changes wx's mode (`MSWEnableDarkMode(Always)` /
  `(Auto)` — wx has no "force light"; that is why a dark Windows desktop keeps wx's
  custom-drawn dark menu bar) and then calls `platform.set_native_dark_mode`
  (`platform/windark.py`): `SetPreferredAppMode` + `FlushMenuThemes` (popup menus), then
  for every window of the GUI thread (`EnumThreadWindows` + `EnumChildWindows`, hidden and
  non-wx children included, WebView2 / menu windows skipped) `AllowDarkModeForWindow` +
  `SetWindowTheme` with the class's theme (`theme_for_class`: `DarkMode_Explorer`,
  `DarkMode_CFD` for combo boxes, `ExplorerStatusBar` as the status bar's id …, the
  defaults in light) and `SWP_FRAMECHANGED` for windows with scroll bars, the title bar
  (`DWMWA_USE_IMMERSIVE_DARK_MODE`), `DrawMenuBar` and a redraw. The terminal's xterm.js
  draws its own scroll bar from the theme. Tests: `tests/ui/test_native_appearance.py`.
- `scopes`: style = `fg`, `bg`, `bold`, `italic`, `underline`. Dotted scope names fall back
  to their parent (`string.doc` → `string` → `default`).

## Syntaxes and lexers

- `core/syntax.py` — syntax ids, file extensions/names, comment tokens (used for detection,
  per-syntax settings and comment toggling).
- `ui/editor/lexers.py` — for each syntax id: Scintilla lexer constant name, keyword lists,
  lexer properties and a map *Scintilla style constant → theme scope*. Constants are referenced
  by name and resolved with `getattr`, so a constant missing in a wxPython build is skipped.
- Adding a language = a `SyntaxDef` + a `LexerDef` (+ test in `tests/core/test_syntax.py`).

## Shipped data files

`default_keymap.jsonc`, `default_menu.jsonc`, `default_settings.jsonc` and themes are parsed in
`tests/core/test_data_files.py`; `tests/ui/test_smoke.py` checks that every command they
reference exists.

## Editing JSONC files in place (`core/jsonc_edit.py`)

Code that changes a *user's* file (settings, keymap) must keep their comments and layout, so
it never re-serialises the file. `jsonc_edit.parse` builds a span tree (start / end offsets
of every value, key and comma; same syntax as `core/jsonc`), and:

- `set_member(text, ["editor", "font_size"], 13, note=…)` replaces the value everywhere it
  is set (nested, and top-level dotted keys such as `"editor.font_size"`), or inserts it
  into the deepest existing object along the path (a new namespace is written multi-line),
  with `note` as a trailing `// comment`;
- `append_items(text, items, header=…)` adds one-line items at the end of a top-level list;
- `append_to_list(text, path, items)` appends (multi-line) items to a nested list and returns
  where the first one starts (launch.json configurations);
- `member_at(text, key)` → offset of a top-level member (or `None`; `JsoncError` for a broken
  file), `add_member(text, key, source)` adds a multi-line member with its comments (the
  project.json `"docker"` section) in place of a whole-line `// "key": …` comment, else at
  the end, re-indented to the file's indentation step.
- `remove_member(text, path)` removes every member that sets the path (nested or dotted),
  with its comma and trailing comment — whole lines when it has them to itself;
- `within=("settings",)` (both): the path is looked up in that object as if it were the top
  level — a project.json's `"settings"`, whose dotted keys count (`set_member` creates the
  object); `pretty=True`: a long object / list value is written over several lines.

Plugins write their own settings this way (`ctx.settings.set` / `unset`, plugin API 1.3.0):
`core/plugin_host.edit_setting` (the user file, or project.json's `"settings"`),
`services/settings_writer.SettingsWriter` (in the background, in order per file, bytes kept:
CRLF / BOM), then `ui/plugins/host_services.write_setting` applies the layer it read back
(`SettingsLoader.read_user_layer` / `set_user_layer`, or `project_config_changed`).

Inserted lines copy the siblings' indentation, CRLF files stay CRLF, the file's
trailing-comma style is kept. App-owned files keep using `jsonstore` / `jsonc.dumps`.
Files the user owns (`settings.jsonc`, the importer's targets) are written with
`jsonstore.atomic_write_bytes(..., user_file=True)`: a symlinked file (a dotfiles repo) stays
a link to the rewritten target and keeps its permission bits. App state without
`user_file` is private (`0o600`) and replaces whatever is at the path
(`core/safe_write.py`: unique temp file created with `O_EXCL`, removed on every failure).

## Importing settings from other editors (`core/importers/`)

The importer reads Sublime Text's files. User guide (mapping tables):
[Importing settings from other editors](../user/importing-settings.md). All logic is wx-free; `ui/settings_import.py` + `ui/commands/import_cmds.py` are a thin layer.

| Module | Role |
|---|---|
| `resources.py` | `locate()` the data / program folders (env, platform and home are injectable for tests); `scan()` indexes loose files and `.sublime-package` zip members as `Packages/<pkg>/<path>` (bundled zip < installed zip of the same package < loose file); `ResourceIndex.find()` resolves Sublime 4's bare file names; `loads()` = Sublime's JSON (comments, trailing commas, raw tabs in strings) |
| `settings_import.py` | `SETTINGS_MAP` (Sublime key → our dotted key + converter raising `Skip(reason)`), `KNOWN_UNMAPPED` reasons, `syntax_for()` (per-syntax file names → syntax ids) |
| `keymap_import.py` | `convert_key()`, `convert_context()` (→ `when`, raises `Unsupported`), `COMMANDS` (ordered `CommandRule`s: `match` args must be equal, `free` / `defaults` args are tolerated, any other arg makes the rule not apply), `convert_keymap()` (drops duplicates and bindings already in the keymap, names what a binding replaces) |
| `colors.py` | colour values → `Color` (RGBA); `color()` adjusters; `Color.over(bg)` flattens alpha |
| `selector.py` | scope selectors (`,` `|` `-` `&` `()`, descendant paths) → a score `(depth, parts, path length)`; the best score wins, the later rule on ties |
| `color_scheme.py` | `.sublime-color-scheme` / `.tmTheme` → one dict shape; `merge_override()` (a `Packages/User` scheme of the same name); `convert()` → our theme object (`GLOBALS_MAP`, derived chrome colours, `SCOPE_TARGETS` — one representative Sublime scope stack per style of ours, resolved per property); `render_theme()` |
| `plan.py` | `build_plan()` (blocking: run it on the runtime) → `ImportPlan` with one `FileChange` (path, old text, new text, preview lines) per target, skipped items per section, values already in effect, notes; `apply_plan()` re-checks every target against the old text (`PlanConflict`), backs up existing files (`<name>.sublime-backup-<YYYYmmdd-HHMMSS>`) and writes atomically |

Adding a mapping: a row in `SETTINGS_MAP` (the target must exist in
`default_settings.jsonc` — `tests/core/test_import_settings.py` checks it) or in `COMMANDS`
(the target must be a registered command — `tests/core/test_import_keymap.py`), a test case,
and the row in the user guide. A new style in our themes needs a `SCOPE_TARGETS` entry, a new
`ui` key a derived value in `color_scheme._derived` (otherwise it gets a neutral mix of the
scheme's background and foreground; semantic `diagnostic_` / `git_` / `debug_` keys come from
the base theme).

Tests build a small fake installation (`tests/import_fixtures.py`: loose files and zips we
write ourselves) — Sublime's own packages are never copied into the repository (licence);
the converter is read-only against an installed Sublime at runtime.
