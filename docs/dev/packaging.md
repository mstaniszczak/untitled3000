# Packaging and installers

Three builds, one documented script per OS. All of them use one PyInstaller spec and get
their version from one place. A pushed release tag runs the three scripts on GitHub Actions
(`.github/workflows/release.yml`, see [Releases](#releases)); they work the same way by
hand. The tests have their own workflow (`.github/workflows/tests.yml`,
[testing → CI](testing.md#ci)); the release workflow builds and self-tests the packages.

| OS | script | runs on (by hand / release workflow) | artefacts in `dist/` |
|---|---|---|---|
| Windows x64 | `packaging/build_windows.ps1` | Windows 10/11 / `windows-latest` | `untitled3000-<v>-win-x64-setup.exe`, `untitled3000-<v>-win-x64-portable.zip` |
| Linux x86_64 | `packaging/build_linux.sh` | Ubuntu 22.04 (WSL2 `Ubuntu-22.04`) / `ubuntu-22.04` | `untitled3000-<v>-linux-x86_64.AppImage` (+ `.zsync`), `Untitled3000-x86_64.AppImage` |
| macOS arm64 | `packaging/build_macos.sh` | the Mac / `macos-latest` (Apple silicon) | `untitled3000-<v>-macos-arm64.dmg` |

`dist/` and `build/` are git-ignored; never commit artefacts. User-facing instructions:
[Installing and updating](../user/install.md).

## Building blocks

- **Version**: `[project] version` in `pyproject.toml` (semver) is the only source;
  `untitled3000.__version__` must match (`tests/test_packaging.py`).
  `packaging/versions.py` turns it into every installer's spelling: `semver` (file names,
  Inno `AppVersion`), `windows` (4-part `VersionInfoVersion`: `1.2.3.65535` for a release,
  `1.2.3.4001` for `-rc.1` — sorts like semver), `debian` (`1.2.3~rc.1`), `mac_short` /
  `mac_build` (`CFBundleShortVersionString` / `CFBundleVersion`). `U3K_BUILD_VERSION=0.0.2`
  overrides it for installer tests only.
- **PyInstaller** (`packaging/untitled3000.spec`, entry `packaging/entry.py`), *onedir*: the
  app is a folder (`untitled3000[.exe]` + `_internal/`), no unpacking at every start
  (frozen start ≈ 0.6 s on Windows). Bundled: `untitled3000/data` (defaults, themes,
  preview page + Mermaid, icons), `docs/`, `CHANGELOG.md` (Help: What's New), the package
  metadata, our package also as plain `.py` files, **debugpy** as plain files (see below), `WebView2Loader.dll` on Windows
  (loaded at run time, so PyInstaller would miss it).
- **Frozen-mode code** (`core/paths.py`): `is_frozen()`, `docs_dir()` (the bundled
  `_internal/docs`), `package_data_dir()` works unchanged (modules get a `__file__` inside
  the bundle). `sys.executable` is the editor itself, so:
  - the debugger's `sys.executable -m debugpy.adapter` is answered by the app
    (`__main__.python_module_request`, allow-list `debugpy.adapter`); the adapter starts the
    debuggee's own Python with debugpy's launcher from `_internal/debugpy`; the adapter's
    environment sets `PYTHONPYCACHEPREFIX=<cache>/pycache` (unless the user has one), so
    that Python never writes `__pycache__` into the bundle (a broken seal of the signed
    `.app`; a recompile on every debug start from the read-only AppImage) —
    `services/dap/adapters.bundle_pycache_env`;
  - the debuggee interpreter lookup never falls back to the editor's executable in a
    frozen build (a clear "no Python interpreter found" instead).
- **Linux, frozen**: the PyInstaller bootloader sets `LD_LIBRARY_PATH` to the bundle;
  `platform.restore_child_environment()` gives child processes the user's value back.
- **Icons**: `tools/gen_icons.py` draws the icon and writes the window PNGs
  (`data/icons/`), `packaging/icons/untitled3000.ico` and `.icns` (written by hand, no Mac
  needed). The `.icns` puts the artwork on a squircle plate on Apple's icon grid
  (`mac_master`): macOS 26+ shows any other shape inside a small grey plate. Re-run only when
  the design changes; the files are committed.
- **Bundled tools**: ruff, basedpyright + Node.js, a standalone Python, ripgrep, uv and
  (Windows) MinGit — see [Bundled tools](#bundled-tools-complete-package).
- **Two Pythons**: the app runs on 3.15 (frozen by PyInstaller from the build venv:
  `requires-python` in `pyproject.toml`, `.python-version`, `UV_PYTHON` in the release
  workflow; plugins run in it too); the bundled interpreter for users' projects without a
  venv (and basedpyright's fallback) is 3.12, independent of it — `PYTHON_REQUEST` in
  `packaging/bundle_tools.py` is the only place that sets it.
- **`--self-test`** (`ui/selftest.py`): the installed app checks itself — documentation tab
  (bundled docs + WebView), a Markdown preview, edit + save, the git gutter in a fresh
  repository (with the editor's own git lookup), every bundled tool runs, and basedpyright
  + ruff on a Python file in a folder without a venv (both `running`, a diagnostic from
  each, a hover answer; the line says `(bundled)` per server), on Windows that the editor
  does not run with RedirectionGuard (`redirection_guard`, see the installer below), and a
  trusted project (opened as the project, like Open Folder) whose own uv-made `.venv` holds
  the Python language server (`lsp_venv`,
  `services/selftest_venv.py`: a tiny offline-built wheel whose console script
  `basedpyright-langserver` answers `initialize`; on Windows the venv reaches its base Python
  through a junction like uv's own Pythons; skipped without `uv` on `PATH`) — prints
  `SELFTEST <check> ok|FAIL|skipped` lines and exits 0 / 1. It uses a temporary `U3K_HOME`
  unless one is set. `--bench-startup` prints the start time.

## Bundled tools (complete package)

The installed editor needs nothing else for Python: every build carries a `tools` folder
(`packaging/bundle_tools.py`, run by each build script right after PyInstaller; layout =
`core/bundled.py`'s table) next to the app's data — Windows / Linux
`<app>/_internal/tools` (so the Windows setup's `[InstallDelete]` of `_internal` removes the
previous version's tools on update), macOS `Untitled 3000.app/Contents/Resources/tools`
(`_MEIPASS` is `Contents/Frameworks`; code signing wants no loose files there).

| tool | from | in the bundle | Windows | Linux |
|---|---|---|---|---|
| ruff 0.17.6 | the build venv's `ruff[.exe]` (`uv.lock`) | `ruff/ruff[.exe]` | 27.0 MB | 24.5 MB |
| basedpyright 1.40.2 | the `basedpyright` wheel (`uv.lock`): `langserver.index.js`, `package.json`, `dist/pyright-langserver.js`, `dist/typeshed-fallback/` — not the CLI (`pyright.js`) or source maps | `basedpyright/` | 22.1 MB | 22.1 MB |
| Node.js 24.19.0 | `nodejs-wheel-binaries` (basedpyright's dependency, `uv.lock`): only the `node` binary, no npm / corepack | `node/node[.exe]` | 103.7 MB | 126.0 MB |
| Python 3.12.16 (pinned: `PYTHON_REQUEST`) | python-build-standalone via `uv python install 3.12.16 --install-dir build/tools-cache/… --no-bin [--no-registry]` (never the user's uv folders, no registry entries); without tkinter / IDLE / turtle / the test suite / static `libpython*.a`; pip + ensurepip kept; uv's `EXTERNALLY-MANAGED` marker kept (pip works in venvs made from it, not in the bundle itself) | `python/` | 50.5 MB | 90.4 MB |
| ripgrep 16.0.0 | GitHub release archive, pinned SHA-256 | `rg/rg[.exe]` | 4.1 MB | 5.2 MB |
| uv 0.13.10 | GitHub release archive (`uv-<target>.zip` / `.tar.gz`; Linux: the static musl build), pinned SHA-256 from the release's `.sha256` files; only `uv[.exe]` (not `uvx` / `uvw`) | `uv/uv[.exe]` | 32.8 MB | 44.8 MB |
| MinGit 2.56.1 (Windows) | Git for Windows release `MinGit-2.56.1-64-bit.zip`, pinned SHA-256, unmodified | `git/` (+ `SOURCE.txt`) | 96.2 MB | — |
| | | **total** | **304 MB** | **269 MB** |

Plus `manifest.json` (versions, licences: *Help: About* lists them via
`core.bundled.versions()`) and `LICENSES/<tool>/` (ruff's and basedpyright's dist-info
licences, typeshed's, Node's `LICENSE` from the release tag, CPython's `LICENSE.txt` + a
note on python-build-standalone's third-party libraries, ripgrep's `COPYING` / `LICENSE-MIT`
/ `UNLICENSE`, uv's `LICENSE-MIT` / `LICENSE-APACHE` from the release tag, MinGit's
`LICENSE.txt` + `SOURCE.txt`). Downloads are cached in
`build/tools-cache` (Linux: `~/.cache/untitled3000-build/tools-cache`) and verified.

Package sizes (before → with the tools): Windows setup 22 → 92 MB, portable zip 28 → 139 MB,
installed folder 74 → 364 MB; AppImage 30 → 111 MB (app folder 91 → 377 MB); macOS: not
measured yet (expect ≈ Linux).

**Resolution** (always the user's / project's choice first, the bundle last; running from
source `core.bundled.tools_dir()` is `None` and nothing changes; a configured absolute
command is never replaced):

| what | order |
|---|---|
| language servers (`servers.resolve_command`) | path in the command as is → project `.venv` / `venv` → `PATH` → bundle (`ruff` → `ruff/ruff`, `basedpyright-langserver` → `node/node basedpyright/langserver.index.js`) → the editor's own folder → LLVM folders |
| basedpyright's `python.pythonPath` (`servers.fallback_python`) | setting → project venv → (python on `PATH`: left to the server) → bundled Python |
| debuggee Python (`dap.python.resolve_interpreter`) | launch `"python"` → `project.json` → project venv → `PATH` → bundled (source `"bundled"`) |
| ripgrep (`file_index.resolve_rg`) | `search.rg_path` → `PATH` → winget folder → bundled → built-in search |
| git (`GitRunner.executable`) | `git.path` (missing = error) → `PATH` → bundled MinGit (Windows); WSL repositories keep the distribution's git |
| uv for plugin environments (`services/plugin_env.find_uv`) | **bundled first** (the pinned uv the editor was tested with) → `plugins.uv_path` → `PATH` (running from source: uv on `PATH`, as `uv run` puts it there) |

The *Language Servers* details tab shows `source: bundled with the editor`
(`ServerDetails.bundled`) and the log says `LSP: using the bundled …` / `git: using the
bundled …`.

`bundle_tools.py` ends with a check of the folder (`--check-only` runs just that): each
program's `--version`, the Python imports `ssl`, `sqlite3`, `ctypes`, `venv`, `ensurepip`,
`pip`, and an LSP `initialize` handshake with `ruff server` and the bundled basedpyright.
`--self-test` of the built app adds the `bundled` and `lsp` checks (see below).

**Updating** the tools: ruff / basedpyright / Node.js = bump them in `uv.lock`
(`uv lock --upgrade-package ruff` …) and rebuild; ripgrep / MinGit = change the pinned
version + SHA-256 (from the release's `.sha256` file / release notes) at the top of
`bundle_tools.py` (uv: `UV_VERSION` + `UV_ASSETS`, the four `<asset>.sha256` files of the
release); Python = `PYTHON_REQUEST`, an exact patch release (the build stops when uv
installs another one; `uv python list 3.12 --all-versions` shows what the pinned uv knows —
update uv for newer ones). `-NoTools` (Windows) / `U3K_NO_TOOLS=1` (Linux, macOS) builds
without them (quick test builds).

**Still needed from the system**: git on macOS (Xcode Command Line Tools) and Linux
(distribution package); `gh` / `glab` for code review; clangd, compilers, `lldb-dap` / `gdb`
for the `cpp` pack (LLDB on Windows also wants its own Python 3.10 DLL); WebView2 (Windows,
part of the OS), GTK 3 + WebKitGTK 4.1 (Linux). MinGit has no `git-lfs`; ssh comes from MinGit's own
`usr/bin/ssh.exe`. MinGit's system config (`git/etc/gitconfig`) sets `core.autocrlf=true`
and the Git Credential Manager like a default Git for Windows install.

## Updates in place (all OSes)

There is always **one** installation; a newer package replaces the older one. User data
(settings, keymap, sessions, hot exit, plugins) lives only in the platformdirs folders
(`%APPDATA%\Untitled3000`, `~/.config` + `~/.local/share`, `~/Library/Application Support`)
and is never touched by an install, update or uninstall.

| | identity that must never change | update | same version | older version |
|---|---|---|---|---|
| Windows | Inno `AppGuid` `5DE9F773-1987-4EA1-8451-EA42A1DCD859`, mutex `Untitled3000.Running` | same folder (`UsePreviousAppDir`), old `_internal` deleted first, one uninstall entry | repair | refused (`/ALLOWDOWNGRADE` overrides) |
| Linux | file name `Untitled3000-x86_64.AppImage`, update info | replace the file; or AppImageUpdate via `.zsync` | — | — (user's choice) |
| macOS | `CFBundleIdentifier` `com.mstaniszczak.untitled3000`, name `Untitled 3000.app` | drag to Applications → Replace | — | — (Finder replaces) |

## Windows

Prerequisites: [uv](https://docs.astral.sh/uv/), Inno Setup 6
(`winget install JRSoftware.InnoSetup --scope user` → per user, no admin). The script finds
`ISCC.exe` through `-Iscc`, `U3K_ISCC`, PATH, `%LOCALAPPDATA%\Programs\Inno Setup 6`,
`Program Files` or the uninstall registry entry.

```
powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1   # ~2 min
powershell -ExecutionPolicy Bypass -File packaging\selftest_windows.ps1 -Zip dist\untitled3000-0.1.0-win-x64-portable.zip
powershell -ExecutionPolicy Bypass -File packaging\smoke_windows.ps1 -Setup dist\untitled3000-0.1.0-win-x64-setup.exe
```

`selftest_windows.ps1` unpacks the portable zip into a temporary folder (no install, no
registry) and runs its `--self-test` twice like the smoke test below — with the current
`PATH` and with `PATH` = `System32` only (requires `SELFTEST bundled ok`, basedpyright and
ruff `(bundled)`, `git: bundled`; the first run also `SELFTEST lsp_venv ok`, so `uv` must be
on `PATH`); it prints the Edge WebView2 runtime version first. The release workflow runs it
after the build, then the installer smoke test below.

`build_windows.ps1`: `uv sync --locked` → PyInstaller → bundled tools into
`_internal\tools` (+ their check) → `--bench-startup` self-check of the built exe
(temporary `U3K_HOME`; the first idle must come within `U3K_STARTUP_LIMIT_MS`, default
4500 ms) → portable zip (one folder `Untitled 3000`) → `ISCC` (≈ 3 min with
the tools). Switches: `-SkipInstaller`, `-SkipSelfTest`, `-NoTools`.

The installer (`packaging/windows/untitled3000.iss`): per-user (`PrivilegesRequired=lowest`,
`{autopf}` = `%LOCALAPPDATA%\Programs\Untitled 3000`; deliberately no all-users option — two
scopes would be two installations), Start-menu entry, optional desktop icon, optional
*"Open with Untitled 3000"* for all files (`HKCU\Software\Classes\*\shell\Untitled3000` +
`Applications\untitled3000.exe`), uninstaller. `AppMutex` makes the setup refuse to run while
an editor runs (`platform.announce_running()` holds the mutex); `[Code]` compares the
installed `DisplayVersion` (semver, pre-releases before releases) and refuses downgrades.
`tests/test_packaging.py` checks that the script deletes nothing outside `{app}`.

**File associations** (task `associations`, *Offer Untitled 3000 for text and code files*,
checked by default; per user, HKCU, no elevation). Setup remembers ticked **and** unticked
tasks (`Inno Setup: Selected / Deselected Tasks` in the uninstall key), so an update from a
version without the task finds it unknown and uses its default: ticked; a user who later
unticks it keeps it unticked. It offers the editor, never makes it the default program: no
value under `.ext` itself and no `UserChoice` (a test checks that). Written: the ProgId
`Untitled3000.File` (name, icon, open command), `Software\Classes\.ext\OpenWithProgids`
(value `Untitled3000.File`) per extension, `Software\Untitled3000\Capabilities`
(`ApplicationName`, `ApplicationDescription`, `FileAssociations` `.ext` → ProgId), the value
`Untitled3000` in `Software\RegisteredApplications`, and
`Applications\untitled3000.exe\SupportedTypes`. `Applications\untitled3000.exe` itself
(`FriendlyAppName`, `shell\open\command`) is shared with the `openwith` task: both entries
carry `Tasks: openwith associations`, so either task, both, or — with neither —
`RemoveApplicationsEntry` deleting the key gives the right result; it deletes only a key
Setup wrote (`FriendlyAppName`), never the one Windows makes for *Choose another app* (the `*\shell\Untitled3000` entry of
`openwith` is not cleaned when that task is unticked on an update: unchanged behaviour).
Shared keys (`OpenWithProgids`, `RegisteredApplications`, `SupportedTypes`) are only ever
touched value by value (`uninsdeletevalue`; `RemoveAssociations` in `[Code]` for an update
that unticks the task, which Setup would not undo by itself). The extensions are one
`#define AssocExts` list; ISPP's `#for` expands it into the `[Registry]` lines and `[Code]`
walks the same string. `core/file_associations.associated_extensions()` derives the list
from `core/syntax.py` minus `RUN_ON_DOUBLE_CLICK` (`.bat .cmd .ps1 .psm1 .psd1` — Windows
runs them — and `.pyw`; `.py` and `.js` stay on purpose) and
`tests/test_packaging.py` keeps the two equal: a new syntax extension needs the `.iss` list
updated (the test says so). Leftovers after removing the task or uninstalling: empty `.ext`
keys (the values are gone). An extension dropped from the list in a later release stays
registered until the uninstaller runs (its value is in the uninstall log).

In the editor, **Application: Set as Default Editor…** (`app.set_default_editor`) opens
`ms-settings:defaultapps?registeredAppUser=Untitled3000` (the value name under
`RegisteredApplications`; documented by Microsoft for Windows 11 21H2 / 22H2 with the
2023-04 update or later — we use build ≥ 22621) and the plain `ms-settings:defaultapps`
elsewhere. The decision is `core/file_associations.default_apps_action`; the registry check
(`RegisteredApplications` names us and the ProgId's open command is this exe — a portable
copy next to an installed one does not count) and `os.startfile` are in
`platform/winassoc.py`. Not Windows or not registered: a message, nothing opens.
`RedirectionGuard=no`: Inno Setup 6.7+ turns Windows' RedirectionGuard on for Setup by
default, and a Setup that did not elevate (ours never does) passes it on to every program it
starts — the editor from *Launch Untitled 3000* included. No process can turn it off again,
and everything the editor starts inherits it, so no junction made by the user can be
followed: a project `.venv`'s basedpyright died at once (uv's launcher → the venv's
`python.exe` → `…\uv\python\cpython-3.x-…`, a junction: *"uv trampoline failed to spawn
Python child process / entity not found (os error 2)"*), and so would terminals, tasks or
the debugger on such paths. The editor logs a warning when it starts with the guard
(`platform.redirection_guard()`); `/U3KSELFTEST=1` (release checks only) makes Setup run the
installed app's `--self-test` itself, hidden, its output in the `/LOG` file.

**The `u3k` command** (task `shellcommand`, *Add the "u3k" command to PATH*, checked by
default): `[Files]` installs `packaging/windows/u3k.cmd` as `{app}\bin\u3k.cmd` and `[Code]`
(`CurStepChanged` → `AddToUserPath`) appends `{app}\bin` to the user `PATH`
(`HKCU\Environment\Path`, `REG_EXPAND_SZ`) unless an entry already names it
(case-insensitive, quotes / trailing `\` ignored); `ChangesEnvironment=yes` makes Setup and
the uninstaller broadcast `WM_SETTINGCHANGE`. An update with the task unticked removes the
launcher (`[InstallDelete]`) and the entry; the uninstaller removes the entry
(`CurUninstallStepChanged`), nothing else in `PATH`. The launcher is
`start "" "%~dp0..\untitled3000.exe" %*`: a batch file waits for the program it runs, `start`
does not, and keeps the current folder, so the editor resolves `.` and relative paths
itself (`__main__.command_line_paths`); the exe is windowed (`console=False` in the spec).
`u3k.cmd` is generated from `core/shell_command.SETUP_LAUNCHER` (CRLF;
`tests/test_packaging.py` compares them). cmd.exe limits: no UNC current folder (`u3k .` in
a `\\wsl.localhost\…` folder from PowerShell opens `C:\Windows`; full paths work), and
PowerShell passes `a&b.txt` unquoted, which cmd splits — the same as any `.cmd` shim.

The in-app command **Application: Install 'u3k' Command in PATH**
(`app.install_shell_command`; `app.uninstall_shell_command` undoes it) covers the portable
zip, the AppImage, macOS and source runs. Pure parts (script text, `PATH` string edits,
install / uninstall with an injected `UserPath`) are in `core/shell_command.py`, the
registry and the broadcast in `platform/winenv.py` (`platform.user_path()`), the command in
`ui/commands/app_cmds.py`, which runs the file / registry work through
`AsyncRuntime.run_blocking` and reports in a message box. The launcher goes into
`core/paths.shell_command_dir()`: `%LOCALAPPDATA%\Untitled3000\bin` on Windows (added to the
user `PATH`; local, not roaming — it names this machine's exe), `~/.local/bin` on Linux /
macOS (no shell start-up file is edited; the message says when the folder is missing from
the `PATH` the editor inherited — `platform.inherited_path()`, before the tool folders were
appended), `<U3K_HOME>/bin` under `U3K_HOME`. Targets: the exe, the AppImage (`$APPIMAGE`,
not the short-lived mount), the binary inside the `.app`, or from source this Python
(`pythonw.exe` on Windows) with `-m untitled3000`; POSIX scripts run it with
`nohup … >/dev/null 2>&1 &`. Every launcher carries the marker comment
`u3k launcher written by Untitled 3000`: a `u3k` without it is never replaced or removed.
On an installed build where Setup's launcher is on the `PATH` the command does nothing and
says so.

**Smoke test** `smoke_windows.ps1 -Setup <vN> [-UpgradeSetup <vN+1>]` (refuses to run when the
editor is already installed for the user; the release workflow runs it on a fresh runner):
silent per-user install into a temp folder with `/U3KSELFTEST=1` → the setup log shows
Setup did not enable RedirectionGuard and the self-test Setup started passed
(`SELFTEST redirection_guard ok`, `SELFTEST RESULT ok`) → uninstall entry, Start-menu
shortcut, `--bench-startup` (first idle within `U3K_STARTUP_LIMIT_MS`, default 4500 ms),
`--self-test`, and `--self-test` once more with `PATH` = `System32` only (requires `SELFTEST bundled ok`, basedpyright and
ruff `(bundled)`, the git gutter with `git: bundled`) → `bin\u3k.cmd` and `bin` on the user
`PATH`; `u3k .` returns at once and starts the installed editor (temporary `U3K_HOME`) → (with
`-UpgradeSetup`) update without `/DIR` lands in the same folder, stale files gone, one
entry → the older setup is refused → same-version repair with the *Open with* task → a
running editor blocks the setup → silent uninstall: entry, shortcut, context menu, files,
`u3k.cmd` and its `PATH` entry gone, the file associations gone (ProgId, Capabilities,
`RegisteredApplications` value, every `OpenWithProgids` value; the shared keys stay),
`%APPDATA%\Untitled3000` untouched. After the first install the same version is installed over
itself with `/MERGETASKS="!associations"`, `"openwith,!associations"`, `"associations,!openwith"`
and both, and the registry is checked each time (offered or not, never a default program,
`Applications\untitled3000.exe` present exactly when either task is ticked). A test build of a newer version:
`$env:U3K_BUILD_VERSION="0.0.2"; .\packaging\build_windows.ps1 -SkipSelfTest`.

Silent install by hand: `setup.exe /VERYSILENT /CURRENTUSER [/DIR="…"] [/MERGETASKS="openwith,desktopicon"] [/LOG="…"]`
(`/MERGETASKS="!shellcommand"` leaves out the `u3k` command).

## Linux (AppImage, built on Ubuntu 22.04)

The AppImage runs on systems whose glibc is at least the build machine's, so it is built on
Ubuntu 22.04 (glibc 2.35) — never on anything newer.

**wxPython**: PyPI has no Linux wheels and extras.wxpython.org stops at 4.2.5 for
ubuntu-22.04, so uv builds wxPython 4.3.x **from the sdist** (no `pyproject.toml` change:
the universal `uv.lock` already has the sdist). Measured on 32 cores: 343 s; afterwards uv
reuses the wheel from its cache. wxWidgets' configure picks up GTK 3, WebKitGTK 4.1,
EGL/GL; GStreamer (wx.media), libnotify, libsecret, gspell are optional and not used.

Prerequisites (apt, once; Ubuntu 22.04):

```
sudo apt-get install -y build-essential pkg-config libgtk-3-dev libwebkit2gtk-4.1-dev \
    libgl-dev libegl-dev libjpeg-dev libpng-dev libtiff-dev libsm-dev libxtst-dev \
    libexpat1-dev libfuse2
```

(GTK/WebKitGTK/GL/image headers for the wxPython source build; `libfuse2` to run AppImages
— appimagetool and the result.) Plus uv (`curl -LsSf https://astral.sh/uv/install.sh | sh`);
uv brings its own Python 3.15 (`.python-version`). appimagetool and the AppImage type2
runtime are downloaded on the first run into `~/.cache/untitled3000-build/tools` — pinned releases
(`APPIMAGETOOL_VERSION`, `RUNTIME_VERSION` at the top of the appimagetool step), each
checked against its SHA-256 (a cached copy too) and the runtime passed with
`--runtime-file`, so appimagetool never fetches a moving "continuous" build. To update:
take the asset digests from the GitHub release (`gh api
repos/AppImage/appimagetool/releases/tags/<tag> --jq '.assets[] | [.name, .digest]'`,
the same for `AppImage/type2-runtime`), check them against a download, and change the
version + SHA-256 pairs. `APPIMAGETOOL` points to a different appimagetool (the pinned
runtime is still used).

```
wsl -d Ubuntu-22.04 --cd <repo> -- bash packaging/build_linux.sh
```

The script works from a Windows checkout under `/mnt/<drive>` (the Linux environment and
the PyInstaller work dir go to `~/.cache/untitled3000-build`, never into the repo's `.venv`,
which belongs to Windows). Steps: `uv sync --locked` → PyInstaller → AppDir (`AppRun`,
`untitled3000.desktop`, icon, AppStream file) → appimagetool with update information
`gh-releases-zsync|mstaniszczak|untitled3000|latest|untitled3000-*-linux-x86_64.AppImage.zsync`
(override with `U3K_APPIMAGE_UPDATE_INFO`, empty = none) → `--self-test` of the AppImage
through WSLg, then once more with `PATH=/usr/bin:/bin` requiring the bundled basedpyright
and ruff (`U3K_SKIP_SELFTEST=1` skips both). After bundling the tools the script checks
every ELF file in them with `objdump -T` (binutils, part of `build-essential`): none may need
a glibc newer than 2.35 (measured: Node.js needs 2.28 and the system's `libstdc++` with
`GLIBCXX_3.4.21`; python-build-standalone targets 2.17; rg is static musl). Never `strip` the python-build-standalone binaries — 22.04's
binutils breaks their symbol versions.

**What is bundled**: Python, wxPython's own libraries and the less universal image
libraries. **Not** bundled (the spec filters them): GTK, GLib, Pango/Cairo, WebKitGTK and
libsoup (WebKit starts helper processes from a fixed system path, a bundled copy breaks
them), X11/Wayland/GL/EGL, fontconfig/freetype, D-Bus, `libstdc++`/`libgcc_s` (the system's
GL drivers need the newest). Users need GTK 3 and WebKitGTK 4.1 (without WebKitGTK the
preview shows a hint, the rest works).

**Release workflow** (`ubuntu-22.04` runner, not `ubuntu-latest`: glibc 2.35): the apt
packages above plus `xvfb`, `xauth`, `dbus`; the script runs under
`dbus-run-session -- xvfb-run -a` (the self-tests need a display) with `U3K_STRICT=1` (no
display or a glibc newer than 2.35 is an error instead of a warning / a skipped self-test),
`UV_PYTHON_PREFERENCE=only-managed` (python-build-standalone, as in WSL) and
`APPIMAGE_EXTRACT_AND_RUN=1` (appimagetool and the self-tests run the AppImages extracted:
no FUSE mount needed on the runner). The wxPython wheel built from its sdist — tens of
minutes on the runner's 4 cores — comes from the GitHub Actions cache that the Linux job of
`tests.yml` saves on a push to `main` (key: wxPython, Python and uv versions, Ubuntu 22.04);
the release build only restores it. GitHub scopes caches by ref: a tag run can restore what
`main` saved, nothing of other branches or tags — so a tag pushed after its commit's tests
ran on `main` finds the wheel, and only a new wxPython not yet built on `main` is compiled
during the release build.

**Updates**: users keep `Untitled3000-x86_64.AppImage` and replace it. The versioned copy
and its `.zsync` are the release assets: AppImageUpdate reads the embedded update
information, finds the newest GitHub release's `.zsync` and downloads only the changed
blocks (the repository is public, so it can reach the releases without a token).

## macOS (`.app` in a `.dmg`, built on a Mac)

Prerequisites: macOS 11+ on Apple silicon, Xcode Command Line Tools
(`xcode-select --install`), uv (`curl -LsSf https://astral.sh/uv/install.sh | sh`), git.
wxPython 4.3 has macOS arm64 wheels on PyPI — nothing is compiled.

Step by step:

```
git clone <repo> untitled3000 && cd untitled3000      # or git pull in an existing clone
git checkout main
mkdir -p build
bash packaging/build_macos.sh 2>&1 | tee build/macos-build.log
open dist/untitled3000-*-macos-arm64.dmg              # drag to Applications
```

The script: checks (arch, Rosetta, Command Line Tools, uv) → `uv sync --locked` →
PyInstaller (`Untitled 3000.app`: `CFBundleIdentifier com.mstaniszczak.untitled3000`,
versions from `versions.py`, `.icns`, "Open With" for text files, dark mode allowed) →
ad-hoc code signature (`codesign --sign -`; Apple silicon refuses unsigned code;
`U3K_SIGN_IDENTITY` takes a Developer ID) → `--bench-startup` (first idle within
`U3K_STARTUP_LIMIT_MS`, default 4500 ms) and `--self-test` of the app →
the **final signature** → `hdiutil` `.dmg` with the app and an Applications link → the dmg
checked. With the tools (before signing): they go to `Contents/Resources/tools`; every
Mach-O file in there (node, ruff, rg, the Python interpreter, `libpython3.12.dylib` and its
extension modules) is signed on its own (`codesign --force --sign -`, quarantine attributes
cleared first) because `codesign --deep` does not sign loose code in `Resources`; then the
app is signed and verified (`--deep --strict`), four tools are verified one by one,
`bundle_tools.py --check-only` runs each of them, and the self-test runs a second time with
`PATH=/usr/bin:/bin` (the app adds Homebrew / `~/.local/bin` itself, so a ruff installed
there legitimately wins; the script then prints a note instead of failing).

**The signature seals every file of the bundle.** A file added, removed or changed after
`codesign` — e.g. a `__pycache__` the bundled Python writes into its stdlib while
`--check-only` or the self-test runs it from inside the `.app` — breaks the seal, and
Gatekeeper then reports a downloaded copy as *"damaged and can't be opened"* instead of
*"cannot verify the developer"* (the likely cause of the "damaged" reports up to 0.2.1,
whose script signed before those runs). So the script:

1. signs once **for the runs** (tools, then the app) and records a manifest of the bundle
   (`packaging/bundle_manifest.py write`: every path with size + SHA-256, symlinks, folders);
2. runs the tools and the self-tests with `PYTHONDONTWRITEBYTECODE=1`, `PYTHONPYCACHEPREFIX`,
   `NODE_COMPILE_CACHE` and `RUFF_CACHE_DIR` pointing to a temporary folder
   (`NODE_DISABLE_COMPILE_CACHE=1`);
3. compares the bundle with that manifest (`compare --remove-added`): anything a run still
   wrote is listed and deleted, a changed or removed file of the build stops the build;
4. signs **again, as the last change to the bundle** (each tool's Mach-O files, then the app
   with `--deep`), verifies with `codesign --verify --deep --strict --verbose=2` (an invalid
   signature stops the build) and records the manifest of the signed app;
5. builds the dmg (`ditto` into a staging folder, `hdiutil create`, retried), then **mounts
   it read-only** (`hdiutil attach -nobrowse -readonly` on a temporary mount point), verifies
   the signature of the app *inside* the image and compares it with the signed manifest
   (nothing added, removed or changed), and detaches it. `spctl --assess --type execute -vv`
   is printed for information only — it rejects an ad-hoc signature, which is expected.

`tests/test_macos_build.py` checks the manifest tool and this order of steps in the script.

**What to look at in the log** (first Mac build with the tools): the `bundle:` lines
(versions, sizes, `check …` lines incl. both `LSP initialize`), `signed N Mach-O files`
(at least node, ruff, rg, `python3.12`, `libpython3.12.dylib` and the Python's extension
modules), no `codesign --verify` error, `SELFTEST bundled ok` and
`SELFTEST lsp ok — basedpyright running (bundled), ruff running (bundled)`, no
`warning: removed, written into the bundle by a run` line (if there is one: find out what
wrote it and point its cache elsewhere), and `manifest: … matches manifest-signed.json` for
the app inside the dmg. Gatekeeper: an app copied from elsewhere keeps the quarantine flag
on everything inside — the `xattr -dr com.apple.quarantine "/Applications/Untitled 3000.app"`
below covers the tools too (that is for an ad-hoc build; a Developer ID signed and notarised
one needs no such step). With `U3K_SIGN_IDENTITY` the script signs differently and
notarises: see [Code signing (macOS)](#code-signing-macos).

Then click-test the installed app (start it, open a folder, edit and save a file, check
Help → About and the bundled tools).
**If anything fails, send back**: `build/macos-build.log`, the output of
`sw_vers; uname -m; uv --version; xcode-select -p`, and — if the app starts but misbehaves —
`~/Library/Logs/Untitled3000/untitled3000.log` and the output of
`"/Applications/Untitled 3000.app/Contents/MacOS/untitled3000" --debug` started from
Terminal. If Gatekeeper blocks a copy downloaded from elsewhere:
`xattr -dr com.apple.quarantine "/Applications/Untitled 3000.app"`.

Not verified yet (no Mac was available while writing the scripts): the PyInstaller run,
the WKWebView preview, `MacOpenFiles` (files from Finder), Cmd key handling, the app menu.

**Release workflow**: the `macos-latest` runner (Apple silicon) runs the script,
self-tests included, with `UV_PYTHON_PREFERENCE=only-managed` (python-build-standalone,
built for macOS 11+, never a Python built for the runner's newer macOS). The `.dmg` of a
tag build (and of a dry run with `-f sign_macos=true`) is signed with a Developer ID,
notarised and stapled ([Code signing (macOS)](#code-signing-macos)); any other dry run is
ad-hoc signed and **not notarised**: Gatekeeper refuses a downloaded (quarantined) copy, so
one runs `xattr -dr com.apple.quarantine "/Applications/Untitled 3000.app"` once, and if
macOS still blocks it, *System Settings → Privacy & Security → Open Anyway*
([install guide](../user/install.md#macos); the release notes' *Installing* footer names
this for packages up to 0.9.0). Control-click → *Open* no longer opens a not notarised app
since macOS 15 (Sequoia).
`hdiutil create` is retried a few times (it sometimes fails with "Resource busy" on CI
machines).

## Portability notes

- OS-specific code lives in `untitled3000/platform/`: `windows.py` / `winjob.py` /
  `winfolder.py` (ctypes) and `posixfs.py` (network file systems from `/proc/self/mounts`
  or `getmntinfo(MNT_NOWAIT)` — never touches the mounted file system, so a dead NFS server
  cannot hang the GUI). `drive_type()` uses them: NFS / SMB / sshfs / WSL's `/mnt/c` (9p)
  count as remote → watched by polling.
- Process trees: Windows job objects; POSIX `start_new_session` + `killpg`
  (`services/process.py`).
- Folder picker: Windows `IFileOpenDialog` (shows *Linux*), elsewhere `wx.DirDialog`.
- WSL features only appear on Windows (`services/wsl.py` finds no `wsl.exe` elsewhere).
- Fonts (`ui/fonts.py`): Consolas / Segoe UI on Windows; elsewhere the configured editor
  face if installed, else the first installed monospace (SF Mono, Menlo, DejaVu Sans Mono,
  …) and the system GUI font.
- WebView (`ui/preview.py`): Edge WebView2 on Windows, wx's default backend elsewhere
  (WebKitGTK, WKWebView). wx's `RunScript[Async]` wraps every script in `eval()`, which the
  preview page's CSP (no `'unsafe-eval'`) blocks in WebKitGTK / WKWebView, so on Linux and
  macOS `MarkdownPreview.run_script` hands scripts straight to the engine
  (`platform/webview.py`: `webkit_web_view_evaluate_javascript` via ctypes, from the WebKitGTK
  library wx already loaded — `RTLD_NOLOAD`, never a second WebKit by name;
  `-[WKWebView evaluateJavaScript:completionHandler:]` via the Objective-C runtime — the
  macOS path is untested). The page answers every `setDocument` with a `rendered` message.
- Keys: wx reports **Cmd** as Control on macOS, so `ctrl+…` bindings are Cmd bindings there
  (menus show ⌘); the physical Control key is `RawControlDown` and is not mapped. `alt` is
  Option. `super` (Windows / Meta key) is only reported on Linux.
- Tests on Linux (WSL; the GUI tests need WSLg), in two runs:
  `export UV_PROJECT_ENVIRONMENT=~/.cache/untitled3000-build/venv`, then
  `uv run pytest -q` (the logic tests) and `uv run pytest -q -m gui`.
  (One run of everything twice ended silently with exit code 1 at ~94 %, inside
  `test_lsp_ui.py`, after ~200 GUI windows; never in the split runs or in isolation —
  most likely WSLg running out of something. GUI windows also take the keyboard focus
  while the tests run: quiet windows are the default on Windows only, see
  [testing](testing.md#running-the-tests).) The Linux CI job splits its run the same way, and runs
the GUI tests one process per file (a native crash stays in its file). Windows-only
  tests (drive letters, UNC / WSL paths, winget) and the three preview tests that read page
  state through `RunScript` results (blocked by the CSP in WebKitGTK) are skipped there.

## Releases

A release is a git tag `vX.Y.Z` (= `v` + `[project] version` of `pyproject.toml`) and a
GitHub Release on `github.com/mstaniszczak/untitled3000` with that tag: the `CHANGELOG.md`
section as its notes and the installers as assets. The editor's update check reads exactly
that ([update check](updates.md)): `releases/latest` (not a draft, not a pre-release) and
the asset names `…-win-x64-setup.exe`, `….AppImage`, `….dmg` — keep the names.

**Versions between releases.** After a release the version moves on to the next PEP 440
*development release*, e.g. `0.2.0.dev0` after `0.1.1` (`[project] version` in
`pyproject.toml`, then `uv lock`; commit "Start 0.2.0.dev0"). `untitled3000.__version__`
comes from the package metadata, so it follows after `uv sync`. About (and *Copy Version
Info*) shows *0.2.0.dev0 (development build)*; the update check reads it as the
pre-release `0.2.0-dev.0` (`core/semver.py`), which sorts before `0.2.0` — an installed
development build is offered the release. Installer spellings (`packaging/versions.py`):
`0.2.0-dev.0` in file names, Windows `0.2.0.1000`, Debian `0.2.0~dev.0`. A development
version is never tagged: `release_check.py` reports it (the dry run of the workflow only
warns).

1. **Changelog**: everything since the last release is under `## [Unreleased]`
   (Keep a Changelog: `### Added` / `Changed` / `Fixed` / …).
2. **Version and stamp** — `pyproject.toml` holds `X.Y.Z.devN`; this sets it (and the
   project's entry in `uv.lock`) to `X.Y.Z`, and `## [Unreleased]` becomes
   `## [X.Y.Z] - <today>` with a fresh empty `Unreleased` above it (GitHub compare links
   move along). With a version that is already `X.Y.Z` only the changelog is stamped:
   ```
   uv run python tools/release_check.py vX.Y.Z --stamp
   uv sync        # the installed version (About, __version__) becomes X.Y.Z
   ```
4. **Check** (also run on its own any time): tag = version, a dated, non-empty section;
   prints the release notes — the section, then a fixed *Installing* footer (first start of
   the packages per OS: SmartScreen, `chmod +x`, the macOS quarantine steps; a link
   to `docs/user/install.md` at the tag). The footer is `INSTALL_FOOTER` in
   `tools/release_check.py` (keep it in line with the install guide; tested in
   `tests/test_release_check.py`):
   ```
   uv run python tools/release_check.py vX.Y.Z --notes-file build/release-notes.md
   ```
5. **Commit** ("Release X.Y.Z"), **tag**, **push** — the changelog must be stamped and
   committed *before* the tag:
   ```
   git tag -a vX.Y.Z -m "Untitled 3000 X.Y.Z"
   git push origin main vX.Y.Z
   ```
   Then bump to the next development version — `X.Y.(Z+1).dev0` or `X.(Y+1).0.dev0` in
   `pyproject.toml`, `uv lock`, `uv sync` — and commit that ("Start X.Y.Z.dev0").
6. **GitHub Actions** does the rest (*Actions → Release*): it builds Windows, Linux and
   macOS and publishes the GitHub Release with these notes and the installers as assets.
   The Windows packages are code-signed, which needs the maintainer twice: approve the
   `code-signing` deployment and type the SimplySign code — both through
   `uv run python tools/sign_code.py`, started right after the push (see
   [Code signing](#code-signing-windows)). Watch the run; when it is green, check the
   release page.

A pre-release (`X.Y.Z-rc.1`, any version with a `-` part) is published with
`--prerelease`: only users with `updates.include_prereleases` are told about it.

### The release workflow

`.github/workflows/release.yml`, on GitHub's standard hosted runners (free for a public
repository; never "larger runners"). Jobs:

| job | runner | does |
|---|---|---|
| `check` | `ubuntu-latest` | version from `pyproject.toml`; on a tag push `tools/release_check.py <tag> --require-on origin/main` (tag = `v` + version, a dated, non-empty CHANGELOG section, and the tagged commit is on `main`: `git merge-base --is-ancestor`, so the job checks out the full history) — fails before anything is built |
| `build-windows` | `windows-latest` | checks the Edge WebView2 runtime (installs it if missing), `build_windows.ps1 -AppOnly` (PyInstaller, bundled tools, self-test of the exe) → the app folder as the artifact `app-windows` |
| `package-windows` | `windows-latest` | in the environment `code-signing` when signing (tag builds; dry runs with `-f sign=true`), else in none: Inno Setup from the runner image (if missing: a pinned version from Chocolatey, the package checked against `INNO_SETUP_NUPKG_SHA256` before it is installed; `U3K_ISCC`), WebView2; when signing, SimplySign Desktop is installed and logged in with the maintainer's code (below); `build_windows.ps1 -FromApp … [-SignThumbprint …]` (signs `untitled3000.exe`, portable zip, Inno Setup installer signed with its uninstaller), the session is closed, `check_signatures.ps1`, `selftest_windows.ps1` on the portable zip, `smoke_windows.ps1` on the installer → `setup.exe` + `portable.zip` |
| `build-linux` | `ubuntu-22.04` | apt packages, `build_linux.sh` under `xvfb-run` (see [Linux](#linux-appimage-built-on-ubuntu-2204)) → `.AppImage` + `.zsync` |
| `build-macos` | `macos-latest` (arm64) | in the environment `code-signing` when signing (tag builds; dry runs with `-f sign_macos=true`), else in none: the signing secrets are checked, a temporary keychain gets the certificate, `build_macos.sh` (self-tests on the signed bundle, the final signature, the dmg signed + notarised + stapled, mounted read-only and the app in it verified, `spctl` must accept both; without signing: ad-hoc signature), the keychain and key files are removed (always) → `.dmg` |
| `release` | `ubuntu-latest` | tag pushes only, after all three builds: `release_check.py <tag> --notes-file …`, downloads the packages, writes `SHA256SUMS.txt`, attests the build provenance of every file listed in it (`actions/attest-build-provenance`, below), `gh release create <tag> --verify-tag [--prerelease] --title "Untitled 3000 X.Y.Z" --notes-file …` with the five packages + checksums; a re-run of an already published tag uploads only the missing assets and **fails** when a published asset differs from the rebuilt one (never `--clobber`: people may have downloaded and checked it) |
| `homebrew` | `macos-latest` | tag pushes of final releases only (no `-` in the version) once the repository variable `HOMEBREW_TAP_ENABLED` is `true`, after `release`, in the environment `homebrew-tap`: downloads the published dmg, compares its `shasum -a 256` with `SHA256SUMS.txt`, renders the cask (`tools/homebrew_cask.py`), `brew style` + `brew audit --cask --strict --online` on it in a throw-away local tap, then commits `Casks/untitled3000.rb` to the tap and pushes (below) |

Details: `permissions: contents: read` for everything, `contents: write` only for the
`release` job (`GITHUB_TOKEN`); the only other secrets are the two code-signing ones, read
only by `package-windows` in its protected environment (`tests/test_workflows.py` checks
it); `HOMEBREW_TAP_TOKEN` (below) is read only by `homebrew`. Every action is pinned to a commit SHA
with its version in a comment — update them deliberately (`gh api
repos/<owner>/<action>/git/ref/tags/<tag>`; an annotated tag needs one more step to its
commit). uv's version is pinned in the workflow (`UV_VERSION`), the editor's Python is 3.15
(`UV_PYTHON`, the same as `.python-version`). The builds run in parallel and independently
(one failing OS does not cancel the others); job timeouts 60 min (Linux 150: a cold uv cache compiles wxPython);
the packages are kept as workflow artifacts for 5 days. **Caches**: only trusted runs
write the caches a tag build restores. `setup-uv`'s caches (keyed on `uv.lock`, OS,
Python) are saved by this workflow on a tag push only, never by a dry run — a dry run can
build any branch (`-f ref=…`) in the scope of `main`, whose caches every tag run restores —
and by `tests.yml` only on a push to `main` or of a tag (`U3K_SAVE_CACHE` in both files).
Branch and pull-request runs restore, never save; what they would save would be visible to
their own ref only anyway.

**Dry run** — builds and self-tests everything, publishes nothing; the packages are the
run's artifacts (download them from the run page or with `gh run download`):

```
gh workflow run release.yml                     # the default branch
gh workflow run release.yml -f ref=my-branch    # a branch, tag or commit
gh workflow run release.yml -f sign=true        # signed Windows packages, like a tag build
gh workflow run release.yml -f sign_macos=true  # signed + notarised macOS package (no SimplySign)
gh run watch
```

The dry run also runs `release_check.py` for the current version and shows a warning (not
an error) when the changelog is not ready yet. It saves no cache (see *Caches* above). The
workflow file comes from the branch the run starts from, the code from `ref`: a ref older
than the split Windows jobs (0.9.0) has no `-AppOnly` / `-FromApp` — start such a run on
that ref instead (`gh workflow run release.yml --ref v0.8.1`).

**Signatures**: the Windows packages are code-signed and the macOS package is signed with a
Developer ID, notarised and stapled (below); the AppImage has no signature. Users can compare the files with `SHA256SUMS.txt` of the release. The
[install guide](../user/install.md) explains all of this to users, and so does the
*Installing* footer of every release's notes.

### Homebrew tap

macOS users can install with `brew install --cask mstaniszczak/untitled3000/untitled3000`.
The cask lives in the **public** repository `mstaniszczak/homebrew-untitled3000`
(`Casks/untitled3000.rb`). Nobody edits it by hand: the job `homebrew` of `release.yml`
writes the whole file for every final release from `packaging/homebrew/untitled3000.rb.in`
(`tools/homebrew_cask.py render --version X.Y.Z --sha256 <64 hex>`; stdlib only, refuses a
pre-release version or a malformed checksum). Facts in the template come from the package:
the app `Untitled 3000.app`, bundle id `com.mstaniszczak.untitled3000` (the `zap` paths:
`Preferences/<bundle id>.plist` and `Saved Application State/<bundle id>.savedState` exist only
when Cocoa writes them for the app, harmless in `zap` otherwise; the others are the
platformdirs folders of `core/paths.py`; `~/.local/bin/u3k` from *Install 'u3k' Command* is left
alone on purpose: it is a file the user asked for, outside the app's folders), arm64 only, `depends_on :macos` (no minimum: the bundle's `LSMinimumSystemVersion`
11.0 is below the oldest macOS Homebrew itself runs on), the asset `untitled3000-<version>-macos-arm64.dmg` of the release, and `livecheck`
with `strategy :github_latest`.

The job's order: the dmg is downloaded from the *published* release; its checksum must
equal the line of `SHA256SUMS.txt` and `gh attestation verify` must accept it (`--repo` and
`--signer-workflow` of this workflow: the `release` job attests every file of
`SHA256SUMS.txt`), so a cask never points at a file that differs from the attested one; then
style + audit, only then the push, so a cask that fails them never reaches
users. A pre-release (`X.Y.Z-rc1`) and a dry run never touch the tap (a dry run would cost a
macOS runner for nothing; the renderer and the job's wiring are covered by
`tests/test_homebrew_cask.py` and `tests/test_workflows.py`). Commits are
`untitled3000 <version>` by the maintainer's noreply identity, no trailer. A re-run for the
same version and checksum changes nothing and commits nothing, and a run for a version older
than the tap's current one (an old run re-run later) only prints a notice: no downgrade.

**Checking the template before a tag**: `gh workflow run release.yml --ref <branch> -f homebrew_check=true`
(together with the usual dry run) adds the job `homebrew-check`: the template with a placeholder
checksum in a throw-away local tap, `brew style` and `brew audit --cask --strict` without
`--online` (the placeholder file does not exist). No tap repository, no secret, no environment.
Without the input the job is skipped and no macOS runner is used.

**One-time setup** (the maintainer; the token is never shown to anybody else):

1. Create the public repository `mstaniszczak/homebrew-untitled3000` **with an initial
   commit** (e.g. a README: `actions/checkout` cannot check out an empty repository).
2. Create a fine-grained personal access token: resource owner = the account, repository
   access = **only** `homebrew-untitled3000`, permission **Contents: Read and write**, an
   expiry of your choice.
3. In the code repository: *Settings → Environments → New environment* `homebrew-tap`
   (restrict deployment to the `v*` tags, like `code-signing`), and add the token as the
   environment secret **`HOMEBREW_TAP_TOKEN`**. It is a separate environment so the signing
   secrets are not visible to this job and the token is not visible to the builds.
4. Leave the tap's default branch without a ruleset that requires pull requests (or status
   checks): the job pushes straight to it, and such a rule makes the push fail.
5. Last, turn the job on: *Settings → Secrets and variables → Actions → Variables → New
   repository variable* **`HOMEBREW_TAP_ENABLED`** = `true`. Until then the `homebrew` job is
   skipped (grey), so a release made before the tap exists stays green; the first release
   after it bumps the tap.

If the secret is missing the job fails at once with an `::error::` that names the
environment and the secret. **Renewal**: the token expires on the date chosen above; before
that, create a new one with the same settings and replace the secret (the old value is not
needed). An expired token shows up as a failed push in the job.

**If the bump fails** (token, network, a Homebrew audit rule that changed): the release
itself is already published and unaffected. Fix the cause and re-run **only the job** (*Re-run
failed jobs* on the run page, or `gh run rerun <run id> --failed`); it is safe to repeat. If
`brew audit` rejects the template after a Homebrew update, change
`packaging/homebrew/untitled3000.rb.in` on `main` and run the job from a new tag, or push the
rendered file to the tap by hand
(`python tools/homebrew_cask.py render --version X.Y.Z --sha256 … --output Casks/untitled3000.rb`).

### Code signing (macOS)

The macOS `.dmg` of a tag build is signed with the maintainer's *Developer ID Application*
certificate (hardened runtime, secure timestamp), **notarised** by Apple and **stapled**, so a
downloaded copy opens without the `xattr` step. A dry run signs only with
`gh workflow run release.yml --ref <branch> -f sign_macos=true` (never with `-f ref=…`: the
environment's branch / tag policy judges the ref the run starts on, as for the Windows
`sign`); `sign` (Windows) and `sign_macos` are independent, so a macOS-only run never starts
SimplySign. Without either, the build is ad-hoc signed exactly as before.

**What runs where** (`build-macos`, environment `code-signing`, so the maintainer approves
the run; no one-time code is needed):

1. *Check the macOS signing secrets*: a missing secret or variable fails the job here, naming
   it, before anything is built (a tag build never ships half signed).
2. *Import the Developer ID certificate*: a temporary keychain with a random password in
   `$RUNNER_TEMP`, the `.p12` imported (`security import -T /usr/bin/codesign`,
   `set-key-partition-list`), put first in the user's keychain search list. The identity must
   be exactly one `Developer ID Application: … (<APPLE_TEAM_ID>)`; it goes to the build as
   `U3K_SIGN_IDENTITY`, together with `U3K_NOTARY_KEY` (the `.p8` written with umask 077),
   `U3K_NOTARY_KEY_ID` and `U3K_NOTARY_ISSUER`. Only these two steps read the secrets; the
   build step sees none directly.
3. `build_macos.sh` with an identity (it stops at once when notarisation input is missing):
   - every Mach-O file of the app (PyInstaller's `Contents/Frameworks`, the bundled tools'
     node, ruff, rg, uv, the Python and its extension modules) is signed on its own,
     inside out, with `--options runtime`, then nested `.framework` / `.bundle` folders, the
     app last. **No `--deep`** for what is signed (Apple advises against it); `--deep` stays
     only in the verification and in the ad-hoc path;
   - the signature **for the runs** (tools check, `--bench-startup`, both `--self-test`s)
     uses `--timestamp=none`: the hardened-runtime problems (a missing entitlement, library
     validation) show up in those runs on the *signed* bundle, and hundreds of timestamp
     requests are made only once, for the **final** signature (`--timestamp`), which is the
     last change to the bundle. The build checks the app's `flags` for `runtime`, the
     `Timestamp` and the `TeamIdentifier`;
   - the dmg is signed (`codesign --timestamp`), submitted with `xcrun notarytool submit
     --wait --timeout 30m` (the verdict is read from the JSON; anything but `Accepted`
     prints `notarytool log` and fails), `stapler staple` + `stapler validate`; then the
     dmg is mounted read-only like for ad-hoc builds and `spctl --assess` is a **failing**
     check: the app (`--type execute`) and the dmg (`--type open --context
     context:primary-signature`).
4. *Remove the temporary keychain and the key files* — `always()`, also after a failure.

**Entitlements** (`packaging/macos/`; the hardened runtime forbids by default what these
allow, and each file keeps only what its program needs; they apply to executables, a dylib
or extension module is signed without):

| file | program | keys and why |
|---|---|---|
| `entitlements.plist` | the app's main executable (PyInstaller bootloader + embedded Python) | `allow-unsigned-executable-memory`: ctypes / libffi closures and callbacks, wxPython |
| `entitlements-python.plist` | `tools/python` (the standalone Python for plugin and project environments) | `allow-unsigned-executable-memory` (ctypes); `disable-library-validation`: wheels installed into user environments carry extension modules signed by others or not at all |
| `entitlements-node.plist` | `tools/node` (runs basedpyright) | `allow-jit` and `allow-unsigned-executable-memory`: V8 compiles to machine code |

The main executable has no `disable-library-validation`: everything it loads is in the
bundle and signed with the same identity. If a signed dry run crashes at startup with a
library-validation or `EXC_BAD_ACCESS` / `CODESIGNING` report, an entitlement is missing:
read the crash report, add exactly that key to the right file (with the reason, here and in
the file) and test the file again with `tests/test_workflows.py`. These files were written
without a Mac to try them on: the first signed dry run is their test.

**One-time setup** (the maintainer, in this order):

1. Apple Developer Program account; in *Certificates, IDs & Profiles* create a **Developer
   ID Application** certificate (a CSR from Keychain Access), download it, and export the
   certificate **with its private key** from Keychain Access as a `.p12` with a password.
2. In App Store Connect → *Users and Access → Integrations → App Store Connect API* create a
   key (access *Developer* is enough for notarisation) and download the `.p8` (only once);
   note its key id and the issuer id shown above the keys.
3. On GitHub, repository *Settings → Environments → `code-signing`* (the one the Windows
   signing uses; the tag pattern `v*` and the required reviewer are already there):

   | what | name | value |
   |---|---|---|
   | secret | `MACOS_CERT_P12` | `base64 -i cert.p12` (one line) |
   | secret | `MACOS_CERT_PASSWORD` | the `.p12`'s password |
   | secret | `APPLE_API_KEY_P8` | `base64 -i AuthKey_XXXX.p8` |
   | secret | `APPLE_API_KEY_ID` | the key id |
   | secret | `APPLE_API_ISSUER_ID` | the issuer id (a UUID) |
   | variable | `APPLE_TEAM_ID` | the 10-character Team ID (repository *Variables* works too) |

   Then delete the `.p12` / `.p8` copies that are not in a password manager.
4. Test: a branch added to the environment's policy, `gh workflow run release.yml --ref
   <branch> -f sign_macos=true`, approve, and look at the `build-macos` log; remove the
   branch from the policy afterwards.

**Renewing the certificate** (a Developer ID Application certificate lasts five years):
create the new certificate, export a new `.p12`, replace `MACOS_CERT_P12` and
`MACOS_CERT_PASSWORD`. Packages signed before stay valid (timestamped, notarised). The API
key does not expire by itself; replace `APPLE_API_KEY_P8`, `APPLE_API_KEY_ID` and
`APPLE_API_ISSUER_ID` if it is revoked. The Team ID never changes. Never put any of these
values, the Team ID or the account holder's name in the repository.

**A notarisation failure** shows in the log of *Build* as `notarisation of the dmg failed
(status: Invalid; submission <id>)`, preceded by the JSON that `notarytool submit` printed
and `notarytool log` of that submission: a list of `issues` with the path of each file
(typically *"The binary is not signed with a valid Developer ID certificate"*, *"The
signature does not include a secure timestamp"*, *"The executable does not have the hardened
runtime enabled"* or *"The signature of the binary is invalid"*). `Rejected` / a timeout of
30 minutes with `In Progress` fails the job too; re-run it (*Re-run failed jobs*). A job
that fails before the build names a missing secret.

### Code signing (Windows)

The Windows packages are signed with a Certum *Open Source Code Signing in the cloud*
certificate (SimplySign). The key never leaves Certum's cloud; SimplySign Desktop exposes it
to Windows (a virtual smart card in `Cert:\CurrentUser\My`) once a session is open, and a
session opens only with the account name and a **one-time code** of the SimplySign phone
app (TOTP, about 30 s, single use; repeated wrong codes lock the account). Certum offers no
command-line or API login. The release therefore **pauses for the maintainer**: the TOTP
seed stays on his phone and is never stored anywhere — he types the current code for each
signed run.

**What is signed**: `untitled3000.exe` (before the zip and the installer are made, so both
carry the signed exe), the setup and the uninstaller it embeds (Inno Setup `SignTool`,
`SignedUninstaller`), each SHA-256 with an RFC 3161 timestamp (`time.certum.pl`, then
Sectigo, then DigiCert), so signatures stay valid after the certificate expires. The
bundled third-party tools keep their own signatures; Python's `.pyd` / `.dll` files are not
signed (hundreds of cloud signing calls for no gain: SmartScreen and Defender judge the exe
and the setup).

**How a signed run goes** (`package-windows`):

1. The job targets the environment `code-signing`, so it waits for the maintainer's
   approval (required reviewer).
2. *Install SimplySign Desktop* — the pinned MSI from Certum, SHA-256 and Authenticode
   publisher checked (`packaging/windows/simplysign.ps1 -Action Install`).
3. *Log in to SimplySign* (`-Action Open`) starts the app and waits (up to 20 min) for the
   code in the environment variable `SIGN_CODE`, which the maintainer's
   `tools/sign_code.py` writes with his own `gh` login as `<run id>.<n>:<code>`; the runner
   reads it with `SIGN_MAILBOX_TOKEN`. A value of another run, an old `n`, or one written
   more than 15 s ago by GitHub's clock (it may have expired) is never used for a login. It
   pastes the account name and the code into the login dialog and waits for the
   certificate; at most two logins per run. The code and the account are masked in the
   log.
4. `build_windows.ps1 -FromApp build/app -SignThumbprint <CERTUM_CERT_SHA1>` signs
   (`packaging/windows/sign_files.ps1`: `signtool sign /sha1 … /fd sha256 /tr … /td sha256`,
   retries, `signtool verify /pa`, the signer's thumbprint checked) and packages.
5. *Close the SimplySign session* (always), then `check_signatures.ps1` (the setup and the
   exe inside the zip carry a valid, timestamped signature of exactly this certificate),
   then the self-test and the smoke test.

**Why a separate job**: while a session is open, any process of the runner's user can sign
with it. `build-windows` runs the build's dependencies (pip packages, PyInstaller hooks,
bundled downloads); `package-windows` runs only this repository's scripts, Inno Setup
(checked package) and no Python at all (the version comes from the `check` job), and
closes the session before it starts the built app.

A signed dry run builds the ref it was **started on** (`gh workflow run release.yml --ref
<branch> -f sign=true`): with `-f ref=…` signing is refused, because the environment's
branch / tag policy judges the ref the run starts on, not the `ref` input.

**The maintainer's side** — right after pushing the tag (or starting a dry run with
`-f sign=true`):

```
uv run python tools/sign_code.py          # or --run <id>
```

It finds the run and shows its event, ref, commit and who started it (with a warning when
that is not the `gh` user: approve only your own run), offers to approve the
`code-signing` deployment, waits for *Log in to
SimplySign*, then asks for the code: type it when the phone shows **at least 20 s left**.
It reports the login and deletes `SIGN_CODE` at the end. No code arrives → the step fails
after 20 min, nothing is published, and *Re-run failed jobs* starts the Windows packaging
again (the app artifact is kept for a day).

**One-time setup on GitHub** (repository *Settings → Environments*):

| what | where | value |
|---|---|---|
| environment `code-signing` | Environments | required reviewer: the maintainer, with *Prevent self-review* **off** (he approves his own tag run); *Deployment branches and tags*: selected — tag pattern `v*` (add a branch only for a signed dry run of it, and remove it afterwards) |
| tag ruleset `v*` | Settings → Rules → Rulesets | only the maintainer may create, update or delete `v*` tags (a pushed tag runs the workflow file of that tag) |
| secret `CERTUM_USERNAME` | environment `code-signing` | the SimplySign account (e-mail) |
| secret `SIGN_MAILBOX_TOKEN` | environment `code-signing` | a fine-grained personal access token: only this repository, permission *Environments: read*, nothing else; expires — renew it before it does. The login step checks it first and fails at once if it cannot read the environment's variables |
| variable `CERTUM_CERT_SHA1` | environment `code-signing` | the certificate's SHA-1 thumbprint (`certutil -user -store My` on a machine with SimplySign Desktop logged in; spaces are fine); not secret |

`SIGN_CODE` itself is created and deleted by `tools/sign_code.py`. The maintainer's `gh`
needs to manage environment variables (an admin of the repository has that).

**Things that need care**:

- *SimplySign Desktop updates*: the MSI URL and SHA-256 are pinned in `simplysign.ps1`; a new
  version needs both and a signed dry run. The login dialog is driven by keystrokes (window
  choice, pasting into the Qt fields, closing the "new version" prompt with *No*): a
  redesign of the dialog breaks it — the step then fails without having sent a code more
  than twice.
- *Certificate renewal* (yearly): new thumbprint → `CERTUM_CERT_SHA1`. Packages signed
  before stay valid (timestamped).
- *The token* `SIGN_MAILBOX_TOKEN` can only read environment variables of this repository:
  leaked, it shows at most a used-up code.
- *Signing by hand* (GitHub Actions unavailable, or the dialog automation broken): on a
  Windows machine with SimplySign Desktop logged in and the Windows SDK's `signtool`:
  `packaging\build_windows.ps1 -SignThumbprint <thumbprint>` builds and signs everything,
  then the *Manual fallback* below publishes. Such packages have no build provenance.

**Build provenance**: the `release` job attests every file of `SHA256SUMS.txt` with
`actions/attest-build-provenance` (job permissions `id-token: write` for the Sigstore
signing certificate of the run, `attestations: write` to store it; free for public
repositories). Each attestation is a signed SLSA provenance statement: this file (its
SHA-256) was built by the `release.yml` workflow of this repository, at this tag and
commit, in this run. It is listed under the repository's *Attestations* (Actions tab) and
checked with the GitHub CLI, without any key to manage:

```
gh attestation verify untitled3000-X.Y.Z-win-x64-setup.exe --repo mstaniszczak/untitled3000
# stricter: only this workflow, on a tag
gh attestation verify untitled3000-X.Y.Z-win-x64-setup.exe --repo mstaniszczak/untitled3000 \
    --signer-workflow mstaniszczak/untitled3000/.github/workflows/release.yml --source-ref refs/tags/vX.Y.Z
```

A rebuilt or edited file has another digest and no attestation, so `verify` fails for it. A
package built by hand (the fallback below) has none either. Provenance says *where* a file
was built, not that the source is harmless; it complements the checksums, it does not
replace a code signature.

**Published assets are never replaced** by the workflow (see the `release` job above). A
release made immutable (repository setting *Releases → Immutable releases*: assets and the
tag of a published release can no longer change) would enforce this on GitHub's side too;
it is a setting, not part of the workflow.

**Manual fallback** (Actions unavailable, or a package needs a local build): build the
packages with the scripts above, then

```
uv run python tools/release_check.py vX.Y.Z --notes-file build/release-notes.md
gh release create vX.Y.Z --verify-tag --title "Untitled 3000 X.Y.Z" --notes-file build/release-notes.md \
    dist/untitled3000-X.Y.Z-win-x64-setup.exe dist/untitled3000-X.Y.Z-win-x64-portable.zip \
    dist/untitled3000-X.Y.Z-linux-x86_64.AppImage dist/untitled3000-X.Y.Z-linux-x86_64.AppImage.zsync \
    dist/untitled3000-X.Y.Z-macos-arm64.dmg
```

(`--prerelease` for a pre-release; `gh release upload vX.Y.Z <file>` adds a missing asset
to an existing release, e.g. after a failed build job. Replacing a published asset
(`--clobber`) changes what people may already have downloaded and checked: do it only for a
broken file, and say so in the release notes.)

`CHANGELOG.md` is also shipped inside every build (the spec's `datas`, next to `docs/`) for
**Help: What's New** — the spec prints a warning when it is missing.

## Troubleshooting

- *PyInstaller: module not found at run time* — add it to `hiddenimports` in the spec (only
  modules imported dynamically need that); run the built exe from a console with `--debug`.
- *Windows: setup says Untitled 3000 is running* — close every editor window (the mutex
  belongs to the process).
- *Linux: `dlopen(): error loading libfuse.so.2`* — install `libfuse2` or run with
  `--appimage-extract-and-run`.
- *Linux: preview says WebKitGTK is missing* — install `libwebkit2gtk-4.1-0`.
- *Linux: `GLIBC_2.xx not found`* — the AppImage was built on a newer system than the one
  running it; build on Ubuntu 22.04.
- *macOS: "is damaged and can't be opened"* — quarantine on an ad-hoc signed app (a package
  up to 0.9.0 or a dry run without `sign_macos`):
  `xattr -dr com.apple.quarantine "/Applications/Untitled 3000.app"`. If it persists
  without the flag, check the signature: `codesign --verify --deep --strict --verbose=2
  "/Applications/Untitled 3000.app"` — *"a sealed resource is missing or invalid"* /
  *"file added"* means the bundle changed after signing (the build's manifest checks should
  have caught that; see [macOS](#macos-app-in-a-dmg-built-on-a-mac)).
