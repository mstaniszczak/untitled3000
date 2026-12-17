# Language packs (plugin API 1.8.0)

> Plugin API **1.8.0** (editor 0.10.0). `api.VERSION` is `"1.8.0"`; a pack sets
> `"min_editor_version": "0.10.0"` (an older value is a manifest problem).

A **language pack** is a plugin whose `plugin.json` contributes languages: file detection,
syntax highlighting, language servers, debug adapters and formatters. All of it is **data
in the manifest**: the editor reads it at start (and when the pack is installed or enabled)
**without importing any Python code of the pack**. A pack may have no code at all.

Everything else about plugins (folder layout, installing, `requires`, settings, commands)
is the same as for any plugin: [Writing plugins](plugins.md).

Contents: [a minimal pack](#a-minimal-pack) · [manifest rules](#manifest-rules) ·
[`languages`](#contributeslanguages) · [`lexers`](#contributeslexers) ·
[tool commands](#tool-commands) · [`lsp_servers`](#contributeslsp_servers) ·
[`debuggers`](#contributesdebuggers) · [`formatters`](#contributesformatters) ·
[precedence](#precedence) · [lifecycle](#lifecycle) · [validation](#validation) ·
[not expressible](#not-expressible-in-180) · [reserved for later](#reserved-for-later) ·
[editor internals](#editor-internals)

## A minimal pack

A made-up language "Toy" (`.toy` files, `#` comments) with highlighting, a language server
and a formatter:

```
toy_lang/
  plugin.json
  server/toy-ls.js          (shipped with the pack, run on the editor's Node)
```

```jsonc
{
  "name": "toy_lang",
  "version": "1.0.0",
  "display_name": "Toy language",
  "description": "Toy files: highlighting, language server, formatter.",
  "min_editor_version": "0.10.0",
  // no "entry": a data-only pack
  "contributes": {
    "languages": [
      {
        "id": "toy",
        "name": "Toy",
        "extensions": ["toy"],
        "shebangs": ["toy"],
        "line_comment": "#",
        "brackets": [["(", ")"], ["[", "]"]],
        "word_chars": "$"
      }
    ],
    "lexers": [
      {
        "language": "toy",
        "lexer": "STC_LEX_PYTHON",
        "keywords": ["let fn if else return", "true false nil"],
        "styles": {
          "STC_P_DEFAULT": "default",
          "STC_P_COMMENTLINE": "comment",
          "STC_P_NUMBER": "number",
          "STC_P_STRING": "string",
          "STC_P_WORD": "keyword",
          "STC_P_WORD2": "builtin",
          "STC_P_OPERATOR": "operator"
        },
        "properties": { "fold": "1" }
      }
    ],
    "lsp_servers": [
      {
        "name": "toy_ls",
        "command": ["${node}", "${plugin_dir}/server/toy-ls.js", "--stdio"],
        "languages": ["toy"],
        "install_hint": "reinstall the Toy language pack (its server is missing)"
      }
    ],
    "formatters": [
      {
        "name": "toyfmt",
        "title": "toyfmt",
        "languages": ["toy"],
        "command": {
          "default": ["toyfmt", "--stdin-filepath", "${file}"],
          "project_dirs": ["tools/bin"]
        },
        "on_save": false,
        "install_hint": "install toyfmt: `cargo install toyfmt`"
      }
    ]
  }
}
```

## Manifest rules

- **`min_editor_version`** must be `"0.10.0"` or newer when the manifest has any of the
  keys on this page (else the manifest is refused: an older editor would load the pack and
  silently ignore its languages). Editors before 0.10.0 refuse such a pack at install with
  *"needs Untitled 3000 0.10.0 or newer"* — provided the manifest is otherwise valid for
  them (see `entry` below).
- **`entry` is optional from API 1.8.0.** Without it the plugin is *data-only*: it is never
  activated and must not declare `contributes.commands`, `activation` or `backends`
  (refused: there is no code to run them). `requires` / `env` are allowed (a private
  environment for the pack's tools, see [placeholders](#placeholders)). Note: an editor
  before 0.10.0 reports a manifest without `entry` as *`"entry": "" must look like
  "module:function"`*. A pack that wants older editors to show the clearer version message
  keeps a stub entry (`main.py` with `def activate(ctx): pass`).
- A pack may also have an `entry` and ordinary contributions (commands, settings, panes):
  the language contributions still work without activating it. `on_syntax:<id>` activation
  works for the pack's own language ids.
- Keys are snake_case like the rest of the manifest. **Unknown keys** inside the entries
  below are warnings (Plugins log), so a newer pack still loads in an older 1.8 editor;
  **wrong values** refuse the manifest, every problem reported at once.

Ids used below:

| Kind | Pattern | Scope |
|---|---|---|
| language id (`languages[].id`, `lexers[].language`, every `languages` list) | `^[a-z][a-z0-9_-]{0,63}$` | global (all packs + the editor) |
| server name (`lsp_servers[].name`) | same | global, the key of `lsp.servers.<name>` |
| debugger type (`debuggers[].type`) | same | global, the `"type"` of a launch configuration |
| formatter name (`formatters[].name`) | same | global, the key of `format.formatters.<name>` |

`plain` and `python` are never valid language ids of a pack: plain text and Python are
the editor's own (Python is the one language native to the editor). Python is protected
further: a pack may not claim Python's extensions (`py`, `pyw`, `pyi`) or file names
(`SConstruct`, `SConscript`), and no pack server may be named `basedpyright` or `ruff` or
list them in `replaces` — such a manifest is refused with a message saying so.

## `contributes.languages`

A list of language definitions. A language is what the status bar shows, what
**View: Set Syntax** offers, the key of per-syntax settings (`"syntax": {"toy": {…}}`,
`<config>/syntax/toy.jsonc`), the id servers / formatters / debuggers name, and the
`languageId` sent to language servers.

| Key | Required | Meaning |
|---|---|---|
| `id` | yes | the language id (see ids above) |
| `name` | yes | shown in the status bar and **View: Set Syntax** (non-empty) |
| `extensions` | no | file extensions **without** the dot, lower case (`["php", "phtml"]`); matching ignores case. An extension may have dots (`"blade.php"`, `"d.ts"`): the **longest** matching suffix wins |
| `filenames` | no | exact file names (`["Jenkinsfile"]`), case-sensitive |
| `patterns` | no | lower-case globs for names the above miss (`["*.php.dist", "dockerfile.*"]`), matched case-insensitively |
| `shebangs` | no | interpreter names matched on a `#!` first line: `["php"]` matches `#!/usr/bin/php`, `#!/usr/bin/env php` and `#!/usr/bin/env -S php -d x=1` (the program's file name, a version suffix like `php8.3` included). Used only when no file-name rule matched |
| `first_line_prefixes` | no | literal texts a file's first line starts with (`["<?php"]`, `["<?xml"]`), compared case-sensitively. Used only when no file-name rule and no shebang matched. No regular expressions anywhere in the manifest |
| `extends` | no | the id of a language this one is split off from (`"typescript"` extends `"javascript"`, `"scss"` extends `"css"`): for **per-syntax settings** (`syntax.<parent>` applies under the language's own), **language servers** (a server listing the parent serves it too) and the editor's tables keyed by language (e.g. which languages ignore indentation in the diff review), the parent counts when the language itself is not named. One level only; the parent may be the editor's or another pack's language, never `plain` |
| `lsp_ids` | no | extension → the `languageId` sent to language servers for such files (`{"tsx": "typescriptreact", "jsx": "javascriptreact"}`); other files are announced with the language id. The editor's JavaScript and C / C++ languages use the same mechanism (`ts` → `typescript` …, `c` → `c`). **A pack that replaces `javascript` or `cpp` replaces their `lsp_ids` too**: without its own, `.ts` / `.tsx` / `.jsx` files are announced as `javascript` and `.c` files as `cpp` to tsc / clangd — copy the editor's entries (`{"ts": "typescript", "mts": "typescript", "cts": "typescript", "tsx": "typescriptreact", "jsx": "javascriptreact"}`, `{"c": "c"}`) unless you mean to change them |
| `line_comment` | no | the line comment token (`"//"`); **Toggle Comment** uses it |
| `block_comment` | no | `["/*", "*/"]` (two non-empty strings) |
| `brackets` | no | pairs highlighted by `editor.match_brackets`; each pair one of `["(", ")"]`, `["[", "]"]`, `["{", "}"]`, `["<", ">"]` (what Scintilla can match). Default: the first three |
| `word_chars` | no | extra ASCII characters that belong to a word besides letters, digits and `_` (`"$"` for PHP variables, `"-"` for CSS): double-click selection, Ctrl+D, word search. Printable, no white space, no letters or digits. Default `""` |

Defining a language does not colour it: that is a [lexer](#contributeslexers). A language
without a lexer is shown as plain text with its name, comment tokens and settings.

## `contributes.lexers`

Syntax highlighting with one of Scintilla's built-in lexers. One entry per language.

| Key | Required | Meaning |
|---|---|---|
| `language` | yes | a language id: the pack's own, another pack's or one of the editor's (replacing its lexer, see [precedence](#precedence)) |
| `lexer` | yes | the name of a Scintilla lexer constant, `STC_LEX_*` (`"STC_LEX_CPP"`, `"STC_LEX_HTML"`, `"STC_LEX_PHPSCRIPT"`, `"STC_LEX_CSS"`). Checked against the editor's Scintilla when the pack loads: an unknown name refuses the manifest |
| `keywords` | no | list of strings, one per Scintilla keyword set (index 0 = `SetKeyWords(0, …)`); words separated by spaces; `""` leaves a set empty (to fill a later one). At most 9 sets |
| `styles` | no | `{"STC_*" style constant name: scope}`. Scopes are theme scopes: `default`, `comment`, `docstring`, `string`, `fstring`, `number`, `keyword`, `keyword2`, `builtin`, `operator`, `identifier`, `class`, `function`, `decorator`, `preprocessor`, `regex`, `tag`, `attribute`, `heading`, `strong`, `emphasis`, `link`, `code`, `inserted`, `deleted`, `changed`, `invalid`; a dotted scope (`string.heredoc`) falls back to its parent in themes that do not know it. A style constant this editor's Scintilla does not have is skipped with a warning (wxPython builds differ) |
| `properties` | no | Scintilla lexer properties, `{"fold": "1", "lexer.css.scss.language": "1"}` (string values) |

The lexer is applied to every tab of that language (also on a theme change). Scintilla has
no Twig / Blade / Vue lexers: a pack uses the closest one (`STC_LEX_HTML` covers HTML with
embedded PHP / JavaScript).

## Tool commands

Language servers, debug adapters and formatters are programs the editor starts. Their
`command` has the same shape everywhere:

```jsonc
"command": ["phpactor", "language-server"]          // one argv for every OS

"command": {                                        // per OS
  "windows": ["phpactor.bat", "language-server"],
  "default": ["phpactor", "language-server"],       // every OS without its own entry
  "project_dirs": ["vendor/bin"]                    // see "Finding the program"
}
```

- argv: a non-empty list of strings; OS keys `windows`, `macos`, `linux`, `default`. An OS
  with neither its own entry nor `default` does not have the tool: a server is not
  registered there, a debugger type reports *"not available on macOS"* when started, a
  formatter is skipped.
- `project_dirs`: folders **relative to the project** searched first for `argv[0]`
  (`"vendor/bin"`, `"node_modules/.bin"`) — **only in trusted folders**
  ([trusted folders](../user/settings.md#trusted-folders)); in an untrusted folder they are skipped as if
  absent. Absolute paths and `..` are refused.

### Placeholders

Substituted in every argv string when the editor reads the pack (except `${port}`, set
for each debug start, and the formatters' file variables, set for each run):

| Placeholder | Value |
|---|---|
| `${node}` | the Node.js bundled with an installed editor; running from source: `node` (looked up as below) |
| `${python}` | the Python bundled with an installed editor; running from source: the editor's own interpreter — for a pack script that needs only the standard library (no `requires`) |
| `${plugin_dir}` | the pack's folder (absolute) — for files the pack ships (`${plugin_dir}/server/out/main.js`) |
| `${plugin_python}` | the Python of the pack's **private environment** (needs `requires` and `"env": "plugin"`, else the manifest is refused) |
| `${plugin_bin}` | that environment's `Scripts` (Windows) / `bin` folder — console scripts of the packages in `requires` (`${plugin_bin}/pylsp`) |

Formatters also get `${file}`, `${fileDirname}`, `${fileBasename}` and
`${workspaceFolder}` in their arguments (see [formatters](#contributesformatters)), and
debuggers with `"transport": "tcp"` get `${port}` (see [debuggers](#contributesdebuggers)).
Any other
`${…}` refuses the manifest. While the pack's environment is still being created, tools
that use `${plugin_python}` / `${plugin_bin}` report *"the pack's Python environment is not
ready yet"* instead of starting.

### Finding the program

After substitution, `argv[0]`:

- **with a directory part** (`${plugin_dir}/bin/tool`, an absolute path) is used as it is
  (on Windows `.exe` / `.cmd` / `.bat` are tried as `PATHEXT` says). A **relative** path
  with a directory part (`bin/tool`) is refused at validation: write `${plugin_dir}/bin/tool`
  for a file of the pack, or use `project_dirs` for a program of the project;
- **a bare name** is looked up: `project_dirs` (trusted folders only), then what the editor
  does for language servers today — the project's `.venv` / `venv` and `node_modules/.bin`
  (trusted folders only), `PATH` (never the current folder), the programs bundled with an
  installed editor, the editor's own folder.

Not found → the tool's `install_hint` is shown (see each kind). A program is never looked
up on the GUI thread.

**Safety of the command line.** A program found as a `.cmd` / `.bat` file (the shims npm
and Composer put into `node_modules/.bin` and `vendor/bin`) runs through `cmd.exe`, which
reads its command line with its own rules: the editor quotes every argument for `cmd.exe`
(`&`, `|`, `^`, `%`, quotes) so a file named `a&calc&.php` stays one argument. A
substituted variable that makes up a whole argument (`${file}`, `${fileBasename}` …) must
not start with `-` (a file named `-x.php` would be read as an option): the run is refused
with a message — write `--stdin-filepath=${file}` or `./`-relative arguments where the tool
allows it.

## `contributes.lsp_servers`

Each entry is **a default for `lsp.servers.<name>`**: it sits in the settings between the
editor's own defaults and your `settings.jsonc` (layers `default → plugins → user →
project`), so a user changes or disables a pack's server exactly like a built-in one
(`"lsp": {"servers": {"phpactor": {"enabled": false}}}`, field by field).

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | the server's name = its `lsp.servers` key |
| `command` | yes | a [tool command](#tool-commands); the OS's argv becomes `lsp.servers.<name>.command` |
| `languages` | yes | language ids the server is started for (non-empty; ids of other packs or the editor allowed — an unknown id is a warning) |
| `settings` | no | its `workspace/configuration` tree (object) |
| `initialization_options` | no | any JSON value |
| `env` | no | `{"NAME": "value"}` added to the editor's environment |
| `disabled_features` | no | features not taken from it (the list in `lsp.servers` docs) |
| `enabled` | no | default `true` |
| `install_hint` | no | one line shown in the LSP status field and the **Language Servers** tab when the program is not found, instead of the generic advice: *"phpactor not found — install it with `composer global require phpactor/phpactor`"* |
| `replaces` | no | names of other servers (the editor's or another pack's) turned off while this pack is enabled — as `lsp.servers.<that>.enabled: false` in the pack layer, so the user can turn one back on |
| `trusted_only` | no | default **`true`**: never started for an untrusted folder (most servers read project configuration that can run code). `false` for a server that is safe on any folder |

A server with the **same name** as the editor's own (`typescript`) merges with it field by
field (it is a settings layer: `settings` / `env` objects merge key by key). For a real
replacement give your server **its own name** and list the editor's in `replaces`.

**Trust.** For a pack's server, `lsp.servers.<name>.command`, `.env`, `.settings` and
`.initialization_options` are *machine settings*: a project's `.untitled/project.json`
sets them only in a trusted folder — an untrusted project cannot steer a pack's server.

The language id a server is told (`languageId`) is the file's language id, or the
language's [`lsp_ids`](#contributeslanguages) entry for the file's extension. A server
listing a language also serves the languages that [`extends`](#contributeslanguages) it.

A user's partial `lsp.servers.<name>` entry for a pack's server (e.g. only `"enabled":
false`) is not an error while that pack is disabled: the entry is incomplete without the
pack and is ignored quietly.

The order of servers (priority for single-answer requests such as hover) is: the editor's
own, then the packs' in [pack order](#precedence). Enabling / disabling a pack changes the
settings layer: servers start and stop for open projects at once (the same path as editing
`lsp.servers` in your settings).

## `contributes.debuggers`

A debug adapter is a **process the editor starts** and speaks DAP with: over its stdin /
stdout (`"transport": "stdio"`, the default) or over TCP (`"transport": "tcp"`, for
adapters that only listen on a port). For TCP, at **every start** the editor picks a free
port on `127.0.0.1`, substitutes it for `${port}` in the command, starts the process and
connects to it, retrying while it starts up — but only while that process is alive (it
exiting ends the attempt with its output; **Debug: Stop** ends it at once). Either way the
process belongs to the session and is stopped with it.

- **Folder.** The adapter runs in the project folder (without a project: the editor's
  own folder); what the debuggee runs in is the adapter's business (most take a `cwd`
  argument from the configuration).
- **Trust.** Debuggers have no `trusted_only`: every debug start already passes the
  editor's folder-trust gate (in an untrusted folder the editor asks to trust it before a
  session starts), for pack types like for the editor's own.
- **The `tcp` port.** The editor binds port 0 on `127.0.0.1`, reads the free port the
  system gave and closes it again before the adapter starts: another program could take it
  in that short moment (the start then fails with the adapter's output; start again).
  `${port}` exists only in the pack's `command`: a user's `launch.json` cannot use it.
- **`project_dirs` are not searched for debuggers in 1.8.0** (a warning when the manifest
  is read): the adapter program is looked up on `PATH` and in the editor's bundle. Use
  `${plugin_dir}` / `${plugin_bin}` or a program on `PATH`.
- The type `python` is the editor's own debugger and cannot be taken by a pack (a manifest
  problem); `lldb-dap` and `gdb` can be replaced.

| Key | Required | Meaning |
|---|---|---|
| `type` | yes | the launch configuration `"type"` it serves |
| `label` | yes | shown in the configuration picker and errors ("PHP (Xdebug)") |
| `command` | yes | a [tool command](#tool-commands) starting the adapter; with `"transport": "tcp"` it must contain `${port}` |
| `transport` | no | `"stdio"` (default) or `"tcp"` |
| `languages` | no | language ids whose tabs get the breakpoint margin and whose files offer its templates |
| `adapter_id` | no | sent as `initialize.adapterID` (default: `type`) |
| `launch_templates` | no | launch configurations offered to the user (below) |
| `inputs` | no | `launch.json`-style `[{"id", "description", "default"}]` for `${input:ID}` in the templates |
| `default_arguments` | no | `{"launch": {…}, "attach": {…}}`: arguments sent when the configuration does not set that key (default path mappings go here, in the adapter's own format: `{"attach": {"pathMappings": {"/var/www/html": "${workspaceFolder}"}}}`) |
| `install_hint` | no | shown when the adapter program is not found (one line, at most 200 characters, like every `install_hint`) |

**What the editor sends** for a configuration of a pack's type — the VS Code model, no
interpretation of adapter options:

1. `${…}` variables are substituted in every string of the configuration **and of
   `default_arguments`** (`${workspaceFolder}`, `${file}`, `${input:ID}` … as in
   [launch.json](debugger.md#launchjson); not `${config:…}`); inputs are asked first;
2. the `request` (`launch` default, or `attach`) is sent with **every key of the
   configuration** as its arguments — `name`, `type`, `request` included — except the
   editor's own keys (`build`, `docker`), plus `default_arguments[request]` for keys the
   configuration lacks, plus `"noDebug": true` for **Debug: Run Without Debugging**;
3. keys the editor interprets for its built-in Python debugger (`program`, `module`,
   `python`, `args`, `cwd`, `env`, `connect`, `host`, `port` …) are **not** interpreted for
   a pack's type: they go to the adapter as written. `launch.json` checks only `name`,
   `type`, `request` and `build` of such a configuration.

**Templates** (`launch_templates`): `launch.json` configurations (`name` required; `type`
defaults to the debugger's; `request` to `launch`). They are offered:

- in **Debug: Select and Start Configuration…** when the project has no `launch.json` and
  the active tab's language is one of the debugger's `languages` (after the built-in
  Python ones);
- in the new file **Debug: Open launch.json** creates, under the same condition.

A running session whose pack is disabled or uninstalled is stopped first. **Child
sessions** (the adapter's `startDebugging` reverse request, used e.g. by js-debug for Node
processes) are not supported in 1.8.0: the request is refused.

## `contributes.formatters`

An external tool that formats a file's text: by default it reads the text on **stdin** and
writes the formatted text on **stdout** (`"mode": "stdin"`); a tool that can only format a
file in place uses `"mode": "temp_file"`. Like servers, each entry is **a default for `format.formatters.<name>`**
(layers `default → plugins → user → project`): a user turns one off, or its on-save run, in
their settings.

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | its `format.formatters` key |
| `title` | no | shown in the picker and messages (default: `name`) |
| `languages` | yes | language ids it formats (non-empty) |
| `command` | yes | a [tool command](#tool-commands); arguments may use `${file}` (the path being saved / formatted), `${fileDirname}`, `${fileBasename}`, `${workspaceFolder}` (the project folder, else the file's folder) |
| `mode` | no | `"stdin"` (default): text on stdin, the whole new text on stdout. `"temp_file"`: the editor writes the text to a temporary copy in its own temporary folder (same file name), `${file}` is that copy, the tool changes it in place, the editor reads it back and deletes it (stdout is ignored) |
| `exit_codes` | no | the exit codes that mean success (default `[0]`); some tools report "changed" with another code |
| `cwd` | no | `"project"` (default: the project folder, else the file's folder) or `"file"` (the file's folder) |
| `env` | no | `{"NAME": "value"}` added to the editor's environment |
| `on_save` | no | runs when a file of its languages is saved (default `false`) |
| `order` | no | its place among the [save participants](plugins.md#save-participants-api-110) (default `100`; the pack's name in `plugins.save_order` puts it first like a plugin) |
| `timeout_ms` | no | default `plugins.save_participant_timeout_ms` |
| `enabled` | no | default `true` |
| `install_hint` | no | shown when the program is not found |
| `trusted_only` | no | default **`true`**: not run for files of an untrusted folder (formatters read project configuration that may be code: `prettier.config.js`, `.php-cs-fixer.php`) |

The run: the buffer's text in UTF-8 (on stdin, or in the temporary copy); an exit code
from `exit_codes` and the result (stdout, or the copy) = **the whole new text** (UTF-8).
Another exit code, a result that is not UTF-8, or an **empty result for a non-empty file**
is a failure (the text is left alone; the status bar shows the first line of stderr). The
result goes through the save-participant path: line endings converted to the file's,
applied as one minimal undo step, the user's typing meanwhile wins. A timeout kills the
process. A missing program on save is reported once per session in the status bar, never
blocks the save.

Commands and settings (editor 0.10.0):

- **Format: Format File** (`format.format_file`, argument `formatter`: a name) — runs the
  enabled formatters for the tab's language: one → runs it; several → a picker; none → a
  message (the language server's formatting stays **LSP: Format Document**).
- `format.on_save` (default `true`; also per syntax): `false` = no formatter runs on save.
- `format.formatters` (default `{}`): the formatters by name, merged with the packs' field
  by field — the same fields as above except `install_hint` and `project_dirs`.
  `trusted_only` defaults to `true` for your own formatters too. `command`, `env`,
  `trusted_only`, `enabled`, `on_save`, `languages`, `mode` and `cwd` of
  `format.formatters.*` are machine settings (a project's value applies only in a trusted
  folder): an untrusted project cannot switch a formatter on or point it at other files.
  `format.on_save` itself is an ordinary setting.

## Precedence

**Pack order**: the plugins listed in the setting `plugins.pack_order` first, in that
order; then the others by plugin name (`a` before `b`), the same on every machine.

| Situation | Result |
|---|---|
| A pack's language / lexer / debugger type has the **id of the editor's own** (`javascript`, `css`; never `plain` / `python`) | the pack's **replaces** the editor's while the pack is installed and enabled; disabling or uninstalling it brings the editor's back. Each kind on its own: a pack that replaces only the `javascript` *lexer* keeps the editor's language definition, and the other way round |
| A pack's server has the name of the editor's own (`typescript`) | the pack's entry is that server's default, field by field (it is a settings layer): objects (`settings`, `env`) merge key by key with the editor's. For a real replacement use your own name and `replaces` |
| **Two packs** claim the same language id, lexer language, server name, debugger type or formatter name | the first in pack order wins; the other one's entry is skipped and both packs show a **conflict note** in **Plugins: Manage Installed Plugins** and the Plugins log. The losing pack stays enabled with the rest of its contributions |
| Two languages (pack / pack or pack / editor) claim the **same extension, file name or pattern** | not an error: detection decides (below); packs before the editor, then pack order. A note is logged when two packs claim the same one |
| The user's `files.associations` | always win (a glob → language id; an id no enabled pack or the editor knows is ignored) |
| The user's `lsp.servers.*`, `format.*`, `launch.json` | always win over a pack |

**File detection** (first rule that matches):

1. `files.associations`;
2. exact `filenames` — packs (in pack order), then the editor's;
3. `extensions`, longest suffix first (`a.blade.php` tries `blade.php` before `php`) —
   at each length packs, then the editor's;
4. `patterns` — packs, then the editor's;
5. `shebangs`, then `first_line_prefixes` — packs, then the editor's (only when the text is
   known: opening a file);
6. plain text.

## Lifecycle

- **Start**: `PluginHost.start()` already reads every enabled plugin's manifest before the
  window is built; the language contributions are registered there, so the restored
  session's tabs are detected and coloured with the packs in place. Nothing is imported.
  Cost: reading a manifest is part of the cold start (budget 1.5 s, `bench/startup.py`):
  a manifest is read as plain JSON first (a 210 KB pack manifest with two lexers of 3000
  keywords each: well under a millisecond) and only one with comments or trailing commas
  goes through the slower JSONC reader (~7 ms for the same file).
- **Install, enable** (no restart): the pack's contributions are registered; every open
  tab whose language came from detection (its language is what detection gave before) or
  whose language id is unknown is detected again; tabs whose language changed are restyled
  and re-announced to the language servers (close + open with the new id); `lsp.servers` /
  `format.formatters` layers change, so servers start for open files of the new languages.
- **Disable, uninstall** (no restart): everything the pack registered is disposed; the same
  re-detection runs (tabs of its languages go back to the editor's language of that id, or
  to whatever detection finds now, or plain text); its servers stop, its debug session is
  stopped; uninstall and update wait up to 5 s for its processes (servers, adapters,
  formatters) to end before the folder is removed or replaced (a program of the pack may
  hold files open on Windows) — language servers in every open project, debug sessions,
  formatter runs —, the window keeps working meanwhile. A server's stop always ends by
  killing its process tree, a debug session is asked to stop; what is still running after
  5 s is named in the Plugins log and the folder is touched anyway. A removal that fails
  loads the pack again, as before.
- Lookups from other threads (detection in workers, the LSP manager's loop) read an
  immutable snapshot of each registry, swapped whole on every change.
- **Update**: a pack that starts programs is turned off first (its contributions
  unregistered, its processes waited for as above), then the new version is swapped in
  and registered; when the update does not happen (an error, a question answered *no*)
  the old version is turned on again. A pack without programs is updated like any
  plugin. Re-detection as above.
- **Set Syntax wins**: a tab whose language the user picked with **View: Set Syntax** (its
  language differs from what detection gave) keeps it — unless that language disappears.
- **Sessions** store the tab's language id and whether the user picked it (**View: Set
  Syntax**). A restored tab is detected again unless the user picked its language (and that
  language still exists), so a pack installed or removed meanwhile takes effect; sessions
  written before 0.10.0 have no such mark: their tabs are detected once.
- **Environment**: a pack with `requires` is usable for languages and lexers at once; its
  tools that use `${plugin_python}` / `${plugin_bin}` work once the environment is ready
  (the host reloads the pack then, as for any plugin).
- Nothing in API 1.8.0 needs a restart.
- A pack's extensions are **not** registered with the operating system (file
  associations of the installer); only the editor's own are.

## Validation

Strict, with every problem at once, written as JSON (`lexers[0]: "lexer": "STC_LEX_TOY" is
not a lexer of this editor's Scintilla`, `languages[1]: "extensions": ".php" — write
extensions without the dot`). Problems refuse the manifest: the plugin shows as *invalid*
in **Plugins: Manage Installed Plugins** with the message, the Plugins log has it, and an
install stops with it — exactly like other manifest errors. Within one pack: the same
language id, server name, debugger type or formatter name twice, two lexers for one
language, two languages claiming one extension / file name are problems.

The pure checks live in `core/` (no wx) and are covered by JSON test vectors under
`tests/vectors/language_packs/`: `parse.json` (valid and invalid manifests with the
expected messages), `detect.json` (file detection with packs registered),
`precedence.json` (owners and conflicts by pack order) and `placeholders.json` (tool
command substitution). The only check needing wx — whether a `STC_LEX_*` / style constant
exists — is not in the pure parser: the plugin host runs it when it reads the manifest
(`ui/plugins/languages.check`), so an unknown lexer makes the plugin *invalid* exactly like
a parser problem.

**Limits** (each a manifest problem when exceeded):

| What | Limit |
|---|---|
| ids (`id`, `extends`, server names, debugger types, formatter names) | `[a-z][a-z0-9_-]*`, at most 64 characters |
| `patterns` | lower-case file name globs (no `/` or `\`), at most 128 characters each |
| `first_line_prefixes` | one line, non-empty, at most 128 characters each |
| `shebangs` | program names `[A-Za-z0-9_.+-]`, 1 to 64 characters (`php`, `python3`, `node`) |
| `lsp_ids` values | `[A-Za-z][A-Za-z0-9_.+-]*`, at most 64 characters (`typescriptreact`) |
| `word_chars` | printable ASCII except letters and digits (`_` is accepted, though it is a word character anyway) |
| `install_hint` | one line, at most 200 characters |
| `lexers[].keywords` | at most 9 sets |

A plugin without `entry` (data only) gets **warnings**, not problems, when it contributes
nothing at all (*"the plugin does nothing"* — often a misspelt `"entry"`), when it declares
panes, tree views, tree context menus, `"web"` or `"permissions"` (they need code), and
when its keymap or menu names a command of its own (it has no code to provide it).

## Not expressible in 1.8.0

- servers and adapters that run **inside WSL or a Docker container** (the editor's own
  Python debugging in containers is separate);
- `${config:…}` (settings) in adapter arguments;
- child debug sessions (`startDebugging`), see [debuggers](#contributesdebuggers);
- a debugger's `project_dirs`: the debug service does not know whether the folder is
  trusted yet, so an adapter's program is looked up as for an untrusted folder (`PATH`,
  the editor's bundle) — servers and formatters use `project_dirs` in trusted folders.

## Reserved for later

Names taken now so packs and editors agree later; an API 1.8.0 editor ignores them with a
warning:

- **Python hooks** of a pack for what data cannot say: adjusting a server's command and
  options from settings and the project, environment fixes for an adapter, extra LSP
  requests and commands. They will be a `hooks` object in an `lsp_servers` / `debuggers`
  entry naming `"module:function"` of the pack's code (so such a pack has an `entry`),
  called by the editor at fixed points: before a server starts (command, settings,
  initialization options), before an adapter starts (environment, arguments).
- **Pack dependencies**: top-level `requires_packs` / `recommends_packs` (lists of plugin
  names); offering a pack for a file no pack handles.
- `contributes.snippets`, `contributes.run_configs`, `languages[].indentation`
  (indent / dedent patterns).

## Editor internals

- **Parsing** — `core/plugin_manifest.py` (manifests are read with `jsonc.load(…,
  json_first=True)`: plain `json.loads` first, the JSONC reader only when that fails) calls
  `core/language_packs.py` (`parse_pack`: shapes, checks and messages, the `LanguagePack`
  dataclasses; `substitute_tool` / `fill_run_variables` for placeholders;
  `parse_formatter_setting` for `format.formatters` entries; `pack_rank` for pack order).
  Test vectors: `tests/vectors/language_packs/{parse,detect,precedence,placeholders}.json`.
- **Registries** with an owner per entry and a rank (`plugins.pack_order`, then the
  plugin name): languages in `core/syntax.py` (`SyntaxRegistry`, `REGISTRY`; detection,
  `family()` for `extends`, `wire_syntax()` / `SyntaxDef.lsp_id()` for `lsp_ids`),
  everything else in `core/owned_registry.py` instances — lexers
  (`ui/editor/lexers.PACK_LEXERS`), servers / debuggers / formatters
  (`core/pack_tools.py`: `PACK_SERVERS`, `PACK_DEBUGGERS`, `PACK_FORMATTERS` with the
  pack's `ToolPaths`). Each keeps an immutable snapshot swapped whole on a change, so
  worker threads read it without locks; every registration is a `Disposable` in the
  plugin record's contributions.
- **Plugin host** — `ui/plugins/languages.py` (`host.languages`): the wx-only lexer checks
  when a manifest is read, registration while a plugin contributes, the `lsp.servers` /
  `format.formatters` entries of the `plugins` settings layer (with the per-pack machine
  keys), conflict notes (`PluginRecord.notes`, the Plugins log), re-detection of open tabs,
  and `quiesce()` (R7: waiting for a pack's processes before uninstall / update,
  `ui/plugins/manager.py`).
- **Language servers** — `services/lsp/servers.py` (`wire_language_id`, `handles` /
  `serves_syntax` with `extends`, `resolve_command(project_dirs=…)`), the manager reads
  `pack_tools.server_meta` for `install_hint` / `trusted_only` and offers
  `wait_stopped()`.
- **Debuggers** — `core/launch.py` (the raw configuration path of a pack's type:
  `LaunchConfig.raw`, `pack_templates`, `default_configs(root, language)`,
  `starter_text(root, language)`), `services/dap/packs.py` (`PackAdapter`, `free_port`),
  `services/dap/adapters.py` (`AdapterServer`: a spawned TCP adapter; `get_adapter` /
  `known_types` include the packs'), `services/dap/client.py` + `services/rpc/transport.py`
  (`spawn_server`: stderr drained, connect only while the process lives). The breakpoint
  margin asks `pack_debuggers_for(syntax)` (`ui/debug/bridge.py`).
- **Formatters** — `services/formatting.py` (`run_formatter`: stdin / temp_file,
  exit codes, timeouts), `ui/plugins/formatters.py` (`host.formatters`: which formatters a
  language gets, the on-save save participants, *Format: Format File*),
  `ui/commands/format_cmds.py`.
- **Batch files** — `services/process.spawn` runs a `.cmd` / `.bat` program through
  `cmd.exe` with `batch_line()` (`core/cmd_quote.py` for every non-plain argument) for
  every process the editor starts.
- **Per-syntax settings** — `core/settings.Settings._chain` reads the parent's section of a
  language that `extends` another below its own.
- **Sessions** — `ViewState.syntax_chosen` (`core/session.py`), `restored_syntax()`
  (`ui/workspace.py`).
