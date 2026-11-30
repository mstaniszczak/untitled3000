# Changelog

All notable changes to Untitled 3000 are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Until 1.0,
minor versions may still change settings, commands and the plugin API.

## [Unreleased]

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
  `PluginContext` and `View` gained abstract methods: a test double that subclasses them
  must implement `on_will_save` / `set_text`. Plugins supporting older editors check
  `hasattr(ctx, "on_will_save")`.
- Settings `plugins.save_participant_timeout_ms` (5000), `plugins.save_budget_ms` (10000),
  `plugins.save_close_budget_ms` (5000), `plugins.save_order` (`[]`).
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

### Changed
- **macOS: a purple app icon plate**: the light lavender plate of the Dock and Finder icon
  nearly vanished on a light Dock and looked washed out. The plate is now a deep purple that
  matches the artwork, dark enough for the light purple monitor to stand out on it.
- Clicking the plugin update notice (and *Plugins: Update Plugins…* without a plugin) opens
  the list of updates instead of updating at once.
- **`plugins.json`** (contract, additive): an installed plugin's record may have `subdir`
  (its folder in a monorepo), `tag_prefix` (its tags are `<tag_prefix><version>`), `commit`
  (the installed commit) and `pinned`; they are written only when set, so today's records
  stay as they are. **Install spec**: the new forms above; today's forms are unchanged.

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
