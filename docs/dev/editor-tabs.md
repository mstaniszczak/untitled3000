# Editor tabs and tab groups

The editor area is our own widget, not `wx.aui.AuiNotebook`: AUI's tab text colour can't be
set from wxPython (a Python `AuiTabArt.DrawTab` override is never called, `AuiDefaultTabArt`
ignores `SetColour` for the text, `AuiGenericTabArt` picks black / white itself). The
editor tabs look exactly like the Markdown *Edit* / *Preview* tabs, on every OS.

## Where things live

| Module | What |
|---|---|
| `core/tab_layout.py` | Pure model (no wx): the split tree (`int` group id or `Split(orientation, children, ratios)`), insert beside / remove / neighbour, pixel rects + sashes, sash drag, drop zone of a point, JSON for the session, the tab strip that fits a width (overflow, `scroll_to`, `insert_index`). Tests: `tests/core/test_tab_layout.py`. |
| `ui/tabs.py` | `EditorTabs` (`frame.notebook`, one per workspace), the drop hint window; re-exports `TabBar` / `TabColours`. Tests: `tests/ui/test_tabs.py`. |
| `ui/tab_bar.py` | `TabBar` (one per group: painting, hit-testing, overflow, drag start), `TabColours`. |
| `ui/main_frame.py` | Creates the container (`_create_notebook`), wires its callbacks, applies the theme (`_style_notebook` → `apply_theme`). |
| `ui/workspace.py` | Saves / restores the groups with the session. |
| `ui/lazy_tabs.py` | Placeholders shown in any group are materialised; `_swap` keeps the real page where (and as shown as) the placeholder was. |

## `EditorTabs`

- **Pages are direct children of the container and are never reparented.** A group is a
  bar + a rectangle; the group's selected page is sized to that rectangle and shown, the
  others are hidden. Moving a tab to another group moves / shows / hides it — safe for an
  editor with a WebView2 preview inside.
- **API = the subset of `AuiNotebook` the app used**: `GetPageCount`, `GetPage`,
  `GetPageIndex`, `GetCurrentPage`, `GetSelection` / `SetSelection`, `AddPage(page, text,
  select, group=)`, `InsertPage` (into the group of the tab now at that index),
  `RemovePage` (hidden, not destroyed), `DeletePage`, `DeleteAllPages`, `Get/SetPageText`,
  `Get/SetPageToolTip`, `Split(index, wx.RIGHT…)`, `UnsplitAll`. **Page index = display
  order**: groups left → right / top → bottom (tree order), tabs left → right — so
  Ctrl+Tab / Alt+1…9 follow what you see, also after a drag.
- **Groups**: `group_ids()`, `groups()`, `group_pages(page)` (the tab commands' "group"),
  `group_of`, `same_group`, `group_selection(gid)`, `visible_pages()` (one per group),
  `select_in_group(page)` (show it in its group without activating the group),
  `move_page(page, gid, index)`, `split_page(page, side, target=None)` (a new group beside
  `target`; refused when it would empty the tab's own group), `move_to_side(page, side)`
  (*Move Tab to Right / Bottom Group*: into the neighbouring group, else a new one).
  An emptied group disappears (never the last one); its bar is destroyed one turn later
  (it may be handling the mouse event that emptied it).
- **Current page** = the active group's selected page. Every mutation ends in `_notify()`:
  `on_page_changed()` runs when the current page changed (synchronously, like AUI's
  `EVT_AUINOTEBOOK_PAGE_CHANGED`; the frame still ignores it while `_bulk`). Focus moving
  into another group's page (`EVT_CHILD_FOCUS`, e.g. a click into its editor) makes it
  current. Selecting moves the keyboard focus to the new page only when the focus was in
  the editor area (or the user clicked a tab).
- **Callbacks** instead of events: `on_page_close(page)` (× or middle click; the frame closes
  it after the mouse event: dirty check, placeholders, docs tab), `on_tab_menu(page)`
  (right click → `tab_ops.show_tab_menu`), `set_drop_target_factory` (files dropped on the
  editor area or a bar).
- **Sashes** (`SASH` = 4 DIP, the chrome colour) are the container's own area: hover sets
  the resize cursor, drag changes the split's ratios (each group keeps `MIN_GROUP` = 120
  DIP).

## `TabBar`

Drawing (`draw(dc)`, also used by the tests on a `MemoryDC`), with the theme colours of
`ui.bottom_tabs.BottomTabs` (the preview bar's tabs; also the Terminal pane's): bar =
`tab_inactive_background`, selected tab = the editor `background`,
text `tab_inactive_foreground` / `tab_active_foreground`, accent = `palette_match` (only on
the active group's selected tab), lines = `popup_border`, font = `ui_face()` 9 pt.

- The tabs **sit on the editor** (the mirror of the bottom tabs that hang from it): a
  `TOP_GAP` above them, the selected tab has rounded top corners, the accent line at its
  top and no line at its bottom — the line along the bar's bottom (the editor's top edge)
  is interrupted under it. Hover = the bar colour lightened 7 %; thin separators between
  two plain tabs.
- Metrics in DIP: padding 12 | text (≤ 240, ellipsized in the middle) | 6 | × 16 | 6; bar
  height = font height + 14. The × is drawn on the selected and the hovered tab (its space
  is reserved on all tabs, so widths don't jump); hovering the × gives it a rounded
  background.
- Titles come from the frame (`_update_tab`: `●`, `· name ·` for the preview tab,
  `(deleted)`, `(changed on disk)`, `(decoding errors)`); `SetPageText` repaints only that bar and only when the
  text changed — typing never repaints a bar (test). Text widths are cached per title.
- **Overflow**: when the tabs don't fit, `‹ ›` appear (scroll by one tab; the mouse wheel
  too) next to the always-present `⌄` (a menu of the group's tabs — AUI's window-list
  button). The selected tab is kept visible after a selection change or resize.
- **Mouse**: left down selects (and focuses) the tab and captures the mouse; moving beyond
  the system drag threshold starts a drag. Release over the × closes; middle up closes;
  right up → tab menu (doesn't select); tooltip = the full path.
- **Drag** (`EditorTabs.drop_target`): over a bar → insert at that index (an accent marker
  in the bar); over a group's editor near an edge (outer 25 %) → a new group on that side
  (translucent hint over that half — a tool window, as AUI did); in the middle of another
  group → append there. Losing the capture cancels. For tests: `bar.press / move / release`
  take client points.

## Session

`capture()` writes one `GroupState` per group with editor tabs (a group holding only the
documentation tab is skipped), `active_group`, `layout` (`LayoutState`: the root split's
orientation + ratios) and the full tree in `misc["tab_layout"]` (`tab_layout.to_json`:
nested `{"orientation", "ratios", "children"}`, a group is its index in `groups`).
`restore()` calls `prepare_groups(count, tree, orientation, ratios)` on an empty editor area
(a damaged tree falls back to one row / column from `layout`), adds each group's
placeholders with `AddPage(..., group=id)`, drops empty groups, shows every group's saved tab
(`select_in_group`) and selects the active group's. Old single-group sessions restore as
before. Parking a workspace keeps its container (groups, splits, sizes) as it is.

## Ctrl+click (`ui/editor/ctrl_click.py`)

One `CtrlClick` per `EditorView` (`view.ctrl_click`), bound to the view's mouse and key
events. It acts only when `editor.ctrl_click` is `"definition"` **and** the window wired
`view.on_goto_definition` (`MainFrame.wire_view`; an unwired view such as a proposal diff tab
keeps Scintilla's Ctrl+click = add caret). The name under the mouse is the character under
the pointer (`CharPositionFromPointClose`), not the nearest boundary; lines over 20 000
bytes are not scanned. The underline is container indicator **8** (registry in
`ui/editor/styling.py`; hidden in the minimap) and clears on Ctrl release, mouse leave, kill
focus and capture loss. Hovering never asks a provider: the lookup runs on mouse release,
through the `lsp.goto_definition` command.

## Sticky scroll (`ui/editor/sticky.py`, `core/sticky_scroll.py`)

The header lines of the scopes around the first visible line stay pinned over the top of an
`EditorView` (settings `editor.sticky_scroll`, `editor.sticky_scroll_max_lines`; command
`view.toggle_sticky_scroll`). One `StickyScroll` per **view** (a tab moved to another window
is a new view and builds its own); `EditorView._sticky` is `None` while the setting is off or
the file is large, so then nothing exists and `_on_update_ui` does one attribute test.

- **Logic** (`core/sticky_scroll.py`, no wx): `pinned_headers(line_under, fold_parent,
  last_child, is_blank, max_lines)`. The panel covers the first `n` rows, so the headers
  wanted are those of the line *under* them; the result is the smallest `n` consistent with
  its own height. Push-out: a scope's header stays while the last line of its block is still
  visible under the panel and goes when it scrolls under it (no animation; recomputed per
  scroll step). A header counts only if `GetLastChild` shows its block really reaches the
  line; blank headers are skipped; more than `max_lines` keeps the innermost. A header
  split over lines (`def f(` / arguments / `) -> None:`) has its fold block start at the
  closing line: `statement_start` maps a header that begins with `)` or `]` to the nearest
  line above with the same indentation, so the first line of the statement is the one shown
  (and it stays while the closing line itself is the line under the panel).
- **Source** = Scintilla fold levels (`GetFoldParent` / `GetLastChild`), so any lexer with
  folding works and one without shows nothing. The top line is
  `DocLineFromVisible(GetFirstVisibleLine())` (wrapped and folded lines handled by Scintilla).
  Fold levels above the top line exist once that text is styled; a jump far down a file
  (scroll bar, Go to Line) reaches our `UPDATEUI` before the paint that would style it, so
  `_pinned` first `Colourise`s up to the rows under the panel when `GetEndStyled()` is behind
  (the work the paint does next anyway). `GetLastChild` styles forward by itself.
- **Panel** (`StickyPanel`): a *sibling* of the view in its parent, raised over it (not a
  child: Scintilla's Direct2D painting draws over its own child windows). The view must not
  draw over it either: `platform.clip_siblings` sets `WS_CLIPSIBLINGS` on the view's native
  window (`wx.CLIP_SIBLINGS` does not reach a Scintilla control). Created lazily with
  the first header, hidden when none. Buffered paint with the editor's fonts (`StyleGet*` per
  style + zoom), the style bytes of each header line (`GetStyledText`), the margins' widths
  (line numbers aligned with the gutter), tab stops and `GetXOffset`; the bottom border is
  `popup_border` (falls back to `indent_guide`, `foreground`) - no theme keys of its own. It
  never takes the focus; a click calls `StickyScroll.activate` (caret to the header, scrolled
  to the top below its parents' rows), the wheel is handed to the view.
- **Updates**: per `EVT_STC_UPDATEUI` (`StickyScroll.on_update_ui`): with a scroll / content
  flag `refresh()` (a few Scintilla calls per scope level; nothing when the top line is 0 and
  nothing is pinned); the panel is rebuilt and repainted only when the pinned line numbers or
  their text/styles changed; an `H_SCROLL` repaints the panel; with lines pinned a caret move
  costs three calls (is the caret under the panel?). Also on `configure` (settings / theme /
  syntax), zoom, view size / move / show. Never any work per keystroke beyond that check.
- **Caret under the panel**: after a caret move (`UPDATEUI` selection / content flag, never
  for a wheel scroll) a caret in the first `n` rows is scrolled out (`_clear_caret`: first
  visible row = caret row - `n`, at most 3 rounds because `n` can change). One place covers
  Page Up, Find Next, Go to Line and Go to Definition.
- Tests: `tests/core/test_sticky_scroll.py` (logic), `tests/ui/test_sticky_scroll.py` (GUI).
