# Code intelligence (language servers)

For Python files Untitled 3000 starts two **language servers** in the background:
**basedpyright** (types, completion, hover, go to definition, references, rename) and
**ruff** (lint warnings, formatting, quick fixes). They start with the first Python file of a
project and stop when the project's last tab closes. Tabs without a saved file (untitled)
and files above `files.large_file_threshold_mb` are not sent to them.

C and C++ files get **clangd** from the `cpp` language pack (see [C and C++](cpp.md)).

The servers are looked up in the project's `.venv` / `venv` first, then on `PATH`, then
among the programs **bundled with the installed editor**, then next to the editor (and in
the folders a language pack names, e.g. the LLVM install folder for clangd). The installed
editor (Windows setup and portable zip, AppImage, .dmg) **includes ruff and basedpyright** (and a Python for them), so Python code
intelligence works right after installing — a project's own servers (e.g. pinned in its
`.venv`) or ones you installed yourself still win. basedpyright analyses your code with the
project's `.venv` interpreter, so installed packages are known; without a venv it uses
`python` on `PATH`, and without that the bundled Python (standard library only).

Running from source (or a pip install) nothing is bundled: if a server can't be found the
status bar says **`ruff not installed`** (not "crashed") and the status message tells you how
to get it: e.g. `uv tool install ruff` / `uv tool install basedpyright` (or `pipx install …`,
or into the project's `.venv`), or point `lsp.servers.<name>.command` at it.

## JavaScript and TypeScript

`.js`, `.mjs`, `.cjs`, `.jsx`, `.ts`, `.mts`, `.cts` and `.tsx` files get **TypeScript 7's own
language server** (`tsc --lsp --stdio`): problems, completion, hover, go to definition,
references, rename, symbols. It is not bundled; install it in the project with npm:

```
npm install --save-dev typescript
```

The editor looks for `tsc` in the project's `node_modules/.bin` first (only in a trusted
folder), then on `PATH`. Without it the status bar says **`typescript not installed`** and the
status message shows the npm command; a `tsc` older than 7 has no language server, and the status
bar says **`typescript: tsc older than 7`** (the message has the version found). Project options come from `tsconfig.json` /
`jsconfig.json` (set `"allowJs": true, "checkJs": true` to get problems in `.js` files).

For a project on **TypeScript 6**, or one that needs tsserver plugins (Vue, Svelte), which
TypeScript 7 does not support, use **typescript-language-server** instead. Install it with
`npm install --save-dev typescript-language-server typescript` and set, in the settings
(or the project's `.untitled/project.json`):

```jsonc
"lsp.servers": {
  "typescript": { "enabled": false },          // the built-in TypeScript 7 server
  "tsserver": {
    "command": ["typescript-language-server", "--stdio"],
    "languages": ["typescript", "typescriptreact", "javascript", "javascriptreact"]
  }
}
```

**Already have an entry of your own** for typescript-language-server (or another server for
the same files)? Turn the built-in one off with `"typescript": { "enabled": false }` as above,
otherwise `.ts` files get two servers and every problem shows twice.

`languages` accepts the editor's syntax id, `javascript` (all of these files are that one
syntax: the server gets every `.js` / `.jsx` / `.ts` / `.tsx` file), or the **language id the
server is sent** for a file: `typescript` for `.ts` / `.mts` / `.cts`, `typescriptreact` for
`.tsx`, `javascriptreact` for `.jsx`, `javascript` for `.js` / `.mjs` / `.cjs`. So
`["typescript"]` alone starts a server for TypeScript files only, and `["javascript"]` still
serves everything. (Note `javascript` is both: in the list above it already covers every file.)

## What you get

| Feature | How |
|---|---|
| Problems as you type | squiggles under the code, dots in the gutter; **Problems pane** (Ctrl+K, Ctrl+E) lists the whole project (or click the count in the status bar); **F8** / **Shift+F8** next / previous problem |
| Completion | pops up while you type a name or after `.`; **Ctrl+Space** asks explicitly; ↑/↓ choose, **Enter** / **Tab** insert, **Esc** closes; the box below the list shows the documentation |
| Signature help | the parameters of a call appear after `(` and `,`, the current one highlighted; **Ctrl+Shift+Space** |
| Hover | rest the mouse over a name (`lsp.hover_delay_ms`) or **Ctrl+K, Ctrl+I**: type, documentation and any problem there |
| Go to definition | **F12**, or **Ctrl+click** on a name when `"editor.ctrl_click"` is `"definition"` (Cmd+click on macOS; the name is underlined while Ctrl is held; Ctrl+Alt+click then adds a caret; the default `"add_caret"` keeps Ctrl+click adding a caret); **Ctrl+F12** implementation; *Code* menu: declaration, type definition. Several targets → a list with preview (Esc returns) |
| Find references | **Shift+F12** — a list of every use, previewed as you move through it |
| Rename | **F2** — renames everywhere; when it changes more than one file the [Edit Preview](#edit-preview) shows the changes first; each open tab changes in one undo step, other files of the project are edited on disk (see [edits from the servers](#edits-from-the-servers)) |
| Format | **Shift+Alt+F** whole file (ruff); *LSP: Format Selection* for the selected lines |
| Code actions | **Ctrl+.** — quick fixes, organize imports, `noqa` … |
| Symbols | the Outline pane and `@` in Goto Anything use the server (or a plugin's outline — see the Outline pane); `#` (**Ctrl+Shift+R**) searches symbols in the whole project |
| Switch header / source | **Alt+O** (C / C++, with the `cpp` pack) — `geometry.h` ↔ `geometry.cpp` |

**Plugins add to hover and go to definition** — e.g. the issue title and status of a
ticket key in a comment, or the view behind a route name. Their text appears in the same
tip, after the language server's, each source under its own `── name ──` header when
there are several; their targets join the server's in *Go to Definition* (the same
place once; several → the list, with the plugin's titles). This works in files without
a language server as well (F12, Ctrl+K Ctrl+I, the mouse, and *Go to Definition* in the
editor's context menu). A plugin that fails or is slow is skipped quietly — see
*Plugins: Show Log*. Answers that arrive after you moved the caret or the mouse, or
typed, are not shown.

**Plugins add completions** — e.g. the table and column names of the database an SQL
client is connected to. They appear in the same completion list as the language server's
(one list, filtered and sorted as you type; the plugin's name is shown under the
documentation), when you start typing a word, on **Ctrl+Space** and after the characters
the plugin chose (such as `.` after a table name) — also in files without a language
server. A plugin that answers slowly does not hold the list up: its items join it when
they come, and a question still open is dropped when you leave the word, switch tabs or
press Esc. `lsp.auto_complete: false` keeps them, like the server's, to Ctrl+Space and
trigger characters.

**How a server reports problems.** Most servers push them when they have them. A server
that supports the newer *pull* model (LSP 3.17) is asked by the editor after a file opens,
shortly after you stop typing and after a save; its problems appear in the same places. The
editor offers both, so a server that can do both chooses: **ruff** pulls, **basedpyright**
still pushes. Nothing to set up.

**Plugins report problems too** — a linter, a database that rejected a query: their
problems look and behave like the language server's (squiggles, the gutter dot, the hover
tip, F8 / Shift+F8, the Problems pane with the plugin's name as the source, the counts in
the status bar), in the same file, and also in files without a language server and in
untitled tabs. They follow your edits until the plugin checks again and go when the
plugin is turned off. See [Plugins](plugins.md#what-plugins-show-in-the-editor).

![A misspelt name underlined in the editor with an error dot in the gutter; the Problems pane below lists the error from ruff and from basedpyright with file and line](images/problems-pane.png)

### Getting the servers

**Installed editor**: nothing to do — ruff and basedpyright come with it (the *Language
Servers* details tab says `source: bundled with the editor` for them; *Help: About* lists
the versions). Install your own only to use other versions: they take precedence.

**From source / pip install**, or to pin other versions: install them once, either for all
projects:

```
uv tool install basedpyright
uv tool install ruff
```

(`pipx install …` or `brew install ruff basedpyright` work too), or per project, so the
versions are pinned with the project: `uv add --dev basedpyright ruff` — the editor looks in
the project's `.venv` first. Then reopen the file (or *LSP: Restart Language Servers*).

An app started from the macOS Finder / Dock or a Linux desktop launcher gets a minimal `PATH`,
not your terminal's; the editor therefore also looks in `~/.local/bin` (uv tool, pipx),
`/opt/homebrew/bin` and `/usr/local/bin` (Homebrew), `~/.cargo/bin` and `~/bin` — the same
applies to git, `gh` / `glab` and clangd. Anything elsewhere: set
`lsp.servers.<name>.command` to the full path.

## Starting up and the status bar

The servers start in the background once the window is shown and a Python tab is open —
opening a project, restoring tabs and typing never wait for them. The status bar's LSP
field follows them:

| Field | Meaning |
|---|---|
| `LSP: starting basedpyright...` | the server process is being started |
| `LSP: initializing basedpyright...` | it runs and is setting itself up |
| `basedpyright: Indexing — 120/800 files 15%` | it reports its work; the percentage is the server's own — when it gives none the dots move instead (no made-up numbers) |
| `LSP: ready` | every server is up (for a few seconds) |
| `✕ 2  ⚠ 5   LSP: basedpyright, ruff` | the usual view: errors / warnings of the project and the running servers |
| `LSP: ruff crashed` | see *Language Servers…* below |
| `LSP: basedpyright · ruff not installed` | ruff's command was not found — install it (above); nothing crashed |

While a server is still starting, its features simply wait: completion and hover appear
once it is ready, go to definition / references / rename / format say *"… is starting — the
answer follows when it is ready"*, and the Outline pane shows the editor's own outline of
the file until the server's symbols arrive. Switching back to a project that is still open
in the background (`projects.keep_warm`) does not restart its servers — the field shows
them running at once.

A file from outside the project (a search result, a file next to the project folder) uses
the project's servers — unless it belongs to another project: the nearest folder above it
with a `.venv`, `pyproject.toml`, `setup.py`, `setup.cfg`, `package.json`, `Cargo.toml`,
`go.mod`, `.git` or `.untitled/project.json` (looked for up to, not including, your home
folder or a drive root; never inside installed libraries such as `site-packages` or
`node_modules`) gets servers of its own, so the file is checked against that project's
environment. Like any folder that is not trusted, it runs no programs of its own (servers
from PATH or the bundled ones) unless it is a [trusted folder](settings.md#trusted-folders);
opening such a file never asks about trust. Without a project, a file's folder gets its
own servers. Both kinds keep running for 45 s after the last such file closes, so going
through files one by one does not start them again for every file. A file right in your home folder, in a folder above
it or at the top of a drive gets servers without a workspace (single-file mode): they look
only at the open files instead of indexing the whole home folder or drive.

**Click the LSP field** for a menu: **Language Servers…** (*LSP: Show Language Servers*)
opens a read-only tab with every configured server of the project — state, process id,
command line, server name and version, position encoding, progress, recent log messages
and the last lines it wrote to stderr (what to look at when a server does not start);
**Problems** opens the Problems pane; **Restart Language Servers**.

**Windows: basedpyright from the project's `.venv` crashes at once** with *"uv trampoline
failed to spawn Python child process … entity not found (os error 2)"* (or *"No Python
at …"*): the editor was started by a setup of version 0.2.4 or older (its *Launch Untitled
3000* checkbox), which passed on a Windows protection that stops every program the editor
starts from following the folder links uv's Pythons use. Close the editor and start it from
the Start menu; setups from the next release no longer do this. The editor's log
(*Help: Open Log File*) says *"started with Windows' RedirectionGuard"* in that case.

## Settings

All under `lsp` (see the [settings reference](reference/settings.md)):

- `lsp.enabled` — turn language servers off completely.
- `lsp.auto_complete` — `false`: no list while you type an identifier; a trigger character
  (such as `.`) still opens it, and Ctrl+Space always does.
- `lsp.hover_delay_ms` — mouse hover delay; `0` turns mouse hover off.
- `lsp.servers` — the servers and their command lines, languages, own settings and the
  features *not* to take from them (`disabled_features`). basedpyright runs in `standard`
  type checking mode by default. What you set in your user or project settings is merged
  with the built-in servers field by field, so write only what you change; turn a built-in
  server off with `"enabled": false` (a list such as `command` or `languages` is replaced
  whole). Servers you add come after the built-in ones. Example — basedpyright in strict
  mode, ruff with line length 100 and without hover, and one server of your own:

```jsonc
"lsp": {
  "servers": {
    "basedpyright": {
      "settings": {"basedpyright": {"analysis": {"typeCheckingMode": "strict"}}},
    },
    "ruff": {
      "disabled_features": ["hover"],
      "initialization_options": {"settings": {"lineLength": 100}},
    },
    "taplo": {"command": ["taplo", "lsp", "stdio"], "languages": ["toml"]},
  },
},
```

## Django, MicroPython and other stubs

basedpyright uses the packages installed in the project's `.venv`, so type information comes
from there:

- **Django**: install `django-stubs` in the project's venv (`uv add --dev django-stubs`);
  nothing else is needed.
- **MicroPython**: install the stubs for your board into the project's `typings/` folder
  (basedpyright's default stub path; **MicroPython: Type Stubs for the Board…** shows the
  exact package and command for the connected board, see [MicroPython](micropython.md)), or
  put stub files in another folder and add it to the server's `extraPaths`, per project in
  `.untitled/project.json`:

```jsonc
{"settings": {"lsp": {"servers": {
  "basedpyright": {
    "command": ["basedpyright-langserver", "--stdio"], "languages": ["python"],
    "settings": {"basedpyright": {"analysis": {"extraPaths": ["typings/micropython"]}}},
  },
  "ruff": {"command": ["ruff", "server"], "languages": ["python"], "disabled_features": ["hover"]},
}}}}
```

A `[tool.basedpyright]` section in `pyproject.toml` (or `pyrightconfig.json`) in the project
takes precedence over these editor settings.

## Packages that live in a Docker container

A docker compose project whose packages exist only in its image (no local `.venv`) can
have them copied to a local cache: **Docker: Refresh Container Python Packages**.
basedpyright then resolves the imports and go to definition opens the library files. The
copy has to be refreshed when the packages change — automatically after a rebuild, by hand
after a `pip install` into a running container. Details, disk space and where the cache
lives: [Docker → Language servers and container packages](docker.md#language-servers-and-container-packages).

## Edits from the servers

A rename, a code action and an edit a server makes by itself (for example after a
command it runs) change your files. The editor applies such an edit **as a whole or not at
all**:

- **Only to the text it was computed for.** If you typed in one of its files after asking
  (or the server's copy is older), nothing changes and the status bar says *"… the file
  changed — run it again"*.
- **Open tabs** change in one undo step each (**Ctrl+Z** takes it back). **Files that are
  not open** are read and written in the background, keeping their encoding and line
  endings; when one of them cannot be written, the ones already written get their old
  content back. A file whose encoding would not survive (a non-UTF-8 file read with a
  fallback that loses bytes) is not edited — open it in a tab.
- **Only inside the project.** A file outside the project folder is edited only when it is
  open in a tab; otherwise the whole edit is refused.
- **Several files: shown first.** A rename, a code action or a server's own edit that
  changes more than one file opens the [Edit Preview](#edit-preview) pane before anything
  changes. (An edit of one file applies at once — unless the server marks it as needing
  confirmation, then a dialog asks.) **Ctrl+Z** takes back one open tab at a time;
  [Edit: Undo Last Multi-File Edit](#undo-the-whole-edit) takes back the whole edit.
- **Edits a server starts by itself** (`workspace/applyEdit`) may write files on disk only
  in a [trusted folder](settings.md#trusted-folders).

### Edit Preview

The **Edit Preview** pane (bottom dock like the console, floatable; *View: Toggle Edit
Preview Pane*) opens by itself when an edit of two or more files arrives. Its title says
what started it — *Rename `foo` → `bar`*, the code action's title or *Language server
edit* — and how much it changes (*3 files, 7 changes*). The editor stays usable meanwhile.

- A table of the files: a **check box**, the path (relative to the project) and the **first
  changed line** as `-` old / `+` new, the changed words highlighted. A file with more
  changed lines shows *+K more*: click the row to expand the whole diff of that file in
  place (hunks with 3 lines of context), click again to collapse it. **Double-click** a line
  to open the file there.
- Uncheck a file and it is not changed; the pane warns *"A partial rename may leave the
  code broken"*. **Select all** / **Select none** check or uncheck every file.
- **Apply** (**Enter**) changes the checked files, **Cancel** (**Esc**) closes the pane
  without changing anything. Before applying, the editor checks that every file still has
  the text the preview was made from (open tabs: not typed in; files on disk: not
  rewritten since). If one changed, **nothing** changes: the pane names the file and offers
  **Refresh**, which asks the language server again (an edit a server started itself is
  answered *not applied*).
- One preview at a time: a new edit replaces the open one (like Cancel). Closing the pane,
  the window or the project, or a stopped language server also cancels it.
- Commands: `edit_preview.apply`, `edit_preview.cancel`, `edit_preview.select_all`,
  `edit_preview.select_none`; the context key `edit_preview_focus` is true while the pane
  has the keyboard focus.

#### Undo the whole edit

Right after an edit of several files is applied the status bar says *Changed N files —
click to Undo*; the command **Edit: Undo Last Multi-File Edit** (`edit.undo_multi_file_edit`)
does the same later. It reverts every file at once — open tabs take their one undo step,
files that were written on disk get their old content back — but **only if nothing it
touched changed since**: no typing in an affected tab, no other program rewriting an
affected file. Otherwise nothing is undone and the status bar names the changed files
(all or nothing). A file that was closed when the edit ran but is open now is put back in
its tab as one undo step and stays *modified* — save it to write the old text to disk.
Only the **last** such edit is remembered; switching the project or closing the window
forgets it. **Ctrl+Z** in a single tab still works per tab.

## Files changed outside the editor

The servers hear about files that change on disk — a `git checkout` or `git pull`, a new
module, an edited `pyproject.toml` or `compile_commands.json` — the moment the editor's
file watcher sees them (each server gets the files it asked to watch), so their problems
and completions follow without a restart. Not reported: files the project ignores
(`.gitignore`, `exclude` — for example packages installed into an ignored `.venv`) and
projects on WSL or network drives, where the operating system sends no change events.

**LSP: Restart Language Servers** restarts the current project's servers (after installing
packages into an ignored folder or when a server got confused).
