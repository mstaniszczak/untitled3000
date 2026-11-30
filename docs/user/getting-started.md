# Getting started

New here? The [tutorial](tutorial.md) shows the highlights step by step on a sample
project; this page explains the window, files, projects and panes in detail.

## Running

The installed editor starts from the Start menu, the AppImage or Applications (see
[Installing and updating](install.md)). From the source tree:

```
uv run untitled3000                 # empty window with one untitled tab
uv run untitled3000 file.py other.md
uv run untitled3000 D:\projects\my-project   # open a folder in the side bar
```

`--debug` writes the log to the console as well. The log file is always written to the user
log folder (**Help: Open Log File**).

Your configuration lives in `%APPDATA%\Untitled3000\` (settings, key bindings, themes);
sessions and plugins in the same data folder (**Help: Open Data Folder**). Linux and macOS
use their own folders ([Installing and updating](install.md)).

## The window

```
┌──────────────────────────────────────────────────────────────────────┐
│ menu: File Edit Selection Find View Goto Code Git Debug MicroPython … │
├──────────┬───────────────────────────────────────────┬───────────────┤
│ Files    │ tabs                                      │ minimap       │
│ (folder  │ editor        (Markdown: Edit | Preview)  │ (debug panes  │
│  tree)   │                                           │  while        │
├──────────┤                                           │  debugging)   │
│ Outline  ├───────────────────────────────────────────┴───────────────┤
│          │ find panel (Ctrl+F) · Problems · Find Results · REPL …     │
├──────────┴───────────────────────────────────────────────────────────┤
│ status: message │ Line, Col │ selection │ indent │ encoding │ EOL │ syntax │
│         LSP / problems │ git branch │ board │ debug session                 │
└──────────────────────────────────────────────────────────────────────┘
```

Every pane can be docked elsewhere, floated or hidden (see *Panes* below).

![The editor window: the Files and Outline panes on the left, a Python file with green and blue change bars in the gutter, the minimap on the right and the status bar at the bottom](images/editor-overview.png)

- **Everything is a command.** Press **Ctrl+Shift+P** (command palette) and type part of a
  command's name — fuzzy matching, so `tog com` finds *Edit: Toggle Comment*. The shortcut, if
  any, is shown on the right. Recently used commands come first.
- The **status bar** fields are clickable: *indent*, *encoding*, *line endings* and *syntax*
  open a picker; the LSP / problems field offers the language server details, the Problems
  pane and a restart; the git branch opens the branch picker; the board field connects /
  picks a port; the debug field shows the Call Stack.
- Menus show the same commands with their current shortcuts.

![The command palette over the editor: the query "toggle pane" matches the View: Toggle … Pane commands, the matched letters highlighted, shortcuts on the right](images/command-palette.png)

## Files

| Action | Keys |
|---|---|
| New file | Ctrl+N |
| Open file(s) | Ctrl+O, or drag & drop files onto the window |
| Open folder (quick list: Browse…, recent, pinned, WSL) | Ctrl+K, Ctrl+O |
| Save / Save As / Save All | Ctrl+S / Ctrl+Shift+S / Ctrl+Alt+S |
| Close tab / reopen last closed | Ctrl+W / Ctrl+Shift+T |
| Next / previous tab | Ctrl+Tab, Ctrl+PageDown / Ctrl+Shift+Tab, Ctrl+PageUp |
| Go to tab 1…8 / last | Alt+1 … Alt+8 / Alt+9 |

- Encodings are detected on open (UTF-8, BOM, UTF-16; otherwise the fallback encoding, by
  default the Windows code page, e.g. cp1250). Line endings are kept as they are. See
  [Editing → encodings](editing.md#encodings-and-line-endings).
- Saving is atomic (temporary file + rename) unless `files.atomic_save` is off.
- A tab with unsaved changes shows **●**. Closing it (or the window) asks to save.
- Plugins can format a file as it is saved (e.g. black, isort) — in one undo step, and the
  file is saved even when a formatter fails or is slow
  ([Formatting on save](plugins.md#formatting-on-save-save-participants)).

### Tabs

The active tab has the editor's background and a blue line on top (the same look as the
*Edit* / *Preview* tabs of a Markdown file). Hover a tab for its full path.

- **Click** a tab to show it; **×** (shown on the active and the hovered tab) or a
  **middle click** closes it.
- **Drag** a tab to reorder it, onto another group's tab bar to move it there, or to an
  edge of an editor (the highlighted half) to split it off into a new group; dropped in the
  middle of another group's editor, it joins that group.
- When the tabs don't fit, **‹ ›** scroll them (or the mouse wheel over the tab bar); **⌄**
  lists every tab of the group.
- Groups (split view) are saved with the session — which tabs, their order and sizes —
  and come back when you reopen the project. Drag the gap between two groups to resize them.

### Tab menu

Right-click a tab for:

| Item | What it closes |
|---|---|
| **Close Tab** | that tab (also the Documentation tab) |
| **Close Other Tabs** | every other tab |
| **Close Tabs to the Right** | the tabs right of it |
| **Close Unmodified Tabs** (**Ctrl+K, U**) | tabs without unsaved changes — modified ones stay, no questions |
| **Close Tabs With Deleted Files** | tabs marked *(deleted)*: each file is checked on disk once more first, so a file that came back keeps its tab |

![The tab menu opened on a tab: Close Tab, Close Other Tabs, Close Tabs to the Right, Close Unmodified Tabs, Close Tabs With Deleted Files](images/tab-menu.png)

From the menu the commands act on the **tab you right-clicked**; from the palette (*Tab: …*),
the File menu or a key they act on the **active tab**. With a split editor area
(*View: Move Tab to Right / Bottom Group*) they stay inside that tab's group: "other" and
"to the right" mean the tabs of the same tab bar.

Modified tabs are never closed silently: one question lists all of them — **Save** (an
untitled tab asks for a file name; cancelling stops), **Don't Save**, or **Cancel** (nothing
is closed).

## Goto Anything (Ctrl+P)

Type part of a file name — fuzzy, so `scmain` finds `src/core/main.py`; the file name counts
more than the folders, recently used files come first. While you move through the results
(↑/↓) the highlighted file is **previewed** in a temporary tab (marked `· name ·`); **Enter**
opens it for real, **Esc** closes the preview and puts you back exactly where you were.
Editing a preview turns it into a normal tab.

![Goto Anything: typing "geo" lists shapes/geometry.py (recently used) and tests/test_geometry.py](images/goto-anything.png)

| Type | Goes to |
|---|---|
| `name` | the file |
| `name:42` / `name:42:7` | line 42 (column 7) of that file |
| `:42` (or **Ctrl+G**) | line 42 of the current file (previewed as you type) |
| `@symbol` (or **Ctrl+R**) | a class / function / … in the current file (fuzzy; `@` alone lists them all) |
| `#symbol` (or **Ctrl+Shift+R**) | a symbol anywhere in the project — needs a language server |

The list covers the project's files, respecting `.gitignore` and the project's `exclude`,
plus open and recently closed files. It is indexed in the background with ripgrep (or a
built-in walker if ripgrep isn't found — set `search.rg_path`) and kept current
automatically on local disks; on WSL / network folders use **Refresh** in the Files pane
after big changes made outside the editor.

## Projects, sessions and hot exit

- A **project is just a folder** (optional config: `.untitled/project.json`, see
  [Settings](settings.md#per-project-settings)). Open one with **Ctrl+K, Ctrl+O** (see
  [Opening a folder](#opening-a-folder-incl-wsl) below), from the command line, or by dropping
  a folder on the window.
- **Ctrl+Alt+P** — switch project: pick one of the recent projects. The current project's
  tabs (incl. unsaved text), carets, scroll, folds and side-bar state are saved and come back
  when you switch back. **Project: Close Folder** returns to the scratch workspace (no project).
- **Hot exit** (`session.hot_exit`, on by default): closing the window doesn't ask about
  unsaved files — they are kept in the session and restored, still marked ●, next time.
  The disk files are not touched. Untitled tabs come back with their text and their name
  (a git diff tab stays *a.py (diff)*). With hot exit off you get the usual *Save / Don't
  Save* question.
- Restored tabs keep their **undo history**: Ctrl+Z after a restart takes back the edits made
  before it (and Ctrl+Y redoes what you had undone); undo back to the saved state and the ●
  disappears. Up to `session.undo_history_mb` (4 MB) of edits per tab are kept, oldest
  first to go; very long histories of big files are shortened so restoring stays fast.
- The session is also saved in the background every `session.autosave_seconds` (15 s), so a
  crash loses at most that much.
- On start the editor restores the last project (or the scratch session) and the window
  position; files given on the command line are opened on top.
- **Restoring is fast even with many tabs**: all tabs appear at once, but only the active
  one is loaded; every other tab loads the first time you show it (its carets, scroll and
  folds come back then). The file tree, the Goto Anything index, git and the language
  servers fill in in the background. A restored tab whose file no longer exists closes by
  itself (status bar message); tabs with unsaved text (hot exit) are loaded right away.
- Sessions live in the data folder (**Help: Open Data Folder** → `sessions\`), never in the
  project folder. **Project: Remove from Recent Projects…** forgets a project in the switcher.

### Opening a folder (incl. WSL)

(Overview of everything WSL: [Projects inside WSL](wsl.md).)

**Ctrl+K, Ctrl+O** (*Project: Open Folder…*) opens a quick list — type to filter, **Enter**
opens the highlighted folder:

| Entry | What it is |
|---|---|
| **Browse…** (always first: Ctrl+K, Ctrl+O, Enter) | the Windows folder dialog — drives, network and **Linux** (your WSL distributions) in its left pane. Also *File → Open Folder with Dialog…* (*Project: Open Folder with Dialog…*). It starts in the open project, else in the folder you opened with it last |
| **Recent** | recent projects (the open one is left out) |
| **Pinned** | folders from the `projects.pinned_roots` setting — where you keep projects, e.g. `["D:/projects", {"path": "//wsl.localhost/Ubuntu/srv", "name": "Ubuntu srv"}]` |
| **Linux (WSL)** | each WSL distribution's root (`Ubuntu-22.04: /` = `\\wsl.localhost\Ubuntu-22.04\`) and, for a running one, its user folders (`Ubuntu-22.04: /home/me`) |

- The WSL list comes from `wsl.exe` in the background and appears a moment after the list
  opens (then instantly next time). Without WSL, or with `projects.wsl.enabled: false`, there
  is no Linux section. Helper distributions of Docker / Rancher Desktop are hidden unless named
  in `projects.wsl.include_distros`.
- User folders are only listed for distributions that are already **running** — reading the
  files of a stopped one starts it. A stopped one shows *not running*; opening it starts it
  (a few seconds the first time; the status bar says *Opening…*).
- A folder is checked before it opens; one that is gone (e.g. an old recent project) gives
  *Folder not found* in the status bar.
- WSL paths have one spelling everywhere: `\\wsl$\Ubuntu\…` and `//wsl.localhost/Ubuntu/…`
  (also when typed or passed on the command line) become `\\wsl.localhost\Ubuntu\…`, so a
  project is never listed or restored twice. Sessions saved earlier under `\\wsl$\…` are
  taken over automatically.
- WSL folders work like any other project: `.untitled/project.json` inside them, sessions,
  the file tree. File changes there are found by polling (see below), and Goto Anything's
  index needs **Refresh** after big changes made outside the editor.

## Files changed outside the editor

Open files are watched — also on **WSL** (`\\wsl.localhost\…`, `\\wsl$\…`), **network
shares** and mapped network drives, where Windows itself sends no change notifications (there
the editor polls: the active tab every `files.watch.poll_active_ms`, other tabs every
`files.watch.poll_background_ms`; all files are re-checked when you switch back to the
editor window).

- **No unsaved changes** → the tab reloads silently; carets, selections and scroll stay on
  the same lines even if lines were added or removed above them.
- **Unsaved changes** → a bar appears: *"…changed on disk, and you have unsaved changes"*
  with **Reload** (take the disk version), **Keep mine** (your next save overwrites the disk
  file) and **Show diff** (a new tab with the differences). The tab title says
  *(changed on disk)*. Saving before deciding asks for confirmation — the editor never
  overwrites either version silently.
- **File deleted** → the tab shows *(deleted)*; the text stays, saving recreates the file.
  **Close Tabs With Deleted Files** (tab menu) closes such tabs in one go.
- If a tool changes files in a way the watcher misses, use **Refresh Folder** in the side
  bar or **File: Reopen with Encoding…** to reload a tab explicitly.

## Panes (files, minimap, …)

Side panels are **dockable panes**, not a fixed side bar: drag a pane by its title to dock it
left / right / bottom, onto another pane to stack them as tabs, or away from the window to
float it; the **×** hides it. Each pane has a toggle command (palette / View menu):

| Pane | Toggle | Notes |
|---|---|---|
| Files (folder tree) | **Ctrl+K, Ctrl+B** — *View: Toggle Files Pane* | see below |
| Minimap | *View: Toggle Minimap Pane* | follows the active tab |
| Outline | **Ctrl+K, Ctrl+T** — *View: Toggle Outline Pane* | shown below Files; symbols of the active tab, see below |
| Problems | **Ctrl+K, Ctrl+E** — *View: Toggle Problems Pane* | errors / warnings from the language servers (bottom) |
| Changes (git) | **Ctrl+Shift+G** — *View: Toggle Changes Pane* | staged / unstaged / untracked files, commit; see [Git](git.md) |

| Debug panes: Variables, Watch, Call Stack, Breakpoints, Debug Console | *Debug → Toggle Debug Panes* (or each one) | open when a debug session starts, hide when it ends; see [Debugging](debugging.md) |
| MicroPython REPL | **Ctrl+K, Ctrl+R** — *MicroPython: Toggle REPL* | the board's REPL (bottom); see [MicroPython](micropython.md) |
| Device Files | **Ctrl+K, Ctrl+F** — *MicroPython: Toggle Device Files* | files on the board |
| Terminal | **Ctrl+`** — *Terminal: Toggle Terminal* | terminals and Claude Code (bottom); see [Terminal and Claude Code](terminal.md) |

**The pane layout is remembered** — where each pane is docked, its size, tab stacks and
also the position and size of floating (detached) panes:

- with a project open, **per project** (restored when you switch to it);
- without a project, as **your default layout** — new projects start with it.

A floating pane that was on a monitor that is no longer connected comes back on the main
screen. **View: Reset Pane Layout** puts the panes back to your default layout (without a
project: to the built-in one); **View: Reset Default Pane Layout** forgets your default.


### Outline pane

Lists the classes, functions, methods and module/class variables of the active tab as a
tree, from the language server when there is one, otherwise (Python) from Python's own
parser. It follows the caret (the symbol you are in is highlighted) and refreshes shortly
after you edit. Click or Enter goes to a symbol; type in the box at the top to filter
(**View: Focus Outline Filter**; ↓ moves into the list, Esc back to the editor).

![The Outline pane: classes with their fields and methods, functions with their variables; the method the caret is in (Rectangle.area) is in bold](images/outline-pane.png)
### Files pane

Open a folder with **Ctrl+K, Ctrl+O** (or pass it on the command line). The tree loads
folders lazily. Double-click / Enter opens a file. **F5** in the tree refreshes the selected
folder.

Right-click an item:

| Item | On a folder | On a file |
|---|---|---|
| **New File… / New Folder…** | inside it | next to it (in its folder) |
| **Rename…** (**F2** in the tree) | ✓ | ✓ |
| **Delete Folder… / Delete File…** (**Delete** in the tree) | ✓ | ✓ |
| **Find in Folder…** | Find in Files limited to it (the *Where* field is set) | — |
| **Refresh Folder** / **Refresh** (project root) | rescans it and its expanded sub-folders | — |
| **Copy Path**, **Reveal in Explorer** | ✓ | ✓ |

![The context menu of a file in the Files pane: Open, New File…, New Folder…, Rename… (F2), Delete File… (Delete), Copy Path, Reveal in Explorer](images/file-tree-menu.png)

The project root itself can't be renamed or deleted here.

- **New File / New Folder / Rename** edit the name right in the tree: type it, **Enter**
  creates / renames, **Esc** cancels. Rename pre-selects the name without the extension.
  Invalid names (empty, `< > : " / \ | ? *`, names ending with a dot or space, reserved
  Windows names such as `CON`, `NUL`, `COM1`, an existing name) are refused with the reason
  in the status bar and you keep editing. A new file opens in a tab. Nothing is ever
  overwritten.
- **Renaming** updates open tabs on that file — or on any file inside a renamed folder: tab
  title, syntax (by the new extension), language server, git and breakpoints follow. A tab
  with unsaved changes asks first: **Save**, **Don't Save** (the file is renamed and your
  edits stay in the renamed tab, still unsaved) or **Cancel**.
- **Deleting** asks for confirmation (for a folder with its number of files and folders) and
  moves the item to the **Windows Recycle Bin** — restore it from there. Open tabs of deleted
  files close; tabs with unsaved changes ask: **Save As…**, **Close Without Saving** or
  **Keep Open** (marked *(deleted)*; saving recreates the file).
- **WSL, network shares and mapped network drives have no Recycle Bin** (Windows would delete
  such files permanently, without asking). There a second warning — *"This location has no
  Recycle Bin — delete permanently?"*, default **Cancel** — must be confirmed, and the item
  is then deleted for good.
- From the palette (*Sidebar: …*) the commands act on the selected tree item when the tree
  has the focus, otherwise on the **active tab's file** (rename / delete) or its folder (new,
  find). An item that isn't shown in the tree is named in a small dialog instead.
- Slow locations never freeze the window: listing, counting, creating, renaming and deleting
  run in the background; errors (permission denied, file in use, name too long) appear in the
  status bar.

#### Ignored files in the tree (greyed out, hidden or shown)

The project's **ignore rules** decide what Goto Anything, Find in Files and the file index
skip:

- `.gitignore` files (in the project, its sub-folders and the folders above it up to the git
  repository's root), and ripgrep's `.ignore` / `.rgignore`;
- `.git/info/exclude` of the repository — a place for ignores that are not committed (e.g.
  `.claude/` or `.idea/`);
- the project's `"exclude"` list in `.untitled/project.json`.

In the Files pane the setting **`files.tree_ignored`** says what happens to them:

| Value | In the tree |
|---|---|
| `"dim"` (default) | shown, **greyed out** — and so is everything inside an ignored folder |
| `"hide"` | left out (if a file or folder seems to be missing, it is probably ignored by one of the rules above) |
| `"show"` | shown like every other file |

```jsonc
{ "files": { "tree_ignored": "hide" } }
```

Changing it updates the tree at once. Whatever the value: `.git`, `__pycache__` and the tool
caches (`.mypy_cache`, `.ruff_cache`, `.pytest_cache`) are never shown; **`files.show_hidden`**
still decides about dot-files and files with the Windows *hidden* attribute; Goto Anything,
Find in Files and the file index always skip ignored files.

## Where next
- [Editing](editing.md) — multiple selections and carets, find/replace, Markdown preview
- [Code intelligence](language-servers.md) — completion, go to definition, rename, problems
- [Git](git.md), [Debugging](debugging.md), [MicroPython](micropython.md)
- [Key bindings](keybindings.md) and [Settings](settings.md) — make it yours
- [Command reference](reference/commands.md) · Help → Documentation shows all of this inside
  the editor
