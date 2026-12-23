# Editing

## Right-click menu

A right-click in the text (or the menu key, **Shift+F10**) opens the editor's menu:
*Undo* / *Redo*, *Cut* / *Copy* / *Paste* / *Select All*, and — only where they apply —

- **code intelligence** while a language server has the file: *Go to Definition*,
  *Find References*, *Rename Symbol…*, *Code Actions…* (without a language server
  *Go to Definition* alone when a plugin offers definitions for the file);
- **git** on a changed line (a mark in the change gutter): *Stage Hunk*, *Discard Hunk*;
- **code review** in a file of the checked-out pull / merge request: *Comment on Line /
  Selection…*, and on a line with a review thread *Reply*, *Resolve*, *Apply Suggestion*
  (when it has one) and *Thread Actions…* (see [Code review](code-review.md));
- **Claude ▸** in a saved file: prompt presets (*Explain this*, *Write tests* …), *Ask
  Claude…* and *Mention Selection in Claude Code* about the function / method / class at
  the caret or the selection, sent to Claude Code in the terminal (see
  [Claude actions](claude-actions.md)).

A right-click outside the selection first moves the caret there, so these act on the
clicked line; inside the selection the selection is kept (e.g. a comment on the selected
lines).

## Multiple selections

| Keys | Command | What it does |
|---|---|---|
| **Alt+F3** | `editor.find_all_under` | Select **all occurrences**. Empty selection → the word under the caret, whole-word and case-sensitive. Non-empty selection → that exact text (case-sensitive, not whole-word). |
| **Ctrl+D** | `editor.add_next_occurrence` | First press with an empty caret selects the word (and switches to whole-word mode); each next press adds the next occurrence (wrapping around). With a selection, adds the next literal occurrence. |
| **Ctrl+K, Ctrl+D** | `editor.skip_occurrence` | Drop the occurrence just added and jump to the next one. |
| **Ctrl+U** | `editor.undo_selection` | Step back: undo the last Ctrl+D / Alt+F3 / skip / add-caret step. The history resets when you click or move the selection yourself. |
| **Ctrl+Alt+Up / Down** (or **Alt+Shift+Up / Down**) | `editor.add_caret_above` / `…_below` | Add a caret on the line above/below, keeping the column (also through shorter lines). If Ctrl+Alt+arrows do nothing, your graphics driver probably uses them to rotate the screen — use Alt+Shift or turn off the driver's hotkeys. |
| **Ctrl+click** | — | Add a caret. With `"editor.ctrl_click": "definition"` it goes to the definition of the clicked name instead (like **F12**; Ctrl+Alt+click then adds a caret) — see [Code intelligence](language-servers.md). In that mode Ctrl+click on a name collapses several carets to one; Ctrl+drag adds a range (selected text cannot be dragged with Ctrl held); on Windows some keyboard layouts send **AltGr** as Ctrl+Alt, so AltGr+click adds a caret. |
| **Alt+drag** | — | Column (rectangular) selection. |
| **Escape** | `editor.single_selection` | Back to a single caret. |

**Ctrl+Z / Ctrl+Y keep the multi-cursor**: undoing an edit made with several carets brings all
carets back — re-inserted text is selected again (e.g. undo after typing over 3 selected
words reselects the 3 words). Clicking somewhere collapses to one caret as usual. An edit
made at more than 1000 places (Replace All in a large file) undoes to a single caret.

Typing, Backspace/Delete and pasting go to every caret. When the clipboard has as many lines
as there are carets, each caret gets one line (`editor.multi_paste`).

Words include letters with diacritics (ą, ż, ł…), digits and `_`.

## Find and replace

**Ctrl+F** opens the find panel at the bottom (the selected text becomes the query; a
multi-line selection turns on *in selection*). **Ctrl+H** opens it with the replace field.

![The find panel at the bottom of the editor with the query "area": every match is highlighted in the text, the counter says 1 of 9](images/find-panel.png)

- Matches are highlighted as you type, once typing pauses (also in the minimap); the
  counter shows *N of M*. Search as you type stops at 20 000 matches (*20000+ matches*) and
  in files over 2 MB, or when a pattern is slow, waits for **Enter** (*Enter to search*).
- **Enter** / **Shift+Enter** — next / previous match; **F3** / **Shift+F3** work anywhere.
- **Alt+Enter** — select **all** matches as multiple selections (then type to edit them all).
- Options (buttons left of the field, or **Alt+R / Alt+C / Alt+W / Alt+S** while typing):
  `.*` regular expression, `Aa` case-sensitive, `"w"` whole word, `[ ]` in selection.
- Case-insensitive search folds Polish letters correctly (`ŻÓŁW` finds `żółw`).
- **Replace** replaces the current match and moves to the next; **Replace All** replaces
  every match (in the selection if *in selection* is on) as **one undo step**.
- In regex mode the replacement can use groups: `\1`, `\g<name>`, or `$1`, `${name}`.
- Regular expressions see every line end as `\n`, also in files with Windows line ends
  (CRLF): `$`, `^`, `.` and `\s` work there as in LF files, and a match never takes half
  of a CRLF. A line break in the replacement (`\n`) becomes the file's line end; text a
  group copies from the match keeps its own line ends.
- Regular expressions use Python's syntax. A pattern that would search practically forever
  (catastrophic backtracking, like `(a|aa)+$` on a long run of `a`s) stops after about a
  second with *Regex too slow* instead of freezing the editor.
- **Ctrl+F3** / **Ctrl+Shift+F3** — find the next/previous occurrence of the word under the
  caret (whole word, case-sensitive) without opening the panel.
- **Escape** in the panel closes it and returns to the editor.

### Find in Files (Ctrl+Shift+F)

The find panel gets a **Where** field: empty = the whole project; otherwise a comma-separated
list of folders (absolute paths), include globs (`*.py`, `src/**`) and exclude globs
(`-tests/`, `-*.min.js`). The same options apply (regex, case, whole word). `.gitignore` and
the project's `exclude` are respected.

Results appear in the **Find Results** pane (bottom; dock or float it like any pane), grouped
by file with the matches highlighted. **Enter** / double-click opens a result at the match;
**F4** / **Shift+F4** go to the next / previous result from anywhere. A new search cancels a
running one. Searching uses ripgrep when available (`search.rg_path`, PATH or a winget
install, else the copy bundled with the installed editor), otherwise a slower built-in
search with the same results.

## Sticky scroll

When you scroll down inside a class, function, `if`, `for`, ... the header lines of the
scopes around the top line stay pinned at the top of the editor, outermost first, with the
editor's colours, so you always see where you are. Click a pinned line to jump to it (the
caret goes there and it is scrolled to the top); the mouse wheel over the pinned lines
scrolls the editor as usual. When the end of a scope reaches the pinned lines, its header
leaves them. Moving the caret to the top of the view (Page Up, Find Next, Go to Line) never
leaves it hidden behind them. A header written over several lines (a long `def f(` ...
`) -> None:`) is shown by its first line.

- It works for every syntax that has folding (the fold margin shows blocks); plain text and
  other syntaxes without folding show nothing. It is off in large files
  (`files.large_file_threshold_mb`).
- Settings: `editor.sticky_scroll` (on / off) and `editor.sticky_scroll_max_lines` (1-10,
  default 5; with more scopes the innermost ones are kept). Both can be set per syntax like
  other `editor.*` settings. **View: Toggle Sticky Scroll** (View menu) switches
  `editor.sticky_scroll` in your user settings.
- It is always off in the diff view of a Claude proposal (and the command is disabled there).

## Line and text tools

| Keys | Command |
|---|---|
| Ctrl+/ | Toggle line comment (caret stays on the same character) |
| Ctrl+Shift+/ | Toggle block comment |
| Ctrl+] / Ctrl+[ | Indent / unindent |
| Ctrl+Shift+D | Duplicate line or selection |
| Ctrl+Shift+K | Delete line |
| Ctrl+Shift+Up / Down | Move line(s) up / down |
| Ctrl+L | Select line (repeat to extend) |
| Ctrl+J | Join lines |
| Ctrl+Enter / Ctrl+Shift+Enter | Insert line after / before |
| Ctrl+K, Ctrl+U / Ctrl+K, Ctrl+L | Upper / lower case (word at caret if nothing selected) |
| Ctrl+X / Ctrl+C (no selection) | Cut / copy the whole line |
| Ctrl+G | Go to line |
| Ctrl+Shift+[ / ] | Fold / unfold block; Ctrl+K, Ctrl+1 fold all; Ctrl+K, Ctrl+0 unfold all |
| *(Edit menu / palette)* | **Sort Lines**, **Reverse Lines**, **Remove Duplicate Lines** — the lines of each selection, or the whole file (built-in plugin Line Tools; `line_tools.case_sensitive`, [Plugins](plugins.md)) |

Auto-indent keeps the previous indentation; in Python it indents after `:` and dedents after
`return`, `pass`, `break`, `continue`, `raise` (`editor.smart_indent`).

## Encodings and line endings

- On open: BOM → UTF-8 → fallback (`files.fallback_encoding`, default the Windows code page).
- The status bar shows the encoding; click it for **Reopen with Encoding…** (if a file was
  detected wrongly) or **Save with Encoding…** (convert).
- Click the line-ending field (LF/CRLF) to convert all line endings (**File: Set Line
  Endings…**). New lines always use the file's line ending.
- Saving fails with a clear message if the text contains characters the encoding can't store
  (e.g. an emoji in cp1250) — the file on disk is untouched.
- **Bytes that are not valid in the file's encoding** (a cp1250 file read as UTF-8, or a
  wrong choice in *Reopen with Encoding*) show as **�**. The tab says *(decoding
  errors)*, the encoding field in the status bar gets a **⚠** and a status message names an
  encoding that reads the file without errors, if one is known (click it to reopen). In
  **Reopen with Encoding…** those encodings say *reads without errors*. Saving such a tab
  asks first: **Save Anyway** (the � characters are written and the original bytes
  are gone), **Reopen with Encoding…** or **Cancel** (the default). After a save, or a
  reopen that decodes cleanly, the marks disappear.

## Markdown preview

A Markdown tab has two tabs of its own at the bottom: **Edit** and **Preview**
(**Ctrl+K, Ctrl+V** switches). The preview looks like GitHub: tables, task lists,
footnotes, highlighted code, **Mermaid** diagrams and images next to the file; it never
loads anything from the internet (remote images show as a link).

![A Markdown tab on its Preview tab: headings, a table, highlighted Python code and a Mermaid flowchart; the Edit / Preview tabs and the Side by side button at the bottom](images/markdown-preview.png)

- **Side by side** (button on the right of the tabs, or **Ctrl+K, Ctrl+Shift+V**): editor
  left, preview right, scrolling together — scroll either side; drag the line between them
  to share the space differently. The same button goes back to the tabs. New tabs start
  with `markdown.preview.layout` (`"tabs"` or `"side_by_side"`); after that **each tab
  remembers** how you left it (Edit / Preview / side by side, where the line is), also
  across restarts.
- Links: another Markdown file opens in its own tab, on Preview; other files open in the
  editor; web links open in your browser. A link to a folder opens it in the file manager —
  only when it really is a folder (anything else opens in the editor, nothing is ever run;
  on macOS the folder is shown selected in Finder, so an `.app` is never started). A link to
  a folder or file on another computer (`\\server\share\…`) asks first, before the editor
  contacts it — unless the Markdown file itself is on that same computer.
- The Outline pane and **Ctrl+R** list the headings.
- **Help → Documentation** opens these docs the same way (rendered, links between pages
  work).
- Settings: `markdown.preview.*` (scroll sync, line breaks, smart quotes, front matter,
  clickable task checkboxes, font).

![The same Markdown file side by side: the source on the left, the rendered preview on the right](images/markdown-side-by-side.png)

### Previews of other files

Plugins can show a preview of their own the same way — a 3D view next to a CAD script, a
query plan below a SQL file. The same keys work in every tab that has a preview:

| Keys | Command | |
|---|---|---|
| **Ctrl+K, Ctrl+V** | *View: Toggle Preview* | editor ⇄ preview (from side by side: back to the editor) |
| **Ctrl+K, Ctrl+Shift+V** | *View: Toggle Side-by-Side Preview* | both at once ⇄ Edit / Preview tabs |
| **Ctrl+K, Ctrl+Alt+V** | *View: Toggle Preview Panel* | hide / show a preview that is always next to the editor |
| | *View: Choose Preview…* | which preview a tab shows when several apply |

Some plugin previews are always next to (or below) the editor, with a **Hide** / **Show**
button at the bottom instead of the Edit / Preview tabs. Plugins may also add a **toolbar**
above the editor of their files (a connection to pick, *Run*, *Cancel* …); **Tab** moves
through it and **Escape** goes back to the text. The old command ids
`markdown.toggle_preview` and `markdown.toggle_side_by_side` still work in your key
bindings.

A plugin may show some files **only** as its preview — a waveform, a 3D model, a binary
file: the tab has no text, just the plugin's view (it is never modified or saved, however
big the file is). **File: Reopen as Text** opens such a file in the editor instead. If the
plugin is not running (yet), the tab says so and offers **Open as Text**.

## View

- **Minimap** pane (right by default; dock or float it like any pane): shows the active tab;
  click or drag to scroll (the highlighted viewport follows the pointer; press inside it
  to grab it where you pressed, outside to centre it there), the wheel scrolls the editor.
  Empty for files above `files.large_file_threshold_mb`. **View: Toggle Minimap Pane**.
- **Sticky scroll**: see [Sticky scroll](#sticky-scroll). **View: Toggle Sticky Scroll**.
- Per-tab toggles (palette or View menu): line numbers, whitespace, word wrap, indent guides;
  **View: Set Syntax…**, **View: Set Indentation…**.
- Font size: **Ctrl+=** / **Ctrl+-** / **Ctrl+0**; full screen **F11** (while a debug session runs, F11 is
  Step Into — see [Debugging](debugging.md)).
- **Split view**: drag a tab to an edge of an editor (a new group on that side), onto
  another group's tab bar (move it there), or **Alt+Shift+2** (move the tab to the group on
  the right — a new one if there is none), **Alt+Shift+8** (the group below),
  **Alt+Shift+1** (back to one group). Drag the gap between groups to resize them; the
  groups are saved with the session. To move between groups from the keyboard, bind
  `view.focus_group` with `{"direction": "left"}` (or `right`, `up`, `down`, `next`,
  `previous` — the group active before) or `{"group": 0}` (the first group) in your key
  bindings. See [Tabs](getting-started.md#tabs). Dragged out of the window, a tab opens in
  a [floating window](getting-started.md#floating-windows) of its own.
- **Large files** (above `files.large_file_threshold_mb`, default 5 MB) open in a lighter
  mode: no minimap, no word wrap, syntax colouring only around what you see; the status bar
  shows *(large file)*.
