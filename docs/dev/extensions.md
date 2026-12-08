# Window extension points

`ui/main_frame.py` is the place everything meets, which makes it the place where parallel
work collides. A feature area that needs panes, status-bar fields, context keys, menu
entries or per-project processes therefore plugs into the window as a **subsystem**
instead of being wired into `main_frame.py`. MicroPython is built this way
(`ui/micropython/subsystem.py`) and serves as the example.

## A subsystem

A module listed in `SUBSYSTEMS` (`ui/subsystems.py`) — adding one is a new package plus
one line there:

```python
CONTEXT_KEYS = {"terminal_focus": "true when the focus is in a terminal"}  # documented keys
COMMANDS = commands  # optional: a CommandSet registered with the built-in commands

def install(frame: MainFrame) -> None:  # once per window, while the window is built
    ext = frame.ext
    view = TerminalPane(frame)
    ext.add_pane(PaneSpec("terminal", "Terminal", "bottom", (700, 260), visible=False),
                 view, on_shown=view.ensure_built)
    ext.add_status_field(StatusField("terminal", 140, order=30,
                                     menu=lambda: [("New Terminal", "terminal.new")]))
    ext.add_context_keys(lambda focus: {"terminal_focus": view.has_focus(focus)})
    ext.add_workspace_hook(WorkspaceHook(keep_alive=terminals.has_live_process,
                                         close_warnings=terminals.running_claude))
    ext.add_menu([MenuContribution("View", "terminal.toggle", caption="Terminal")])
    ext.on_theme(view.apply_theme)
    ext.on_close(terminals.kill_all)
    ext.provide("terminal", terminals)  # commands: ctx.window.ext.get("terminal")
```

Keep the module light (it is imported at startup and by `tools/gen_docs.py`); import the
heavy parts inside `install`. `install` runs after the built-in panes and before the
status bar, menus and the built-in default layout are made, in `SUBSYSTEMS` order.

## The extension points (`frame.ext`, `ui/extensions.py`)

| Point | API | Notes |
|---|---|---|
| Panes | `add_pane(spec, window, on_shown=…)` | `PaneSpec` (`ui/panes.py`) = default dock side, size, layer / row / position. The layout is saved per project with every other pane (AUI perspective; a pane missing from an old layout keeps its default placement). `on_shown` runs after each layout change while the pane is visible — build the content lazily there. Toggle command: `frame.panes.toggle(name)` + `frame.after_layout_change()`. |
| Status fields | `add_status_field(StatusField(name, width, order, collapse_when_empty, on_click, menu))`, `frame.ext.status.set(name, text)` | After the built-in fields (message … git), sorted by `order` (MicroPython board 10, debug session 20, Claude Code bridge 40, review requests waiting for me 50 — `ui/forge/inbox.py`, registered by the forge bridge after the subsystems; plugins' fields `plugin:<plugin>.<name>` from `ctx.status_field`, added to every window by `ui/plugins/subsystem.py`). A click on a non-empty field calls `on_click(pos)` or pops up `menu()` = `[(label, command id)]`. Texts may be set before the status bar exists. |
| Context keys | `add_context_keys(provider)` | `provider(focus) -> dict` for `when` clauses; evaluated on every key press — keep it cheap. Document every key in the module's `CONTEXT_KEYS` (`tests/ui/test_docs.py`; the generated key reference lists them). |
| Workspace hooks | `add_workspace_hook(WorkspaceHook(shown, parked, discarded, keep_alive, close_warnings))` | `shown(root, warm)` after a project became visible (warm = resumed, else restored from disk); `parked(root)` on a switch away; `discarded(root)` when a parked workspace is freed; `keep_alive(root)` pins it (parked even with `projects.keep_warm` 0, never freed, not counted against `keep_warm` — ARCHITECTURE §7); `close_warnings()` → reasons to confirm before the window closes. `root` is `None` for the no-project window. |
| Menus | `add_menu([MenuContribution(menu, command, args, caption)])` | Merged like a plugin manifest's `menu` (`core/plugin_manifest.merge_menu`): appended after a separator to that top-level menu, or a new menu before Preferences and Help (`order_menus` keeps those two last in every menu bar). |
| Editor right-click menu | `add_editor_menu(provider)` | `provider(view)` → one group of `editor_menu.Entry` items (`Entry(command, enabled, args=…, label=…)`, `Entry.submenu(label, children)`, `None` = separator) or `None` for nothing; called each time the menu opens, after the caret moved to the clicked spot — keep it cheap (no I/O, no waiting for a server). Groups follow the built-in ones (undo … code review) in registration order, separated by lines; an empty submenu is left out. Items run with `source="context_menu"`; a submenu binds its own items. |
| Theme, layout, close | `on_theme(fn)`, `on_layout_change(fn)`, `on_close(fn)` | `on_close` runs once while the window is destroyed (after the session was saved). |
| Services | `provide(name, obj)`, `get(name)`, `has(name)` | The subsystem's per-window object for its commands and for other subsystems. |

Every registration returns a `Disposable` (except panes, which live as long as the
window). Everything runs on the GUI thread; exceptions propagate like any other wx handler.

Tests: `tests/ui/test_extensions.py` installs `tests/ui/dummy_subsystem.py` (a pane, a
status field with a menu, a context key, a workspace hook, a menu entry, a command) and
drives park / resume / eviction / close through it.

## The terminal ↔ Claude Code seam (`core/claude_target.py`)

The integrated terminal starts the real `claude` CLI; the IDE bridge is the MCP server it
talks to. They share one wx-free contract (ARCHITECTURE §9b):

- `make_target(project_root, terminal_id, cwd=…, kind=…, distro=…)` → `ClaudeTarget`
  (kind `windows` / `wsl` / `posix`; for WSL the distribution and the Linux cwd **from the
  project path**); `with_pid`, `with_bridge(BridgeEndpoint(port, token, bind, connect),
  lock_file)`; a `TargetRegistry` per window where the bridge and the action UI find them.
- `PathMapper` (`core/paths.py`; still importable from `core.claude_target` until 0.10.0) — `to_target` / `to_host` for every protocol path (UNC `\\wsl.localhost\…`
  and `\\wsl$\…` ↔ Linux, drive paths ↔ `/mnt/<drive>`; identity elsewhere).
- `bridge_env(target)` (`CLAUDE_CODE_SSE_PORT`, `ENABLE_IDE_INTEGRATION`, for WSL
  `CLAUDE_CODE_IDE_HOST_OVERRIDE`; never the token)
  and `launch_spec(target, argv, base_env=…, env_via="argv" | "wslenv", login=True)` → the
  PTY's argv / environment block / cwd (WSL: `wsl.exe -d <distro> --cd <cwd> --exec …`,
  through the login shell).
- `lock_dir` / `lock_file_path` / `lock_file_content` — `~/.claude/ide/<port>.lock`
  (Windows `%USERPROFILE%`, WSL the distribution's `$HOME` through `\\wsl.localhost`;
  `runningInWindows: true` for WSL targets).
- `choose_transport(kind, networking_mode=…, host_ip=…)` — loopback, or the Windows host
  address for a NAT-mode WSL VM; never `0.0.0.0`. The inputs come from
  `services/wsl_env.ENVIRONMENT.detect(distro)` → `WslNetwork.transport()`
  ([WSL networking](wsl-networking.md)).
- `PromptSink.send_when_idle(target, text, queue=True) -> SendResult` (`sent` / `queued` /
  `refused`) — implemented by the terminal; `RefusingPromptSink` until then.

What Claude Code does on its side (lock directories, fields, host choice, stale-lock
cleanup, the handshake) was verified against Claude Code 2.1.332 and is listed in the
module docstring and in [WSL networking](wsl-networking.md#what-claude-code-does-21332);
what is still `UNVERIFIED` is marked there — re-check it when the pinned version changes.

The bridge side is built: [Claude Code IDE bridge](claude-bridge.md) (the registry is
`frame.ext.get("claude_targets")`, the bridge service `frame.ext.get("claude_bridge")`).

## The Claude actions (`ui/bridge/actions/`)

A subsystem like any other (`subsystem.py`): the *Claude* submenu through
`add_editor_menu`, the prompt box (`prompt_bar.py`, a strip added below the find panel in
`frame.center`'s sizer), the context key `claude_available`, the commands `claude.ask`,
`claude.run_preset` (`name`; none = a picker) and `claude.mention_selection`. Its
per-window object is `frame.ext.get("claude_actions")` (`actions.py`); the pure part —
the scope at the caret, presets, placeholders, history, target choice — is `model.py`.

The scope: the main selection, else the innermost function / method / class … containing
the caret in `frame.symbols` (LSP `documentSymbol`, else the Python / Markdown outline;
requested with a callback, never waited for), else the caret's line.

It finds the other subsystems by name when an action runs and works without them (a
status-bar hint, a `RefusingPromptSink`):

| Service | Used as |
|---|---|
| `claude_targets` | a `TargetRegistry`: `for_project(frame.project_root)` (oldest first), `get(terminal_id)` to check the target still runs before sending |
| `terminal` | a `PromptSink`: `send_when_idle(target, text, queue=True) -> SendResult` (or a `prompt_sink` attribute holding one); optional `reveal(terminal_id, *, focus: bool)` brings that terminal to the front |
| `claude_bridge` | `at_mention(target, path, line_start, line_end)` — `path` the editor path (map it with `target.mapper`), lines **0-based, inclusive** |
| command `terminal.new_claude` | offered by the "Start Claude Code in the terminal first" status message when it is registered |

Sending = `at_mention` (when the bridge is there and the file has a path), then
`send_when_idle`; `sent` / `queued` / `refused` end up in the status bar, and the terminal
is revealed unless refused. Several targets: the one used last while it runs, else a quick
panel (newest first).

Tests: `tests/ui/test_claude_actions_model.py` (pure), `tests/ui/test_claude_actions.py`
(fakes of the three services provided through `frame.ext`).

### Showing or hiding the Claude integration (`claude.enabled`)

The same subsystem installs `ui/bridge/presence.py` — `frame.ext.get("claude_presence")`,
one `ClaudePresence` per window — and the context key `claude_enabled`. The decision is
pure: `core/claude_presence.is_visible(enabled, found, running)` (vectors in
`tests/vectors/claude_presence/`): `claude.enabled` `true` / `false` win, `"auto"` hides
only on a `"missing"` answer (`"unknown"` = not answered yet or WSL failed → shown), and
a Claude Code terminal running in the current project (a target in `claude_targets`, or
`TerminalManager.claude_running(root)` while it starts) always shows it.

The answer comes from `services/claude_install.ClaudeDetector` (no wx; the shared
`DETECTOR`), on the async loop:

- **where** — `core/claude_presence.claude_site(...)`: the terminal's own
  `claude_profile_id` + `plan_target`, read in a worker thread (the project's
  `.untitled/project.json` is read there); `host` (the profile's command alternatives),
  `wsl` (the distribution + program) or `none`;
- **host** — `services/terminal/pty.find_program` on each alternative (the terminal's
  lookup: `PATHEXT`, npm's `claude.cmd`), in a thread, never cached;
- **WSL** — `services/wsl.PROGRAMS.probe(distro, program, login=True)`: `wsl.exe -d
  <distro> --cd / --exec env sh -c LOGIN_SCRIPT u3k sh -c 'command -v "$1"' u3k claude`
  (the login shell's `PATH`, never runs `claude`); exit 0 → found (the last output line is
  the path), 1 / 127 → `missing`, anything else → `unknown`. Cached per (distribution,
  program, login) for the run; `ClaudeDetector.forget(site)` drops that distribution.

When it runs: only with `"auto"`, debounced (`DEBOUNCE_S`) after the window is built, a
workspace is shown (project switch / startup: so a WSL project probes its distribution
only once it is opened), and on changes of `claude.enabled`, `terminal.claude_profile` or
`terminal.profiles.*`. `claude.check_installation` runs it at once with `report=True`
(forgets the cached WSL answer, writes `describe(...)` to the status bar). The GUI thread
reads two settings and submits the job — nothing else at startup.

Gates (all through `presence.claude_shown(window)`, `True` without the service): the
editor menu provider (`ClaudeActions.menu_group` returns `None`), the `is_enabled` of every
`claude.*` command except `claude.check_installation` and of `terminal.new_claude`
(hidden from the palette, greyed in the menu bar, not run from keys),
`TerminalManager.picker_profiles()` (the *New Terminal…* picker and the pane's + menu drop
`kind: "claude"` profiles and the `terminal.claude_profile` one; `terminal.new` with an
explicit `profile` still works) and the two status fields (`claude_prompt`, `claude`: empty
text; `presence.on_change` refreshes them).

Tests: `tests/core/test_claude_presence.py`, `tests/services/test_claude_install.py` (fake
`find_program`, fake `wsl.exe`), `tests/ui/test_claude_presence.py`; the GUI fixture
`u3k` replaces `claude_install.DETECTOR` with `tests/ui/conftest.FakeClaudeInstall`
(answers `"found"`; the `claude_install` fixture changes it) — GUI tests never look at the
real `PATH` or WSL.
