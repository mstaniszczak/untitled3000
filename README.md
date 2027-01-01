<p align="center">
  <img src="src/untitled3000/data/images/logo.png" alt="Untitled 3000" width="480">
</p>

# Untitled 3000

**A ridiculously capable IDE with a ridiculously stupid name.**

*Lightweight by design. Powerful by accident.*

![License](https://img.shields.io/badge/license-MIT-green)
![Python](https://img.shields.io/badge/Python-3.15-blue)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey)
![Electron](https://img.shields.io/badge/Electron-absolutely%20not-orange)
![Status](https://img.shields.io/badge/status-ambitiously%20unfinished-yellow)

---

## What on Earth is Untitled 3000?

Untitled 3000 is a fast, lightweight, keyboard-driven, open-source IDE for Windows, Linux and macOS.

It's written in Python.

Yes, Python.

Yes, it's fast.

No, those statements are not mutually exclusive.

Built with wxPython and Scintilla, Untitled 3000 combines the responsiveness and keyboard-centric philosophy of Sublime Text with the practical features of a modern IDE.

The idea is simple: your editor should help you write software, not become the most resource-intensive software you're running.

No Electron. No mandatory subscription. No unnecessary complexity. Just an editor that opens when you want it to open and gets out of your way when you want to work.

As for the name, naming things is hard. Adding 3000 makes them sound like advanced technology.

Problem solved.

![The Untitled 3000 window: the file tree and the Outline pane on the left, a Python file with git change bars, the minimap on the right](docs/user/images/editor-overview.png)

## The philosophy

- **Speed is a feature.** Your train of thought shouldn't have a loading screen.
- **The keyboard is your friend.** Every action is a named command, available through the command palette and assignable to a shortcut.
- **Configuration belongs in files.** Settings and key bindings are JSONC. Save them and the changes take effect immediately. No ceremonial restart required.
- **Lightweight doesn't mean primitive.** You can have a debugger, Git integration and intelligent code completion without turning your editor into an operating system.
- **Your tools should belong to you.** Free, open source and MIT-licensed.

## Features

Or, alternatively, things that somehow made their way into what was supposed to be a small editor.

### Editing — the actual reason you're here

- Multiple selections and cursors.
- Add, skip or select matching occurrences, with undo for selection steps.
- Column selection and line manipulation tools.
- Regular expression search and replace.
- Find in Files.
- Minimap.
- Sticky scroll: the class and function you are in stay pinned at the top.
- Local history: versions of your files on every save, to compare and restore.
- Hot exit — unsaved documents survive application restarts.

Because sometimes `Untitled 17` contains something important.

### Navigation — getting lost is optional

- Goto Anything: files, `:line` and `@symbol`.
- Command palette.
- Fast project switching.
- Multiple projects open simultaneously.
- Support for projects living inside WSL.

Spend less time looking for your code and more time wondering why you wrote it that way.

### Code intelligence — outsourced thinking

Language Server Protocol support provides:

- Intelligent completion.
- Diagnostics.
- Hover information.
- Definition and reference navigation.
- Symbol renaming.
- Formatting.
- Code actions.

Ready to use with:

| Language | Tools |
|---|---|
| Python | basedpyright + Ruff |
| C / C++ | clangd (the `cpp` language pack) |

Let the language server discover your mistakes before your colleagues do.

### Git — because mistakes deserve version control

- Change indicators directly in the editor.
- Inline blame.
- Stage, unstage or discard individual files, hunks or lines.
- Commit and amend.
- Branch management.
- Fetch, pull and push.
- Merge conflict handling.

Everything you need to discover that the person responsible for that terrible piece of code was, in fact, you.

### Code review — professionally questioning other people's decisions

Review GitHub pull requests and GitLab merge requests directly from the editor, using `gh` and `glab`.

- Browse diffs.
- Write inline review comments.
- Reply to discussions.
- Suggest changes.
- Submit reviews.
- See every pull / merge request **waiting for your review** — across all your repositories,
  GitHub and GitLab alike — in a counter in the status bar.

No need to leave your editor to write a carefully worded version of "Why?" And "I didn't see
your review request" is no longer a valid excuse.

### Terminal — a shell without the alt-tab cardio

- An integrated terminal with profiles: PowerShell, your login shell, WSL, a shell inside a
  Docker container, or your own.
- Several terminals per project; a project inside WSL opens its own distribution, in the
  project's Linux folder.
- Terminals keep running while you switch projects. Your long build doesn't care which file
  you're looking at.

### Claude Code — a pair programmer that lives in the terminal

Start [Claude Code](https://docs.anthropic.com/en/docs/claude-code) in the built-in terminal
and it connects to the editor:

- It sees your selection and your open files, and reads the Problems pane.
- Proposed edits arrive as a diff you **accept or reject** — nothing changes behind your back.
- Right-click → **Claude**: explain this, where is it used, write tests, refactor, document —
  or your own prompts, aimed at the function under the caret.
- Works for projects inside WSL too, with the distribution's own `claude`.
- Your own Claude Code login. The editor never sees a token.

You still have to read the diff. We checked.

### Docker — your app lives in a container, your editor doesn't mind

For projects run with `docker compose`, on Windows, inside WSL, on Linux and on macOS:

- A Docker pane with the project's services: status, start / stop / restart / rebuild, live
  logs.
- A shell in any container, opened in the folder you're editing; tests run in the container.
- **Debug Python inside the container** — breakpoints in your own files, Django included.
- Code intelligence for packages that only exist inside the image.

It works on my machine. And now also in my container.

### Debugger — advanced print statement avoidance

Debug Python with debugpy (also inside Docker containers) and C / C++ with lldb-dap (the
`cpp` language pack).

- Breakpoints.
- Conditional breakpoints.
- Logpoints.
- Step into, over and out.
- Variable inspection.
- Watches.
- Debug console.

For those rare occasions when adding another `print()` isn't the answer.

### MicroPython — because software occasionally needs hardware

Connect a board over USB and:

- Access its REPL.
- Execute the current file on the device.
- Synchronise project files.
- Edit files stored on the board.
- Follow tracebacks back to the corresponding source files.

Perfect for making small pieces of hardware behave in surprisingly complicated ways.

### Markdown — documentation happens

- Live Markdown preview.
- Side-by-side or dedicated preview tab.
- Mermaid diagrams.

You can even preview the documentation you promised to write three sprints ago.

### Plugins — make it do your thing

Extend Untitled 3000 through a small, documented plugin API.

Install plugins directly from Git repositories.

Our own plugins live in
[untitled3000-plugins](https://github.com/mstaniszczak/untitled3000-plugins):

| Plugin | What it does | Author |
|---|---|---|
| `asm_view` | the assembly a C, C++, Rust or Go file compiles to, next to the source | [pstankiewicz](https://github.com/pstankiewicz) |
| `black_format` | formats Python files with your project's black, by command or on save | [mstaniszczak](https://github.com/mstaniszczak) |
| `c64_asm` | Commodore 64 development: 6502 assembly and C, builds, run and debug in VICE, a sprite editor | [pstankiewicz](https://github.com/pstankiewicz) |
| `code_peek` | a quick look at the definition of a type in Python, Go, Rust, C and C++ | [pstankiewicz](https://github.com/pstankiewicz) |
| `django_map` | Django project map: F12 / hover for URL names, templates and views, a URLs pane, model and migration diagrams | [mstaniszczak](https://github.com/mstaniszczak) |
| `isort_format` | sorts Python imports with your project's isort, by command or on save | [mstaniszczak](https://github.com/mstaniszczak) |
| `ocp_cad_preview` | live 3D preview of CadQuery / build123d scripts with objects, inspector, measurements and export | [mstaniszczak](https://github.com/mstaniszczak) |
| `settings_editor` | graphical settings: a tree of every setting with its description, user and project values side by side | [mstaniszczak](https://github.com/mstaniszczak) |
| `sql_client` | SQL client for PostgreSQL, MySQL / MariaDB and SQLite: results below the editor, connections, safe runs | [mstaniszczak](https://github.com/mstaniszczak) |
| `vim` | Vim emulation: modes, motions, operators, registers, macros, `:` commands, mappings, a vimrc, splits | [pstankiewicz](https://github.com/pstankiewicz) |

The list is kept up to date in the [plugins guide](docs/user/plugins.md#our-plugins).

If a feature is missing, you can build it yourself, contribute it upstream or open an issue and politely question the developer's priorities.

All three are valid approaches.

### Bring your own habits

Moving from another editor shouldn't require relearning how to use your fingers.

Import existing:

- Preferences.
- Keyboard shortcuts.
- Colour schemes.

Preview the changes before applying them.

See [Importing settings](docs/user/importing-settings.md) for details.

### Batteries included

The packaged editor comes with Python, Ruff, basedpyright and ripgrep. Windows builds also include Git.

For Python development, you can install the editor and start working without spending the afternoon assembling your development environment.

An unusual concept, apparently.

## What Untitled 3000 is not

- An Electron application disguised as a text editor.
- A subscription service disguised as a development tool.
- An attempt to reinvent every existing developer tool.
- A finished product pretending to have no bugs.
- Actually the three-thousandth version of anything.

It's simply an attempt to build an editor that is enjoyable to use, powerful enough for real development and small enough to remain an editor.

## Project status

**Early development. Fully functional. Ambitiously unfinished.**

Untitled 3000 is currently in its pre-1.0 era.

There will be bugs. There will be rough edges. Commands, settings and plugin APIs may change between minor releases.

Some features may be added simply because the developer thought:

*Well, how hard could that possibly be?*

This is usually followed by several hours of debugging.

See the [changelog](CHANGELOG.md) for an account of what has changed, improved or been successfully persuaded to work.

## Installing

Getting started is considerably easier than coming up with a better name for this project.

Download a package from [GitHub Releases](https://github.com/mstaniszczak/untitled3000/releases).

### Windows 10 / 11

Choose either:

- `…-win-x64-setup.exe` — per-user installation, no administrator privileges required.
- `…-win-x64-portable.zip` — extract and run.

The editor and its installer are code-signed (publisher *Open Source Developer Marcin Staniszczak*). The certificate is new, so Windows SmartScreen may still display a warning: after verifying that you downloaded the official release, select **More info → Run anyway** if you wish to proceed.

### Linux

Requirements:

- x86-64.
- glibc 2.35 or newer.
- GTK 3 and WebKitGTK 4.1.

Download `untitled3000-<version>-linux-x86_64.AppImage`, make it executable and run it.

### macOS

Requirements:

- macOS 11 or newer.
- Apple silicon (arm64) only; Intel Macs are not supported.

With Homebrew (coming soon, once the tap is published): `brew install --cask mstaniszczak/untitled3000/untitled3000` (the full name, see [Installing and updating](docs/user/install.md#installing-with-homebrew)); update with `brew upgrade --cask untitled3000`.

Or download the `…-macos-arm64.dmg` package, then:

Open the dmg and drag **Untitled 3000** to **Applications**. The application is signed with a Developer ID and notarised by Apple, so it opens like any other app.

Packages up to 0.9.0 were only ad-hoc signed and not notarised: macOS refused to open a downloaded copy of them ("is damaged and can't be opened"). For such a package, remove the quarantine flag first (Terminal, one line), and if macOS still blocks it use **System Settings → Privacy & Security → Open Anyway**:

```bash
xattr -dr com.apple.quarantine "/Applications/Untitled 3000.app"
```

For additional information, updates and removal instructions, see [Installing and updating](docs/user/install.md).

## Running from source

For those who prefer to inspect the machinery before starting the engine.

You'll need [uv](https://docs.astral.sh/uv/), which can also obtain Python 3.15 for you.

```bash
git clone https://github.com/mstaniszczak/untitled3000.git
cd untitled3000

uv sync
uv run untitled3000
```

Open a specific file or project:

```bash
uv run untitled3000 path/to/folder-or-file
```

Run the tests:

```bash
uv run pytest           # the logic tests (no windows)
uv run pytest -m gui    # the GUI tests (they open windows)
```

Because optimism is not a testing strategy.

On Linux, the first installation builds wxPython from source and requires GTK and WebKitGTK development dependencies.

See the [developer guide](docs/dev/README.md) for more information.

## Under the hood

Yes, this is a desktop IDE written in Python.

The trick is not making Python magically faster. The trick is not making Python do unnecessary work in the first place.

Untitled 3000 uses native widgets, Scintilla, asynchronous background operations, lazy initialisation and carefully separated application layers.

Responsiveness is an architectural decision, not something to optimise shortly before release.

If you're interested in how it all fits together, take a look at [ARCHITECTURE.md](ARCHITECTURE.md).

There is also a [benchmark suite](bench/) for those who prefer measurements over marketing claims.

## Documentation

Yes, there is documentation.

Actual documentation. With words, explanations and everything.

- [A tour of Untitled 3000](docs/user/tutorial.md) — the tutorial: an hour, a small Django
  project, the best bits. Start here.
- [Documentation index](docs/README.md)
- [Developer guide](docs/dev/README.md)
- [Architecture](ARCHITECTURE.md)
- [Installation and updates](docs/user/install.md)
- [Terminal](docs/user/terminal.md), [Claude Code](docs/user/claude-code.md) and
  [Docker](docs/user/docker.md)
- [Importing settings](docs/user/importing-settings.md)
- [Changelog](CHANGELOG.md)

The documentation also includes references for commands, settings and key bindings.

You can access it directly from the editor's **Help** menu — **Help ▸ Tutorial** for the
tour, and **Help ▸ Create Tutorial Project…** for the project it uses.

## Found a bug?

Congratulations! You've discovered an undocumented feature.

Please report it on [GitHub Issues](https://github.com/mstaniszczak/untitled3000/issues).

Include:

- What you did.
- What you expected to happen.
- What actually happened.
- Steps to reproduce the issue.
- Version information.

You can copy the version information from:

**Help → About Untitled 3000 → Copy Version Info**

Relevant logs are also appreciated. See the [installation guide](docs/user/install.md) for their location.

Screenshots are welcome. Emotional damage reports are optional.

## Contributing

Contributions are welcome.

Whether you're interested in fixing bugs, improving performance, writing plugins, expanding documentation or adding useful features, there's plenty of room to help.

You don't need to implement an entire subsystem to make a meaningful contribution.

Sometimes fixing a typo is exactly the right amount of excitement for a Tuesday.

If you're planning a larger change, open an issue first so we can discuss the design.

## Support the project

If you enjoy using Untitled 3000:

- Give the repository a star.
- Tell another developer about it.
- Report bugs.
- Share your experience.
- Build a plugin.
- Contribute code.

Or simply use it to build something interesting.

Knowing that someone else finds this project useful is already a pretty good reason to keep developing it.

## Licence

Untitled 3000 is released under the [MIT Licence](LICENSE).

Use it. Modify it. Share it. Fork it. Learn from it. Build something even more ridiculous with it.

Third-party dependencies and their respective licences are documented in [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).

---

<p align="center">
  <strong>UNTITLED 3000</strong><br>
  Your code. Your tools. Your RAM.<br><br>
  <i>Built with Python, coffee and a questionable understanding of project scope.</i>
</p>
