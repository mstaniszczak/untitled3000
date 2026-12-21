# Importing settings from other editors

Untitled 3000 can import settings from **Sublime Text**: preferences, key bindings and
colour schemes. Nothing is written before you have seen a **preview** of every change, and
nothing in Sublime Text is ever changed.

| Command | What it imports |
|---|---|
| **Preferences: Import from Sublime Text…** (`preferences.import_all`, also in the **Preferences** menu) | settings + per-syntax settings + the colour scheme they name + key bindings |
| **Preferences: Import Settings from Sublime Text…** (`preferences.import_settings`) | `Preferences.sublime-settings`, the per-syntax files and the colour scheme they name |
| **Preferences: Import Key Bindings from Sublime Text…** (`preferences.import_keymap`) | your user key bindings |
| **Preferences: Import Colour Scheme from Sublime Text…** (`preferences.import_color_scheme`, also in the **Preferences** menu) | one colour scheme of your choice, which becomes the active theme |

## Where Sublime's files are read from

- **Data folder** — `%APPDATA%\Sublime Text` (or `Sublime Text 3`); on Linux
  `~/.config/sublime-text`, on macOS `~/Library/Application Support/Sublime Text`. It holds
  `Packages\User` (your settings, key bindings, own colour schemes), unpacked packages and
  `Installed Packages\*.sublime-package` (from Package Control).
- **Program folder** — `C:\Program Files\Sublime Text` (`/opt/sublime_text`,
  `/Applications/Sublime Text.app/…`): its `Packages\*.sublime-package` hold the bundled
  colour schemes (Mariana, Monokai, Breakers, Celeste, Sixteen, and the legacy `.tmTheme`
  ones).
- Somewhere else (a portable install)? Set `import.source_data_dir` and
  `import.source_install_dir` in your settings ([reference](reference/settings.md#import)).
  A folder set there that does not exist counts as "not found" — the standard places are not searched then.

`.sublime-package` files are zip archives; they are read in place (nothing is extracted or
copied), in the background.

## The preview

The preview lists, for every file that will be written: its path, whether it is new or
merged into an existing file, and one line per change (`editor.font_size = 13 (yours: 11)
← font_size: 13`). Then everything that is **not imported, with the reason**, the values
that are **already in effect** (not written again — importing twice changes nothing) and
notes. **Import** writes the files, **Cancel** writes nothing. The text can be selected and
copied.

## What is written where

| What | Where | How |
|---|---|---|
| settings | `%APPDATA%\Untitled3000\settings.jsonc` | each value is set in place — your comments, order and other settings stay; new keys get a `// from Sublime: <key>` comment |
| per-syntax settings (`Python.sublime-settings` …) | `%APPDATA%\Untitled3000\syntax\<syntax>.jsonc` | the same |
| key bindings | `%APPDATA%\Untitled3000\keymap.jsonc` | appended after a `// --- imported from Sublime Text … ---` line (later entries win) |
| a colour scheme | `%APPDATA%\Untitled3000\themes\sublime-<name>.jsonc` | a new theme; `"theme"` in your settings is set to it |

Every existing file is **backed up next to itself** before it is changed:
`settings.jsonc.sublime-backup-20261128-153000`. If one of the files changes between the
preview and **Import** (you saved it meanwhile), nothing is written and you are asked to run
the import again. Settings, key bindings and the theme are reloaded right after the import.

A value that equals what is already in effect (your setting or our default) is not written.

## Settings

Sublime reads `Preferences.sublime-settings` and then `Preferences (Windows).sublime-settings`
(the latter wins); so does the import.

| Sublime | Untitled 3000 | Notes |
|---|---|---|
| `font_face` | `editor.font_face` | empty = Sublime's default font: not imported |
| `font_size` | `editor.font_size` | |
| `font_options` | `editor.technology` | only `gdi` / `directwrite` |
| `line_numbers` | `editor.line_numbers` | |
| `highlight_line` | `editor.highlight_line` | |
| `caret_style` | `editor.caret_blink_ms` | `"solid"` → `0` (no blinking); the other styles have no equivalent |
| `caret_extra_width` | `editor.caret_width` | 1 + extra width, 1 to 3 px |
| `draw_indent_guides` | `editor.indent_guides` | |
| `draw_white_space` | `editor.show_whitespace` | `"all"` → on; `"none"` / `"selection"` → off; other Sublime 4 options are skipped |
| `word_wrap` | `editor.word_wrap` | `"auto"` is skipped (our defaults wrap Markdown only — set it per syntax) |
| `rulers` | `editor.rulers` | columns only (Sublime 4 ruler styles are dropped) |
| `fold_buttons` | `editor.folding` | |
| `match_brackets` | `editor.match_brackets` | |
| `tab_size` | `editor.tab_size` | |
| `translate_tabs_to_spaces` | `editor.translate_tabs_to_spaces` | |
| `auto_indent` | `editor.auto_indent` | |
| `smart_indent` | `editor.smart_indent` | |
| `trim_trailing_white_space_on_save` | `editor.trim_trailing_whitespace_on_save` | `true`, `"all"`, `"not_on_caret"` → on |
| `ensure_newline_at_eof_on_save` | `editor.ensure_newline_at_eof_on_save` | |
| `default_encoding` | `files.default_encoding` | `UTF-8` and the `(Windows 125x)` / `(ISO 8859-x)` names |
| `fallback_encoding` | `files.fallback_encoding` | e.g. `Central European (Windows 1250)` → `cp1250` |
| `default_line_ending` | `files.default_eol` | `unix` / `windows`; `system` is skipped |
| `atomic_save` | `files.atomic_save` | |
| `hot_exit` | `session.hot_exit` | `"disabled"` / `false` → off |
| `mini_diff` | `git.gutter` | `"auto"` → on (the gutter compares with git) |
| `auto_complete` | `lsp.auto_complete` | completion pop-ups while typing come from language servers |
| `color_scheme` | `theme` | the scheme is converted into a theme (see below); `"auto"` uses `dark_color_scheme` |

Not imported, with a specific reason in the preview: `theme` (Sublime's UI theme — our
window follows the colour theme), `ignored_packages`, `folder_exclude_patterns` /
`file_exclude_patterns` (set `"exclude"` per project in `.untitled/project.json`),
`binary_file_patterns`, `index_files`, `close_deleted_files` (use **Tab: Close Tabs With
Deleted Files**), `always_show_minimap_viewport`, `show_encoding`, `show_line_endings`,
`scroll_past_end`, `hardware_acceleration`, `update_check`, `allow_git_home_dir`,
`bold_folder_labels`, `adaptive_dividers`, `spell_check`, `dictionary`,
`remember_open_files`, `show_git_status`, `git_diff_target`. Any other key is listed as
"no equivalent setting".

### Per-syntax settings

`Packages\User\<Syntax>.sublime-settings` goes to `syntax\<id>.jsonc` when the syntax is one
of ours: Python, JSON, Markdown (also MultiMarkdown), TOML, YAML, INI, HTML, XML, CSS (SCSS,
Sass, Less), JavaScript (also JavaScript (Babel), TypeScript, TypeScriptReact, JSX), C / C++
(Arduino; with the `cpp` pack installed), Shell (Bash, Shell-Unix-Generic), Batch File, PowerShell, SQL, Makefile, Diff, Dockerfile,
Git Ignore, Plain text. Other files in `Packages\User` (`LSP.sublime-settings`,
`Package Control.sublime-settings` …) belong to packages and are listed as skipped.
A `color_scheme` per syntax is not supported (our themes are global).

## Key bindings

`Packages\User\Default.sublime-keymap` and `Default (Windows).sublime-keymap` (on Linux
`Default (Linux)…`, on macOS `Default (OSX)…`) — only **your** bindings, not Sublime's
defaults (ours already follow Sublime's).

**Keys**: same names as ours; `keypad0`–`keypad9`, `keypad_enter`, `keypad_plus` …
become the main keys, `equals` → `=`, `primary` → `ctrl` (`super` on macOS), shifted
symbols become *shift + unshifted key* (`ctrl+?` → `ctrl+shift+/`, as our key handling sees
them). `break`, `clear`, `sysreq` and the browser keys are not supported.

**Commands** (the first matching row wins; arguments that change what a command does make
the binding skipped, e.g. `next_view` with `extend`):

| Sublime | Untitled 3000 |
|---|---|
| `show_overlay` with `overlay: command_palette` | `palette.show_commands` |
| `show_overlay` with `overlay: goto` (`text`: none / `@` / `:` / `#`), `goto_symbol_in_project` | `goto.anything` (with `initial`) |
| `new_file`, `prompt_open_file` / `prompt_open`, `save`, `prompt_save_as`, `save_all`, `close` / `close_file`, `close_all`, `reopen_last_file`, `exit` | `file.new`, `file.open`, `file.save`, `file.save_as`, `file.save_all`, `file.close`, `file.close_all`, `file.reopen_closed`, `app.exit` |
| `prompt_open_folder` / `prompt_add_folder`, `prompt_select_workspace` / `prompt_open_project_or_workspace` | `project.open_folder`, `project.switch` |
| `next_view` / `next_view_in_stack`, `prev_view` / `prev_view_in_stack`, `select_by_index`, `select_last_tab` | `view.next_tab`, `view.prev_tab` (tab order, not most recently used), `view.select_tab` |
| `toggle_full_screen`, `toggle_side_bar`, `toggle_minimap`, `focus_side_bar` | `view.toggle_fullscreen`, `view.toggle_sidebar`, `view.toggle_minimap`, `sidebar.focus` |
| `increase_font_size`, `decrease_font_size`, `reset_font_size` | `view.font_bigger`, `view.font_smaller`, `view.font_reset` |
| `set_layout` (1 group / 2 columns / 2 rows) | `view.unsplit_all` / `view.split_right` / `view.split_down` |
| `toggle_setting` for `word_wrap`, `line_numbers`, `draw_indent_guides` | `view.toggle_word_wrap`, `view.toggle_line_numbers`, `view.toggle_indent_guides` |
| `edit_settings` (Preferences / a keymap) | `preferences.open_user_settings` / `preferences.open_user_keymap` |
| `undo`, `redo` / `redo_or_repeat`, `cut`, `copy`, `paste`, `select_all` | `editor.undo`, `editor.redo`, `editor.cut`, `editor.copy`, `editor.paste`, `editor.select_all` |
| `find_all_under`, `find_under_expand`, `find_under_expand_skip`, `soft_undo`, `single_selection` | `editor.find_all_under`, `editor.add_next_occurrence`, `editor.skip_occurrence`, `editor.undo_selection`, `editor.single_selection` |
| `select_lines` (`forward: false` / `true`) | `editor.add_caret_above` / `editor.add_caret_below` |
| `toggle_comment` (`block: false` / `true`) | `editor.toggle_comment` / `editor.toggle_block_comment` |
| `indent`, `unindent`, `duplicate_line`, `join_lines`, `upper_case`, `lower_case`, `swap_line_up`, `swap_line_down`, `expand_selection` (`to: line`) | `editor.indent`, `editor.unindent`, `editor.duplicate_line`, `editor.join_lines`, `editor.upper_case`, `editor.lower_case`, `editor.move_line_up`, `editor.move_line_down`, `editor.expand_selection_to_line` |
| `run_macro_file` with `Delete Line` / `Add Line` / `Add Line Before` | `editor.delete_line` / `editor.insert_line_after` / `editor.insert_line_before` |
| `fold`, `unfold`, `unfold_all`, `fold_by_level` (`level: 1`) | `editor.fold`, `editor.unfold`, `editor.unfold_all`, `editor.fold_all` |
| `show_panel` with `find` / `incremental_find` / `replace` / `find_in_files`, `hide_panel` | `find.show`, `find.show_replace`, `find.in_files`, `find.close` |
| `find_next`, `find_prev`, `find_under`, `find_under_prev`, `next_result`, `prev_result` | `find.next`, `find.prev`, `find.find_under`, `find.find_under_prev`, `find.next_result`, `find.prev_result` |
| `goto_definition`, `goto_reference`, `auto_complete` | `lsp.goto_definition`, `lsp.find_references`, `lsp.complete` |
| LSP package: `lsp_symbol_definition`, `lsp_symbol_declaration`, `lsp_symbol_type_definition`, `lsp_symbol_implementation`, `lsp_symbol_references`, `lsp_symbol_rename`, `lsp_format_document`, `lsp_format_document_range`, `lsp_hover`, `lsp_code_actions`, `lsp_signature_help_show`, `lsp_restart_server` | the matching `lsp.*` command |
| `next_modification`, `prev_modification`, `revert_hunk` | `git.next_change`, `git.prev_change`, `git.discard_hunk` |

Bindings of editing commands get `editor_focus` (like our defaults), so text fields and
the file tree keep their own keys. A binding that is already in your keymap or in the
default keymap in exactly this form is not imported again; one that takes a key over from
another command says so in the preview (`replaces …`). Other commands (macros, snippets,
build systems, plugins' commands …) are listed as skipped.

**`context` → `when`**:

| Sublime context | `when` |
|---|---|
| `selection_empty` | `!has_selection` (`false` → `has_selection`) |
| `num_selections` `== 1` / `!= 1` / `> 1` | `!has_multiple_selections` / `has_multiple_selections` |
| `selector` with base scopes (`source.python`, `text.html.markdown`, `source.js, source.ts` …) | `syntax == 'python'` (several: `||`; `not_equal`: `!=` joined with `&&`) |
| `overlay_visible`, `overlay_has_focus` | `palette_visible` |
| `panel_visible`, `panel` = `find` / `replace` / `incremental_find` | `find_panel_visible` |
| `panel_has_focus` | `find_panel_focus` |
| `auto_complete_visible` | `completion_visible` |

A binding with any other context (`preceding_text`, `following_text`, `setting.*`, regex
operators, selectors inside a file such as `source.python string` …) is **skipped** — without
its condition it would fire where it should not.

## Colour schemes

Both formats are read: `.sublime-color-scheme` (Sublime 3.1+) and `.tmTheme` (TextMate,
XML). A scheme named in `color_scheme` is found by file name in any package, like Sublime
does; a scheme of the same name in `Packages\User` is merged over it (Sublime's way of
customising a scheme).

**Colours**: `#rgb`, `#rgba`, `#rrggbb`, `#rrggbbaa`, `rgb()`, `rgba()`, `hsl()`, `hsla()`,
CSS colour names, `var(name)` (scheme variables) and `color(<colour> <adjusters>)` with
`alpha()` / `a()`, `blend()`, `blenda()`, `lightness()` / `l()`, `saturation()` / `s()`.
Transparency is flattened over the background (our themes have no alpha). A Sublime 4
gradient (`"foreground": ["#a", "#b"]`) uses its first colour. `min-contrast()` and other
adjusters are ignored and reported.

**Globals** → theme `ui` colours:

| Sublime global | Theme `ui` key |
|---|---|
| `background`, `foreground`, `caret`, `selection`, `line_highlight`, `find_highlight`, `fold_marker` | the same names |
| `inactive_selection` | `selection_inactive` |
| `selection_foreground` | `selection_foreground` (left out when the scheme has none: selected text keeps its syntax colours, as in Sublime) |
| `gutter` | `gutter_background`, `fold_margin` |
| `gutter_foreground`, `gutter_foreground_highlight` | `gutter_foreground`, `gutter_active_foreground` |
| `invisibles` | `whitespace` |
| `guide`, `rulers` | `indent_guide`, `ruler` |
| `brackets_foreground` | `brace_match_fg` |
| `accent` | `palette_match`, `popup_match` |
| `line_diff_added`, `line_diff_modified`, `line_diff_deleted` | `git_added`, `git_modified`, `git_deleted` |

Every other colour of the theme (tabs, status bar, palette, pop-ups, gutter, selection
shades …) is derived from the scheme's background, foreground and selection, so light schemes
get light chrome. Colours with a meaning (errors and warnings, git status, the debugger)
keep the values of our default theme. Other globals (`selection_border`, `misspelling`,
`shadow`, `active_guide`, `highlight` …) are listed as not imported.

**Syntax colours**: each of our token styles takes the colours and font style that the
scheme gives a typical Sublime scope — the best matching rule per property, as in
Sublime:

| Our style | Sublime scope used |
|---|---|
| `comment`, `docstring` | `comment.line`, `comment.block.documentation` |
| `string`, `fstring`, `regex` | `string.quoted.double`, an interpolated string, `string.regexp` |
| `number` | `constant.numeric` |
| `keyword`, `keyword2`, `operator` | `keyword.control`, `storage.type`, `keyword.operator` |
| `builtin`, `class`, `function`, `decorator`, `identifier` | `support.function.builtin`, `entity.name.class`, `entity.name.function`, `variable.annotation`, a plain name |
| `tag`, `attribute` | `entity.name.tag`, `entity.other.attribute-name` (HTML) |
| `heading`, `emphasis`, `strong`, `link`, `code` | `markup.heading`, `markup.italic`, `markup.bold`, `markup.underline.link`, `markup.raw.inline` (Markdown) |
| `preprocessor` | `meta.preprocessor` (C++) |
| `invalid`, `inserted`, `deleted`, `changed` | `invalid.illegal`, `markup.inserted` / `deleted` / `changed` |

Font styles `bold`, `italic` and the underlines are kept; `glow` and the like are not.
Our lexers have fewer token kinds than Sublime's syntaxes, so a scheme looks close to, not
exactly like, Sublime.

The theme file (`themes\sublime-mariana.jsonc`, name "Mariana (Sublime)") is an ordinary
theme: edit it, or switch themes with `"theme"` in your settings. Importing the same scheme
again replaces it (the previous one is backed up).

## Limits

- Snippets, macros, build systems, projects (`.sublime-project`), the UI theme, packages
  and their settings are not imported.
- Mouse bindings (`.sublime-mousemap`) are not imported.
- Sublime's bundled schemes are converted on your computer from your Sublime installation;
  the editor does not ship them.
