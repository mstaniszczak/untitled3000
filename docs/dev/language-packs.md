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
[Python hooks](#python-hooks) · [language server requests](#language-server-requests-ctxlsp) ·
[settings and commands of a pack](#settings-and-commands-of-a-pack) ·
[pack dependencies](#pack-dependencies) · [offering a pack](#offering-a-pack) ·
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
| `diff_ignores_indentation` | no | `true`: leading whitespace is layout only in this language (C-like languages, JSON, CSS), so the review's cosmetic-change check may ignore re-indented lines; `false`: indentation matters (YAML, Python-like). Not given: the language it `extends` decides, else indentation matters |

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

The batch file's own path is made absolute against the child's cwd and written bare with every character outside a small safe set (letters, digits, `_-.:\/~+@#$'[]{}`; not non-ASCII letters) escaped by `^`, including every Unicode space (cmd splits words on U+00A0, U+3000 … too); `process.spawn` goes through `create_subprocess_shell` (`cmd /c`), so unlike the terminal it cannot add `/d /v:off`: a `!` is text unless the machine enables delayed expansion by default
(`cmd_program`), never in quotes: the batch file reads the path back as `%0` / `%~dp0`, so a
folder such as `100% (x)` must arrive unchanged. A folder name with `&`, `^`, `|`, `<` or
`>` first goes by its **8.3 short path** (`platform/winshort.short_path`, passed in as a
resolver so `core/` stays pure) — that helps only when the unsafe character falls beyond the
first six characters of its name or the name is not valid 8.3 (`&` and `^` are legal in 8.3
names: `Tom & Jerry` is `TOM&JE~1`); without a usable short path it is **refused** (`BatchFolderError`; the language-server manager does not retry it). A shim started by its short path sees the **short** folder in `%~dp0` with a readable error (`ValueError` from `batch_line`, shown by the
caller): every npm shim does `SET dp0=%~dp0`, so `cmd.exe` would parse the folder name a
second time inside the batch file and run `a&calc&b` as commands — nothing in our command
line can prevent that.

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
| `hooks` | no | Python functions of the pack called before the server starts (its command, settings, initialization options, environment, extra folders to find its program in): [Python hooks](#python-hooks) |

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
- **`project_dirs`** are searched for the adapter program like for servers and formatters:
  only in a trusted folder. A debug session starts only after the folder-trust gate, and
  the start passes the folder's trust (as it is after that gate) to the debug service, so
  in practice a project's adapter is found whenever a session starts in a project; without
  a project they are not searched.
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
| `project_markers` | no | file names or globs **relative to the project** (`["CMakeLists.txt", "meson.build", "src/*.cpp"]`): when the project has one of them, the templates are offered whatever the active tab is (see Templates below). At most 32, each at most 128 characters, `/` separated, no `..`, no absolute paths; `*` / `?` match within one folder only; case is ignored on Windows. Checked with a bounded number of `stat` / `iterdir` calls, never on the GUI thread |
| `starter_file` | no | a JSONC file of the pack (relative path, at most 64 KB, UTF-8) with the configurations a **new** `launch.json` gets instead of the templates — comments and commented examples kept as written; `${value:NAME}` is filled by the [`templates` hook](#the-templates-hook) |
| `can_pause` | no | `false` for an adapter that cannot interrupt a running program (Xdebug): *Debug: Pause* is unavailable for sessions of this type: the menu item and the Call Stack button are greyed out (the button's tooltip gives the reason), the palette hides the command, and F6 shows the reason in the status bar. Default `true`. Plugin API 1.10.0: an older editor warns about the unknown key and keeps the button enabled, so the pack still works there |
| `hooks` | no | Python functions of the pack called when the adapter starts and when its templates are offered: [Python hooks](#python-hooks) |

**What the editor sends** for a configuration of a pack's type — the VS Code model, no
interpretation of adapter options:

1. `${…}` variables are substituted in every string of the configuration **and of
   `default_arguments`** (`${workspaceFolder}`, `${file}`, `${input:ID}` … as in
   [launch.json](debugger.md#launchjson); not `${config:…}`); inputs are asked first;
2. the `request` (`launch` default, or `attach`) is sent with **every key of the
   configuration** as its arguments — `name`, `type`, `request` included — except the
   editor's own key `build` (a `docker` block is refused: the program runs locally), plus `default_arguments[request]` for keys the
   configuration lacks, plus `"noDebug": true` for **Debug: Run Without Debugging**;
3. keys the editor interprets for its built-in Python debugger (`program`, `module`,
   `python`, `args`, `cwd`, `env`, `connect`, `host`, `port` …) are **not** interpreted for
   a pack's type: they go to the adapter as written. `launch.json` checks only `name`,
   `type`, `request` and `build` of such a configuration. One exception: the `build` step
   runs in the configuration's `cwd` with its `env`, so with a `build` these two must be a
   string and an object of strings (`null` removes a variable); the adapter still gets them.

**Templates** (`launch_templates`): `launch.json` configurations (`name` required; `type`
defaults to the debugger's; `request` to `launch`). They are offered:

- in **Debug: Select and Start Configuration…** when the project has no `launch.json` and
  the active tab's language is one of the debugger's `languages`, or the project has one of
  its `project_markers` — **before** the editor's built-in Python ones (the project's own
  language first: a CMake project gets its C / C++ configurations on top);
- in the new file **Debug: Open launch.json** creates, under the same condition and in the
  same order.

The debugger's [`templates` hook](#the-templates-hook) can compute them for the project:
configurations with concrete strings (e.g. the program the project most likely builds), the
inputs' defaults, and the values a `starter_file` uses.

**Starter file** (`starter_file`): a new `launch.json` gets the file's text (a fragment of
the `configurations` list: objects separated by commas, comments allowed) as written,
instead of the templates as plain JSON; `${value:NAME}` in it is the templates hook's value
`NAME`, escaped for a JSON string (empty without one). The file is read once (re-read when
it changes). Its shape is checked when the manifest is read — a missing, too large or
non-UTF-8 file, or one that is not configurations (objects) separated by commas, refuses
the manifest; the last configuration may end without a comma (the editor adds one). If the
file changes into a bad one later, the templates are used.

```jsonc
// starter.jsonc
    {
      "name": "Demo: Launch",
      "type": "demo-dbg",
      "request": "launch",
      "program": "${workspaceFolder}/${value:program}",
    },
    // {
    //   "name": "Demo: attach to a board",
    //   "type": "demo-dbg",
    //   "request": "attach",
    // },
```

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

## Python hooks

A pack that wants an **outline** of its own (visibility, signatures), a project-wide
definition search without a server, or the editor's file index needs no hook: its code
registers `ctx.outline_provider`, `ctx.definition_provider(..., fallback=True)` and reads
`ctx.project_files()` (Plugin API 1.9.0, [details](plugins.md#outline-providers-project-files-and-fallback-definitions-api-190)).

What the data above cannot say — a server option taken from the pack's settings, a
`--compile-commands-dir` found in the project's build trees, a folder put on a debug
adapter's `PATH` because of the DLL its program needs, an argument converted before the
adapter sees it, the program a project most likely builds — a pack says in **Python
functions** the editor calls at fixed points. A pack with hooks has an `entry` (hooks are
its code); the hook code, like every plugin's, imports only the standard library and
`untitled3000.api`.

```jsonc
{
  "name": "demo_lang",
  "entry": "main:activate",
  "min_editor_version": "0.10.0",
  "contributes": {
    "settings": {
      "server.path": {"default": "", "scope": "machine",
                      "description": "demo-ls executable; empty = PATH"}
    },
    "lsp_servers": [{
      "name": "demo_ls", "command": ["demo-ls", "--stdio"], "languages": ["demo"],
      "hooks": {"start": "hooks:server_start"}
    }],
    "debuggers": [{
      "type": "demo-dbg", "label": "Demo", "command": ["demo-dap"], "languages": ["demo"],
      "project_markers": ["demo.toml"],
      "inputs": [{"id": "program", "description": "Program to debug", "default": ""}],
      "launch_templates": [{"name": "Demo: Launch", "program": "${input:program}"}],
      "hooks": {"start": "hooks:adapter_start", "templates": "hooks:templates"}
    }]
  }
}
```

```python
# hooks.py — runs in a worker thread: no ctx, no GUI calls (see "Threading" below)
from pathlib import Path
from untitled3000 import api

def server_start(start: api.ServerStart) -> api.ServerLaunch | None:
    command = list(start.command)
    if start.pack_settings.get("server.path"):
        command[0] = start.pack_settings["server.path"]
    build = start.root / "build"
    if (build / "demo.db").is_file():
        command.append(f"--db={build / 'demo.db'}")
    return start.launch(command=command, search_dirs=[Path.home() / ".demo" / "bin"])

def adapter_start(start: api.AdapterStart) -> api.AdapterLaunch | None:
    args = dict(start.arguments)
    if not args.get("program"):
        raise api.HookError('needs "program" (the executable to debug)')
    args.setdefault("stopOnEntry", start.stop_on_entry)
    return start.launch(arguments=args, env={"DEMO_DEBUG": "1"})

def templates(query: api.TemplatesQuery) -> api.Templates | None:
    newest = max((query.root / "build").glob("*.exe"), default=None,
                 key=lambda p: p.stat().st_mtime) if query.root else None
    if newest is None:
        return None
    program = newest.relative_to(query.root).as_posix()
    return api.Templates(
        configurations=[{"name": "Demo: Launch", "program": f"${{workspaceFolder}}/{program}"}],
        inputs={"program": program}, values={"program": program})
```

### Declaring hooks

`hooks` is an object in an `lsp_servers` or `debuggers` entry; each value is
`"module:function"` like `entry` (a module of the pack folder: `hooks` → `hooks.py`,
dotted `pkg.mod` allowed).

| Entry | Key | Called | Receives → returns |
|---|---|---|---|
| `lsp_servers[]` | `start` | before the server process starts (every start: the first, after a crash, after a settings or trust change) | [`ServerStart`](#the-server-start-hook) → `ServerLaunch` or `None` |
| `debuggers[]` | `start` | before the adapter process starts (every debug start, restarts too) | [`AdapterStart`](#the-adapter-start-hook) → `AdapterLaunch` or `None` |
| `debuggers[]` | `templates` | when the debugger's templates are offered (picker without `launch.json`, a new `launch.json`) | [`TemplatesQuery`](#the-templates-hook) → `Templates` or `None` |

Manifest rules: a `hooks` value that is not `"module:function"`, or `hooks` in a pack
without `entry`, refuse the manifest (*`lsp_servers[0]: "hooks" needs the pack's code: add
"entry"`*); an unknown key in `hooks` is a warning (a newer pack in an older 1.8 editor);
`formatters[].hooks` is reserved (a warning). Whether the module and function exist is
checked when the pack is activated (below), not when the manifest is read (nothing is
imported then).

### Loading

Hooks are functions of the pack's activated code: the editor **activates the pack** (its
`activate(ctx)` runs, its private environment is on `sys.path`) before it calls a hook, and
resolves every hook of the pack right after `activate` returns (a missing module or
function is reported then, in the Plugins log; such a hook fails when called).

- A pack with hooks is activated, besides its own `activation` events, by
  `on_syntax:<id>` for every language of an entry with hooks — so in the common case (a
  file of the language is opened, then its server starts) the pack is already active when
  the hook is needed.
- When a hook is needed and the pack is not active yet (a debug start without an open file
  of the language, a race at startup), the editor activates it on the GUI thread and the
  call waits for that: up to **10 s** (start hooks) or the templates limit (below).
- A pack whose activation **failed**, or whose environment is not ready (`env_missing`):
  its hooks are not available. A server with a `start` hook then reports *"the plugin
  demo_lang is not ready: …"* (its activation error, or *"its Python environment is not
  ready yet"*) instead of starting; a debug start fails with the same message; templates
  keep the manifest's defaults.
- Disabling, reloading, updating or uninstalling the pack drops its hooks with the rest of
  its code; a hook call still running then finishes in its thread and its result is
  ignored (the servers and sessions of the pack are being stopped anyway).

### Threading, time limits, failures

- A hook **never runs on the GUI thread or on the editor's asyncio loop**: the editor
  calls it in a thread of its own (`pack-hook-<plugin>`, one per call), so a slow or stuck
  hook can hold up neither the editor's own background work nor another pack's hooks. It may read files
  and run short programs (`subprocess.run(…, timeout=…)`, e.g. `tool --version`).
- It **must not use the plugin API's GUI objects** (`ctx`, `View`, `Window`, settings,
  commands): they are GUI-thread only. Everything a hook needs is in its argument (the
  pack's settings included). Module globals set in `activate` can be read (they are
  shared with the GUI thread: treat them as read-only or lock).
- **Time limits**: a `start` hook has **5 s** (plus the activation wait above); a
  `templates` hook has **2 s** in all (it delays the picker). A hook past its limit is
  abandoned: its thread runs on (Python cannot stop it) and its result is ignored. At most
  one `start` call per server runs at a time and at most **three** hook calls of one pack
  run at once (a fourth fails at once: *"already has 3 hook calls running"*); while **two**
  calls of one pack are past their limit and still running, the editor calls no more hooks
  of that pack until they end — reloading the pack does not reset this (the servers / debug
  starts report *"the plugin demo_lang's hooks do not answer"*).
- **Refusing on purpose**: `raise api.HookError("clangd 9 is too old: install 15 or
  newer")` — the message is shown as it is: in the server's LSP status / **Language
  Servers** tab (the server is not started, like a missing program: **LSP: Restart
  Servers** tries again), or as the debug start's error.
- **Any other exception, a time-out, or a wrong return value** (not the documented type,
  an empty command, a non-string argument, arguments that are not JSON): the server is not
  started / the debug start fails, with *"the hook start of the plugin demo_lang failed:
  ValueError: …"*; the traceback goes to the **Plugins log** of the pack. A failing
  `templates` hook only loses its defaults (the manifest's are used; the Plugins log has
  it).
- Returning **`None`** means "no change".

### Trust

- Hooks run only for **installed, enabled** packs (a disabled pack's code is never
  imported).
- **Servers**: a server with `trusted_only: true` (the default) never starts in an
  untrusted folder — its `start` hook is not called there either. A server with
  `trusted_only: false` has its hook called with `trusted=False`: the hook must not run a
  program of the project or anything the project configures, and must not import or
  execute project files (reading them is fine). The editor enforces the program lookup
  rules whatever the hook returns: a relative command and `project_dirs` / `.venv` /
  `node_modules/.bin` are not used, `search_dirs` inside the project are skipped, an
  absolute program inside the project is refused (the server does not start: *"… is inside
  the untrusted folder"*), and entries of path-like variables in the returned `env`
  (`PATH`, `PYTHONPATH`, `LD_LIBRARY_PATH`, `LD_PRELOAD`, `NODE_PATH` …) that are inside
  the project or relative are dropped, each with a note — in an untrusted folder. The same
  holds for a debugger's `start` hook.
- **Debuggers**: a debug session starts only after the folder-trust gate, so `start` hooks
  see `trusted=True` in a project. The `templates` hook runs while the picker is built —
  before that gate — and gets the folder's actual trust.
- **Settings**: `pack_settings` holds the pack's own settings as the editor resolved them,
  with the usual [scope rules](plugins.md#the-manifest-pluginjson): a key the pack declares
  `"scope": "machine"` is taken from a project's `.untitled/project.json` only in a trusted
  folder. **Declare every setting that names a program, its arguments, its environment or a
  folder programs are run from as `"machine"`** — the hook cannot tell where a value came
  from.

### The server start hook

`ServerStart` (frozen, from `untitled3000.api`):

| Field | Value |
|---|---|
| `server` | the server's name (its `lsp.servers` key) |
| `plugin` | the pack's name |
| `command` | `tuple[str, ...]`: the argv as configured — `lsp.servers.<name>.command` after the user's / project's layers and the [placeholders](#placeholders), **before** the program is looked up |
| `settings` | its `workspace/configuration` tree (a deep copy; plain JSON values) |
| `initialization_options` | its `initializationOptions` (any JSON value, `None` = none) |
| `env` | `Mapping[str, str]`: the variables it adds to the editor's environment (`lsp.servers.<name>.env`) |
| `root` | `Path`: the project folder (for a file opened without a project: that file's folder) |
| `single_file` | `True` when the server is started without a workspace (`root` is only its working folder) |
| `trusted` | the folder is trusted |
| `pack_settings` | `Mapping[str, Any]`: the pack's settings by their declared keys (`"server.path"`, without the plugin name), resolved over the layers (see Trust) |
| `plugin_dir` | `Path`: the pack's folder |
| `os` | `"windows"`, `"macos"` or `"linux"` |
| `find_program(*names, extra_dirs=())` | the editor's lookup of a [bare program name](#finding-the-program) for this server (its `project_dirs`, the project's environments, `PATH`, the bundle, the editor's folder — trust rules included), then `extra_dirs`; returns the absolute path of the first of `names` found, or `None`. Blocking |

`start.launch(**changes) -> ServerLaunch` returns a result with the given fields changed and
the rest as they came. `ServerLaunch`:

| Field | Meaning |
|---|---|
| `command` | the argv to start. `argv[0]` is then looked up as usual (a bare name, or a path); a hook that found the program itself (`find_program`) returns its absolute path |
| `search_dirs` | absolute folders searched for a bare `argv[0]` **after** the usual places (e.g. a toolchain's install folders); in an untrusted folder those inside the project are skipped |
| `settings` | the `workspace/configuration` tree; the editor's own additions (the Python interpreter, Docker overlays) are applied over it as for any server, and it stays the server's tree until it restarts |
| `initialization_options` | sent in `initialize` |
| `env` | `Mapping[str, str \| None]`: the variables added to the editor's environment; `None` removes one |
| `notes` | lines written to the editor's log and shown in the **Language Servers** tab next to the server (*"compile_commands.json: build/debug"*) |

Order of a start: the `trusted_only` gate → the pack's activation (if needed) → **the
hook** → the program lookup (`search_dirs` last) → the editor's checks of the program (the
TypeScript version check …) → the process starts with the hook's environment,
`initialization_options` and `settings`.

A hook receives the command **as the user configured it** (a user's
`lsp.servers.<name>.command` included): add to it, do not drop what the user put there —
the editor does not check this. A change of the server's `lsp.servers` entry (its
`settings` included) or of any of the pack's settings **restarts** a server with a `start`
hook (its hook may derive anything from them), where a server without hooks gets only a
`workspace/didChangeConfiguration` for a `settings` change.

### The adapter start hook

`AdapterStart`:

| Field | Value |
|---|---|
| `type`, `label` | the debugger's `type` and `label` |
| `plugin`, `plugin_dir`, `os`, `pack_settings`, `find_program` | as for servers (`find_program` uses the debugger's `project_dirs`) |
| `request` | `"launch"` or `"attach"` |
| `arguments` | `Mapping[str, Any]`: what the editor would send (see *What the editor sends*: every key of the configuration with `${…}` substituted, `default_arguments` merged, `"noDebug": true` for *Run Without Debugging*) — a deep copy |
| `command` | the adapter's argv after the placeholders (and `${port}`), before the lookup |
| `transport`, `port` | `"stdio"` / `"tcp"`; the port given to `${port}` (`None` for stdio) |
| `root` | the project folder, `None` without a project |
| `trusted` | the folder's trust as the session starts (see Trust) |
| `stop_on_entry` | the user's `debug.stop_on_entry` (adapters that take `stopOnEntry` use it as the default) |
| `file` | the active tab's file as the session starts (`None` without one): e.g. the default working folder without a project |

`start.launch(**changes) -> AdapterLaunch`:

| Field | Meaning |
|---|---|
| `command`, `search_dirs` | as for servers (with `"transport": "tcp"` the command must still carry the port) |
| `env` | `Mapping[str, str \| None]`: changes to the adapter's environment (the editor's, which the debuggee usually inherits); `None` removes a variable (names compare without case on Windows) |
| `arguments` | the `launch` / `attach` arguments to send. `name`, `type` and `request` are set again by the editor after the hook |
| `notes` | lines for the editor's log (*"python310.dll: C:/Python310 (added to the adapter's PATH)"*) |

Order: the trust gate → `"build"` → the pack's activation (if needed) → **the hook** →
the program lookup → the adapter starts. `api.HookError` is shown as the debug start's
error (the session does not start), exactly like the editor's own *"program not found:
build it first"*.

### The templates hook

Called (in the worker that reads `launch.json`) only when the debugger's templates are
offered — the active tab's language matches or a `project_markers` file exists — with
`TemplatesQuery`: `type`, `plugin`, `plugin_dir`, `os`, `pack_settings`, `root` (`None`
without a project), `language` and `file` (the active tab's, `None` without a tab), `trusted` (the
folder's actual trust), `inputs` (`Mapping[str, str]`: each input's `default` from the
manifest). It returns `None` (the manifest's templates as they are) or
`api.Templates(configurations=None, inputs={}, values={})`:

- `configurations`: a list of configurations (objects, `name` required; `type` / `request`
  default as in `launch_templates`) **replacing** the manifest's templates — concrete
  strings are fine (a guessed program path instead of `${input:program}`); `None` keeps the
  manifest's;
- `inputs`: `{input id: default}` — the defaults shown when the input is asked and written
  into a new `launch.json`'s `inputs` (unknown ids are a warning in the Plugins log);
- `values`: `{name: string}` for `${value:NAME}` in the `starter_file`.

The hook has 2 s; a failure or time-out is logged and the manifest's templates are offered
(fail open: nothing runs from them). It is never called on the GUI thread.

## Language server requests (`ctx.lsp`)

Every plugin (a pack or not) can send a request to a running language server — a server's
own extension (`textDocument/switchSourceHeader`, `rust-analyzer/expandMacro`) or a standard
request the editor has no command for — and act on the answer in a command of its own
(GUI thread, like the rest of the API):

```python
@api.command("demo_lang.switch_header_source", title="Demo: Switch Header / Source",
             kind="text")
def switch(c: api.CommandContext) -> None:
    def opened(r: api.LspResponse) -> None:
        if isinstance(r.result, str):
            c.window.open_file(Path.from_uri(r.result))
    # clangd's request takes a bare TextDocumentIdentifier: {"uri": …}
    params = {"uri": ctx.lsp.uri(c.view)}
    ctx.lsp.request(c.view, "textDocument/switchSourceHeader", params,
                    text_document=False).then(
        opened, lambda e: c.window.status_message(f"no counterpart: {e}"))
```

`ctx.lsp` (`api.Lsp`):

- `servers(view) -> list[LspServerInfo]` — the running servers for the view's file, in
  priority order: `name` and `disabled_features` (the user's
  `lsp.servers.<name>.disabled_features`).
- `uri(view, server=None) -> str` — the URI of the view's file as that server (`None`:
  the file's servers) sees it, for parameters the editor does not fill in itself (clangd's
  `textDocument/switchSourceHeader` takes `{"uri": …}`). `LspError` when the file is not
  open in a language server or `server` does not serve it.
- `request(view, method, params=None, *, server=None, position=None, timeout=None,
  text_document=True) -> Pending[LspResponse]`:
  - `server`: a server name; `None` = the first running server **of this plugin** (its own
    `lsp_servers`) for the view's file. The server must serve that file.
  - `params`: a JSON object. For a `textDocument/…` method the editor adds
    `"textDocument": {"uri": …}` unless it has one (the file as that server knows it);
    `position` (a character offset into `view.text()`) adds `"position"` in the server's
    position encoding.
  - `text_document=False`: `params` are sent exactly as given, nothing is added (methods
    whose parameters have another shape; take the file's URI from `uri()`). `position`
    needs `text_document=True` (else `ValueError`).
  - Before sending, the view's pending changes are sent to the server (positions refer to
    the text you see) and the editor waits for the server to be initialized — all within
    `timeout` seconds (`None`: `lsp.request_timeout_s`; `0` fails unless the answer is
    there at once).
  - Requests only, no notifications. Refused at the call (`ValueError`): `initialize`,
    `shutdown`, `exit`, anything starting with `$/`, and every method whose last segment
    starts with `did` or `will`: the document / workspace notifications the editor owns
    (`textDocument/did…`, `workspace/did…`) and the requests tied to them
    (`textDocument/willSaveWaitUntil`, `workspace/willRenameFiles` …), which would change
    text or files behind the editor's back. A method the server's `disabled_features` switch off fails with
    `LspError`: by feature name (`textDocument/hover` by `hover`,
    `textDocument/switchSourceHeader` by `switch_source_header`, `completionItem/resolve` by
    `completion` or `completion_resolve` …) or by the method itself
    (`"rust-analyzer/expandMacro"` may be listed there).
  - GUI thread only: from another thread `servers` and `request` raise `RuntimeError`.
- `LspResponse(server, result, position_encoding)`: `result` is the server's JSON answer
  as it is (`None` for `null`); positions in it are in `position_encoding` (`"utf-8"`,
  `"utf-16"` or `"utf-32"`), URIs are the server's (`Path.from_uri` turns a `file:` URI
  into a path).
- Failures arrive as `api.LspError(message, code)`: the server's error response (`code`
  from it, e.g. `-32601` = the server does not know the method), no server for the file,
  the file is not open in a server (a tab without a file), the view was closed, a time-out
  (`code` `None`).

A plugin's request goes through **the same queue** as the editor's own requests to that
server — including a server the editor ships (not a pack's): the editor's ordering, the
document sync before it, the time-out and the cancellation on close apply alike, so a slow
plugin request delays nothing else but cannot jump the queue either. Plugins are trusted
code, so any method other than the refused ones above may be sent.

Servers → plugin requests and notifications (a server's own notifications such as
progress of its indexing) are not part of 1.8.0.

## Settings and commands of a pack

A pack's settings are ordinary plugin settings (`contributes.settings`, `<pack>.<key>`):
`cpp.clangd.path`, not a new key in an editor section. A setting the pack's code takes over
from **the editor** (when a language moves from the editor into a pack) keeps working
through **aliases**:

```jsonc
"settings": {
  "clangd.path": {"default": "", "scope": "machine", "aliases": ["lsp.clangd.path"],
                  "description": "clangd executable; empty = PATH, then the LLVM folders"}
}
```

- `aliases`: keys **the editor no longer has** (not in its default settings — an alias of a
  live editor key is ignored with a warning: a pack cannot take over an editor setting).
- In each settings layer separately (defaults, user, project, per-syntax): when the layer
  sets an alias but not the pack's key, the alias's value is the pack's key's value in that
  layer. Layer order stays: a user's `lsp.clangd.path` beats the pack's default; a
  project's `cpp.clangd.path` beats the user's `lsp.clangd.path`.
- Scope: the stricter one — when either the pack's key is `"machine"` or the alias was an
  editor machine setting, a project's value of the alias applies only in a trusted folder.
  The editor keeps its retired machine keys in its machine list for this.
- **Settings Problems** shows a used alias as a note naming the new key: *"`lsp.clangd.path` is now
  `cpp.clangd.path` (plugin cpp)"*. While no enabled pack claims an old key, it is reported
  like any unknown key.
- Two packs claiming one alias: the first in pack order wins (a warning in the Plugins log
  of the other one).

**Commands** of a pack are ordinary plugin commands (`contributes.commands` +
`@api.command`); a command that replaces one the editor removed keeps the user's key
bindings and menu entries working with `aliases` likewise:

```jsonc
"commands": [{"id": "cpp.switch_header_source", "title": "C++: Switch Header / Source",
              "kind": "text", "aliases": ["lsp.switch_header_source"]}]
```

An alias is used only while the editor has no command of that id; the palette shows the
pack's command, a key binding or menu entry naming the old id runs it, `commands.execute`
of the old id too. First in pack order wins. What runs is the pack's command: the
editor's command history (e.g. the palette's recently used commands) records the pack's
id, not the old one. A menu entry's `after` / `before` naming either id finds the other.

**Menu entries** of a pack (`contributes.menu`) can sit where the editor's own entry for
the language is today: `after` / `before` name a command whose entry is in that menu or
one of its submenus; the pack's entry goes right next to it, without a separator (a menu
without that entry gets it appended after a separator, as without `after`):

```jsonc
"menu": [{"menu": "Code", "command": "cpp.switch_header_source",
          "after": "lsp.find_references"}]
```

**Server and debugger names stay as they were**: a pack that names its server `clangd` and
its debugger types `lldb-dap` / `gdb` keeps the users' `lsp.servers.clangd` entries and
`launch.json` files working without any alias; per-syntax settings follow the language id
(`syntax.cpp`).

## Pack dependencies

Top-level keys of `plugin.json` (next to `requires`, which is about Python packages): lists
of **plugin names**, each once, not the plugin's own name.

```jsonc
{ "name": "toy_web", "requires_packs": ["toy_lang"], "recommends_packs": ["css"] }
```

- `requires_packs`: the plugin is **invalid** ("needs the language pack toy_lang: install
  and enable it, then enable this one") until each named plugin is installed (or built in)
  **and enabled**; it is loaded again by itself when they are. Nothing is installed
  silently.
- `recommends_packs`: only offered.
- After installing a plugin, the editor shows one list with its missing packs that the
  editor's catalogue knows (required ones ticked, recommended ones not); ticked ones are
  installed one after the other, each with the usual confirmation. A name that is not in
  the catalogue is logged as a warning (*Plugins: Show Log*): the user installs it by hand.
- A name in both lists counts as required (a warning). A wrong shape or a name that is not
  a plugin name refuses the manifest. Disabling or removing a pack later does not stop the
  plugins that need it (they are checked when they load).

## Offering a pack

The editor ships a **catalogue** of known packs, `src/untitled3000/data/pack_catalogue.json`
(no network at start; `core/pack_catalogue.py` reads and matches it):

```jsonc
{ "version": 1, "packs": [
  { "name": "cpp", "display_name": "C / C++", "description": "one line",
    "url": "https://github.com/mstaniszczak/untitled3000-plugins#cpp",  // what Install from URL takes
    "languages": ["cpp"], "extensions": ["c", "cpp", "h"], "filenames": [], "shebangs": [] } ] }
```

An entry needs at least one extension, file name or shebang; file names and extensions are
matched like the editor's own (case-insensitive, the longest suffix first); a wrong entry is
skipped with a message. **A new pack adds its entry in its own pull request** (the catalogue
knows `cpp`, `php`, `css` and `javascript`); the editor's tests check the file.

Rules (`core/pack_offer.py`, pure):

- **Automatic**: a file opens as `plain`, a catalogue pack that is not installed handles it,
  `plugins.offer_packs` is on, and its target (the extension, else the file name, else the
  shebang) is not on the "Never" list and was not offered in this session. The bar above
  the file says "<Display name> support is available as a plugin" with **Install**, **Not
  now** and **Never for .ext**. Folders are offered whether trusted or not: an offer
  installs nothing, and installing asks for confirmation (naming the URL), then runs the
  plugin manager's install of *Plugins: Install from URL* (permissions, code check).
  The open tabs are detected again by the host when the pack arrives.
- **"Never"** is kept in the app state (`state.json`, `misc.pack_offer_ignored`: targets
  such as `ext:cpp`, `name:makefile`, at most 500), written with the rest of the state when
  a window closes (a click never writes a file; a second instance keeps it for its session
  and says so in the status bar). The bar uses the theme keys `info_background` /
  `info_foreground`. A background tab shows its bar but does not use up the session's offer
  for the extension; a tab whose syntax changes loses its bar. *Plugins: Reset Ignored Pack Offers*
  clears it.
- **The command** *Plugins: Find a Language Pack for This File* (`plugins.find_language_pack`)
  offers a pack for the active file regardless of the setting, the list and its syntax;
  *Plugins: Manage Installed Plugins* ends with the catalogue's packs that are not installed.
- **For the editor's own upgrade paths**: `host.pack_offers.offer_named(frame, "cpp",
  "C++ support is a pack now")` (`ui/plugins/pack_offers.py`) shows the same bar for a named
  catalogue pack (or the confirmation when no file is open) and returns False when the pack
  is unknown or installed.
- **The C / C++ upgrade path** (0.10.0, `core/cpp_upgrade.py`): the automatic offer of the
  `cpp` pack says "C / C++ support is a plugin now" when the user had C / C++ configured —
  a 0.9 setting (`lsp.clangd.*`, `lsp.servers.clangd`, `debug.lldb_dap_path` /
  `lldb_python_dir` / `gdb_path`, settings of the syntax `cpp`) in the user settings or in
  the window's own `project.json` (`ProjectOpener.layer_of`: the app-wide project layer may
  be another window's), or
  a project `launch.json` with an `lldb-dap` / `gdb` configuration (read in a worker, at most
  1 MB; the offer waits for it and counts as made for its extension meanwhile). The same
  rules otherwise: once per extension and session, "Never", nothing installed without a
  click.

## Not expressible in 1.8.0

- servers and adapters that run **inside WSL or a Docker container** (the editor's own
  Python debugging in containers is separate);
- `${config:…}` (settings) in adapter arguments;
- child debug sessions (`startDebugging`), see [debuggers](#contributesdebuggers);
- hooks of formatters; a server's requests and notifications to a plugin;
- comments in `launch_templates` (use a `starter_file` for a commented `launch.json`).

## Reserved for later

Names taken now so packs and editors agree later; an API 1.8.0 editor ignores them with a
warning:

- `formatters[].hooks` (see [Python hooks](#python-hooks));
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
  and `quiesce()` (waiting for a pack's processes before uninstall / update,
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
  margin asks `pack_debuggers_for(syntax)` (`ui/debug/views.py`); `offered_debuggers` /
  `has_marker` (`project_markers`) and the starter file cache are in `core/launch.py`.
- **Hooks** — the types in `api/packs.py` (`ServerStart`, `ServerLaunch`, `AdapterStart`,
  `AdapterLaunch`, `TemplatesQuery`, `HookError`) and `api/lsp.py` (`Lsp`, `LspResponse`,
  `LspError`), standard library only; `core/pack_hooks.py` (wx-free: the resolved hooks per
  pack, swapped whole on a change; a `pack-hook-<plugin>` thread per call, the per-pack running / stuck caps, time limits, checks of the
  returned values; asks the host to activate a pack through a callback the host sets);
  `ui/plugins/hooks.py` (`host.hooks`: implicit `on_syntax` activation, resolving the hooks
  after `activate`, on-demand activation on the GUI thread, the Plugins log); callers
  `services/lsp/manager.py` (`_ensure_started`), `services/dap/packs.py`
  (`PackAdapter.prepare`), `core/launch.py` (templates, `project_markers`). The folder's
  trust reaches `ProjectContext.trusted` through `DebugManager.start(…, trusted=…)`.
- **Aliases** — setting aliases in `core/settings.py` (per layer) with the scope rule in
  `core/settings_scope.py` and the note in `core/settings_check.py`; command aliases in the
  command registry (`ui/plugins/host_commands.py`).
- **Formatters** — `services/formatting.py` (`run_formatter`: stdin / temp_file,
  exit codes, timeouts), `ui/plugins/formatters.py` (`host.formatters`: which formatters a
  language gets, the on-save save participants, *Format: Format File*),
  `ui/commands/format_cmds.py`.
- **Batch files** — `services/process.spawn` runs a `.cmd` / `.bat` program through
  `cmd.exe` with `batch_line()` (`core/cmd_quote.py`: `batch_program` / `cmd_program` for the path, `cmd_arg`
  for every non-plain argument) for every process the editor starts; a program folder with
  `&`, `^`, `|`, `<`, `>` is refused.
- **Per-syntax settings** — `core/settings.Settings._chain` reads the parent's section of a
  language that `extends` another below its own.
- **Sessions** — `ViewState.syntax_chosen` (`core/session.py`), `restored_syntax()`
  (`ui/workspace.py`).
