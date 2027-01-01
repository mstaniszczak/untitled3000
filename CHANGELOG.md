# Changelog

All notable changes to Untitled 3000 are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Until 1.0,
minor versions may still change settings, commands and the plugin API.

## [Unreleased]

### Added
- **MicroPython: mount the project folder on the board** (`micropython.mount` / `micropython.unmount`,
  like `mpremote mount`): the board imports files straight from your computer over the
  connection, no sync. The active target's sync root appears as `/remote`; Run Current File uses
  it; a soft reset keeps the mount. Read-only unless the new machine setting
  `micropython.mount_writable` is on (then only inside the folder; `..` and links out are
  refused; `.git`, `.env`, the secrets file and the sync's excluded files are never shared). Status bar marker `⛓ mounted: <folder>`, new context key `micropython_mounted`.
  Serial and socket connections only.
- **Git Log** (*Git: Show Log*, `git.show_log`; *View: Toggle Git Log Pane*): a dockable pane with
  the commit graph (lanes, merges, branch colours), the ref tree (HEAD, local, remote, tags), a
  filter row (message or hash, regex, match case, author, all branches), the details of the
  selected commit with its changed files (a click opens that commit's DIFF tab) and *Copy
  Hash*. The history is read in portions off the GUI thread (`git.log.max_commits`,
  `git.log.order`, `git.log.max_lanes`) and re-read when a ref moves. *Git: Show History*
  (`git.show_history`, in the file tree and tab menus) narrows it to a file or folder; new
  command `git.copy_commit_hash`. **Commit actions** in the commit's right-click menu: *Checkout…*
  (a branch at that commit, or a detached HEAD), *New Branch Here…*, *New Tag Here…* (light or
  annotated), *Cherry-Pick*, *Revert* (merge commits against the first parent, asked first),
  *Reset Here* (Soft / Mixed / Hard; Hard lists the files that lose changes, also untracked
  ones in the way, warns about files Local History cannot keep, and keeps a copy in Local
  History first; it does not reset if that fails) and *Compare with
  Local…*. A cherry-pick or revert stopped by conflicts shows a banner with Continue / Abort.
  New commands `git.checkout_commit`, `git.create_branch_at`, `git.create_tag_at`,
  `git.cherry_pick`, `git.revert_commit`, `git.reset_to_commit`, `git.compare_with_local`,
  `git.cherry_pick_continue`, `git.cherry_pick_abort`, `git.revert_continue`, `git.revert_abort`.
  **Git Log polish**: *Since* / *Until* date filters; a search box over the ref tree; starred
  *Favourites* (`git.toggle_favorite_ref`, right-click a ref); the filters and favourites are
  remembered per project (`git-log-views.json` in the user data folder); keys in the list
  (`j` / `k`, Enter = DIFF of the first changed file, Ctrl+C / Ctrl+Shift+C = hash / short
  hash; new commands `git.log_select_next`, `git.log_select_previous`, `git.log_open_diff`,
  context key `git_log_list_focus`; Enter no longer moves to the file list); branch colours
  follow the theme (3:1 contrast; optional `git_lane_0`..`git_lane_7` theme colours); a
  collapsed-lane arrow has a tooltip and a click jumps to the other end of the lane.
- **MicroPython tests without a board.** *MicroPython: Run Tests (No Board)*
  (`micropython.run_tests`), *Run Current Test File (No Board)* (`micropython.run_test_file`)
  and *Cancel Tests* (`micropython.cancel_tests`) run your `unittest` tests on the unix port
  of MicroPython. Docker is the default (the official `micropython/unix` image, no network,
  project read-only; the image is downloaded only after you confirm); a `micropython` program
  (also `wsl -e micropython`) is the alternative. Output in the Debug Console, failures as
  Problems rows, results as JUnit XML in `.untitled/local/mpy-tests.xml`. New settings
  `micropython.unix_runner`, `unix_image`, `unix_command` (machine scope), `test_glob` and
  `test_timeout_s` (default 120 s). With several targets the run uses the active target's sync
  root (the one it started on) and the output names it.
- **MicroPython secrets** (`micropython.edit_secrets`, *MicroPython: Edit Secrets…*): Wi-Fi
  passwords and API keys per project and target in the system credential store, shown masked;
  sync writes them to the board only, as `NAME = 'value'` lines in `micropython.secrets_file`
  (new setting, default `secrets.py`), never as a file in the project. Sync also warns about
  string literals that look like passwords in the sources (`# mpy: allow-secret` accepts a
  line), and saving the secrets file from the board into the project asks first.
- **Homebrew (coming soon)**: the release pipeline can keep a Homebrew tap of the signed macOS
  package in step with every final release; `brew install --cask
  mstaniszczak/untitled3000/untitled3000` will work once the tap is published (not yet for
  0.12.0 — download the `.dmg` meanwhile).
- Commands for a breakpoint by id, used by the Breakpoints pane's row menu (no change for the
  user): `debug.edit_breakpoint_by_id`, `debug.set_breakpoint_enabled_by_id`,
  `debug.remove_breakpoint_by_id`, `debug.go_to_breakpoint_by_id`.
- **Several MicroPython targets in one project**: `"micropython": {"targets": [...]}` in
  `.untitled/project.json` lists the boards (each with its own `sync_root`, `device_root`,
  `board`, `port`, mpy options and optionally `packages`; missing keys fall back to the flat
  keys, which alone still work as before). With two or more targets the status bar shows
  `MicroPython: <name>`; *MicroPython: Select Target…* (`micropython.select_target`) picks
  the active one, remembered per project on this computer. Sync, run, Device Files, packages,
  Board Info, the pin checks and the import check act on it; switching to a target on another
  port while connected asks first.
- *Terminal: Switch View…* (`terminal.switch_view`): switch the bottom tabs of a Claude Code
  terminal (*Console* / *Agent changes*) from the palette or a key binding, not only by click.

### Changed
- Plugin API 2.0.0 moves from editor 0.12.0 to **0.13.0**, and the compatibility mode for
  plugins not yet on `"api": 2` from 0.12.0–0.13.0 to **0.13.0–0.14.0**: editor 0.12.0 brings
  the Git Log view and keeps Plugin API 1.x.

### Fixed
- Plugin API: wrapping a method of an editor object (`real = view.method; view.method =
  wrapper`) recursed forever since Plugin API 1.11.0 (editor 0.11.0).
- The compiled `.mpy` cache no longer grows forever: entries unused for 30 days are removed, and
  the folder is kept under 256 MB (least recently used first) when a sync compiles.
- The *Plugins Log* tab is no longer kept in the session (it came back as an "Untitled"
  tab after a restart) and *Save All* / the unsaved-changes list no longer offer to save it.
- A diff tab whose page loaded after the review annotations were ready showed none of them
  (no risk badges, no folded cosmetic hunks) until the next refresh.

## [0.11.0] - 2026-12-29

### Added
- **Plugin API 1.11.0**: the start of the move to Plugin API 2.0.0 (editor 0.12.0). Nothing
  breaks: a spelling that goes in 2.0.0 still works and is reported once per call site in the
  Plugins log (and the editor log). Ordinary users see nothing; plugin authors get the new
  command *Plugins: Show API Warnings* (`plugins.show_api_warnings`, Plugins menu: each
  plugin's retired names, call sites — double-click to open — replacements and guide links,
  updating while open) and a note on the plugin in *Manage Installed Plugins*. Reloading or
  removing a plugin forgets its warnings. When a plugin is activated or
  reloaded the editor also reads its code (heuristic; may miss aliased uses) and lists retired
  spellings in code that may never run in a separate section of that tab
  (`python -m untitled3000.core.plugin_api_lint <plugin folder>` does the same for a plugin
  repository's tests). `U3K_PLUGIN_API_DEPRECATIONS=error` turns every use
  into an error, and so does the new manifest key `"api": 2` for that plugin (`"api"`: the API
  major the plugin is written for; missing = 1; a malformed value is a manifest warning and
  reads as 1; a major newer than 2 is refused). New: `api.PluginApiDeprecationWarning`;
  `Window.open_file` returns a `Pending[View]` that fails when the file cannot be opened
  (`FileNotFoundError` / `OSError`, `ValueError` for a binary file, `IsADirectoryError` for a
  folder — it still opens as the project — `RuntimeError` for a closed window, which used to
  raise from `open_file` itself); `WebDialog` is a `Pending` (`then(fn, on_error=None)`;
  unchanged: `fn` runs soon after the call, never inside it); `on_will_save(syntaxes=)`; the
  backend error codes (`api.BACKEND_CRASHED`, `api.METHOD_NOT_FOUND` …) are exported by
  `untitled3000.api`. Reported from now on: `open_file(then=)`, `on_will_save(languages=)`,
  changing `TabGroup.views` / `StoppedEvent.frames` in place, and any name of the editor's own
  objects that is not in `untitled3000.api` (`ctx.host`, `tree_view.rt`, `pending.set_result`,
  `view.editor`, `window.frame`, underscore names …): `activate(ctx)` gets a facade of the
  context, and so do the debug sessions, diagnostic collections, `Pending` results, web
  surfaces and dialogs, preview provider handles, tree views, tab toolbars, tasks and status
  fields (`isinstance(x, api.<Type>)`, `is`, `==`, weak references and setting your own
  attributes keep working). Each plugin now gets its own `StoppedEvent`, so one plugin's change
  no longer reaches the others; a toolbar button's / toggle's `args` dict is copied when the
  toolbar is set; `window == window` compares the frames. Fixed: removing a running plugin now
  stops it first. Old plugins keep running in 0.12.0 in a compatibility mode until 0.13.0.
  Migration guide: `docs/dev/plugin-api-2.md`.
- **MicroPython import check.** An import that neither the board's firmware nor the sync root
  (with its `lib/`) provides gets a squiggle and a Problems row (source `micropython`), in files
  under the sync root of a MicroPython project. Judged by the board's own module list when known
  (warnings; read at connect from the stored copy, or by the new command *MicroPython: Read Board
  Modules*, `micropython.read_board_modules`), else by a built-in list per port (hints, marked
  approximate). `try: import x / except ImportError`, `TYPE_CHECKING`, relative imports and `u`
  aliases are not flagged. *LSP: Code Actions...* offers *Install <package> with mip* (or a search
  of the index), also in files without a language server. New setting
  `micropython.check_imports` (default true).
- **Live chart** (MicroPython): *MicroPython: Toggle Live Chart* shows a pane that draws the
  numbers your program prints (`1 2 3`, `1,2,3`, `temp:21.5 hum=40` per line) as it runs, with
  pause, a time window, series on/off, clear and *Export CSV...* (all of the buffer). Nothing
  is parsed or kept while the pane is hidden. New setting `micropython.chart_max_points`
  (default 20000) and commands `micropython.toggle_live_chart`, `micropython.export_chart_csv`,
  `micropython.clear_live_chart`. A comma always separates values (no decimal comma).
- **MicroPython: new boards.** Pin analysis, the pinout, hovers and *Flash Firmware...* know
  the **Raspberry Pi Pico 2 / Pico 2 W** (RP2350, ids `rp2350` / `rp2350w`), the **ESP32-C6**
  (`esp32c6`), the **ESP32-C5** (`esp32c5`, firmware offset `0x2000`) and the **ESP8266**
  (`esp8266`: GPIO6-11 flash, GPIO16 limits, `ADC(0)` = A0; flashed with `--flash-size
  detect`). A connected board is recognised from its `machine` string. A Pico 2 `.uf2` (one
  absolute block + the ARM or RISC-V image) is accepted for an RP2350 board only; Pico and
  Pico 2 files are no longer mixed up, and an ESP image for another chip is refused before
  flashing. The `micropython.board` setting takes the new ids.
- **MicroPython: Flash Firmware... has a Download... button.** It lists the versions (and
  variants such as RISC-V) of the board's official micropython.org page and fetches the chosen
  file into the cache, only when you click Download. The site publishes no checksums, so the
  dialog shows what was checked (https to micropython.org, size limit, image checks) and the
  sha256 pinned at the first download. If the page layout changed, it offers to open the page
  in the browser. Choosing a file stays the default.
- **MicroPython packages (mip)**: *MicroPython: Install Package (mip)...* installs a
  micropython-lib package (picker over the index, or `name@version`, `github:` / `gitlab:` /
  `codeberg:` / https links) into `lib/` of the sync root on your computer; the normal sync
  uploads it, the board needs no network. Dependencies come along; files are `.mpy` for a
  connected board, else `.py`. Index files are checked against their published hash. The list
  is kept in `.untitled/project.json` (`micropython.packages`); *Remove Package...*, *Restore
  Packages...* (checks every file's recorded SHA-256; asks first in a folder you have not
  trusted) and *List Packages* work from it. New setting `micropython.mip_index` (machine
  scope).
- Features that were reachable only from a button, a context menu or a key handler are now
  named commands (palette, keybindings; the buttons and menus run them, behaviour unchanged).
  New command ids: `terminal.copy`, `terminal.paste`, `terminal.select_all`, `terminal.next`,
  `terminal.previous`; `debug.edit_watch`, `debug.remove_watch`, `debug.remove_all_watches`,
  `debug.set_variable_value`, `debug.set_exception_filter`, `debug.set_exception_condition`;
  `micropython.open_device_file`, `micropython.download_device_file`,
  `micropython.upload_files`, `micropython.upload_selected_in_files`,
  `micropython.new_device_folder`, `micropython.rename_device_file`,
  `micropython.delete_device_file`, `micropython.refresh_device_files`; `sidebar.open`,
  `sidebar.copy_path`, `sidebar.reveal`; `file.reload_from_disk`, `file.keep_my_version`,
  `file.show_disk_diff` (the buttons of the "changed on disk" bar).
- **Compile to `.mpy` at sync** (settings `micropython.mpy_compile`, `mpy_exclude` (default
  `main.py`, `boot.py`), `mpy_opt_level`; off by default): the sync compiles `.py` files with
  mpy-cross, matching the board's firmware, from a private environment downloaded once after you
  confirm. The plan shows `x.py → x.mpy` and removes the stale `x.py` on the board; the tool's
  `.mpy` format is checked against the board before anything is uploaded; a source error is
  shown on its line and that file is not uploaded.
- **MicroPython sync plan shows the flash use**: `after sync: 1.3 MB of 1.4 MB used`
  (every file rounded up to the file-system block, replaced and deleted files counted); it
  follows the checkboxes, and a plan that does not fit asks for a confirmation before
  anything is uploaded.
- New command **`micropython.board_info`** (*MicroPython: Board Info*): firmware, machine, free
  RAM, flash, CPU frequency and `.mpy` format of the connected board. A running program is
  only interrupted after you confirm.

### Fixed
- A number with thousands of digits in `settings.jsonc`, a saved undo history, an update
  check or plugin tag answer, a Claude Code lock file or message, or the output of
  `docker version` no longer escapes as an unexpected error: the file or answer is treated
  as invalid like any other bad input.
- Errors while reading a project's settings in the background or while checking for tabs of
  deleted files are logged instead of dropped silently.

## [0.10.2] - 2026-12-23

### Added
- **Plugin API 1.10.0** (additive): a pack debugger's manifest entry takes
  `"can_pause": false` for adapters that cannot interrupt a running program (Xdebug). *Debug:
  Pause* is then greyed out (menu, Call Stack button; the tooltip says why) for sessions of
  that type, the palette hides it and F6 shows the reason in the status bar (new context key
  `debug_can_pause`, command `debug.pause_unavailable`). Python and the other debuggers are unchanged; editors before
  0.10.2 only warn about the unknown key.
- **Plugin API 1.10.0**: `width=` (DIPs) on `ctx.web_pane` / `ctx.tree_view` and a `"width"`
  key in `contributes.panes` / `tree_views` give a `"right"` pane its first width (at most half
  the window). Such a pane opens in a column of its own instead of the minimap's narrow one;
  `"left"` and `"bottom"` panes ignore it. It is used while the layout has no saved place for
  the pane; after that the saved layout wins (*View: Reset Pane Layout* applies the default). Editors before 0.10.2 reject the keyword (use the manifest key there).
- New setting **`editor.ctrl_click`** (based on untitled3000#10 by bstaniszczak):
  `"add_caret"` (default, unchanged) or `"definition"`. With `"definition"`, Ctrl+click
  (Cmd+click on macOS) on a name runs *Go to Definition* like F12 (same providers and the same
  list when there are several targets); while Ctrl is held the name under the mouse is
  underlined with a hand pointer, Ctrl+Alt+click adds a caret, Ctrl+drag still adds a
  selection range. The setting can be set per syntax.
- **Terminal: Run Project Script…** (`terminal.run_script`, Terminal menu) lists the scripts
  of the `package.json` and `composer.json` nearest to the active file and runs the picked
  one in a new terminal tab in that folder: `npm` / `pnpm` / `yarn` / `bun` (chosen by lock
  file, then `packageManager`) `run <name>`, or `composer run-script <name>` (Composer's
  event hooks are left out). It uses the project's terminal profile (WSL, compose) and asks
  to trust an untrusted folder first. Based on untitled3000#10 by bstaniszczak.
- More file names get a syntax: JSON for `.eslintrc`, `.prettierrc`, `.stylelintrc`,
  `composer.lock`, `symfony.lock` and `*.json5`; YAML for PHPStan's `*.neon`; XML for `*.xlf`,
  `*.xliff` and `*.xml.dist` (`phpunit.xml.dist`); INI for `.npmrc`. JSON that allows comments
  (`.babelrc`, `.eslintrc`, `.stylelintrc`, `*.jsonc`, `*.json5`, `*.code-workspace`) is
  announced to language servers as `jsonc`. Based on untitled3000#10 by bstaniszczak.

### Fixed
- Programs that are batch files (`.cmd` / `.bat`: npm shims such as `prettier.cmd`,
  `claude.cmd`, Composer's `phpstan.bat`) now start from a project folder with `%`, `(`, `)`,
  `,`, `;`, `=` or `!` in its path (`C:\Work\100% (x)\node_modules\.bin\prettier.cmd`); they
  used to fail. The same holds for terminals (`claude.cmd` in the Claude terminal). A folder with `&`, `^`, `|`, `<` or `>` in its name works through its 8.3 short
  path when that has none of them; otherwise it cannot work (the batch file would run the name
  as commands), so the editor now says so, naming the folder, instead
  of a garbled `cmd.exe` message.

## [0.10.1] - 2026-12-23

### Added
- **Plugin API 1.9.0** (additive): `ctx.outline_provider(fn, *, syntaxes, prefer=False,
  timeout=5.0)` (`OutlineSource`, `OutlineItem`, `api.OUTLINE_KINDS`) gives the Outline pane,
  Goto Anything `@` and the caret marker an outline of a plugin's own, computed in a worker
  thread; `ctx.project_files(root=None)` (`ProjectFiles`) hands over the project's file index
  without walking the disk; `ctx.definition_provider(..., fallback=True)` is asked only when
  the server and the ordinary providers found nothing.
- The **Outline pane** shows a member's signature / type / value after its name (for language
  servers' symbols too, when their detail starts with `(`, `": "` or `" = "`) and a coloured
  visibility dot on the kind badge when the outline knows it.
- The editor's list of language packs offers **`php`** (PHP, Twig, `.env`), **`css`** (SCSS,
  Less) and **`javascript`** (Node.js debugging) next to `cpp`: opening a `.php`, `.twig`,
  `.env`, `.scss` or `.less` file offers its pack; JavaScript files already have a language,
  so *Plugins: Find a Language Pack for This File* offers that one.
- The debugger's hover and *Add to Watch* take a leading `$` as part of the name (`$total`,
  `$this->items`), as PHP needs; Python and C++ expressions are unchanged.

### Changed
- When a language server answers the outline with no symbols at all, the editor's own outline
  (Python, Markdown) is used, as it already was when the server failed.

### Fixed
- A language server that registers `workspace/didChangeConfiguration` dynamically
  (`client/registerCapability`) now gets the current settings once, right after the editor
  answered the registration (as VS Code does); before, such a server got no settings until one
  changed. Nothing is sent when the settings are empty or for other registrations.

## [0.10.0] - 2026-12-21

### Added
- **`View.apply_edits(edits, *, selections=None)`** (Plugin API 1.8.0, additive): several
  `(start, end, text)` edits (character offsets, any order) in one undo step; overlapping edits
  raise `ValueError`; the selections follow the edits by the editor's own rules or are set from
  `selections`. The built-in Line Tools use it.
- **Theme keys `info_background` / `info_foreground`** for informational bars (the language pack
  offer uses them; themes without them fall back to a blue default; the colour-scheme importer
  writes them).
- **Language packs are offered.** Opening a file no installed language handles, when a pack
  of the editor's built-in list does (`data/pack_catalogue.json`, `cpp` for now), shows a
  bar above the file: Install (confirms, then installs like *Plugins: Install from URL*) /
  Not now / Never for .ext. New commands *Plugins: Find a Language Pack for This File*
  (`plugins.find_language_pack`) and *Plugins: Reset Ignored Pack Offers*
  (`plugins.reset_pack_offers`), the setting `plugins.offer_packs` (default true), the
  "Never" list in the app state, and the not installed catalogue packs at the end of
  *Manage Installed Plugins*. `plugin.json` gets `requires_packs` (the plugin stays invalid
  until those plugins are installed and enabled) and `recommends_packs`; the missing ones
  are offered after an install, never installed silently. See `docs/dev/language-packs.md`.
- **Language packs (Plugin API 1.8.0, `api.VERSION` `"1.7.0"` -> `"1.8.0"`, additive).** A
  plugin can add languages through `plugin.json` alone, without its code being imported:
  `contributes.languages` (id, name, extensions, file names, patterns, `shebangs`,
  `first_line_prefixes`, comments, brackets, word characters, `extends`, `lsp_ids`),
  `.lexers` (a Scintilla lexer, keywords, styles from the theme's scopes),
  `.lsp_servers`, `.debuggers` (stdio or TCP adapters, launch templates, default
  arguments) and `.formatters`. Install, enable, disable and uninstall take effect without
  a restart; open tabs are detected again. A pack's id may replace the editor's own (not
  `plain` / `python`); conflicts between packs are decided by the new setting
  `plugins.pack_order`, then by plugin name, and shown in *Manage Installed Plugins*. A
  pack's servers and formatters run only in trusted folders by default, their `settings`
  and `initialization_options` are machine keys. Uninstall / update of a pack waits up to
  5 s for its programs to end. See `docs/dev/language-packs.md`.
- **Python hooks of language packs (Plugin API 1.8.0).** A pack with code can name
  `"module:function"` hooks: `lsp_servers[].hooks.start` (change a server's command,
  settings, initialization options and environment before every start, with
  `api.ServerStart` / `api.ServerLaunch`), `debuggers[].hooks.start` (the adapter's command,
  environment and launch / attach arguments, `api.AdapterStart` / `api.AdapterLaunch`) and
  `debuggers[].hooks.templates` (the launch templates for the project, with concrete values,
  `api.TemplatesQuery` / `api.Templates`). Hooks run off the GUI thread within time limits;
  `api.HookError` refuses with a message. `AdapterStart.file` / `TemplatesQuery.file`: the
  active tab's file. The pack is activated on demand (and when a file of
  its hooked language opens); a change to the pack's settings restarts its hooked servers.
- **`ctx.lsp`** (Plugin API 1.8.0, `api.Lsp`, `api.LspResponse`, `api.LspError`,
  `api.LspServerInfo`, and the type aliases `api.OsName`, `api.ProgramFinder`,
  `api.PositionEncoding`): any
  plugin can send a request to a running language server of a view's file (a server's own
  extensions such as `textDocument/switchSourceHeader`); lifecycle requests, `$/` methods and
  the editor's document notifications are refused, and so is a method the server's
  `disabled_features` switch off (by feature name or method). `ctx.lsp.uri(view)` gives the
  file's URI as the server sees it and `request(…, text_document=False)` sends the
  parameters exactly as given, for requests of another shape (clangd's `{"uri": …}`).
- **Language pack debuggers** (Plugin API 1.8.0): `project_markers` offer a debugger's
  templates when the project has one of those files, whatever tab is active;
  `starter_file` gives a new `launch.json` the pack's own commented configurations
  (`${value:NAME}` filled by the templates hook); `project_dirs` of a debugger's command
  are searched in trusted folders. A configuration's `build` step runs in its `cwd` with its
  `env`; a `docker` block is refused (the program runs locally).
- **Aliases in `plugin.json`** (Plugin API 1.8.0): `contributes.settings.<key>.aliases`
  reads retired editor settings as the plugin's setting in every layer (never in a wider
  scope; Settings Problems notes the new key); `contributes.commands[].aliases` lets key
  bindings and menu entries of a removed editor command run the plugin's command.
- **`contributes.menu` `after` / `before`** (Plugin API 1.8.0): a plugin's menu entry goes
  right next to the entry of a given command, also inside a submenu.
- **`languages[].diff_ignores_indentation`** (Plugin API 1.8.0): a pack's language whose
  semantic diff ignores re-indentation, like the editor's C-family languages.
- **External formatters.** New command *Format: Format File* (`format.format_file`, argument
  `formatter`) and settings `format.on_save` (default `true`, also per syntax) and
  `format.formatters` (default `{}`; your own formatters, merged field by field with the
  packs'). Every formatter runs only for files of a trusted folder unless your settings
  say `"trusted_only": false`; `command`, `env`, `trusted_only`, `enabled`, `on_save`,
  `languages`, `mode` and `cwd` of `format.formatters.*` are machine settings. A formatter
  with `on_save` runs with the plugins' save participants (`plugins.save_order` /
  `order`).
- **`plugin.json`: `entry` is optional** (Plugin API 1.8.0): a plugin without it is data
  only and cannot contribute commands, activation events or backends. Language keys need
  `"min_editor_version": "0.10.0"` or newer.
- **Review threads with Claude Code.** Comment on any lines of an agent diff (Agent changes list)
  like in a merge request: the comment goes to Claude Code as a prompt naming the thread, the
  agent replies in the same thread through the new MCP tool `reply_review_thread` (up to three
  replies per prompt; it cannot resolve), you reply (which reopens a resolved thread), resolve or reopen. Threads are kept per
  project in `.untitled/local/review-threads/` (one JSON file per thread, **format version 1**),
  found again by their lines' content, shown *outdated* with the new code when the lines
  changed, kept when their checkpoint is trimmed (resolved ones go with it). The Agent changes
  list counts open threads per file. New commands `review.comment_lines`,
  `review.show_threads` and `review.copy_thread_markdown` (the thread as Markdown on the
  clipboard). `answer_review_question` keeps working on the wire and answers the question's thread. **Behaviour change:** the questions of *Ask the agent about a hunk* are now review threads in the same store: answered questions persist per project until resolved (before: in memory, 12 hours), unanswered ones are dropped when nobody can answer them any more, and an answered question offers *Resolve question* on its hunk. On agent diffs a question shows as a thread, on other diffs as a note on the hunk. Commands `review.next_thread` / `review.previous_thread`.
- **Minimap in diff tabs.** A diff longer than the page has a narrow strip at its right edge with
  the whole diff scaled to the page: added lines green, removed red, the review assist's marks
  (uncovered lines, diagnostics) on top, a box for the visible part. Click to jump, drag or use
  the wheel to scroll. Works in unified and side-by-side view and with folded hunks. New setting
  `diff.minimap` (default `true`, applies to open tabs at once).

### Changed
- **Agent changes: a file reverted into its open tab says so.** Its row reads "reverted in
  the open tab, not saved" and has a Save button; Revert File / Revert All on such a file now
  saves the tab instead of doing nothing.
- A language server's program is looked up off the editor's event loop (every server, not
  only hooked ones); requests sent while a server is being prepared wait for it.
- **Sessions remember whether you picked a tab's syntax** (new `"syntax_chosen": true` in a
  tab's session state, written only when true). A restored tab whose syntax was detected is
  detected again, so a language pack installed or removed meanwhile takes effect. Sessions
  from older versions have no such mark: every tab is detected once, so a syntax you picked
  with *View: Set Syntax* before 0.10.0 is replaced by the detected one (pick it again).
- Detection reads a file's first line (`#!` lines, language packs' first-line prefixes) when
  the file is opened, restored, saved for the first time or renamed, not only by name.
- A language server listing a language also serves the languages that `extends` it; the
  `languageId` sent to servers comes from the language's `lsp_ids` (the editor's own
  mapping of `.c` and the JavaScript family is unchanged). An `lsp.servers` entry without
  `command` and `languages` (e.g. only `"enabled": false` for a disabled pack's server) is
  ignored without a warning.
- **The recorded git, gh, glab and docker commands hide credentials**: URLs with
  `user:token@`, `Authorization:` headers, `--token` / `--password` values, `key=value`
  secrets and GitHub / GitLab tokens show as `***` in the command log and in recorded errors.
- Plugin manifests are read as plain JSON first (much faster for large manifests); JSONC
  still works.

### Removed

- **C / C++ support moved to the `cpp` language pack** (plugins repository, `cpp` folder);
  install it to keep what 0.9 had built in. Contract changes:
  - the command **LSP: Switch Header / Source** (`lsp.switch_header_source`, Alt+O, *Code*
    menu) is now the pack's **C++: Switch Header / Source** (`cpp.switch_header_source`);
    the old id is an alias of it, so key bindings and menu entries naming it keep working.
  - **clangd** is no longer a built-in server: `lsp.servers.clangd` and the `lsp.clangd`
    section are gone from the defaults; the pack declares the server `clangd` and the
    settings `cpp.clangd.{path, compile_commands_dir, query_driver, background_index,
    header_insertion, clang_tidy, fallback_flags, args}`, read through their old
    `lsp.clangd.*` names as aliases. `lsp.clangd.path` / `args` / `query_driver` stay machine
    scope in the editor. Until the pack is installed, Settings Problems lists the old
    `lsp.clangd.*` keys and `lsp.servers.clangd` as unknown. A changed `cpp.*` setting
    restarts clangd. A user `lsp.servers`
    entry of your own that runs clangd under another name no longer gets the `lsp.clangd`
    options, the per-project `compile_commands.json` discovery or the LLVM folder lookup.
  - **Native debugging** (`lldb-dap`, `gdb`) is no longer built in: without the pack a
    `launch.json` configuration of those types is an unknown type, and a C / C++ project no
    longer gets *C++: Launch program* / *Attach to process* or the C++ part of a new
    `launch.json`; the pack brings all three back (its configurations are raw: every key
    goes to the adapter, the editor keeps `build`). The settings `debug.lldb_dap_path`,
    `debug.lldb_python_dir` and `debug.gdb_path` are gone from the defaults; the pack's
    `cpp.debug.*` read them as aliases, and they stay machine scope. C / C++ files get the
    breakpoint margin from the pack's debugger (`DEBUG_SYNTAXES` is Python only).
  - `core/cpp.py` (compile_commands discovery, header / source pairs, project detection) and
    `core/toolchain.py` (LLVM folders, program lookup, the Python DLL of lldb) moved into the
    pack.
  - With them went the LLVM-folder lookup of `clang-format` for external formatters (new in
    0.10): the pack contributes a `clang-format` formatter for `cpp`, which is found on
    `PATH` or through `format.formatters.clang-format.command` (formatters take no search
    folders).
  - The **`cpp` syntax** (C++, extensions `c cc cpp cxx h hh hpp hxx ino`, `.c` announced
    as `c` to servers) and its lexer are the pack's: without it these files open as plain
    text (the pack offer above the file names the pack). The syntax id stays `cpp`, so `"syntax": {"cpp": …}`
    settings, `files.associations` to `cpp` and the importers' C / C++ mappings work with
    the pack. The Windows installer still offers the editor for those extensions.
  - **Upgrading**: opening a C / C++ file without the pack shows the pack offer above it;
    when you had C / C++ configured in 0.9 (any of the settings above, settings of the syntax
    `cpp`, or a project `launch.json` with `lldb-dap` / `gdb` configurations) it says *C / C++
    support is a plugin now*. Nothing is installed without your click.

### Fixed
- **Batch file programs get their arguments unchanged.** A program found as a `.cmd` /
  `.bat` file (npm and Composer shims) runs through `cmd.exe`: an argument with `&`, `|`,
  `%`, quotes or spaces (a file name such as `a&echo.>x&.php`) could start a second
  command. Such arguments are now quoted for `cmd.exe` for every process the editor
  starts (language servers, debug adapters, formatters, plugin backends); plain arguments
  are passed as before.

## [0.9.1] - 2026-12-17

### Added
- **Review assist: coverage of the changed lines.** A diff marks the changed lines that no
  test ran (a strip in the gutter) and gives each hunk a badge (`3 of 12 changed lines not
  covered`), from a standard coverage.py report: `coverage json` or Cobertura `coverage.xml`
  (the project folder, `.untitled/local/coverage/`, or the new setting `review.coverage_file`,
  machine scope). Data older than the file (saved after the tests started) is shown dashed and
  says so; a Python file (not a test) missing from a report that covers its neighbours gets
  `not in the coverage data`. Nothing is shown for a diff that is not the file on disk; the
  project's own reports are never read through a link.
- **Run the tests with coverage.** *Review: Run Tests with Coverage* (`review.run_coverage`) runs
  `python -m coverage run -m pytest` and `coverage json` in the project's own Python (never the
  editor's or the bundled one; inside WSL for a WSL project; nothing is ever installed - a missing
  coverage or pytest is explained), streams the output to the Debug Console and keeps the report
  in `.untitled/local/coverage/` for the diff tabs. Only in a trusted folder, one run per project,
  not during a debug session. *Review: Cancel Coverage Run* (`review.cancel_coverage`, or click
  the status field) kills the process tree. New machine-scope setting `review.coverage_command`
  (extra pytest arguments, a list of strings, default `[]`). In a Docker project the tests run
  in the container (the service and mode of *Docker: Run Tests in Container*; the project's
  `test_command` as `python -m coverage run ...`; the project must be bind-mounted), and a cancel
  ends them inside the container. New machine-scope setting `review.coverage_test_command`
  (default `"pytest"`) for the tests run on this machine and in WSL: `python manage.py test`,
  `python -m unittest` and the other forms of the Docker test command work too (the project's own
  Python always runs them; only coverage must be installed when it is not pytest); anything else
  is refused with the list of what works.
- **Review assist: diagnostics on the changed lines.** A diff tab marks the errors, warnings and
  information the editor already has (language servers, settings problems, plugins) on the added
  lines they cover, with the message, source and code in the tooltip, and a label per hunk
  (`2 errors, 1 warning`). In an agent diff "checkpoint <-> current text" only the *new* ones are
  counted (`2 new errors`; ones the file already had at the checkpoint stay marked). Only when the
  diff shows the file as it is now; a file nobody checked gets a quiet label on its first hunk;
  never starts a language server. New setting `review.diagnostics` (default `true`).
- **Review assist: complexity change.** A diff hunk gets a badge (`parse: 6 → 14`) when it
  makes a Python function clearly more complex (cyclomatic complexity, counted from the
  syntax tree of both sides; a heuristic, a renamed function counts as new). New settings
  `review.complexity_min_increase` (default `3`; `0` switches the badge off) and
  `review.complexity_warn` (default `10`: also label a new function that complex; `0` = never).
- **Windows: Untitled 3000 is offered for text and code files.** A new Setup task, *Offer
  Untitled 3000 for text and code files (Open with, Default apps)*, ticked by default (also
  when updating), adds the editor to Explorer's *Open with* list and to *Settings -> Apps ->
  Default apps* for about 55 types (`.py`, `.md`, `.json`, `.txt`, `.toml`, `.cpp` ...). It
  never makes the editor the default program of anything, and leaves out what Windows runs on
  a double click (`.bat`, `.cmd`, `.ps1`, `.psm1`, `.psd1`, `.pyw`). Per user, no
  administrator rights; unticking the task on an update, or uninstalling, removes exactly
  what it wrote. New command `app.set_default_editor` (*Application: Set as Default
  Editor...*) opens the Windows page for choosing default apps - on Windows 11 22H2 or later
  the page of this editor - and says why when the copy is not registered (portable zip, run
  from source) or the system is not Windows.

### Changed
- **The macOS package is signed and notarised.** The `.dmg` of a release is signed with an
  Apple Developer ID certificate (hardened runtime, secure timestamp), notarised by Apple and
  stapled, so a downloaded copy opens like any other app: the `xattr -dr
  com.apple.quarantine` step is no longer needed (it stays documented for 0.9.0 and older
  packages).

### Fixed
- **`git add -A` while the editor makes `.untitled/local`** could fail with "unable to stat":
  the folder's `.gitignore` was written through a temporary file. It is now created in place,
  and one that is a link is left alone instead of being written through.

## [0.9.0] - 2026-12-11

### Added
- **Review assist: the groundwork.** Diff tabs can now show labels, a collapsed state,
  notes and a reviewed state on each hunk, worked out in the background while the tab is
  open (docs/user/review-assist.md); the parts that fill them in follow in this release.
  New setting `review.enabled` (default `true`) switches all of it off. Text from an agent
  is always shown as plain text.
- **Review assist: the reviewed state of hunks.** Mark a hunk reviewed with the button on its
  header in a diff tab; the mark follows the hunk's content (a changed hunk is unreviewed
  again) and is shared by every diff of the same change. New commands `review.mark_hunk`,
  `review.unmark_hunk`, `review.mark_file`, `review.clear_file`, `review.next_unreviewed`,
  `review.prev_unreviewed`, context keys `review_hunk` and `review_unreviewed`, an "N/M
  reviewed" status bar field (diff tab keys Ctrl+K Ctrl+M / Ctrl+K Ctrl+Shift+M mark /
  unmark the hunk, Ctrl+K Ctrl+J / Ctrl+K Ctrl+Shift+J go to the next / previous unreviewed
  one) and a non-blocking "N unreviewed hunks" note after a commit (setting
  `review.warn_on_commit`, default `true`).
  Editor tabs also mark the hunks of their file (against `HEAD`) that are not reviewed: a dot
  in the gutter and a bar on the minimap, new theme key `review_unreviewed`, new setting
  `review.editor_marks` (default `true`). The marks are kept per repository / project in a
  new file in the editor's data folder, `review/<project id>.json` (format version 1, see
  docs/dev/review-assist.md); marks older than 90 days are dropped.
- **Review assist: semantic diff.** Hunks that change no code are labelled *cosmetic* and
  folded ("cosmetic: N lines", one click to show): for Python the two sides must be exactly
  the same program (formatting, ordinary comments, the order of names inside one
  `from x import (...)`); a changed tool directive comment (`# type:`, `# noqa`,
  `# pragma`, ...) is never cosmetic. Other files, unparseable Python and Python files
  over 120 000 characters are cosmetic only when lines differ in trailing whitespace, line
  endings or — in JSON, JavaScript, CSS, C / C++ and SQL without a multi-line string —
  indentation; whitespace inside a line is never cosmetic (it can sit in a string or a
  regex), nor is trailing whitespace after a line-continuation backslash or a Markdown
  hard break. Reordered import
  statements get *imports reordered* (not folded). Hunks get *looks like rename X → Y*
  (local names, or names defined in the file and replaced everywhere; never attributes,
  keywords, imported names or builtins) and *moved from / to* labels; a definition moved
  into another scope, past a use of its name, or to another file reads *moved (scope or
  order changed)*. In the Agent changes review, moves between the changed Python files of
  one change are found too. New settings `review.collapse_cosmetic` (default `true`),
  `review.comments_are_cosmetic` (default `true`) and `review.docstrings_are_cosmetic`
  (default `false`).
- **The agent's review guide.** A Claude Code terminal started by the editor can hand over a
  guide to its work (summary, files to read first, notes on lines, things to check) through a
  local MCP server the editor passes to it. The notes show on the hunks of diff tabs as the
  agent's own (local only), the reading order is a tour in the Agent changes pane
  (`review.next_tour_step`, `review.prev_tour_step`), and `review.copy_agent_instructions`
  copies a snippet for your `CLAUDE.md`. New setting `review.agent_guide` (default `true`).
- **Ask the agent about a hunk.** Every hunk of a diff tab has an *Ask the agent* button (and
  the command `review.ask_agent` asks about the hunk at the cursor): the prompt box opens
  prefilled with the file, the lines and a question id; you type the question and it goes to
  your Claude Code terminal like any prompt of the Claude actions. The agent answers in the
  terminal and, through a new tool `answer_review_question` on the same local MCP server
  (allowed without asking in terminals the editor starts), as a note next to the hunk, marked
  as the agent's and local only; until then the hunk shows "Asked". The snippet of
  `review.copy_agent_instructions` mentions the tool. Plugin-visible contract: the tool's
  schema v1 (`docs/dev/review-assist.md`). Needs `review.agent_guide`.
- **Review assist: risk triage.** Every hunk of a diff tab shows a badge with its risk class
  (api change, dependency, sensitive, logic, test) and the reasons in its tooltip, worked out
  from the code (Python is parsed; other languages by path and words on the changed lines).
  The Agent changes list can group the changed hunks by risk (new commands
  `review.group_by_risk` / `review.group_by_file`, a *By file* / *By risk* switch, setting
  `review.default_grouping`, default `"file"`); a click opens the diff at the hunk (of the
  shown turn's range when a turn is chosen).
  `.untitled/project.json` takes `"review": {"critical_paths", "sensitive_calls",
  "test_paths"}` (they only raise a hunk's risk). A heuristic: nothing is hidden because of
  a class. Built in for non-Python files: a change in a CI workflow, Dockerfile, compose
  file, shell / PowerShell / batch script, `.env` file, `setup.py` / `setup.cfg` /
  `package.json` / `.npmrc` is at least "sensitive" (new setting
  `review.default_critical_paths`, a list you can edit or set to `[]`; a machine setting, so
  a folder you have not trusted cannot empty it), and text signals name `curl … | sh`,
  `Invoke-Expression`, `powershell -enc`, `rm -rf` of an absolute path, unquoted secrets in
  `.env` files, npm lifecycle scripts, `index-url`, a remote `<script src>` / `eval(` in HTML;
  `install_requires` counts as a dependency; `.html` files and `CMakeLists.txt` are no longer
  skipped as prose. Plugin API unchanged.
- **Agent changes: review per turn.** The Agent changes list can show what the agent changed
  for **one prompt** — from the checkpoint before it to the moment it stopped — instead of
  everything since a checkpoint: *This turn* (the last complete one) and a list of turns
  (time, terminal, start of the prompt) in the box next to **Since**; the diff tabs of a turn
  compare the file at the turn's start with its end. A turn is read-only (Accept and Revert
  stay with "since a checkpoint"). The pane says "This turn changed N lines in M files" and
  quietly warns when a turn is over `review.turn_warn_lines` (new setting, default `1000`) or
  `review.turn_warn_files` (new, default `20`); `0` = off; a hint in the status bar when a
  turn ends over a limit. New command `review.show_last_turn`.
- **TypeScript / JavaScript language server.** `.js`, `.jsx`, `.ts`, `.tsx` (and `.mjs`,
  `.cjs`, `.mts`, `.cts`) files now start TypeScript 7's own server (`tsc --lsp --stdio`,
  built-in server `typescript` in `lsp.servers`), found in the project's `node_modules/.bin`
  (trusted folders) or on `PATH`. Not installed, or older than 7: the status bar says so and
  shows the npm command. Files are announced with their own language id (`typescript`,
  `typescriptreact`, `javascriptreact`, `javascript`). The language servers guide shows how to
  set up typescript-language-server for TypeScript 6 or tsserver plugins. If you already
  have your own `lsp.servers` entry for typescript-language-server, set
  `"typescript": {"enabled": false}` in `lsp.servers` so `.ts` files do not get two servers.
- **Language servers that pull diagnostics now show their problems.** The LSP client
  supports the 3.17 pull model (`textDocument/diagnostic`, `workspace/diagnostic/refresh`):
  for a server that offers it, diagnostics are requested after a file opens, after typing
  (debounced like the change notifications) and after a save, and appear in the Problems
  pane and the margin like pushed ones. The editor now announces pull support to every
  server, so a server that supports both models may switch to pull: **ruff server** does
  (checked: its problems arrive after opening, editing and saving); basedpyright
  still pushes. A server that only pushes is unchanged.

### Changed
- **The Windows packages are code-signed.** `untitled3000.exe`, the setup and its
  uninstaller carry an Authenticode signature (Certum open source code-signing
  certificate, timestamped), so Windows shows the publisher instead of "Unknown
  publisher". SmartScreen may still ask until the new certificate has built a
  reputation. Linux and macOS packages are unchanged.

### Fixed
- **Agent changes: fast lists and diffs in WSL projects.** Git is started a few times for a
  whole list instead of several times per file; the list shows its files at once and the +/-
  counts come in after it (Revert is offered once they are there); a new listing no longer
  throws away the one before it, so the list stays up to date while the agent works; a diff
  looks at its own file only. Checkpoints and *Revert All* are faster too.
- **Code review: a pull / merge request's diff opens faster**, most of all in WSL projects:
  what it needs from git and from `gh` / `glab` is asked for side by side instead of one
  command after the other, and some of it no longer at all.
- **Find: the first search after the editor started.** On a slow start the first search as
  you type could find nothing and ask for Enter: the time to load the search engine counted
  as a slow pattern.
- **Replace on macOS:** a line break in the replacement field went into the text as a lone
  carriage return.
- The status bar no longer raises an error when the mouse moves over it.
- **Agent changes: turns no longer merge.** A prompt typed while Claude Code was still
  working and sent right after the turn ended could get the same time as that turn's end and
  be paired with it wrongly (two turns shown as one). Checkpoints of a project are now taken
  one after another, in the order they were requested.
- **Agent changes: turns in WSL and network projects.** In a project whose files send no
  change events (a WSL folder, a network share) a message typed while Claude Code was
  working no longer merges two turns: the end of the turn — with the search for the files
  it changed — is now taken before the next prompt's checkpoint, which waits for it, so each
  turn lists only its own files.
- **Backwards main selection survives.** After a command that sets several selections
  (change case, undo selection, ...) a main selection made right to left no longer turns into
  an empty caret on Windows.
- **Multi-range edits.** Toggle comment no longer unifies the line endings of a file that
  has mixed ones; toggle block comment and change case no longer garble the text when
  several carets are on the same line / in the same word.
- **Line numbers no longer drift on form feeds and Unicode line separators.** The
  Markdown outline, review-comment placement (the commented line and the line count a
  suggestion is applied against) and the `# board:` comment of a MicroPython file split
  text with `str.splitlines()`, which also breaks on form feed, vertical tab, `\x1c`-`\x1e`,
  NEL, U+2028 and U+2029; the editor counts only LF, CRLF and CR. A file holding such a
  character now gets the same line numbers everywhere (`core/lines.py`).
- **Status bar fields keep their widths when the message field is not the first one.**
  The layout read the first field's width as the message field's: with the fields
  reordered in the source (the branch in front, for example) every other field was
  squeezed to its minimum however wide the window was. The message field is now found
  by its variable width, wherever it stands. The built-in layout is unchanged.

## [0.8.1] - 2026-12-08

### Added
- **Agent changes: review what Claude Code changed.** A Claude Code terminal now has two
  tabs at the bottom of the Terminal pane, **Console** | **Agent changes**. The list holds
  every file changed since a **checkpoint** — by default since the first prompt of the
  current Claude Code session — with its kind (*added* / *modified* / *deleted*) and +/-
  lines; the tab's label counts the files (*Agent changes (3)*), and a dot on *Console*
  says that Claude Code wants you while you look at the list. Enter or a double click
  opens a diff tab (checkpoint ↔ current text) with *Accept hunk / lines* and *Revert
  hunk / lines*; *Accept file / all* and *Revert file / all* work from the list. See
  docs/user/agent-changes.md.
  - **Checkpoints** are taken before every prompt — one the editor sends and one typed
    straight into Claude Code —, when a turn ends, and on *Agent: New Checkpoint*. The
    newest 100 per project are kept; **Since** picks another start of the list.
  - **How the editor knows what changed.** The Claude Code it starts gets HTTP hooks on
    its command line (`--settings`, after the terminal profile's own arguments; nothing is
    written to Claude Code's settings files; a profile passing its own `--settings` gets
    none): a prompt was submitted, a turn ended, and every write of its file tools (`Edit`,
    `Write`, `MultiEdit`, `NotebookEdit`, also in a subagent). The editor reads the file
    before the write (Claude Code waits, at most 3 s), so these files are listed at once,
    with their exact old content, whatever `.gitignore` says. Other changes (a shell
    command, a Claude Code without hooks) are found by the file watcher, in a WSL / network
    project by a search for modified files, and through `git status` of the project's
    repository and of the repositories inside the project folder (at most 3 folders deep,
    32 repositories); those ways cannot tell the agent's changes from yours.
  - **A revert keeps what it replaces.** A file open in a tab changes in its tab (one undo
    step, not saved — also a tab with unsaved edits); a file that is not open is written on
    disk, the replaced text kept in the local history; files the agent created go to the
    recycle bin after one question; when no copy can be kept you are asked first. A file
    whose old content is not available is listed without a revert.
  - New commands `agent.new_checkpoint`, `agent.show_changes`, `agent.open_diff`,
    `agent.accept_file`, `agent.revert_file`, `agent.accept_all`, `agent.revert_all`,
    `agent.accept_hunk`, `agent.revert_hunk`; new settings `agent_changes.enabled`,
    `agent_changes.cli_hooks` (both `true`) and `agent_changes.keep_checkpoints` (`100`);
    new context keys `agent_changes_pane`, `agent_diff`, `agent_has_changes`; new diff-view
    capabilities and page ops `keep` / `undo`; a new environment variable `U3K_HOOK_TOKEN`
    for the `claude` the editor starts. In a project without a Claude Code terminal
    *Agent: Show Changes* shows the list in a pane of its own. The editor's log has a line
    for every checkpoint, hook event and listing (`agent changes: …`).
- **Find in the diff view.** Ctrl+F (*Find: Find…*) in a diff tab opens a find bar inside the
  page (match counter, previous / next, case toggle); F3 / Shift+F3 (*Find: Find Next /
  Previous*) step through the matches. It searches the text of both sides, including the
  lines not on screen, highlights all matches in the unified and the split layout, and keeps
  the query when a live diff refreshes. Plain text only; *Find: Replace…* stays editor-only.
- **Restore one hunk or some lines from local history.** A history diff tab now has
  *Restore hunk* on every hunk bar and *Restore lines* for selected lines (also in the
  right-click menu): the old text goes back into the file's tab, one undo step, nothing
  saved; a file that is not open is opened first. New command `history.restore_hunk`
  (*Local History: Restore Hunk*, enabled by `history_diff`; the selection, else the hunk at
  the cursor; in the text fallback the hunk at the caret). New diff-view capability
  `restore` and page op `restore` (a generic "row operation": sources can hand the diff
  view a change to the editor buffer). The history diff's text form now has git-style
  hunk headers.
- **Plugin API 1.7.0 (additive; nothing existing changes).** New event `text_edited`: one
  event per edit of a tab's text (insert or delete, with the character offset, the number
  of characters and line breaks, and whether it came from undo / redo), so deletes and
  Enter are visible to plugins without scanning the text. It is not debounced, is hooked
  only while a plugin listens, costs no text scan per key while typing (also with several
  carets; the first edit after listening starts or after a file load, and a jump to a new
  far place, count the characters up to that place once), is skipped for file loads / reloads and
  hot-exit restores, and fires in large files like `text_changed`. New
  `View.point_of(pos) -> ViewPoint | None`: where a text position is on screen (x, y in the
  editor's client pixels, and the line height), `None` when it is not visible. New abstract
  method on `api.View`; new names `TextEdit`, `ViewPoint`, `EditKind`, `EditOrigin`,
  `Event.edit`.
- **Setting `editor.plugin_effects`** (default `true`): one switch for everything plugins
  draw, shake or play on top of the editor (used by the editor-side effects of the next
  plugin API; nothing reads it yet). The system's "reduce motion" preference (Windows)
  keeps drawn effects and shaking off regardless.

### Changed
- **Code Review pane shows what it loads.** While a pull / merge request loads (details,
  discussion, changed files) the first column of its row shows a spinner in place of the
  symbol, following the row that is actually loading; while the list loads (first load,
  Refresh, another filter, another repository) the table shows a *Loading…* row instead of
  looking empty. The spinner's timer runs only while something loads.

### Fixed
- **Git in a WSL project after WSL stopped answering.** When WSL failed once (for example
  after the computer slept) the editor used Git for Windows for that project until it was
  restarted, and Git for Windows listed every executable file as modified (it cannot see
  the executable bit over `\\wsl.localhost`). The distribution's git is now tried again
  after a minute, and Git for Windows no longer compares file modes in a WSL project.
- **Local history of projects on WSL / network paths.** Listing a file's local history
  took several seconds (every time) for a project opened through a WSL or network path
  (`\\wsl.localhost\...`, `\\server\share\...`), and such projects got an empty `index.db`
  in `.untitled/local/history/`. Their versions now live in the user data folder
  (`<data>/history/<project-id>/`, where 0.8.0 already put them after a delay; nothing
  moves, existing versions are listed as before) and the project folder is not touched; an
  empty `index.db` left by 0.8.0 is ignored (you can delete it). A project store that
  fails to read in a run (e.g. on a mapped network drive) is not tried again in that run.
- **Dragging in the minimap scrolls smoothly.** The editor's position now follows the mouse
  proportionally along the minimap (as in Sublime Text) instead of jumping to the line under
  the pointer, which moved dozens of lines per pixel in long files. Pressing inside the
  highlighted viewport grabs it where you pressed; pressing outside centres it on the pointer.
- **Prompts sent to Claude Code no longer wait for typing that never happened.** Claude Code
  turns the terminal's focus reports on, so clicking the terminal sent an escape sequence
  through the same channel as keys, and the editor took it for you typing. Focus, cursor,
  device, mode and mouse reports no longer count as input.
- **The diff view no longer logs an error when it is resized early.** Its horizontal scroll
  bars were laid out before the widest line had been measured ("Cannot read properties of
  undefined").


## [0.8.0] - 2026-12-04

### Added
- **Code Review errors stay in the Problems pane.** A failed approve / submit / comment /
  reply / resolve / merge / checkout / create appears as a *Code Review* entry (message,
  hint, `!330 title`); Enter shows the change request in the Code Review pane. Cleared when
  the same operation succeeds or on *Code Review: Refresh*; capped at 50; a failing
  background reload is one replaced "cannot load" warning per repository. The status-bar
  message is short and points to Problems.
- **Load more lines into the gaps of a pull / merge request diff.** When the commits are not
  in your repository the diff shows only the changed parts, with rows like "1244 lines not
  loaded". Every such row now has arrows: load 10 lines downwards from the hunk above, 10
  upwards from the hunk below, or all of the gap (a gap of 10 lines or fewer loads at once and
  the row disappears; the count updates after each step; after the last hunk a row offers the
  rest of the file). The file comes from the host at the head commit (GitHub contents API,
  GitLab files API; once per file, kept while the tab is open; refused with a message for
  binary files, files over `diff.max_lines` lines or 2 MB, a file that is not the one the
  diff was made from). Loaded lines are ordinary context lines; GitHub takes comments only
  inside the diff, so they get no "+" (tooltip says why); GitLab takes them. New commands
  `diff.expand_gap` (*Diff: Load 10 More Lines into Gap*) and `diff.expand_gap_all`
  (*Diff: Load All Lines into Gap*). Needs the web view (the text diff has no gaps).
- **Sticky scroll.** The header lines of the scopes around the first visible line (class,
  def, if, for, ...) stay pinned at the top of the editor, outermost first, drawn with the
  editor's font and syntax colours; a click on one jumps to it, the wheel scrolls the
  editor, and a caret moved to the top of the view is never hidden behind them. It uses the
  fold levels, so it works for every syntax with folding. New settings `editor.sticky_scroll`
  (default `true`) and `editor.sticky_scroll_max_lines` (default 5, 1-10), overridable per
  syntax; new command `view.toggle_sticky_scroll` (*View: Toggle Sticky Scroll*, View menu).
  Off in large files and in the diff view of Claude's proposals.
- **Plugin API 1.6.0: the settings schema and the `settings.write_any` permission**
  (`api.VERSION` `"1.5.0"` -> `"1.6.0"`, additive). `Settings.schema()` lists every setting
  as a `SettingInfo` (`key`, `default`, `type`, `description`, `section`, `scope`,
  `source`, `docs`): the editor's in the order of the default settings file, then the
  plugins' - what a graphical settings form needs; no permission. `lsp.servers` and
  `terminal.profiles` are one entry each, with descriptions of their parts in `docs`.
  New manifest field `"permissions"` (`["settings.write_any"]`; an unknown name refuses the
  manifest): once the user accepted it, `Settings.set`, `unset` and `inspect` work for
  every setting of the schema, checked against the default's JSON type and, for a project,
  the folder's trust. `Settings.schema` is a new abstract method of `api.Settings`.
- **Plugins ask before they get a permission.** Installing a plugin that asks for a
  permission, or an update that adds one, first shows what it allows and installs only
  after you agree (also with `plugins.auto_update`); `plugins.json` records the answer
  (`"permissions"`) and *Plugins: Manage Installed Plugins* shows *may change any setting*.
- **Local history.** The editor keeps versions of your files: on every
  save (also the content it replaced, when that is not the newest version yet), before a reload after
  an outside change (the tab's text, then the new disk content) and before a Git
  discard. New commands `history.show_file` (*Local History: Show File History*, also in the
  tab menu and the file tree's menu), `history.restore_version` (context key `history_diff`:
  true while a history diff tab is active) and `history.restore_deleted` (*Restore Deleted
  File…*). A version opens in the diff tab as "history version ↔ current text"; restoring
  replaces the buffer text in one undo step. The versions of a project's files are kept in
  the project, in `.untitled/local/history/` (never committed, like the rest of that folder;
  they move with the folder); files outside a project, projects on a network share, a
  drive root or your home folder, folders that cannot be written and the window without a
  project use the editor's data folder. Both places are read together, so nothing disappears
  when a project falls back. History found in a project folder is treated as untrusted data:
  it is only ever shown in a diff or restored by your command, paths in it that lead
  outside the project are ignored, and an index that is not exactly the editor's own (or
  answers too slowly) is not used; a damaged index in a project folder is left as it is and
  the editor asks once per project and session whether to replace it (the damaged file is
  kept next to it) or to keep using the data folder. Saving, reloading and Git discards
  never wait for the history. `history.max_total_mb` counts per place. Settings
  `history.enabled`, `history.max_days`,
  `history.max_total_mb`, `history.max_file_kb`, `history.exclude`.

### Changed
- Code Review: the pane's filter (*Open*, *Waiting for my review* ...) is remembered per
  project, in the project's session (a filter switched on by the review-requests counter in
  the status bar is shown but not remembered).

### Fixed
- **Security: a plugin named like an editor settings section could write that section
  without a permission.** A plugin named `git`, `lsp`, `terminal` ... counted `git.path`
  as "its own" setting (no `settings.write_any`, no type or trust check). Now a plugin
  whose name is a top-level section of the editor's default settings is refused at install
  / load (`plugin.json` error: choose another name), and one installed earlier is not
  loaded; built-in plugins are exempt (none is named like a section).
- The session of a project inside WSL restores its tabs. Project-local state (0.7.1) dropped
  every tab of the stored session of such a project as a UNC path; now the canonical
  `\\wsl.localhost\<distro>\...` spelling inside the project's own distribution is
  accepted (`\\wsl$`, `\\?\UNC`, `..`, other distributions and device names stay refused).
- Code Review (GitLab): an approval that had to be sent without the head's `sha` (the
  target branch moved) could land on commits pushed in the meantime. The merge request is now
  read again afterwards; when it has a newer head the approval is revoked and the editor asks
  you to reload and review (or says to revoke it by hand if GitLab refuses the revoke). With no
  known head the merge request's current head is used as the guard. The *request changes*
  warning says "your comments were published" only when something was.
- Code Review errors in the Problems pane belong to their repository: a window lists only its
  own repository's entries, and they go when the last window showing it closes or switches
  to another repository (they no longer show up, unlabelled, in other projects).
- Code Review: a slow reply for one repository can no longer be applied after the window moved
  to another one (Comment / Conversation Comment went to the other repository's same-numbered
  pull request).
- Sticky scroll: Fold All / Unfold All, Fold / Unfold and a click on the fold margin update
  the pinned headers at once (they could show scopes the top line was no longer in).

## [0.7.3] - 2026-12-03

### Changed
- Code Review (GitLab): **Request changes** in *Submit Review…* is available: it publishes
  your comments and sets your review state to "requested changes" (GitLab 16.9+; was
  disabled with "not available through its API"). A server that does not take it still
  publishes the comments, and the editor says why the verdict was not set.

## [0.7.2] - 2026-12-03

### Fixed
- Code Review: **Submit Review…** (approve, comment, request changes) always acted on the
  pull / merge request of the **current branch**, also when another one was selected in the
  pane - so approving a colleague's merge request from the list tried to approve your own
  (GitLab then refused it). It now acts on the pane's selection when the pane is shown, like
  Merge and Revoke Approval, and loads your pending review of that one first.

## [0.7.1] - 2026-12-03

The MicroPython board support below (pin data, pin checks, the Pinout pane) grew out of the
*ESP Pin Doctor* plugin proposed by @pstankiewicz in the plugins repository - thank you.

### Added
- **MicroPython: which board a file is for.** The status bar shows the board of the active
  Python file (when it imports `machine`, a board is connected or `micropython.board` is set):
  a `# board: esp32s3` comment in the file, else the new setting `micropython.board` (project
  file or user settings), else the connected board, else `esp32`; hover for the source, click
  to pick. New command `micropython.select_board` (*MicroPython: Select Board…*) and setting
  `micropython.board`.
- **MicroPython: pin checks.** Python files that import `machine` are checked against their
  board: squiggles, Problems pane and status counts for pins that do not exist, are wired to the
  flash, lack ADC / touch / DAC, are input only but driven as outputs, strapping / UART0 / USB
  pins, a pull on a pin without one and one pin used by two peripherals; hovering a pin shows
  its capabilities, the board's notes and its other uses. New setting `micropython.pin_checks`
  (default `true`; project override) turns it off.

- **MicroPython: Pinout pane.** New command `micropython.toggle_pinout` (*MicroPython: Toggle
  Pinout Pane*, in the MicroPython menu): the GPIO table of the board of the active file with
  capabilities (ADC, touch, DAC ...), pin notes (flash, strapping, UART0, USB, PSRAM ...) and
  the pins the file uses (click one to jump to it), filters (*used*, *free & safe*, ADC /
  touch / DAC / PWM-safe) and a board picker.

- **MicroPython: flash firmware.** New commands `micropython.flash_firmware` (*MicroPython:
  Flash Firmware…*) and `micropython.cancel_flash` (*MicroPython: Cancel Firmware Flashing*),
  new context key `micropython_flashing`. A dialog takes the board, the firmware file (checked
  against the board before anything is written) and the serial port (ESP32 family: `.bin`,
  esptool 5.7.0 from a private environment in the cache folder, created on first use; optional
  erase first) or the BOOTSEL drive (Raspberry Pi Pico: `.uf2` copied to the drive). Progress
  shows in the status bar, the REPL connection is closed while flashing and reopened after.

### Changed
- The MicroPython fake board server (for trying the editor without hardware) is now a
  development tool run from a source checkout: `uv run python tools/fake_mpy_board.py --port
  7777 --seed path/to/files` (was `python -m untitled3000.services.micropython.fake`); it is
  no longer part of the installed package.
- **A project's session now lives in the project folder** (file location change):
  `<project>/.untitled/local/session.json` instead of
  `<data>/sessions/<project>/session.json` — pane layout, tabs, carets, folds, tab groups,
  floating windows, the tree's open folders, breakpoints and watches move with the folder
  (a renamed or moved project keeps its tabs and finds its unsaved changes). The folder
  ignores itself for git (`.untitled/local/.gitignore` with `*`); your `.gitignore` is not
  touched, and the folder is hidden from the Files tree, Go to File, Find in Files, file
  watching and MicroPython sync. `project.json` / `launch.json` stay committable.
  - **Stays in the data folder:** unsaved changes and their undo history, the window without
    a project, your default pane layout, the trusted folders.
  - **Moved on first use:** the first save after the update writes the project copy and
    removes the old one. When both of your own copies exist the newer wins. Older versions
    opening the project later start with an empty layout and get unsaved changes back as
    recovered tabs.
  - **Fallback:** network shares, mapped network drives, drive roots, the home
    folder, folders that cannot be written and a `.untitled` / `.untitled/local` that is a
    link or junction keep the session in the data folder as before (logged once).
  - **Sessions you did not write:** the session is signed by your installation. One it did
    not sign (e.g. committed into a repository you cloned) never replaces your own copy in
    the data folder. Without one, it restores only views in a folder that is not trusted:
    tabs of files inside the project, carets, folds, tab groups, floating windows, open tree
    folders — not the pane layout (your default is used, so no terminal starts),
    breakpoints, watches, the last debug configuration, plugins' pane / tab state,
    preview-only tabs or tabs outside the project. In a trusted folder it also restores the
    layout, debug and plugin state, but still no tabs outside the project, on network shares
    or naming devices, and no other project's unsaved text. A damaged or oversized session
    file is ignored (never blocks opening the project) and replaced by the next save.
- **Plugins' per-project storage** (`ctx.project_storage`, `project_storage_for`) moves to
  `<project>/.untitled/local/plugin-storage/<plugin>.json` in **trusted** projects on a local
  disk (moved by its first write; same fallback as above). Untrusted folders keep the data
  folder copy, so a plugin is never fed a storage file a repository shipped; trusting a
  folder also means using a storage file found in it.

### Fixed
- Code Review (GitLab): **Approve** failed with "401 Unauthorized — Run `glab auth login`"
  although glab was logged in, for a merge request whose target branch had moved since the
  last push (GitLab then refuses the head commit's own id). The editor now checks that the
  merge request has no new commits and approves; with new commits it asks you to reload and
  review them first. An approval GitLab refuses for another reason (approved already, not
  allowed to approve) says so instead of asking you to log in.

## [0.7.0] - 2026-12-03

### Added
- **Floating editor windows.** Drag a tab out of the window (or right-click it: *Move to New
  Window*) to give it a window of its own, e.g. on a second monitor; drag tabs between
  windows like between groups, or *Move to Main Window*. A floating window has its own tabs,
  groups, status bar and title; menus, panes, keys and the palette act on the window you
  last worked in, and new tabs open there. A moved tab keeps its unsaved changes, undo
  history, carets and scroll position. Closing a floating window moves its tabs back to the
  main window without any question. New commands `tab.move_to_new_window` and
  `tab.move_to_main_window`. Floating windows and their tabs (with unsaved text, when hot
  exit is on) come back after a restart, and leave and return with their project.

- **Plugin API 1.5.0: floating windows** (`api.VERSION` `"1.4.0"` -> `"1.5.0"`, additive;
  plugins for 1.0-1.4 run unchanged). `TabGroup.window` (0 = main window, n = floating
  window n). `Window.groups()` now also lists the groups of the floating windows (after the
  main window's, by window id; `TabGroup.index` counts over all of them, so the main
  window's groups keep their indexes - a plugin that assumed "all groups are in one
  window" should check `window`), `Window.active_group()` follows the window you work in,
  and `Window.focus_group(index)` also reaches a group of a floating window (raising it).
  Directions (`"left"`, `"next"`, ...) move inside the active window.

### Changed
- The find panel opens in the window you work in (a floating window's below its tabs).
- Each window's title shows its own current tab.

## [0.6.1] - 2026-12-02

### Changed
- **An edit of several files opens the Edit Preview pane instead of a confirmation
  dialog.** A rename, a code action or a language server's own edit that changes two or
  more files now shows a pane (bottom dock, floatable; *View: Toggle Edit Preview Pane*)
  with each file's first changed line (word-level highlight), expandable in place to the
  whole diff, and a check box per file; unchecked files are left alone (with a warning that
  a partial rename may break the code). **Apply** / **Cancel** (**Enter** / **Esc**). Apply
  first proves that no file changed since the preview (open tabs: not typed in; files on
  disk: not rewritten) and otherwise changes nothing and offers **Refresh**. An edit of one
  file still applies at once. Cancel is reported as *not applied* in the status bar instead
  of an error dialog. Labels of change annotations that ask for confirmation (a server's
  `needsConfirmation`) are shown in the pane header. If you leave some files unchecked in an
  edit a **language server** started itself (`workspace/applyEdit`), the checked files are
  changed but the server is answered *not applied* ("partially applied: the user left out N
  files"), so it does not believe it got everything.

### Added
- **Undo for a multi-file edit.** After an edit of several files is applied from the Edit
  Preview the status bar offers *Changed N files — click to Undo*, and the new command
  *Edit: Undo Last Multi-File Edit* (`edit.undo_multi_file_edit`) reverts the whole edit
  (open tabs: their one undo step; files written on disk: the old bytes back, all or
  nothing) — but only if nothing it touched changed since; otherwise it lists the changed
  files and changes nothing. The last edit only; forgotten on a project switch.
- Commands `edit_preview.apply`, `edit_preview.cancel`, `edit_preview.select_all`,
  `edit_preview.select_none`, `view.toggle_edit_preview` and the context key
  `edit_preview_focus`.

## [0.6.0] - 2026-12-02

### Added
- **A file that does not exist yet opens as an empty tab** when it is given on the command
  line (`u3k new.py`, `untitled3000 --new-instance new.py`), by a second start handing its
  files over, or by "Open with" on macOS: the tab has that name and path, is clean, and the
  first Save creates the file (no Save As dialog). Nothing is written before. A missing
  folder still reports "File not found". Goto Anything, the file tree and drops are
  unchanged.
- **Plugin API 1.4.0: trust for plugins** (`api.VERSION` `"1.3.0"` -> `"1.4.0"`, additive;
  plugins for 1.0-1.3 run unchanged). A setting a plugin contributes can be marked
  `"scope": "machine"` in `plugin.json` (`contributes.settings.<key>.scope`, `"machine"` or
  `"project"`, the default; any other value is a manifest problem): like the editor's own
  `git.path` it is ignored in the `project.json` of a folder that is not trusted (also per
  syntax), listed in the Problems pane and applied once the folder is trusted. New
  `PluginContext.is_trusted(path=None) -> bool` (None = the active window's project; a
  folder inside a trusted folder is trusted; a file counts by its folder) and the event
  `trust_changed`. The plugin guide has a new section "Running programs from a plugin".
- **Diff view.** Diffs open in a tab of their own, **DIFF: a.py**, that shows the whole
  file the way GitHub / GitLab do: unified or side by side (*Diff: Toggle Layout*,
  `diff.toggle_layout`), the changed words inside changed lines, the file's syntax colours
  (the editor's own lexers and theme), *Ignore whitespace* (`diff.toggle_ignore_whitespace`).
  Select lines in the number gutter and **stage, unstage or discard just those lines** —
  or a hunk, or the whole file; double-click a line (or **F12**) to open the file there.
  While a diff has the focus: **Alt+F5** / **Alt+Shift+F5** next / previous change,
  **Ctrl+K Ctrl+S** / **Ctrl+K Ctrl+Shift+S** / **Ctrl+K Ctrl+Z** stage / unstage /
  discard the selection (the hunk at the cursor without one). The tab follows the
  repository and saves of the file. New commands `diff.toggle_layout`,
  `diff.toggle_ignore_whitespace`, `diff.next_change`, `diff.prev_change`,
  `diff.next_comment`, `diff.prev_comment`, `diff.stage_selection`,
  `diff.unstage_selection`, `diff.discard_selection`, `diff.open_in_editor`, `diff.as_text`
  (**Diff: Show as Text** — the unified text form), `diff.refresh`,
  `diff.compare_with_branch` (**Diff: Compare File with Branch…** — what the current branch
  changed in the file since it left a branch) and `diff.show_commit_file` (**Diff: Show
  Commit Diff of This Line** — the commit of the blame line at the caret). New settings
  `diff.web_view`, `diff.layout`, `diff.ignore_whitespace`, `diff.word_diff`,
  `diff.max_lines`; new context key `diff_focus`; new theme keys
  `diff_added_background`, `diff_removed_background`, `diff_added_word`,
  `diff_removed_word`, `diff_filler`, `diff_hunk_background` (optional
  `diff_added_gutter`, `diff_removed_gutter`, `diff_selection`; derived from `git_added` /
  `git_deleted` when a theme lacks them).
- **Pull / merge requests in the diff view.** *Files changed* → *diff* in the Code Review
  pane opens the file as **DIFF: app.py (#12)** / **(!12)**: the whole file (merge base →
  head) with the review threads under their lines (outdated ones in a box above, *Open in
  Review Pane*), *Reply*, *Resolve conversation*, *Edit* / *Delete*, new comments on any
  line the host accepts — also removed lines — from the gutter **+**, the selection or the
  **c** key (*Add single comment*, *Start a review*, *Add review comment*, Markdown
  *Preview*, *Insert suggestion*), the review bar (*Submit review…* with Comment / Approve
  / Request changes, *Discard review*) and **Viewed** (**v**; GitHub's own mark, on GitLab
  kept by the editor per project and shown as changed when the file's diff changes).
  **Apply** on a suggestion edits the file in the editor (one undo step) when the branch is
  checked out, else — after a confirmation naming the branch and the commit message —
  commits it on the host (GitHub: contents API, forks only with maintainer edits; GitLab:
  *Apply suggestion*). Missing commits: the changed parts only and **Fetch Commits**. New
  commands `diff.comment_selection` (**Diff: Comment on Selection**) and
  `diff.toggle_viewed` (**Diff: Toggle Viewed**), no default keys. Links in comments open
  in the browser (web and e-mail links only).
- **Build provenance for release downloads**: every file of a release (the installers,
  the portable zip, the AppImage, the dmg) now carries a signed provenance attestation;
  `gh attestation verify <file> --repo mstaniszczak/untitled3000` checks that it was built
  by the project's release workflow from the tagged source (see the install guide).
- **`u3k` terminal command**: `u3k .`, `u3k file.py`, `u3k some/folder` open files and
  folders in a new editor window from PowerShell, cmd, bash or zsh (relative paths from the
  terminal's folder; the prompt returns at once). The Windows installer has a new task
  *Add the "u3k" command to PATH* (on by default: `{app}\bin\u3k.cmd`, `{app}\bin` on the
  user PATH, removed on uninstall). For the portable zip, the AppImage, macOS and source
  runs, the new commands `app.install_shell_command` (**Application: Install 'u3k' Command
  in PATH**) and `app.uninstall_shell_command` (**Application: Uninstall 'u3k' Command from
  PATH**) write / remove the launcher (`%LOCALAPPDATA%\Untitled3000\bin` on the user PATH,
  or `~/.local/bin/u3k`). The Python package also installs a `u3k` script.
- **`--new-instance`** command-line flag: start a separate editor even when one is running.
  It opens only what it is given and does not use the session (no restore of the last
  project, no hot exit: modified tabs are asked about on closing).
- **Terminal: pasting several lines asks first** when the program in the terminal did not
  ask for bracketed paste (for example cmd.exe or Windows PowerShell), where every line
  would run as a command at once. The question shows the first lines; the new setting
  `terminal.confirm_multiline_paste` (default `true`; a project can change it only in a
  trusted folder) turns it off.
- **Copy a tab's file name or full path**: the tab menu has **Copy File Name** and **Copy
  Full Path** (new commands `tab.copy_file_name`, *Tab: Copy File Name*, and
  `tab.copy_path`, *Tab: Copy Full Path*; from the palette they act on the active tab).

### Changed
- **Trim trailing whitespace on save (performance).** The scan for spaces / tabs at line ends is one
  regular-expression pass instead of a byte-by-byte Python loop on the GUI thread (41 ms per MB before).
- **Plugin workers (performance).** `ctx.run_async` of a plain function and the secret-store calls
  (`ctx.secrets`) run in a pool of their own (8 daemon threads) instead of the editor's default pool,
  so a plugin function that hangs, or a key-ring prompt that waits, no longer stalls git, LSP or search.
- **Plugins log (performance).** Lines written off the GUI thread (a plugin's `ctx.log` from a worker,
  a backend's stderr) reach the log tab in batches: one GUI call per burst instead of one per line, and
  the tab no longer reads its whole text back for every entry.
- **Web pages (performance).** What is posted to a page that has not loaded yet is capped at 8 MB
  (oldest dropped, one logged warning; a single larger message is refused) instead of up to 1000 x 64 MB.
- **Plugin activation (performance).** The check for imports outside the v1 API (read + parse
  every `*.py` of a user plugin, list its environment) runs in the background; its warnings reach
  the plugin log a moment after the plugin started instead of delaying it on the GUI thread.
- **Plugin API positions (performance).** Character / byte conversion of several positions at
  once (`highlight` with many regions, `selections`, `set_selections`, `substr`, `replace`,
  `line_region`) is one pass over the text instead of one scan from the start per position;
  `caret_moved` no longer converts the caret when no plugin listens. Same values as before.
- **Debugger (performance).** Debug Console output is written in batches about 16 times a
  second (a `print` loop or a long traceback no longer costs one editor update per chunk) and
  trimmed to `debug.console_max_lines` with 10 % headroom (one deletion per 100+ lines, not
  per append); the Call Stack is rebuilt once per stop; closing the window waits at most 2 s
  (was 6 s) for the debuggee to stop.
- **Plugin margin painting (performance).** After an edit that adds or removes lines only the
  gutter lines whose text or style changed are written (Scintilla moves the rest), styles are
  redefined only when a new look appears or the theme / font / zoom changes, and markers that
  lie before an edit are not touched when the marks are shifted. `core.plugin_marks.margin_cells`
  now requires `last_line`. No change to what plugins see.
- **Code Review pane → *diff*** (behaviour change): opens the diff view instead of the
  read-only text tab; the text tab with its margin comments is still there as **Diff: Show
  as Text** and whenever the diff view is off (`diff.web_view: false`) or unavailable.
  **Code Review: Refresh** also brings open pull / merge request diffs to the newest head.
- **The window title starts with the project's folder name** (`tutor: <file> — Untitled
  3000`; before: `<file> — Untitled 3000`), so the window of a project shows which project
  it is also while a file from outside the project is active.
- **One editor at a time** (behaviour change): starting the editor while it is already
  running (`u3k .`, double-clicking a file, the Start menu) no longer opens a second window —
  the files and folders open in the running editor (a folder becomes its project, the
  current one is parked) and its window comes to the front. If the running editor does not
  answer within a few seconds, a separate editor without the session opens instead. Per
  user and data folder (`U3K_HOME`): Windows uses a named pipe only the current user can
  open, Linux / macOS a Unix socket in a private folder. The hand-over message is a
  versioned contract: one JSON line `{"v": 1, "cwd": …, "args": [absolute paths],
  "flags": {}}`, answered by `{"v": 1, "ok": …}`. The `u3k` launchers' comment now says
  "opens files and folders in the editor (the running one, if any)".
- **Goto Anything no longer previews files above `files.large_file_threshold_mb`** (default
  5 MB; behaviour change): moving the highlight over a huge log or data file read all of it
  (gigabytes for a big file in the project). The status bar says the file is too large to
  preview; **Enter** opens it as before. A file that looks binary is now recognised from its
  first 8 kB instead of after reading it whole (opening or previewing a 500 MB binary file:
  130 ms and 500 MB of memory, now under 1 ms).
- **Less idle and per-key work (performance).** The layout-saving timer stops while the window is in
  the background; a Docker container event refreshes the pane without re-running
  `docker compose config`, and waiting for debugpy in a container probes less and less often
  (every 0.4 s, growing to 1.6 s); the completion popup caches the widths of its labels; the
  minimap marks only the lines it shows (a big folded region no longer adds a marker per line);
  a key press checks "has a selection" with one call; terminal profiles and the MicroPython
  settings read just their own key.

### Fixed
- **Hostile input no longer raises where the code promised not to.** A `:` followed by
  thousands of digits in Go to Anything, a glob with a bad character class (`[z-a]`; now
  taken literally), deeply nested JSON from a web page or a container, and a malformed
  number in an imported colour function.
- **One reader for JSONC files.** Settings, keymaps, launch files, project files, the span
  parser behind the settings checker and the Sublime importers now accept the same text:
  JSON with `//` and `/* */` comments, trailing commas and raw tabs inside strings (the
  importers and the editing code accepted tabs already; the settings reader did not). A file
  that contains `NaN` / `Infinity` (not JSON; it could not be written back) is now rejected
  everywhere instead of by some readers only. The project `"exclude"` key is read one way
  everywhere: a list of strings or one string; non-string list items are ignored (the file
  tree and index used to turn them into patterns and ignore a lone string).
- **One "is this path inside that folder" rule.** Provider / watch globs matched against the
  project folder cut the relative path at the wrong place when the folder name changed
  length under case folding (`Straße` / `STRASSE`), and a watch whose base was `/` matched
  nothing; Docker path mapping now also treats `//host/share` as a Windows path. All the
  folder checks share `core/paths.py` (`rel_under`, `is_inside`, `is_windows_path`).
- **`ctx.settings.get` returns a copy.** Changing the list or object it returned (for
  example `get("editor.rulers").append(...)`) used to change that setting for the whole
  process; lists and objects are now deep copies.
- **Crafted Markdown no longer freezes the preview or the hover text.** A document of
  thousands of identical headings, a front-matter line of 100 000 spaces, or a line of
  unbalanced `[` / `](` used to take seconds to minutes (quadratic scans); they now take
  milliseconds. Output is unchanged for normal text (a `[` inside link text now starts a new link).
- **Plugin margin regions** are cut to the document when painted: a region such as
  `check_region_marker(0, 10**12)` used to build a gutter cell for every line number up to
  the end and hang the window; the cells now cover only existing lines.
- A terminal whose output the window cannot paint fast enough (`yes`, `cat` of a huge
  file) no longer piles the backlog up in memory: once about 4 million characters wait
  for the page, the program is paused (its output blocks) and resumes below 1 million.
- **Opening and saving big UTF-8 files** copies them less: a valid UTF-8 file is checked
  in 1 MB steps and handed to the editor as the bytes that were read (no Python string and
  no UTF-16 detour), and saving a UTF-8 tab writes the editor's bytes as they are instead
  of building a string and encoding it again (a 109 MB file: 298 MB peak in the reading
  thread, now 218 MB, and the window's thread no longer converts the text twice).
- **Pull / merge requests**: a refresh no longer asks the host for the changed files again
  while the head commit is the same, and the threads of one file read it from git and
  compare it with the working copy once instead of once per thread (20 threads: 20 `git
  show` + 20 whole-file diffs, now 1 + 1).
- **Claude Code integration**: the diff Claude proposes (`openDiff`) is computed off the
  window's thread (a 50 000-line file froze the window for 1.4 s), and `getDiagnostics`
  looks the open tabs up once instead of once per file with diagnostics.
- A terminal flooded with output (`yes`, `cat` of a big file) no longer slows the
  window down more and more: each paint step copied all the output still waiting
  (100 MB queued: 31 ms per step, now 0.3 ms).
- **Convert to Upper / Lower Case** with thousands of selections no longer freezes the
  window: placing the selections again was quadratic (5000 selections: 2.3 s, now 4 ms).
- **Ctrl+D** (add the next occurrence) in a big file searches forward from the last
  selection instead of listing every occurrence first (5 MB file: 170 ms per press, now
  well under 1 ms for the search).
- The Outline of a Markdown file no longer renders the whole document (with code
  highlighting) after every pause in typing just to find its headings (400 code blocks:
  125 ms, now 27 ms).
- The Markdown preview renders one version at a time: typing during a slow render no
  longer starts another render on every pause while the earlier ones still run.
- Opening a big project no longer holds the window while the file watcher is set up: on
  Linux that walks every folder of the project (`node_modules` included) to add one
  inotify watch each; it now happens in the background.
- A hidden Changes pane is no longer rebuilt on every git status change; it catches up
  when shown.
- The git status poll (`git.status_poll_seconds`, every 5 s while the window is active) no
  longer re-reads the whole work tree of the project's repository when nothing happened:
  where the project's files are watched natively, it first checks the `.git` files (index,
  HEAD, refs) and runs `git status` only when they changed, or once a minute (this
  repository: 48 ms of git per poll, now 0.14 ms; big work trees save seconds).
- Deleting or checking out many folders in a big project no longer stalls the window: the
  file watcher's events of a burst are handled together, the deleted folders are removed
  from the Goto Anything index in one pass (300 folders out of 100 000 files: 0.47 s, now
  20 ms) and new folders are scanned once after the burst (0.2 s) instead of one scan each.
- A file opened without a project right in the home folder (or a folder above it, or a
  drive root) no longer makes the language servers index the whole home folder or drive:
  they start without a workspace and look at the open files only.
- Changing a setting (or the theme) and zooming with many tabs open no longer pauses the
  window for every tab: only the tabs on screen are restyled at once (20-80 ms each), the
  others when they are shown.
- A Goto Anything preview whose file was still being read when the highlight moved on (or
  the panel closed) no longer opens a stray tab when the read ends.
- A long run of small changes inside one undo step (a plugin or tool inserting text in many
  pieces) no longer slows down more and more: the hot-exit undo history copied the whole
  step on every piece (20 000 pieces of 200 B: 7.9 s, now 10 ms).
- The editor no longer stalls while a language server reports the problems of a whole
  workspace: the error / warning counts in the status bar added up every file after each
  file's report (2000 files: 2.1 s, 5000 files: 15 s; now 0.1 s / 0.3 s in total).
- Discarding a hunk or lines in the Changes pane no longer turns every line ending of a
  CRLF file into LF when git converts line endings (`core.autocrlf=input`): only the
  discarded lines change, the rest of the file keeps its bytes.
- Windows: **Reveal in File Explorer** selects the right file when its path has a comma
  (Explorer split the path at the comma).
- Debugging a Python project from an installed editor no longer writes bytecode into the
  application: on macOS that could make the app "damaged" at its next start; from the
  AppImage debugpy was compiled again on every start. It now goes to the editor's cache
  folder (`PYTHONPYCACHEPREFIX`, unless you set your own).
- A terminal profile whose `platforms` list only misspelled names (`["linx"]`) is no longer
  offered on every system; unknown names are reported in the log, and names are accepted in
  any case (`"Linux"`).
- Two running editors no longer destroy each other's unsaved (hot-exit) text: buffer files
  are named by a random id and the session deletes only files it wrote or loaded.
- A hot-exit buffer that is not valid UTF-8 no longer keeps the project from opening at every
  start: it is restored (undecodable bytes replaced) and the original kept as `<id>.txt.bak`.
- Changing only the encoding, BOM or line endings of a modified tab survives a restart.
- Without hot exit, *Don't Save* really discards the changes (they came back on the next
  start), and the modified tabs of projects in the background are asked about too.
- A session that cannot be saved (disk full) no longer makes the window impossible to close:
  you are asked about the unsaved tabs. A project switched away from whose session could not
  be saved stays open in the background instead of losing its unsaved text.
- Plugins are told about tabs closed with a project freed from the background
  (`BufferClosed` / `file_closed`).
- Projects parked in the background pick up settings and theme changes when shown again.
- The editor process ends when its window closes even if background work hangs (e.g. on an
  unreachable network share); before, it stayed alive and the installer saw it running.
- Language servers / debug adapters that print a stray line before their first message no
  longer break the connection for good (every later message was lost); a message claiming
  to be larger than 512 MiB is refused instead of filling memory.
- Closing the last file of a language (or changing the server settings) while its language
  server is still starting no longer leaves the server process running until the editor
  exits; a server whose output cannot be read is ended before it is restarted.
- The completion list of a language server that sends incomplete lists (clangd,
  rust-analyzer, gopls) no longer asks the server again and again while it is open without
  typing — it asks again only after you type.
- Accepting a completion after Backspace (or after typing on) no longer replaces the wrong
  text: `print(foo)` → Backspace → *foobar* gave `print(foobar` (the closing parenthesis
  was eaten).
- Language servers now hear about files changed outside the editor (`git checkout`, a new
  module, an edited `pyproject.toml`) — before, they kept stale problems and completions
  until *LSP: Restart Language Servers*.
- **Rename, code actions and a language server's own edits no longer damage your text.**
  They were applied even when you had typed since they were computed (the new name landed
  in the wrong place) and with no way back when a later file failed. Now an edit is
  applied only to the text it was made for (else the status bar says *"… the file changed
  — run it again"*; the document versions a server names are checked too), and as a whole
  or not at all: files that are not open are read and written in the background (no
  freeze), the ones already written are restored when another fails, and a file whose
  encoding would not survive the round trip is not touched. An open file is found under
  any spelling of its path, so it is edited in its tab rather than on disk.
- Problems of a language server you removed from `lsp.servers` no longer stay in the
  editor and the Problems pane until a restart.
- A file open in two tabs (after *Save As* onto an open file) no longer closes on the
  language servers — and stops them when it was the project's last file — as soon as one of
  the tabs closes. A server's edit request reaches a window that is still open, also after
  the window that opened last was closed (before: never answered).
- *LSP: Format Document* (and the other language server commands) say in the status bar
  when the answer cannot be applied instead of doing nothing at all; a late signature
  help answer no longer replaces a newer one.
- A language server position that points inside a multi-byte character (a server bug, or
  one counting differently) no longer splits the character when an edit is applied there
  (it showed up as broken bytes in the file); it means the character's start.
- A save that failed because the disk was full (or another write error) emptied the file:
  the editor then retried by writing the file directly, which truncated it first. Now only
  permission and "file in use" errors are retried that way; any other failure shows the
  error and the file on disk stays as it was.
- Changing a setting from the editor or a plugin, or importing Sublime Text settings,
  replaced a symlinked `settings.jsonc` (e.g. one kept in a dotfiles repository) with a
  plain file readable only by you. The link now stays a link to the rewritten file, and the
  file keeps its permissions.
- Deleting a file or folder on a USB stick or memory card asked "Move to the Recycle Bin?"
  but Windows deleted it permanently (removable drives have no Recycle Bin). These drives
  now get the same second question as network locations: *"This location has no Recycle
  Bin — delete permanently?"*.
- An open file could stay stale after another program changed it: a write that landed while
  the editor was reading the file, or (on USB sticks and memory cards, whose file times
  have a 2-second resolution) a same-size rewrite right after the file was opened, went
  unnoticed. Such changes now reload the tab, or show the "changed on disk" bar when it
  has unsaved changes.
- Text typed right after switching back to the editor (e.g. after a `git pull`) could be
  lost: the automatic reload of an unmodified tab replaced it when the file read finished.
  Now the typed text stays and the "changed on disk" bar offers the new version.
- Saving a tab again while its previous save was still running (a slow network share, a
  large file) could leave the older text on disk while the tab showed as saved. Saves of
  one tab now run one after another and the newest text is written last.
- **Save As** onto a file already open in another tab left two tabs of one file; saving the
  older one later overwrote the newer content without a warning. Now the editor asks
  (*Replace*) and closes the other tab once the file is written.
- Pressing Enter in Goto Anything before the preview of a large or remote file had loaded
  left it as a preview tab and dropped the jump to the line or symbol. A request to open a
  file that is still loading is now merged with the first one: a normal tab, at the chosen
  place.
- A file with bytes that are not valid in the encoding it was read with (e.g. a cp1250 file
  on Linux / macOS, where the fallback encoding is UTF-8, or after *Reopen with Encoding →
  UTF-8*) showed them as � without any warning, and saving wrote � for good. Such
  tabs are now marked *(decoding errors)* (and **⚠** next to the encoding in the status
  bar), the status bar names an encoding that reads the file without errors, *Reopen with
  Encoding…* marks those encodings, and saving asks first: **Save Anyway** / **Reopen with
  Encoding…** / **Cancel**.
- **Regular expressions work on files with Windows line ends (CRLF).** `foo  $`,
  `[ \t]+$` and `^$` found nothing there, `(.*)` took the `\r`, and Replace All of `\s+$`
  with nothing turned CRLF line ends into LF without a word. Regex search now reads every
  CRLF as one line break, so patterns behave as on LF files; a `\n` in the replacement
  becomes the file's line end, and line ends a group copies keep their kind.
- **Replace All replaces every match.** It stopped silently after 100 000 matches and
  reported "Replaced 100000" with the rest of the file untouched; only the highlighting of
  matches keeps a limit.
- **Undo and Redo of an edit at many places are fast.** Bringing back the carets after
  undoing Replace All took seconds for a few thousand replacements (10 000: about 10 s,
  100 000: minutes with a frozen window); this part now takes milliseconds. An edit at
  more than 1000 places undoes to a single caret instead of a selection at every place.
- **Replace All is about ten times faster in files a language server has open**
  (10 000 replacements: 2.7 s → 0.2-0.5 s): every single change went to the language
  servers in a message of its own; Replace All, Undo and Redo now send one batch.
- **Find in Files on minified files.** A long line with many matches and one non-ASCII
  character (a minified script) took seconds to minutes to process (400 kB with 133 000
  matches: 45 s), and meanwhile language servers, git and the other background work
  stood still; now about a second.
- **Find in Files and opening a folder no longer hang when ripgrep reports many errors**
  (for example thousands of unreadable folders): only the first 64 kB of its error output
  were read, so ripgrep stopped once the pipe was full and the search, or the file index
  of the folder, never finished.
- **A new Find in Files search shows only its own results.** Results of the search it
  replaced that were already on their way could be appended to the new list (and its
  summary line too).
- **Find in Files results appear faster**: a batch of 1000 result lines took 50-90 ms of
  the window's time (a few calls per line and match), now about 8 ms; a match outside the
  shown part of a very long line no longer highlights text on the following lines.
- **A runaway regular expression no longer freezes the editor.** The find panel ran
  patterns in Python's `re`, which cannot be interrupted: `(a+)+$` on a line of 26 `a`s
  froze the window for 6 s, a few more characters for good, with unsaved work at risk.
  Patterns now run in the `regex` engine (same syntax and behaviour) with a time limit per
  search step and stop with *Regex too slow*. New dependency: `regex`
  (Apache-2.0 AND CNRI-Python).
- **Typing in the find panel stays smooth in large files.** Every keystroke searched the
  whole buffer at once (2 MB: 150-280 ms per key). The search now runs when typing pauses
  (120 ms), stops at 20 000 matches and after 100 ms (~40 ms for 2 MB); **Enter** / **F3**
  still search everything.
- **F3 finds the right text after an edit or in another tab.** It reused the matches of
  the last search, so after typing (or in another tab) it selected shifted ranges,
  sometimes half a character; it now searches again when the text, the tab or the query
  changed.
- **The find panel's option buttons and match counter scale with the display** (they had
  fixed pixel widths and were too narrow on a display scaled to 150 % or more).
- **Debugger: Stop during the start no longer leaves the program running.** Pressing Stop
  while the debug adapter was still starting reported the session as ended, but the adapter
  then started the program anyway, with nothing attached to it. Closing the window during a
  long launch.json `"build"` step likewise started the adapter and the program afterwards,
  without a window. Both now start nothing.
- **MicroPython: a board that keeps printing no longer hangs the editor's operations.** A
  program printing in a loop that ignores Ctrl+C made connecting, file operations and the
  recovery after a cancelled operation wait forever while memory grew; they now give up
  with "the board kept sending other output" after a bounded time. An operation whose
  connection dropped during that recovery also never finished; it now fails with "connection
  lost".
- **Debugger: switching projects during a session no longer disturbs it.** Showing another
  project in the window while a program was being debugged cleared the program's
  breakpoints, Run to Cursor could remove a breakpoint of the other project, and Restart
  (also a Docker restart) looked for the interpreter or the container in the project now
  shown. The session now stays with the project it was started in.
- **launch.json: `${env:NAME}` ignores the case of the name on Windows**, like Windows
  does: `${env:Path}` was empty.
- **Docker in WSL projects: the compose files are chosen as inside WSL.** A `COMPOSE_FILE`
  set in Windows was applied to a project inside WSL, and a list in its `.env` was split on
  `;`; now only the project's `.env` counts there, split on `:` (as the docker CLI in the
  distribution does).
- **Debugger: Restart keeps the debug panes open** (they were hidden by the end of the old
  session and not shown again).
- **Debugger: a new session shows the current source of container libraries**; it reused
  the read-only tab of an earlier session, which could show older code.
- **Breakpoints move with files and folders renamed in the file tree, and go away with
  deleted ones**, also for files without an open tab (before, only open tabs took their
  breakpoints along).
- **MicroPython: overlapping connects no longer open the port twice**, and **Disconnect**
  during an automatic reconnect attempt now ends up disconnected (the board used to be
  connected again right after).
- **MicroPython: connecting to a port given as a Windows device path** (`\\.\COM10`) no
  longer gets stuck in "connecting".
- **MicroPython: an interrupted upload or sync no longer leaves half a file on the board.**
  A file is written under a temporary name and replaces the old one only when complete; a
  cancelled transfer leaves the old file as it was.
- **MicroPython: a file opened for editing on the board is saved back only to that board.**
  After a restart, saving such a tab uploaded it to whatever board was on the same port;
  the board's `machine.unique_id()` is now checked as well.
- **Docker error messages name the compose command** ("docker compose up failed: …"
  instead of "docker compose -f failed: …").
- A plugin dialog whose waiting task was cancelled (a timeout, the plugin's own
  `Task.cancel()`) no longer leaves an open dialog that cannot be closed while every editor
  window ignores input; the dialog stays answerable and closes normally. A plugin dialog
  destroyed together with its window no longer leaves the editor's windows disabled.
- A plugin whose `plugin.json` declares a setting that is also the group of another (`a`
  and `a.b`) no longer keeps the editor from starting: such a manifest is refused with a
  clear message, and one plugin's broken key bindings or settings never stop the others
  from loading.
- Plugin tree views: an item id a plugin lists under two parents (or moves to another
  parent) no longer breaks the tree (an error, and a `refresh()` that never finished); the
  newer answer wins and the item is shown in one place. An item moved to another parent no
  longer disappears when its old parent is reloaded.
- Plugin highlights: a highlight key cleared in every tab (`clear_decorations(key)`) now
  gives its slot back. The eight slots shared by all plugins were freed only when a plugin
  stopped, so a plugin using changing keys ran out of them, and the error's advice
  (`clear_decorations()`) did not help.
- A plugin writing to its log (`ctx.log`) from a worker thread no longer updates the open
  *Plugins Log* tab from that thread (which could crash the editor); the tab is updated on
  the GUI thread.
- Plugin backends in Docker: a project under a folder whose name changes length when
  compared case-insensitively (`Straße`) no longer gets wrong container paths (one character
  of the path was cut off).
- `sys.exit()` in a plugin's command, callback, provider, save participant or background
  task no longer ends the editor (or its background work); it is reported in the Plugins
  log like any other error.
- Plugin storage (`ctx.storage`): a stored text with a lone surrogate character no longer
  makes the whole store read as empty (and set aside as corrupt) at the next start, and a
  write that failed (disk full) is retried at the next change or when the editor exits
  instead of being taken for written.
- *Update all* (or several installs at once) no longer breaks itself: each install deleted
  the temporary folders of the installs still running.
- Uninstalling a plugin: it can no longer be started (by opening a file of its language)
  while its folder is being deleted, and when deleting fails the plugin is read again from
  what is left (shown as broken if needed) instead of staying in a half-removed state.
- One tag with thousands of digits in a plugin's repository (or in the editor's own update
  check) no longer makes the update check fail: such a tag is simply not a version.
- **A file name with `İ` (Turkish dotted capital I) no longer breaks fuzzy matching.**
  One such file in the project made Goto Anything, the command palette, the completion
  filter and symbol search fail with an error.
- **One bad line in a `.gitignore` no longer empties the Files pane and Goto Anything.**
  A line git cannot use (a lone `!`, a Windows-style `bin\`, a reversed range `[z-a]`) in a
  `.gitignore`, `.ignore`, `.rgignore`, `.git/info/exclude` or the project's `"exclude"`
  made every file listing of the project fail; such a line is now skipped (as git does)
  and named once in the log.
- **Open files keep noticing outside changes when a folder watch next to them closes.**
  A file's folder watch and a watch of that same folder's entries (used by plugins) shared
  one system watch, and closing either silenced the other: an open file stopped being
  reloaded, or a plugin's folder watch went quiet 10 s after the last file there closed.
- **A `keymap.jsonc` that is not UTF-8 or cannot be read no longer stops the editor from
  starting.** It is reported as a keymap error, like a syntax error in the file, and the
  default key bindings stay.
- **`"settings": []` (or `null`, a string, a number) in `.untitled/project.json`, or a
  settings file nested hundreds of levels deep, is reported as a settings problem**
  instead of failing with an internal error while the project opens.
- **Changing the project's `"exclude"` list takes effect at once.** The file index kept
  the rules it was first built with until the editor restarted (Goto Anything and Find in
  Files still listed newly excluded folders). Files created or deleted while the index is
  being rebuilt no longer go missing from it, and the index of a project closed in every
  window is released (with its folder watch).
- **Git: a partial clone's remote works.** `git remote -v` of a clone made with
  `--filter=blob:none` adds `[blob:none]` after the URL, which became part of the URL: the
  GitHub / GitLab features looked for a repository that does not exist.
- **Git: staging, unstaging or discarding a whole section of thousands of files works.**
  All paths went on one command line, which is limited to 32 767 characters on Windows:
  nothing happened. Long path lists now reach git through its standard input.
- **Git: a folder that became a repository is noticed.** After `git init` (or a clone)
  in a project or a file's folder, the Changes pane, the file tree colours and the gutter
  stayed empty for the rest of the session; the folder is looked at again (a quick check
  for a `.git` folder, at most every 10 s while the window is active).
- **Git: hunks and lines shown in the Changes pane are staged only if they are still
  current.** An expanded file kept its diff until the file's status changed, so after a
  further edit of a modified file *Stage Hunk* could stage text that was no longer in the
  file. Now the diff is compared first; a changed one is not applied, and the file's diff
  is reloaded.
- **Git: saving no longer marks conflicts as resolved that it cannot see.** A conflicted
  file was staged on save whenever it had no conflict markers — also a binary file or a
  "modified on one side, deleted on the other" conflict, which never have markers. Saving
  now stages only files whose markers you removed in the tab. **Commit** now concludes a
  merge whose result has no changes (it refused with "Nothing is staged").
- **Git: operations running side by side keep their own progress.** When a commit
  finished during a fetch, the fetch's "Fetching…" label disappeared and *Cancel* could hit
  the wrong operation; a second click on Commit while committing no longer starts another
  commit.
- **Git: a revision, branch or remote name starting with `-` is never read as an option**
  (`--end-of-options` before such values; a blame revision like that is refused).
- **Remote URLs with credentials** (`https://user:token@host/…`) are no longer written to
  the log or shown in code review messages; the secret part is replaced by `***`.
- **Reloading a big file changed on disk no longer freezes the window.** Keeping the
  carets and the scroll position on their lines compared the old and new text on the
  window's thread with a slow line diff: about 1 s for a 1 MB file, 38 s for 5 MB (every
  open big tab after a branch switch). It now runs in the background with the faster diff
  of the change gutter (1 MB: 25 ms, 5 MB: 0.12 s).
- **The Outline pane disturbs typing less in big Python files.** Its own outline holds
  Python's interpreter lock while it parses (about 0.4 s per MB), and the tree was rebuilt
  after every pause in typing. The pause it waits for now grows with the file (0.4 s for
  small files, up to 3 s from 2 MB), the same text is not parsed twice, and when only
  positions moved (a line inserted above) the tree keeps its items.
- **The session autosave does less every 15 s.** It went through every line of every
  tab for folds, copied the text of every modified tab out of the editor and rewrote the
  session file even when nothing had changed. Folds are now read fold by fold, an
  unchanged tab's text is not copied (or hashed) again, and nothing is written while the
  session is unchanged.
- **Language servers and files from outside the project.** A file from outside the
  window's project (a search result, a file next to the project folder) started a whole
  set of servers for its folder and stopped them with its tab; it now uses the project's
  servers — unless it lies in a project of its own (the nearest folder above it with a
  `.venv`, `pyproject.toml`, `setup.py`, `setup.cfg`, `package.json`, `Cargo.toml`,
  `go.mod`, `.git` or `.untitled/project.json`, below the home folder / a drive root and
  not inside installed libraries): that folder gets its own servers, so the file is checked
  against its own environment, not the window project's. Without a project, and for such
  other projects, a folder's servers stay 45 s after its last file closes.
- **Language server answers on very long lines convert fast.** A server counting
  positions in UTF-16 (the default) re-encoded the whole line for every position: 1000
  diagnostics on a 500 000-character minified line took 1.3 s, now 30 ms; closed files
  named in answers are no longer read again for every answer while unchanged.
- **The git change bars of big files update faster** after a pause in typing: the unchanged
  start and end of the file are skipped before comparing (100 000 lines: 70 → 37 ms,
  500 000 lines: 0.5 → 0.17 s). Reloading a file changed on disk benefits too. Only the
  bars that changed are repainted (before, every bar was removed and added again), and the
  inline blame of a file longer than 400 lines asks git only for the lines around the caret
  (50 000 lines: 0.44 → 0.29 s of git and ~55 ms → under 1 ms of the editor's time per
  typing pause).
- **Goto Anything in big projects**: every keystroke re-indexed the recently opened files
  against all project files (300 000 files: 10 ms per key); now only when that list changes.
- **A git status with many entries no longer stalls the window.** The file tree's colours
  were worked out from the whole status on the window's thread whenever it changed
  (100 000 untracked or ignored entries: about 0.45 s); this now happens in the background.
- **Switching branches that change many `.gitignore` files rebuilds the file index once**
  (after the burst of changes), not once per changed ignore file.

### Changed
- **Git: Diff File** (`git.diff_file`) and **Git: Diff File (Staged)**
  (`git.diff_file_staged`) keep their ids but open the new diff view instead of a text tab
  with the unified diff; *Diff File* puts the cursor on the caret's line. Enter /
  double-click on a file in the Changes pane opens its diff now (on a hunk or line: the file,
  as before; *Open File* in its menu). With `diff.web_view: false`, or without a web view
  engine, the text tabs open as before; *Diff: Show as Text* gives the text form of any
  diff.
- *File: Close* (**Ctrl+W**) also closes a diff tab or the documentation viewer.

### Security
- **Language servers can no longer write files anywhere on disk.** An edit a server sends
  by itself (`workspace/applyEdit`) could change any file the `file:` URI named, also closed
  files outside the project, without asking. Now files that are not open in a tab are
  changed only inside the project folder (for any edit: rename and code actions too), a
  server's own edit writes on disk only in a **trusted** folder, and a server's edit of
  several files — or one the server marks as needing confirmation — asks first and lists
  the files. Refused edits are logged.
- **A rename or code action that changes several files asks first** (behaviour change):
  it lists the files and changes nothing on **Cancel** — it used to apply at once, and
  **Ctrl+Z** takes back only one open tab at a time.
- **Trusted folders.** A folder's `.untitled/project.json` could name a program (for
  example `search.rg_path` or `git.path`) that the editor ran as soon as the folder was
  opened, and a `.venv` shipped inside a folder could provide the language server or the
  Python the editor started. Now the editor uses what a folder chooses to run only when
  you **trust** the folder:
  - settings of the new scope *machine* — they name a program, its arguments or
    environment, or an interpreter: `search.rg_path`, `git.path`,
    `git.trust_wsl_repositories`, `forge.gh_path`, `forge.glab_path`,
    `docker.docker_path`, `plugins.uv_path`, `debug.lldb_dap_path`,
    `debug.lldb_python_dir`, `debug.gdb_path`, `lsp.servers.<name>.command` / `.env` /
    `.settings.python.pythonPath`, `lsp.clangd.path` / `.args` / `.query_driver`,
    `terminal.profiles`, `claude.config_dir` — are **ignored in the project settings of a
    folder that is not trusted** (behaviour change; your user settings are not affected).
    The Problems pane lists each ignored key;
  - the project.json keys `"python"` and `"claude": {"config_dir"}`, the folder's
    `.venv` / `venv` (language servers, the interpreter given to Python servers, plugin
    backends with `env: "project"`), language server commands relative to the folder and
    debug sessions (launch.json, its build step, the project's interpreter) need trust too;
  - the editor asks once per folder, only when the folder names something to run
    (**Trust Folder** / **Keep Restricted**); starting a debug session in a folder that is
    not trusted always asks. A folder inside a trusted folder is trusted;
  - new commands: `project.trust_folder` (*Project: Trust This Folder*),
    `project.untrust_folder` (*Project: Stop Trusting This Folder*),
    `project.manage_trusted_folders` (*Project: Manage Trusted Folders…*); the list is
    kept in the data folder (`trusted_folders.json`), not in a setting;
  - the first start of this version trusts the folders of your recent projects and
    session once, so projects you already work in keep working.
- **git in folders that are not trusted** runs with the repository's own configuration
  made harmless: its hooks, `core.fsmonitor`, filters, textconv / external diff and merge
  drivers do not run, its credential helpers, ssh command, askpass and gpg program are
  replaced by your own (or the standard ones), local-folder and `ext::` remotes are
  refused and submodules are not recursed into (the status shows only a submodule's new
  commits). The background fetch (`git.fetch_interval_minutes`) skips such repositories.
  The same applies to the git that `gh` / `glab` start. Trusting the folder lifts it.
- **`git.trust_wsl_repositories` no longer trusts a whole WSL distribution** (behaviour
  change): Git for Windows gets `safe.directory` for the trusted folder that holds the
  repository only; in a WSL folder that is not trusted, Git for Windows reports "dubious
  ownership" again (the default `git.wsl_mode` `"inside"` is not affected).
- **Programs are never taken from the current folder.** On Windows, started inside a
  folder (`untitled3000 .`), the editor could run a `git.exe` / `rg.exe` / `git.cmd` lying
  in that folder instead of the one on `PATH`. Programs are now looked up on `PATH` only
  and started by their full path; the editor sets `NoDefaultCurrentDirectoryInExePath` for
  the programs it starts (not for terminals) and leaves its start folder after reading the
  command line (relative paths given there still mean the folder they were typed in).
- **launch.json `"build"` command lines quote substituted values** for the shell (cmd.exe
  on Windows, `sh` elsewhere): a file named `a & b.c` in `${file}` stays one argument
  instead of starting a second command (behaviour change: a value is now quoted where it
  lands; `"cc ${file}"` and `"cc \"${file}\""` both still work; a value cmd.exe cannot
  carry, one with a double quote or a line break, stops the start with a message — use the
  list form `["cc", "${file}"]`).
- **File names from a container, a board, a plugin backend or a debug adapter stay inside
  their folder.** A name such as `\\evil\share\x.py`, `C:x.py` or `con.py` reported by a
  container (debugger, its copied packages), a MicroPython board (tracebacks) or a plugin
  backend in Docker could make the editor open a file on another computer — connecting to
  it with your Windows credentials — or a device, instead of a file in the mounted folder.
  Such names are now refused. The debugger also no longer opens a network path that a
  debug adapter reports for a stack frame unless it is inside the project or the
  configuration's folders (a line in the Debug Console instead).
- **MicroPython: "edit on device" refuses board files named like Windows devices**
  (`nul`, `con.py`, `com3`, …): their local copy would have opened the device instead of a
  file.
- **C/C++ debugging no longer looks for lldb-dap's Python DLL in `C:\Python3XY`.** Any
  user of the computer can create that folder, so a DLL placed there would have run inside
  the debugger as you. A Python installed there can still be used through
  `debug.lldb_python_dir`.
- **Debugger hover no longer runs selected code.** Resting the mouse on a selection while
  the program was paused evaluated the selected text, so a selected call such as
  `items.pop()` or `os.remove(path)` ran in the program. Now only names, attributes and
  simple indexes (`rows[0].name`, `d["key"]`) are evaluated on hover.
- **Docker debugging keeps debugpy off the network with `network_mode: host`.** Such a
  container shares your computer's network, so debugpy listening on `0.0.0.0` inside was
  reachable from other computers (and debugpy runs any code it is sent). The generated
  commands now listen on `127.0.0.1` there, and a configuration whose own command listens
  on all interfaces is refused with a message. A compose file that publishes the debug
  port on a non-loopback address (`192.168.…`) now gets the same warning as one publishing
  it on all interfaces.
- **Docker: a compose service name is never passed where docker reads options.** A
  launch.json `"docker"` block or a compose file naming a service like `--privileged` could
  have slipped an option onto a docker command line; such names are now refused.
- **The plugin list shows a repository's real host.** A plugin URL such as
  `https://github.com:@evil.example/a/b` (the host is `evil.example`) was shown as a GitHub
  repository; it is now shown as `evil.example/a/b`, and user names / passwords in a URL are
  no longer shown.
- **Plugin archives are downloaded over HTTPS only and unpacked with limits.** A `.zip`
  plugin URL could be `http://` or `ftp://`, and an HTTPS download could be redirected to
  plain HTTP; now only HTTPS is used (a zip on your own disk still installs from its
  `file:///…` address). The 50 MB limit covered only the download: a small archive could
  unpack to gigabytes. An archive may now unpack to at most 200 MB and 20,000 entries.
- **Plugin installs and update checks no longer run git in the editor's current folder.**
  `git ls-remote` / `git clone` for plugins ran wherever the editor was started, so that
  folder's repository configuration (for example a URL rewrite or a program it names)
  applied to them. They now run in the plugins folder, and git never looks for a
  repository above it (a home folder kept in git no longer answers for a plugin installed
  from a zip archive).
- **A moved plugin tag is no longer installed silently.** Restoring a missing plugin (on
  by default at start, `plugins.restore_missing`) installed whatever its recorded tag
  pointed to now, then installed the Python packages it lists. The installed commit (for a
  zip install: a new `tree` hash of its files in `plugins.json`) is now compared: if the
  code changed, the editor shows the old → new commit and asks before installing. The
  Plugins log shows the old and new commit of every update.
- **Plugin backends in WSL and Docker are copied to a private folder.** The code of an
  `env: "project"` backend was copied to a shared `/tmp/u3k-plugins/<plugin>/<hash>` and
  reused whenever a `.complete` file was there; the Docker copy was world-writable and owned
  by root, so another user of the distribution or container could replace the code the
  editor then ran. Copies now go to `~/.cache/u3k-plugins` of the user the backend runs as
  (a folder only that user may write; `/tmp/u3k-plugins-<uid>` without a home), files are
  0644 / folders 0755, and a copy is reused only after checking its owner, permissions and
  content hash — otherwise it is made again. A shared folder the editor cannot trust stops
  the backend with a message instead.
- **Markdown preview: a link could start a program.** Clicking a link that looked like a
  folder link in a Markdown preview (e.g. in a cloned repository's README) could run a
  program instead. Now only real folders open in the file manager (anything else opens in
  the editor, nothing is ever run; on macOS the folder is shown selected in Finder, so an
  application is never started). A link to a folder or file on another computer
  (`\\server\share`) now asks first, before the editor contacts that computer — on Windows
  even looking at a network path can send it your sign-in credentials. A `..` link now
  opens the parent folder instead of trying to open it as a file.
- **Only web and e-mail links open in the browser.** Links from release notes, pull
  requests, plugin pages, the terminal and the Markdown preview are opened only when they
  are `http`, `https` or `mailto` links; anything else (a local program, a network path,
  an unusual link type that Windows would hand to some other application) is refused.
- **Pull / merge request descriptions are shown as untrusted text.** HTML and images in a
  description are no longer rendered or loaded, only its web and e-mail links work, and a
  link in it can no longer act like the review pane's own *resolve* / *delete* links.
- **The Markdown preview no longer loads files from other computers.** An image or other
  resource in a Markdown file that pointed at a network share (`\\server\share`,
  `file://server/…`) or a web address — also when written in raw HTML in a disguised way —
  is no longer loaded; on Windows, merely loading it could send the server your sign-in
  credentials. Such images show as a placeholder with their link.
- **The Markdown preview stays on its own page.** Links in image maps and SVG drawings
  are handled like any other preview link, and the preview no longer shows another
  `shell.html` (for example one inside a cloned repository) in its place.
- **Plugin web pages are kept on a shorter leash.** A page in the background can no
  longer press editor shortcuts, a page cannot open the browser by script without your click
  (links you click still open), its security settings always land in the right place, and
  two plugins with similar names (`abc` and `abc_`) no longer share stored page data.
- **Terminal links no longer contact network shares.** On Windows, moving the mouse over
  terminal output that mentioned a path on a network share (`\\server\share\x.py`,
  `file://server/…`) made the editor check that file, which connects to the server and
  offers it your Windows login. Such paths are no longer links; WSL paths and paths on the
  share your project or the terminal's folder is on still are.
- **Pasting into the terminal removes control characters.** Copied text could hold escape
  sequences that end the terminal's protected (bracketed) paste early, so the rest ran as if
  typed. Now every paste — keyboard, menu, middle click — and every prompt the editor types
  into Claude Code keeps only text, tabs and line breaks.
- **Terminal profiles that start a `.cmd` / `.bat` program pass its arguments safely.**
  For such programs (on Windows, e.g. npm's `claude.cmd`) cmd.exe read the arguments of the
  profile as part of its own command line: `&` or `|` in an argument could start another
  program and `%NAME%` was replaced by an environment variable. Every argument now reaches
  the program exactly as written (an argument with a line break stops the start with a
  message).
- **Windows paths with `..` no longer leave their drive inside WSL.** Translating a path
  such as `C:\..\..\etc\passwd` for Claude Code, a plugin backend or a container in WSL
  gave the distribution's own `/etc/passwd`; a drive path whose `..` climbs above the drive
  is now refused.
- **The terminal stays on its own page.** Like the Markdown preview, the terminal no longer
  shows another `terminal.html` (for example one dropped onto it from a cloned repository)
  in its place.

## [0.5.0] - 2026-12-01

### Added
- **Plugin API 1.3.0** (`api.VERSION` `"1.2.0"` → `"1.3.0"`, additive; plugins for 1.0–1.2
  run unchanged): diagnostics, margin / region markers, preview layout / content conditions /
  preview-only tabs, page visibility, completion providers, native tree views, file
  watching, debug sessions and host services (settings writer and inspection, the
  clipboard, file dialogs, a view's window / project, bringing a tab to the front, storage,
  backend paths, large page data) — each listed below.
- **`view.focus_group`**: focus another tab group from the keyboard. `direction` is
  `left`, `right`, `up`, `down`, `next` or `previous` (the same groups as the plugin API's
  `Window.focus_group`), or `group` an index in display order. No default key; bind it
  with `args`, e.g. `{"direction": "left"}` or `{"group": 0}`.
- **Plugin API 1.3.0 — the layout of a tab's preview** (additive; `api/previews.py`,
  re-exported):
  - `PluginContext.preview_provider(...)` now returns `PreviewProvider` (a `Disposable`
    subclass, so `dispose()` works as before) with `id: str`,
    `state(view: View) -> PreviewLayoutState | None`, `show(view: View, *, layout:
    PreviewLayout | None = None) -> bool` (expands an `always` preview; never takes the
    focus; a bad `layout` raises `ValueError`) and `hide(view: View) -> bool`; None /
    False for a tab whose preview is not this provider's.
  - `PreviewLayoutState(provider: str, mode: PreviewMode, layout: PreviewLayout, shown:
    PreviewShown, collapsed: bool, editor_visible: bool, preview_visible: bool,
    preview_only: bool = False)` (frozen); `PreviewLayout = Literal["tabs", "split"]`,
    `PreviewShown = Literal["edit", "preview"]`.
  - `PreviewSession.layout_changed(state: PreviewLayoutState)` — the tab's layout changed
    (the user's keys, menu or bar, or the plugin's `show` / `hide`; not a drag of the
    divider), after `shown()` / `hidden()`.
- **Plugin API 1.3.0 — content conditions for preview providers** (additive):
  `PluginContext.preview_provider(..., content: str | None = None, applies:
  PreviewCondition | None = None)` — `content` is a regular expression (`re.MULTILINE`,
  ≤ 1000 characters) searched in the first 64 KB of the tab's text; `applies(view: View)
  -> bool` is called on the GUI thread (keep it under a millisecond; an exception counts
  as False, logged once). Both must hold, on top of `syntaxes` / `globs`; checked when the
  tab opens, after each save and 500 ms after the last edit. `PreviewCondition =
  Callable[[View], bool]`. *View: Choose Preview…* lists only the previews whose
  conditions hold.
- **Preview-only tabs**: a plugin can show some files only as its preview (a waveform, a
  model, a binary file) — the file is never loaded into the editor, however big; the tab
  keeps its title, path, place in the session and *Reveal in Sidebar*, is never modified
  or saved. **File: Reopen as Text** (`file.reopen_as_text`) opens such a file in the
  editor instead; a tab whose plugin is not running says so and offers *Open as Text*.
- **Plugin API 1.3.0 — preview-only tabs** (additive):
  `PluginContext.preview_provider(..., preview_only: Sequence[str] | None = None)` —
  globs (as `globs`) of files opened as this provider's preview alone (`view.text()` is
  `""`, `view.path` the file; the layout commands do nothing; `PreviewProvider.hide`
  returns False); with neither `syntaxes` nor `globs` the provider applies to those files
  only. `PreviewSession.file_changed(view: View)` — a preview-only tab's file changed on
  disk or was reloaded. `PreviewLayoutState.preview_only` is true for such tabs.
- **Plugin API 1.3.0 — visibility of plugin pages** (additive): `WebSurface.on_visible(
  handler: Callable[[bool], None]) -> Disposable` — called on the GUI thread when the page
  becomes visible or hidden (a pane shown / hidden, behind another dock tab or its window
  minimised; a preview's tab switched, the preview collapsed or on *Edit*; a dialog
  closed), once the change has settled; added to `ctx.subscriptions`.
- **Plugin tree views**: a plugin can show a native tree in a dockable pane (a database
  browser, a list of signals or issues) that behaves like the *Files* tree — keyboard,
  theme colours, icons, an optional filter box, a context menu with the plugin's actions;
  rows load lazily (*Loading…* meanwhile, *Error: …* when the plugin fails); expanded rows,
  the selection and the scroll position stay across refreshes and, per window, in the
  session. **Plugins: Toggle Pane…** lists tree views too.
- **Plugin API 1.3.0 — tree views** (additive; `api/trees.py`, re-exported):
  - `PluginContext.tree_view(view_id: str, *, title: str | None = None, provider:
    TreeDataProvider, placement: PanePlacement | None = None, show_filter: bool = False)
    -> TreeView` — `placement` default `"left"`; `title` required unless declared.
  - `TreeItem(id: str, label: str, *, description: str | None = None, icon: TreeIcon |
    None = None, tooltip: str | None = None, collapsible: bool = False, expanded: bool =
    False, context: str | None = None, data: Any = None)` (frozen); `TreeIcon` /
    `TREE_ICONS` = `folder`, `file`, `database`, `schema`, `server`, `table`, `view`,
    `column`, `key`, `index`, `sequence`, `function`, `trigger`, `user`, `lock`, `signal`,
    `bus`, `issue`, `bug`, `task`, `warning`, `error`, `info`, `check`, `circle`, `dot`,
    `star`, `play`.
  - `TreeDataProvider.children(parent: TreeItem | None) -> Sequence[TreeItem] |
    Awaitable[Sequence[TreeItem]]`; optional `on_select(item: TreeItem)`,
    `on_activate(item: TreeItem)`, `on_expand(item: TreeItem)`.
  - `TreeView`: `id: str`, `title: str` (settable), `refresh(item: TreeItem | str | None =
    None) -> Pending[None]`, `reveal(item: TreeItem | str | Sequence[str], *, select: bool
    = True, expand: bool = True) -> Pending[TreeItem | None]`, `selection: TreeItem | None`, `set_message(text: str | None)`,
    `focus()`, `visible: bool`, `on_visible(handler: Callable[[bool], None]) ->
    Disposable`, `dispose()`.
  - Manifest: `contributes.tree_views` (`[{id, title, placement}]`) and
    `contributes.menus` (`{"tree/<plugin>.<view id>": [{command, caption, args, when,
    group}]}`); context keys `tree_view` and `tree_item_context` in those `when` clauses;
    the command gets `item` = `{id, label, context, data, view}`.
  - `plugins.toggle_pane` toggles tree views too (`{"pane": "<plugin>.<view id>"}`); the
    window's session keeps their states in `misc.tree_views`.

- **Plugins report problems like a language server**: squiggles, the gutter dot, the hover
  tip, F8 / Shift+F8, the Problems pane (the plugin's check as the source) and the counts
  in the status bar — merged with the language server's in the same file, and also in files
  without one and in untitled tabs. They follow your edits until the plugin checks again
  ([Plugins](https://github.com/mstaniszczak/untitled3000/blob/main/docs/user/plugins.md#what-plugins-show-in-the-editor)).
- **A gutter column for plugins** (between the line numbers and the problem dots, shown
  only while a plugin uses it): a short text or an icon per line with a tooltip — a click
  runs the plugin's action for that line — and coloured bars along regions of lines;
  plugins can also draw full-width rules with a title between blocks of lines (e.g. the
  `# %%` cells of a script). All of it follows your edits.
- **Plugin API 1.3.0 — diagnostics, margin markers and region markers** (additive; new
  modules `api/diagnostics.py` and `api/markers.py`, re-exported):
  - `PluginContext.diagnostics(name: str) -> DiagnosticCollection` — one collection per
    name (letters, digits, `_`, `.`, `-`; asking again returns it), added to
    `ctx.subscriptions`. `DiagnosticCollection`: `name`, `set(target: View | Path | str,
    items: Sequence[Diagnostic]) -> None` (a view — untitled too — or an absolute path,
    open or not; regions are offsets into the tab's text, else the file read in the
    background; `[]` clears), `clear(target: View | Path | str | None = None) -> None`,
    `dispose() -> None`.
  - `Diagnostic(message: str, severity: DiagnosticSeverity = "error", region: Region |
    None = None, line: int | None = None, source: str | None = None, code: str | int |
    None = None)` — frozen dataclass, a `region` (character offsets) or a whole `line`
    (0-based); `source` defaults to the collection's name. `DiagnosticSeverity =
    Literal["error", "warning", "info", "hint"]`.
  - `View.set_margin_markers(key: str, markers: Mapping[int, MarginMarker]) -> None`,
    `View.clear_margin_markers(key: str | None = None) -> None`; `MarginMarker(text: str |
    None = None, icon: MarginIcon | None = None, color: str | None = None, tooltip: str |
    None = None, command: str | None = None, args: Mapping[str, Any] | None = None)` —
    1 to 3 characters or an icon of `MARGIN_ICONS` (`MarginIcon`: `"dot"`, `"circle"`,
    `"square"`, `"diamond"`, `"play"`, `"check"`, `"cross"`, `"warning"`, `"info"`,
    `"star"`, `"arrow"`, `"refresh"`); a click runs `command` with `args` plus `line`
    (`CommandContext.source == "gutter"`).
  - `View.set_region_markers(key: str, regions: Sequence[RegionMarker]) -> None`,
    `View.clear_region_markers(key: str | None = None) -> None`; `RegionMarker(start_line:
    int, end_line: int, style: RegionStyle = "band", color: str | None = None, label: str |
    None = None)`, `RegionStyle = Literal["band", "box", "separator"]` (a gutter bar, a rule
    above / below, a rule above).
  - Markers and regions follow edits; `View.clear_decorations(key)` removes them too.
    Invalid arguments raise `TypeError` / `ValueError`.
- **Plugins add completions**: a plugin's items (e.g. the table and column names of a
  database) appear in the completion list together with the language server's — one list,
  filtered and sorted as you type, the plugin's name under the documentation — when you
  start a word, on Ctrl+Space and after the plugin's trigger characters, also in files
  without a language server. A slow plugin does not hold the list up (its items join it
  when they come); a question still open is dropped when you leave the word, switch tabs or
  press Esc; a failing plugin is skipped quietly (*Plugins: Show Log*)
  ([Code intelligence](https://github.com/mstaniszczak/untitled3000/blob/main/docs/user/language-servers.md#what-you-get)).
- **Plugin API 1.3.0 — completion providers** (additive; new module `api/completion.py`,
  re-exported):
  - `PluginContext.completion_provider(fn: CompletionProvider, *, syntaxes: Sequence[str]
    | None = None, globs: Sequence[str] | None = None, trigger_characters: Sequence[str] =
    (), timeout: float = 1.0) -> Disposable` — added to `ctx.subscriptions`. `fn(view,
    pos)` is called on the GUI thread with the caret's character offset and returns
    `Sequence[CompletionItem] | None` or an awaitable of it (run on the editor's asyncio
    loop; cancelled when the list closes or after `timeout`). Asked when a word is started
    (`lsp.auto_complete`), on `lsp.complete` and after one of its `trigger_characters`
    (single characters; then only the providers — and the language server — that declared
    it). Bad arguments raise `TypeError` / `ValueError`; an exception, a timeout or a wrong
    result skips the provider for that request (logged once per kind of trouble).
  - `CompletionItem(label: str, kind: CompletionKind = "text", detail: str | None = None,
    documentation: str | None = None, insert_text: str | None = None, replace: Region |
    None = None, sort_text: str | None = None, filter_text: str | None = None)` — frozen
    dataclass. `documentation` is Markdown (shown as plain text); `kind="snippet"` makes
    `insert_text` snippet syntax (`$1`, `${1:name}`, `$0`); `replace` (character offsets on
    the caret's line, containing the caret) is replaced as a whole, else the identifier
    before the caret; `sort_text` is compared with the language server's sort texts.
  - `CompletionKind = Literal["text", "method", "function", "constructor", "field",
    "variable", "class", "interface", "module", "property", "unit", "value", "enum",
    "keyword", "snippet", "color", "file", "reference", "folder", "enum_member",
    "constant", "struct", "event", "operator", "type_parameter"]` (the protocol's kinds,
    with the language server items' badges), `COMPLETION_KINDS: tuple[str, ...]`,
    `CompletionProvider = Callable[[View, int], Sequence[CompletionItem] |
    Awaitable[Sequence[CompletionItem] | None] | None]`.
  - Merging: the server's items, then each provider's (by plugin name); an item with the
    label and inserted text of an earlier one is left out; ranked by match, then sort text.
- **Plugins keep their own data and may write their own settings**: what a plugin remembers
  (recent items, choices) survives restarts and updates and is deleted when you uninstall
  it — kept in the editor's data folder, never in your projects. A plugin may write the
  settings under its own name into your user settings or the project's `project.json`;
  your comments and layout stay
  ([Plugins](https://github.com/mstaniszczak/untitled3000/blob/main/docs/user/plugins.md#settings)).
- **Plugin API 1.3.0 — host services** (additive; new module `api/host.py`, re-exported;
  `api.VERSION` 1.3.0):
  - `Settings.set(key: str, value: Any, *, scope: SettingScope = "user") -> Pending[None]`
    and `Settings.unset(key: str, *, scope: SettingScope = "user") -> Pending[None]` —
    the plugin's own keys only (`"<plugin>.<name>"`, or short without a dot as for
    `get_own`; letters, digits, `_`, `-`), written
    into the user settings file or the active project's `.untitled/project.json`
    (`"settings"`, created when missing) in place, keeping comments and layout (every
    spelling of the key replaced / removed; long objects / lists over several lines); in
    the background, in order per file; the `Pending` is done once `get` sees the value
    (`settings_changed` fires). At once: `ValueError` (another namespace, bad key,
    `scope="project"` without a project, a value over 256 KB), `TypeError` (not JSON data);
    later: the `Pending` fails (`JsoncError`: the file is broken; `OSError`).
    `SettingScope = Literal["user", "project"]`.
  - `Settings.inspect(key: str) -> SettingLayers` — one of the plugin's own settings
    (full or short key, as for `set`; another namespace raises `ValueError`) layer by
    layer: `SettingLayers(key: str, value: Any = None, default: Any = None, user: Any =
    None, project: Any = None, has_default: bool = False, has_user: bool = False,
    has_project: bool = False)` (frozen) — `default` from `contributes.settings`, `user` /
    `project` the user settings file's / the active project's own value (an object not
    merged with the layers below), `has_*` whether that layer sets the key (a key set to
    `null` has `has_user=True, user=None`), `value` what `get` returns; property `source
    -> SettingLayer | None` (the highest layer that sets it). `SettingLayer =
    Literal["default", "user", "project"]`. Copies; per-syntax sections are not layers.
  - `PluginContext.clipboard -> Clipboard` — the system clipboard as text:
    `Clipboard.get_text() -> str | None` (None: no text there) and
    `Clipboard.set_text(text: str) -> None`; GUI thread only (`RuntimeError`), a non-str
    `TypeError`, more than `MAX_CLIPBOARD_BYTES` (16 MiB as UTF-8) `ValueError`, a clipboard
    another program keeps busy (retried for up to ~0.25 s) `OSError`. On Windows the text
    is flushed to the clipboard at once (it outlives the editor).
  - `Window.save_file_dialog(*, title: str = "Save As", default_path: str | Path | None =
    None, filters: Sequence[FileFilter] | None = None) -> Pending[Path | None]` and
    `Window.open_file_dialog(*, title: str = "Open", default_path=None, filters=None,
    multiple: bool = False) -> Pending[Path | list[Path] | None]` — the native dialog,
    opened after the call returned, modal to the window (or a plugin dialog over it);
    `default_path` relative to the project folder (a Linux path in a WSL project is the
    distribution's); `FileFilter = tuple[str, str | Sequence[str]]` (`("STEP",
    "*.step;*.stp")`); None = cancelled.
  - `Pending[T]` (abstract): `done`, `result()`, `then(fn, on_error=None)` (GUI thread;
    never after the plugin stopped), `future() -> concurrent.futures.Future[T]`,
    awaitable.
  - `View.window -> Window | None`, `View.project_root -> Path | None` (also for a tab of a
    project the window keeps ready in the background).
  - `View.activate(*, focus: bool = True) -> bool` — select the tab in its group and make
    that group active; `focus=True` also raises its window (restored when minimised) and
    focuses the tab, `focus=False` leaves the window and the focus alone (unless the focus
    was in that window's editor area). False for a closed tab or one of a project its
    window keeps in the background; a non-bool `focus` raises `TypeError`.
  - `PluginContext.storage -> Storage`, `PluginContext.project_storage -> Storage | None`
    (the active window's project), `PluginContext.project_storage_for(project_root: Path)
    -> Storage`; `Storage`: `get(key, default=None)`, `set(key, value)`, `delete(key) ->
    bool`, `keys() -> list[str]` — JSON values, keys of 1 to 256 characters, at most
    `MAX_STORAGE_BYTES` (1 MiB) per store; read once, written atomically in the
    background; `<data>/plugin-storage/<plugin>.json` and
    `<data>/sessions/<project>/plugin-storage/<plugin>.json`; deleted on uninstall.
  - `Backend.local_path(remote: str) -> Path | None` and `Backend.remote_path(local: Path |
    str) -> str | None` — the backend's paths ↔ the editor's: identity on this machine,
    `\\wsl.localhost\<distro>\…` ↔ Linux paths (drives ↔ `/mnt/<letter>`) in WSL, the bind
    mounts of a Docker service; relative paths against the backend's working directory;
    None without a counterpart, or for an `env="project"` backend before its first
    request / notification (known by state `"ready"`).
  - `WebSurface.on_blob(handler: Callable[[str, bytes], None]) -> Disposable` with
    `u3k.postBlob(name, blob) -> Promise` in the page (a `Blob`, `ArrayBuffer` or typed
    array up to `MAX_BLOB_BYTES` = 64 MiB, sent in 1 MiB chunks over the bridge; the page
    message type `blob`); the CSP is unchanged.
- **Plugins can watch files and use the debugger**: a plugin can rebuild when a file it
  depends on changes on disk (edited in another program), and run a program under the
  editor's debugger — such a session is an ordinary one in the Debug UI (breakpoints,
  stepping, the panes; *Debug: Stop* ends it), and a plugin may show what it finds while
  the program is stopped.
- **Plugin API 1.3.0 — file watching** (additive; new module `api/watching.py`,
  re-exported):
  - `PluginContext.watch(paths_or_globs: str | Path | Sequence[str | Path], fn:
    Callable[[Sequence[FileEvent]], None], *, root: str | Path | None = None,
    debounce_ms: int = 200, recursive: bool = True) -> Disposable` — `fn(events)` on the
    GUI thread once per debounce window (at the latest `max(1 s, 4 * debounce_ms)` after
    the first change), the events coalesced per path (created + deleted = nothing,
    deleted + created = modified, a lone rename = `moved`; on macOS a rename may arrive
    as `deleted` + `created`, a changed file as `created`), never an empty batch, at most
    10 000 events (the rest dropped, noted in the Plugins log). A `Path` or a string
    without `* ? [ {` is a file (need not exist) or a folder (everything in it;
    `recursive=False`: its direct entries); other strings are globs (`core/globs.py`
    syntax; without `/` matched against file names — anywhere below the root, or only
    directly in it with `recursive=False` —, with `/` against the path relative to the
    root; an absolute glob is relative to its leading literal folders). Relative paths
    and globs: relative to `root` (default: the active window's project; `ValueError`
    without one). Globs skip the project's excludes (`"exclude"` and `.git`,
    `__pycache__`, tool caches; not `.gitignore`). The editor's own saves of a tab are not
    reported. Named files on network shares / in WSL are polled; folders and globs there
    are not watched (noted in the Plugins log). `ValueError` beyond `MAX_WATCHES` (64)
    watches per plugin or 256 targets per watch, bad `debounce_ms` (0..10000) / `root`;
    `TypeError` for bad types.
  - `FileEvent(path: Path, kind: FileEventKind, dest: Path | None = None)` (frozen);
    `FileEventKind = Literal["created", "modified", "deleted", "moved"]`; a folder whose
    events the OS lost arrives as `"modified"`; `MAX_WATCHES = 64`.
- **Plugin API 1.3.0 — debug sessions** (additive; new module `api/debug.py`,
  re-exported):
  - `PluginContext.debug -> Debug`; `Debug.sessions -> list[DebugSession]` (not ended,
    every window), `Debug.start(config: Mapping[str, Any], *, name: str | None = None,
    project_root: str | Path | None = None, python_path: Sequence[str | Path] | None =
    None) -> Pending[DebugSession]` — a `launch.json` configuration started in the window
    showing `project_root` (default: the active one) like a picked one, without the picker
    or input prompts; `python_path` (absolute folders, local launches only) goes in front
    of `PYTHONPATH`; `TypeError` / `ValueError` at once for a configuration that is not
    JSON data, uses `${input:…}` or fails the debugger's checks; the `Pending` fails with
    `DebugError` when a session already runs in that window or the start fails.
    `Debug.on_session_started(fn: Callable[[DebugSession], None]) -> Disposable` (before
    the session can stop) and `Debug.on_session_ended(fn) -> Disposable` — the user's
    sessions too.
  - `DebugSession`: `id: str`, `name: str`, `config: dict[str, Any]`, `started_by: str |
    None`, `project_root: Path | None`, `state: DebugSessionState` (`Literal["running",
    "stopped", "ended"]`), `exit_code: int | None`, `last_stop: StoppedEvent | None`;
    `on_stopped(fn: Callable[[StoppedEvent], None]) -> Disposable` (also the current stop
    when registered while stopped), `on_continued(fn: Callable[[], None]) -> Disposable`,
    `on_ended(fn: Callable[[], None]) -> Disposable`; `stack_trace(thread_id: int | None =
    None) -> Pending[list[StackFrame]]`, `evaluate(expression: str, *, frame_id: int |
    None = None, context: EvalContext = "repl") -> Pending[EvalResult]`, `scopes(frame_id:
    int | None = None) -> Pending[list[Scope]]`, `variables(reference: int) ->
    Pending[list[Variable]]`, `stop() -> None`.
  - `StoppedEvent(reason: str, thread_id: int | None, frame_id: int | None, frames:
    list[StackFrame])`, `StackFrame(id: int, name: str, path: Path | None = None, line:
    int | None = None)` (0-based line), `EvalResult(value: str, type: str | None = None,
    variables_reference: int = 0)`, `Variable(name: str, value: str, type: str | None =
    None, variables_reference: int = 0)`, `Scope(name: str, variables_reference: int)`
    (all frozen), `EvalContext = Literal["repl", "watch", "hover", "clipboard",
    "variables"]`, `DebugError(RuntimeError)`.

### Changed
- Plugin API: `WebSurface.visible` is now false for a pane whose window is minimised or
  that is hidden behind another tab of its dock, and for a preview whose tab is in the
  background (it was true there).
- Session format: a tab in `session.json` may carry `"preview_only": "<plugin>.<provider
  id>"` (a preview-only tab; written only for those, older sessions read as before, older
  editors open the file as text).
- **F8 / Shift+F8 also walk the problems of settings files and plugins**, and work in files
  without a language server; resting the mouse on such a problem in a file without a
  language server shows it (before: only *Ctrl+K, Ctrl+I*).

### Fixed
- A plugin's note below a line (`View.annotate`) now stays with its line when lines are
  inserted or deleted above it; before, it could show twice after the next change of the
  plugin's notes or of review threads.
- **macOS: a plugin's web dialog no longer crashes the editor when it closes** if it was
  opened while the editor was briefly busy in a nested event loop (e.g. while another web
  view was being set up). The dialog stays modal as before.

## [0.4.0] - 2026-11-30

### Added
- **Plugins add to hover and Go to Definition**: a plugin's text shows in the hover tip
  after the language server's (each source under a `── name ──` header when there are
  several), its targets join the server's in *Go to Definition* (the same file + line once;
  several → the list with the plugin's titles). Both also work in files without a language
  server — the mouse, *LSP: Show Hover Info*, F12 and *Go to Definition* in the editor's
  context menu. A plugin that fails or is too slow is skipped quietly (*Plugins: Show
  Log*); answers that arrive after the caret or the mouse moved, or the text changed, are
  dropped. Tabs no plugin provider applies to cost nothing
  ([Code intelligence](https://github.com/mstaniszczak/untitled3000/blob/main/docs/user/language-servers.md)).
- **Plugin API 1.2.0** (`api.VERSION` `"1.1.0"` → `"1.2.0"`, additive; plugins for 1.0 / 1.1
  run unchanged) — hover and definition providers:
  - `PluginContext.hover_provider(fn: HoverProvider, *, syntaxes: Sequence[str] | None =
    None, globs: Sequence[str] | None = None, timeout: float = 1.0) -> Disposable` and
    `PluginContext.definition_provider(fn: DefinitionProvider, *, syntaxes=None,
    globs=None, timeout: float = 2.0) -> Disposable` (added to `ctx.subscriptions`).
    `fn(view: View, pos: int)` (character offset) is called on the GUI thread and returns
    the answer or an awaitable of it (run on the editor's asyncio loop, cancelled after
    `timeout` seconds). `syntaxes`: syntax ids; `globs`: a glob without `/` matches the file
    name, one with `/` the project-relative path (`**/` anywhere); None = no restriction,
    both = both must hold. Invalid arguments raise `TypeError` / `ValueError`.
  - `Hover(markdown: str, region: Region | None = None)` and `Location(path: Path, line:
    int, column: int = 0, title: str | None = None)` (0-based line, character column) —
    frozen dataclasses (module `untitled3000.api.providers`, re-exported); the types
    `HoverProvider` (`-> Hover | None`) and `DefinitionProvider` (`-> Sequence[Location] |
    None`).
- **Plugin panes and dialogs**: plugins can show their own HTML / JS UI in a dockable pane
  (dock it, float it, stack it like *Files*; the layout keeps its place, also while the
  plugin is off; shown / hidden from the **View** menu or **Plugins: Toggle Pane…**) or in
  a modal dialog (Escape cancels). The pages follow the colour theme, keep the editor's
  shortcuts working and have no network access
  ([Plugin panes and dialogs](https://github.com/mstaniszczak/untitled3000/blob/main/docs/user/plugins.md#plugin-panes-and-dialogs)).
- Command `plugins.toggle_pane` (args: `pane` = `"<plugin>.<pane id>"`; without it a list
  of the plugin panes) and setting `plugins.web_dev_tools` (default `false`: developer tools
  for plugin pages).
- **Plugin API 1.2.0 — web views** (additive; new module `api/web.py`, re-exported):
  - `PluginContext.web_pane(pane_id: str, *, title: str | None = None, entry: str | None =
    None, placement: PanePlacement | None = None) -> WebSurface` — a dockable pane in every
    window with a page from the plugin's `web/` folder (default `"web/index.html"`, docked
    `"right"`) and a *View* menu entry; the page loads on the first show; added to
    `ctx.subscriptions`. `title` is required unless the pane is declared in the manifest.
  - `Window.web_dialog(entry: str, *, title: str, size: tuple[int, int] = (640, 480),
    data: Any = None) -> WebDialog` — a modal dialog that returns at once; the result
    (`u3k.close(result)` in the page; `None` for Escape / close / plugin stop) by
    `await dialog` or `dialog.then(fn)`; `done`, `result()`, `close(result=None)`,
    `future()`.
  - `WebSurface` — `id`, `post(message)`, `on_message(handler) -> Disposable`, `state`,
    `set_state(state)`, `reload()`, `focus()`, `visible`; `PanePlacement =
    Literal["right", "left", "bottom"]`; `MAX_MESSAGE_BYTES` (4 MB), `MAX_STATE_BYTES`
    (512 KB).
  - The page side `window.u3k`: `post`, `onMessage`, `state`, `setState`, `data`, `close`,
    `theme`, `onTheme`, CSS variables `--u3k-bg`, `--u3k-fg`, `--u3k-accent`,
    `--u3k-font`, `--u3k-mono` …; ES modules and `fetch` of the plugin's own files work; a
    strict CSP blocks the network and `eval`.
  - Manifest: `"web": {"wasm": true}` lets a plugin's pages compile WebAssembly
    (`'wasm-unsafe-eval'`).
  - Manifest: `"contributes": {"panes": [{"id", "title", "entry", "placement"}]}` declares
    panes up front — their *View* menu entry and `plugins.toggle_pane` work before the
    plugin runs (showing one starts it); after `activate` the editor makes every declared
    pane the plugin did not make; `ctx.web_pane(id)` of a declared id returns it (the
    manifest's values unless given). A saved layout that shows a declared pane starts its
    plugin after startup.
- **Plugin backends**: a plugin can run part of its work — a database driver, a CAD kernel,
  the project's Django — in a separate Python process. A backend that hangs or crashes
  never freezes or kills the editor: requests time out, the process is restarted (after
  three crashes within a minute it is left stopped; the new command **Plugins: Restart
  Plugin Backend…** starts it again), and its output goes to the Plugins log. A backend
  runs in the plugin's own environment or in the project's Python (`project.json`
  `"python"`, else its `.venv` / `venv` — never installed by the editor), also inside the
  project's WSL distribution or the container of its Docker / compose setup
  ([Plugin backends](https://github.com/mstaniszczak/untitled3000/blob/main/docs/dev/plugin-backends.md)).
- **Plugin API 1.2.0** (additive) — plugin backends:
  - `PluginContext.backend(name: str = "main", *, module: str | None = None, env:
    BackendEnv = "plugin", args: Sequence[str] = (), restart: bool = True) -> Backend` —
    one backend per plugin, name and project (added to `ctx.subscriptions`); `module` may
    be left out when `plugin.json` declares the backend. Bad arguments raise `ValueError` /
    `TypeError`.
  - `Backend` (`untitled3000.api.backend`): `async request(method: str, params: Any = None,
    *, timeout: float | None = None, on_progress: Callable[[Any], None] | None = None) ->
    Any`, `notify(method, params=None) -> None`, `on_notification(method, fn) ->
    Disposable`, `on_state(fn) -> Disposable`, `cancel_all() -> None`, `async stop() ->
    None`, `name`, `state: BackendState` (`Literal["starting", "ready", "crashed",
    "stopped"]`); `BackendEnv = Literal["plugin", "project"]`.
  - `BackendError(code: int, message: str, data: Any = None)` and `BackendCrashed`
    (a `BackendError`); codes `HANDLER_ERROR`, `METHOD_NOT_FOUND`, `REQUEST_CANCELLED`,
    `BACKEND_CRASHED`, `BACKEND_STOPPED`, `START_FAILED`. A timeout raises `TimeoutError`
    (the request is cancelled in the backend).
  - The backend's side: the editor's stdlib-only runner (Python ≥ 3.10) imports the
    plugin's module and calls `setup(server)`: `@server.method(name)` (sync or async
    handlers), `server.notify`, `server.progress`, `server.cancelled()`, `server.log`,
    `server.on_shutdown`, `server.Error`; JSON-RPC 2.0 with LSP framing on stdin / stdout.
  - `plugin.json`: optional `"backends": {"<name>": {"module": "…", "envs": ["plugin",
    "project"]}}`; a declared backend's package is not checked by the plugin import rule.
- **Plugins keep passwords and tokens in the system keychain**: a plugin asks in a small
  password dialog (naming the plugin) with *Remember in the system keychain*; remembered
  values go to Windows Credential Manager, the macOS Keychain or the Linux Secret Service
  (GNOME Keyring, KWallet) — never to settings, project files or logs; otherwise they are
  forgotten when the editor quits. Without a keychain (Linux without a keyring service,
  WSL) values stay in memory for the session and the editor says so once. **Plugins:
  Forget Saved Secrets…** (`plugins.forget_secrets`) deletes a plugin's saved entries, and
  uninstalling a plugin asks *Also remove the plugin's saved secrets?* The editor keeps
  only the entries' names in `plugin-secrets.json` in its data folder
  ([Passwords and tokens](https://github.com/mstaniszczak/untitled3000/blob/main/docs/user/plugins.md#passwords-and-tokens-plugin-secrets)).
- **Plugin API 1.2.0** (additive):
  - `PluginContext.secrets -> Secrets` — the plugin's secrets in the OS credential store;
    keys namespaced per plugin (Windows target `untitled3000/plugin/<plugin>/<key>` with
    upper-case letters encoded as `^` + lower case, e.g. `^prod` for `Prod`; macOS service
    `untitled3000` + account `plugin/<plugin>/<key>`; libsecret schema
    `org.untitled3000.Secret` with attributes `plugin`, `key`).
  - `Secrets` (abstract): `async get(key: str) -> str | None`, `async set(key: str, value:
    str) -> None`, `async delete(key: str) -> bool`, `async prompt(key: str, title: str, *,
    message: str = "", remember: bool = True) -> str | None` (password dialog; None =
    cancelled), `available: bool` (False: values kept in memory for the session). Keys:
    1–128 ASCII letters, digits, `_ . - @ :` (starting with a letter or digit),
    case-sensitive (exactly as given, on every OS); values: `str` ≤ 2560 bytes UTF-8, no NUL — otherwise `ValueError`.
    The store calls run in a worker thread, never on the GUI thread.
  - `SecretsError(RuntimeError)` — the store refused or failed; never contains a value.
- **Previews from plugins, a tab toolbar**: a plugin can show a preview next to (or below)
  the editor of its files — like the Markdown preview: Edit / Preview tabs and side by
  side, or always next to the editor with a *Hide* / *Show* button — and a toolbar of
  native controls above them (a connection to pick, *Run*, *Cancel*, a read-only switch).
  Every tab remembers its preview — Edit / Preview / side by side, where the divider is,
  hidden or shown — also across restarts, for Markdown tabs too
  ([Previews of other files](https://github.com/mstaniszczak/untitled3000/blob/main/docs/user/editing.md#previews-of-other-files)).
- Commands `view.toggle_preview` (**Ctrl+K, Ctrl+V**), `view.toggle_preview_layout`
  (**Ctrl+K, Ctrl+Shift+V**), `view.toggle_preview_panel` (**Ctrl+K, Ctrl+Alt+V**: hide /
  show a preview that is always shown) and `view.choose_preview` (args: `provider` =
  `"markdown"` or `"<plugin>.<provider id>"`; without it a list of the previews that apply
  to the tab).
- **Plugin API 1.2.0 — preview providers and tab toolbars** (additive; new module
  `api/previews.py`, re-exported):
  - `PluginContext.preview_provider(provider_id: str, *, title: str, entry: str =
    "web/index.html", syntaxes: Sequence[str] | None = None, globs: Sequence[str] | None =
    None, placement: PreviewPlacement = "side", mode: PreviewMode = "toggle", factory:
    PreviewFactory, debounce_ms: int = 300) -> Disposable` — a page of the plugin's `web/`
    folder shown with matching tabs; `factory(view: View, surface: WebSurface) ->
    PreviewSession | None` runs on the tab's first show; added to `ctx.subscriptions`.
  - `PreviewSession` (all methods optional): `text_changed(view)` (debounced by
    `debounce_ms`, only while shown), `saved(view)`, `caret_moved(view, pos: int)`
    (throttled, 100 ms), `shown()`, `hidden()`, `dispose()`; `PreviewPlacement =
    Literal["side", "bottom"]`, `PreviewMode = Literal["toggle", "always"]`,
    `PreviewFactory`.
  - `PluginContext.tab_toolbar(toolbar_id: str, *, syntaxes: Sequence[str] | None = None,
    globs: Sequence[str] | None = None, items: Sequence[ToolbarItem]) -> TabToolbar` with
    the frozen dataclasses `ToolbarButton(id, label, *, command, args=None, icon=None,
    tooltip=None, when=None)`, `ToolbarChoice(id, *, choices: Sequence[str] |
    Callable[[View], Sequence[str]], on_change: Callable[[View, str], None], tooltip=None,
    width=None)`, `ToolbarLabel(id, text)`, `ToolbarToggle(id, label, *, command, checked:
    Callable[[View], bool], args=None, tooltip=None)`; `TabToolbar`: `id`,
    `update(view=None)`, `set_value(view, item_id, value)`, `dispose()`. Commands run from
    a toolbar get `CommandContext.source == "toolbar"`.
- **Plugin API 1.2.0** (additive) — per-tab state, editor events, tab groups:
  - `View.get_state() -> dict[str, Any]` (a copy; `{}` when none) and
    `View.set_state(state: dict[str, Any]) -> None` — the calling plugin's JSON object for
    the tab (each plugin sees only its own; `{}` removes it; not JSON → `TypeError`, over
    `MAX_STATE_BYTES` (512 KB) → `ValueError`). Kept by the session and hot exit, untitled
    tabs included (an empty untitled tab with plugin state is restored, clean); kept when
    the plugin is disabled, removed when it is uninstalled.
  - `Window.new_file(text: str = "", *, title: str | None = None, syntax: str | None =
    None, state: dict[str, Any] | None = None) -> View` — `state` is set before
    `file_opened`.
  - Events `text_changed` (per tab, once per pause in typing: setting
    `plugins.text_changed_delay_ms`, default 300) and `caret_moved` (per tab, at most one
    per 50 ms, the last position always arrives) in `api.EVENTS` / `EventName`;
    `Event.pos: int | None` — the main caret's character offset for `caret_moved`. The
    editors are watched only while a plugin listens.
  - `Window.groups() -> list[TabGroup]`, `Window.active_group() -> int`,
    `Window.focus_group(target: int | GroupDirection) -> bool`; `TabGroup(index: int,
    views: list[View], active_view: View | None, rect: tuple[int, int, int, int])` (rect
    relative to the editor area) and `GroupDirection = Literal["left", "right", "up",
    "down", "next", "previous"]` (new module `api/groups.py`, re-exported). Directions use
    the groups' positions on screen (no wrap-around); `next` wraps in display order,
    `previous` is the group active before.
- Setting `plugins.text_changed_delay_ms` (default `300`).

### Changed
- Session format: a tab in `session.json` may carry `"plugin_state": {"<plugin>": {...}}`
  (written only when a plugin keeps state for it; older sessions read as before).
- *Go to Definition* / *Declaration* / *Type Definition* / *Implementation* drop a
  language server's answer that arrives after the caret moved, the text changed or
  another tab became active (before, the editor jumped anyway).
- A pane's place in the layout is kept while the pane is absent (a plugin pane while its
  plugin is off), instead of falling back to its default placement.
- Developers: the web view helpers shared by the Markdown preview, the terminal and plugin
  pages moved from `ui/preview.py` to `ui/webview/` (`ui/preview.py` re-exports them).
- The Markdown preview commands are now the generic preview commands:
  `markdown.toggle_preview` → `view.toggle_preview`, `markdown.toggle_side_by_side` →
  `view.toggle_preview_layout` (same keys; the old ids still work as aliases in key maps
  and menus, but are no longer listed in the command palette). The Markdown preview is the
  first preview provider, with the same look and behaviour.
- Session format: a tab may carry `preview: {provider, layout, shown, sash, collapsed,
  state}` (its preview's layout and the page's state); older sessions load unchanged.

## [0.3.0] - 2026-11-30

### Added
- **Plugins can format a file as it is saved** (save participants): before a file is
  written, the save participants of the installed plugins for that kind of file (e.g. isort,
  then black) run one after another; the result is applied **in one undo step**, changing
  only the lines that differ — carets, selections, folds and the scroll position stay. The
  editor never waits on them while you work, and **the file is always saved**: a participant
  that fails or takes longer than `plugins.save_participant_timeout_ms` (5 s) is skipped
  (the status bar says so, details in *Plugins: Show Log*), all of them together get
  `plugins.save_budget_ms` (10 s), and if you type meanwhile their result is dropped and the
  file is saved as it is. Closing a tab or the window with *Save* (and *Save* before a
  rename or a debug run) waits at most `plugins.save_close_budget_ms` (5 s) for all files,
  then saves what it has and closes. `plugins.save_order` (a list of plugin names) runs
  those plugins' participants first. Without such plugins saving is unchanged
  ([Formatting on save](https://github.com/mstaniszczak/untitled3000/blob/main/docs/user/plugins.md#formatting-on-save-save-participants)).
- **Plugin API 1.1.0** (`api.VERSION` `"1.0.0"` → `"1.1.0"`, additive; plugins for 1.0 run
  unchanged). New:
  - `PluginContext.on_will_save(participant, *, order: int = 100, languages:
    Sequence[str] | None = None, timeout: float | None = None) -> Disposable` — register a
    save participant (added to `ctx.subscriptions`). `participant(save: WillSave)` is
    called on the GUI thread and returns the new full text, `None` (no change) or an
    awaitable of either (run on the editor's asyncio loop, cancelled on timeout). Run order:
    plugins in the setting `plugins.save_order` first, then ascending `order`, ties by
    plugin name, then registration; `languages` = syntax ids (None: every file); `timeout`
    in seconds (None: `plugins.save_participant_timeout_ms`). Invalid arguments raise
    `TypeError` / `ValueError`.
  - `WillSave(view: View, path: Path, text: str, syntax: str, reason: SaveReason,
    project_root: Path | None = None)` — frozen dataclass; `SaveReason =
    Literal["manual", "auto", "close"]`; `SaveParticipant` (the participant's type).
  - `View.set_text(text: str, *, minimal: bool = True) -> bool` — replace the whole text in
    one undo step; `minimal` replaces only the differing parts (a line diff trimmed to the
    changed characters), keeping carets, selections, folds and scroll; False when the text
    was already `text`.
  - `PluginContext.environment -> Environment` (abstract property) and the frozen
    dataclass `Environment(kind: Literal["none", "plugin", "project"] = "none", ready: bool
    = True, python: Path | None = None, bin_dir: Path | None = None, site_packages: Path |
    None = None)` — the plugin's Python environment (below), read when needed.
  - `PluginContext.set_context(key: str, value: ContextValue | None, *, view: View | None
    = None) -> None` — a context key for the `when` clauses of the plugin's key bindings,
    menu entries and commands. `key` must be `<plugin name>.<name>` (letters, digits, `_`,
    dots), `value` a bool, number or string (`ContextValue`), `None` removes it; otherwise
    `ValueError` (`TypeError` for a `view` that is not an `api.View`). Without `view` the
    key is global; with `view` it applies while that tab is the focused editor (or its
    window's active tab while the focus is elsewhere), overrides a global value and is
    forgotten when the tab closes. Removed when the plugin stops. The key reference lists
    plugin keys as `<plugin>.*`.
  - `PluginContext.status_field(name: str, *, width: int = 150, order: int = 100,
    collapse_when_empty: bool = False, on_click: Callable[[], None] | None = None, menu:
    Callable[[], Sequence[tuple[str, str]]] | None = None) -> StatusField` — a status bar
    field of the plugin's own in every window (also windows opened later), added to
    `ctx.subscriptions`. `name`: letters, digits, `_`, unique per plugin (`ValueError`);
    `width` fixed pixels; `collapse_when_empty`: no room while empty; `order` among the
    contributed fields (the editor's: 10 MicroPython, 20 debug, 40 Claude Code, 50 review
    requests); a click on a non-empty field calls `on_click()` or pops up `menu()` =
    `[(label, command id)]` (not both: `ValueError`; after the plugin stopped:
    `RuntimeError`). New abstract class `StatusField`:
    `name`, `text`, `set(text: str, *, window: Window | None = None)` (every window, or
    one; `TypeError` for a non-str), `dispose()` (idempotent).
  - `View.set_caret(style: CaretStyle | None = None, *, overtype: bool | None = None) ->
    None` — this view's caret: `CaretStyle = Literal["line", "block"]` (a block over the
    next character), `overtype` = typing overwrites (also toggled by the Insert key);
    `None` leaves that part unchanged; a bad style is a `ValueError`, a non-bool overtype a
    `TypeError`. Per view; the editor restores each view's style and overtype when the
    plugin stops.
  - `View.begin_undo_group() -> Disposable` — an undo group that stays open across
    events until the handle is disposed: every change of the view meanwhile (typing
    included) is one undo step. Groups nest; `dispose()` ends exactly its own group, once;
    groups still open are ended when the plugin stops (a stopped plugin gets a no-op
    handle).
  - `PluginContext.on_text_input(handler: TextInputHandler, *, when: str | None = None) ->
    Disposable` — `handler(TextInput(view, text))` gets each character typed into the
    focused editor that no key binding took (AltGr / Option letters, dead-key
    compositions, any layout's letters; not Enter / Tab / Backspace / Escape / Ctrl or
    Command combinations, paste or IME), just before it is inserted; returning `True`
    consumes it. `when`: called only while that clause holds (a bad clause: `ValueError`;
    after the plugin stopped: `RuntimeError`).
    Handlers run in registration order, the first `True` wins; an exception is logged and
    the text inserted. New frozen dataclass `TextInput(view: View, text: str)`,
    `TextInputHandler = Callable[[TextInput], bool | None]`.
  - Scrolling by lines (none of them moves the caret; `TypeError` for a non-int line /
    count): `View.visible_lines() -> tuple[int, int]` (first and last document line on
    screen, folds and wrapping respected); `View.scroll_to_line(line: int, *, at: ScrollAt
    = "top") -> None` (`ScrollAt = Literal["top", "center", "bottom"]`: the line at the top,
    its first row half a page down, or its last row on the last row; `line` clamped; a bad
    `at` is a `ValueError`); `View.scroll_lines(n: int) -> None` (by `n` display rows,
    negative = up); `View.page_lines() -> int` (display rows on screen, ≥ 1);
    `View.shift_line(line: int, n: int) -> int` (the document line `n` display rows below /
    above `line`'s first row, folded lines skipped, clamped).
  `PluginContext` and `View` gained abstract members: a test double that subclasses them
  must implement `on_will_save` / `set_text` / `environment` / `set_context` /
  `status_field` / `set_caret` / `begin_undo_group` / `on_text_input` / `visible_lines` /
  `scroll_to_line` / `scroll_lines` / `page_lines` / `shift_line`. Plugins supporting
  older editors check `hasattr(ctx, "on_will_save")`.
- Settings `plugins.save_participant_timeout_ms` (5000), `plugins.save_budget_ms` (10000),
  `plugins.save_close_budget_ms` (5000), `plugins.save_order` (`[]`).
- **Plugins that need Python packages**: installing such a plugin also creates its own
  Python environment — a private virtual environment with the packages its `plugin.json`
  lists, made in the background with **uv** and the editor's Python version, with progress
  in the status bar (click to cancel). Until it is ready the plugin is *environment
  missing*: its commands are there but it does not start. Offline or a failed install: a
  readable message with **Retry** (click it, the plugin's *Retry Environment* action or
  *Plugins: Retry Plugin Environment…*; the editor also retries at the next start); the
  plugin stays installed. An update rebuilds the environment only when the plugin's
  packages (or its `uv.lock`) changed; uninstalling removes it. The environments live in
  the user cache (`plugin-envs/`). Plugins that use the **project's** environment
  (`"env": "project"`) never change it silently: when packages are missing you are asked to
  install them into the project's `.venv` or to use a private environment of the plugin —
  remembered per project ([Plugins that need Python
  packages](https://github.com/mstaniszczak/untitled3000/blob/main/docs/user/plugins.md#plugins-that-need-python-packages)).
  New commands *Plugins: Retry Plugin Environment…*, *Plugins: Cancel Plugin
  Environment…*; new setting `plugins.uv_path` (`""`: the uv when the editor has no bundled
  one, i.e. running from source).
- **Plugins are restored on a new machine**: after the start, plugins `plugins.json` lists
  but whose folder is missing (a new computer, a copied settings folder) are installed again
  in the background — at the recorded tag / branch, keeping *disabled* / *pinned*, with
  their Python environments — ending in one notice (*Restored 2 plugins …*; failures named,
  details in the Plugins log). New setting `plugins.restore_missing` (default `true`).
- **uv 0.13.10 is bundled** with the Windows, Linux and macOS packages (MIT OR Apache-2.0,
  `tools/uv/`, listed in *Help: About*): plugin environments need nothing installed on the
  machine.
- **Plugins from a repository of several plugins** (a monorepo, like
  [untitled3000-plugins](https://github.com/mstaniszczak/untitled3000-plugins)):
  *Plugins: Install from URL…* accepts `<url>#<folder>` and `<url> path:<folder>`
  (with `tag:` / `branch:` as before; `prefix:` for unusual tag names). Each plugin has its
  own version tags `<folder>/vX.Y.Z`; the editor fetches only that folder at that tag (a
  minimal clone per plugin; without git the tag's zip archive) and installs it like any
  other plugin. Updates and update checks look only at that plugin's tags.
- **Choose a plugin's version** (*Plugins: Choose Plugin Version…*, also in *Manage
  Installed Plugins*): its version tags, newest first, to update or downgrade; a version
  other than the newest pins the plugin there. **Pin / unpin** a plugin (*Plugins: Pin
  Plugin Version…*, *Plugins: Unpin Plugin…*): a pinned plugin gets no update notices and is
  skipped by *Update all* and `plugins.auto_update`. **Plugins: Update All Plugins** (also
  the first entry of *Manage Installed Plugins* when updates are known).
- *Plugins: Manage Installed Plugins* shows each plugin's source as
  `repository › folder @ tag`.
- **Periodic plugin update checks**: besides the check after the start, again every
  `plugins.check_interval_hours` (new setting, default 12, at least 1) while the editor
  stays open, in the background. **The update notice is clickable** and opens the list of
  updates `old → new` (*Plugins: Show Plugin Updates*) with a link to each plugin's
  CHANGELOG on GitHub / GitLab, *Update all*, and per plugin update / open CHANGELOG / choose
  version. A background check announces the same update only once.
- **The Claude integration hides itself without Claude Code**: new setting
  **`claude.enabled`** — `"auto"` (default), `true`, `false`. With `"auto"` the editor looks
  in the background (never delaying startup) for the command of the project's Claude Code
  terminal profile where *Terminal: New Claude Code* would start it — on `PATH`, or inside
  the project's WSL distribution through your login shell (only once such a project is
  opened; Claude Code itself is never run) — and when it is missing hides the editor's
  *Claude* submenu, the `Claude: …` commands in the palette, the Claude Code profile in
  the terminal's profile lists and *Terminal: New Claude Code*, and the Claude status bar
  fields. `true` always shows them (npx, wrappers, unusual paths), `false` never does; a
  running Claude Code terminal always shows them. New command **Claude: Check
  Installation** (`claude.check_installation`, also in the *Claude* menu) checks again and
  says where Claude Code was found or how to install it; the editor also re-checks after a
  project switch and when the profile settings change. New context key `claude_enabled`
  ([Without Claude Code installed](https://github.com/mstaniszczak/untitled3000/blob/main/docs/user/claude-code.md#without-claude-code-installed)).

### Changed
- **Plugin compatibility (contract)**: a development build of the editor (`0.3.0.dev0`, only a
  source checkout) counts as the release it leads to, so it runs plugins whose
  `min_editor_version` is that release (`0.3.0`). Releases and release candidates compare as
  before.
- **macOS: a purple app icon plate**: the light lavender plate of the Dock and Finder icon
  nearly vanished on a light Dock and looked washed out. The plate is now a deep purple that
  matches the artwork, dark enough for the light purple monitor to stand out on it.
- Clicking the plugin update notice (and *Plugins: Update Plugins…* without a plugin) opens
  the list of updates instead of updating at once.
- **`plugins.json`** (contract, additive): an installed plugin's record may have `subdir`
  (its folder in a monorepo), `tag_prefix` (its tags are `<tag_prefix><version>`), `commit`
  (the installed commit) and `pinned`; they are written only when set, so today's records
  stay as they are. **Install spec**: the new forms above; today's forms are unchanged.
- **`plugin.json`** (contract, additive): `"requires"` — PEP 508 requirements of the
  packages the plugin needs (`["requests>=2.31", "psycopg[binary]>=3.2"]`, each package
  once, no pip options) — and `"env"`: `"plugin"` (default, a private environment) or
  `"project"` (the project's environment). A plugin folder with `uv.lock` +
  `pyproject.toml` gets `uv sync --frozen` instead of installing `requires`. Wrong values
  are manifest problems (`requires[1]: "-e ." is not a package requirement …`, `"env":
  "global" must be "plugin" or "project"`); older editors warn about the unknown keys.
- The import check of user plugins (a warning in the Plugins log) accepts the packages of
  the plugin's own environment.

### Fixed
- **`claude.enabled` hides the menu bar's *Claude* menu too.** With the integration hidden
  (`false`, or `"auto"` without Claude Code) the *Claude* menu stayed in the menu bar while
  its submenu, commands and terminal profile were gone; it now goes and comes back with them.
- **Windows: a project's own `.venv` language server works again in an editor started by
  the installer.** Started from the setup's last page (*Launch Untitled 3000*), the editor
  inherited Windows' RedirectionGuard from the setup (Inno Setup 6.7+ turns it on), so
  nothing it started could follow a junction the user made — basedpyright from a uv-made
  `.venv` died at once (*"uv trampoline failed to spawn Python child process … entity not
  found (os error 2)"*: uv's Pythons are reached through such a junction), with no Problems
  and no Outline. The setup no longer turns RedirectionGuard on; an editor that still starts
  with it (from another program that has it) says so in its log. Editors started from the
  Start menu were not affected — restart a running one from there.
- **`"markdown.preview.layout": "side_by_side"`** opens a Markdown file with its preview next
  to the editor; it showed only the editor, with the bar already in its side-by-side state.

## [0.2.4] - 2026-11-30

### Fixed
- **`"claude": {"config_dir": …}` in `.untitled/project.json`** no longer gets a wrong
  "did you mean `settings.claude`" from the settings check: `config_dir` is read there. Other
  `claude` settings at the top of the file (e.g. `prompt_presets`), which are not read there,
  now get a warning that points to `"settings"`.
- **Closing a window while a code review operation runs** (creating a pull request, a
  merge …) could crash the editor when the answer arrived (it showed the Code Review pane
  on a window being destroyed).
- **Settings whose value is an object merge across the layers**, as the documentation of
  the terminal profiles always said: `files.associations` in a project adds to your user
  associations, and `lsp.servers` in your settings changes only the fields you write —
  `"lsp.servers.clangd.enabled": false` turns clangd off and keeps basedpyright and ruff
  (it used to drop every other server, and a server you only gave a `command` lost its
  languages). A built-in server you don't want: `"enabled": false`. Lists, strings and
  `null` still replace the lower layers' value. Plugins see the same merged values from
  `ctx.settings.get`.
- **A lone comma in a settings, keymap or project file** (`[,]`, `{,}`, `[1,,]`) is an
  error at that comma, as the settings check already said; the file used to load as if the
  comma were not there. A trailing comma after the last element stays fine.
- **Plugin manifest problems read better**: a value of the wrong type is one problem
  (`"version" must be a string, not true`), not two; keys and values are shown as in JSON
  (`true`, double quotes) instead of Python's spelling; *needs Untitled 3000 … or newer*
  shows the versions as written (`0.2.0.dev0`, not `0.2.0-dev.0`); a broken `when` clause
  says what is missing (`missing a value after "==" … in "a == "`).
- **macOS and Linux: closing a window with a terminal, a Markdown preview or the
  documentation** could crash the editor: a message from the page that arrived after its
  web view was destroyed reached freed memory. The page's message handler is now removed
  before the view goes.
- **macOS: renaming a file or folder in case only** (`a.txt` → `A.txt`) works on the usual
  case-insensitive volumes; it was refused with "already exists".
- **Status messages are visible in a 1280 px window**: with every status bar field shown
  (MicroPython, the review counter …) the fixed fields took the whole width and the message
  field ("Waiting for second key", errors, plugin notices) had no room. The fixed fields now
  give way until the message field has 280 px.

## [0.2.3] - 2026-11-30

### Added
- **A legend of the code review marks** in the user guide
  ([Code review → Legend](https://github.com/mstaniszczak/untitled3000/blob/main/docs/user/code-review.md#legend-marks-and-statuses)):
  what ● (the current branch's pull / merge request, always first), ◆ and bold rows
  (waiting for your review), 💬, the thread marks ● ○ ✓ ↳, the *Loading…* / *Updating…* /
  *Could not load …* + Retry lines, the status bar's `N to review` and the ✗ and
  `time · duration · result` of *Git: Show Git Commands* mean.

### Changed
- **The editor (and plugins) now run on Python 3.15** (was 3.12). Plugins may use the
  Python 3.15 language and standard library; note that Python 3.15 runs in UTF-8 mode, so
  in a plugin `open()` without `encoding=` now reads and writes UTF-8 on Windows too (it
  was the ANSI code page). Running from source needs Python 3.15 (uv
  downloads it: `.python-version`). The Python bundled for running and debugging your
  projects without a virtual environment stays 3.12.

### Fixed
- **Linux: closing a window while a code review request was running** could crash the
  editor when the answer arrived (it wrote to the status bar being destroyed).
- **Restoring a session with several tab groups** keeps the group that was active: a tab
  of another group that finished loading later could take the focus (and the active
  group) when the window was not in the foreground.
- **Replace with a regular expression** uses the match as the search found it: with
  lookarounds the wrong group could be inserted (`(?:(?<=x)(a)|(a))` → `\2` instead of `\1`),
  named groups came out empty and `\n` / `\t` stayed literal.
- **macOS: the physical Control key works in key bindings** as `super` (`super+r` is ⌃R).
  wxPython 4.3 reports it only as a raw Control key, so it was dropped and Control+R ran
  whatever plain `r` is bound to.
- **macOS: a proper app icon**: the Dock and Finder showed the bare artwork shrunk inside the
  system's grey placeholder plate (macOS 26+ does that to icons that aren't a rounded square).
  The macOS icon now has its own plate on Apple's icon grid with the artwork large on it.
- **Shortcut hints follow the platform and your key map**: the "No folder open" hint, the
  Switch Project message and the tooltips of the find panel, the Markdown tab bar, the
  documentation viewer, the commit message and review comment boxes showed Windows labels
  (`Ctrl+K, Ctrl+O`) on macOS too; they now read `⌘K ⌘O` there, and the folder hint shows
  your own binding when you rebind Open Folder / Switch Project.

### Development
- Language-neutral JSON test cases for the pure logic of fuzzy matching, JSONC, keymaps,
  `when` clauses, multi-cursor selection, versions, ignore rules, positions, plugin
  manifests, find / replace and settings (`tests/vectors/`), and a guard that keeps the
  plugin API dependency-free.
- The whole test suite runs on GitHub Actions (`tests`: Windows with the GUI tests, Linux
  under Xvfb, macOS on release tags or by hand); locally `uv run pytest` runs the logic
  tests only and `uv run pytest -m gui` the GUI tests with quiet windows (off-screen, no
  taskbar button, no focus taken) — see [Testing](https://github.com/mstaniszczak/untitled3000/blob/main/docs/dev/testing.md).

## [0.2.2] - 2026-11-29

### Fixed
- `"python": ".venv"` in `.untitled/project.json` (a venv folder name without a path) is
  found again; it was looked up as a command on PATH and failed.
- **macOS: the downloaded app no longer opens as "damaged"**. The build ran the bundled
  tools and its self-tests from inside the already signed app, which can write files into
  it and break its signature; the app is now signed last and checked inside the finished
  dmg. It is still not notarised: after
  dragging it to Applications, remove the download's quarantine flag once with
  `xattr -dr com.apple.quarantine "/Applications/Untitled 3000.app"` (see
  [Installing and updating](https://github.com/mstaniszczak/untitled3000/blob/main/docs/user/install.md#macos)).
- The bundled Python's standard library comes precompiled on macOS and Linux, so the
  installed app never writes bytecode into its own (signed / read-only) bundle, and the
  bundled Python starts faster from the read-only AppImage.
- **Git: Show Git Commands is readable for WSL projects**: each entry starts with the
  command itself (`glab api projects/…`, `git status …`) instead of the `wsl.exe -d … --cd …`
  part that pushed it out of sight; long commands are shortened in the middle. Below it:
  the first error line of a failed command and where it ran (`WSL Ubuntu-22.04 ·
  /home/…/project`). Failed entries are marked ✗ in the error colour, the exit code is
  shown, and the mouse on an entry shows the whole command, folder, exit code, duration
  and error output. Copying still gives the command a user would type, never the
  environment the editor passes.
- **Code Review pane: a failed list no longer looks like the previous filter's.** When
  loading a filter failed (e.g. *Assigned to me*), the pane kept the rows of the filter
  before and only the status bar said why. Now the list is emptied, the reason is shown in
  the pane with **Retry**, and the list counts as not loaded.
- **Code Review pane: switching filters feels instant**, also for GitLab projects inside
  WSL where every `glab` call starts `wsl.exe`: a filter chosen again shows its last list
  at once (*Updating…*) while the fresh one loads; GitLab lists are asked for
  conditionally (an unchanged list is a cheap `304`); the details of the selected one load
  their parts side by side, and GitLab's threads and comments share one request (6
  requests in 3 rounds instead of 7 in 5).
- **Code Review pane: *Waiting for my review* no longer says "nothing is waiting" too
  early.** Its list is the review inbox's answer; until the first one arrives (many seconds
  for a GitLab project inside WSL) the pane shows *Loading…*, and a failed check of the
  repository's host is shown with its reason instead of an empty list.
- **Review requests from a glab installed only inside WSL appear within seconds**, not at
  the next poll minutes later: when a repository inside a WSL distribution the review
  inbox has not looked at becomes usable, it checks again at once.

## [0.2.1] - 2026-11-29

### Added
- **Review comments from the pull / merge request diff**: the *diff* tab of a changed file
  (Code Review pane ▸ *Files changed* ▸ *diff*) shows the review threads at their diff lines
  on both sides, with reply / resolve / edit / delete / apply suggestion, and takes new
  comments — *Comment on Line / Selection…*, the right-click menu, or a click in the margin.
  Comments follow the line's side: **removed lines can now be commented on** (GitHub
  `LEFT`, GitLab `old_line`); a range may go from a removed to an added line within one
  hunk; suggested changes only on the new side. Works for pull / merge requests that are
  not checked out too (single comments). If the pull / merge request got new commits since
  the diff was opened, nothing is posted and a refresh of the diff is offered.
- The README and the plugins guide list our plugins and where they live
  ([untitled3000-plugins](https://github.com/mstaniszczak/untitled3000-plugins)).

## [0.2.0] - 2026-11-29

### Added
- **A tutorial** — *A tour of Untitled 3000*, the first page of the documentation (Help ▸
  Tutorial): step by step through the editor's main features on a small Django project,
  with screenshots. **Help ▸ Create Tutorial Project…** copies that project (with a short
  git history) into a folder you pick and opens it.
- **Integrated terminal** (Ctrl+`): several terminals per project with profiles
  (PowerShell, WSL, your shell, Claude Code, your own); a project inside WSL opens its own
  distribution in the project's Linux folder. A project with a running terminal stays alive
  when you switch projects, and closing the window asks first while Claude Code runs.
- **Claude Code IDE bridge**: Claude Code started in the editor's terminal connects to the
  editor — it sees your selection and the file you are in, reports the Problems pane's
  diagnostics, and shows edits it asks about as a diff with **Accept / Reject**.
  Works for projects inside WSL too (see the user guide for the Windows firewall prompt).
- **Claude actions**: a *Claude* submenu in the editor's right-click menu with prompt
  presets (Explain, Where is it used, Write tests, Refactor, Document — your own in
  `claude.prompt_presets`), *Ask Claude…* (Ctrl+Shift+A) with a prompt box, and *Mention
  Selection*; prompts go to Claude Code when it is waiting for input and are submitted
  (`claude.auto_submit`), with Claude Code's own `@path#L12-30` reference.
- **File links in the terminal**: Ctrl+click `path:line[:col]`, `file:` URLs and Python
  traceback lines to open the file at that line — paths of WSL and compose terminals
  included (only existing files become links).
- **Claude Code configuration folder per project**: `claude.config_dir`, a project's
  `"claude": {"config_dir": "~/.claude-cp"}`, or a profile's `CLAUDE_CONFIG_DIR` (another
  Claude Code login); `~` is the home where Claude Code runs (inside WSL the Linux home).
- With several Claude Code terminals in a project the selection and at-mentions go to the
  **active** one (focused or used last, shown as "→ Claude Code in t2";
  `claude.broadcast_selection` for all); *Claude: Choose Claude Code Terminal…*.
- A prompt that waits for a busy Claude Code is shown in the status bar (click to cancel),
  replaced by a newer one and expires (`terminal.claude.queue_timeout_s`).

- **Docker pane and compose terminals**: a Docker pane with the project's docker compose
  services and containers (state, health, ports; live through `compose events`), start /
  stop / restart / rebuild / pull with cancellable output, live logs, and a shell, tests or
  any command inside a container in the terminal (`compose exec`, or `run --rm` when the
  service is not running) — also for projects inside WSL (docker runs in the distribution).
  Dockerfiles are highlighted.
- **Review requests waiting for you**: pull / merge requests waiting for your review on
  every GitHub and GitLab host your `gh` / `glab` is logged in to, checked in the
  background (every 5 minutes by default). A status-bar counter covers all repositories
  (click for a quick panel); in the Pull / Merge Requests pane they come first, in bold,
  with a *Waiting for my review* filter. A notification for new ones is available
  (`forge.review_notify`, off by default).
- **Debugging in a docker compose container**: *Docker: New Debug Configuration…* adds an
  attach configuration from a template (Django `runserver --noreload`, the service's own
  command, pytest or a script in a one-off container) with `pathMappings` taken from the
  service's bind mounts; F5 (or *Docker: Run Service in Debug Mode…*) starts the service
  under debugpy through a generated compose override — the debug port on 127.0.0.1 only,
  your compose files untouched — and attaches. Restart reloads your code; Stop offers to run
  the service normally again. Breakpoints in files that are not mounted are pointed out,
  library code inside the container opens read-only, and a missing debugpy is explained
  (with a one-off install). Works for projects on Windows, inside WSL, on Linux and macOS.
- **Docker: container packages for code intelligence**: in a docker compose project whose
  Python packages live only in the image, *Docker: Refresh Container Python Packages*
  copies them (site-packages without bytecode) to a local cache and basedpyright uses them
  at once — imports resolve and go to definition opens the library's files. The copy is
  refreshed by itself when the service's image changes (after you copied once) and by hand
  after a `pip install` into a running container. When imports do not resolve, the status
  bar and the Docker pane offer the copy; the pane shows its state and progress and has a
  *Copy Python packages for code intelligence* button. Works for projects on Windows, inside
  WSL, on Linux and macOS.
- **Ignored files in the Files tree**: files and folders ignored by `.gitignore`,
  `.git/info/exclude` or the project's `exclude` are now shown greyed out instead of being
  left out, so nothing seems to be missing (setting `files.tree_ignored`: `"dim"`,
  `"hide"` for the old behaviour, or `"show"`). Goto Anything and Find in Files still skip
  them.
- **Settings problems**: keys that are not settings (with the right place — "did you mean
  the top-level `markdown` section?" — or the right spelling), values of the wrong type and
  themes that do not exist are reported in the Problems pane and as squiggles in the open
  settings file, with a "settings: N problems — click to see" notice after startup and
  after saving. The valid keys still apply.
- **A light theme**: `"theme": "untitled-light"` (or just `"light"`; `"dark"` works for
  the default theme) — the counterpart of Untitled Dark for the editor, tabs, panes,
  minimap, terminal, Markdown preview and the Docker / Code Review panes. A theme that is
  not found is reported, and the default theme is used.
- **Compose files in another folder or repository**: `.untitled/project.json` `"docker"`
  takes `compose_files` outside the project (relative, absolute or `~/…`, also inside WSL),
  `project_directory`, `env_files` and `project_name`; the pane, shells, tests, debugging
  and the container packages all use them.
- **Project: Open Project Settings** and **Docker: Configure Project…** open
  `.untitled/project.json` and create it first, when missing, with a commented template;
  the Docker one fills in the compose services, a default service and the test command,
  and adds that `"docker"` section to an existing file that has none (comments and
  formatting kept; undoable when the file is open), opening the file at it.
  Every project.json key is described on one page of the user guide.
- Builds between releases carry a development version (`0.2.0.dev0`): About and *Copy
  Version Info* say *(development build)*, and the update check offers such a build the
  release (`0.2.0.dev0` is older than `0.2.0`).
- A Claude Code terminal's tab tool tip — and *Claude: Show Bridge Status* — shows which
  configuration folder (login) that Claude Code uses: *Claude Code · config:
  ~/.claude-cp*, or *default (~/.claude)*.

### Fixed
- Switching the theme (or `ui.dark_mode`) now switches the native scroll bars, title bar,
  menus, status bar and other native controls of the open windows at once, in both
  directions — before, they kept the old mode until a restart.
- Claude actions asked "Claude Code's input isn't empty" every time the editor was
  connected: Claude Code's file / selection chip (`[⧉ In views.py]`) was read as typed text
  — it now counts as an empty input (`terminal.claude.context_chip_pattern`). Choosing
  *Replace* did nothing because Escape, Escape on that empty input opened Claude Code's
  Rewind dialog, which swallowed the prompt: the clear keys are now typed only when there
  is text, and the prompt is pasted once the screen shows the cleared input. Text typed in
  Claude Code's input is now replaced without asking; `claude.confirm_replace_input: true`
  brings back the *Replace / Append / Cancel* question.
- Claude actions put only the at-mention into Claude Code's input and left the prompt
  queued; clearing the input later released the queued prompts one by one. One action is
  now one submitted prompt; a non-empty Claude Code input asks *replace / append /
  cancel*; menus and dialogs (folder trust, onboarding) no longer count as an idle prompt.
- Terminals no longer inherit the variables of another IDE's terminal or of a parent
  Claude Code session (Claude Code could believe it ran inside VS Code).
- Attaching to debugpy on another OS (a Linux container from Windows): breakpoints no longer
  stay unverified with "Breakpoint in file that does not exist".
- The **Preferences** menu is always second to last, just before **Help**: menus added by
  the terminal, Docker, Claude Code, plugins … now go before it instead of between it and
  Help.
- Changes to `.untitled/project.json` (saved in the editor or changed on disk) now apply at
  once, including the project settings and the Docker options. Before, they applied only
  after the next Docker check.
- Seven Docker settings (`docker.docker_path`, `docker.live`, `docker.log_tail`, …) had lost
  their defaults and descriptions to a second `"docker"` block in the default settings.
- The offer to copy the container packages could vanish unseen: another status message
  replaced it, and it was never shown again. It also missed language servers that started
  before the Docker support had looked at the project.
- Debugging used neither the project.json compose options nor the copied container packages
  until the Docker pane had checked the project. A library frame shown read-only now says
  how to get the local copy.
- *Docker: Clear Container Python Packages* now says what it removed, e.g. "Removed the
  copied Python packages of web (53.5 MB)", instead of "… freed".
- Selected text, and with it the current Find match, was drawn white whatever the theme —
  hard to read in the light theme. Selected text now takes the theme's
  `selection_foreground` (dark in the light theme, white as before in the dark one; without
  it, the text keeps its syntax colours), and a selection in an editor without the focus
  uses the theme's `selection_inactive` colour. While you type in the find panel the
  current match keeps the focused selection colour.

## [0.1.1] - 2026-11-28

### Added
- Screenshots in the user guide, and a tool that regenerates them from a sample project.

### Fixed
- Menu shortcuts no longer end with a stray "·" in dark mode on Windows.
- Diff tabs keep their title (e.g. "a.py (diff)") after the editor restarts with unsaved tabs.
- Review-comment bubbles in the margin scale with the editor zoom.

## [0.1.0] - 2026-11-28

Initial public release.

### Added

- **Editing**: multiple selections and carets (add the next occurrence, select all
  occurrences, skip one, undo a selection step, carets above / below, column selection), line
  tools (duplicate, move, join, sort, comment), find and replace with regular expressions and
  capture groups, Find in Files with a results pane, encodings and line endings, a minimap.
  Hot exit: unsaved tabs, carets and undo history survive closing the editor.
- **Projects**: open folders in the side bar, several projects at once with instant
  switching, per-project settings in `.untitled/project.json`, Goto Anything (files, lines,
  symbols) and a command palette for everything the editor can do. Files changed on disk
  reload automatically, also on network drives and in WSL.
- **WSL**: projects inside a Linux distribution (`\\wsl.localhost\…`) work like local ones;
  git and the GitLab CLI run inside the distribution.
- **Language servers**: diagnostics, completion, hover, signature help, go to definition,
  references, rename, formatting, code actions and symbols. Python works out of the box with
  basedpyright and ruff (virtual environments, Django and MicroPython stubs); C and C++ with
  clangd.
- **Git**: change bars in the gutter, inline blame, file colours in the tree, a Changes pane
  to stage, unstage or discard per file, hunk or line, commit and amend, branches, fetch /
  pull / push and merge-conflict help.
- **Pull and merge requests**: review GitHub pull requests and GitLab merge requests in the
  editor (through `gh` / `glab`): list, create, check out and merge; diffs of the changed
  files; review comments next to the code, replies, suggestions, resolving threads, pending
  reviews and submitting them.
- **Debugger**: debug Python (debugpy) and C / C++ (lldb-dap) with breakpoints, conditions
  and logpoints, stepping, variables, watches, the call stack and a debug console; launch
  configurations in `.untitled/launch.json`, pytest and Django, attaching to a running
  process.
- **MicroPython**: connect a board over USB serial, a REPL pane, run the current file on the
  board, sync a project, edit files on the device, tracebacks linked to your files, board
  type stubs.
- **Markdown preview**: Edit / Preview tabs or side by side, with syntax highlighting and
  Mermaid diagrams.
- **Plugins**: install plugins from git repositories (pinned to a tag), update and remove
  them; a documented plugin API, with built-in plugins as examples.
- **Settings import**: bring preferences, per-syntax settings, key bindings and colour
  schemes over from Sublime Text, with a preview of every change and backups.
- **Settings and key bindings** in JSONC files that apply as soon as you save them, with
  per-syntax and per-project layers, and a generated reference of every command, key binding
  and setting.
- **Installers**: a Windows setup (per user, no administrator rights) and a portable zip, a
  Linux AppImage and a macOS .dmg. They come with Python, ruff, basedpyright (and Node.js),
  ripgrep and, on Windows, MinGit, so Python work needs nothing else installed.
- **Help**: the user guide inside the editor, and *Copy Version Info* in the About dialog for
  bug reports.

[Unreleased]: https://github.com/mstaniszczak/untitled3000/commits/main
