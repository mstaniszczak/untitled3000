# Commands, key bindings and menus

## Defining a command

Commands live in `ui/commands/*_cmds.py` (built-ins) and in plugins (through
`untitled3000.api`, see [plugins](plugins.md)); built-ins are collected in a `CommandSet`:

```python
from untitled3000.core.commands import CommandContext, CommandSet

commands = CommandSet(owner="builtin")

@commands.command(
    "editor.sort_lines",               # id: area.verb_object, unique, stable (users bind it)
    title="Edit: Sort Lines",          # palette/menu text; "Category: Name". None = hidden
    kind="text",                       # "application" | "window" | "text"
    when="editor_focus",               # optional when-clause (context keys)
    is_enabled=lambda c: c.view.GetLength() > 0,   # optional, greys out menu items
    is_checked=None,                   # optional → menu item becomes a check item
)
def sort_lines(ctx: CommandContext, reverse: bool = False) -> None:
    """Sort the selected lines (or the whole file) alphabetically."""   # REQUIRED: docs
    ...
```

- The module's `commands` set must be registered in `ui/commands/__init__.py`.
- **Arguments** are keyword parameters after `ctx`; they must be JSON-serialisable because
  keymaps, menus and the palette pass them as JSON (`"args": {"reverse": true}`). Defaults
  make them optional; wrong/unknown args raise `CommandArgsError` (shown in the status bar).
- **Kinds**: `application` needs nothing; `window` needs `ctx.window` (the `MainFrame`);
  `text` needs `ctx.view` (the active `EditorView`) and runs inside
  `view.undo_group()` — the whole command is **one undo step**.
- `ctx.source` is `"key"`, `"palette"`, `"menu"` or `"api"`. Palette runs are remembered for
  the MRU order.
- Exceptions inside a command are caught, logged and shown in the status bar — they never
  crash the editor. Don't swallow them yourself unless you can handle them.
- Pickers: use `ctx.window.quick_panel().show(items, on_select, placeholder=…)` with
  `QuickItem(text, hint, payload)`; on selection re-run the command with explicit args
  (see `file.save_with_encoding`) so the command stays scriptable/bindable.

### Editing text from a command

- Positions are **UTF-8 byte offsets** (Scintilla). Text from `GetText()` is `str`; use
  `GetTextRaw()` (bytes) when computing positions, or the helpers in `core/find.py`.
- Change selections only via `view.set_selections([(anchor, caret), …], main)` — Scintilla's
  `SetSelection` alone keeps the other selections.
- Edits of **several ranges** (toggle comment, change case, join lines, Replace All, `View.replace_all_text`, LSP text
  edits via `ui/lsp/edits.apply_replacements` …) go
  through one helper, never a hand-written sorted loop: build `(start, end, replacement)`
  tuples (byte offsets, the replacement text is yours — line endings are never converted) and
  call `ui/editor/apply_edits.apply_edits(view, edits, selections)`. It checks the edits with
  `core/multi_edit.plan_edits` (overlap → `OverlapError`, never a silent merge), applies them
  from the end of the document in **one undo action and one change batch**, and sets the
  remapped `selections` (pass `view.selections()`; `None` leaves them to Scintilla; main
  stays main). The rules for a position `p` and an edit `[start, end)`: before it or at
  `start` of a replaced range → not moved by that edit; at a pure insertion → after the
  inserted text; inside the range or at `end` → end of the replacement; after it → shifted
  by the length change. For a transformation that returns the new text of a line, use
  `multi_edit.diff_edit(old, new)` to get the one contiguous edit. Do not use
  `ReplaceSelection` / `AddText` (main selection only).
- Put the actual algorithm in `core/` as a pure function with tests; keep the command thin.

## Key bindings

Add defaults to `data/default_keymap.jsonc` (format: [user guide](../user/keybindings.md)).
Use a `when` clause for editor-only keys (`"when": "editor_focus"`) so native widgets (text
fields, the tree) keep their own behaviour.

How keys flow: `MainFrame._on_char_hook` (wx `EVT_CHAR_HOOK`, sees every key first) →
`ui/keys.key_from_event` (normalised string; AltGr letters → `None`) →
`core/keymap.KeyResolver.feed` (chords + when) → `registry.execute` via `wx.CallAfter`.
If nothing matches, the event is skipped to the focused widget.

**Never** put real accelerators into menus: labels carry display-only shortcut text
(`"Save\tCtrl+S" + U+200B` after the key — a zero-width space; U+2060 was drawn as a visible
"·" in the owner-drawn dark-mode menus on Windows). A real accelerator would bypass `when` clauses —
an earlier bug made typing `x` run *Cut*.

## Context keys (`when` clauses)

Provided by `MainFrame.context_keys()` (+ the providers subsystems register with
`frame.ext.add_context_keys` — [extension points](extensions.md)); every key must be
documented in `ui/context_keys.py` or, for a subsystem's key, in its module's
`CONTEXT_KEYS` (test-enforced). Keep them cheap to compute — they are evaluated on
every key press.

## Menus

`data/default_menu.jsonc` lists command ids (and `"-"` separators); labels come from the
command title without the `Category: ` prefix, shortcuts from the keymap. Enabled/checked
state is refreshed when a menu opens (`EVT_MENU_OPEN`), not on idle.

### Context menus (tabs, file tree)

The editor's right-click menu (`ui/editor_menu.py`: `entries` decides, `show` builds it)
lists commands by id in groups; a subsystem adds a group — commands with args and labels,
submenus — with `frame.ext.add_editor_menu` ([extension points](extensions.md)).

The tab menu (`ui/tab_ops.py`, `EditorTabs.on_tab_menu`) and the file tree menu
(`Sidebar.menu_entries`) run ordinary commands with `source="context_menu"`, passing the
clicked item: the tab menu passes the page itself as `CommandContext.target`
(`run_command(..., target=page)`; it may be in a floating window's area, and a tab closed
meanwhile makes the command a no-op), the tree menu its `path` argument. The `tab.*`
commands also take `index` = a page index in the *active* area's tabs (key bindings,
plugins). Their `is_enabled` looks at the *active* tab / selection (palette,
File menu), so it returns True for that source — the popup already enabled its items for
the clicked item. Without the argument the commands fall back to the active tab
(`tab.*`) or to the selected tree item when the tree has the focus, else the active tab's
file (`sidebar_cmds.target`).

Where the work lives:

- `core/fileops.py` — pure / blocking helpers: name validation (Windows rules), path
  remapping for renamed folders, create / rename without overwriting, `count_tree`,
  `has_recycle_bin` (`classify_path`, then `platform.drive_type` of the drive: only
  `local` fixed disks), Send2Trash / permanent delete, readable errors.
- `ui/file_ops.py` (`frame.file_ops`) — orchestration: runs the disk work on the async
  runtime, then moves open buffers (watcher, LSP `attach` re-opens the new URI, git,
  breakpoints via `debug.saved`), the file index, the tree and git status along.
  Folder rename / delete first calls `FileWatcher.release_folder` — Windows refuses to
  rename or delete a folder while a directory watch handle inside it is open.
- `ui/tab_ops.py` — tab groups (`EditorTabs.group_pages(page)` → pages in display order,
  [editor-tabs](editor-tabs.md)), the pure `select` model, batched close.
- `ui/dialogs.py` — every modal question of these flows (and the frame's Save / Don't Save
  / Save As), so tests monkeypatch them; call them as `dialogs.ask_…` (module attribute).

Send2Trash on a UNC path (`\\localhost\c$\…` tested on Windows 11) returns success but the
file is **gone, not in the Recycle Bin** — hence the remote-path branch with a second,
explicit permanent-delete confirmation. Removable drives (USB sticks, memory cards) have no
Recycle Bin either, and drives whose kind is unknown are treated the same way; Linux / macOS
trash on removable media works (`.Trash-<uid>`), there only network file systems ask.

## Checklist for a new command

1. Pure logic in `core/` + unit tests.
2. Command with title + docstring; register the set.
3. Default key (optional) with a `when` clause; menu entry (optional).
4. GUI smoke test in `tests/ui/test_smoke.py` if it touches the editor.
5. `uv run python tools/gen_docs.py`; update the user guide page that describes the area.
