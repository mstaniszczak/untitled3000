# Debugging

Untitled 3000 debugs Python programs with **debugpy**, which comes with the editor — your
project does not need to install it. Language packs add debuggers for other languages
(C and C++: the `cpp` pack with **lldb-dap** or gdb, see [C and C++](cpp.md)); everything
below about breakpoints, panes and keys applies to them too. The program runs with your project's Python (see
"Which Python?" below). Everything is in the **Debug** menu; the keys are the ones VS Code
uses.

## Quick start

1. Open the project folder and the Python file you want to debug.
2. Click in the narrow margin **left of the line numbers** (or press **F9**) to set a
   breakpoint: a red dot with a **B** (so it is never mistaken for the error dot of the
   problems gutter).
3. Press **F5**. The first time, pick a configuration — *Python: Current File* runs the
   active tab's file. The choice is remembered for the project, so later F5 starts it
   directly (**Debug → Select and Start Configuration…** picks another one).
4. When the program reaches the breakpoint it pauses: the line gets a yellow arrow and
   background, and the debug panes show where it is (**Call Stack**), what the variables
   hold (**Variables**, **Watch**) and its output (**Debug Console**).
5. Step with **F10** (over), **F11** (into), **Shift+F11** (out); **F5** continues,
   **Shift+F5** stops, **Ctrl+Shift+F5** restarts.

Modified files are saved before the program starts (setting `debug.save_before_start`).

## Keys

| Key | Command |
|---|---|
| F5 | Start debugging; continue while paused (in the file tree F5 still refreshes it) |
| Ctrl+F5 | Run without debugging (breakpoints ignored, output in the Debug Console) |
| Shift+F5 | Stop |
| Ctrl+Shift+F5 | Restart (same configuration and inputs) |
| F6 | Pause the running program (a debugger that cannot, e.g. PHP with Xdebug: the menu item and button are greyed out and F6 says so in the status bar) |
| F10 / F11 / Shift+F11 | Step over / into / out |
| Ctrl+F10 | Run to the caret's line |
| F9 | Toggle a breakpoint on the caret's line |
| Shift+F9 | Edit the breakpoint (condition, hit count, log message) |
| Ctrl+Shift+F9 | Remove all breakpoints |
| Ctrl+Shift+Y | Debug Console input |

**F10, F11, Shift+F11, Shift+F5 and Ctrl+Shift+F5 only work while a debug session runs.**
Without one, F11 toggles full screen (as before) and F10 activates the menu bar (Windows).
To change any of these, see [Key bindings](keybindings.md) — the context keys are
`debug_active`, `debug_stopped`, `debug_running` and `debug_can_pause`.

## Breakpoints

The breakpoint margin is shown in Python files (and in any file that has breakpoints;
setting `debug.breakpoint_margin`). **Click** in it to add or remove a breakpoint, **right
click** for more: *Add Conditional Breakpoint…*, *Add Logpoint…*, *Edit*, *Enable /
Disable*, *Remove*, and *Run to Line* while paused.

| Icon | Meaning |
|---|---|
| red dot with **B** | breakpoint |
| **B** dot with a small "=" | conditional breakpoint (a condition or a hit count) |
| red diamond | logpoint: prints a message instead of stopping |
| grey **B** dot | disabled |
| hollow grey circle | the debugger could not place it (e.g. no code on that line); the Breakpoints pane says why |
| yellow arrow + yellow line | where the program is paused |
| green arrow + green line | the stack frame you selected in the Call Stack |

Breakpoints stay on their text while you edit (lines inserted or deleted above move them;
while debugging, the moved breakpoints are sent to the program again), move with a file or
folder you rename in the file tree and go away when you delete it. They are kept per
project and come back when you reopen it. A debug session stays with the project it was
started in: switching the window to another project while it runs leaves the session's
breakpoints, Restart and Run to Cursor working on the first project.

In the **Edit Breakpoint** dialog (**Shift+F9**, or right click):

- **Condition** — `i == 4`: stop only when the expression is true.
- **Hit count** — `3`: stop the third time the line runs; `>= 3`, `% 2` also work.
- **Log message** — `i={i} total={total}`: a *logpoint*; the `{…}` parts are evaluated and
  the message is printed in the Debug Console; the program does not stop.

## The debug panes

They open by themselves when a session starts (setting `debug.open_panes_on_start`) and
**hide when it ends** (`debug.hide_panes_on_end`); next time they come back exactly where
you left them — docked, floating, sizes. A run that ends with an error keeps the Debug
Console open so you can read why. A pane you close while debugging stays closed next time
(open it again from the Debug menu).
**Debug → Toggle Debug Panes** shows or hides them all; like every pane they can be
docked elsewhere, stacked as tabs or floated, and the layout is saved per project.

- **Variables** (right) — the scopes of the selected frame (Locals expanded). Expand
  objects, lists and dicts to load their contents; big ones come in chunks of 100. Right
  click: *Set Value…* (also: double-click a value), *Copy Value*, *Copy as Expression*,
  *Add to Watch*. Expanded entries stay expanded while you step.
- **Watch** (right) — expressions evaluated every time the program pauses: **+** adds one
  (or **Debug → Add to Watch** with a selection / the name at the caret), double-click or
  F2 edits, Delete removes.
- **Call Stack** (right) — the toolbar (continue / pause, step over / into / out, restart,
  stop) and the threads and frames. Click a frame to open its source; the variables,
  watches, console and hover then use that frame.
- **Breakpoints** (bottom) — the exception breakpoints of the session (see below) and all
  breakpoints of the project: the check box enables / disables, double-click goes to the
  line, right click edits or removes.
- **Debug Console** (bottom) — the program's output (errors in red, debugger messages in
  grey) and an input line: type an expression or a statement and press Enter; it runs in the
  selected frame. Up / Down browse the history, Tab completes, Escape clears. Selected code
  can be sent there with **Debug → Evaluate in Debug Console**. At most
  `debug.console_max_lines` lines are kept.

The status bar shows the session (`‖ Python: Current File · stopped (breakpoint)`); click it
to show the Call Stack.

**Hover**: while the program is paused, rest the mouse on a name (`total`, `self.items`) or
on a selection to see its value. A selection is evaluated only when it is a name with
attributes and simple indexes (`rows[0].name`, `d["key"]`): hovering never runs a call such
as `items.pop()` — type it in the Debug Console when you mean it. With a language server
the value is shown first and the server's information below it (setting `debug.hover`).

When the program stops on an exception, its type and message are printed in the Debug
Console and shown in the status bar. The window comes to the front when the program pauses
(setting `debug.focus_on_stop`).

## Launch configurations

What to run is described by *launch configurations*. Without a configuration file you get
these built-in ones:

| Name | Runs |
|---|---|
| Python: Current File | the file in the active tab |
| Python: Module | `python -m <module>` — asks for the module name |
| pytest: Current File | `python -m pytest <active file>` |
| pytest: All Tests | `python -m pytest` in the project folder |
| Django: runserver | `manage.py runserver --noreload` (only when the project has `manage.py`) |
| Attach (localhost:5678) | connects to a program started with `python -m debugpy --listen 5678 …` |

A language pack's configurations come first in a project it recognises (with the `cpp`
pack, a C / C++ project gets *C++: Launch program (lldb-dap)* and *C++: Attach to process
(lldb-dap)*).

To define your own, run **Debug → Open launch.json**: it creates `.untitled/launch.json` in
the project folder with the built-in configurations (commented) and opens it. It is JSON
with comments and trailing commas allowed. Once the file exists, only its configurations are
offered.

```jsonc
{
  "configurations": [
    {
      "name": "Run app",
      "type": "python",
      "request": "launch",
      "program": "${workspaceFolder}/app.py",
      "args": ["--port", "8000"],
      "cwd": "${workspaceFolder}",
      "env": {"APP_ENV": "dev"},
      "justMyCode": false
    },
    {
      "name": "Tests of this file",
      "type": "python",
      "pytest": true,
      "args": ["${file}", "-x"]
    }
  ]
}
```

### Keys

| Key | Meaning |
|---|---|
| `name` | shown in the configuration list; required and unique |
| `type` | the debugger: `"python"` (default), or a language pack's (`"lldb-dap"` / `"gdb"` with the `cpp` pack) |
| `request` | `"launch"` (default) starts the program; `"attach"` connects to a running one |
| `program` | the script to run (launch) |
| `module` | or a module to run as `python -m module` (launch) |
| `pytest` | `true`: run pytest (the module defaults to `pytest`; put pytest options in `args`) |
| `django` | `true`: also stop at breakpoints in Django templates |
| `args` | command-line arguments, a list of strings |
| `cwd` | working directory; default: the project folder |
| `env` | extra environment variables; `null` removes a variable |
| `python` | the interpreter: a path to `python.exe`, a command, or a virtual environment folder |
| `justMyCode` | `false`: also step into the standard library and installed packages (default: setting `debug.just_my_code`) |
| `stopOnEntry` | `true`: stop on the first line (default: setting `debug.stop_on_entry`) |
| `connect` | attach: `{"host": "localhost", "port": 5678}` |
| `build` | a command run before the debugger starts (`"cmake --build build"`, or a list `["ninja", "-C", "build"]`); its output goes to the Debug Console, a failure stops the start |

Other keys are handed to debugpy unchanged, for example `"pathMappings"` (attach to a
program in a container or on another machine — [Docker](docker.md#debugging-in-a-container))
or `"jinja": true`. The `"docker"` block of a Docker configuration is the editor's own: it
starts the container first and is not passed on.

### Variables

Strings may contain variables, replaced when debugging starts:

| Variable | Value |
|---|---|
| `${workspaceFolder}` | the project folder (`${workspaceFolderBasename}`: its name) |
| `${file}` | the file in the active tab |
| `${fileDirname}`, `${fileBasename}`, `${fileBasenameNoExtension}`, `${fileExtname}` | parts of it |
| `${relativeFile}` | the active file relative to the project folder |
| `${env:NAME}` | an environment variable (empty if not set) |
| `${input:ID}` | asked when the configuration starts — describe it under `"inputs"` |

```jsonc
{
  "configurations": [
    {"name": "Module", "module": "${input:module}"}
  ],
  "inputs": [
    {"id": "module", "description": "Module to run", "default": "app.main"}
  ]
}
```

Mistakes in the file (a missing `"program"`, a misspelled `"request"`, a broken comma) are
reported with their line and column in the status bar, and the configuration list gets an
entry *Show the problems in launch.json*: choose a problem to open the file right there.
The other configurations still work; when none is left (e.g. a broken comma), the problem
list opens by itself.

### Walkthrough: pytest and Django

Debug the tests of the active file and stop where one fails (turn on *User Uncaught
Exceptions* in the Breakpoints pane, because pytest catches the failures itself):

```jsonc
{
  "configurations": [
    {"name": "pytest: this file", "pytest": true, "args": ["${file}", "-x", "-q"]},
    {"name": "pytest: one test", "pytest": true, "args": ["${file}", "-k", "${input:test}"]}
  ],
  "inputs": [{"id": "test", "description": "Test name (pytest -k)"}]
}
```

A Django project (with `manage.py` in the project folder) gets *Django: runserver* without
any file. Your own version, e.g. with settings for development:

```jsonc
{
  "configurations": [
    {
      "name": "Django",
      "program": "${workspaceFolder}/manage.py",
      "args": ["runserver", "--noreload", "8000"],
      "django": true,
      "env": {"DJANGO_SETTINGS_MODULE": "mysite.settings.dev"}
    }
  ]
}
```

`--noreload` matters: Django's auto-reloader runs the server in a child process, which the
debugger does not follow yet. Breakpoints in views and (with `"django": true`) in templates
work; open the page in the browser to hit them.

## Which Python?

The program runs with, in this order:

1. the configuration's `"python"`;
2. `"python"` in `.untitled/project.json`;
3. the project's virtual environment: `.venv`, then `venv` in the project folder;
4. `python` on `PATH` (the Microsoft Store shortcut is skipped);
5. the installed editor's own bundled Python 3.12 (standard library + pip, no tkinter) — so
   a Python file runs and debugs right after installing, with nothing else installed;
6. running from source: the Python the editor itself runs on (3.15).

The project's virtual environment is "activated" for the program (`VIRTUAL_ENV` and `PATH`),
so tools it starts find the right Python too. debugpy supports Python 3.8 and newer.

## Attaching to a running program

Start the program with debugpy listening, then use an `attach` configuration with the same
port:

```
python -m debugpy --listen 5678 app.py            # starts at once
python -m debugpy --listen 5678 --wait-for-client app.py   # waits for the debugger
```

Stopping the debug session then only detaches: the program keeps running.

**In a docker compose container** (Django, pytest, a script): *Debug → Docker: New Debug
Configuration…* makes the attach configuration with the right `pathMappings`, and F5 starts
the service under debugpy and attaches — see
[Docker → Debugging in a container](docker.md#debugging-in-a-container).

## Exception breakpoints

The check boxes and the condition buttons of the Breakpoints pane are the commands *Debug:
Toggle Exception Breakpoint…* and *Debug: Set Exception Breakpoint Condition…*; the Watch pane's
edit / remove buttons and *Set Value…* are *Debug: Edit Watch Expression…*, *Remove Watch*,
*Remove All Watches* and *Set Variable Value…* (palette and keybindings work too). The
right-click menu of a Breakpoints row (Edit, Enable / Disable, Remove, Go to Line) runs the
commands `debug.edit_breakpoint_by_id`, `debug.set_breakpoint_enabled_by_id`,
`debug.remove_breakpoint_by_id` and `debug.go_to_breakpoint_by_id`, which take the breakpoint's id
(`breakpoint_id`); they are for keybindings and plugins, not the palette.

The Breakpoints pane lists the ones debugpy offers (they appear once a session has started,
then stay; the choices are kept per project):

- *Uncaught Exceptions* (on by default) — stops when an exception would end the program.
- *Raised Exceptions* — stops at every `raise`, even if the exception is caught.
- *User Uncaught Exceptions* — stops when an exception leaves your code into library code
  (handy with pytest, which catches test failures).

Where the debugger supports it, the **…** button next to one sets a condition. Note that
`sys.exit(non-zero)` counts as an uncaught `SystemExit`.

## Settings

See the `debug` section in the [settings reference](reference/settings.md):
`debug.just_my_code`, `debug.stop_on_entry`, `debug.show_return_values`,
`debug.save_before_start`, `debug.open_panes_on_start`, `debug.focus_on_stop`,
`debug.breakpoint_margin`, `debug.hover`, `debug.console_max_lines`,
`debug.adapter_timeout_s`, `debug.request_timeout_s`; Docker: `debug.docker_port`,
`debug.docker_start_timeout_s`, `debug.docker_after_stop`.

## Sessions started by plugins

A plugin may run a program under the debugger — e.g. a CAD plugin runs your model script
to show what it builds. Such a session is an ordinary one: your breakpoints stop it, the
Debug panes, stepping and the Debug Console work, the status bar names it, and
*Debug: Stop* (Shift+F5) ends it. While it is stopped, the plugin may look at the
program's values too (to show them its own way). One session runs per window: a plugin
cannot start one while yours runs (it is told to wait), and a plugin's configuration never
becomes the one F5 starts next.

## Not yet

Debugging child processes (`multiprocessing`, Django's auto-reloader — hence
`--noreload`), running the program in an integrated terminal, several sessions at once,
function breakpoints in the UI, an expandable tree for results in the Debug Console,
disassembly (sources without a file are shown read-only — e.g. libraries inside a
container), a task system (only a
configuration's `"build"` command, which runs before the session starts).
