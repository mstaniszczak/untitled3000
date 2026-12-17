# C and C++

Since 0.10.0, C and C++ support is the **`cpp` language pack**, a plugin from the
[plugins repository](https://github.com/mstaniszczak/untitled3000-plugins/tree/main/cpp).
Without it, `.c`, `.cpp`, `.cc`, `.cxx`, `.h`, `.hpp`, `.ino` … files open as plain text.
With it they get everything 0.9 had built in:

- highlighting, folding and comment toggling (the syntax id is still `cpp`);
- **code intelligence** from **clangd** (LLVM's language server): problems as you type,
  completion, hover, go to definition / declaration, references, rename, formatting
  (clang-format), quick fixes, the Outline pane and `@` / `#` symbols, as described
  in [Code intelligence](language-servers.md);
- **C++: Switch Header / Source**: **Alt+O** (*Code* menu);
- **debugging** with **lldb-dap** (or gdb 14 and newer) through the usual debugger UI
  ([Debugging](debugging.md)), with the *C++: Launch program* / *Attach to process*
  configurations in a C / C++ project;
- a **clang-format** formatter for **Format: Format File** (new in 0.10, not on save unless
  you turn that on). Unlike clangd it is not looked up in LLVM's install folders:
  `clang-format` must be on `PATH`, or set `format.formatters.clang-format.command` to its
  full path. It runs for files of trusted folders only; clangd's formatting (**LSP: Format
  Document**) works in any folder.

## Installing it

Open a C or C++ file: the bar above it offers the pack (**Install**); if you used C / C++
in 0.9 (its settings, or a `launch.json` with `lldb-dap` / `gdb`), it says *C / C++ support
is a plugin now*. You can also run
**Plugins: Find a Language Pack for This File**, or **Plugins: Install from URL** with
`https://github.com/mstaniszczak/untitled3000-plugins#cpp`. The editor asks before it
installs anything. The tools themselves (LLVM: clangd, clang-format, lldb-dap; or gdb)
are still yours to install. The pack's README covers CMake, `compile_commands.json`,
ESP-IDF / cross compilers, launch configurations and lldb on Windows.

## Coming from 0.9

Your settings keep working under their old names. The pack reads them as aliases of its
own, and *Settings Problems* names the new key for each one you use:

| 0.9 setting | Pack setting |
|---|---|
| `lsp.clangd.path` | `cpp.clangd.path` |
| `lsp.clangd.compile_commands_dir` | `cpp.clangd.compile_commands_dir` |
| `lsp.clangd.query_driver` | `cpp.clangd.query_driver` |
| `lsp.clangd.background_index` | `cpp.clangd.background_index` |
| `lsp.clangd.header_insertion` | `cpp.clangd.header_insertion` |
| `lsp.clangd.clang_tidy` | `cpp.clangd.clang_tidy` |
| `lsp.clangd.fallback_flags` | `cpp.clangd.fallback_flags` |
| `lsp.clangd.args` | `cpp.clangd.args` |
| `debug.lldb_dap_path` | `cpp.debug.lldb_dap_path` |
| `debug.lldb_python_dir` | `cpp.debug.lldb_python_dir` |
| `debug.gdb_path` | `cpp.debug.gdb_path` |

Also unchanged with the pack:

- the server name `clangd` (your `lsp.servers.clangd` entries) and the debugger types
  `lldb-dap` / `gdb` in `launch.json`;
- `"syntax": {"cpp": …}` settings and `files.associations` to `cpp`;
- key bindings and menu entries naming `lsp.switch_header_source` (an alias of the pack's
  `cpp.switch_header_source`).

What changed:

- Changing any `cpp.*` setting restarts clangd.
- A server entry of your own under another name that runs clangd no longer gets the
  `cpp.clangd` options, the `compile_commands.json` search or the LLVM folder lookup. Use
  `lsp.servers.clangd` for that.
- The program paths (`cpp.clangd.path`, `args`, `query_driver` and the `cpp.debug` paths)
  apply from a project's `.untitled/project.json` only when the folder is trusted, as in 0.9.
