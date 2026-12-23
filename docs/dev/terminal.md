# Integrated terminal

User guide: [Terminal and Claude Code](../user/terminal.md). Design: ARCHITECTURE §7 (pinned
workspaces), §9b (the terminal ↔ Claude Code seam), §11 (panes).

```
core/terminal_profiles.py     profiles (parse, default per project, where they run, launch plan) — pure
core/claude_target.py         the seam: make_target, launch_spec, TargetRegistry, PromptSink
core/paths.py                 PathMapper (host ↔ claude target paths; re-exported by claude_target until 0.10.0)
services/terminal/pty.py      PtyBackend: ConPTY (pywinpty) + job object / openpty + process group
services/terminal/session.py  TerminalProcess: reader / writer threads, batched output, exit code
services/terminal/prompt.py   IdleTracker (idle at Claude Code's prompt), ModeTracker, paste_payload
services/terminal/links.py    file links in the output: find_links, host_paths, may_probe (pure)
services/terminal/keys.py     which keys the terminal keeps (terminal_owns_key, editor_keys)
services/terminal/theme.py    editor theme → xterm.js theme
platform/winjob.py            job object (kill_on_close for terminals)
platform/posixpty.py          openpty / TIOCSWINSZ / TIOCSCTTY
ui/terminal/subsystem.py      the window subsystem (pane, context key, workspace hook, menu, close)
ui/terminal/manager.py        TerminalManager — frame.ext.get("terminal"): the public entry point (queries, pane / view, create / kill / close, page events); delegates to the next four
ui/terminal/model.py          Terminal, Waiting, TabView (value types)
ui/terminal/launch.py         Launcher: profile resolving off the GUI thread, launch hooks, spawning; LaunchHook, ProfileResolver
ui/terminal/prompts.py        PromptQueue: PromptSink (send_when_idle, the waiting prompt, typing, before-prompt gate), turn watch
ui/terminal/linkcheck.py      LinkChecker: Ctrl+click links (mapping, existence check, cache)
ui/terminal/tabviews.py       TabViews: the views a tab shows in place of its console
ui/terminal/view.py           TerminalView: the web view, JS bridge, batched writes
ui/terminal/pane.py           TerminalPane: tab strip + view
ui/terminal/commands.py       terminal.* commands
data/terminal/                terminal.html / .js / .css + vendor/xterm (xterm.js 6.0.0, addon-fit 0.11.0)
```

## Processes (`services/terminal/`, no wx)

`spawn_pty(argv, env, cwd, cols, rows)` starts a program on a pseudo-terminal:

- **Windows**: ConPTY through **pywinpty** (`winpty.PTY`, its bundled `conpty.dll` /
  `OpenConsole.exe`). The program is looked up on the profile environment's `PATH`
  (`PATHEXT`); `.cmd` / `.bat` (npm shims) run through `cmd.exe /d /v:off /s /c "…"` with
  the script and every argument quoted by `core/cmd_quote.cmd_line` — cmd.exe parses the
  line, and the shim's `%*` once more, so `&`, `|`, `%PATH%`, `^`, `!` and `"` must stay
  inside quotes both times (tested against the real cmd.exe and a batch file, also through
  ConPTY); an argument with a line break cannot be passed and fails the start. Right after
  the spawn the process goes into a **job object with `KILL_ON_JOB_CLOSE`**
  (`platform/winjob.ProcessJob(pid, kill_on_close=True)`): `kill()` terminates the job — the
  whole tree, grandchildren included — and if the editor dies the kernel closes the handle
  and kills the tree too. (A grandchild started in the first instant before the assignment
  can escape — the same caveat as for git / LSP processes.) The environment block is
  `NAME=value\0…\0`; ConPTY hands out decoded text.
- **POSIX**: `os.openpty()` + `subprocess.Popen(start_new_session=True,
  preexec_fn=make_controlling_tty)` (the slave becomes the controlling terminal of the new
  session, so Ctrl+C / job control work); output bytes go through an incremental UTF-8
  decoder; resize = `TIOCSWINSZ` (the kernel sends `SIGWINCH`); kill = `SIGHUP` to the
  process group and to every other process of the session (background jobs have process
  groups of their own; Linux `/proc`, `platform/posixpty.session_members`), `SIGKILL` 0.5 s
  later. Reads poll (`select`, 0.25 s): a background job that keeps the slave open after the
  shell ended (`sleep 60 &`) would otherwise prevent the end of the stream. Checked inside
  WSL (bash: size, resize, Ctrl+C through the line discipline, kill with a background job).

`TerminalProcess` wraps one backend. **Threads, not the asyncio loop**: a PTY read blocks
for the life of the program, so each terminal has a reader thread (spawn + read loop) and a
writer thread (input / resize / never blocks the GUI on a full pipe); the default executor
must not be occupied by long-lived reads. Output is appended to a pending list; one delivery
per burst is posted to the GUI (`Dispatcher.post`); above `HIGH_WATER` (1 M characters)
undelivered the reader waits — the child is throttled instead of memory growing. The last
256 K characters stay in `transcript` (tests, diagnostics). `on_exit(code, error)` comes once,
after the last output (`error` = it could not start).

## Profiles and launches (`core/terminal_profiles.py`)

`terminal.profiles` is an **object keyed by id** (not a list) so user settings merge into the
built-in profiles field by field. `parse_profiles` → `Profile`; `available(profiles,
platform)`; `default_profile_id` (project.json `terminal.default_profile` → the WSL profile
for a WSL project → `terminal.default_profile` → `powershell` / `shell`);
`claude_profile_id` (project.json `terminal.claude_profile` → `terminal.claude_profile` →
`claude`).

`plan_target(profile, …)` decides *where* it runs via `claude_target.make_target` (kind
`windows` / `wsl` / `posix`; for WSL the distribution and Linux cwd **from the project
path**): shells on the host, `wsl` / `claude` kinds inside the project's distribution for a
WSL project, `run_in` / `distro` override. `plan_launch(…)` builds the PTY launch **only**
through `claude_target.launch_spec` — never a hand-built `wsl.exe` line:

| profile | Windows-drive project | WSL project |
|---|---|---|
| PowerShell | `pwsh.exe -NoLogo` (cwd = project) | same, cwd = the UNC folder |
| WSL | `wsl.exe` (cwd = project; WSL's default distro) | `wsl.exe -d <distro> --cd <linux cwd>` (login shell; variables via `WSLENV`) |
| Claude Code | `claude.exe` (+ bridge env in the env block) | `wsl.exe -d <distro> --cd <cwd> --exec [env K=V …] sh -c LOGIN_SCRIPT u3k claude` |
| Compose Shell | `docker.exe compose exec -w /app/… web sh -c …` (cwd = project) | `wsl.exe -d <distro> --cd <linux root> --exec sh -c LOGIN_SCRIPT u3k docker compose exec …` |

**`compose` profiles** (a shell or a command in a docker compose service) need docker's
answer before they can start — which services exist, which one runs, where the current
folder is inside the container. The manager therefore lets a subsystem **resolve** a kind:
`TerminalManager.add_profile_resolver("compose", resolver)` (the Docker support,
[docker.md](docker.md)), `await resolver(profile, root, folder, options)` →
`ComposeLaunch(service, args, program, workdir, mode, title, paths, container_cwd)` (`paths`:
the service's `ContainerMapper`, for terminal links) on the AsyncRuntime, after the
profile was chosen and before the program is looked up on `PATH` (`launch.program`, i.e.
docker). `compose_command(compose_args, service, command, workdir=…, mode="exec" | "run",
env=…)` builds the arguments: `compose [-f …] exec -w <dir> <service> sh -c 'bash, else
sh'` (`SHELL_FALLBACK`) or `run --rm …`; the profile's `env` goes into the container
(`-e`). `plan_target` starts a compose terminal in the **project folder** (the compose
project) whatever folder it was opened from; `plan_launch(…, compose=launch)` runs
`[docker, *args]` on the host or, for a WSL project, the distribution's `docker` through the
login shell. A compose profile is never the automatic default terminal (only when a
project's `terminal.default_profile` names it). A resolver that raises fails the terminal
with its message. `new_terminal(…, title=…, close_on_exit=…, options=…)`: the tab label,
a per-terminal `close_on_exit` (commands keep their output with `"never"`) and the
resolver's options (service, command, mode). `new_terminal(…, command=(program, *args))` runs
that program (no shell line) where the chosen profile runs: `core.terminal_profiles.
command_profile` turns the profile into a `shell` one with that command (a WSL profile or
a WSL folder: `run_in="wsl"`), a compose profile gets it as the resolver's `command` option
(*Terminal: Run Project Script…* uses it; `core/project_scripts.py` lists the scripts).

`terminal_env` drops variables a terminal must not inherit (`DROPPED_ENV`): `U3K_*`,
`VSCODE_*`, `TERM_PROGRAM*`, `CURSOR_TRACE_ID`, `TERMINAL_EMULATOR`, `__CFBundleIdentifier`
(Claude Code 2.1.332 reads these to decide it runs in VS Code / Cursor / JetBrains: it then
names that IDE, offers to install its extension, shows "Save file to continue…"), the
markers of a parent Claude Code session (`CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT`,
`CLAUDE_CODE_SSE_PORT`, `CLAUDE_CODE_IDE_HOST_OVERRIDE`, `ENABLE_IDE_INTEGRATION`,
`CLAUDE_CODE_SESSION_ID`, `CLAUDE_CODE_CHILD_SESSION`, `CLAUDE_CODE_MESSAGING_*`,
`CLAUDE_PID` …) and `WEBVIEW2_USER_DATA_FOLDER`; the user's own `CLAUDE_CONFIG_DIR`,
provider switches (`CLAUDE_CODE_USE_BEDROCK` …) stay. It sets
`TERM=xterm-256color`, `COLORTERM=truecolor`. A Claude Code terminal's `ClaudeTarget`
carries the `CLAUDE_CONFIG_DIR` of its launch as configured (`config_dir`, unexpanded;
the editor's own variable with `config_inherited`, not for WSL) — the tab's tool tip
(`TerminalManager.tooltip`, `TabItem.tooltip`) and *Claude: Show Bridge Status* show it
with `claude_target.config_dir_label`. Looking programs up on `PATH` reads the file
system, so `TerminalManager` does it in the executor.

## The view (`ui/terminal/view.py`, `data/terminal/`)

**One web view per window, one xterm.js instance per terminal** (of every project). The page
is loaded once (`file:` URL, CSP `script-src 'self'`, no eval, no network — like the Markdown
preview) and driven with `RunScriptAsync` only; `AddScriptMessageHandler("wx")` before
`LoadURL`; calls before `ready` are queued. `EnableBrowserAcceleratorKeys(False)` keeps F5,
Ctrl+F, Ctrl+P … away from the browser engine. `EVT_WEBVIEW_NAVIGATING` is vetoed for
anything but **exactly** the page's own URL (`core/uris.is_page_url`, shared with the
Markdown preview's `is_shell_url`): a `terminal.html` anywhere else — dropped onto the view,
say from a cloned repository — would run without the CSP and get the message bridge;
`http(s)` links go to `open_external`.

JS API (`U3KT.*`, documented at the top of `terminal.js`): `configure`, `setTheme`,
`create(id, {watch, cols, rows})`, `show(id, focus)`, `write({id: [data, seq]})`, `paste`,
`clear`, `copy`, `selectAll`, `report`, `capture`, `dispose`, `links`. Page → host messages:
`ready`, `created` (size after the first fit — the PTY is spawned only then, at the right
size), `data` (input), `resize`, `title`, `key`, `copy`, `paste`, `menu`, `focus`, `screen`,
`links`, `open`, `error`.

**Links.** Each xterm.js instance has a link provider (`registerLinkProvider`): when the
mouse is over a row, the page builds the row's *logical* line (wrapped rows joined, a
string index → cell map), skips lines without `/`, `\` or `.`, and posts `links {id, req,
text}`; `TerminalManager.page_links` runs `links.find_links` (traceback frames, `file:`
URLs, `path:line[:col]`, `path(line,col)`, `path#L12`, bare paths with an extension;
`http(s)` never), maps each candidate with `links.host_paths` — the terminal's
`PathMapper` (WSL: Linux → UNC) with its start folder and the project root as the cwds,
or for a compose terminal the `ComposeLaunch.paths` `ContainerMapper` against
`container_cwd`; network and device paths are dropped (`links.may_probe`, Windows: an
`os.path.isfile` on `\\host\share\…` opens an SMB connection and offers the user's NTLM
credentials — only WSL's `\\wsl.localhost` / `\\wsl$` and the shares of the project root
and the terminal folder pass) — checks the unknown paths with **one** `os.path.isfile` batch in a worker
thread (`run_async`; cache `LINK_CACHE_S` = 10 s, at most 2000 entries) and answers
`U3KT.links(id, req, [{start, end, path, line, col}])`; the page turns them into ranges
of that row (a request unanswered after 3 s yields none). `activate` with Ctrl / Cmd posts
`open {path, line, col}` → `page_open` → `frame.open_at`.

Output is batched per terminal and flushed at most ~60×/s, ≤ 512 K characters per terminal
per script (`core.textops.take_chunks` joins only the queued chunks it sends, not the
whole backlog). There is no back-pressure to the PTY yet: a flood keeps queueing.
xterm.js answers the terminal queries ConPTY / programs send (DA1 `ESC[c`,
DSR …) through `onData`, which goes back to the PTY like typing.

**Keys.** WebView2 runs in its own process: the frame's `EVT_CHAR_HOOK` never sees a key
typed into the page (measured). The page therefore decides: keys the terminal owns
(`services/terminal/keys.terminal_owns_key` — keys without Ctrl / Alt, Escape, Ctrl+letters,
Alt+letters, editing keys) go to xterm.js; the **first keys of all key bindings it does not
own** plus `terminal.editor_keys` (`editor_keys(...)`, sent with `configure`) are posted as
`key` messages and fed to the window's `KeyResolver` (`TerminalManager.page_key`; a pending
chord switches the page to `capture` so the second key comes too). Copy / paste keys are
handled in the page (Ctrl+C copies only with a selection). **Every paste goes through the
host**: the paste keys and the menu post `paste {id}` (the host reads the clipboard), a
paste the browser starts itself (middle click) is caught in the capture phase and posted as
`paste {id, text}` — xterm.js's own paste would write the text unfiltered, only wrapped in
`ESC[200~ … ESC[201~`. `page_paste` removes control characters (`prompt.clean_paste`: C0
except tab / CR / LF, DEL, C1), so a clipboard holding `ESC[201~` cannot end a bracketed
paste early and have the rest run as typed, then calls `U3KT.paste`. Text with a line
break while the program has **not** enabled bracketed paste (`Terminal.modes`, the same
`ModeTracker` as the prompt queue) is asked about first (`terminal.confirm_multiline_paste`,
machine scope so a folder cannot switch it off; `prompt.paste_question` shows the line count
and the first lines; the dialog runs from `dispatcher.post`, after the message handler). Key names come from `event.code`
(layout independent) with a `keyCode` fallback; AltGr characters are text. On Linux / macOS
the frame's hook sees the keys first, so the web view carries `owns_key =
terminal_owns_key` (the REPL pane's pattern) and the page does not forward
(`forwardKeys` false) — not verified on those platforms yet.

## The manager (`ui/terminal/manager.py`)

`frame.ext.get("terminal")` → `TerminalManager`, which keeps the public methods and delegates
to collaborators that hold the manager (`m`) as their dependency: `Launcher` (`launch.py`),
`PromptQueue` (`prompts.py`), `LinkChecker` (`linkcheck.py`) and `TabViews` (`tabviews.py`);
the value types are in `model.py`. A `Terminal` goes `resolving` (profile,
project.json, `PATH` lookup in the executor) → `waiting` (for the page's size and the launch
hooks) → `running` → `exited` / `failed`.

- **Pane**: `PaneSpec("terminal", "Terminal", "bottom", (700, 260), visible=False)`; the tab
  strip shows the current project's terminals; `on_shown` refreshes and (setting
  `terminal.start_on_show`) starts the default profile in a project without a terminal,
  0.2 s later (never during the first paint). Nothing heavy is imported at startup: the web
  view, xterm.js, `wx.html2`, pywinpty and the session code load with the first terminal.
- **Pinned alive** (ARCHITECTURE §7): `WorkspaceHook(keep_alive=has_live_process,
  close_warnings=running_claude, shown=…, discarded=…)`. Parking a project hides its tabs;
  its xterm.js instances keep receiving output (no replay buffer needed; a TUI repaints on
  the next resize). `discarded` closes ended terminals of a freed workspace. `on_close` kills
  every tree. `project_badge(root)` marks projects in the switcher (`project.switch`).
- **Claude Code targets**: the window's `TargetRegistry` is `frame.ext.get("claude_targets")`
  (provided by whichever subsystem installs first). For a Claude Code terminal the manager
  adds `ClaudeTarget` (from `plan_target`) **before** the spawn, then runs every **launch
  hook** — `add_launch_hook(hook)`, `hook(target, proceed)`: the IDE bridge starts its server,
  completes the target (`registry.update(target.with_bridge(…))`) and calls `proceed()`; the
  spawn waits for all hooks, at most `terminal.claude.bridge_timeout_s`. The launch then uses
  the registry's current target (`launch_spec` merges `bridge_env`). After the spawn
  `with_pid(pid)`; when the process ends the target is removed.
- Other helpers for the bridge / actions: `claude_targets(root)`, `start_claude(root)`,
  `terminal_for_target(target)`, `reveal(terminal_id, focus=…)`.
- **Views of a tab** (*Console* | …): `add_tab_view(TabView(key, title, window, applies,
  shown=, focus=, console_mark=, left=))` offers a window (a child of the Terminal pane) in
  the tabs of the terminals `applies(terminal)` accepts — the Agent changes list for Claude
  Code terminals ([agent-changes.md](agent-changes.md#the-pane-uiagent_changespanepy-reviewpy-workpy)).
  While the current terminal has views the pane shows `ui/bottom_tabs.BottomTabs` at its
  bottom (the control of the preview bar's *Edit* | *Preview*); `TerminalPane.show_views`
  shows the console's web view **or** the chosen window — the web view is hidden, never
  destroyed, so xterm.js keeps receiving output. Which view a terminal's tab shows is kept
  per terminal (`tab_view_of`, dropped with the terminal; not saved in the session);
  `show_tab_view(terminal_id, key)` / a click (`strip_action("view", key)`) change it,
  `tab_view_visible(key)` answers "on screen now" (pane shown + current terminal shows it),
  `refresh_tab_views()` re-reads titles and marks (called by `refresh()` and by a view whose
  title changed) and calls `shown()` of the current terminal's views while the pane is
  shown (their tab is on screen: the view or only its label) — like a pane's `on_shown`. The
  rules are pure: `core/terminal_views.py` (`shown_key`, `tab_labels`: no tabs without
  views; *Console* first; `Console ●` when a view says its covered console wants the user).
  `focus()` gives the keyboard to what the tab shows.

## PromptSink (`send_when_idle`)

`TerminalManager.send_when_idle(target, text, queue=True, if_input="refuse") -> SendResult`
— the Claude actions' only way into Claude Code. **One action = one prompt**, submitted:

- `sent` — idle at an **empty** prompt: `text` is written as **one bracketed paste**
  (`ESC[200~ … ESC[201~` when the program enabled mode 2004 — `ModeTracker` follows its
  output), control characters stripped like a user's paste (`clean_paste`: the text cannot
  end the paste or inject sequences or keys),
  line breaks as `\r` inside the paste (Claude Code keeps them as text); a **trailing line
  break submits**: Enter (`\r`) is written as its own keystroke
  `terminal.claude.submit_delay_ms` after the paste and only once Claude Code's echo has
  been quiet `SUBMIT_SETTLE` (0.1 s, at most 2 s more). Verified with the real 2.1.332 TUI
  (`tests/manual/claude_tui_probe.py`): one-line and two-line pastes are submitted, the
  typed `@README.md#L1` is read like an at-mention;
- `queued` — busy (working, still printing, starting, just took our last prompt): the prompt
  **waits** — one per terminal (`Terminal.waiting`; a newer one replaces it: `replaced`),
  it expires after `terminal.claude.queue_timeout_s`, checked on every screen report and
  every 0.25 s; `waiting_prompts()`, `cancel_waiting(terminal_id=None)`,
  `on_prompt_event(listener)` (`PromptEvent` `queued` / `sent` / `expired` / `cancelled` /
  `dropped` / `failed`) let the actions show it in the status bar. When the input shows
  text by the time it is idle, the waiting prompt is **dropped**, never appended — with
  `if_input="replace"` only text other than the draft seen when it was queued
  (`_Waiting.draft`) drops it;
- `input` — the input already holds `draft` (`if_input="refuse"`): nothing typed; the
  caller asks the user and calls again with `if_input="replace"` or `"append"` (a space +
  the paste). The Claude actions pass `replace` at once (`claude.confirm_replace_input`
  false, the default). **Replace**: the clear keys `terminal.claude.clear_input_keys`
  (Escape, Escape `CLEAR_KEY_DELAY` apart — Ctrl+L did *not* clear it in 2.1.332) are typed
  only when there is a draft — on an input without typed text Escape twice opens Claude
  Code's **Rewind** dialog, which swallowed the paste (the "Replace did nothing" bug: the
  IDE chip was read as a draft); then the paste waits for a screen report newer than the
  last key (asked for as soon as the redraw settled) that shows the empty input — a
  dialog instead → one Escape closes it, still text or no report within
  `CLEAR_VERIFY_MAX` (3 s) → nothing pasted; both emit `PromptEvent("failed", reason)`;
- `refused` — no such terminal, not Claude Code, the process ended, a dialog / menu on the
  screen, *Not logged in*, the user typing there, or busy with `queue=False`.

**The idle heuristic** (`services/terminal/prompt.IdleTracker.state` → `IdleState(kind:
idle | wait | input | typing | blocked, reason, draft)`). Claude Code is an Ink TUI: it
hides the real cursor and draws its own, so the cursor position says nothing. Idle means:
(1) no output for `terminal.claude.quiet_ms` (the spinner redraws several times a second
while it works) and no prompt typed by us within it (`typed()` → `wait`, not `typing`);
(2) a **screen report** newer than the last output (the page sends the visible lines
`quiet_ms` after the output settles — only for Claude Code terminals — or on request) with
no line matching `terminal.claude.busy_pattern` (`esc to interrupt`, or the spinner's
`… (12s`), none matching `terminal.claude.not_ready_pattern` (`Not logged in` →
`blocked`), and the **input box**: the bottom-most pair of rule lines (`────`, or a `╭──╮`
/ `╰──╯` box) among the last 12 non-empty rows whose first inner line matches
`terminal.claude.prompt_pattern` (`❯` / `>`); its text after the marker (further lines
joined) must be empty in the report's `solid` lines, which blank every dim or grey cell
(bright black, the 256-colour greys, low-saturation RGB greys), so a grey placeholder
counts as empty, and so does Claude Code's **IDE context chip** at the start of the input
line (`[⧉ In views.py]`, `[⧉ 3 lines selected]` — blue, so not blanked; removed with
`terminal.claude.context_chip_pattern`); (3) no keystroke by the user for `quiet_ms`
(else `typing`). Menus — the
folder-trust question (`❯ No, exit`), the onboarding theme picker (`❯ ✔ Auto …`), permission
questions — use the same `❯` but are not framed by two rules: `blocked`. Fixtures of the
real 2.1.332 screens are in `test_terminal_prompt.py`.

## Tests

- `tests/core/test_terminal_views.py`, `tests/ui/test_terminal_tab_views.py` (no window:
  fake frame and pane) — the views of a tab: only terminals a view applies to get the bottom
  tabs, each terminal remembers its view, labels and the dot, a hidden pane, another
  project, a closed terminal, a removed view.
- `tests/services/terminal/test_terminal_pty.py` — real processes: output + exit code, `cmd
  /c echo`, missing program, cwd + Unicode, write + resize (child reports its size), kill
  tree (a grandchild's heartbeat file stops), back-pressure, transcript bound, command lines.
- `tests/services/terminal/test_terminal_prompt.py` — the idle heuristic (also on the real
  2.1.332 screens), mode tracking, paste payload, key policy, theme.
- `tests/services/terminal/test_terminal_links.py` — link candidates, path mapping per
  terminal kind (host, WSL, compose).
- `tests/core/test_terminal_profiles.py` — parsing, default / Claude profile per project,
  launches (WSL login shell, Claude Code in WSL with `env K=V` / `WSLENV`, `run_in`, posix).
- `tests/ui/test_terminal.py` — real window + web view: the lazy pane, a Python one-liner whose
  output is read back from xterm.js (`report` → `screen`), several terminals and kill,
  exit / `close_on_exit`, missing program, profile picker, park / resume with keep_warm 0
  (process alive, output while parked), close warning for Claude Code, launch hooks + bridge
  env, `claude.config_dir` from the settings / project, PromptSink with a fake PTY (one
  waiting prompt that is replaced, expires, is cancelled or dropped; a non-empty input,
  replace with Escape Escape and the cleared screen checked (Rewind closed, text that stayed
  never mixed), the IDE chip alone never cleared, a waiting replace keeping text typed
  meanwhile; append; dialogs and typing refused; bracketed paste + Enter),
  the active target following the focus, links (existence check, cache, open at the line).
- `tests/manual/claude_tui_probe.py` — the real Claude Code TUI with an empty temporary
  `CLAUDE_CONFIG_DIR`: its screens through the heuristic, paste + Enter submits, Escape
  Escape clears (`uv run --with pyte python tests/manual/claude_tui_probe.py`); with
  `--chip-only` only the bridge part (nothing submitted): the IDE chip after
  `selection_changed`, Escape Escape on the chip alone → Rewind, replace = clear keys →
  cleared screen (chip kept) → paste.
