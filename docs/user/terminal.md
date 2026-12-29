# Terminal and Claude Code

The **Terminal** pane (bottom by default; dock it anywhere or float it like every pane) holds
any number of terminals — PowerShell, a WSL shell, your own shells and programs, and
**Claude Code**. Each terminal runs a *profile*; a new terminal opens in the project folder.

| Action | Key / command |
|---|---|
| Show the terminal / back to the editor | **Ctrl+`** — *Terminal: Toggle Terminal* |
| New terminal with the project's default profile | **Ctrl+Shift+`** — *Terminal: New Terminal (Default Profile)* |
| New terminal, choose the profile | *Terminal: New Terminal…* (or **▾** in the pane) |
| New PowerShell / WSL / shell | *Terminal: New PowerShell*, *New WSL*, *New Shell* |
| Start Claude Code | *Terminal: New Claude Code* |
| Run a script of `package.json` / `composer.json` | *Terminal: Run Project Script…* |
| Kill the shown terminal (its whole process tree) | *Terminal: Kill Terminal* (or **✕**) |
| Clear the screen and scrollback | *Terminal: Clear* |

The same commands are in the **Terminal** menu. In the pane: click a tab to show that
terminal, middle-click to kill it (an ended one: to close it), right-click for its menu; **+**
starts the default profile. When a program ends, its tab says *(exited)* and keeps the output
(setting `terminal.close_on_exit`: by default a tab closes by itself only when its program
ended with exit code 0).

Everything in the right-click menu is also a command (palette, keybindings): *Terminal: Copy*,
*Paste*, *Select All*, *Clear*, *Kill Terminal*, *Next Terminal* and *Previous Terminal*
(none has a default key: in the terminal the keys belong to the program). *Terminal: Switch
View…* (`terminal.switch_view`, argument `view`) does what a click on the bottom tabs of a Claude
Code terminal does (*Console*, *Agent changes*): it lists the views of the tab, or shows the
one you name.

## Keys inside the terminal

While a terminal has the focus it gets what a shell or a TUI needs: typing, Enter, **Escape**
(Claude Code: interrupt), arrows, Tab, Backspace, **Ctrl+letters** (Ctrl+C, Ctrl+D, Ctrl+R,
Ctrl+L, Ctrl+K …), **Alt+letters**, Ctrl+arrows. Every *other* key that has a binding stays an
editor shortcut — Ctrl+Shift+P (commands), Ctrl+Tab, F-keys, Alt+1 …, Ctrl+` — so you can leave
the terminal without the mouse. To keep more keys for the editor (e.g. Ctrl+P for Goto
Anything, or Ctrl+K to start Ctrl+K chords from inside the terminal), list them in
`terminal.editor_keys`: `"terminal": {"editor_keys": ["ctrl+p", "ctrl+k"]}`.

Copy and paste:

- **Ctrl+C** copies when text is selected, otherwise it is Ctrl+C for the program (interrupt);
  **Ctrl+Shift+C** / Ctrl+Insert always copy.
- **Ctrl+V**, Ctrl+Shift+V, Shift+Insert paste (as one *bracketed paste* when the program
  asked for it, so a shell or Claude Code never runs pasted lines one by one). Control
  characters in the pasted text (escape sequences, Ctrl+C, Backspace …) are removed: only
  text, tabs and line breaks reach the program, so copied text cannot press keys for you.
- Pasting **several lines** into a program that did *not* ask for bracketed paste (for
  example cmd.exe or Windows PowerShell) asks first and shows the first lines: there every
  line break presses Enter, so each line would run as a command at once. Turn the question
  off with `"terminal": {"confirm_multiline_paste": false}` in your settings.
- Right click: Copy, Paste, Select All, Clear, New Terminal, Kill.

Colours follow the editor theme (a theme may set `terminal_red`, `terminal_bright_blue` … in
its `ui` section); font and size follow the editor unless `terminal.font_face` /
`terminal.font_size` are set.

## Profiles

A profile is a program + arguments, a folder, environment variables, a name and an icon.
The built-in ones:

| Profile (id) | Where | Runs |
|---|---|---|
| PowerShell (`powershell`) | Windows | PowerShell 7 (`pwsh.exe`) when installed, else Windows PowerShell |
| WSL (`wsl`) | Windows | a WSL shell — see [Projects inside WSL](#projects-inside-wsl) |
| Shell (`shell`) | Linux, macOS | your login shell (`$SHELL -l`) |
| Claude Code (`claude`) | everywhere | the `claude` CLI — see [Claude Code](#claude-code) |
| Compose Shell (`compose`) | everywhere | a shell inside a docker compose service of the project — see [Docker](docker.md#a-shell-in-a-container) |

Add your own in your settings (*Preferences: Open User Settings*); they are merged with the
built-in ones, and changing a field of a built-in profile changes only that field:

```jsonc
"terminal": {
  "profiles": {
    "python": { "name": "Python", "command": ["python"], "args": ["-q"] },
    "gitbash": { "name": "Git Bash", "command": ["C:/Program Files/Git/bin/bash.exe"], "args": ["-l"] },
    "debian": { "name": "Debian", "kind": "wsl", "distro": "Debian" },
    "powershell": { "args": ["-NoLogo", "-NoProfile"] },   // change a built-in one
    "wsl": { "enabled": false }                           // hide a built-in one
  }
}
```

Every field (`name`, `kind`, `command`, `args`, `cwd`, `env`, `icon`, `platforms`, `run_in`,
`distro`, `enabled`; `service` for compose profiles) is described in the [settings reference](reference/settings.md) under
`terminal.profiles.powershell.*`. `command` may list several programs — the first one found
on `PATH` is used (`$VAR` / `${VAR}` are expanded).

**Which profile a new terminal uses** (*New Terminal (Default Profile)*, **+**, Ctrl+`):

1. the project's own choice in `.untitled/project.json`:
   `{"terminal": {"default_profile": "wsl"}}`;
2. for a project **inside WSL**: the WSL profile — in the project's distribution;
3. the setting `terminal.default_profile`;
4. PowerShell on Windows, your shell on Linux / macOS.

Showing the Terminal pane in a project that has no terminal yet starts one with that profile
(setting `terminal.start_on_show`).

## Project scripts

*Terminal: Run Project Script…* lists the `"scripts"` of the `package.json` and the
`composer.json` **nearest to the active file** (looking from its folder up to the project
folder; without an open file, the project folder's) with the command each one runs, and
starts the one you pick in a **new terminal tab**:

- `package.json` scripts run as `<manager> run <name>`: **pnpm**, **yarn** or **bun** when
  their lock file (`pnpm-lock.yaml`, `yarn.lock`, `bun.lock` / `bun.lockb`) lies next to the
  `package.json` or in a folder above it up to the project folder (workspaces keep it
  there), else the manager named by a `"packageManager"` field found the same way (the
  nearest wins), else **npm**;
- `composer.json` scripts run as `composer run-script <name>`; Composer's own event hooks
  (`post-install-cmd` …) are not listed.

The tab opens in the folder of the file that declares the script, uses the project's
terminal profile: when that is a WSL profile (the default for a [WSL project](#projects-inside-wsl))
the script runs inside WSL, when it is a `compose` profile, in its service and keeps the output when the script ends. The command can
also be run with a script name (`{"name": "build"}`), e.g. from a key binding.

A script is a program the project chose, so in a folder that is **not trusted** the editor
first asks whether to trust it (*Project: Trust This Folder*). Script names are handed to the
program as one argument each, never through a shell line; a name that starts with `-` or
holds a control character is not offered. A manifest that is not valid JSON (or is larger
than 4 MB) is reported in the status bar instead of listed. Based on untitled3000#10 by
bstaniszczak.

## Projects inside WSL

For a project opened from `\\wsl.localhost\<distro>\…` (or `\\wsl$\<distro>\…`) the terminal
runs **inside that distribution** — never in WSL's default one:

- the default profile is the distribution's **login shell in the project's Linux folder**
  (`wsl.exe -d <distro> --cd /home/you/project`);
- **Claude Code** runs the distribution's own `claude` (its own installation and login),
  started through your login shell, so a `claude` installed with npm / nvm or the native
  installer is found on the `PATH` your `~/.profile` / `~/.bashrc` set up. If it is not
  installed there, the terminal says so (exit code 127) — install it inside the
  distribution; the Windows `claude` is never used silently.

Both can be changed per project in `.untitled/project.json` — e.g. Windows PowerShell and the
Windows Claude Code for a WSL project:

```jsonc
{
  "terminal": {
    "default_profile": "powershell",
    "claude_profile": "claude_windows"
  }
}
```

with a profile `"claude_windows": {"name": "Claude Code (Windows)", "kind": "claude",
"run_in": "windows"}` in your settings. The other way round, `"run_in": "wsl"` with a
`"distro"` runs a profile inside WSL for a project on a Windows drive (its folder is reached
through `/mnt/<drive>/…`). A stopped distribution is started by the first terminal (that can
take a few seconds).

## Claude Code

*Terminal: New Claude Code* starts the real **Claude Code** CLI (`claude`) in the project
folder — with your own login (Pro / Max subscription or API key, set up in Claude Code
itself); the editor never stores tokens and never calls the API itself. `claude` has to be
installed (see Claude Code's documentation); the command is the `claude` profile's
`command` (change it there if yours lives elsewhere, or add arguments such as
`"args": ["--continue"]`). When it is not installed, the Claude Code profile and *Terminal:
New Claude Code* are not offered (setting `claude.enabled`; see
[Without Claude Code installed](claude-code.md#without-claude-code-installed)).

Each Claude Code terminal is known to the editor's Claude Code integration (the IDE bridge,
the [Claude actions](claude-actions.md)): a prompt sent from the editor is pasted into the
project's Claude Code and submitted (Enter) only while Claude Code **waits at its empty
prompt**. While it works, one prompt waits (shown in the status bar, click to cancel); a
question or dialog on its screen, *Not logged in*, or text you typed into its input stop
it with a message instead. How that is recognised — output quiet for
`terminal.claude.quiet_ms`, no spinner (`terminal.claude.busy_pattern`), the input box
between two `────` lines with an empty `❯` line (`terminal.claude.prompt_pattern`) — can
be tuned in `terminal.claude.*` if a Claude Code update changes its screen.

A Claude Code terminal has two tabs at the bottom of the pane: **Console** (Claude Code
itself) and **Agent changes** — the files Claude Code changed, to review, accept or revert
(see [Agent changes](agent-changes.md#the-list)). Claude Code keeps running while you look
at the list; a dot on *Console* then says that it waits for you.

A Claude Code terminal gets `CLAUDE_CONFIG_DIR` (another Claude Code login /
configuration) from its profile's `env`, the project, or `claude.config_dir` — see
[Claude Code](claude-code.md#another-claude-code-login-or-configuration-claude_config_dir).
Terminals never inherit the variables that would make programs think they run inside
another IDE's terminal (`TERM_PROGRAM`, `VSCODE_*` …) or inside a Claude Code session
the editor was started from.

## File links

Paths in a terminal's output are links: hold **Ctrl** (**Cmd** on macOS) and click to open
the file in the editor at that line — underlined while the mouse is over them.

- `path:line`, `path:line:column`, `path(line,column)`, `path#L12`, and paths without a
  line (`feeds/views.py`); absolute (`D:\work\a.py`, `/home/me/a.py`) or relative to the
  terminal's folder or the project;
- `file:///…` URLs;
- Python tracebacks: `File "/app/catalog/pricing.py", line 42`.

Only files that exist become links (checked in the background). Each terminal reads its
own paths: a WSL terminal prints Linux paths (`/home/me/proj/x.py` opens
`\\wsl.localhost\<distro>\home\me\proj\x.py`), a compose terminal prints paths inside the
container (`/app/x.py` opens the project file the service's bind mount puts there — files
only in the image, such as installed packages, are not links). Web addresses are not
opened from the terminal.

On Windows, paths on a network share (`\\server\share\x.py`, `file://server/…`) are not
links: checking whether such a file exists would connect to that server (and offer it your
Windows login) just because the mouse passed over a line. WSL paths stay links, and so do
paths on the share your project or the terminal's folder is on.

## Terminals keep running when you switch projects

Switching projects (Ctrl+Alt+P) **never stops a terminal**: the project you leave is only
hidden, its programs keep running and their output keeps arriving — a Claude Code session in
the middle of a task carries on, and when you come back its screen is exactly where it is
now. A project with a running terminal is never unloaded to save memory
(`projects.keep_warm` does not apply to it), and the project switcher marks it
(*● 2 terminals running*, *● Claude Code running*).

Terminals stop when you kill them, or when you close the window — closing asks first while
Claude Code is running in one of its projects. Killing a terminal ends its program **and
everything it started** (on Windows also when the editor itself crashes).
