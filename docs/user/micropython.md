# MicroPython

Untitled 3000 talks to a MicroPython board (Raspberry Pi Pico, ESP32, pyboard …) connected
by USB: a REPL pane, running the current file on the board, syncing the project, a file
browser for the board, resets, clickable tracebacks and a hint for type stubs. It opens the
board's serial port itself — nothing to install, but no other program (Thonny, a terminal,
`mpremote`) may have the port open at the same time.

Everything is in the **MicroPython** menu and the command palette (`MicroPython: …`).

## Connecting

- **Status bar** (right end): `○ no board`, `⟳ connecting COM5…`, `⚡ ESP32 · COM5`,
  `⟳ sync 3/7 · 40%`, `▶ main.py · COM5` (a file runs), `⚠ board disconnected`. Click it
  for Connect / Disconnect, Select Port…, the panes and the resets.
- **MicroPython: Connect** uses, in this order: the port picked for this project with
  **MicroPython: Select Port…**, the project's `.untitled/project.json`
  (`{"micropython": {"port": "COM7"}}`), your `micropython.port` setting. `"auto"`
  (default) takes the first connected USB serial port that looks like a MicroPython board
  (Raspberry Pi, Espressif, MicroPython's own USB IDs, then CP210x / CH340 USB-serial chips).
- **Select Port…** lists the serial ports, likely MicroPython boards first; "Other port…"
  takes any name (`COM7`, `/dev/ttyACM0`, `socket://host:port`). The choice is remembered
  **per project on this computer** (in the editor's data folder, not in `project.json`,
  which you may commit — COM numbers differ between computers). "Auto-detect" forgets it.
- Commands that need the board (run, sync, upload, the file browser) connect by themselves.
- On connect the editor stops the running program (Ctrl+C) to read the board's version and
  shows its banner in the REPL. `micropython.interrupt_on_connect: false` attaches without
  disturbing `main.py` (see *Watchdog* below).
- "the board does not answer Ctrl+C": wrong port, wrong `micropython.baudrate` (boards with
  a USB-serial chip), not running MicroPython, or a program that disabled interrupts — try a
  hard reset (reset button / replug). "in use by another program": close Thonny / the other
  terminal.

## The REPL pane

**MicroPython: Toggle REPL** (`Ctrl+K, Ctrl+R`), **Focus REPL** (`Ctrl+K, R`); it opens by
itself on connect (`micropython.open_repl_on_connect`). The header shows the connection
(`Connected: MicroPython 1.24.0 — Generic ESP32 module with ESP32 on COM5`) with
Connect / Disconnect / Reconnect, Stop, Soft Reset and Clear buttons.

It is a terminal on the board: what you type goes to the board, the board's line editor
echoes it.

| Key in the REPL | Does |
|---|---|
| typing, Enter, Backspace, Delete, ←/→, Home / End | edit the line on the board |
| ↑ / ↓ | the board's history |
| Tab | the board's completion |
| **Ctrl+C** | copy when text is selected, otherwise **interrupt** (KeyboardInterrupt; stops a running file; cancels a transfer / sync) |
| **Ctrl+D** | soft reset at an empty prompt (runs `boot.py` / `main.py`); ends paste mode |
| **Ctrl+E** | paste mode at an empty prompt (paste a block, Ctrl+D runs it) |
| Ctrl+U, other unbound Ctrl+letters | sent to the board (its line editor) |
| Ctrl+V, Ctrl+Shift+V, Shift+Insert | paste (see below) |
| Ctrl+Shift+C, Ctrl+Insert | copy |
| Ctrl+A / Ctrl+L | select all / clear the pane (not sent: Ctrl+A would switch the board to its raw REPL) |
| Shift+arrows, Page Up / Down | select / scroll in the pane |
| **Escape** | back to the editor |

All other shortcuts stay global while the REPL has the focus: the command palette
(`Ctrl+Shift+P`), Goto Anything (`Ctrl+P`), save, tabs (`Ctrl+Tab`, `Alt+1`…), `Ctrl+K`
chords, F-keys (e.g. F7 runs the current file). Your keymap can use the context keys
`repl_focus`, `micropython_connected` and `micropython_flashing` in `when` clauses.

**Pasting** one line types it. Several lines at a `>>>` prompt use MicroPython's paste
mode, so indentation survives and the block runs as a whole; very long text (over 4096
characters) is run like a file instead (flow-controlled, no echo). When a program waits in
`input()`, pasted lines are typed with Enter.

**Tracebacks** are links: `File "main.py", line 12` → click it (or double-click the line) to
open that file at that line. `<stdin>` is the file you ran; `main.py`, `/lib/sensor.py` are
the project files that are copied there (see *Syncing*).

While the editor uses the board for something else (listing files, uploading, syncing) the
REPL is paused for a moment; what you type meanwhile is sent afterwards. The pane keeps the
last `micropython.repl_max_lines` lines (5000).

## Running the current file

**MicroPython: Run Current File on the Board** (`F7`) runs the active tab's text on the board
**without copying it** (like `mpremote run`; unsaved text too). Output streams into the REPL
pane; the status bar shows `▶ main.py`. **MicroPython: Stop** (`Shift+F7`) or Ctrl+C in the
REPL stops it; `micropython.run_timeout_s` stops it after a time limit (0 = never);
`micropython.soft_reset_before_run` starts from a fresh interpreter each time. While it
runs, what you type in the REPL goes to the program (`input()`). Running stops whatever
`main.py` was doing first (Ctrl+C).

## Syncing the project

**MicroPython: Sync Project to the Board…** (`Ctrl+F7`) copies the project's
`micropython.sync_root` to the board folder `micropython.device_root` (default `/`).

For a repository where the board code lives in a subfolder (e.g. `esp32/` next to `rpi/`,
`pilot/`), set the sync root in the project's `.untitled/project.json`:

```jsonc
{
  "micropython": {
    "sync_root": "esp32",        // only this folder goes to the board
    // "device_root": "/",       // where it goes (default)
    // "port": "COM5"            // optional; the port picker is per computer
  }
}
```

The editor first compares (dry run) and shows a **plan**: new and changed files to upload
and board files to delete, each with a checkbox, plus what stays unchanged and what exists
only on the board. Files are compared by size and by a SHA-256 the board computes itself, so
unchanged files are not uploaded again (boards without `hashlib` are compared by size only;
the plan says so). **Sync** uploads the ticked files with progress (status bar and the
Device Files pane); Ctrl+C / Stop cancels after the current chunk. A file replaces the one on
the board only once it arrived completely: a cancelled or broken transfer leaves the old
`main.py` as it was.

Not copied: files ignored by the project (`exclude`, `.gitignore`) and
`micropython.sync_exclude` (by default `.venv/`, `.vscode/`, `typings/`, `*.pyc` …). Board
files that are missing locally are deleted only with `micropython.sync_delete_remote: true`,
and excluded board files never. Other files are copied to the board as they are; keep
passwords out of them, see [Secrets](#secrets-wi-fi-passwords-) below.

### Flash space

The plan also tells how full the board's file system will be afterwards, for example
`after sync: 1.3 MB of 1.4 MB used`. The editor asks the board for the size of its file
system, rounds every file up to the file-system block (a 100-byte file still takes a block,
usually 4 KB) and follows the sync: new files add, changed files are written beside the old
copy and then replace it, board files you delete are freed at the end. The figure follows the
checkboxes: untick a file and it changes. When the board does not report a block size the
estimate says `about`; a board that reports no size at all shows no figure.

When the files do not fit, the plan says `(does not fit)` and **Sync** asks for a
confirmation before it uploads anything. *Upload Files Here…* with a folder checks the space the
same way and asks before it writes. Free some space (delete files on the board, leave
out big data files with `micropython.sync_exclude`) or confirm if you know better.

**MicroPython: Upload Current File** (`Ctrl+Shift+F7`) writes just the active tab (saved or
not) to its place on the board (`esp32/lib/x.py` → `/lib/x.py`); a file outside the sync
root asks for the board path.

### Compiling to .mpy

With `micropython.mpy_compile: true` (in the project's `.untitled/project.json` or the user
settings) the sync compiles your `.py` files to `.mpy` with **mpy-cross** and uploads those:
smaller files, faster imports and less RAM while importing.

```jsonc
{
  "micropython": {
    "mpy_compile": true,
    "mpy_exclude": ["main.py", "boot.py", "config.py"],  // globs relative to the sync root
    "mpy_opt_level": 3                                    // optional, mpy-cross -O3
  }
}
```

- The root `main.py` and `boot.py` always stay `.py`: the board starts them as source, whatever
  `mpy_exclude` says. Files matching `mpy_exclude` are uploaded as they are.
- The sync's own exclude rules (`sync_exclude`, `.gitignore`) apply to the compiled file too:
  when `x.mpy` would be excluded, `x.py` is left as a source and nothing is compiled.
- The plan shows `lib/x.py → lib/x.mpy` and deletes the stale `x.py` of that module on the
  board (shown in the plan like any delete): the interpreter would import the `.py` first.
  That delete belongs to its `.mpy`: untick the upload and the delete goes too, and if the
  upload fails the old `x.py` stays on the board.
- mpy-cross has to match the board: the editor uses the newest `mpy-cross` of the board's
  firmware line (1.24.x firmware -> `mpy-cross` 1.24.*). It needs the board connected (it reads
  the firmware version) and downloads the tool **once**, after you confirm, into its own
  private environment in the editor's cache (nothing is installed system-wide, your project's
  Python is untouched); only a ready-made binary build is installed, never one compiled on your
  computer. When there is none the sync says so: "no mpy-cross build for this platform", or "no
  mpy-cross exists for MicroPython X.Y yet" for a preview of an unreleased version. Turn
  `mpy_compile` off to sync `.py` files then. Before anything is uploaded the editor checks the tool and the
  `.mpy` format it writes against the format the board loads; a mismatch stops the sync with
  a message naming both versions.
- While compiling is on, a board that does not report its `.mpy` format (very old firmware), a
  tool that cannot run, or a missing connection stops the sync before anything is uploaded;
  nothing is silently uploaded as `.py` instead.
- Compiled files are cached (by source, tool version and optimisation level) in the editor's
  cache folder, never in the project; unchanged files are not compiled again.
- A syntax error in a source file is shown as an error on that line (squiggle and Problems
  pane, source `mpy-cross`), the file is listed as a conflict and is not uploaded; the rest
  of the sync goes on.
- Tracebacks: file names and line numbers stay (the editor gives mpy-cross the board path as
  the source name, e.g. `/lib/x.py`, which maps back to your file), and the board never prints source lines, so tracebacks read the same as with
  `.py` files. With `-O3` assertions are dropped, so an `assert` no longer fails.

## Board Info

**MicroPython: Board Info** shows what the board says about itself: firmware version and
build, machine, free RAM, flash total / free / used, CPU frequency and the `.mpy` format
version with the native architecture the firmware loads. It reads the board only when you ask.
When a program is running on the board (Run Current File, a `main.py` that keeps going) the
editor says first that reading stops it and waits for your confirmation.

## Files on the board

**MicroPython: Toggle Device Files** (`Ctrl+K, Ctrl+F`): the board's filesystem, folders
first, with sizes; folders are listed when you expand them.

- **Open** (double-click / Enter) = **edit on the board**: the file is downloaded to the
  editor's cache (`<user data>/micropython/device-files/<port>-<board id>/<path>`, the tab's tooltip
  shows it) and opened; **saving the tab uploads it back** to the board. This also works
  after a restart (the cache path says which board file it is). Saving while disconnected,
  or while another port or another board (its `machine.unique_id()`) is connected, keeps
  the local copy and says so — connect and save
  again. Opening a file again downloads the current version (a tab with unsaved edits is
  only shown, never overwritten).
- Context menu / buttons: **Upload Files Here…** (file dialog), **Upload “x” from the Files
  pane** (the file or folder selected in the project tree; folders are copied like a sync),
  **New Folder…**, **Rename…** (F2), **Delete…** (Delete key; asks; folders with their
  contents), **Download to…**, **Refresh**.
- **MicroPython: Download File…** picks any board file from a list and saves a copy.
- Each action of the pane is also a command (palette, keybindings): *MicroPython: Open
  Selected Device File*, *Download Selected Device File…*, *Upload Files to the Board…*,
  *New Folder on the Board…*, *Rename Selected Device File…*, *Delete Selected Device File…*
  and *Refresh Device Files*.

## Secrets (Wi-Fi passwords …)

A Wi-Fi password in `config.py` ends up in git. **MicroPython: Edit Secrets…**
(`micropython.edit_secrets`) keeps such values out of the project:

- The dialog lists the **names** (Python names such as `WIFI_PASSWORD`) of the open project
  and the active target; values are shown masked (`••••`, and the last two characters when
  the value is long). **Add…**, **Replace…** and **Delete**, then OK. Values are asked in a
  hidden field. **Forget all…** deletes every secret of this project and target (on OK). A
  name that is listed but whose value cannot be read is shown as "(cannot be read)"; replace
  or delete it.
- The values live **only in the system credential store** (Windows Credential Manager, the
  macOS Keychain, the Secret Service on Linux), per project folder and target, in a namespace
  of their own (service `untitled3000.board`; they are not plugin secrets and never appear in
  *Plugins: Forget Saved Secrets…*). They are not in `project.json`, in the settings, in the
  logs or in the command log; the editor's user data folder keeps only a list of names
  (`board-secrets.json`, with a hash that stands for the project), never a value. **Moving or
  renaming the project folder gives an empty set** (the old entries stay in the store; use
  *Forget all…* before moving, or delete them in the OS's credential manager). Secrets (like
  the remembered port) follow the **target name**: renaming a target, or adding `targets` to a
  project that used the flat keys (whose implicit target is `default`), starts that target with
  no secrets — enter them again with *Edit Secrets*. Without a
  credential store (for example no keychain on Linux) the command says so and changes nothing.
- **Sync** builds `micropython.secrets_file` (default `secrets.py`, relative to the board's
  device root) in memory from `NAME = 'value'` lines and writes it **to the board only**. The
  plan lists it as "secrets.py (generated, 2 values)"; it never exists as a file in the
  project, in the local history or in the plan's local side. Use it on the board with
  `import secrets` (or `from secrets import WIFI_PASSWORD`). A local file with the same name
  in the sync root is **not** uploaded: the generated one wins, and the plan says so.
- With no secrets defined nothing is written, and a `secrets.py` already on the board is left
  alone, even with `sync_delete_remote`.
- **Never a partial file**: if any stored value cannot be read (a store error, a cancelled
  unlock prompt, a missing entry, or the store being unavailable while names exist), the file
  is not written at all, the file already on the board stays, and the plan says "N of M
  secrets could not be read; secrets.py was not updated".
- If the editor's list of secret names (`board-secrets.json`) cannot be read or written, the
  same happens: the plan says "the list of secret names could not be read", nothing is
  written, a local file of that name is not uploaded either, and Edit Secrets reports the
  damaged list instead of replacing it.
- With several targets the secrets belong to the target the sync started on (the active one
  when you press Sync) and Edit Secrets edits the active target's set (its title names the
  target); the board file of each target is `secrets_file` under that target's `device_root`.
- A `micropython.secrets_file` that is not a relative `.py` path (`/secrets.py`, `./x.py`,
  `a//b.py`, `C:/x.py`) writes nothing and the plan names the setting; the board file its
  normalised form points to (`secrets.py`) is still protected from deletion.
- The board stores the file as **plain text** (MicroPython has no protected storage): anyone
  with the board can read it (`mpremote cat`, the REPL). Use this for Wi-Fi and API keys you
  accept to keep on the device, not for anything stronger.
- **Scan**: when you sync, `.py` files under the sync root are checked for a string literal
  assigned to (or passed as a keyword argument named) something with `password`, `passwd`,
  `secret`, `token`, `psk` or `api_key` in its name, such as `password = 'abc'`. Those lines
  get a warning (source `micropython`, in Problems), and the plan notes the file. Variables,
  f-strings, concatenations and empty strings are not flagged; `ssid` is not a secret. Put
  `# mpy: allow-secret` at the end of a line to accept it. Nothing outside the sync root is
  scanned. The scan is deliberately conservative: a positional argument
  (`wlan.connect("ssid", "pw")`) and short names such as `pwd` or `pass` are **not** flagged.
  A file that does not parse (or is over 1 MB) is not scanned, and the plan says so.
- **Download**: saving the secrets file from the board into the project (Device Files →
  *Download to…*, *MicroPython: Download File…*) asks first. A copy outside the project does
  not ask. *Edit on the board* (opening the secrets file from the Device Files pane) is
  refused with a pointer to *Edit Secrets…*, so the plaintext never reaches the editor cache,
  a tab or the undo history. Both guards know only the **active target's** secrets file.

## Mount the project folder

*MicroPython: Mount Project Folder on Board* (`micropython.mount`) lets the connected board use
the files of the active target's sync root straight from your computer, without copying them
(like `mpremote mount`). The folder appears on the board as `/remote`, which becomes its current
directory, so `import` finds your modules there; *Run Current File* uses them too, and tracebacks
point at your local files. The status bar shows `⛓ mounted: <folder>` (with the target name when
the project has 2 or more targets); click it, or use *MicroPython: Unmount Project Folder*
(`micropython.unmount`), to end the mount.

- **Read-only by default.** The board can read, list and import files but not change them. Set
  `micropython.mount_writable` to let it create, change, rename and delete files **inside the
  mounted folder**; it can never reach outside (`..` and links that lead out are refused, the
  first refusal of each path is shown in the REPL). A project cannot switch this on by itself
  (machine setting).
- **Slow over serial.** Every file is read over the cable on demand (an import of a large module
  takes noticeable time); it is meant for development, not for running the finished program.
  Typing in the REPL while an import is in progress can lose keystrokes. Files over 16 MiB are
  not served.
- **Serial and socket connections only.** Not over Wi-Fi (WebREPL) yet: the command says so.
- **Soft reset keeps the mount.** After *Soft Reset*, and after *Run* with
  `micropython.soft_reset_before_run`, the folder is mounted again. After Ctrl+D the editor
  waits up to 3 s for `boot.py` / `main.py` and then stops a `main.py` that is still running to
  attach the mount again; `main.py` itself starts without the mount (it is not there yet).
  *Hard Reset* and *Disconnect* end the mount.
- **Ctrl+C** stops a program as usual. The board ignores Ctrl+C in the middle of a file
  request, so a program that does nothing but read mounted files may end with `OSError: 5` or
  `Exception: timeout waiting for remote` (after about a second) instead of
  `KeyboardInterrupt`.
- **Program output with the byte `0x18`** (Ctrl+X) while a folder is mounted may be taken for a
  file request (the same as `mpremote mount`).
- **Resets you did not ask for** (`machine.soft_reset()` typed in the REPL) mount the folder
  again; a hard reset (`machine.reset()`, a watchdog) ends the mount and removes the marker.
- Device Files and Sync never enter `/remote`, so a sync cannot delete your local files through
  the mount.
- **What the board cannot see or write**, even when `mount_writable` is on: `.git`, `.hg`,
  `.svn`, `.githooks`, `.untitled`, `.vscode`, `.idea` and `.env` (at any depth), the
  generated secrets file (`micropython.secrets_file`), and everything the sync excludes
  (`sync_exclude`, the project's `exclude`, `.gitignore`). They are missing from listings and
  reading them fails with "no such file"; changing them fails with a permission error.
  The board can read `.gitignore` / `.ignore` / `.rgignore` but never change, delete or
  replace them (they decide what is hidden), and it cannot rename folders (files only; a renamed
  folder would escape the list above). Device names on Windows (`CON`, `NUL`, `COM1` …) and files that are not regular files
  (pipes, devices) are not served either. Text files are read by whole characters (a Polish
  letter is never split). A writable mount accepts at most 64 MiB of written data until you
  unmount and mount again.

## Resets

- **Soft reset** (Ctrl+D in the REPL, the header button, MicroPython: Soft Reset): restarts
  the interpreter; `boot.py` and `main.py` run, their output appears in the REPL.
- **Hard reset** (MicroPython: Hard Reset): `machine.reset()` — the board reboots, the editor
  waits up to `micropython.reconnect_timeout_s` seconds for it and reconnects.

## When the board disconnects

Pulling the cable, a crash or a reset of a board with native USB (Pico, ESP32-S2/S3) closes
the port: the REPL says `Disconnected: …`, the status bar shows `⚠ board disconnected`.
The editor then **reconnects by itself** for `micropython.reconnect_auto_s` seconds (30;
`0` = off) — **without Ctrl+C**, so `main.py` keeps running. If the board does not come back,
the header button says **Reconnect**.

## Watchdog (`machine.WDT`)

A program that starts the watchdog (`machine.WDT(timeout=60000)`) must keep feeding it. When
the editor stops the program — Ctrl+C on connect, Stop, Run Current File (it interrupts
`main.py` first), a sync or a file operation (each starts with Ctrl+C) — nobody feeds it and
**the board resets** when the timeout expires (on ESP32 the watchdog cannot be stopped once
started). What you see then:

- boards with a USB-serial chip (classic ESP32 dev boards, CP210x / CH340): the port stays
  open, the REPL shows the boot messages and `main.py` starts again (servos home, Wi-Fi
  connects …);
- native-USB boards: the port disappears → *When the board disconnects* above.

While developing, keep the watchdog off (e.g. a `USE_WDT = False` switch in your config
module) or set `micropython.interrupt_on_connect: false` to attach without stopping
`main.py`.

## Type checking with board stubs

**MicroPython: Type Stubs for the Board…** tells you the stub package for the connected
board (`machine`, `network`, `espnow` … for completion and type checking), the command to
install it into the project's `typings/` folder and the basedpyright setting, e.g.:

```
uv pip install --target typings "micropython-esp32-stubs==1.24.*"
```

basedpyright reads `typings/` by default; `typings/` is never synced to the board. The
editor installs nothing itself.

## Which board? (`board: …` in the status bar)

Pin checks and hints need to know the board a file is for. The editor decides in this order:

1. a comment in the first 30 lines of the file, e.g. `# board: esp32s3` (also `# board=pico_w`); the name is one word and nothing else
   follows it on the line (`# Board: this is the demo` is just a remark);
2. the setting `micropython.board` (project file over your user settings; empty = not set);
3. the connected board (read from its `machine` string: `ESP32S3 module … with ESP32S3` is
   `esp32s3`, `Raspberry Pi Pico W with RP2040` is `rp2040w`, `Raspberry Pi Pico2 W with RP2350`
   is `rp2350w`, `ESP module with ESP8266` is `esp8266`, an ESP32 with `spiram` is
   `esp32-wrover`);
4. nothing known: `esp32`, shown as `board: ESP32 ?` (the `?` marks this fallback).

Known boards: `esp32`, `esp32-wrover`, `esp32s2`, `esp32s3`, `esp32c3`, `esp32c6`, `esp32c5`,
`esp8266`, `rp2040` (Pico), `rp2040w` (Pico W), `rp2350` (Pico 2), `rp2350w` (Pico 2 W); aliases
such as `s3`, `c6`, `pico`, `pico_w`, `pico2`, `pico2_w`, `nodemcu` work too. Pin notes of the
ESP32-C5 / C6 and the ESP8266 follow the chips' datasheets (ESP8266: GPIO6-11 are the flash,
GPIO16 has no interrupts / PWM, `ADC(0)` is the one analog input A0). A name the editor does
not know is never ignored silently: the field shows `⚠` and its tooltip says
`unknown board 'xyz'`; the next source then decides.

The status bar shows the board of the active Python file when the file imports `machine`, a
board is connected or `micropython.board` is set (otherwise the field is hidden). Hover for
where the board came from; click it, or run **MicroPython: Select Board…**, to pick one. The
choice is saved as `micropython.board` in the project's `.untitled/project.json` when a
project is open, else in your user settings; **Detect from device / default** clears it. A
comment in a file still wins over the setting.

## Pinout pane

**MicroPython: Toggle Pinout Pane** (also in the *MicroPython* menu) shows a dockable pane
with the GPIO table of the board of the active file, one row per GPIO:

- **Capabilities**: ADC channel (`ADC1_CH4`), touch (`T0`), DAC, RTC, input-only, no internal
  pull. Only what the board data says.
- **Notes** as coloured badges by kind (`flash`, `strap`, `uart0`, `usb`, `psram`, `wifi` ...;
  red = does not work, yellow = works under conditions, blue = good to know); the note text
  is under the row and in the tooltip. Board names of a pin (`LED`) sit next to its GPIO.
- **Uses in the active file**: chips such as `i2c.scl :12` (role and line). Click one (or
  Tab to it and press Enter) and the editor jumps there, selects the pin and gets the
  focus. Rows with an error or warning in the file have a coloured left edge and list the
  problem.
- **Filters**: the text box (a GPIO number, `adc`, `touch`, `flash` ... all words must
  match; Esc clears it), *used in this file*, *free & safe* (no error / warning note and not
  used) and chips for the capabilities the board has (ADC, touch, DAC, PWM-safe = an output
  pin without an error note).

The header shows the board, where it came from (see *Which board?*) and a picker: the same
choice as **MicroPython: Select Board…** (it writes `micropython.board`; *Detect from device
/ default* clears it). The table follows what you do: another tab, edits (after a short
pause), the picker, a connected board. When the active tab is not a Python file the table
shows the board from the setting or the connected board, without uses. The pane costs
nothing while it is hidden. It needs the web view runtime like the other web panes.

## Live chart

**MicroPython: Toggle Live Chart** (also in the *MicroPython* menu) shows a dockable pane
at the bottom that draws the numbers your program prints, as it runs: temperatures, ADC
readings, a PID loop. It reads the same output as the REPL pane (run a file with **Run
Current File on the Board**, or let `main.py` run); the REPL itself is not changed.

**What counts as data.** One line at a time:

- Only numbers separated by spaces, tabs, commas or `;`: `512 87 3.3`, `1,2,3`, `0.5;0.7`. Each
  position is a series: `1`, `2`, `3` ...
- `name:value` or `name=value` pairs, any number per line: `temp:21.5 hum=40`
  (`temp: 21.5` also works). Each name is a series.

Everything else is ignored: text, tracebacks, REPL prompts (a `>>> ` in front of a line is
skipped), a line that is half arrived, terminal control sequences. `inf` and `nan` are not
numbers here: `nan`, `inf` or a value beyond 1e300 in a line leaves a gap in that series (a line with nothing finite is ignored). **A comma always separates**, so `1,5` is two columns - there is no decimal
comma. `print(a, b)` and `print("a:", a, "b:", b)` both work.
A series that is missing from a line leaves a gap; up to 32 series are kept.

**The pane**: *Pause* freezes the drawing (data keeps arriving and is kept; changing the window while paused still shows what was on screen), *Window* shows
everything buffered or the last 10 s / 30 s / 1 min / 5 min / 100 / 1000 / 10000 samples,
*Clear* empties the buffer, and the legend turns series on and off (click or Space; the
number is the value under the mouse, else the latest). Many samples are drawn as a min /
max bar per pixel, so spikes are never lost. Colours follow the editor theme. Zoom and pan
with the mouse are not there yet.

**Export CSV...** (the button, or **MicroPython: Export Live Chart as CSV...**) saves
everything in the buffer, not only the visible window: `time_s` (seconds since the first
sample) and one column per series, empty = gap.

**Cost**: the buffer keeps the newest `micropython.chart_max_points` samples (default 20000);
older ones are dropped. A board that prints thousands of lines a second is fine: the
window draws at most about 8 times a second and a flood of text is cut. **While the pane is
hidden nothing is parsed, kept or drawn**, and showing it again starts an empty chart.
It needs the web view runtime like the other web panes.

## Flashing firmware

**MicroPython: Flash Firmware…** writes MicroPython to a board. Download the firmware for your
board from [micropython.org/download](https://micropython.org/download/) first (the dialog has
the link). Choose:

- **Board** - preselected when the active file, the `micropython.board` setting or the
  connected board says which one it is; otherwise you pick it (flashing the wrong chip family
  is never a default).
- **Firmware file** - `.bin` for the ESP32 family, `.uf2` for the Raspberry Pi Pico. The file is
  checked right away (extension, size, UF2 structure and chip family): a file for another chip
  is rejected, and the Flash button stays off until the file is fine. The folder you browsed is
  remembered.
- **Download…** (optional; choosing a file stays the default) - fetches the firmware from the
  official page of the board, `https://micropython.org/download/<BOARD>/` (a fixed address, not
  a setting). Nothing is read from the internet until you open this window, and nothing is
  downloaded until you click **Download**. Pick a version (previews only when you tick the box)
  and, when the page offers them, a variant (for example RISC-V for the Pico 2, 1 MiB flash for
  the ESP8266). The file is kept in the editor's cache and then checked like any chosen file.
  micropython.org publishes **no checksums**, so the window says what protects the file: https
  to micropython.org only, a size limit (32 MB), the image checks, and a sha256 that is pinned in
  the cache at the first download and shown to you (a cached copy that no longer matches it is
  fetched again). If the page does not look as the editor expects (its layout changed), the
  window says so and offers **Open the download page** instead of guessing addresses.

You are asked once before anything is written. The status bar shows the progress ("Flashing
ESP32-S3: writing 43 %"; click it, or run **MicroPython: Cancel Firmware Flashing**, to stop).
While it runs the REPL connection to that board is closed and the other MicroPython commands
wait; afterwards the editor reconnects (it waits for the port to come back - boards with native
USB re-enumerate). A failure shows the short reason, advice, and the tool's output under
**Details**.

**ESP32 family** (ESP32, S2, S3, C3) - choose the serial **port** (likely boards first; the one
you are connected to is preselected) and a baud rate (460800; 115200 if the connection is
unreliable). **Erase flash first** wipes the whole flash, including all files on the board
(`boot.py`, `main.py`, your programs) - leave it off for an ordinary update. If it cannot
connect: use a data cable (not a charge-only one), close other programs that use the port
(Thonny, a terminal), and hold the **BOOT** button while pressing **RESET** (or while plugging
the cable in), then try again. **Cancelling while the firmware is being written may leave the
board without firmware** - flash it again before using it. The editor runs esptool 5.7.0 from a
private environment it creates on first use (this needs internet once), in its cache folder
under `mpy-tools/esptool`; nothing is installed system-wide and your project's environment is
not touched.

**ESP32-C6, ESP32-C5, ESP8266** - flashed with esptool like the other ESP boards. The offset
is chosen for you: `0x0` for the C6 and the ESP8266 (which also gets `--flash-size detect`),
`0x2000` for the C5. The editor checks the chip id inside an ESP32-family image, so a file for
another chip is rejected before anything is written.

**Raspberry Pi Pico / Pico 2** - hold **BOOTSEL** while plugging the board in (or press RESET
while holding it); a drive named `RPI-RP2` (Pico) or `RP2350` (Pico 2) appears. Choose it in the dialog (Refresh if it is not
listed yet); the `.uf2` file is copied to it and the board restarts by itself. A file for
another chip is rejected, also a Pico file for a Pico 2 and the other way round. The real Pico 2
files (ARM or RISC-V) are accepted: they hold one "absolute" block followed by the image.

## Several boards in one project

A repository can hold code for more than one board (an ESP32 and a Pico, say). List them as
**targets** in `.untitled/project.json`:

```jsonc
{
  "micropython": {
    "board": "esp32",              // flat keys are the defaults of every target
    "targets": [
      { "name": "esp",  "sync_root": "esp32", "board": "esp32", "port": "COM7" },
      { "name": "pico", "sync_root": "rp2",   "board": "pico",  "device_root": "/app" }
    ]
  }
}
```

An entry may carry any of `port`, `sync_root`, `device_root`, `board`, `sync_exclude`,
`sync_delete_remote`, `mpy_compile`, `mpy_exclude`, `mpy_opt_level` and `packages`; a key
it leaves out falls back to the flat key of the same name, then to the default. Names must
be non-empty and unique (upper and lower case count as the same). An entry that is not valid
is skipped: the status bar says so once and the log has a line for it. A project without
`targets` works exactly as before (one implicit target, named `default`); the editor never
rewrites your file to add one.

With two or more targets the status bar shows **`MicroPython: <name>`**; click it, or run
**MicroPython: Select Target...**, to pick the active target (`name` skips the picker). The
choice is remembered for the project on this computer (it is never written to the project
file); a name that is gone from the file falls back to the first target, and the status bar
says so once. The active target is the one every MicroPython command acts on: sync (the plan
dialog and the result name it), run (paths in tracebacks), Device Files, packages, Board
Info, the flash dialog, the pin checks and the import check. A file outside the active
target's `sync_root` is not checked. The REPL, Device Files and Live chart panes show the
target in their titles.

- **One port, two targets**: both use the one connection; switching does not reconnect.
- **Another port**: while a board is connected, switching to a target that uses another port
  asks first. *Disconnect and switch* closes the connection and selects the target (connect
  again for the new board); *Cancel* stays where you are.
- The port you pick in the port picker is remembered **per target**. Remembered ports of
  a project without targets belong to the implicit `default` target: once you add `targets`,
  each named target starts without a remembered port (pick it again once).
- A switch is refused while a program is running or a transfer is under way. A pending
  automatic reconnect to the old board is stopped when you switch to a target on another port.
  A target without a fixed port (`"auto"`) asks too, because the open connection may be
  another board.
- **Select Board...** (and the board detected from the device) is written into the active
  target's entry, not the flat key. Editing the `targets` list this way rewrites that array, so
  comments inside it are not kept (comments elsewhere in the file are).
- **Packages** (mip): a target with its own `"packages"` list uses it; the others use the flat
  `micropython.packages` list as the default. Installing into a target that has no list of
  its own starts from the flat one and writes the result into that target's entry.
  The copied entries keep their file checksums, which are relative to the `lib/` of the target
  they were installed into: next to another target's sync root they show up as *missing* in
  the package list until you restore them there.

## Packages (mip)

MicroPython libraries from [micropython-lib](https://github.com/micropython/micropython-lib)
(`aioble`, `umqtt.simple`, `unittest` ...) are installed **on this computer**, like
`mpremote mip install`, but into the `lib/` folder under the sync root. The board needs no
network: **MicroPython: Sync Project to the Board** uploads them like the rest of your files.

- **MicroPython: Install Package (mip)...** - a picker over the package index (type to search
  by name or description); **Other source...** asks for a spec: `name`, `name@version`,
  `github:org/repo[/path][@ref]` (also `gitlab:` and `codeberg:`), or an `https://` link to a
  `package.json`, a `.py` or a `.mpy` file (a folder link gets `/package.json`). Dependencies
  are installed with it.
- **MicroPython: Remove Package...** - deletes the package's files that are unchanged; a file
  you edited stays (you are told which) and the package leaves the list. The board keeps its
  copy until a sync that deletes board files (`micropython.sync_delete_remote`).
- **MicroPython: Restore Packages...** - installs the project's recorded packages again
  (files that are missing) and checks each file against the checksum recorded at install time.
  Useful after a fresh clone: the list is in `.untitled/project.json`.
- **MicroPython: List Packages** - the recorded packages and which of their files are missing
  or changed. Downloads nothing.

With `micropython.device_root` other than `/` (for example `/app`), `lib/` is synced to
`/app/lib`, which MicroPython does not search by default (it looks in `/lib`): add it in
`boot.py` (`import sys; sys.path.append("/app/lib")`). The import check counts `lib/` as present
either way.

**`.mpy` or `.py`?** With a board connected, packages are installed as compiled `.mpy` files
for that board's bytecode version (smaller, faster to load); with no board connected, or a
board that reports no bytecode version (old firmware, ESP8266), you get the `.py` source and
the editor says so. Connect first if you want `.mpy`. Entries of the list this version cannot
read are left untouched when it updates the file.

**What is checked.** Only `https://` is used (also after redirects). Files from the index must
match the checksum the index publishes; files from `github:` / URL sources have none, so the
editor records the SHA-256 of what it installed and **refuses to restore a file that changed
upstream**, or a restore whose package now has files or dependencies that were not recorded.
`lib/` must lie inside the project folder: a `micropython.sync_root` that points elsewhere
(an absolute path, `../`, a link out) makes every package command refuse. A package can only
write below `lib/`; a file in the way that is not an unchanged
file of the same package stops the install before anything is written. Size limits apply per
file (1 MiB), per package (4 MiB) and per install (16 MiB).

**The list in `.untitled/project.json`:**

```jsonc
"micropython": {
  "packages": [
    { "name": "aioble", "version": "0.6.3", "source": "index:https://micropython.org/pi/v2",
      "mpy": "6", "files": { "aioble/core.mpy": "<sha256>", "...": "..." } }
  ]
}
```

`source` is `index:<index URL>` for the package index and the spec you typed otherwise.
**A project from a folder you have not trusted never downloads anything by itself.** Restore
is a command you start, and in such a folder it first lists every address it would download
from and asks. The package index address (`micropython.mip_index`, default
`https://micropython.org/pi/v2`, https only) is a machine setting: a project file can set it
only when the folder is trusted.

## Import check

A Python file under the sync root is checked for imports nothing can satisfy: not in the
board's firmware, not under `lib/` or in the sync root (what the sync copies to the board).
They get a squiggle, a Problems row (source `micropython`) and F8 like the pin checks. Which
files count: when `micropython.sync_root` is set, every file under it; when it is empty (the
project folder is the sync root) only files that import `machine` or have a `# board:`
comment, so host scripts, tests and ordinary Python projects are left alone. Files the sync
leaves out (`micropython.sync_exclude`, the project's `exclude`, `.gitignore`: `.venv/`,
`typings/` ...) and `.pyi` stubs are never checked.

- **Which list?** The board's own module list (`help('modules')`) when it is known: it is read
  from the copy stored for that board and firmware each time you connect, and
  *MicroPython: Read Board Modules* asks the board once (it never stops a running program; it
  says so when the board is busy). It serves files of the board's own port (or with no board of
  their own); a file with `# board: rp2040` next to an ESP32 list gets the RP2 built-in list.
  Imports it lacks are **warnings** and the message names the
  board and firmware. Without a known list the check uses a built-in list of the file's port
  (RP2 / ESP32 / ESP8266, frozen modules like `ntptime` included) and shows only **hints**, marked "approximate".
- **Not flagged:** imports inside a `try` that catches `ImportError` / `Exception` (the
  fallback idiom), under `if TYPE_CHECKING:` / `if False:`, in an `if` / `elif` / `else` whose
  test reads `sys.platform` or `sys.implementation` (code for several boards), relative imports, `micropython`,
  `builtins`, `sys`, and `u`-prefixed aliases (`utime` for `time`) of a known module.
- **Quick fix:** put the caret on the import and run *LSP: Code Actions...* (also in a file with
  no language server): *Install <package> with mip* when the package index, already fetched
  in this session, has the name; otherwise *Search the package index for ...* opens the
  *Install Package* picker. After an install the open files are checked again. Nothing is
  downloaded to decide a diagnostic.
- `micropython.check_imports` (project file or user setting) = false turns it off.
- A module that sits next to the project or the file but not under the sync root is flagged:
  it never reaches the board.

## Tests without a board

**MicroPython: Run Tests (No Board)** runs your `unittest` tests on this computer with the
*unix port* of MicroPython, so you can test the logic of a project without a board:

- **Docker is the first choice.** The tests run in the official `micropython/unix` image
  (MicroPython v1.29.0, pinned by its digest): **no network**, your project and the tools
  folder mounted **read-only**, no extra privileges. The first run asks "Download the
  MicroPython unix image (about 330 MB)?" - nothing is downloaded before you say yes. The image
  is built for `linux/amd64`; on an ARM computer (Apple Silicon) Docker runs it emulated, which
  is slower. For a project inside WSL Docker is the only way.
- **A `micropython` program is the alternative**: set `micropython.unix_runner` to `command`
  and `micropython.unix_command` to the program - `micropython` on Linux / macOS (Debian and
  Ubuntu have a `micropython` package; it may be old), or `wsl -e micropython` on Windows (`-e`
  is required; the drive paths are passed to WSL as `/mnt/c/...`). A native Windows
  `micropython.exe` is **not** supported (use Docker or WSL). **This route runs your project's
  code directly, with your rights and your network access** - Docker is the sandboxed one.
  When a run is stopped (Cancel, the time limit) the editor ends `wsl.exe`, but the Linux
  `micropython` process inside WSL may keep running until it finishes by itself; the editor
  does not wrap it in `timeout` - end it with `pkill micropython` in a WSL terminal if needed.
- The unix port has no `unittest`. The first run downloads it from micropython-lib (host side,
  https, checked) into the editor's cache (`.../mpy-unix/lib`) and says so in the output; later
  runs need no network at all.
- Test files are the ones matching `micropython.test_glob` (default `tests/test_*.py`, relative
  to the project); modules are found in the sync root **of the active target** (see
  "Several boards in one project"; with two or more targets the output names it), its `lib/`
  and the test file's own
  folder. **MicroPython: Run Current Test File (No Board)** runs only the active (saved) `.py` file
  (its name must be importable: `test_v2.py`, not `test.v2.py`).
  **MicroPython: Cancel Tests** stops a run (the container is killed too). A run that takes
  longer than `micropython.test_timeout_s` (default 120 s, 0 = no limit) or prints more than
  16 MB is stopped and reported as not finished. The sync root must lie inside the project.
- The tests run with micropython-lib's own `unittest`, so `subTest`, `expectedFailure`,
  `addCleanup` and skips behave as on a board.
- The run shows in the **Debug Console** (one line per test - the editor's own, `unittest`'s
  `name (Class) ... ok` lines are hidden - then a summary); each failing or
  erroring test is a row in **Problems** on the line it failed at (cleared when the next run
  starts); `.untitled/local/mpy-tests.xml` has the results as JUnit XML. A test file that cannot
  be loaded (a syntax error, a missing module) is one error.
- **`machine`, `network` and the other board modules do not exist on the unix port**: a test
  that imports them fails with `ImportError`. Fake them in the test, for example
  `sys.modules["machine"] = FakeMachine()` before the import of the code under test.
- Tests run your code, so the folder must be trusted (Project: Trust This Folder). The program
  settings (`unix_runner`, `unix_image`, `unix_command`) are machine settings: a project cannot
  change them unless its folder is trusted.

## Settings

All under `"micropython"` (reference: [settings](reference/settings.md)); a project can
override the connection / run / sync keys in `.untitled/project.json`:
`port`, `baudrate`, `interrupt_on_connect`, `reconnect_timeout_s`, `run_timeout_s`,
`soft_reset_before_run`, `board`, `targets`, `pin_checks`, `check_imports`, `sync_root`, `device_root`, `sync_exclude`, `sync_delete_remote`, `secrets_file`;
editor UI: `repl_max_lines`, `open_repl_on_connect`, `reconnect_auto_s`, `chart_max_points`;
packages: `mip_index` (machine scope);
mount: `mount_writable` (machine scope);
tests without a board: `test_glob`, `test_timeout_s`, and the machine settings `unix_runner`, `unix_image`, `unix_command`.

## Pin checks

A Python file that imports `machine` is checked against its board (the status field shows
which: a `# board: esp32s3` comment, `micropython.board`, the connected board, else ESP32 —
shown with a `?`; then the checks still run, against ESP32). Problems appear like any other:
squiggles, the gutter, hover text, F8, the Problems pane and the status-bar counts (source
`micropython`). Nothing needs a connected board, and untitled tabs are checked too. The file is
read, never run.

**Errors:** a pin that does not exist on the board (`no-gpio`), is wired to the flash
(`flash`), has no ADC / touch / DAC although it is used as one (`no-adc`,
`no-touch`, `no-dac`; the message lists pins that do), is input only but driven as an output
(`input-only`), or an ADC channel the board does not have.
**Warnings:** pins that work only with care — strapping pins that misbehave when pulled,
the UART0 pins used by the REPL, PSRAM pins on a WROVER, the native USB pins of the S2 / S3 /
C3, the Pico W's wireless pins (`strap`, `uart0`, `psram`, `usb`, `wifi`), a pull-up / pull-down on a pin without one (`no-pull`),
an ADC2 pin read while Wi-Fi is imported (`adc2-wifi`), one pin used by two different
peripherals (`duplicate`) and a pin name the board does not know (`unknown-name`). Notes that
are only worth knowing (for example the ESP32's GPIO 12) are shown on hover, not as problems.

**What is understood:** `Pin`, `Signal`, `ADC`, `TouchPad`, `DAC`, `PWM`, `I2C` / `SPI` /
`UART` / `I2S` (and the Soft variants) with their `scl` / `sda` / `tx` … arguments,
`NeoPixel`, `OneWire`, `DHT11` / `DHT22`, with `machine.` in front or not. A pin is a number,
a name assigned **once** at the top level of the file to a number or string (`LED = 2`), a
board name (`Pin("LED")`) or a nested `Pin(...)`. A pin computed at run time, a name from
another module (`from config import PIN`), a rebound name or arithmetic is skipped silently.
Files over 1 MB are not checked. While the file has a syntax error the last result stays
(squiggles may sit slightly off until the file parses again).

**Hover** a pin expression: the GPIO number / name, what the pin can do (ADC channel, touch,
DAC, RTC, input only, no pull), the board's notes for it with their severity (strapping,
flash, UART0, USB …) and every other place in the file that uses the same pin ("also used at
line 12 (adc)"). It appears next to the language server's hover and your plugins' hovers.

Turn it all off with `micropython.pin_checks` (default `true`; a project can override it in
`.untitled/project.json`): squiggles disappear and nothing runs. The check runs in the
background about 0.4 s after you stop typing, right after opening or saving, and when the
board changes; a file you are not looking at is checked when you switch to it.

## Trying it without a board

A fake board for experiments (in-memory filesystem, a MicroPython-like REPL). It is a
development tool, run from a source checkout (it is not part of the installed app):

```
uv run python tools/fake_mpy_board.py --port 7777 --seed path/to/files
```

then set `"micropython.port": "socket://127.0.0.1:7777"` (or pick "Other port…").
