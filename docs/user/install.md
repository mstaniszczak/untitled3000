# Installing and updating

Untitled 3000 ships as an installer per operating system. Every package is built from the
same version (shown in **Help: About Untitled 3000**). Your settings, key bindings, sessions
(incl. unsaved hot-exit buffers) and plugins live in your user folder, **never** in the
program's folder — installing, updating and uninstalling leave them alone:

| OS | your configuration and data |
|---|---|
| Windows | `%APPDATA%\Untitled3000\` (logs: `%LOCALAPPDATA%\Untitled3000\Logs`) |
| Linux | `~/.config/Untitled3000/`, `~/.local/share/Untitled3000/` (logs: `~/.local/state/Untitled3000/log`) |
| macOS | `~/Library/Application Support/Untitled3000/` (logs: `~/Library/Logs/Untitled3000`) |

**Help: Open Data Folder** opens the data folder.

## Downloads

Every release is published on the project's GitHub page,
<https://github.com/mstaniszczak/untitled3000/releases>: the newest one is marked *Latest*,
release candidates (`-rc.1` …) are marked *Pre-release*. Each release lists what changed
and has these files (`<version>` e.g. `0.2.0`):

| file | for |
|---|---|
| `untitled3000-<version>-win-x64-setup.exe` | Windows: the installer |
| `untitled3000-<version>-win-x64-portable.zip` | Windows: the portable folder |
| `untitled3000-<version>-linux-x86_64.AppImage` (+ `.zsync`) | Linux (the `.zsync` is for AppImageUpdate) |
| `untitled3000-<version>-macos-arm64.dmg` | macOS on Apple silicon |
| `SHA256SUMS.txt` | the SHA-256 checksums of the files above |

The packages are built from the tagged source by GitHub Actions. The Windows ones are
**code-signed** (publisher *Open Source Developer Marcin Staniszczak*); the macOS app is
signed with an Apple Developer ID and notarised (from 0.9.1; see below). To check a
download, compare its checksum with `SHA256SUMS.txt` (Windows: `Get-FileHash <file>`,
Linux: `sha256sum <file>`, macOS: `shasum -a 256 <file>`). Every file also carries a signed **build provenance**
attestation (from the next release on): with the [GitHub CLI](https://cli.github.com/),
`gh attestation verify <file> --repo mstaniszczak/untitled3000` confirms that the file was
built by this repository's release workflow.

The editor tells you in the status bar when a newer version is published, and what changed
after you updated — see [Update notices and what's new](updates.md) (and how to turn the
check off).

## What comes with it

The installed editor is complete: you do not need to install anything else for Python.
Every package includes

| program | used for |
|---|---|
| **ruff** + **basedpyright** (with the **Node.js** runtime it runs on) | Python [code intelligence](language-servers.md): diagnostics, completion, hover, go to definition, rename, formatting |
| **Python 3.12** (standard library and pip; no tkinter / IDLE) | running and [debugging](debugging.md) Python files when the project has no virtual environment and there is no `python` on `PATH`; basedpyright's interpreter in that case |
| **ripgrep** (`rg`) | fast Find in Files and the project index |
| **uv** | creating the [environments of plugins](plugins.md#plugins-that-need-python-packages) that need Python packages |
| **MinGit** (Windows only) | the [git](git.md) features when no git is installed (macOS: the system's git / Xcode Command Line Tools; Linux: the distribution's) |

They are a **fallback**: your own setting (e.g. `git.path`, `search.rg_path`,
`lsp.servers.<name>.command`, `"python"` in `launch.json`), the project's `.venv` and
programs on `PATH` always come first (except uv: the editor builds plugin environments with
its bundled uv first, then `plugins.uv_path`, then `PATH`). *Help: About Untitled 3000* lists the bundled
versions; the *Language Servers* details tab says `source: bundled with the editor` when a
bundled server runs. To create a virtual environment with the bundled Python, run it from
the program folder (`…\_internal\tools\python\python.exe -m venv .venv` on Windows); pip
works inside that venv (the bundled Python itself refuses `pip install`, so updates of the
editor never lose your packages).

![Help: About Untitled 3000 — the logo, the version, the versions of Python, wxPython and Scintilla (an installed build also lists its bundled tools) and Copy Version Info](images/about.png)

Still needed from your system: **git** on macOS and Linux, the **gh** / **glab** CLIs for
[code review](code-review.md), **clangd** / a C/C++ toolchain and debugger for
[C and C++](cpp.md) (with the `cpp` language pack), and on Linux GTK 3 / WebKitGTK 4.1.

**Licences**: the bundled programs keep their own licences — ruff (MIT), basedpyright (MIT;
its typeshed stubs Apache-2.0 / MIT), Node.js (MIT plus the licences of the code it
includes), Python (PSF License 2.0 plus third-party libraries such as OpenSSL), ripgrep
(MIT or Unlicense), uv (MIT or Apache-2.0), MinGit (GPL-2.0 and others). The texts are in the program folder under
`tools/LICENSES/` (Windows / Linux: `_internal/tools/LICENSES`, macOS:
`Untitled 3000.app/Contents/Resources/tools/LICENSES`). MinGit is distributed unmodified;
`tools/git/SOURCE.txt` names the exact Git for Windows release whose complete source code is
published at `https://github.com/git-for-windows/git/releases/tag/<tag>`.

## Windows

`untitled3000-<version>-win-x64-setup.exe` — Windows 10 or 11, 64-bit.

1. Run the setup. It installs **for your user only** (no administrator rights, no UAC
   prompt) into `%LOCALAPPDATA%\Programs\Untitled 3000`.
2. Options: a desktop icon, and *"Open with Untitled 3000"* in Explorer's right-click menu
   for any file (both off by default); *Add the "u3k" command to PATH* (on by default) to
   open files and folders from a terminal with `u3k .`
   ([From a terminal](getting-started.md#from-a-terminal-u3k)); and *Offer Untitled 3000 for
   text and code files* (on by default, see below).
3. Start it from the Start menu (*Untitled 3000*).

Windows SmartScreen may still ask before the first start, until the new signing certificate
has built a reputation: **More info → Run anyway**.

**Open with and default apps**: with the task *Offer Untitled 3000 for text and code files*
(on by default, also when you update from an older version) Windows lists the editor under
*Open with* for about 55 text and code types (`.py`, `.md`, `.json`, `.txt`, `.toml`,
`.cpp` ...) and in *Settings → Apps → Default apps*. Nothing is taken over: the editor does
not become the default program of any type until you choose it. To do that run
**Application: Set as Default Editor…** from the command palette — it opens *Default apps*
(on Windows 11 22H2 or later directly on the page of Untitled 3000; on older systems on the
general page) — and set the editor for the types you want, or use *Open with → Choose
another app → Always* in Explorer. Mind that a `.py` or `.js` file then opens in the editor
on a double click instead of running. `.bat`, `.cmd`, `.ps1`, `.psm1`, `.psd1` and `.pyw`
are not offered at all (Windows runs them on a double click). Untick the task in the setup
(or on an update) to remove the offer again; the uninstaller removes it too, and Windows then
asks which program to use for the types you had set to the editor. The portable
zip and runs from source register nothing — the command then only says so.

**Updating**: run the setup of the newer version. It finds the existing installation and
replaces it in the same folder — there is always exactly one *Untitled 3000* in
*Settings → Apps → Installed apps*. Close the editor first (the setup asks you to while it
is running). Installing an **older** version over a newer one is refused; uninstall first
if you really want to go back (your settings stay). Running the same version again repairs
the installation.

**Uninstalling**: *Settings → Apps → Installed apps → Untitled 3000 → Uninstall*. Your
configuration in `%APPDATA%\Untitled3000` is kept; delete that folder yourself to remove it.

**Portable**: `untitled3000-<version>-win-x64-portable.zip` holds the same program as a
folder — unzip it anywhere and run `untitled3000.exe`. It uses the same configuration folder
as the installed editor. Updating = replacing the folder. For the `u3k` terminal command run
**Application: Install 'u3k' Command in PATH** from the command palette (again after moving
the folder).

The Markdown preview and the documentation viewer use the Microsoft Edge WebView2 runtime,
which Windows 11 (and updated Windows 10) already has.

## Linux

`Untitled3000-x86_64.AppImage` — 64-bit Linux with glibc 2.35 or newer (Ubuntu 22.04,
Debian 12, Fedora 36 and later), GTK 3 and WebKitGTK 4.1 from your distribution (present on
GNOME / KDE desktops; Ubuntu: `sudo apt install libwebkit2gtk-4.1-0` if the preview says it
is missing). The AppImage is one file that runs without installing; save the release's
`untitled3000-<version>-linux-x86_64.AppImage` as `Untitled3000-x86_64.AppImage` (one name
for every version, so updates replace it):

```
chmod +x Untitled3000-x86_64.AppImage
./Untitled3000-x86_64.AppImage [files or a folder]
```

Older distributions without FUSE 2 need `libfuse2` (Ubuntu 22.04:
`sudo apt install libfuse2`), or run it with `--appimage-extract-and-run`.

**Updating**: replace the file with the newer `Untitled3000-x86_64.AppImage` (same name —
no copies pile up). The AppImage also carries update information, so
[AppImageUpdate](https://github.com/AppImageCommunity/AppImageUpdate) can update it in
place from the project's GitHub releases (it downloads only the changed parts).

**Menu entry**: AppImages do not add themselves to the application menu; tools such as
AppImageLauncher (or Gear Lever) do that, or copy the `.desktop` file from
`./Untitled3000-x86_64.AppImage --appimage-extract` → `squashfs-root/untitled3000.desktop`.

**Uninstalling**: delete the file.

WSL (Windows 11, WSLg): the AppImage runs inside a WSL distribution like on a Linux desktop.

## macOS

`untitled3000-<version>-macos-arm64.dmg` — macOS 11 or newer on **Apple silicon (arm64)
only**; Intel Macs are not supported.

### Installing with Homebrew

**Coming soon**: the tap is not published yet; until it is, use the `.dmg` below. Once it is:

```
brew install --cask mstaniszczak/untitled3000/untitled3000
```

The command adds the third-party tap `mstaniszczak/untitled3000` and installs the same
signed and notarised package as the `.dmg` (Apple silicon). Write the name in
full: Homebrew 6 loads code from a third-party tap only after you trust it, and installing by
the full name trusts exactly this cask. A short `brew install --cask untitled3000` after
`brew tap` is refused with *"Refusing to load cask ... from untrusted tap"*; run
`brew trust --cask mstaniszczak/untitled3000/untitled3000` once (or
`brew trust mstaniszczak/untitled3000` for the whole tap) and it works. Update with
`brew upgrade --cask untitled3000` (the editor's [update notice](updates.md) only tells you
that a newer version exists), remove with `brew uninstall --cask untitled3000` (`--zap` also deletes its settings,
cache and logs). The tap follows each final release a few minutes after it is published.

### Installing on macOS

1. Open the `.dmg` and drag **Untitled 3000** onto **Applications**.
2. Start *Untitled 3000*. macOS may say it was downloaded from the internet: choose **Open**.

The app is **signed with a Developer ID and notarised by Apple** (from 0.9.1), so Gatekeeper
accepts a downloaded copy without any Terminal command. Compare the `.dmg` with
`SHA256SUMS.txt` first if you want to be sure it is the published one (see
[Downloads](#downloads)).

**Older packages** (0.9.0 and before) were only ad-hoc signed, not notarised: macOS refused
to open a downloaded copy (*"Untitled 3000 is damaged and can't be opened"*). For such a
package remove the download's quarantine flag once, in Terminal:

```
xattr -dr com.apple.quarantine "/Applications/Untitled 3000.app"
```

and if macOS still blocks it: *System Settings → Privacy & Security* → **Open Anyway**.

**Updating**: drag the newer **Untitled 3000** onto Applications and choose **Replace** —
the app's name and bundle identifier never change, so there is one copy.

**Uninstalling**: move *Untitled 3000* from Applications to the Bin.

### Keys on macOS

Key bindings are written with `ctrl` (see [Key bindings](keybindings.md)); on macOS `ctrl`
means the **Command (⌘)** key — **Cmd+S** saves, **Cmd+Shift+P** opens the command palette,
and menus show ⌘. `alt` is the **Option (⌥)** key. Shortcut labels (palette, menus, context
menus, the status bar) are shown the Mac way: `ctrl+shift+p` as **⇧⌘P**, the chord
`ctrl+k, ctrl+o` as **⌘K ⌘O**, Enter as ↩, Escape as ⎋. The physical **Control (⌃)** key is
`super` in bindings: `super+r` is **⌃R** (no default binding uses it, so Control+letter keeps
the text field's own behaviour, e.g. ⌃A / ⌃E move to the line start / end).
