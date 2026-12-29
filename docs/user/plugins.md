# Plugins

Plugins add commands, key bindings, menu entries and settings to the editor. Some come
built in (**Line Tools**: *Edit: Sort Lines*, *Edit: Reverse Lines*, *Edit: Remove
Duplicate Lines*); others you install from a **git repository** — there is no store, a
plugin is just a repository with version tags. Writing one:
[plugin author guide](../dev/plugins.md).

All plugin commands are in the palette (**Ctrl+Shift+P**, type `Plugins`) and in
**Preferences** (Manage Installed Plugins, Install from URL…, Check for Updates, Update All
Plugins, Show Log).

> **Trust.** A plugin is someone else's code running inside the editor with *your* rights:
> it can read and change files, start programs and use the network. Install only plugins
> you trust. The editor helps you stay in control: nothing is installed or updated without
> you asking, every install stays on a version tag until you
> update it, and the source URL and version are
> shown in **Plugins: Manage Installed Plugins**.

## Our plugins

The plugins we maintain live in one repository,
**[untitled3000-plugins](https://github.com/mstaniszczak/untitled3000-plugins)** — one folder
per plugin, each with its own README, changelog and version tags (`<plugin>/vX.Y.Z`):

| Plugin | What it does | Author | Latest |
|---|---|---|---|
| [`asm_view`](https://github.com/mstaniszczak/untitled3000-plugins/tree/main/asm_view) | **Assembly view**: the assembly a C, C++, Rust or Go file compiles to, next to the source; the caret's line lights up its instructions and back; Intel / AT&T syntax, optimisation level, the flags of the project's `compile_commands.json`; see its README | [pstankiewicz](https://github.com/pstankiewicz) | 0.2.0 |
| [`black_format`](https://github.com/mstaniszczak/untitled3000-plugins/tree/main/black_format) | formats Python files with your project's **black** (*Python: Format with black*), also **on save** (`black_format.on_save`) | [mstaniszczak](https://github.com/mstaniszczak) | 0.3.0 |
| [`c64_asm`](https://github.com/mstaniszczak/untitled3000-plugins/tree/main/c64_asm) | **C64 Studio**: 6502 assembly and C (cc65) for the Commodore 64: colours, cycle counts, ACME / 64tass / KickAssembler / cc65 builds, run and debug in VICE (breakpoints, registers, memory), a sprite editor, `.d64` disk images; see its README | [pstankiewicz](https://github.com/pstankiewicz) | 0.4.0 |
| [`code_peek`](https://github.com/mstaniszczak/untitled3000-plugins/tree/main/code_peek) | **Code Peek**: a quick look at the definition of a class, struct, enum, union, trait or interface in Python, Go, Rust, C and C++ — a pane that follows the caret, hover and F12; see its README | [pstankiewicz](https://github.com/pstankiewicz) | 0.1.1 |
| [`django_map`](https://github.com/mstaniszczak/untitled3000-plugins/tree/main/django_map) | **Django map**: go to definition / hover for URL names (also the admin's), templates and views, a URLs pane, model and migration diagrams, views using a template; reads the project with its own Python and Django (also in WSL / Docker), static mode as a fallback, never the database unless asked; see its README | [mstaniszczak](https://github.com/mstaniszczak) | 0.2.0 |
| [`isort_format`](https://github.com/mstaniszczak/untitled3000-plugins/tree/main/isort_format) | sorts Python imports with your project's **isort** (*Python: Sort imports (isort)*), also **on save** before black (`isort_format.on_save`) | [mstaniszczak](https://github.com/mstaniszczak) | 0.3.0 |
| [`ocp_cad_preview`](https://github.com/mstaniszczak/untitled3000-plugins/tree/main/ocp_cad_preview) | **CAD preview** for CadQuery and build123d scripts: a live 3D view (three-cad-viewer), objects, inspector, variables, console and log panes, selector hints for picked faces / edges, exact measurements, export (STEP, STL, 3MF …), a debugger view, a Parameters pane; runs in your project's Python; see its README | [mstaniszczak](https://github.com/mstaniszczak) | 0.3.0 |
| [`settings_editor`](https://github.com/mstaniszczak/untitled3000-plugins/tree/main/settings_editor) | **Settings Editor** (*Preferences: Open Settings Editor*): a tree of every setting with its description, the user and the project value side by side, inline editing, add / remove keys and items, search and reset; asks for the permission to change any setting; needs editor 0.8.0; see its README | [mstaniszczak](https://github.com/mstaniszczak) | 0.1.0 |
| [`sql_client`](https://github.com/mstaniszczak/untitled3000-plugins/tree/main/sql_client) | **SQL client** for PostgreSQL, MySQL / MariaDB and SQLite: run the statement at the caret or the whole file, results below the editor (paging, CSV export), a connection toolbar, read-only connections, a confirmation before risky statements, passwords in the system keychain, a Databases tree and completion of table / column names; see its README | [mstaniszczak](https://github.com/mstaniszczak) | 0.3.0 |
| [`vim`](https://github.com/mstaniszczak/untitled3000-plugins/tree/main/vim) | **Vim emulation**: normal / insert / replace / visual modes, motions, operators and text objects with counts, registers, `.` repeat, macros, marks, the jump and change lists, Vim search and the `:` command line (ranges, `:s`, `:g`, `:norm` …), key mappings, a vimrc, `:s///c`, shell filters and splits; see its README | [pstankiewicz](https://github.com/pstankiewicz) | 0.5.1 |

`black_format` and `isort_format` run the tool of your project (its version and
configuration), also inside WSL, and change only the lines that differ, in one undo step.
`vim` needs editor 0.2.0 or newer. Install one with **Plugins: Install from URL…** and the
repository's URL followed by `#` and the plugin's folder:

```
https://github.com/mstaniszczak/untitled3000-plugins#vim
https://github.com/mstaniszczak/untitled3000-plugins#black_format
https://github.com/mstaniszczak/untitled3000-plugins#isort_format
```

That installs the plugin's newest version (its tags are `vim/v0.1.0`, `vim/v0.2.0` …); add
a tag for a given version: `https://github.com/mstaniszczak/untitled3000-plugins#vim v0.1.0`.
Formatting **on save** comes with a later version of `black_format` / `isort_format`.

## Installing

**Plugins: Install from URL…** asks for the repository:

| You type | Installs |
|---|---|
| `https://github.com/someone/plugin` | the newest version tag (`v1.4.0`), pre-releases skipped |
| `https://github.com/someone/plugin v1.2.0` | exactly that tag (also `tag:v1.2.0`) |
| `https://github.com/someone/plugin branch:main` | the branch (it moves — only when you want the latest work) |
| `https://github.com/someone/plugins#vim` | the plugin in folder `vim` of a repository of several plugins, at its newest tag `vim/vX.Y.Z` |
| `https://github.com/someone/plugins path:vim` | the same, written out (`path:tools/vim` for a deeper folder; the tags are still `vim/…`) |
| `https://github.com/someone/plugins#vim tag:v0.1.0` | that plugin at its tag `vim/v0.1.0` (writing `tag:vim/v0.1.0` works too) |
| `https://github.com/someone/plugins#vim branch:main` | that plugin from a branch |
| `… prefix:vim-` | the plugin's tags have another prefix (`vim-v1.0.0`); rarely needed |
| `D:\work\my-plugin` or `file:///D:/work/my-plugin` | a local repository (same rules) |
| `https://example.com/plugin-1.0.0.zip` | a zip archive (no updates) |

The editor clones the repository with git (setting `git.path`, else git on PATH) into a
temporary folder, checks the plugin (its `plugin.json`, its name, the editor version it
needs, that its code is there) and only then moves it to
`%APPDATA%\Untitled3000\plugins\<name>\` and enables it. If anything fails you get the
reason in the status bar and nothing is left behind. Without git, GitHub and GitLab
repositories are downloaded as a zip archive of the tag instead.

Zip archives are downloaded over **HTTPS only** (an `http://` or `ftp://` address, or a
redirect from HTTPS to one of them, is refused); a zip archive on your own disk can be
installed with its `file:///D:/…/plugin.zip` address. An archive may be at most 50 MB,
unpack to at most 200 MB and hold at most 20,000 files and folders.

**Repositories of several plugins** (a *monorepo*, like ours): each plugin is a folder named
after the plugin, with its own version tags `<folder>/vX.Y.Z`. The editor fetches only that
plugin's folder at that plugin's tag (a separate, minimal clone per plugin) and puts its
contents into `plugins\<name>\` like any other plugin, so plugins of one repository can be
at different versions and are updated one by one.

A new plugin's commands appear at once; its code runs only when you first use one of them
(or when a file of the syntax it is for is opened), so plugins don't slow down the start of
the editor.

The installed list is `%APPDATA%\Untitled3000\plugins.json` (name, source URL, the tag or
branch it is installed from, version, enabled; for a plugin of a monorepo also its folder
`subdir` and tag prefix `tag_prefix`; the installed `commit`, or for a zip install `tree`, a
hash of its files; `pinned` when you pinned it).

**On a new machine** (or after copying your settings folder): about a second after the
start the editor installs, in the background, every plugin `plugins.json` lists whose folder
is missing — at the tag or branch it records, keeping *disabled* and *pinned* — together
with the plugins' Python environments, and ends with one message, e.g. *"Restored 3
plugins — click for the Plugins log"* (plugins that could not be restored are named there
and in the log). Turn it off with `plugins.restore_missing: false`. Plugins put into the
folder by hand (no source URL) cannot be restored.

**Changed code is never installed silently.** `plugins.json` records the commit a plugin was
installed from (for a zip archive: a hash of its files). When a plugin is installed at its
recorded tag again — restored on a new machine, or *Choose Version* of the version you
have — and the tag now points to a different commit (the author moved it, or someone else
did) or the archive changed, nothing is installed until you agree: a dialog shows the
installed and the new commit (*installed: 3f2a9c1b0e → now: 9d41e07a2c*) and asks
**Install** / **Cancel**. Your answer is written to the Plugins log. An update to a *newer*
tag or a branch's new commits are new code by design and are not asked about this way (the
log shows the old and new commit of every update).

**Permissions.** A plugin normally changes only its own settings (its name is its
namespace; a plugin named like a section of the editor's settings — `git`, `lsp`, `terminal`
… — is refused, so it cannot pass for the editor's own settings). One that asks for more —
a settings editor that may change **any of your settings** (permission
`settings.write_any`) — says so before it is installed: a dialog names the permission and
what it allows (*"The plugin Settings Editor 1.0.0 asks for this permission: •
settings.write_any — change any of your settings … including the ones that choose programs
the editor runs (git, language servers, terminal profiles). Install it with this
permission?"*). **Install** installs it with the permission, **Cancel** installs nothing.
An **update** that adds a permission asks the same way before the old version is replaced
(*"The update of Settings Editor (1.0.0 → 1.1.0) adds a permission …"*) — also with
`plugins.auto_update`. Your answer is in the Plugins log and in `plugins.json`
(`"permissions"`); **Plugins: Manage Installed Plugins** shows *may change any setting*
for such a plugin. Plugins run with the editor's full rights anyway — the permission makes
what a plugin does through the editor visible; give it only to plugins you trust. Even
with it, a plugin cannot put a setting that runs a program into the `project.json` of a
folder you have not trusted.

## Plugins that need Python packages

Some plugins need Python packages from PyPI (a database driver, a parser …); their
`plugin.json` lists them (`"requires": ["psycopg[binary]>=3.2"]`). Installing such a plugin
also **creates its own Python environment** — a private virtual environment with exactly
those packages, made with **uv** (bundled with the editor) and the editor's own Python
version:

1. the plugin is installed as usual and its commands appear;
2. right after, in the background, the status bar shows the progress (*Python environment
   of SQL Client: Installed 4 packages … — click to cancel*);
3. when it is ready the plugin starts as any other (*The Python environment of SQL Client is
   ready*).

The environment lives in your **cache** folder (`%LOCALAPPDATA%\Untitled3000\Cache\plugin-envs\<plugin>\`,
`~/.cache/Untitled3000/plugin-envs/…` on Linux, `~/Library/Caches/Untitled3000/…` on
macOS): deleting it costs only a rebuild. **Updating** the plugin rebuilds it only when the
plugin's packages (or its `uv.lock`) changed; otherwise the update is as quick as any other.
**Uninstalling** the plugin deletes its environments.

**Environment missing.** If the environment cannot be created — you are **offline**, a
package does not exist, or you clicked to **cancel** — the status bar says why (*⚠ SQL
Client: its Python environment could not be created: … — click to retry*) and the details
are in **Plugins: Show Log**. The plugin stays installed but is marked **environment
missing** in **Plugins: Manage Installed Plugins** and does not start; running one of its
commands offers the retry again. **Retry** with a click on the message, the plugin's
**Retry Environment** action or **Plugins: Retry Plugin Environment…**; the editor also
tries again by itself at the next start. **Plugins: Cancel Plugin Environment…** (or a
click on the progress message) stops a creation that takes too long.

**Plugins that use your project's environment** (`"env": "project"`, e.g. a tool that must
see your project's packages): the editor checks the project's `.venv` when the plugin
starts and when you switch to another project. It **never installs anything into your
project silently**: when packages are missing it asks — **Install into the Project** (uv
installs them into the project's `.venv`), **Use a Private Environment** (the plugin gets
its own, your project stays as it is) or **Not Now**. The answer is remembered for that
project (in `plugin_envs.json` next to `plugins.json`) and asked again only when the plugin
needs other packages. A project without a `.venv` (or inside WSL) can only use a private
environment.

uv: an installed editor uses its bundled uv; running from source it uses `plugins.uv_path`
or the uv on `PATH`.

## Managing

**Plugins: Manage Installed Plugins** lists the built-in and installed plugins with their
version, source as `repository › folder @ tag` (e.g.
`github.com/mstaniszczak/untitled3000-plugins › vim @ v0.1.0`; `@ branch main` for a
branch), *pinned*, a known update and the state (*running*, *not loaded yet*, *disabled*,
*failed*, *invalid*, *environment missing*, *creating its environment…*). The first entry is **Update all (N)** when updates are known, else
**Check for Updates**. Pick a plugin for its actions:

- **Disable / Enable** — takes effect at once, no restart: a disabled plugin is stopped and
  everything it added (commands, key bindings, menu entries, highlights) disappears; it
  stays installed. Also: **Plugins: Disable Plugin…** / **Enable Plugin…**. Built-in
  plugins can be disabled too.
- **Update** — to the newest version, see below.
- **Choose Version…** (**Plugins: Choose Plugin Version…**) — the plugin's version tags,
  newest first (pre-releases too): pick one to update or **downgrade** to it. Any version
  but the newest also **pins** the plugin there, so an update check (or
  `plugins.auto_update`) does not move it back; picking the newest unpins it.
- **Pin at vX.Y.Z / Unpin** (**Plugins: Pin Plugin Version…**, **Plugins: Unpin
  Plugin…**) — a pinned plugin stays at its version: no update notices, and *Update all* and
  `plugins.auto_update` leave it alone. You can still update it by hand (that unpins it) or
  choose another version.
- **Retry Environment / Cancel Environment** — for a plugin whose Python environment is
  missing or being created ([Plugins that need Python packages](#plugins-that-need-python-packages)).
- **Reload** — stop it, re-read it from disk, start it again (after editing a plugin).
- **Uninstall** — asks first, stops the plugin, moves its folder to the Recycle Bin and
  removes it from the list (**Plugins: Uninstall Plugin…**). The data it kept for itself
  (remembered choices, recent items — in the editor's data folder, never in your projects)
  is deleted with it; disabling or updating a plugin keeps that data. If the plugin saved
  passwords or tokens, you are asked whether to remove them too
  ([Passwords and tokens](#passwords-and-tokens-plugin-secrets)).
- **Open Folder** — the plugin's folder in Explorer (**Plugins: Open Plugins Folder** opens
  the folder of all installed plugins).

## Updates

About 20 s after the start (`plugins.check_updates`, `plugins.check_updates_delay_s`) and
then every **12 hours while the editor stays open** (`plugins.check_interval_hours`, at
least 1) the editor asks the repositories of your plugins for newer version tags in the
background — nothing is downloaded and no plugin is changed. For a plugin of a monorepo
only its own tags count (`vim/v0.2.0` is an update of `vim`, never of `black_format`). If
there are any you see **one** message in the status bar: *"2 plugins have updates — click
here to see what changed and update"* (a later check repeats it only when it finds
something new). Click it (or run **Plugins: Show Plugin Updates**) for the list:

- **Update all (N)** — install every update in the list;
- one row per plugin, `old → new` (e.g. `v0.1.0 → v0.2.0`), with a link to the new
  version's `CHANGELOG.md` (GitHub / GitLab repositories). Pick a plugin to **update** it,
  **open its CHANGELOG** in the browser or **choose another version**.

An update clones the new tag and checks it first; only then it replaces the old version and
the plugin is restarted. A broken update never replaces a working plugin.

- **Plugins: Check for Updates** checks right away; **Plugins: Update All Plugins** checks
  (when needed) and installs every update.
- A plugin installed at a pre-release tag (`v2.0.0-rc.1`) is offered newer pre-releases
  too; others only releases.
- A plugin installed from a branch is offered an update when the branch has new commits.
- **Pinned** plugins are never checked or updated automatically.
- Updates are never installed without you — unless you turn on `plugins.auto_update`; then
  the status bar still says what was updated.

## Formatting on save (save participants)

A plugin can ask to change a file **just before it is saved** — a formatter such as
`black_format`, or a sorter such as `isort_format` (plugins written for editor 0.3.0 or
newer). When you save (**Ctrl+S**, *Save All*, *Save As*, or *Save* in the question when
closing), the editor:

1. runs the plugins' save participants for that kind of file **one after another**, each
   working on the previous one's result — in the order the plugins ask for (isort before
   black), or the order you set in `plugins.save_order`;
2. applies the result **in one undo step**, changing only the lines that differ — your
   carets, selections, folds and scroll position stay; **Ctrl+Z** once undoes the
   formatting (the file on disk keeps it until you save again);
3. writes the file.

The editor never waits on them while you work: the status bar says *Saving a.py…* until
they are done. And **the file is always saved**:

- a participant that fails (e.g. the file has a syntax error) or takes longer than
  `plugins.save_participant_timeout_ms` (default 5 s, a plugin may set its own) is
  **skipped**: the file is saved without its changes and the status bar says
  *⚠ Saved a.py — black_format skipped: …*; the details are in **Plugins: Show Log**;
- all participants of one save together get at most `plugins.save_budget_ms` (10 s);
  those that don't get their turn in time are skipped;
- if you **type while they run**, their result is dropped and the file is saved exactly as
  it is in the editor (nothing you typed is lost; save again to format);
- a save that must finish before the editor goes on — **closing** a tab or the window
  with *Save*, *Save before* renaming a file or starting a debug session — waits at most
  `plugins.save_close_budget_ms` (5 s) for all files together; the window keeps painting
  but takes no input meanwhile, and on a timeout the file is saved without the slow
  participant's changes and the window closes anyway.

With **hot exit** (the default) closing the window saves no files — your unsaved text is
kept in the session — so nothing is formatted then. A file type no participant asks for
is saved exactly as before, without any delay.

## Language packs

A **language pack** is a plugin that teaches the editor a language: which files belong to
it (extensions, file names, a `#!` line), their colours, and the programs that help with
it — a language server (completion, problems, go to definition), a debugger and
formatters. A pack is installed, updated, disabled and removed like any plugin, and
everything takes effect **at once, without a restart**: open tabs of its files switch to
the new language (a tab whose syntax you picked yourself with **View: Set Syntax** keeps
it), and go back to the editor's own definition when you disable or remove the pack.

- **Programs are not included** unless the pack says so: its language server or formatter
  is a program you install (the status bar and the **Language Servers** tab say how when it
  is missing). A pack's servers and formatters run only in **trusted** folders by default.
- **Change or turn off** what a pack brings in your settings, like the editor's own:
  `"lsp": {"servers": {"phpactor": {"enabled": false}}}`, `"format": {"formatters":
  {"clang-format": {"on_save": false}}}`.
- **Two packs for the same language**: the one first in `plugins.pack_order`, else the one
  whose name sorts first, wins; **Plugins: Manage Installed Plugins** shows a *Conflicts*
  entry for both.
- **Formatters**: **Format: Format File** runs a formatter of the tab's language (a list
  when there are several); formatters marked to run on save do so with the other save
  participants (see above). `format.on_save: false` (also per syntax) turns that off. You
  can add your own in `format.formatters` (e.g. `{"prettier": {"command": ["prettier",
  "--stdin-filepath", "${file}"], "languages": ["css"], "on_save": true}}`).
- **Debugging**: without a `launch.json`, **Debug: Select and Start Configuration…** offers
  the pack's ready-made configurations when the active tab is one of its languages or the
  project has one of the files the pack looks for (e.g. a build file), and **Debug: Open
  launch.json** writes them into a new file — some packs fill in the program they guess
  for your project and add commented examples. The pack's own debugger programs inside
  the project folder are used only when the folder is trusted.
- **Settings and commands a pack took over** from the editor keep working under their old
  names: your `lsp.…` setting or key binding is read as the pack's one; **Settings
  Problems** shows a note with the new name.
- Removing or updating a pack first lets its running programs end (at most 5 s).
- A pack's file extensions are not registered with Windows / macOS / Linux: double-clicking
  such a file does not open the editor unless you set that up yourself.

- **Finding a pack.** Open a file the editor has no language for and, when a pack from the
  editor's built-in list handles it, a bar appears above the file: "C / C++ support is
  available as a plugin" — **Install** (asks first, naming where the plugin comes from, then
  installs it like **Plugins: Install from URL**, and the file switches to the new language),
  **Not now**, or **Never for .ext** (that extension is not offered again). A file extension
  is offered at most once per session. **Plugins: Find a Language Pack for This File** does
  the same for the active file at any time, **Plugins: Reset Ignored Pack Offers** forgets
  the "Never" answers, and the setting `plugins.offer_packs: false` turns the bars off.
  **Plugins: Manage Installed Plugins** also lists the known packs you have not installed.
  The built-in list knows **C / C++** (`cpp`), **PHP, Twig and .env** (`php`), **SCSS and
  Less** with the CSS language server (`css`) and **JavaScript and Node.js debugging**
  (`javascript`; its files already have a language, so it is offered only by **Find a
  Language Pack for This File**).
- A plugin can **need** a pack (`requires_packs`): it stays off, with a message naming the
  pack, until the pack is installed and enabled; after installing such a plugin the editor
  offers the missing packs (never installs them without asking). Disabling or uninstalling
  a pack later does not stop the plugins that need it: they keep running until their next
  reload or the next start of the editor, when they wait for the pack again.
- **"Never for .ext"** is written to the editor's saved state when a window closes; a second
  editor started separately remembers it for that session only (the status bar says so).

Writing a pack: [Language packs](../dev/language-packs.md).

## Plugin panes and dialogs

Plugins written for editor 0.4.0 or newer can bring their own UI — a results table, a
form, a viewer — as a **pane** or a **dialog**:

- A plugin pane is a pane like *Files* or *Problems*: drag it to another side, float it,
  stack it with others; the window remembers where it is (per project too), also while the
  plugin is disabled. Show or hide it from the **View** menu (its title) or with
  **Plugins: Toggle Pane…** (a list of every plugin pane); the plugin may also give it a
  key binding. Its content loads the first time you show it. Most plugins list their panes
  in the **View** menu even before the plugin has started — showing the pane starts it; a
  pane that was open when you quit comes back after the next start.
- A plugin dialog is modal: the editor takes no input until you close it — **Escape** or
  the close button cancels it.
- Their pages follow your colour theme and fonts, and the editor's shortcuts
  (**Ctrl+Shift+P**, **Ctrl+K** chords, **Ctrl+W**, **Ctrl+Tab** …) still work while a
  pane has the keyboard; typing, copy and paste stay in the pane.
- The pages run inside the editor with **no network access**: they only show files of the
  plugin itself and what the plugin sends them.
- They need the web view engine the Markdown preview uses (on Windows the Edge WebView2
  runtime, on Linux WebKitGTK); without it the pane says what is missing.
- A plugin can also show a **tree** in a pane — a database browser, a list of issues —
  that works like the *Files* tree: arrow keys and Enter, double-click, right-click for the
  plugin's actions on that row, and (if the plugin asks for it) a filter box at the top
  that shows the rows containing what you type. Rows load when you expand them (*Loading…*
  meanwhile; a row saying *Error: …* means the plugin could not get them — collapse and
  expand to try again). What you expanded and selected is kept per window, also after a
  restart. Open it from the **View** menu or **Plugins: Toggle Pane…** like other plugin
  panes.
- A plugin can also show a **preview** inside the tabs of its files (next to or below the
  editor, like the Markdown preview) and a **toolbar** above them — see
  [Previews of other files](editing.md#previews-of-other-files).

## Passwords and tokens (plugin secrets)

A plugin that needs a password or a token (a database password, a Jira API token) asks for
it in a small dialog that names the plugin, with a masked field and **Remember in the
system keychain**:

- **Ticked** (the default): the value is saved in your operating system's credential
  store — never in settings, project files or logs:
  - **Windows**: Credential Manager (*Control Panel → Credential Manager → Windows
    Credentials*, entries named `untitled3000/plugin/<plugin>/<key>`; upper-case letters of
    the key are shown as `^` + the lower-case letter, e.g. `^prod` for `Prod`);
  - **macOS**: the login keychain (*Keychain Access*, service `untitled3000`); macOS may
    ask you to unlock the keychain or to allow the editor to use an entry (also after an
    update of the editor);
  - **Linux**: the Secret Service — GNOME Keyring or KWallet (*Passwords and Keys* /
    Seahorse, *Untitled 3000 plugin …* entries); your keyring may ask to be unlocked.
- **Not ticked**: the value is used until you quit the editor and then forgotten (and an
  older saved one is deleted).

Each plugin sees only its own entries. **No keychain** (Linux without a keyring service —
a server, WSL, a minimal window manager): values are kept in memory until you quit; the
status bar and the Plugins log say so once, and the check box is disabled. Installing
`gnome-keyring` (or running KWallet) and logging in again makes them persistent.

**Forgetting them**: **Plugins: Forget Saved Secrets…** lists the plugins that saved
something (also uninstalled ones) and, after asking, deletes their entries; uninstalling a
plugin asks *Also remove the plugin's saved secrets?* (if you answer no, a reinstalled
plugin finds them again). You can also delete the entries in the tools above. The editor
remembers only the *names* of saved entries (in `plugin-secrets.json` in its data folder),
never the values.

## What plugins show in the editor

Besides commands, panes and previews, a plugin can mark up the text of a tab:

- **Problems** — squiggles, gutter dots, hover text, F8 / Shift+F8 and Problems pane rows,
  exactly like a language server's ([Code intelligence](language-servers.md)); the
  *Source* column names the plugin's check.
- **The plugin column** — a narrow column in the gutter, between the line numbers and the
  problem dots, appears when a plugin puts something there: a short text such as an
  execution counter (`12`) or an icon (✓, ✕, ▶, ●, ↻ …), with a tooltip when the mouse
  rests on it; clicking it runs the plugin's action for that line (e.g. *run this cell*).
  Coloured bars along several lines mark a region, e.g. the cell the caret is in.
- **Rules between regions** — a thin full-width row above a block of lines (e.g. each
  `# %%` cell of a script), with the block's title in it. Nothing can be typed in it;
  the text above and below is unchanged.
- **Highlights and notes** — boxes or underlines over text, and notes below a line.
- **Completions, hover text and definitions** — next to the language server's: the
  plugin's items in the completion list (its name under the documentation), its text in
  the hover tip, its targets in *Go to Definition* — also in files without a language
  server ([Code intelligence](language-servers.md#what-you-get)).

All of it follows your typing (lines inserted above move it down) and disappears when the
plugin is disabled.

A plugin may also **follow files on disk** — e.g. rebuild a model when you edit its script
(or a module it imports) in another program; your own saves in the editor reach it as
saves. Files in WSL or on network shares are checked every few seconds; whole folders there
are not followed. And a plugin may **run a program under the debugger**: that is an
ordinary debug session ([Debugging](debugging.md#sessions-started-by-plugins)).

## When a plugin misbehaves

Errors in a plugin never break the editor: the failing command / plugin is stopped, the
status bar says so once, and the details (with the Python traceback) are in
**Plugins: Show Log** — a tab that keeps showing new entries while it is open. A plugin
that fails while starting is marked *failed* until you reload or re-enable it. Disable it
if it keeps getting in the way.

A plugin written for an older Plugin API may use names the editor is retiring. It keeps
working (a plugin that declares `"api": 1` or nothing runs in compatibility mode) and you
see nothing: no message, no dialog. Plugin authors can open **Plugins: Show API Warnings**;
**Plugins: Manage Installed Plugins** also notes a plugin that used such names.

Some plugins run part of their work in a **separate process** (a *backend*: a database
driver, a CAD kernel, the project's own Python). If it hangs or crashes, the editor keeps
working: the plugin's request fails or times out and the process is restarted; its output
is in the Plugins log (`backend <name>: …`). After three crashes within a minute it is left
stopped and the status bar says so — **Plugins: Restart Plugin Backend…** starts it again
(it also helps when one seems stuck). A backend of a plugin that uses the project's Python
needs one: `"python"` in `.untitled/project.json`, a `.venv` / `venv` in the project, or a
running container of the project's Docker setup (`"docker": {"service": …}` in
`project.json`, or its compose file) — the editor never installs one. A project inside WSL
uses the Python of its distribution.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `plugins.check_updates` | `true` | background update checks (after the start, then periodically) |
| `plugins.check_updates_delay_s` | `20` | how long after the start |
| `plugins.check_interval_hours` | `12` | then again every this many hours while the editor runs (at least 1) |
| `plugins.auto_update` | `false` | install found updates right away |
| `plugins.restore_missing` | `true` | after the start, install the plugins `plugins.json` lists but whose folder is missing |
| `plugins.uv_path` | `""` | the uv for plugin environments when the editor has no bundled one (running from source); `""` = uv on `PATH` |
| `plugins.save_participant_timeout_ms` | `5000` | how long one save participant may take (unless the plugin sets its own timeout) |
| `plugins.save_budget_ms` | `10000` | all save participants of one save together |
| `plugins.save_close_budget_ms` | `5000` | the same when the save must finish first (closing, before a rename / debug session) |
| `plugins.save_order` | `[]` | plugin names whose save participants run first, in this order, e.g. `["isort_format", "black_format"]` |
| `plugins.web_dev_tools` | `false` | for plugin authors: *Inspect* (developer tools) in the right-click menu of plugin panes and dialogs |

A plugin's own settings live under its name, e.g. `"line_tools": {"case_sensitive": false}`
in your user settings; the defaults are listed in the
[settings reference](reference/settings.md#built-in-plugins) (built-in plugins) or in the
plugin's documentation. A plugin may also **write its own settings** — only
those under its name — into your user settings or the project's `.untitled/project.json`
(e.g. a database plugin remembering the connections you add in its dialog). It edits the
file in place: your comments, order and other settings stay; if the file has a syntax
error at that moment, nothing is written. If you have the file open with unsaved changes,
the editor tells you it changed on disk, as for any other program.
