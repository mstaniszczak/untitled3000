# The diff view (0.6.0)

> **Status:** the model (W1), the page (W2), the host (W3) and the review part (threads,
> comments, suggestions, pending review, viewed — W4) are built as described here. Changes to a fixed shape (wire form, protocol, command ids,
> settings, theme keys, context keys) go through the architect first.

One component shows every diff of the editor the way GitHub / GitLab do: the working
changes of a file (index <-> worktree, HEAD <-> index), a commit, a branch compare, and a
pull / merge request's file with its review threads. It replaces the text `diff` tabs; the
text form stays as **Diff as Text** and as the fallback without a web view engine.

## Layers

| Module | Thread | What |
|---|---|---|
| `core/diffdoc.py` (W1) | any | `DiffDocument`: the whole file as rows (context / added / removed in place, old + new numbers, hunk ids), split pairing, gaps, thread anchoring, `to_wire()`. Pure, no wx. |
| `core/intraline.py` (W1) | any | Word / character changes inside a pair of changed lines. Pure. |
| `data/webview/diff/` (W2) | page | `index.html`, `diff.js`, `diff.css`: virtualised rendering (unified / split), selection, gutter `+`, comment blocks, composer, review bar. Plain JS, no build step, no network, CSP of `core.webview.build_csp`. |
| `ui/diffview/` (W3) | GUI | `DiffTab` (a page of `frame.notebook`, like `DocsPage`), sources, syntax style runs, stage / unstage / discard, commands, keys, refresh. |
| `ui/diffview/review.py`, `review_host.py` + `services/forge/*` (W4) | GUI / async | Threads, replies, resolve, suggestions + apply, new comments, pending review, viewed. |

The page is served like a plugin page: `ui.webview.page.WebPage` with
`root = package_data_dir() / "webview" / "diff"`, `entry = "index.html"`, label `diff`
(`core.webview.host_label`) — so it gets the `u3k.js` bridge, the CSP, theme variables and the
keyboard hand-back for free. All diff traffic is `u3k.post(msg)` (page -> host, envelope type
`message`) and `WebPage.send(json)` -> `u3k.onMessage` (host -> page).

## `DiffDocument` (W1, `core/diffdoc.py`)

```python
type RowKind = Literal[" ", "+", "-", "gap"]

@dataclass(frozen=True, slots=True)
class Row:
    kind: RowKind
    old: int | None          # 1-based old line number (None for "+" and "gap")
    new: int | None          # 1-based new line number (None for "-" and "gap")
    text: str                # decoded line, no EOL ("" for "gap")
    hunk: int | None = None  # index into DiffDocument.hunks (None: outside every hunk)
    index: int | None = None # index into the source FileDiff.hunks[hunk].lines (staging)
    no_eol: bool = False     # the line has no newline at the end of its side
    eol_changed: bool = False  # "-"/"+" pair that differs only in "\r" (shown as a marker)
    gap: int = 0             # "gap": number of lines not available (old side count)
    gap_new: int = 0         # "gap": new side count

@dataclass(frozen=True, slots=True)
class DocHunk:
    first: int               # first row (inclusive)
    last: int                # last row (inclusive) — the hunk's own lines, not context around it
    header: str              # "@@ -a,b +c,d @@ section"
    source: int | None       # index into the FileDiff's hunks (None: computed, not stageable)

@dataclass(frozen=True, slots=True)
class DiffDocument:
    rows: tuple[Row, ...]
    hunks: tuple[DocHunk, ...]
    split: tuple[tuple[int, int], ...]   # (left row | -1, right row | -1) per split line
    complete: bool                       # False: has "gap" rows (texts missing / too big)
                                         # or the end is unknown (both texts missing)

    def row_of(self, side: Literal["old", "new"], line: int) -> int | None: ...
    def change_rows(self) -> list[int]: ...       # first row of each change block (next / prev)
    def lines_in(self, rows: Iterable[int]) -> dict[int, frozenset[int]]: ...
        # rows -> {source hunk: line indices} for core.gitdiff.build_patch (only +/- rows of
        # stageable hunks; context rows are ignored)
    def to_wire(self, styles: Mapping[int, StyleRuns] | None = None, *,
                word_diff: bool = True) -> dict: ...   # see "Wire form"

@dataclass(frozen=True, slots=True)
class Anchor:
    row: int                 # row of the (last) line
    start_row: int | None = None  # first row of a range (None: single line)
```

**Builders**

- `from_hunks(old_text: str | None, new_text: str | None, fd: FileDiff, *, max_lines=...)`
  — git's (or the host's) hunks laid over the whole file. Lines outside the hunks are context
  rows with both numbers (numbers advance by the hunks' size changes). **Validation**: every
  context / removed line of a hunk must equal the old text at its number, every context /
  added line the new text; a mismatch (or a missing text, or more than `max_lines` on a side)
  falls back to **hunks only**: the hunks' rows with `gap` rows between / around them. Row
  `hunk` / `index` point into `fd.hunks` so selections map straight to `build_patch`.
- `from_texts(old_text, new_text, *, ignore_whitespace=False, context=None)` — computed with
  `core.line_changes.diff_blocks` (whitespace ignored = blocks over lines with all whitespace
  runs removed; the rows still show the real text). Hunks get `source=None` (not stageable).
  Used for *Ignore whitespace* on every source, for untracked / added files, and for
  sources without git hunks.
- Line splitting follows `core.line_changes.split_lines` (`\n`, `\r\n`, lone `\r` like the
  editor); `text` never carries the EOL. A `-`/`+` pair whose texts differ only in a trailing
  `\r` gets `eol_changed` (the page shows "line ending changed").

**Split pairing**: inside each change block (a run of `-` then `+` rows), removed `i` pairs
with added `i`; the longer side's rest pairs with `-1` (a filler on the other side). Context
rows pair with themselves `(r, r)`. Gap rows `(r, r)`.

**Intraline** (`core/intraline.py`): `changes(a: str, b: str) -> tuple[list[Span], list[Span]]`
for each split pair (also used in unified view). Tokens = identifier runs, number runs, single
punctuation chars, whitespace runs; diff the token lists (`difflib.SequenceMatcher`,
`autojunk=False`), then merge spans separated by ≤ 1 equal whitespace token. When the equal
part is under 40 % of the longer line, return no spans (the whole line is the change —
highlighting everything is noise). Lines over 1000 chars: no spans. **Offsets are UTF-16
code units** (JS string indices) — `Span = (start, length)`.

**Threads** (pure part): `anchor(doc, side, line, start_side=None, start_line=None) -> Anchor
| None` — the row of the last line (+ first row of a range), None when the line is not in
the document (gap / outside). Deciding *whether* an outdated thread still belongs there is
the forge layer's job (W4, as `services/forge/patch.py` does today).

**As built (W1)** — details the shapes above leave open:

- `from_hunks`, `from_texts` and `anchor` are **module-level functions** of
  `core/diffdoc.py` (not class methods). `from_hunks(old_text, new_text, fd, *,
  max_lines=MAX_LINES (50 000), encoding="utf-8")`: `encoding` decodes the hunk lines
  (bytes) and must be the encoding the host decoded the texts with — otherwise they do not
  match and the document is hunks only. A `FileDiff` binary → an empty document.
- **None texts**: in `from_hunks` a side that does not exist in the `FileDiff` (added file:
  old side; deleted file: new side) may be None = empty text; a None for an existing side
  is "missing" → hunks only. In `from_texts` None is always the empty text.
- **Validation** covers more than the hunk lines: the lines between / after the hunks must
  be equal on both sides (old line k = new line k + offset), the remaining line counts after
  the last hunk must agree, and the final-newline state must match (`\ No newline` markers
  vs the texts).
- **Hunks only**: the trailing gap's size comes from whichever text is known (outside the
  hunks both sides have the same number of lines); with both texts missing there is **no
  trailing gap** (its size is unknown) and `complete` is False. A hunks-only document whose
  hunks cover the whole file has no gap rows and is `complete`.
- **Expanding gaps** (patch-only change request diffs): `from_hunks(..., expand=, open_end=)`.
  `Row.gap_key` / `gap_above` / `gap_below` identify a gap (key = index of the host hunk after
  it; `len(fd.hunks)` = end of file); `expand[key] = (from_above, from_below)` lays lines of
  `new_text` (the file at the head) out as `" "` rows with `hunk=None`; `expand_step` turns a
  click into the new pair, `head_matches` validates the fetched file, `lines_after` sizes the
  end. `open_end` adds a gap of size -1 (unknown) after a last hunk that ends in 3 context
  lines. Wire: gap rows' `flags` get `FLAG_GAP_ABOVE` (4) / `FLAG_GAP_BELOW` (8) only with
  `to_wire(expandable=True)` (`Loaded.patch_only`). Page -> host op `expandGap`
  `{row, how: "down"|"up"|"all"}` (versioned, answered with `result`); handled by
  `ReviewController.expand_gap` (file via `ForgeRepo.file_at_head`, kept in
  `ChangeRequestFile.head_file` / `expanded`; permanent refusals in `head_error`). Hunks stay
  separate (their headers remain): the host's hunks decide where GitHub takes comments.
- `Row.hunk` is the index into `DiffDocument.hunks`; a source hunk without lines (malformed)
  gets no `DocHunk`, so use `DocHunk.source` (not `Row.hunk`) for `fd.hunks`.
  `lines_in` returns `{source hunk: frozenset(line indices)}`, sorted, skipping context /
  gap rows, rows of computed hunks and out-of-range rows.
- **Change block** (split pairing, `change_rows`, `eol_changed`, word spans): a maximal run
  of `-`/`+` rows of the same doc hunk, whatever their order; the i-th `-` pairs with the
  i-th `+`.
- `from_texts`: lines are compared with their line-ending kind (CRLF ≠ LF) and the missing
  final newline, like git; with `ignore_whitespace` every whitespace run (incl. the `\r`)
  is removed, so EOL-only changes disappear. Equal rows show the **new** side's text.
  Hunks are formed like git's: `context` lines around each change, changes at most
  `2 * context` lines apart share a hunk; `context=None` shows the whole file and uses 3
  for the hunk ranges; with a `context`, the rest becomes gap rows. Headers `@@ -a,b +c,d @@`
  (no section), `source=None`.
- `anchor`: a range start that is not in the document or lies after the end row is
  dropped (`start_row=None`); `start_side` defaults to `side`.
- `to_wire`: word spans for each split pair of a `-` and a `+` row (not for `eol_changed`
  pairs); `styles` runs are copied as given (`[start, length, style]`, UTF-16).
- **Style runs helper** (for W3): `core/textoffsets.py` — `runs_from_styles(styles)`
  collapses a line's per-byte style numbers into `(byte_start, byte_len, style)` runs;
  `utf8_runs_to_utf16(text, runs)` converts them to UTF-16 `(start, length, style)` for the
  line's `str` (offsets inside a character round down to its start; empty runs dropped).
- Bench: `uv run python bench/diffdoc.py` (5 000 / 50 000 lines). 5 000 lines with a change
  every 50 lines: `from_hunks` ≈ 8 ms, `from_texts` ≈ 10 ms, `to_wire` with word spans
  ≈ 4 ms, 0.52 MB of JSON.
- Page contract: `tests/ui/diffview/test_wire_model.py` (no GUI) runs `to_wire()` of
  documents from every builder through the page's wire-shape check (`test_page_files.py`)
  and, under node, through `model.js` (split pairing, layout, code HTML with UTF-16 spans).
  That check measures span ends in UTF-16 units and accepts `complete: false` without gap
  rows (hunks only, end unknown).

### Wire form (`to_wire`)

Compact, one JSON object; rows are arrays to keep a 5000-line file around 1 MB:

```jsonc
{
  "rows": [
    // [kind, old, new, hunk, flags, text, styleRuns, wordSpans]
    //  kind: " " | "+" | "-" | "gap"; old/new/hunk: int | null
    //  flags: bit 1 no_eol, bit 2 eol_changed
    //  styleRuns: [[start, length, style], ...]  (UTF-16 offsets, style = index into "styles")
    //  wordSpans: [[start, length], ...]         (intraline, UTF-16)
    //  gap rows: ["gap", null, null, null, 0, "", [oldCount, newCount], []]
    [" ", 1, 1, null, 0, "import os", [[0, 6, 5], [6, 3, 0]], []]
  ],
  "hunks": [{"first": 10, "last": 14, "header": "@@ -8,5 +8,6 @@ def f():", "stage": true}],
  "split": [[0, 0], [1, 1], [2, -1], [3, 4]],
  "complete": true
}
```

## Syntax colours (W3, `ui/diffview/styles.py`)

The editor's own lexers and theme colour the page — no second highlighter. One hidden
`wx.stc.StyledTextCtrl` per window (`styles.styler_of(frame)`, a child of the frame, never
shown) is configured through **the same code path an editor view uses**:
`ui.editor.styling.apply_base_style(ctrl, theme, face, size)` + `apply_syntax(ctrl, theme,
syntax)` (`EditorView.configure` calls the same two), with the file's syntax from
`core.syntax.detect_syntax` (and `files.associations`).

A job (`Styler.style(syntax, old, new, done)`) colours both sides one after the other:
`SetText`, `Colourise` in calls of 32 KB, at most **8 ms per event-loop turn** (the next slice
via `Dispatcher.call_later(0, …)`), then one `GetStyledText(0, length)`; its odd bytes are the
style of every UTF-8 byte. On the GUI thread the style table is built from the styles in use
(`StyleGetForeground` / `Background` / `Bold` / `Italic` / `Underline`, `#rrggbb`); a style
equal to `STC_STYLE_DEFAULT` (same colours, no bold / italic / underline) is *plain* and gets
no runs. The per-line runs are made off the GUI thread (`asyncio.to_thread`):
`core.diffview.style_runs_by_line(text, styles, table)` splits the text like `diffdoc` (`\n`,
`\r\n`, lone `\r`), collapses equal styles with a bytes regex and converts each line's byte
runs to UTF-16 (`core.textoffsets.utf8_runs_to_utf16`). `core.diffview.runs_for_rows`: removed
rows take the old text's line, every other row the new text's (context rows show the new
side). Jobs are queued per window (the control holds one text at a time); a cancelled job
(the tab refreshed or closed) is skipped, and one cancelled while it colours releases the
control at its next slice (its scheduled slice is not cancelled, it sees the flag), so the
queue always moves on; a cancelled job never calls its `done`.

The controller starts the job when the document is built and arms a **150 ms** timer
(`controller.STYLE_WAIT`): runs ready before it go into the `init` (`apply_runs` writes row
field 6 of the wire form); otherwise `init` is sent without runs and a `styles` message
(`runs: [[row, runs], …]`) follows. No runs: lines over 2000 characters
(`core.diffview.MAX_STYLED_LINE`), files with more than `diff.max_lines` lines on a side,
binary / empty documents, syntaxes without a lexer (plain text) and **container lexers**
(`STC_LEX_CONTAINER`: their owner styles them in `EVT_STC_STYLENEEDED`, which only an editor
view answers — the hidden control would stay unstyled). All lexers of 0.6.0 are built-in
Scintilla lexers (`ui/editor/lexers.py`); plugins cannot add lexers yet, so every syntax with
a `LexerDef` is coloured, and a future lexer that goes through `apply_syntax` is too. A theme
change re-sends the theme and re-styles the open diff tabs (`DiffTab._on_theme` →
`refresh(reload=False)`).

Measured (Windows 11, a 5000-line Python file with a change every 50 lines): configure 1 ms,
`SetText` 4 ms per side, `Colourise` 24 ms in total (the longest 32 KB call 2.6 ms),
`GetStyledText` 1 ms (GUI thread, in slices); runs per line 38 ms (background); runs → rows
4 ms; `encode_json` of the `init` 7 ms (0.72 MB). Styled in ≈ 80 ms, so the first `init` of
such a file already has its colours.

## Page <-> host protocol

Every message is an object with `op`. Host -> page: `WebPage.send(encode_json(msg))`.
Page -> host: `u3k.post(msg)`. Requests from the page that change something carry `req`
(an integer the page picks); the host always answers `{"op": "result", "req", "ok",
"error"?}` so the page can keep a composer's text after a failure. Unknown ops are ignored
(logged once) on both sides — new ops are additive.

### Host -> page

| op | Fields | Meaning |
|---|---|---|
| `init` | `title`, `source` `{kind, label, detail}`, `file` `{path, oldPath, status, binary, mode?, similarity?, oldSize?, newSize?, tabSize, language}`, `layout` (`"unified"`/`"split"`), `ignoreWhitespace`, `wordDiff`, `caps`, `doc` (wire form), `styles`, `threads`, `orphans`, `review`, `viewed`, `keepPosition`, `version` | Everything the page shows. Sent after `ready` and on every refresh; `version` (int, grows with every new document) is echoed in the page's messages (below); `keepPosition: true` keeps the scroll anchor (top row's old/new number) and the cursor row (also the selection and the open composers whose lines are still there; a draft whose lines are gone is dropped with a notice; a new-comment draft remembers the text of the rows it hangs on and, when that text differs after the refresh, stays where its row numbers are but shows "The lines changed since you started this comment." and a toast - the user decides, it is never moved; a composer that was sending keeps its `req`: the `result` finds it by request id). `oldSize` / `newSize` (bytes, optional): shown for a binary file. |
| `styles` | `styles`, `runs` (`[[row, styleRuns], ...]`) | Syntax runs that arrived after `init`. |
| `threads` | `threads`, `orphans` | Review threads again (after a reply / resolve / reload) — rows unchanged. |
| `review` | `review` | Pending review state changed. |
| `viewed` | `viewed` | |
| `layout` | `layout` | From `diff.toggle_layout`. |
| `nav` | `what`: `change`/`comment`/`hunk`, `dir`: 1 / -1 | From the commands (Alt+F5 …); the page moves its cursor row and scrolls it to the centre; answers `{"op": "status", "text"}` ("Change 3 of 7", "No more comments"). |
| `find` | `action`: `show`/`next`/`prev`/`close` | From `find.show` / `find.next` / `find.prev` while a diff tab is active (Ctrl+F, F3, Shift+F3). The page owns the find bar (`#find`): it searches its model (`DiffModel.findMatches`: substring, rows of both sides, linear, no DOM), wraps the matches of rendered chunks in `<mark class="fm">` when a chunk renders, keeps the query over `init` and layout switches, and moves the cursor to the current match. Gap rows hold no text and are not searched. |
| `reveal` | `side`, `line` | Scroll to a line (opened from a thread in the review pane, from the editor): the cursor goes there, centred. Not in the doc → `{"op": "status", "text": "Line N is not in this diff"}`. |
| `rendered` | `req`, `html` | Answer to `render` (composer preview). |
| `result` | `req`, `ok`, `error`, `cancelled`? | Answer to a request. `cancelled: true` (W3): the user said no to a question (discard) — `ok` is false and the page shows no error. |
| `busy` | `text` / null | A long operation (stage, submit) — the page dims the affected actions. |
| `compose` | — | (W4) Open the comment composer on the selection, else the cursor line — the page's `c` key; from `diff.comment_selection`. |
| `minimap` | `value` | (0.10.0) `diff.minimap` changed: show / hide the strip. The `init` carries it as `minimap`. |
| `annotations` | `version`, `hunks` | (0.9.0) The review assist's merged per-hunk annotations of document `version` (the `init` carries them as `annotations` when they were ready in time) — [review-assist](review-assist.md#messages). |

The host sends `init` only after the bridge's `ready`; when the page loads again (`ready`
once more) it gets the last `init` again with `keepPosition: false` (same `version`). Requests the host does
not know are answered with `ok: false` (`"<op> is not supported here"`); other unknown ops
are logged once and ignored.

`caps` (what the page offers): `{"stage", "unstage", "discard", "lines"` (line-level
staging; false with Ignore whitespace / computed hunks), `"comment"`, `"commentOutsideHunks"`
(GitLab true, GitHub false), `"rangeAcrossHunks"` (false on both), `"suggest"`, `"review"`,
`"resolve"`, `"viewed"`, `"applySuggestion"`, `"openInEditor"}`.

`threads` items:

```jsonc
{
  "id": "PRRT_…", "row": 41, "startRow": 39,      // rows in doc; null: not shown in this diff
  "side": "new", "line": 42, "startLine": 40,
  "outdated": false, "resolved": false, "collapsed": false,   // resolved ones start collapsed
  "canReply": true, "canResolve": true,
  "comments": [{
    "id": "PRRC_…", "author": "alice", "time": "2026-12-01T09:30:00Z", "edited": false,
    "html": "<p>…</p>",                    // host-rendered Markdown, raw HTML escaped
    "body": "…",                           // optional: the Markdown source (Edit starts from it;
                                           // without it Edit starts from the html's text)
    "pending": false, "canEdit": true, "canDelete": true,
    "suggestions": [{"index": 0, "old": ["a = 1"], "new": ["a = 2"], "canApply": true}]
  }]
}
```

`orphans`: threads with `row: null` (outdated beyond this diff, file-level, other version) —
shown in a block above the first row with their original excerpt (`excerpt`: diff text) and
*Open in Review Pane*.

`notice` (W4, optional `init` field): `{"text", "action"?: {"id", "label"}}` — a line in the
head (below the binary / no changes / hunks-only notices) with an optional button that
sends the request `{"op": "action", "req", "id"}` (missing commits: `id: "fetch"`).

`review`: `null` (no review possible) or `{"pending": bool, "count": int, "verdicts":
["comment", "approve", "request_changes"], "provider": "github"|"gitlab"}`.

`viewed`: `null` (not a change request) or `{"value": "viewed"|"unviewed"|"changed",
"local": bool}` (`changed` = GitHub's DISMISSED: viewed, then changed).

### Page -> host

**Document version.** The page adds the shown `init`'s `version` to every message it posts.
Rows, hunks and lines in a message index *that* document; a refresh may already have
replaced it (the host switches its document, the load it was built from and `caps` together
when it sends `init`). The host checks `version` on the messages that name rows / lines —
`stage` / `unstage` / `discard`, `comment`, `cursor`, `selection`, `menu`, `open`
(`controller.VERSIONED_OPS`) — and refuses one for another version: a request gets
`result` `ok: false`, `error: "The diff changed — try again"`, `open` / `menu` that text in
the status bar, `cursor` / `selection` are dropped (after every `init` the host forgets the
cursor and the selection and the page sends both again, with the new version). A message
without `version` is taken as one for the shown document.

| op | Fields | Host does |
|---|---|---|
| `open` | `side`, `line`, `column` | Double-click on a row / `Enter`: the file in the editor at that line (`new` side; an `old`-side line maps through the doc to the nearest new line). Old version of a deleted file: read-only text tab. `column`: 0-based, UTF-16 code units into the row's text (0 from the keyboard). |
| `stage` / `unstage` / `discard` | `req`, `hunk` (doc hunk) or `rows` (every row index of the selection, ascending) or `file: true` (the whole file: the header's buttons — binary, renamed, untracked files) | `DiffDocument.lines_in(rows)` / the hunk's `source` → `core.gitdiff.build_patch` → `GitRepo.apply` (the semantics of `ui/git/bridge.py apply_selection`); `discard` asks first (`git.confirm_discard`). Then a refresh `init` with `keepPosition`. |
| `layout` | `layout` | Remember it (`diff.layout` is the default; the tab keeps its own). |
| `ignoreWhitespace` | `value` | Rebuild with `from_texts(ignore_whitespace=True)` / back. |
| `comment` | `req`, `startRow`, `endRow`, `body`, `mode`: `single`/`review` | New thread (W4: rows → `DiffPosition`, `RangeError` codes as text). `mode: review` comes from *Start a review* (no pending review yet: the host starts one) and *Add review comment*. |
| `reply` | `req`, `thread`, `body`, `mode` | |
| `resolve` | `req`, `thread`, `value` | |
| `edit` / `delete` | `req`, `comment`, `body`? | Delete asks first. |
| `applySuggestion` | `req`, `thread`, `comment`, `index` | Decision (2): PR branch checked out → `LineEdit` into the editor buffer (one undo step); else confirm, then commit through the host's API. |
| `review` | `req`, `action`: `start`/`submit`/`discard`, `verdict`?, `body`? | |
| `viewed` | `req`, `value` (bool) | GitHub: `markFileAsViewed` / `unmarkFileAsViewed`; GitLab: local. |
| `render` | `req`, `body` | Markdown → `rendered` (composer preview). |
| `cursor` | `row` | The cursor row (for commands that act "at the cursor", the status bar). |
| `selection` | `rows` (`[first, last]` or null) | For `diff.stage_selection` & co. from the keyboard / menu. |
| `menu` | `row`, `x`, `y` | Right click: the host shows a native context menu (stage / discard / comment / copy / open). A row outside the selection becomes the cursor first (`cursor` / `selection` are sent before `menu`). `x`, `y`: CSS pixels from the page's top left corner. |
| `copy` | `text` | Copy (the page builds the text without the gutter / markers). The page also puts the text on the clipboard event itself; the host writes it to the clipboard (the same text — harmless when both happen). The selection bar's *Copy* sends only this message. |
| `link` | `url` | A link in a comment (the page prevents the navigation): the review part opens it with `ui.external.open_external` (http / https / mailto only); git diffs have no comment links. |
| `status` | `text` | The answer to `nav` / a failed `reveal`, and the page's own `[` `]` `n` `p` keys ("Change 3 of 7", "No more comments", "No changes"): the status bar. |
| `openThread` | `thread` | *Open in Review Pane* of an orphan thread: the review pane shows that thread. |
| `action` | `req`, `id` | (W4) The `notice` button (`id: "fetch"`: fetch the change request's commits, then refresh). |
| `hunkAction` | `req`, `hunk`, `provider`, `action` | (0.9.0, versioned) A review assist button on a hunk header → the provider that offered it ([review-assist](review-assist.md)). |

## The page (W2)

Files (`src/untitled3000/data/webview/diff/`, plain JS, no build step, classic scripts):

```
minimap.js   the minimap: pure plan / box / scroll maths + the canvas strip (window.DiffMinimap;
             node tests: tests/ui/diffview/test_minimap_js.py)
index.html   the static skeleton: top bar (file, +/- counts, Ignore whitespace, Unified /
             Split, file actions, Viewed), review bar, the scroll area (#head, #vbox),
             the horizontal scroll bars, the toast; <style id="syntax"> for the .sN rules
model.js     pure helpers, no DOM (window.DiffModel; node tests: tests/ui/diffview/
             test_model_js.py): esc, codeHtml (style runs + word spans), cols, Layout
             (unified / split lines <-> rows), rowOfNumber, Heights (chunk index),
             changeStarts / navIndex, commentable / commentRange, suggestionLines,
             linesText, relTime, styleSheet
diff.js      the page: messages, virtualisation, rendering, mouse / keyboard, composers,
             review bar; window.diffview.stats() for tests and debugging
diff.css     layout and colours (CSS variables only, see Theme keys)
```

- **Lines**: unified = one line per row; split = one line per `doc.split` pair (the page
  pairs the rows itself, like `core/diffdoc.py`, when `split` is missing or invalid). A
  line has a fixed height (`--row-h`, measured from the mono font: 1.25 × the text height),
  **no wrapping**. Gutters: old number, new number, the `+` comment button, the marker (`+`
  / `-` / `~` for eol_changed) in unified; number, `+`, marker per side in split. Notes
  after the text: "line ending changed" (flag 2), "no newline" (flag 1). A line over 20 000
  characters is cut in the DOM (`…`, the count in its title).
- **Horizontal scrolling**: the code cells clip (`overflow: hidden`) and their text is
  moved by `--sx-u` (unified) / `--sx-l` / `--sx-r` (split sides); one scroll bar per code
  column below the scroll area, sized from the widest line of that side (`cols` × the
  character width). Shift + wheel / a horizontal wheel over a side scrolls that side.
  Vertical scrolling is shared.
- **Virtualisation**: lines in chunks of 100; a chunk = its lines + the blocks attached to
  them (hunk bars *before* a hunk's first line; threads, then new-comment composers
  *after* their line), in normal flow, absolutely positioned at its offset from
  `DiffModel.Heights` (prefix sums; a chunk's height is estimated — lines × `--row-h` +
  block estimates — until rendered, then measured, re-measured by a `ResizeObserver`).
  Only the chunks within the viewport ± one screen are in the DOM (≈ 100–300 lines). A
  height change above the view keeps the view's top chunk where it was. A block change
  (thread, composer, review state) re-renders only the chunks whose block signature
  changed. The scroll handler updates on the next animation frame or after 60 ms,
  whichever comes first (an occluded web view may not run frames). Headless Edge: 5000 and
  50 000 rows both keep ~100 lines in the DOM; 50 000 rows ≈ 1 M px of height.
- **Text**: built as escaped HTML strings (`DiffModel.esc` / `codeHtml`), style runs →
  `<span class="sN">`, word spans → class `w` (a segment inside both gets `class="sN w"`,
  adjacent equal segments merge), `tab-size` from `file.tabSize`. `innerHTML` is only set
  from strings the page built (the chunks, `#head`, the selection bar); the only host HTML
  inside them is a comment's `html` and the `rendered` preview. Style rules are generated
  from `styles` and accept only `#hex` / `rgb()` / `rgba()` colours.
- **Cursor and selection**: a click in the code column = cursor (`cursor`; in split the
  row of the clicked side); a click in the gutter selects that line, Shift+click / a
  gutter drag extends it (`selection`). In split the selection belongs to the side it
  started on: `rows` are that side's rows (fillers skipped), so a selection on the old side
  of a change pair never includes the new side's rows. With a selection a floating bar
  shows *Comment* (when the range can be commented), *Stage / Unstage / Discard lines*
  (with `caps.lines` and a change row of a stageable hunk in it) and *Copy*. Text
  selection in the code column is native; in split it stays on one side (the other side
  is made unselectable on mouse down). Ctrl+C: the selected code text without gutters /
  notes, else the selected rows' text.
- **Comment ranges**: `+` appears on hover where a row can be commented (`caps.comment`;
  inside a hunk unless `commentOutsideHunks`); a drag on `+` extends over commentable
  lines of the same side, stopping at a hunk boundary unless `rangeAcrossHunks`.
- **Keyboard** (when the page has focus, not in a text field): Up / Down / PgUp / PgDn /
  Home / End move the cursor; Shift extends the selection; `Enter` = `open`; `Escape`
  clears the selection; `c` = comment on the selection (else the cursor line); `s` / `u` /
  `x` = stage / unstage / discard the selection, without one the hunk at the cursor (the
  host asks before discarding); `[` `]` prev / next change, `n` / `p` next / prev comment
  (answered with `status` like `nav`); `v` toggles Viewed. Keys the page does not handle
  go back to the editor (`u3k.js` hand-back).
- **Minimap** (`minimap.js`, 0.10.0): one `<canvas>` (`#mm-cv`) in a strip (`#mm`, 56 px) to the
  right of `#scroller` (both in `#area`), plus `#mm-box` for the visible part. The strip is
  the whole scrolled content (head + lines) scaled to its height. A line sits at its share of
  its chunk's height (`DiffModel.Heights`; lines folded away take no room), so a thread or a
  hunk bar stretches its chunk, not a single line. `DiffMinimap.plan(...)` (pure, node-tested
  in `test_minimap_js.py`) returns the runs (`REMOVED` = 1 / `ADDED` = 2 bits of
  `kind(line)`: split pairs have both, drawn on the left / right half; unified: full width)
  and the marks (`bar` lane at the left edge, `sign` lane at the right edge, merged per kind),
  at least 1 px each. Colours: the added / removed *word* colours (`--dv-added-word`,
  `--dv-removed-word`), marks `--dv-warning` (uncovered), `--dv-muted` (stale), `--dv-error` /
  `--dv-warning` / `--dv-accent` (diagnostics). Marks come from `S.ann[hunk].marks` per row
  (`mmPrepare`, sorted by first line: no 50k x 2000 scan). **Redraw** is debounced (120 ms)
  and asked by `rebuild` (document, layout, folds, annotations), `relayout` (measured
  heights), resize and theme — never by a scroll, which only moves the box
  (`boxOf`, rAF). Pointer down / move on the strip -> `scrollFor` (box centred on the pointer,
  pointer capture), wheel -> `scrollTop += deltaY`; the strip takes no focus (`aria-hidden`,
  `preventDefault` on pointer down). Shown only when `scrollHeight > clientHeight` and the
  setting is on (`needed`); showing / hiding changes the scroller's width, so the page runs
  `update()` + `syncHbars()` and the find bar moves left (`html.mm-on`). Setting
  `diff.minimap` (default true): `init.minimap` and the host op `minimap` `{value}` (sent by
  `DiffTab._on_settings`, live). One diff page shows one file, so there are no file
  boundaries to draw. `diffview.stats().minimap` = `{on, shown, height, width}`.
- **Comments**: thread blocks after their last line (`row`, on `side` in split): outdated /
  resolved badges, `Line N` / `Lines A–B` (+ "(old)"), per comment the author, the
  relative time (absolute in `title`), `edited`, a *Pending* badge, the host's HTML,
  suggestions as `-` / `+` lines with **Apply** (`canApply` and `caps.applySuggestion`),
  *Edit* / *Delete* (`canEdit` / `canDelete`), *Reply…* (`canReply`), *Resolve /
  Unresolve conversation* (`canResolve` and `caps.resolve`). Collapsed threads
  (`collapsed`; the user's toggle wins until the next `init`) show only the head with the
  first author. Links in comment HTML → `link`. Orphans: a block at the top with each
  thread's `excerpt` and *Open in Review Pane* (`openThread`).
- **Composers** (a new comment under its last line; reply / edit inside the thread):
  *Write* / *Preview* (`render` → `rendered`), *Insert suggestion* (new side only: a
  suggestion block with the range's context + added lines; for a reply the thread's
  lines), *Cancel*, and: new comment → *Add single comment* (primary) + *Start a review*
  (`caps.review` and a `review` object); with a pending review → *Add single comment* +
  *Add review comment* (primary); reply → *Reply* (or the pending pair); edit → *Update
  comment*. Ctrl+Enter = the primary button. While a request runs its buttons are
  disabled; `result` with `ok: false` keeps the text and shows the error under it; `ok`
  closes the composer. An empty body is not sent.
- **Top bars**: status badge, path (`oldPath → path` when renamed), source label,
  similarity / mode, +N −M counts, *Ignore whitespace* (`ignoreWhitespace`), the layout
  switch (`layout`; a host `layout` is not echoed), *Stage / Unstage / Discard file* per
  `caps` (`file: true`), *Viewed* (a `viewed` request, shown at once, reverted on
  failure; "changed" = unchecked with a hint). The review bar (only with `review`): the
  pending count, *Submit review…* / *Review changes…* (a panel: body, the verdicts of
  `review.verdicts` → `review` `submit`), *Discard review* (`review` `discard`). `busy`
  shows its text and dims every action button. A failed request without a composer shows
  a toast for 6 s.
- **Head notices**: "Binary file (sizes)", "No changes" (no rows), "Only the changed parts
  are shown…" (`complete: false`).
- **State**: `u3k.setState` is not used (the host owns restore) — the page reports
  `cursor`; on `init` with `keepPosition` it keeps its own position by line numbers.

## Host (W3, `ui/diffview/`)

```
ui/diffview/__init__.py    enabled(app), tabs / active_tab / has_focus (context key diff_focus),
                           open_source (one tab per source key), open_git, the text fallback,
                           file_saved (MainFrame.save_view) — imported at startup, small
ui/diffview/sources.py     DiffSource protocol + Loaded; the git sources (no wx)
ui/diffview/controller.py  DiffController: protocol, loading, staging, refresh; DiffHost (no wx)
ui/diffview/tab.py         DiffTab(wx.Panel): WebPage + controller, the DiffHost of the window
ui/diffview/styles.py      Styler: syntax runs from the editor's lexers
ui/commands/diff_cmds.py   the diff.* commands
core/diffview.py           pure rules: titles, open line, selections, runs, theme variables
```

**`DiffTab`** — a page of `frame.notebook` like `DocsPage`: not an `EditorPage`, so the
session (`workspace.capture`), tab operations (`tab_ops.close_pages`), lazy tabs and
`active_view()` (None while it is active) leave it alone; the tab bar's ×, middle click and
*File: Close* (`file.close` closes any non-editor page now) close it. **Not restored with the
session** in 0.6.0. It holds `WebPage(root=package_data_dir()/"webview"/"diff",
entry="index.html", label="diff", key_frame=…)`, built at once, and a `DiffController`.
Title **`DIFF: <name>`** + the source's suffix (`(staged)`, `(abc1234)`, `(main…feature)`;
W4: `(#12)` / `(!12)`), tooltip `<source label>\n<path>` (`SetPageToolTip`). One tab per
`source.key` (`(kind, repo root, path, …)`): `open_source` selects the existing tab,
reveals the requested line and refreshes it. Page messages (`message` envelopes) are handled
via `Dispatcher.post`, after the web view's callback returns — the discard question and the
native menu are modal. `theme_payload(app)` = the plugin pages' `u3k.theme` +
`diff_theme_vars` (below); `ext.on_theme` re-sends it.

**`DiffController`** (no wx; tests drive it with a fake page and host) talks to the window
through `DiffHost`: `run(coro, on_done, on_error, write=)` (reads: `run_async` on the
`AsyncRuntime`; writes: `GitBridge.run` → status refresh + file watcher poll), `later`
(Dispatcher timers), `setting`, `syntax_of`, `encoding_of` (the open tab's encoding),
`confirm` (`ui/git/dialogs.confirm`), `status`, `copy` (`WxClipboard.set_text`),
`open_file` (`frame.open_at`, 1-based line, UTF-8 column), `open_text`
(`GitBridge.open_text_tab`, read-only), `popup_menu` (CSS px → `FromDIP`), `style`,
`title_changed`. Hooks for W4 (no rework of the git part): `controller.ops[op] = handler`
(extra page ops — `comment`, `reply`, `resolve`, `edit`, `delete`, `applySuggestion`,
`review`, `viewed`, `render`, `openThread`), `controller.init_extras` (callables returning
extra `init` fields: `threads`, `orphans`, `review`, `viewed`, and `caps` overrides merged into
`caps`), `controller.menu_extras` (context menu entries for the selected rows),
`controller.text_view` (*Diff as Text* of the source); an extra op replaces a built-in one
of the same name (`link`). A `ChangeRequestFile` source implements `DiffSource` (see
"Review").

**Loading.** `refresh(keep, reload)` (one in flight; a second call while loading re-runs
once with the newer state): `source.load(encoding=, fallback=files.fallback_encoding)` and
`build()` in the background — binary → empty document; *Ignore whitespace* →
`from_texts(ignore_whitespace=True)` with `without_staging` and `caps.lines = false`; a
computed source (untracked) → `from_texts`; no `FileDiff` → empty document ("No changes");
else `from_hunks(..., max_lines=diff.max_lines, encoding=loaded.encoding)`, `without_staging`
when `caps.lines` is false — then `to_wire(word_diff=diff.word_diff)`; syntax runs (above);
`init` (`file` + `tabSize` (`editor.tab_size` of the syntax) and `language` (syntax id);
`source.detail` = the loaded detail (commit subject, merge base) or the path; `threads` /
`orphans` `[]`, `review` / `viewed` null for git sources). `keepPosition` is true for every
`init` after the first.

**The shown state.** `build()` returns `Built(doc, wire, caps, loaded)`; the controller's
`doc`, `loaded` and `caps` are what the page shows and switch together in `_send_init`
(`version` + 1; `cursor` / `selection` forgotten until the page reports them for it).
`latest` is the newest load (the base of `refresh(reload=False)`), which may wait for
styling or be overtaken by a newer refresh before it is shown. Staging, *Open in Editor*,
the menu and the review ops read only the shown state.

**Sources** (`sources.py`; each `load()` returns `Loaded(old_text, new_text, fd, encoding,
file, caps, computed, detail, extra)`; `extra`: the source's own state of that load (W4:
its `ReviewData`); `patch_text()` = the unified diff text; `apply(op, selection |
None, fd)` stages; `worktree_path()` = the file to open / follow; `live` = follows the
repository and saves). git diffs use `--no-color --no-ext-diff --no-textconv --no-relative
--src-prefix=a/ --dst-prefix=b/ -U3 --no-renames` and `:(literal)` pathspecs.

| Source | Old ↔ new | `caps` | Notes |
|---|---|---|---|
| `WorkingChanges(repo, path)` | `show(":path")` ↔ the file on disk; `git diff` | stage, discard, lines, openInEditor | file deleted on disk: all `-`, *Open* shows the old text |
| `StagedChanges(repo, path)` | `show("HEAD:path")` ↔ `show(":path")`; `git diff --cached` | unstage, lines | title `(staged)` |
| `Untracked(repo, path)` | `""` ↔ the file (`from_texts`, status `"?"`) | stage, discard (whole file: `git add` / delete, asks "DELETE …") | binary (`looks_binary`): sizes only; once tracked it shows its working changes ("No changes") |
| `CommitFile(repo, oid, path)` | first parent ↔ commit (`rev-list --parents`; root commit: `diff-tree -p --root`, empty old side) | openInEditor | title `(abc1234)`, detail `Commit abc1234: subject`; read-only |
| `Compare(repo, base, head, path, head_label)` | `merge-base(base, head)` ↔ `head` (unrelated: `base`) | openInEditor | title `(base…head_label)`, detail with the merge base; read-only |

**Encoding**: one encoding for both sides (`decode_pair`): the open tab's
(`view.buffer.fmt.encoding`), else what `core.textfile.decode_bytes` detects for the new side
(the old side when there is no new one) with `files.fallback_encoding`. A UTF-8 BOM stays in
the text (U+FEFF) because git's hunk lines carry it too. **Binary**, **rename / copy**
(only from forge sources: git sources run with `--no-renames`) and **mode changes**
(`stageable(fd)` false): `caps.lines` false, hunks not stageable — whole-file actions only;
`file.mode` = `"100644 → 100755"`, `oldSize` / `newSize` for binary files.

**Staging** (`stage` / `unstage` / `discard` requests, the commands, the menu):
`file: true` → `source.apply(op, None)` (`repo.stage` / `unstage` / `discard`, untracked:
`discard(untracked=True)`); `hunk` → `{doc.hunks[h].source: None}`; `rows` →
`doc.lines_in(rows)` (needs `caps.lines`) — then `build_patch(fd, selection, reverse=op !=
"stage")` and `repo.apply(patch, cached=op != "discard")`, the semantics of
`GitBridge.apply_selection`. Refused when the op is not in `caps`, nothing stageable is
selected, another operation runs, or the request names an older document's rows
(`version`, see the protocol: "The diff changed — try again") — `result` with the reason.
The patch is always built from the `fd` of the load the shown document was built from
(`Built.loaded`), never from a newer load that has no `init` yet. `discard` asks first
(`core.diffview.discard_question`; No → `result` `cancelled`). While it runs: `busy`
`"Staging…"` / null. Then `result` ok, the status message ("Staged lines in a.txt") and a
refresh with `keepPosition`. The commands act on the page's last `selection`
(`[first, last]` → every row in between), else the hunk at the `cursor` row.

**Other page messages.** `open` → `open_in_editor(side, line, column)`: the new side's line
(`core.diffview.open_line` maps an old-side line: its context row's new number, the paired
added line of its change block, else the next new line), the UTF-16 column converted to a
UTF-8 column (`utf16_to_utf8_column`); without a new side (deleted file) or without
`caps.openInEditor` a read-only text tab `<name> (old)` / `(new)` at the line. Commit and
compare diffs open the working-tree file at the new side's line (it may have moved since).
`layout` / `ignoreWhitespace` → kept per tab (rebuild without reloading). `cursor`,
`selection` → kept. `menu` → native menu at (x, y): *Stage / Unstage / Discard Selected
Lines* or *… Hunk* (per `caps`, disabled when nothing stageable), W4's entries, *Open in
Editor*, *Copy* (the rows' text). `copy` → the clipboard. `status` → the status bar. `link`
→ nothing (the `WebPage` navigation rules open links).

**Refresh**: `RepoHub` listeners (`RepoState.version` changed) and `diffview.file_saved`
(every window's diff tabs of that file) call `schedule_refresh()` — 300 ms debounce
(`controller.REFRESH_DELAY`), live sources only (working / staged / untracked). A file that
is no longer changed shows "No changes"; the tab stays.

**Entry points**: `git.diff_file` (the caret's line is revealed when it is in the diff) /
`git.diff_file_staged` → `GitBridge.diff_file` → `open_diff` → `diffview.open_git`; the
Changes pane's Enter / double-click on a **file** (`GitPane.activate(item, diff=True)`; hunks
and lines still open the file, conflicted files too) and its *Diff* button / *Open Diff*;
`diff.compare_with_branch` (the quick panel of branches like *Switch Branch*, base = the
picked branch, head = `HEAD` named after the current branch); `diff.show_commit_file` (the
blame line at the caret: the cached inline blame of the text version or `blame --contents
-`; uncommitted lines → a status message; `CommitFile(oid, blame filename)` revealing the
commit's line). The review pane's file list is W4's. Without the diff view
(`diffview.enabled`: `diff.web_view` and `webview_available()`) every entry point opens the
text form instead: `GitBridge.open_text_diff` for working / staged / untracked,
`source.patch_text()` in a `diff`-syntax text tab for the others.

## Review (W4, `ui/diffview/review.py`, `review_host.py`)

```
ui/diffview/review.py       ChangeRequestFile (DiffSource), ReviewController, ReviewHost,
                            comment_html, place / excerpt / comment_range (pure) — no wx
ui/diffview/review_host.py  TabReviewHost (the window side), attach_review, viewed_store
```

**Entry points.** The review pane's *Files changed* → *diff* calls `ForgeBridge.show_diff(cr,
f)` → `diffview.open_change_request(frame, fs, cr, f)` → `open_source` with a
`ChangeRequestFile` (one tab per `key = ("pr", root, provider, host, project, number,
path)`; opening it again refreshes it to the newest head). Without the diff view
(`diffview.enabled` false) `show_diff` falls back to `show_patch` (the text tab with
`PatchTab`). `DiffTab.__init__` attaches the review side for `source.kind == "pr"`
(`review_host.attach_review` → `review.attach(controller, TabReviewHost(tab, fs))`, `fs` =
`app.forge.state_for(tab.state)`) and listens to `app.forge.listeners`. *Diff as Text*
(`controller.text_view`) → `ForgeBridge.show_patch(cr, file, threads=…)`: today's text
tab with its comments. **Code Review: Refresh** (`ForgeBridge.refresh`) also refreshes the
window's pull / merge request diff tabs (to the newest head).

**`ChangeRequestFile`** (`kind = "pr"`, `live = False`): `suffix()` = `cr.ref` (title
`DIFF: app.py (#12)` / `(!12)`), `label()` = `Pull request #12: title`, `worktree_path()` =
the working-tree file, `patch_text()` = `services.forge.patch.patch_text([file])`,
`apply()` raises (read-only). `load()` — one coroutine:

1. after the first load: `repo.recheck(cr)` and, when its base or head commit is another
   one, `repo.files(cr)` again (the newest head; the file by path or old path; gone → an
   error in the status bar); `fetch_first` (the *Fetch* action) runs
   `repo.fetch_change_request(cr)` first. Then the texts (2, 3) and the review state (4)
   are read **side by side** (`provider.together`): each is one or more git / CLI processes,
   inside WSL about a second each;
2. `repo.merge_base(cr)` — GitHub: `git merge-base base_sha head_sha` (`cr.base_sha` is the
   base branch tip); GitLab: `diff_refs.base_sha`; None when a commit is not local → both
   texts None → `from_hunks` falls back to **hunks only** (`data.missing`); added files get
   `""` as the old text, deleted ones as the new text;
3. texts: old = `show(merge_base, old_path or path)`, new = `show(head_sha, path)`, decoded
   with `decode_pair`; `fd = file.diff()` (the host's hunks); no patch (too large) and not
   binary → `computed` (`from_texts`), detail says so;
4. the review state: `review_state(cr)` = the file's threads (`path` or `old_path`) and the
   pending review (open ones), `viewed_files(cr)[path]` (None when the host fails / has none
   → no checkbox), `commented_lines` (GitLab threads of other versions), every comment body rendered (`comment_html`, worker thread) → `source.data: ReviewData` (the newest)
   and `Loaded.extra`. `ReviewController.data` is the **shown** load's `extra`: its rows,
   `file.hunks()` and head belong together (a comment during a refresh is placed — and
   checked against the head — on the diff the user sees).

`caps`: `comment` (open and a host diff), `commentOutsideHunks` (`repo.comments_outside_diff`
— GitLab), `rangeAcrossHunks` false, `suggest` / `review` / `applySuggestion` (open),
`resolve`, `viewed` (a state was read), `openInEditor` (the file exists here); no staging.

**`init` fields** (`ReviewController.init_fields`, an `init_extras` entry):

- `threads` / `orphans` — `place(doc, thread, head_sha, texts)`: `line` (else
  `original_line`, the start likewise) → `diffdoc.anchor(doc, side, line, start_side,
  start_line)`; kept only when the row still shows the commented line, the rules of
  `services.forge.patch.place_threads`: GitHub — the last line of `diff_hunk` equals the
  row's text; GitLab — `texts[id]` (another version) equals it, or the position's
  `head_sha` is the shown head; a missing commit / another version without text /
  outdated without a position → orphan. Orphans carry `excerpt` (the last 6 lines of
  `diff_hunk`, or GitLab's commented line with a `+` / `-`). Thread items as in the
  protocol: `canReply` = `viewer_can_reply` and open; `canResolve` = `resolvable` and
  `viewer_can_resolve`; `collapsed` = resolved. Comments: `html` from `comment_html`
  (`RenderOptions(untrusted=True)`: raw HTML escaped, links only http / https / mailto, no
  images — **every** comment and preview HTML goes through it), `body`, `time` (ISO, `Z`),
  `pending`, `canEdit` / `canDelete`; suggestions: `old` = the new text's lines of
  `suggestion_range` (placed new-side threads), `new` = `suggestion_lines`, `canApply` =
  open, placed, new side, not outdated, not GitLab-`applied`.
- `review`: null unless open; `verdicts` without `request_changes` where the API has none
  (`repo.can_request_changes`: GitLab).
- `viewed`: `{value, local: repo.viewed_local}` or null.
- `notice` (missing commits): `{"text", "action": {"id": "fetch", "label": "Fetch Commits"}}`.

**Ops** (`controller.ops`; every `req` gets one `result`; failures as readable text via
`ui.forge.model.classify_error`; after each change the threads are read again —
`reload_threads` → `threads` + `review` — and `ReviewHost.forge_changed(cr)` reloads the
window's forge state when it is the checked-out change request, for the editor's
annotations):

| op | What |
|---|---|
| `comment` | `comment_range(doc, file.hunks(), startRow, endRow, outside=…)`: each row → the host's diff line (`find_diff_line` on its side; GitLab: an unchanged line outside the hunks → a context line with both numbers); none → `RangeError("not_in_diff")`, rows of two hunks → `crosses_hunks` ("Cannot comment here: …"); a suggestion on an old-side end is refused; `position_from_diff(cr, file, end, start)`; then on the loop `recheck(cr)` — a moved head → nothing posted, an error, and a refresh with `keepPosition`; `mode: "review"` → `pending_review or start_review`; `add_comment` |
| `reply` / `resolve` / `edit` / `delete` | `reply(…, review=…)`, `set_resolved`, `edit_comment`, `delete_comment` (asks first: No → `cancelled`); own comments only |
| `applySuggestion` | on the loop `checked_out(cr)` (HEAD = head, or the source branch containing it). **Checked out**: `suggestion_edit(cr, thread, comment, index, text=buffer)` → `LineEdit` (not exact → asked), `ReviewHost.apply_local` (opens the file, checks the buffer did not change, `ForgeBridge.apply_edit` = one undo step, `remap`). **Not checked out**: a confirmation naming the branch (`fork:branch`) and the commit message `Apply suggestion from <author>` → `repo.commit_suggestion(…)` → status `Committed the suggestion to <branch> (abc1234)` and a refresh to the new head |
| `review` | `start` (`start_review`), `submit` (verdict in `review.verdicts`; without pending comments a text is needed except for approve; warnings in the status), `discard` (asks first) |
| `viewed` | `repo.set_viewed(cr, path, value)` → `viewed` message; the command `diff.toggle_viewed` sends the new state first and reverts it on failure |
| `render` | `comment_html` in a worker → `rendered` + `result` |
| `openThread` | `ReviewHost.open_thread`: the review pane shows the change request (status: the thread's label) |
| `link` | `ReviewHost.open_link` → `ui.external.open_external` (http / https / mailto only). An extra op replaces the controller's built-in `link` (which ignored it) |
| `action` | `id: "fetch"` → `source.fetch_first`, refresh with `keepPosition` |

Context menu (`menu_extras`): *Comment…*, *Mark as Viewed* / *Unmark Viewed*, *Fetch
Commits* (missing commits), *Revoke My Approval* (GitLab, open).

**Refresh.** The tab listens to `app.forge.listeners`: when the repository's forge state
finished a load after the threads were last read (`fs.last_load > synced_at`), the threads
are read again (`recheck` + `review_state`); a newer head than the shown one is
mentioned once: `#12 has new commits: this diff is older (Diff: Refresh updates it)`. The
diff itself moves to a new head on *Diff: Refresh*, *Code Review: Refresh*, opening it
again from the pane, after *Fetch* and after committing a suggestion.

**`ReviewHost`** (`TabReviewHost`): `forge_run` = `ForgeHub.run(fs, coro, reload=False)`,
`forge_changed`, `open_thread` (`ForgeBridge.show_pane(select=cr)`), `open_link`,
`buffer_text` (the open tab's text), `apply_local`, `show_text` (`ForgeBridge.show_patch`).
GitLab's viewed marks: `repo.viewed_store` = the per-project store
`app.plugins.storages.project_store("u3k-forge", repository root)` (with the project's
session data, outside the folder; `-` is not allowed in plugin names, so no plugin shares
it), key `viewed:gitlab:<host>:<project>:<iid>` → `{path: patch hash}`.

**Commands** (`diff_cmds.py`, no default keys — the page's `c` / `v` exist):
`diff.comment_selection` (enabled with a review diff whose `caps.comment`; sends `compose`)
and `diff.toggle_viewed` (enabled with a viewed state; checked when viewed).
`diff.next_comment` / `diff.prev_comment` work on the threads as for any diff (`nav`).

## Row operations (restore; the extension point for sources that edit the buffer)

Staging hands a source git hunk indexes; a *row operation* hands it the **document's rows**
and lets it change the file's **editor buffer** instead. Built for local history
(`restore`); the agent review's "checkpoint ↔ current" source (Accept / Revert per hunk)
uses the same path.

Flow: page `{op, req, hunk | rows, version}` (versioned) → `DiffController.apply_rows(op,
rows=, hunk=, req=)` (checks `caps[op]`, not busy, at least one `+` / `-` row; a hunk
becomes `core.hunk_restore.hunk_rows`) → `source.apply_rows(op, doc, loaded, rows)` on the
async runtime, `rows` = the change rows, ascending → returns `sources.BufferEdit(path, text,
base, message)` (the file's whole new text; `base` = the text it was computed from) →
`DiffHost.apply_buffer(edit, on_done, on_error)` **on the GUI thread**
(`buffer_op.apply_buffer_edit`: opens the file unfocused when needed, refuses a preview and a
buffer that differs from `base` apart from line-ending kind, `replace_all_text` = one undo
step, no disk write; a 15 s timeout covers a failed open) → status message, `sync_buffer()`
of the source if it has one (GUI thread), `refresh(keep=True)`. Exactly one `result`.

**State-only results.** `BufferEdit.text = None` means "no buffer change": the host neither
opens the file nor checks `base`; the controller only syncs the source, shows `message` and
reloads. For a source whose verb changes its own state (accepting an agent's change just
marks it accepted). **Names:** the controller looks a page op up as
`self.ops.get(op) or self._handlers.get(op)`, so a `ReviewController`-style extra op with
the same name *shadows* the generic row handler — a source's own ops must not reuse a
`ROW_OPS` name.

A second source implements, besides `DiffSource`: `async apply_rows(op, doc, loaded,
rows) -> BufferEdit` (raise `ValueError` with a readable text), optionally `sync_buffer()`,
and returns `caps(restore=True, ...)` from `load` (`sources.RowSource` documents the
shape). The pure part is `core/hunk_restore.restore_rows(old, new, doc, rows)` for computed
documents (`from_texts`; reverts the rows into the new side). A new verb (accept / revert)
is added to `core.diffview.ROW_OPS` (menu verb, busy text, past tense), to
`sources.CAP_NAMES`, and gets a page button (`diff.js`: `hunkHtml`, `placeSelbar`,
`action`); the controller's handler, versioning, menu entry and `apply_selection` follow
from `ROW_OPS`. The page shows *Restore hunk* on every hunk bar and *Restore lines* in the
selection bar when `caps.restore`; the context menu has *Restore Hunk / Selected Lines*.
The agent review adds `keep` (*Accept hunk / lines*) and `undo` (*Revert hunk / lines*),
`ui/diffview/agent.py` ([agent changes](agent-changes.md#the-diff-source-uidiffviewagentpy-kind-agent)).

## Commands, keys, settings, context, theme

Commands (`ui/commands/diff_cmds.py`, `area.verb_object`, titles under **Diff:**, enabled while
a diff tab is active unless noted): `diff.toggle_layout` (`layout` arg; checked = split),
`diff.toggle_ignore_whitespace` (checked), `diff.next_change`, `diff.prev_change`,
`diff.next_comment`, `diff.prev_comment` (send `nav`), `diff.stage_selection`,
`diff.unstage_selection`, `diff.discard_selection` (enabled by `caps`), `diff.open_in_editor`,
`diff.as_text` (the current diff as a text tab — today's view), `diff.refresh`,
`diff.compare_with_branch` (an editor tab or a diff tab; `branch` arg skips the picker),
`diff.show_commit_file` (an editor tab of a repository file), `diff.comment_selection`
and `diff.toggle_viewed` (W4: a pull / merge request diff). `git.diff_file`,
`git.diff_file_staged` keep their ids and open a DiffTab.

Keys (`default_keymap.jsonc`, `when: "diff_focus"`, after the git keys so they win): Alt+F5 /
Alt+Shift+F5 next / prev change, Ctrl+K Ctrl+S / Ctrl+K Ctrl+Shift+S / Ctrl+K Ctrl+Z stage /
unstage / discard selection (the hunk at the cursor without a selection), F12 open in
editor. All of them are editor keys the page hands back (F-keys, the Ctrl+K chord:
`core.webview.page_owns_key` is false; on Windows `u3k.js` forwards them, on Linux / macOS
the window's key hook sees them first). **No Ctrl+Alt+letter** (AltGr on Polish keyboards: a
handed-back binding would eat "ń" typed into a comment) — next / previous comment have no
default key (`n` / `p` inside the page). The page's own single-letter keys are page-local.

Context key (`ui/context_keys.py`): `diff_focus` — the active tab is a diff tab and its page
has the keyboard focus (`WebPage.has_focus(FindFocus())`: the web view, or no wx focus
while `page_focused`).

Settings (`default_settings.jsonc`, with `// description`): `diff.web_view` (true),
`diff.layout` (`"unified"`; `settings_check` choices `unified` / `split`),
`diff.ignore_whitespace` (false), `diff.word_diff` (true), `diff.minimap` (true — the strip at
the page's right edge), `diff.max_lines` (50000 — per
side; beyond: hunks only and no syntax colours).

Theme keys (both bundled themes; a contract like every theme key): `diff_added_background`,
`diff_removed_background`, `diff_added_word`, `diff_removed_word`, `diff_filler`,
`diff_hunk_background`; optional `diff_added_gutter`, `diff_removed_gutter`,
`diff_selection`. `core.diffview.diff_theme_vars(theme.ui, theme.dark)` turns them into the
`--diff-*` variables, added to the `--u3k-*` ones in the page's `u3k.theme`
(`ui/diffview/tab.theme_payload`). A theme without a key gets an opaque colour blended over
`background`: `git_added` / `git_deleted` at 15 % (rows) and 35 % (words), `foreground` at 5 %
(filler), `palette_match` at 10 % (hunks); the optional ones are sent only when set (the page
derives them). `tests/core/test_theme.py` checks the bundled values: `foreground` ≥ 4.5 and
every syntax colour ≥ 3 on the row and word backgrounds.

| Theme key | CSS variable (the exact name the page reads) | Used for |
|---|---|---|
| `diff_added_background` | `--diff-added-bg` | added rows / the new side of a change, suggestion `+` lines |
| `diff_removed_background` | `--diff-removed-bg` | removed rows / the old side |
| `diff_added_word` | `--diff-added-word` | intraline word spans on added rows |
| `diff_removed_word` | `--diff-removed-word` | intraline word spans on removed rows |
| `diff_filler` | `--diff-filler` | the empty side of a split pair |
| `diff_hunk_background` | `--diff-hunk-bg` | hunk bars, gap rows |
| `diff_added_gutter`, `diff_removed_gutter` (optional) | `--diff-added-gutter`, `--diff-removed-gutter` | number / marker columns of changed rows |
| `diff_selection` (optional) | `--diff-selection` | the row selection overlay (translucent) |

Every variable is optional for the page: without it `diff.css` derives the colour from the
`--u3k-*` ones with `color-mix()` (`--u3k-success` / `--u3k-error` at 15 % / 40 % / 25 %
over `--u3k-bg`, `--u3k-accent` at 10 % for hunks, 22 % for the selection) and, on engines
without `color-mix()`, uses fixed translucent rgba values.

## Fallbacks and limits

- No web view engine / `diff.web_view: false`: text tabs (`GitBridge.open_text_diff`, or a
  source's `patch_text()`), as before 0.6.0.
- Binary: the page shows "Binary file" (+ sizes); stage / unstage / discard the whole file.
- Rename / copy / mode change: a header line; hunk / line staging off for those files (as
  today, `core/gitdiff` patches carry no rename info) — whole-file actions only. git sources
  run with `--no-renames`, so a rename shows as a deleted + an added file there.
- Over `diff.max_lines` lines on a side: hunks only (gap rows) — still stageable,
  commentable; no syntax colours.
- Lines over 2000 characters: no syntax runs.
- Container lexers (none built in yet): no syntax colours.
- Not restored with the session (0.6.0).

## Tests

- W1: `tests/core/test_diffdoc.py`, `tests/core/test_intraline.py` (whole file, hunks-only
  fallback on mismatch, gaps, no-EOL, CRLF, eol-only change, split pairing, `lines_in` →
  `build_patch` round trip applied with real git in a temp repo, UTF-16 offsets with
  astral characters, ignore whitespace).
- W2: `tests/ui/diffview/`: `docs.py` builds `init` messages from two texts (difflib,
  independent of `core/diffdoc.py`); `fixtures/*.json` are its output for manual checks
  (small file, PR with threads / suggestions / orphans, hunks only), `big_init(n)` makes
  5000 / 50 000 rows. Non-GUI: `test_model_js.py` (model.js under node),
  `test_page_files.py` (local assets only, no inline scripts / eval / network, the
  `innerHTML` sinks, the fixtures' wire shape). GUI (`-m gui`, CI) `test_diff_page.py`: a
  real `WebPage` fed with `send`: render, escaping, the virtualised row count while
  scrolling (5000 and 50 000 rows), first paint within budget (generous on CI), layout
  toggle, gutter selection → `selection`, stage keys / buttons, `open` / `menu`, `nav` /
  `reveal` → `status`, threads / orphans / review bar / Viewed, the composer (`render`,
  `comment` with `req`, text kept on failure), reply with a suggestion, edit,
  `keepPosition`, copy, `styles`, gap rows.
- W3: `tests/core/test_diffview_rules.py` (titles, open line, selections, UTF-8 → UTF-16
  style runs, theme variables); `tests/ui/diffview/test_controller.py` (no window: the
  controller with a fake page and host against real temporary repositories — every source,
  stage rows / hunk / file, unstage, discard with the question, untracked add / delete,
  commit + root commit + compare, open / cursor / selection / menu / copy, layout, ignore
  whitespace, nav, unknown ops, styles inline or late, debounced refresh, reveal, as text,
  binary, a cp1250 file); `test_commands_keys.py` (commands documented, keys resolve with
  `diff_focus`, no Ctrl+Alt+letter); `tests/core/test_theme.py` (diff colours readable). GUI
  (`-m gui`, CI): `test_diff_tab.py` — `git.diff_file` → a DiffTab, staging a line from the
  page, the same tab reused, layout / nav / ignore whitespace / as text commands, keys,
  refresh after a save and `file.close`, the Changes pane's double-click, the text fallback.
- W4: `tests/services/forge/test_forge_diffview.py` (provider methods against the fake
  `gh` / `glab`: viewed — GitHub GraphQL with paging, GitLab local incl. "changed" —,
  `commit_suggestion` on both hosts incl. the fork refusal, `apply_to_text`, GitLab
  suggestion ids, merge base, `checked_out`, fetching from a local bare remote);
  `tests/ui/diffview/test_review.py` (no window: the controller + `ReviewController` with a
  fake page / host against real repositories and the fake CLIs — threads placed / orphans,
  comments single and in a review on both hosts' positions, RangeError messages, a moved
  head, reply / resolve / edit / delete, suggestions local and through the API, review
  submit / discard, viewed, missing commits → hunks only → *Fetch*, render, link,
  `openThread`, *Diff as Text*, thread reloads with the newer-head note, a merged pull
  request read-only). GUI (`-m gui`, CI): `test_review_tab.py` — the pane's *diff* → a
  review DiffTab, a comment from the page, `diff.comment_selection`, `diff.toggle_viewed`,
  `diff.as_text`; the text tab with `diff.web_view` off.
