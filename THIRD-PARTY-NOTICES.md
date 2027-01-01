# Third-party notices

Untitled 3000 itself is released under the [MIT licence](LICENSE). It builds on the work of
other projects, listed here with their licences. Versions are those of the 0.1.0 lock file
(`uv.lock`) and of the installers' build scripts (`packaging/bundle_tools.py`); each
project's own licence text is authoritative.

## Python packages the editor runs on

Installed with the editor (from `pyproject.toml`, plus what those packages pull in) and
frozen into the installers.

| Package | Version | Licence | Project |
|---|---|---|---|
| wxPython (with wxWidgets and Scintilla) | 4.3.2 | wxWindows Library Licence (LGPL-2.0-or-later WITH WxWindows-exception-3.1) | https://wxpython.org |
| numpy (required by wxPython) | 2.5.5 | BSD-3-Clause (plus 0BSD, MIT, Zlib, CC0-1.0 for bundled parts) | https://numpy.org |
| platformdirs | 4.14.8 | MIT | https://github.com/tox-dev/platformdirs |
| rapidfuzz | 3.14.6 | MIT | https://github.com/rapidfuzz/RapidFuzz |
| watchdog | 7.1.1 | Apache-2.0 | https://github.com/gorakhargosh/watchdog |
| pathspec | 1.1.1 | MPL-2.0 | https://github.com/cpburnz/python-pathspec |
| markdown-it-py | 4.3.0 | MIT | https://github.com/executablebooks/markdown-it-py |
| mdurl (required by markdown-it-py) | 0.1.2 | MIT | https://github.com/executablebooks/mdurl |
| mdit-py-plugins | 0.7.0 | MIT | https://github.com/executablebooks/mdit-py-plugins |
| linkify-it-py | 2.2.0 | MIT | https://github.com/tsutsu3/linkify-it-py |
| Pygments | 2.21.0 | BSD-2-Clause | https://pygments.org |
| debugpy | 1.8.22 | MIT | https://github.com/microsoft/debugpy |
| mpremote (its filesystem hook is sent to the board by *Mount Project Folder on Board*; read from the installed package, not copied) | 1.29.0 | MIT | https://github.com/micropython/micropython |
| pyserial (required by mpremote) | 3.5 | BSD-3-Clause | https://github.com/pyserial/pyserial |
| Send2Trash | 2.2.0 | BSD-3-Clause | https://github.com/arsenetar/send2trash |
| pywinpty (Windows only; bundles `conpty.dll` / `OpenConsole.exe` from Microsoft's Windows Terminal, MIT, and winpty, MIT) | 3.1.2 | MIT | https://github.com/andfoy/pywinpty |
| websockets (the Claude Code bridge's WebSocket server) | 17.4 | BSD-3-Clause | https://github.com/python-websockets/websockets |
| regex (the find panel's search engine: Python's `re` syntax with a timeout) | 2026.11.30 | Apache-2.0 AND CNRI-Python | https://github.com/mrabarnett/mrab-regex |

## Shipped inside the editor

| Component | Version | Licence | Notes |
|---|---|---|---|
| Mermaid | 12.4.0 | MIT | `src/untitled3000/data/preview/vendor/mermaid/` — `mermaid.min.js` from the npm package, unmodified; licence text next to it. Used by the Markdown preview. |
| xterm.js (`@xterm/xterm`) | 6.0.0 | MIT | `src/untitled3000/data/terminal/vendor/xterm/` — `xterm.js` and `xterm.css` from the npm package, unmodified; licence text next to them. Used by the integrated terminal. |
| `@xterm/addon-fit` | 0.11.0 | MIT | Same folder — `addon-fit.js` from the npm package, unmodified (`LICENSE-addon-fit`). |

## Bundled with the installers

The Windows setup / portable zip, the Linux AppImage and the macOS .dmg are built with
PyInstaller and carry a set of tools the editor uses as a fallback (see
[Installing and updating](docs/user/install.md)). Their licence texts are copied into the
program folder under `tools/LICENSES/`.

| Component | Version | Licence | Notes |
|---|---|---|---|
| CPython (the interpreter PyInstaller freezes the editor with; it also runs the plugins) | 3.15 | PSF-2.0 | https://www.python.org |
| Microsoft Visual C++ runtime (Windows; the DLLs that come with CPython) | — | Microsoft Visual C++ Redistributable licence | https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist |
| PyInstaller bootloader | 6.22.3 | GPL-2.0-or-later with the PyInstaller bootloader exception (allows distributing the built program under its own licence) | https://pyinstaller.org |
| CPython for running and debugging scripts (python-build-standalone, installed by uv) | newest 3.12 patch release at build time | PSF-2.0, plus the licences of the libraries it includes (OpenSSL, SQLite, libffi, zlib, …) | https://github.com/astral-sh/python-build-standalone |
| ruff | 0.17.6 | MIT | https://github.com/astral-sh/ruff |
| basedpyright | 1.40.2 | MIT; its bundled typeshed stubs: Apache-2.0 / MIT | https://github.com/detachhead/basedpyright |
| Node.js (runs basedpyright; from `nodejs-wheel-binaries`) | 24.19.0 | MIT, plus the licences of the code it includes | https://nodejs.org |
| ripgrep | 16.0.0 | MIT OR Unlicense | https://github.com/BurntSushi/ripgrep |
| uv (creates the environments of plugins that need Python packages) | 0.13.10 | MIT OR Apache-2.0 | https://github.com/astral-sh/uv — the release binary, unmodified (`tools/uv/`); both licence texts in `tools/LICENSES/uv/`. |
| MinGit (Windows only) | 2.56.1 (`v2.56.1.windows.1`) | GPL-2.0 (and others for included components) | Distributed unmodified; the complete source is published at https://github.com/git-for-windows/git/releases/tag/v2.56.1.windows.1 (`tools/git/SOURCE.txt` in the program folder names the release). |

## Development only

Used to test, check and build the editor; not shipped as part of it (except where listed
above).

| Package | Version | Licence |
|---|---|---|
| pytest | 9.2.0 | MIT |
| ruff (linter / formatter) | 0.17.6 | MIT |
| basedpyright (type checker) | 1.40.2 | MIT |
| lsprotocol (reference types for a test) | 2025.0.0 | MIT |
| PyInstaller | 6.22.3 | GPL-2.0-or-later with the bootloader exception |
| hatchling (build backend) | — | MIT |
