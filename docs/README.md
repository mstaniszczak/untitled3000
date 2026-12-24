# Untitled 3000 — documentation

## For users
- **[A tour of Untitled 3000](user/tutorial.md)** — start here: a step-by-step tutorial on
  a small Django project (Help ▸ Create Tutorial Project…) — navigation, multiple cursors,
  code intelligence, git, debugging, the terminal, Docker, Claude Code, Markdown, themes and
  settings, with screenshots
- [Installing and updating](user/install.md) — the Windows installer, the Linux
  AppImage, the macOS app; updates, uninstalling, where your settings live, keys on macOS
- [Getting started](user/getting-started.md) — running the editor, the window, tabs, files
  and folders, projects, Goto Anything, panes and their layout
- [Editing](user/editing.md) — multi-cursor (Alt+F3, Ctrl+D…), find & replace, line tools,
  encodings and line endings, **Markdown preview** (Edit / Preview tabs, side by side),
  minimap, side bar
- [Key bindings](user/keybindings.md) — how to change shortcuts: key names, chords, `when`
  clauses, examples
- [Settings](user/settings.md) — settings files, layering, per-syntax and per-project settings
- [Project configuration](user/project-json.md) — every key of `.untitled/project.json`
  (name, exclude, python, settings, syntax, terminal, micropython, docker — also compose
  files in another folder or repository), creating it with a template, applied on save
- [Code intelligence](user/language-servers.md) — language servers (basedpyright, ruff, clangd):
  problems, completion, hover, go to definition, references, rename, formatting, code
  actions, symbols; Django and MicroPython stubs
- [Git](user/git.md) — change bars, inline blame, file tree colours, the Changes pane
  (stage / unstage / discard per file, hunk or line, commit, amend), branches, fetch / pull /
  push, merge conflicts
- [Debugging](user/debugging.md) — breakpoints (conditions, logpoints), stepping, the debug
  panes and console, launch configurations (`.untitled/launch.json`), pytest / Django, attach
- [Docker](user/docker.md) — debugging Python in a docker compose container: templates
  (Django `runserver --noreload`, pytest, a script), "Run Service in Debug Mode" (a
  generated override, the debug port on 127.0.0.1 only), `pathMappings` from the bind
  mounts, WSL projects, library code, a missing debugpy
- [Terminal and Claude Code](user/terminal.md) — terminals in a pane (PowerShell, WSL, your
  shell, your own profiles), keys and copy / paste, Claude Code, WSL projects (shell and
  Claude Code inside the distribution), terminals that keep running across project switches
- [MicroPython](user/micropython.md) — connecting a board, the REPL, running a file on the
  board, sync, Device Files (edit on the device), tracebacks, type stubs
- [Code review](user/code-review.md) — GitHub pull requests and GitLab merge requests
  (`gh` / `glab`): the Pull Requests pane, files changed + diffs, create (draft), checkout,
  merge, review comments in the editor, reply / resolve, suggestions, comments on a line or
  selection, pending reviews and submitting them
- [Local history](user/local-history.md) — versions of your files: compare, restore, deleted files
- [Importing settings from other editors](user/importing-settings.md) — from Sublime Text:
  settings, per-syntax settings, key bindings and colour schemes (`.sublime-color-scheme`,
  `.tmTheme`), with a preview of every change; mapping tables and limits
- [Docker](user/docker.md) — docker compose projects: the container's Python packages
  copied for code intelligence (refreshing the copy, disk space, the cache folder)
- [Projects inside WSL](user/wsl.md) — opening `\\wsl.localhost\…` folders, git and `glab`
  running inside the distribution, `gh`, language servers, what is not supported yet
- [C and C++](user/cpp.md) — the `cpp` language pack (clangd, switch header / source,
  lldb-dap / gdb debugging): installing it, and what changed coming from 0.9
- [Claude Code](user/claude-code.md) — Claude Code in the terminal connected to the editor:
  it sees your selection and problems, opens files, proposes changes in diff tabs (accept /
  reject); the connection status, WSL projects, privacy (local only, a token per session)
- [Agent changes](user/agent-changes.md) — the files Claude Code changed since a checkpoint:
  diff per file, accept or revert a file, all files or one hunk
- [Review assist](user/review-assist.md) — on a diff tab's hunks: labels, folded cosmetic
  hunks, the agent's notes, the reviewed state; `review.enabled`
- [Claude actions](user/claude-actions.md) — right-click a function → *Claude ▸ Explain
  this / Write tests / …*, the prompt box (Ctrl+Shift+A), your own prompt presets; sent to
  Claude Code running in the terminal, with the code as an at-mention
- [Docker](user/docker.md) — docker compose projects: the Docker pane (services,
  containers, start / stop / restart / rebuild / pull), live logs, a shell or tests inside a
  container (Compose Shell terminal profile), projects inside WSL, troubleshooting
- [Plugins](user/plugins.md) — installing plugins from git repositories (pinned version
  tags), updates, enable / disable / uninstall, the Plugins log, trust
- [Update notices and what's new](user/updates.md) — the update check (one anonymous
  request to GitHub, how to turn it off), Help: Check for Updates…, the changelog after an
  update
- Reference (generated from the code, always current):
  - [Commands](user/reference/commands.md) — every command id, title, args and default keys
  - [Default key bindings](user/reference/keybindings.md) — incl. all `when` context keys
  - [Settings](user/reference/settings.md) — every setting with its default and description

## For developers
- [Developer guide](dev/README.md) — setup, repository layout, rules, workflow
- [Adding commands, keys and menus](dev/commands.md)
- [Window extension points](dev/extensions.md) — subsystems: panes, status fields, context
  keys, workspace hooks, menus, the editor's right-click menu; the terminal ↔ Claude Code
  seam (`core/claude_target.py`); the Claude actions (`ui/bridge/actions/`)
- [Settings, themes and syntaxes](dev/settings-themes.md) — incl. the settings import
  (`core/importers/`) and editing JSONC files in place (`core/jsonc_edit.py`)
- [Threading and the async bridge](dev/threading.md)
- [Local history (the store)](dev/local-history.md) — snapshots of files in the data folder: layout, schema, API, limits
- [Agent changes review](dev/agent-changes.md) — checkpoints, pre-images, git facts, accept / revert; the hooks, the diff source, the pane
- [Review assist](dev/review-assist.md) — per-hunk annotations in the diff tab: the model, the provider contract, the `annotations` / `hunkAction` messages, the page
- [Platform modules](dev/platform.md) — the only OS-specific code (ctypes): Win32 helpers,
  POSIX file systems and PTYs, the credential stores behind plugin secrets
- [Testing and benchmarks](dev/testing.md)
- [Documentation screenshots](dev/screenshots.md) — `tools/gen_screenshots.py`: the sample
  project, regenerating the images, adding a shot
- [Sessions, hot exit, undo history and pane layouts](dev/sessions.md)
- [Editor tabs and tab groups](dev/editor-tabs.md) — the owner-drawn tab bar, splits, drag
- [Floating editor windows](dev/floating-windows.md) — the window / area model and the
  `misc["windows"]` session format
- [Document owner](dev/document-owner.md) — per-buffer state shared by the views of one
  document; moving a tab as a new view
- [Language servers (LSP client)](dev/lsp.md) — incl. clangd
- [Docker support](dev/docker.md) — the container's packages for the language servers:
  discovery, the copy (`docker cp … -`), the cache, overlays, the `docker_sitepackages`
  service
- [Markdown preview](dev/markdown-preview.md)
- [Web views](dev/webviews.md) — what the preview, the terminal and plugin pages share;
  serving a plugin's `web/` folder, the `u3k.js` bridge, CSP, keys, plugin panes and dialogs
- [Git service and UI](dev/git.md)
- [The command runner](dev/cli-runner.md) - one runner for git, gh / glab and docker
- [The diff view](dev/diffview.md) — GitHub / GitLab-like diffs: the document model, the
  page <-> host protocol, the page (unified / split, virtualised, review threads)
- [Debugger (DAP client and UI)](dev/debugger.md) — incl. C / C++ (lldb-dap, gdb, `build`)
- [Docker support](dev/docker.md) — debugging in a container: the `"docker"` launch block,
  the override, waiting for debugpy (`/proc/net/tcp`), `clientOS`, the bridge hooks, the
  optional `docker_sitepackages` lookup, tests (fake docker, opt-in real engine)
- [Integrated terminal](dev/terminal.md) — PTYs (ConPTY / openpty, job objects), xterm.js
  view, profiles and launches, keys, pinned terminals, Claude Code targets, PromptSink
- [Docker support](dev/docker.md) — the seam (`core/docker.py`, `services/docker/cli.py`:
  where docker runs, compose parsing, path mapping, streams), the Docker pane, compose
  terminals (the profile resolver), Dockerfile highlighting, the fake docker
- [MicroPython service and UI](dev/micropython.md)
- [Code review hosting (forge: gh / glab)](dev/forge.md) — incl. `gh` / `glab` inside WSL
- [Claude Code IDE bridge](dev/claude-bridge.md) — the WebSocket MCP server Claude Code
  connects to: the protocol module, lifecycle and lock files, endpoints per environment
  (WSL), the diff tabs, testing with the fake client
- [Writing plugins](dev/plugins.md) — the plugin API (`untitled3000.api`), `plugin.json`,
  activation, testing, publishing; the plugin host and manager
- [Plugin API 2.0 migration](dev/plugin-api-2.md) — the retired names of API 1.11.0, how they
  warn, the `"api"` manifest key (skeleton)
- [Plugin backends](dev/plugin-backends.md) — a plugin's worker process: `ctx.backend`, the
  runner and its JSON-RPC protocol, restarts and stopping, WSL / Docker transports
- [Language packs](dev/language-packs.md) — languages, lexers, language servers, debug
  adapters and formatters contributed by a plugin's manifest (API 1.8.0; design)
- [Packaging and installers](dev/packaging.md) — PyInstaller, the Windows installer, the
  Linux AppImage (built in WSL), the macOS .dmg; updates in place, smoke tests, portability;
  releases (changelog, `tools/release_check.py`, tags, GitHub Releases)
- [Update check and What's new](dev/updates.md) — the GitHub request (ETag, interval,
  state), notices, the changelog parser
- [WSL networking and the Claude Code IDE bridge](dev/wsl-networking.md) — NAT vs.
  mirrored, the Windows host address, the firewall, detection (`services/wsl_env.py`),
  what Claude Code does with lock files and hosts (verified)
- WSL: git transport through `wsl.exe` — [Git service](dev/git.md); path handling —
  [Sessions](dev/sessions.md); the folder picker — [Developer guide](dev/README.md)
- Design: [ARCHITECTURE.md](../ARCHITECTURE.md)
