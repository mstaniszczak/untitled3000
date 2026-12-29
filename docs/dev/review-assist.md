# Review assist (0.9.0)

> **Status:** the frame is built — the model, the provider registry, the per-hunk channel of
> the diff tab and the page's rendering. Built-in providers: the reviewed state (order 10,
> below) and the semantic diff (order 20,
> [below](#the-semantic-diff-provider-semantic-order-20)); the agent's review guide adds its own.
> The message shapes, the provider contract and `review.enabled` are a contract: changes go
> through the architect.

The review assist shows things **per hunk in the DIFF tabs**: labels, a collapsed state, notes
and the reviewed state, plus buttons on a hunk's header. Every part of it is a **provider**;
the diff tab runs the providers for each document it shows, merges their answers and sends
them to the page through one channel. A new part adds a provider — it does not touch
`diff.js`, `controller.py` or the page protocol.

User guide: [review-assist](../user/review-assist.md). The diff view itself:
[diffview](diffview.md).

## Layers

| Module | Thread | What |
|---|---|---|
| `core/review/annotations.py` | any | The model: `HunkAnnotation` (+ `Badge`, `Note`, `HunkAction`, `LineMark`), the facts a provider gets (`DiffFacts`, `HunkFacts`, `facts_of`), cleaning / caps (`clean_text`, `clean`), the merge (`combine`, `merge`), the wire form (`MergedHunk.wire`, `wire`). Pure, no wx. |
| `services/review/providers.py` | GUI (registry) / loop (runs) | `AnnotationProvider` / `ActionProvider` protocols, `ProviderRegistry`, `run_provider` / `run_action` (timeouts, a failing provider isolated, cancellation passed through). No wx. |
| `ui/diffview/annotations.py` | GUI | `AnnotationChannel`: one per diff tab, hangs on its `DiffController`: starts a run per document, merges, sends; routes `hunkAction`. No wx (tests drive it with a fake page / host). |
| `ui/review_assist.py` | GUI | `install_providers(app, registry)`: where the built-in providers register. |
| `core/semantic_diff/` | any | The semantic diff's analysis: `model` (`Options`, `Verdict`, `Move`), `python` (the `ast` analyzer), `whitespace` (the fallback), `registry` (language id → analyzer, `analyze`). Pure, no wx. |
| `services/review/semantic.py` | loop (+ `to_thread`) | `SemanticProvider` (`semantic`, order 20): runs the analysis off the loop, caches it, turns verdicts into badges / folds. |
| `App.review_providers` (`ui/app.py`) | GUI | The registry, made when the first diff tab asks (nothing at startup). |
| `data/webview/diff/review.js` | page | `window.DiffReview`: annotations → escaped HTML strings (no DOM); `diff.js` places them. |

## The model (`core/review/annotations.py`)

```python
@dataclass(frozen=True, slots=True)
class HunkAnnotation:
    hunk: int                          # index into DiffDocument.hunks (HunkFacts.index)
    key: str | None = None             # the provider's content key of the hunk (optional)
    badges: tuple[Badge, ...] = ()     # Badge(kind, text, tooltip="")
    collapsed: str | None = None       # one-line summary ("cosmetic: 12 lines"); None = shown
    notes: tuple[Note, ...] = ()       # Note(text, author="agent", outdated=False)
    reviewed: bool | None = None       # None = no state
    actions: tuple[HunkAction, ...] = ()  # HunkAction(id, label, tooltip="")
    marks: tuple[LineMark, ...] = ()   # LineMark(side, first, last, kind, tooltip="")
```

- `Badge.kind`, `HunkAction.id`, `Note.author` and provider ids are **tokens**
  (`[a-z0-9][a-z0-9_.-]{0,47}`): they end up in CSS classes and data attributes. A badge
  with an invalid kind becomes `info`; an action with an invalid id is dropped. A note's
  author must be one the page knows (`AUTHORS`, review.js `AUTHORS`: `agent` → "Agent"),
  else the note is dropped — a provider cannot sign a note as somebody else.
- **The reviewed indicator is the page's own.** A badge whose text contains "reviewed" (any
  case) or a check mark (U+2611, U+2705, U+2713, U+2714) is dropped (`imitates_reviewed`;
  review.js `imitates`); badges are drawn square and dotted, never like the indicator.
- `key`: `[A-Za-z0-9_.:+/=-]{1,128}` (a hash in hex or base64), else dropped.
- **Untrusted text.** Every text may come from an agent. `clean_text` removes C0 / C1
  controls (tab and newline kept in notes), invisible and direction marks (ALM U+061C,
  U+200B–U+200F, word joiner U+2060), bidi embeddings / overrides / isolates
  (U+202A–U+202E, U+2066–U+2069), the BOM and lone surrogates (`REMOVED`); the line and
  paragraph separators (U+2028, U+2029) become a line break in notes and a space elsewhere;
  whitespace is collapsed (notes keep their line breaks) and the text cut to the cap with
  "…". Caps count **UTF-16 code units** (like JavaScript's `length`) and never split a
  character (`cut`); review.js cleans and cuts the same way, so what the host sends passes
  the page unchanged. Caps: badge text / action label 48, tooltips 300, summary 120, a note
  4000, an action's status / error text 200 (`MAX_STATUS`); per hunk 6 badges, 20 notes,
  4 actions; note text in one diff 200 000 characters (more is dropped). The page escapes
  every text again — it never becomes HTML.
- **Badges** are one per provider and hunk (put details into the tooltip): the semantic diff,
  the risk triage, complexity, coverage and diagnostics make five of the six.

**Line marks.** `LineMark(side, first, last, kind, tooltip="")` marks the lines `first` ..
`last` (1-based, both included, numbered like `HunkFacts`) of the `old` or `new` side of the
annotation's hunk. Use one range for a block of lines, not a mark per line.

- `kind` is a token. The page has a look for `MARK_KINDS` (a contract): `uncovered`,
  `uncovered-stale`, `diag-error`, `diag-warning`, `diag-info`; any other token looks like
  `diag-info`, an invalid one becomes `diag-info`. An empty tooltip gets the page's own words
  for the kind ("Not covered by tests", "Error" …).
- **Bounds**: a mark belongs to the lines of its hunk (context lines inside it included). What
  goes past `old_lines` / `new_lines` is cut off; a mark wholly outside — also one on a side
  the hunk has no lines of — is dropped, and so is one with a wrong side, a range that is not
  two whole numbers or `first` > `last`. `clean` / `merge` need the hunks' facts for that: `clean(pid, anns,
  len(facts.hunks), facts.hunks)`; without them every mark is dropped (tests of a provider!).
- **Caps** are *per provider*, so one with many marks never takes another's place: 500 in a
  hunk (`MAX_MARKS`), 2000 in a diff (`MAX_MARK_TOTAL`), 100 000 UTF-16 units of tooltips in a
  diff (`MAX_MARK_TEXT`: past it a mark stays, without its tooltip). All providers together:
  2000 / 8000 (`MAX_HUNK_MARKS`, `MAX_DIFF_MARKS`). What is over is dropped silently, the
  provider's last ones first; a line without a mark then says nothing, so a provider for which
  that matters (coverage) gives its counts in the badge.
- Marks speak about line *numbers*: a provider whose data is about the file as it is now first
  asks [whether the diff shows that](#is-the-new-side-the-current-file).

**Facts** (what a provider gets, made off the GUI thread for each new document):

```python
@dataclass(frozen=True, slots=True)
class DiffFacts:
    path: str                  # as the source names it (git: repository-relative, "/")
    kind: str                  # source kind: working, staged, untracked, commit, compare, pr, history, agent …
    worktree: Path | None      # the file on disk (None: none)
    old_text: str | None       # the two sides (None: does not exist / unknown)
    new_text: str | None
    hunks: tuple[HunkFacts, ...]
    complete: bool = True      # False: hunks only (gaps)
    ignore_whitespace: bool = False
    others: tuple[FileTexts, ...] = ()  # other files of the same diff (path, old_text, new_text), when the source has them
    encoding: str = "utf-8"    # the codec both texts were decoded with

@dataclass(frozen=True, slots=True)
class HunkFacts:
    index: int                 # what HunkAnnotation.hunk names
    header: str                # "@@ -a,b +c,d @@ …"
    first_row: int; last_row: int
    old_lines: tuple[int, int] | None   # first / last old line the hunk covers (context inside included)
    new_lines: tuple[int, int] | None
    removed: tuple[str, ...]   # "-" rows' texts in order (no EOL)
    added: tuple[str, ...]
    removed_at: tuple[int, ...]  # their old line numbers
    added_at: tuple[int, ...]    # the "+" rows' new line numbers
```

**Hunk identity.** An annotation names its hunk by index of *the document its facts were
made from*; the channel only ever shows it with that document (`version`). A provider that
recognises hunks by content (the reviewed state: a hash of the path and the hunk's removed +
added lines) computes the key from `HunkFacts` itself and returns it as `key`. The merged
annotation keeps it; the page sees it (it remembers the user's *Show lines* by it) but never
sends it back — the channel hands it to `on_action` itself (the page names only the hunk
index, the provider and the action).

**Merge** (`merge(results, hunk_count)` = `combine(clean(pid, anns, n) …)`), deterministic —
providers in registry order:

- badges, notes, actions: concatenated in provider order (and each provider's own order),
  capped per hunk; one provider's action id counts once per hunk;
- marks: all of them, in the same order (the page shows several on one line together);
- `collapsed`: the first provider that collapses the hunk gives the summary (an empty
  summary becomes "collapsed"); **never collapsed unless a provider says so**;
- `reviewed`, `key`: the first provider that gives one;
- hunks out of range, wrong types, invalid ids: dropped; hunks left with nothing: absent.

`clean` (one provider, the costly part: text cleaning) runs on the loop thread right after
the provider answered; `combine` (cheap) on the GUI thread each time one provider's answer
arrives.

## The provider contract (`services/review/providers.py`)

```python
class AnnotationProvider(Protocol):
    @property
    def id(self) -> str: ...                    # a token: "reviewed", "semantic", "guide"
    async def annotate(self, facts: DiffFacts) -> Sequence[HunkAnnotation]: ...

class ActionProvider(AnnotationProvider, Protocol):   # only if it offers HunkActions
    async def on_action(self, action: str, hunk: HunkFacts, key: str | None,
                        facts: DiffFacts) -> str | None: ...   # status message; ValueError = refused

registry.register(provider, order=…) -> Disposable   # GUI thread
registry.changed(pid | None)                          # GUI thread: run pid (None: all) again in every open diff tab
```

- Register in `ui/review_assist.install_providers` (once, on the first diff tab) with the
  fixed order: **10 reviewed state, 20 semantic diff, 30 the agent's review guide, 40 risk
  triage, 50 ask the agent, 60 complexity, 70 coverage, 80 diagnostics**.
  Import the provider's module inside that function (the startup budget).
- `annotate` runs on the `AsyncRuntime`'s loop thread, **never the GUI thread**, for every
  document a diff tab shows (each refresh, *Ignore whitespace*, a theme change rebuild).
  CPU work → `asyncio.to_thread`; I/O with the async helpers; never wx. State shared with the
  GUI thread must be safe to read from there. Return `[]` for a diff the provider has
  nothing to say about (filter by `facts.kind` / `facts.path` yourself).
- Isolation: an exception, a timeout (30 s, `ANNOTATE_TIMEOUT`) or a result that is not a
  sequence is a failure (logged; `run_provider` gives `None`): on a rerun for the same
  document (after an action or `changed()`) the tab keeps the provider's earlier answer; on
  a new document the provider shows nothing. Items that are not `HunkAnnotation` are dropped. Each provider runs on its own: a slow one does not hold the
  others back.
- **Cancellation**: `CancelledError` at an `await` when the tab closes or a newer document
  replaces the one being annotated. Let it through (clean up in `finally`).
- Actions: the page sends `hunkAction`; the channel checks that the provider offered that
  action on that hunk of the shown document, calls `on_action` (loop thread, 30 s) with the
  hunk's facts and the merged `key`, answers the page's `req`, shows the returned message
  in the status bar, and **runs that provider's `annotate` again** for this tab. If the
  action changes what other tabs show (a reviewed mark), call `registry.changed(pid)` on
  the GUI thread. A provider's keyboard command (such as `review.mark_hunk`) works on the hunk at the
  cursor of the active diff tab (`DiffController.cursor` → `core.diffview.hunk_at_row`) and
  calls the same service function as `on_action`.
- `review.enabled` false: no run at all (the tab rebuilds when the setting changes).

### Is the new side the current file?

Coverage data and diagnostics are about the lines of the file as it is *now*; a commit, an old
turn, staged content or a pull request may show another text, where their numbers would lie.
`services/review/current.py` (no wx) answers; a provider says nothing on False:

| Function | True only when the diff's new side is … |
|---|---|
| `await new_side_is_file(facts)` | … the text of `facts.worktree` on disk now (read in a thread, decoded strictly with `facts.encoding`). An agent or history diff of a tab with unsaved changes shows the buffer: False. |
| `new_side_is_text(facts, text)` | … `text`: an open tab's buffer, which the *caller* took on the GUI thread (a provider runs on the loop and must not touch a view). In a provider run it through `asyncio.to_thread`. |

Line endings and a byte order mark do not count. False for a deleted or empty new side, no
file, over 10 MB (`MAX_SIZE`), a document of hunks only (`complete` false), hunks whose added
lines are not where the new text has them (the file changed while the diff was loaded), bytes
the encoding cannot decode, and any read error. The answer holds for the moment of the call:
ask it again after reading slow data (a coverage file), before returning marks.

## Messages

Additive to the [diff view protocol](diffview.md#page---host-protocol).

**Host → page**

- `init` gains `annotations`: the merged list of the document, when every provider answered
  before the init went out (the controller waits for the annotations like for the syntax
  colours, at most `STYLE_WAIT` = 150 ms); else `[]` and the rest follows.
- `{"op": "openFolds"}` — open every folded hunk (no reply).
- `{"op": "annotations", "version": int, "hunks": [...]}` — the **whole** merged list of
  document `version` (not a delta), sent when a provider answers after the init, when a
  provider runs again (`changed`, an action) or a provider leaves. The page drops one for
  another version, and one that arrives before its `init`: when the web view loads after the
  providers answered, the init the controller sends on the page's `ready` is rebuilt with
  the annotations as they are then (`AnnotationChannel.resend`), not the stale `annotations`
  of the first init.

Each item of `annotations` / `hunks`:

```jsonc
{
  "hunk": 3,                                  // index into doc.hunks of that version
  "key": "9f2c…" | null,                      // content key (informative for the page)
  "badges": [{"kind": "cosmetic", "text": "cosmetic", "tooltip": "Only formatting changed"}],
  "collapsed": "cosmetic: 12 lines" | null,
  "notes": [{"author": "agent", "text": "Why: …", "outdated": false}],
  "reviewed": true | false | null,
  "actions": [{"provider": "reviewed", "id": "mark", "label": "Mark reviewed", "tooltip": "…"}],
  "marks": [{"side": "new", "first": 10, "last": 14, "kind": "uncovered", "tooltip": "…"}]
}
```

**Page → host**

- `{"op": "hunkAction", "req", "version", "hunk", "provider", "action"}` — versioned
  (`controller.VERSIONED_OPS`: another version → `result` `ok: false`, "The diff changed —
  try again"). Exactly one `result`; refused when the action is not offered there ("This
  action is not offered on that hunk"), the provider is gone, or the same action on the same
  hunk is still running.

## The page (`review.js`, `diff.js`)

`review.js` (classic script between `model.js` and `diff.js`, node-tested): `normalize`
(checks every field again: tokens, caps, hunk range), `headHtml` (reviewed indicator — "✓
Reviewed" / "Not reviewed" —, badges, the folded summary), `actsHtml` (*Show lines* /
*Collapse* for a collapsed hunk, then the providers' action buttons, `data-a="hunk-action"
data-h data-p data-id`), `notesHtml` (a thread-look block: the author kind's label, "local
only", an *Outdated* badge, the text in `white-space: pre-wrap`; no reply / edit / post),
`folded`, `openKey`, `lineMarks` (the marks of a row) and `markLook` (how they are shown).
Everything goes through `DiffModel.esc` — text, `title` and data
attributes; no DOM, no HTML sink (guard in `test_page_files.py`).

`diff.js`:

- `S.ann` (hunk → annotation of the shown version); a hunk whose annotation changed gets its
  blocks re-rendered (`h:<i>`, `n:<i>` block versions).
- The hunk bar shows `headHtml` after the header and `actsHtml` before the staging buttons.
- Notes: a block after the hunk's last line (`type: "notes"`).
- **Line marks** (`marksIn`): put into the gutter cells of the rendered lines, out of the
  flow (no text shifts, the code cell is untouched: copy and find never see them). Two lanes:
  a **strip** at the left edge of the +/- column (`uncovered` solid, `uncovered-stale`
  dashed) and a **letter** on a chip in the comment gutter (`diag-error` E, `diag-warning` W,
  `diag-info` i — told apart without colour; the hovered line's `+` button gets narrower to
  leave it room). *Several marks on one line*: each lane shows its most severe kind, and the
  tooltip — on the line numbers, the +/- column, the strip and the letter — lists every
  mark: letters before strips, the most severe first, equal texts once, after 12 lines "… and
  N more". Unified: a row shows the marks of its old and its new number; split: each side
  shows its own. Only rows of the hunk itself carry marks (not the context around it, not
  lines loaded into a gap); a folded hunk's marks come with its lines. They are no block: a
  message that changes only marks redraws them in place, without re-rendering a chunk (a text
  selection survives).
- **Collapsed**: a collapsed hunk's lines are *folded into its header bar* — `S.hidden`
  (line → hunk) lines are not rendered (the chunk estimate and `lineTop` leave them out);
  the bar shows the summary and *Show lines*. The user's choice is kept per `openKey` (the
  content key, else the header) across refreshes of the same tab, reset by a fresh init.
  The cursor keys step over folded lines; *next / previous change* skip them; the cursor, a
  find match (always, scrolled or not) or `reveal` landing in a folded hunk open it.
- **Nothing acts on folded lines unseen.** A line operation (stage / unstage / discard /
  restore lines, comment) on a selection over a folded hunk opens it and stops with a status
  ("… press again"; `revealFoldedSelection`); the next press acts. A fold that arrives with
  annotations (`init`, `annotations`) never hides the cursor or the selection: those hunks
  stay open (`openFoldsAtCaret`); folding by hand moves the cursor to the nearest shown line
  and drops a selection over the fold (`caretOffFolds`). So the hunk shortcuts (the hunk at
  the cursor) never act on a hunk the user cannot see. Pure helpers: `review.js` `foldedIn`,
  `nearestShown` (node-tested).
- `diffview.stats()` adds `annotated`, `hidden`, `marks` (strips and letters in the DOM), `notes` (`threads` counts review threads
  only).
- CSS: `.rv` (bar part), `.rv-state` (`.ok` / `.rv-no`), `.rv-b.k-<kind>` (cosmetic /
  moved / rename in the accent colour), `.rv-folded`, `.rv-sum`, `.rv-notes`, `.rv-text`;
  `.lm` (`.lm-bar` / `.lm-sign`, `.k-<mark kind>`: `--dv-warning`, `--dv-muted`, `--dv-error`,
  `--dv-accent`) — theme variables only, both themes.

## The semantic diff (provider `semantic`, order 20)

User side: [review-assist](../user/review-assist.md#cosmetic-changes-renames-and-moved-code).
Per hunk an analyzer gives at most one `Verdict` (`core/semantic_diff/model.py`):
`cosmetic` (basis `ast` or `whitespace`), `imports` (import statements reordered), `rename`
(`rename=(X, Y)`, `places`) or `moved` (`moves`: `Move(name, outgoing, line, path, hunk,
context_kept)`). **The rule is strict equality, never a similarity score**: a false
*cosmetic* hides a real change, so whatever the analyzer is not sure about gets no verdict.

**Python** (`core/semantic_diff/python.py`). Both sides are parsed (`ast.parse`, CR LF / CR
as LF, BOM dropped; the parser's warnings about the analysed code are silenced by file
name). Each side is cut into *units* — the module and every `def` / `async def` / `class`,
named by their path of `(kind, name, occurrence)`. A unit is its *header* (decorators,
signature, bases) and its *elements* (body statements in a normalised form: positions
dropped, nested definitions as placeholders, docstrings dropped only with
`docstrings_are_cosmetic`, constants with their type; `import a, b` keeps its order, the
names of one `from m import …` are a sorted set unless a name is bound twice or there is a
`*`). The normalised form is a flat token tuple built iteratively (no recursion limit).

- *Cosmetic*: the hunk's span (first to last changed line, the context between included;
  for a side without lines, the elements spanning the insertion point) touches, per side,
  its innermost unit and in every enclosing unit the element holding each line. Every
  touched unit needs a counterpart with the same path; touched headers and the runs of
  touched elements must be equal. So a cosmetic hunk is local: a real change elsewhere in the
  same function does not make it non-cosmetic. Never cosmetic (nor any other verdict): added
  / deleted files, a changed shebang or encoding line, a directive comment added / removed /
  changed (`_DIRECTIVE`: `type:`, `noqa`, `pragma`, `pylint:`, `fmt:`, `isort:`, `mypy:`,
  `pyright:`, `ruff:`, case-insensitive), comments that cannot be tokenized, and (with
  `comments_are_cosmetic` false) any changed comment.
- *Imports reordered*: a hunk that is not cosmetic but is equal once runs of consecutive
  import statements are compared as sorted sets (`Options.import_runs`, internal; only when
  no name is bound from two places and there is no `*`; `__future__` imports never join a
  run). Not cosmetic: modules run in import order.
- *Rename*: candidates from identifiers only in the removed / only in the added lines; holds
  when, with `X` → `Y` on the old side, every definition the hunk changes is equal as a whole
  (nested definitions too) and `Y` was not used there before. When the name is not bound
  inside that definition (a global, builtin, attribute, keyword, annotation, decorator —
  `_uses`), it must be a name of the file (`_global_rename`): defined in the old file
  (definition, assignment, import alias) and `Y` in the new one, no `X` left in the new
  file, no `Y` in the old one, not a builtin; an attribute, keyword-argument,
  class-pattern or imported name is never a rename. Touched module-level code that uses `X`
  follows the same rule.
- *Moved*: definitions a hunk removes / adds whole (outermost), paired by their full
  normalised form (name included) with one added / removed whole elsewhere in the file or
  in `DiffFacts.others` (Python files, at most 50 files / 4 M characters; across files only
  while comments are cosmetic). The hunk is *moved* when everything else it changes is blank
  or comment lines. `Move.context_kept` (`_context_kept`) only when the parent scope is the
  same, the definition is a statement of that scope's body on both sides, and none of the
  statements it moved across (found through the old neighbour's equal statement on the new
  side; not found or ambiguous: not kept) binds or reads its name when it runs (function and
  lambda bodies left out). Across files never kept.
- Fallback to the whitespace rule (indentation kept): a side that does not parse, a side over
  `MAX_AST_CHARS` (120 000 characters, a constant: `ast.parse` holds the GIL for its whole
  run — about 0.15 ms per 1000 characters here, so about 20 ms per side), an unknown side,
  hunks that do not match the texts (a hunks-only document of other texts).

**Whitespace rule** (`core/semantic_diff/whitespace.py`): a hunk whose removed and added
lines have equal keys in order. "Cosmetic" folds a hunk, so the rule is strict: only
whitespace that cannot change meaning. A key (`line_key`): the leading whitespace kept for
every language not in `registry.INDENT_FREE` (`json`, `javascript`, `css`, `cpp`, `sql`) and,
for those, in a file where `may_hold_multiline_literal` (a backtick, `R"`, a line with an odd
number of unescaped quotes on either side: a string may span lines, its indentation is
data); trailing whitespace dropped (CR / LF are never part of a line) except after a final
`\` (continuation), as the Markdown hard break (two spaces, language `markdown`) and where
`trailing_may_be_data` (Python with triple quotes, YAML with a `|` / `>` block, shell with
`<<`); **inner whitespace untouched** (strings, regexes, templates, `content:` and word
separators are indistinguishable without a lexer). JSON only (`tight`, strings cannot span
lines): outside strings a run collapses and the spaces next to `{ } [ ] , :` drop, on a line
without `//`, `/*`, `*/` and with balanced quotes (else the line is kept as it is). Indentation
of YAML, Makefiles, unparsable Python is kept: a re-indentation there can change structure.
Blank lines count as lines (adding or removing one is not cosmetic). Never for added / deleted files. `WhitespaceAnalyzer` / `whitespace_verdicts` take the
language id for the trailing-whitespace cases.

**Other files** (`DiffFacts.others`): the Agent changes diff source (`ui/diffview/agent.py`)
of a Python file reads, after the diff is shown, the checkpoint and current texts of the
other changed Python files of the pane's listing (`AgentDiff.listed`, set by
`AgentReview.sync_listed`; none when the list shows another range; `OTHER_FILES` 20,
`OTHER_BYTES` 1 MB; a file whose checkpoint content is unknown is left out). `load` returns
`Loaded.others_later`, an async callable the channel awaits in the facts job, so the diff
never waits for these reads. Other sources leave it empty (moves within a file only).

**Adding a language** (`core/semantic_diff/registry.py`): an analyzer is an object with
`analyze(facts, options, *, cancel=None) -> tuple[Verdict, ...]` — pure, no I/O, calling
`model.check(cancel)` between its steps, falling back to `whitespace_verdicts` itself for
code it cannot read, reading `facts.others` if it relates files. Register it with
`registry.register(language_id, analyzer)` (a `Disposable`; the id is a
`core.syntax` syntax id). Add vectors under `tests/core/semantic_diff/`, **negative ones
first** (changes that look cosmetic and are not). Nothing of this is in the plugin API; a
language pack may contribute one later.

**The provider** (`services/review/semantic.py`): `annotate` runs `analyze` in
`asyncio.to_thread`; a cancelled run sets a flag the analysis checks, and its result is not
cached. The cache (`CACHE_SIZE` 64 analyses, LRU, any thread) is keyed by the path, blake2b
digests of both sides and of the other files, a digest of the hunks (lines and line
numbers), the options and `files.associations`. Badges: `cosmetic` (tooltip: AST or
whitespace basis) + `collapsed` "cosmetic: N lines" (N = the hunk's rows) when
`review.collapse_cosmetic`; `imports` "imports reordered" (never folded); `rename` "looks
like rename X → Y (N places)" (`fit` shortens the names, never the count); `moved` "moved
to line N" / "moved from file.py:N", or "moved (scope or order changed)" when a move did not
keep its context. No actions, no key. Settings are read on the GUI thread (`settings_of`)
into an immutable `SemanticSettings` the provider holds; `ui/review_assist.install_semantic`
replaces it when `review.comments_are_cosmetic`, `review.docstrings_are_cosmetic`,
`review.collapse_cosmetic` or `files.associations` change, then calls
`registry.changed("semantic")`.

## Complexity (provider `complexity`, order 60)

User side: [review-assist](../user/review-assist.md#complexity).

| Module | What |
|---|---|
| `core/review/complexity.py` | Pure: `functions_of(text, cancel=)` -> `FunctionInfo(name, complexity, first, last)` per function (None: does not parse / over `MAX_AST_CHARS`); `changes(old, new, min_increase=, warn=)` -> `Change`; `first_hunks`, `hunk_annotations`. |
| `services/review/complexity.py` | `ComplexityProvider` (`annotate` -> `asyncio.to_thread(compute)`), `ComplexitySettings` / `settings_of`, `_Sides` (LRU of measured sides by blake2b digest of the text). |
| `ui/review_assist.install_complexity` | Registers it; the snapshot of `review.complexity_min_increase` / `review.complexity_warn` is taken on the GUI thread and replaced on a change, then `registry.changed("complexity")`. |

**The counting rule** (the module docstring is the reference): a function starts at 1; `if`
(an `elif` is an `if` in the `else`), `while`, `for` / `async for`, each `except` handler,
`a if c else b`, each extra operand of `and` / `or`, each comprehension `for` clause and its
`if`s, each `match` `case` add 1. A nested function or class's method is counted on its own
and adds nothing to its parent; its decorators and default values belong to the parent; a
lambda belongs to its function. The walk is iterative (a deep tree cannot hit the recursion
limit) and checks `cancel` every 2000 nodes.

**Pairing.** By path: `Class.method`, `outer.inner`. A path that occurs equally often on both
sides is paired in source order (getter / setter, overloads); with a different count it is
skipped (which definition was added or removed is a guess), except a path only on the new
side: one definition is new, several give the most complex one as new. The user never sees a
`#N`. No rename detection: a renamed
function is a new one (the limit is then `review.complexity_warn`). `changes`: `min_increase`
0 gives nothing; a paired function counts when `new - old >= min_increase`; an unpaired one
when `new >= warn` (`warn` 0: never). A fall is never reported.

**Placement.** The badge (`kind` `complexity`, text `name: old → new` / `name: new → N`, a
function named like the reviewed indicator gets `complexity: …` instead; a name is cut to 24
characters) sits on the first hunk (lowest index) that **really changed a line** of the
function: `HunkFacts.added_at` on the new side, `removed_at` on the old one (a paired
function), never the context rows `new_lines` / `old_lines` include. A changed line belongs
to the *innermost* function whose span (decorators to `end_lineno`) holds it, so a change in
a nested function does not touch the outer one; a function no hunk owns that way falls back
to the first hunk with a changed line anywhere in its span. Several functions in a hunk: the
largest rise is the text (+ ` (+N)`); the tooltip lists as many as fit in `MAX_TOOLTIP`
(names cut to 40) then "+N more", its closing sentence always stays. Not run for a
hunks-only document (`complete` false), a deleted file, a non-Python path (`.py`, `.pyi`,
`.pyw`), text that does not parse or is over the semantic
diff's `MAX_AST_CHARS`.

## Coverage (provider `coverage`, order 70)

User side: [review-assist](../user/review-assist.md#test-coverage-of-the-changed-lines).

| Module | What |
|---|---|
| `core/review/coverage.py` | Pure: `parse_json` / `parse_xml` / `parse` -> `Report(files, stamp)`; `lookup(report, rel, root)` -> `("found" / "absent" / "ambiguous", FileData)`; `count`, `annotate`, `not_in_data`. |
| `services/review/coverage.py` | `CoverageProvider`: `locate` (the report: a few `stat`s), `compute` (parse cached in `_Reports` by path + mtime + size, match, stale), `settings_of`. |
| `ui/review_assist.install_coverage` / `coverage_disk_event` | Registers it; project reports arrive through the tree events of the project index (`app.index_listeners`, `idx.listeners`); only a named report outside every project gets one `watch_file` (dropped when the setting changes); `registry.changed("coverage")` on the setting or such an event. |

**The file contract** (what a plugin or a script may write; the editor's own *Run Tests with
Coverage* writes exactly this). Standard coverage.py output only, nothing else is read:

- `coverage json` output: `meta.timestamp` (ISO time), `files.<path>.executed_lines` /
  `missing_lines` (lists of whole numbers >= 1). Entries of another shape are skipped. A
  `timestamp` **without a time zone** is local time of whoever made the report (a UTC container
  writes UTC): it is not used, the file's modification time stands in.
- Cobertura `coverage.xml` (`coverage xml`): `<coverage timestamp=ms>` (epoch, used), `<class
  filename>` with `<line number hits>`; a line is missing when its hits add up to 0. A document
  with a DTD is refused (no entity is ever expanded).
- Which file, the first that exists: the setting `review.coverage_file` (**machine scope**: a
  folder's own value counts only when it is trusted; relative = to the project; it is the user's
  own machine-wide choice, so it **may be a link**); else the newest of
  `<project>/.untitled/local/coverage/coverage.json`, `<project>/coverage.json` and
  `<project>/coverage.xml`. Of these a link or junction, or a folder below the project on the
  way that is one, is not followed (`platform.is_redirected`). Over 20 MB (`MAX_BYTES`),
  100 000 files or 5 000 000 line entries (counted before the sets are built): not used. At
  most one parse runs at a time (tabs asking together wait for it) and 2 reports are kept.
- `run.json` next to **the editor's own report only** (`.untitled/local/coverage/`):
  `{"started": <epoch seconds>}`, the moment the tests started. One beside a root-level or
  named report is ignored.
- After writing a report under `.untitled/local` (hidden from the file watcher), call
  `registry.changed("coverage")` on the GUI thread. Reports in the project root are noticed
  through the project index's tree events — which do not arrive when the project's ignore rules
  hide the file or the watch is not native (a share, WSL); the diff then reads the new report at
  its next refresh. Nothing is watched for a user without coverage data.

**Paths** in a report are only ever compared with the diff's file, never opened, and are folded
(`posixpath.normpath`, `\` to `/`) first. *Exact* first: the same project-relative path, or an
absolute path that is that file under the project folder (Windows paths ignore case); several
exact matches are no answer. Otherwise the report's paths *start elsewhere* than the project
(Docker's `/app`, a sub-project of a monorepo) and `lookup` looks for a **mapping**: cut the
prefix `P` off the report's paths, put `Q` in front, where `P` / `Q` are what is left of a
candidate's path and of the diff file's path after their common tail. A mapping counts only when
**other** report entries vouch for it: for up to 20 other entries under `P`, `Q + rest` is an
existing file of the project (`exists(rel)`: the service stats only a clean relative path, no
`..`, drive, `:` or leading slash). The mapping with the most vouchers wins; a tie or none is
`ambiguous` (nothing shown, not even a badge). A candidate that is itself another file of the
project gives no mapping (a report's `app1/models.py` is not a new `app2/models.py`), and over
50 candidates (`__init__.py`) are `ambiguous`. Exception: no other entry under `P`, then a common
tail of two or more components is enough. The chosen mapping is kept with the parsed report
(`Report.mappings`): a file the mapped report lacks is then `absent`.

**Behaviour.** Not run for a hunks-only document, a deleted file, a file outside every open
project or without a report (then it costs a few `stat`s: the file is not even read), or when
`new_side_is_file(facts)` is false — asked after the stats and again after a report was parsed.
Per hunk, among the *added* lines: those the report lists (executed or missing) are the changed
lines; the missing ones get a mark `uncovered` (one per block of consecutive lines) and the
hunk one badge `coverage`: "3 of 12 changed lines not covered" (counted from the full lists, not
from the capped marks). Unlisted lines count nowhere; no uncovered line: no badge. **Stale**:
the file's modification time is after the start of the tests (`run.json` `started` of the
editor's own report, else the report's time stamp when it has a time zone, else its
modification time): marks `uncovered-stale`, badge "3 of 12 not covered, data older than file".
**"Not in the coverage data"** (first hunk) only for a Python file (`.py`, `.pyi`, `.pyw`)
that is not a test (`is_test_path`: `test_*.py`, `*_test.py`, `conftest.py`, a folder `tests` /
`test`) when the report covers another file below the same top-level folder of the project (for
a file in the root: another file in the root; `covers_siblings`); the text says only what is
known. The page needs no change (`uncovered` / `uncovered-stale` are in `MARK_KINDS`).

## Diagnostics (provider `diagnostics`, order 80)

Marks `diag-error` / `diag-warning` / `diag-info` on the **added** lines a diagnostic covers
(hints are not shown) and a badge per hunk (`2 errors, 1 warning`), setting `review.diagnostics`.

| Module | Thread | What |
|---|---|---|
| `core/review/diagnostics.py` | any | `Finding` (a diagnostic as shown, 1-based lines), `findings_of`, `classify` (new / before, duplicates counted over the whole file), `hunk_annotations`, `annotations_for`, `Snapshot`, `Record` / `Records`. Pure. |
| `services/review/diagnostics.py` | loop | `DiagnosticsProvider(take, enabled)`: gets a `Snapshot`, checks the new side, computes in a thread. |
| `ui/review_diagnostics.py` | GUI | `DiagnosticsSource`: reads the stores, `take` (loop -> GUI hand-off), the debounce, the checkpoint records. |

**Threading.** The stores (`proj.store` in `ui/lsp/hub.py`, the extra stores of each window's
`LspBridge`) belong to the GUI thread. `take(path, checkpoint)` posts `snapshot` through the
dispatcher and awaits a future settled with `call_soon_threadsafe` (timeout 10 s, then no
answer); the provider never touches a store. A `Snapshot` holds references to immutable
`Diagnostic` tuples, the open tab's change counter and, only for a provider run, its buffer text
(not over 10 MB). Nothing here opens a file in a language server.

**Line numbers.** Open in a tab: `new_side_is_text(facts, buffer)`; otherwise
`new_side_is_file`; False = nothing. A past turn's diff names no checkpoint, but its new side
may still be the current text (the newest turn, the file unchanged since): then it shows marks,
without a new / before claim. The marks are what the stores hold, like the editor's squiggles
(an edit shifts them; after a reload from disk they are right again when the server answers).
Of two project stores holding one file, the one of the project that owns the open document is
used; a closed file takes all, deduplicated by `(source, code, message, range)`.

**Checked.** `LspManager.checked_by(uri)`: the servers that answered for the current text of an
**open** document, an empty or unchanged list too (a server that gives no version counts once it
answered). A closed file is checked only when there are diagnostics for it: many servers publish
an empty list when a file is closed, which says nothing. Diagnostics of an extra store count.

**Not checked.** Not checked, not open in a tab and the editor has an enabled server for its
language (`hub.handles`): a quiet badge on hunk 0 only.

**Keystroke budget.** Every edit of a file with diagnostics shifts its squiggles and emits a
store change; `LspBridge` passes the URIs to `DiagnosticsSource.stores_changed`, which is one
dict lookup when no diff tab asked and otherwise arms a 0.5 s debounce for a file a diff tab
asked about (`watched`, at most 128, snapshots without text). When it fires, files no open diff
tab shows are dropped (`shown()`; one asked since the last pass gets a grace pass), the others
are snapshotted again (without text) and compared (`Snapshot` equality: diagnostics, tab stamp,
checked, wanted); a changed one replaces the stored value and the provider runs again
(`registry.changed("diagnostics")`): one change, one run. Opening / closing a tab of a file
calls it too. A provider run takes the buffer's text on the GUI thread (`GetText` plus a decode:
about 0.25 ms for 1 MB for the decode, under 1 ms in all; not over 10 MB), reused while the
buffer's change counter is the same and a run still holds it (weak reference). At most once per
debounce, only while typing in a file that has diagnostics and is shown in a diff tab.

**New or before (agent diffs).** `DiffFacts.checkpoint` (the checkpoint id; only for "checkpoint
<-> current text", `AgentDiff.checkpoint_id`). When a `prompt` or `manual` checkpoint is taken
(`AgentHooks.new_checkpoint` -> `review_assist.checkpoint_taken`, never raising; a `turn_end` one
is only the end of a range and keeps nothing) the project's stores are kept as a `Record`:
references to the immutable diagnostics and, per file, the servers that had checked its text
(above); <= 5000 files; in memory only. `Records` keeps ~8 per project
(32 in all) but never evicts the first record of the newest session (the list's default start,
`agent_review.default_checkpoint`), the newest `manual` one and the newest. A finding is *before*
when the file had the same `(source, code, message)` then; the occurrences on unchanged lines use
up the old count first (they were certainly there), then the changed lines in order; the rest
are *new*. No record, or the file not checked then by each server that has diagnostics for it
now (a slow one would have its old problems called new): no claim (plain counts). With a claim the
badge counts the new ones only; older ones keep their marks.

## Risk triage (provider `risk`, order 40)

User side: [review-assist](../user/review-assist.md#risk-triage). Layers:

| Module | What |
|---|---|
| `core/review/risk.py` | The rules, pure: `classify(facts, path=, verdicts=, rules=, first_party=, default_critical=, old_side=, new_side=)` -> `Risk(hunk, kind, reasons)`; `scan_python` (one side's defs, call / import / literal events with line spans, cached by the caller), `Rules` / `rules_from`, `path_matches`, `KINDS`, `TITLES`. |
| `core/review/triage.py` | `HunkRef`, `refs_of`, `build(refs, cap)`: the groups for the pane (class order, `MAX_LISTED` 200, "N more"). |
| `services/review/risk.py` | `RiskProvider` (`annotate`, and `risks(facts, stop)` that the pane calls too), `ContextSource` (the project's rules from `.untitled/project.json`, cached by its mtime / size, plus first-party module names, 30 s), a digest-keyed LRU of scanned sides. |
| `ui/agent_changes/risk.py` | `triage` (coroutine: reads each listed file's two texts, 8 files at a time, `facts_of`, `RiskProvider.risks`; single-flight) and `RiskView` (mode, state added to the page's, the click). |

**Classes** (a contract: ids, order, badge kinds `risk-<class>`): `api`, `dependency`,
`sensitive`, `logic`, `test`, `cosmetic`. The first matching class wins, with these rules:
a cosmetic verdict (the semantic provider's exact one) wins over the content rules; a test
path's hunk is `test` unless a dependency changed (its api findings are dropped, the built-in
sensitive findings stay in the reasons and do not raise it, except in `conftest.py`; the
project's `sensitive_calls` always raise); a critical path lifts to at least `sensitive`.

**Built-in critical paths** (a contract: the setting key and its default). `review.default_critical_paths`
(list; `DEFAULT_CRITICAL_PATHS` in `core/review/risk.py` is the same list, a test compares it
with `default_settings.jsonc`) goes to `classify(default_critical=)` through
`RiskProvider.default_critical`, a snapshot `ui/review_assist.install_risk` refreshes on a
change of the setting (None / a non-list: the built-ins, so a wrong value never switches them
off; `[]`: none, the user's choice). Globs as the project's (`path_matches`, case ignored);
`!pattern` excludes. A hunk with a non-comment, non-blank changed line in a match gets the
reason ``in critical path `x` (built-in default)`` as a *sensitive* one (so a cosmetic
verdict and the test-path rule treat it as any built-in finding, unlike a project rule). The
key is in `MACHINE_SCOPE` (`core/settings_scope.py`): an untrusted folder's project layer
cannot empty it; the project rules (`critical_paths` ...) still only raise and are independent
of it. `pyproject.toml` is deliberately not listed: it has no clean "build / index / scripts"
split that a line-based pass could tell from the rest, its dependency sections are the
`dependency` class (`_toml_dependency_lines`) and `index-url` / `[[tool.uv.index]]` are text
signals. Text signals (`_TEXT_ANYWHERE` in every non-prose file, `_TEXT_SHELL` / `_risky_rm`
in scripts: shell / PowerShell / batch suffixes, `.yml` / `.yaml`, Dockerfile / Makefile names;
`_env_secret` in `.env*`; `_NPM_LIFECYCLE` in `package.json`; `_CMAKE`; `_HTML_SENSITIVE`
for `.html` / `.htm`, which skip every other text pattern; `CMakeLists.txt` is not prose)
are bounded quantifiers on a line cut at `MAX_SCAN_CHARS`; `rm` and the env line are parsed
in code, not with a regular expression. `install_requires=` and friends in Python are a
`dep-kw` event (`scan_python`), in `setup.cfg` `_ini_dependency_lines`.
In text mode the project's `sensitive_calls` are matched against every dotted name of a
changed line (`_DOTTED_NAME`, `project_call_reason`), wildcards (`billing.*`) included.
Python signals come from `ast`: `api` = a public def / class / method of a public chain whose
header lines changed and whose signature (args, returns, decorators, bases) differs or which
is gone; additions are not api changes; private modules and test files have none.
`sensitive` = a call whose resolved dotted name (import aliases resolved) is in the built-in
lists or the project's, an import of a sensitive module, a secret-named literal, SQL text.
`dependency` = a dependency file, a dependency section of `pyproject.toml` / `Cargo.toml` /
`package.json` (found in one forward pass over the text), or an import whose top-level
module is not stdlib, not the project's own (`first_party`: folders and `.py` files at the
root and in `src/`, at most 2000 entries looked at, plus the file's own path parts) and not
declared (`parse_declared` over `pyproject.toml` and `requirements*.txt`, read by
`ContextSource`, import names mapped to distributions for the common mismatches; with no such
file the old rule applies: not imported before in that file). Anything unparsed (non-Python, a syntax error, a
side over `MAX_AST_CHARS`) uses `_text_reasons` (regexes on the changed lines, prose files
skipped). Reasons: at most `MAX_REASONS` (5) then "+N more"; each cut at 120 characters.

**Project rules** (a contract): `.untitled/project.json` `"review": {"critical_paths": [],
"sensitive_calls": [], "test_paths": []}`, lists of strings (at most 100 entries of 200
characters and 8 wildcards; other values ignored; `settings_check` reports the types).
Matching never uses a regular expression (`wild_match`, `_segments_match`: loops over
characters / segments), so a pattern cannot stall a thread. They may raise, never
lower a hunk, in an untrusted folder too (they run nothing, so they are not machine-scoped);
`test_paths` therefore only adds a note. The rules of a file's *open project* (deepest open
root, `ReviewService.open_root`) are used; a changed `project.json` is picked up at the
next run of the provider (a diff tab refresh), not pushed.

**The provider** asks the semantic provider for the verdicts (`SemanticProvider.verdicts_for`,
same cache, one analysis at a time behind a lock) so a diff is analysed once; the badge is
`Badge("risk-<class>", "risk: <text>", "<Title>: <reasons>. A heuristic: it never hides a
hunk.")` and a cosmetic hunk gets none (the semantic badge says it). The provider never sets
`collapsed`. A change of the semantic settings runs it again (`ui/review_assist.install_risk`).

**The pane** does not use the channel (it lists files, not hunks): `RiskView.refresh` runs
`triage` for the listing's changes — up to 200 files, 2 MB per file, 25 s, each file in
`asyncio.to_thread`, stopped by a `threading.Event` when a newer listing replaces it — and
calls the *same* `RiskProvider.risks` the badges come from. Nothing is added to the DIFF
page's protocol. Page messages: `{"type": "group", "value": "file"|"risk"}` and `{"type":
"risk", "index": n, "gen": g}` (an index into the listed hunks of list `g`; the host maps it
to the file and line, so the page names no path, and ignores a click whose `gen` is not the
current list's); the state gains `grouping` and, in risk mode, `risk:
{busy, note, groups: [{kind, title, count, more, items: [{i, rel, start, end, side,
reason}]}]}`. A click calls `AgentReview.open_diff(path, reveal_line=, reveal_side=)` like a
tour step. The mode is the window's choice (`review.group_by_risk` / `review.group_by_file`,
or the page's switch), else the setting `review.default_grouping`; a listing whose `signature` (checkpoint,
each file's recorded digest and stat, the project's rules and dependency files) is the last
one's is not analysed again, and the list on screen stays until the new one is there. Saving
`project.json`, `pyproject.toml` or a `requirements*.txt` runs the provider again in the open
tabs (`ui/review_assist.install_risk`).

Tests: `tests/core/test_review_risk.py` (vectors per class, project rules, caps, fallbacks),
`tests/core/test_review_triage.py`, `tests/services/review/test_risk_provider.py`,
`tests/ui/diffview/test_risk_channel.py` (real provider through the channel, no window),
`tests/ui/test_agent_risk.py` (the pane's `triage`, no window); GUI (CI):
`tests/ui/test_agent_risk_scenarios_ui.py`.

## The Agent changes pane

The pane is a page of its own (`agent_changes.js`) listing files, not hunks. What it needs
from the review assist it takes without a second protocol and without the DIFF tab's
channel: the tour comes from the guide store, and "by risk" calls `RiskProvider.risks` — the
very function the `risk` provider's badges come from — on the facts of each listed file
(`ui/agent_changes/risk.py`, [Risk triage](#risk-triage-provider-risk-order-40)). A provider
that wants to feed the pane the same way exposes a plain function next to `annotate`; the
page's messages stay the pane's own. The DIFF tab of an agent change (source kind `agent`)
gets the channel like every diff tab.
What a *turn* is, the pane's turn chooser and its size counter are in
[agent-changes.md](agent-changes.md#the-pane-uiagent_changespanepy-reviewpy-workpy); "by risk"
lists the turn's own change when a turn is shown.

## The agent's review guide

A Claude Code terminal gets the guide through MCP, not through a file or a shim:

| Piece | Where |
|---|---|
| Schema v1, validation, anchors, tour | `core/review/guide.py` (pure) |
| The tool: definition + `handle(arguments, GuideContext)` | `services/review/guide_tool.py` (no HTTP: other agents register the same tool on their transport) |
| Store (latest per terminal, one per matched turn; bounded in memory) | `services/review/guides.py`, `App.review_guides`; keyed by window scope (`ask_scope(frame)` = `Bridge.question_scope` = `GuideContext.scope`), terminal ids are per window; `for_file` (diff annotations) and a checkpoint match span windows, `for_terminal` / `drop_terminal` do not |
| Provider `guide` (order 30) | `services/review/guide_provider.py` |
| Second tool on the same endpoint: `answer_review_question` | [below](#ask-the-agent-about-a-hunk) |
| MCP protocol subset | `services/claude_bridge/mcp_http.py` |
| HTTP, auth, caps | `hook_server.HookServer` (the hook listener, path `/mcp/<terminal id>`) |
| Launch flags | `core/claude_hooks.claude_argv` (`--mcp-config`, `permissions.allow`) |
| Tour, commands | `ui/agent_changes/review.py` (`tour_*`), `review.next_tour_step` / `review.prev_tour_step` / `review.copy_agent_instructions` |

**Schema v1 (a contract).** `summary` (required string), `order` (<= 30 items: `{path, start?,
end?, why?}` or a path string), `notes` (<= 60: `{path, start, end?, text}`), `attention`
(<= 10 strings), `turn` (a checkpoint id, normally omitted; only a known id files the guide
under that turn). Texts go through `clean_text` and are cut (summary 2000, note about 3900,
why 200, attention 300 UTF-16 units). Every path must resolve **inside the project**
(`resolve_path`: `..`, other drives, shares, other WSL distributions are refused, mapped WSL
paths accepted) or the whole guide is refused with short errors (`GuideError.errors`, at most
8, input quoted at most 40 characters); nothing is kept then. The answer to the model is
`Review guide received: N notes on M files.` or the errors (`isError`).

**Anchors.** A note is shown on the first hunk whose new-side lines overlap its range. It is
`outdated` when the digest of its lines changed since the guide arrived (taken from the file
when the call was handled; files over 4 MB or outside the project are not read) or the hunk's
removed + added lines differ from what the note first saw (remembered in the store).

**Endpoint.** MCP over plain HTTP, JSON bodies only (no event streams). `POST`: `initialize` (the client's protocol
version when in `PROTOCOL_VERSIONS`, else the newest; `Mcp-Session-Id` issued, not enforced),
notifications and client responses -> 202, `ping`, `tools/list`, `tools/call`; other methods
(`server/discover`) -> JSON-RPC -32601; bad JSON -> 400 / -32700; batches -> 400 / -32600.
`GET` -> 405, `DELETE` -> 200. Same bearer token (`U3K_HOOK_TOKEN`), header / body / read-time
caps and connection limit as the hooks; a request with an `Origin` header -> 403. The listener
is bound when the hooks or the guide are on (`BridgeEndpoint.hooks_events`, `.guide`); a
guide-only listener answers hook paths with 404. `review.agent_guide` / `review.enabled` are
asked per request (off -> 404) and decide the flags of terminals started afterwards.

The `permissions.allow` rules `mcp__untitled3000__submit_review_guide` and
`mcp__untitled3000__answer_review_question` in the `--settings` document are **not verified
in a real interactive session**.

## Ask the agent about a hunk

> **Since 0.10.0 a question is a review thread** (`origin: "ask"`, see "Agent review threads"
> below): the question store (`questions.py`), `ask_tool.py`, `Question` and `parse_answer` of
> this section are gone. What stays: the prompt (`core/review/ask.py` `prompt_text`, the id
> `q` + 6 hex), the `answer_review_question` wire (schema v1, now handled by
> `thread_tool.handle(legacy=True)`: the answer is a message of the thread), the provider `ask`
> (action + notes of ask threads on non-agent diffs) and the lifecycle of the prompt
> (`ClaudeActions.ask_review`: the thread is created when the prompt went out; a waiting prompt
> that is dropped takes it back). The text below describes the 0.9.x implementation.

User side: [review-assist](../user/review-assist.md#ask-the-agent-about-a-hunk).

| Piece | Where |
|---|---|
| Schema v1, validation, the prompt text, the notes | `core/review/ask.py` (pure) |
| The tool: definition + `handle(arguments, AskContext)` | `services/review/ask_tool.py` (no HTTP; answers with `guide_tool.ToolResult`) |
| Question store (per terminal, bounded, expiring; in memory) | `services/review/questions.py`, `App.review_questions` |
| Provider `ask` (order 50): the action and the notes | `services/review/ask_provider.py` |
| MCP: the second tool of the same endpoint | `services/claude_bridge/server.py` `Bridge._mcp` (`questions=` the store; host hook `question_answered`, optional) |
| Prompt box + handover | `ui/bridge/actions/actions.py` `ClaudeActions.ask_review` (the existing prompt box and `send`) |
| Command, button handler | `review.ask_agent` (`ui/commands/review_cmds.py`) and `ui/diffview/ask.py`; the provider's `on_action` posts to `ui/review_assist.ask_in_active_window` |

**Lifecycle.** The action's `on_action` (loop thread) hands the hunk to the UI (`on_ask`, posted
to the GUI thread); `review.ask_agent` ends in the same `ask_hunk`. `ClaudeActions.ask_review`
picks the target (`with_target`: the only / the active Claude Code, no terminal -> the usual
status hint), makes a question id (`q` + 6 hex digits), opens the prompt box prefilled with
`prompt_text` (`Review question q3fa81c about a change in src/a.py lines 30-31. Answer it with
the `answer_review_question` tool (question_id: q3fa81c) ... My question: `) and sends the
typed text with `send` (the `@path#L..` reference, `claude.auto_submit`, waiting while busy,
the replace / append choice are unchanged; a pure deletion has no reference: its lines are of the
old version). An unchanged prefill is not sent. The `Question` (window scope, terminal,
project, file key, side + changed lines, the hunk's content digest) is added to the store only
when the prompt actually went out: `send(..., on_delivered=)` calls back for `sent` and
`queued` (also after the "input is not empty" choice; Cancel and a refused delivery keep
nothing). A queued prompt's question is tracked per terminal and removed again when the
terminal reports the waiting prompt `dropped` (replaced), `cancelled` or `expired`, or a sent
one `failed` (`ClaudeActions._forget_question`). If the typed text no longer contains the
question id the prompt is sent but no question is kept (status bar: the answer cannot be
linked). With the question added the ask provider runs again: the hunk shows the note *Asked -
the answer will appear here; see the terminal*. The agent's call arrives on the loop (`ask_tool.handle`):
the answer is cleaned and cut, the question is looked up **by window, terminal and project**
(terminal ids are per window: `Question.scope`, `Bridge.question_scope`, `ask_scope(frame)`), the
answer is stored, the host is told on the GUI thread (`question_answered` ->
`ask_changed` -> `registry.changed("ask")`) and the note becomes `Answer: ...`. A question is
removed when its terminal closes (`_target_removed`), when it is older than 12 hours
(`MAX_AGE_S`) or by the bounds (30 per terminal, 16 terminals; the oldest first).

**Notes and anchors.** The note sits on the first hunk whose new-side lines (old side for a
deletion) overlap the question's lines, with the guide's rules: `outdated` when the hunk's
removed + added lines (`hunk_digest`) differ from the digest taken when the question was asked.
The question's own hunk always stays its anchor: an answer that names a file and lines
(`alt_*`) shows at the question as `Answer (about file:lines): ...` and **also**, plainly, on
the first hunk those lines touch in the diff that is open (digest taken the first time it is
seen); lines no hunk touches, or a file without a diff, change nothing. A question no hunk
touches any more shows nothing.
**Caps.** The merged annotation of a hunk is capped (`MAX_NOTES` 20, `MAX_ACTIONS` 4, note
text per diff `MAX_NOTE_TOTAL`): with many notes from other providers the ask note, or the
button when the other providers already offer four actions, can be dropped by `combine` (the
earlier providers win; `ask` is last, order 50). The
provider gives nothing when `review.agent_guide` / `review.enabled` is off or the diff has no
file on disk (`DiffFacts.worktree`).

**Terminal identity is not a security boundary.** The terminal id of a call comes from the
URL (`/mcp/<terminal id>`) and the bearer token is shared by every terminal of the endpoint,
exactly as for the guide: scoping a question to its terminal prevents mix-ups between agents,
not a hostile process that holds the token (it can name any terminal of the endpoint).

**Tool schema v1 (a contract).** `answer_review_question(question_id: string <= 32 chars
[A-Za-z0-9_.:-], answer: string, path?: string, start?: int >= 1, end?: int)`; `path` needs
`start` (`end` defaults to it) and the other way round. `answer` is cleaned (`clean_text`) and
cut at `MAX_ANSWER` (3900 UTF-16 units: the note cap minus the prefix; the model is told when
it was shortened); `path` must resolve inside the project like the guide's (`resolve_path`,
WSL mapping included). The description tells the model to call it only for a prompt that names
a question id. Answers to the model: `Answer received for question <id>.`; an unknown /
expired / foreign / already answered id -> `isError` with a short text ending in "answer in
the terminal instead"; bad arguments -> `isError` with up to 8 errors (input quoted at most 40
characters), nothing kept.

**Tests.** `tests/core/test_review_ask.py`, `tests/services/review/test_review_ask_service.py`,
`tests/services/claude_bridge/test_mcp_endpoint.py` (real listener: both tools listed, an
answer reaches the store and the host), `tests/ui/diffview/test_ask_channel.py` (real provider
through the channel, no window), `tests/ui/test_review_ask_actions.py` (which prompts keep their
question; real `ClaudeActions` over a fake frame and terminal, no window); scenario GUI tests `tests/ui/test_review_ask_scenarios_ui.py`
(CI).

## Agent review threads (0.10.0)

> **Status.** Implemented: the model (`core/review/threads.py`), the store
> (`services/review/thread_store.py`), the tools (`thread_tool.py`; `answer_review_question`
> also answers a thread id), the agent diff UI (`ui/diffview/threads.py`, `threads_host.py`,
> `threads_cmds.py`; prompt: `ClaudeActions.review_thread`), the count in the Agent changes
> list (`PaneModel.threads`), commands `review.comment_lines`, `review.show_threads`,
> `review.copy_thread_markdown`, `review.next_thread` / `review.previous_thread`. **Ask the agent is
> on the same store** (`ask_review` makes an `origin: "ask"` thread when the prompt went out;
> `services/review/questions.py` and `ask_tool.py` are gone; `answer_review_question` is served
> by `thread_tool.handle(legacy=True)`; `AskProvider` renders the notes of ask threads on
> non-agent diffs, `core.review.ask.annotate_threads`). Thread files are loaded off the GUI
> thread (`App.load_review_threads`) with the live checkpoints, when a diff tab or the Agent
> changes list first needs them.
> The design below replaces the in-memory question store of [Ask the agent about a hunk](#ask-the-agent-about-a-hunk) with **one store**
> for questions and threads and generalises the tool `answer_review_question`.

Goal: talk with Claude Code about its changes through comments on the diff, like review
threads in a merge request: the user comments on lines of an agent diff, the agent answers as a
reply in the same thread, the user replies again, resolves / reopens.

### Pieces

| Piece | Where |
|---|---|
| Model, anchoring, digests, the reply tool's parser, prompt + Markdown text (pure) | `core/review/threads.py` |
| Store: files, index, awaiting-reply state, pruning hook | `services/review/thread_store.py` (`ThreadStore`, `App.review_threads`) |
| The tool: definition + `handle(arguments, ThreadContext)` | `services/review/thread_tool.py` (no HTTP, answers with `guide_tool.ToolResult`) |
| MCP: third tool of the same endpoint; `answer_review_question` keeps its name and calls the same store | `services/claude_bridge/server.py` `Bridge._mcp` (`threads=`; host hook `thread_replied`, optional) |
| The diff page side: threads as the page's existing `threads` items and ops `comment` / `reply` / `resolve` for an agent diff | `ui/diffview/threads.py` (own file; `ui/diffview/agent.py` only wires it) |
| Prompt box + handover | `ui/bridge/actions/actions.py` `ClaudeActions.ask_thread` (next to `ask_review`, same `with_target` / `send` / `on_delivered`) |
| Provider `ask` (Ask the agent notes) | `services/review/ask_provider.py`, reads the thread store |

### The data model

A **thread** is an anchor plus an ordered list of messages.

```
Thread   id          "t" + 8 hex (new threads) or "q" + 6 hex (made by Ask the agent); [A-Za-z0-9_.:-]{1,32}
         origin      "comment" (a review thread) | "ask" (an Ask the agent question)
         path        project-relative, "/" separators, spelt as on disk (as the hunk key's path)
         scope       {"kind": "agent", "checkpoint": "cp-…", "until": "cp-…" | null}
                     | {"kind": "file", "was": "cp-…" | null}     (any other diff / detached)
         side        "new" | "old"      (old: a pure deletion or a comment on removed lines)
         start, end  1-based, inclusive, on that side when created
         lines       the text of those lines when created (at most 40 lines of 400 chars, for
                     display); digest: of the whole text, see below
         messages    [Message] (1..100)
         resolved    bool, resolved_t: unix seconds | null
         created, updated, rev
Message  id          6 hex (random, unique in the thread)
         author      "user" | "agent"
         t           unix seconds
         text        <= 3900 UTF-16 units (user: same cap), no control characters except \n \t
         about       optional {"path", "start", "end"}: the lines an agent reply says it is
                     about (the `alt_*` of an Ask the agent answer)
```

Not persisted (memory, per process): **awaiting** = `(window scope, terminal id, since)` of the
prompt the editor sent for a thread and not yet answered. It is what makes a call of the agent
acceptable: the rule of Ask the agent (a reply only from the terminal the prompt went to, of the same
window and project, within 12 hours) with **up to 3 agent replies per user prompt**
(`MAX_REPLIES`: the agent may answer, fix, then say so); the third reply clears *awaiting*,
and the user's next message sets it again with a fresh count. An unsent or dropped prompt keeps no
awaiting state (`on_delivered`; a waiting prompt that is replaced, cancelled, expires or fails
takes its message back: `ClaudeActions._forget_thread` → `ThreadStore.retract_last_user`); the
message the user typed is kept only when the prompt went out. A user reply in a **resolved**
thread reopens it (`set_resolved(id, False)`) before the prompt is armed: the store refuses an
agent reply to a resolved thread. A terminal that closes clears its awaiting states
(`drop_terminal`); the thread stays, except a question nobody answered, which goes (the open
diffs refresh).

**Digest** (a contract): `sha256("u3k-review-thread-v1\0" + n + "\0" + part(line)...)` of the
anchor's lines (n = their count, `part(s)` = `len(utf8(s)) ":" utf8(s)` as in the hunk key),
first 32 hex digits; at most 500 lines are digested (a longer range cannot be commented on).
No line numbers.

**Placement** in a diff of the same file (`place(thread, facts)`, pure): (1) the lines
`start..end` of the thread's side hold the same digest → *placed* there; (2) else the block
is searched in that side of the diff's file: the occurrence nearest to `start`, only if it is
unique within a window of 2000 lines → *placed* (moved); (3) else *outdated*: shown at the
stored line numbers clamped into the diff when the diff is the thread's own range, with the
**new code next to it** (the current text of those lines, in the wire item's `current`);
otherwise an orphan (the page's orphan block, excerpt = `lines`). A thread is offered to the
diffs of its own range (`checkpoint` / `until`), to any agent diff of that file where step 1
or 2 finds it, and — scope `file` (detached or from a non-agent diff) — likewise to any
diff of the file.

### The store file (a contract, version 1)

One JSON file **per thread**, so two windows (or processes) never rewrite each other's threads:

```
<project>/.untitled/local/review-threads/<thread-id>.json     eligible project
<data>/review-threads/<project-id>/<thread-id>.json            otherwise
```

Same place rules as `agent-changes` (`LocalState.store_dir(root, "review-threads", writing=…)`:
the project folder when eligible, a failed write switches to the data folder, no link or
junction on the way, both places are read, the copy with the larger `rev` wins).

```json
{"version": 1, "id": "t3fa81c2d", "origin": "comment", "path": "src/app.py",
 "scope": {"kind": "agent", "checkpoint": "cp-1765…-ab12…", "until": null},
 "side": "new", "start": 22, "end": 25, "digest": "…", "lines": ["…"],
 "resolved": false, "resolved_t": null, "created": 1765…, "updated": 1765…, "rev": 4,
 "messages": [{"id": "9f0a1c", "author": "user", "t": 1765…, "text": "Why three retries?"},
              {"id": "c41e07", "author": "agent", "t": 1765…, "text": "…",
               "about": {"path": "src/app.py", "start": 30, "end": 31}}]}
```

Written atomically (temp file + replace) on one worker thread, never on the GUI thread; a
save reads the file again: if its `rev` is higher than the loaded one the messages are merged
(union by message id, ordered by `t`; `resolved` / `resolved_t` of the side with the higher
`rev`, this process's on a tie), then `rev` grows. A file that is corrupt, of another `version`, over 256 KB or nested too deep is moved
to `<id>.json.bak` and skipped. **Everything read from a file is untrusted** (a project folder
can arrive with someone else's `.untitled/local/`): `clean_text` + the caps above on load, the
path must resolve inside the project, unknown fields are ignored. Nothing from a file is ever
executed or sent anywhere except in a prompt the user sends by hand. Bounds: 300 threads per
project (resolved first, oldest `updated` first; a 301st *open* thread is refused with a status
message), at load (`ensure_loaded`) every **resolved** thread whose `resolved_t` is older than 30 days is
deleted, whatever its scope (an open thread never ages out).
The files are **not signed** (decided): caps + untrusted handling are enough, the text is
never acted on.

**Migration of Ask the agent.** The questions are **in memory only today** (`QuestionStore`, nothing on
disk), so there is nothing to convert on disk and no file format predates version 1. In memory
a question becomes a thread with `origin: "ask"` (id `q…` as before, so a prompt sent by the
previous code path is still answerable), `messages[0]` = what the reviewer typed after the
prompt's prefill (or `(asked in the terminal)`), the hunk's changed lines as anchor and, with
`answer_review_question`, a second message by the agent (`about` = the old `alt_*`). A question
on a non-agent diff gets scope `file`. Differences the user sees: a question now **persists** with its project until resolved (no 12-hour
expiry of the *note*; only the ability to answer expires) and can be followed up.

### Pruning

`AgentChangesService.prune` reports the dropped checkpoint ids to the store
(`ThreadStore.checkpoints_pruned(root, ids)`, called from the same place the service
deletes the files): a **resolved** thread whose `checkpoint` or `until` is in the set is
deleted; an **open** one stays: its scope becomes `{"kind": "file", "was": "<checkpoint>"}`
and it is placed by its lines' content from then on (outdated when they changed). A
checkpoint dropped while the editor was closed is found at load (`checkpoint` no longer in the
store) and treated the same.

### The tool `reply_review_thread` (schema v1, a contract)

`reply_review_thread(thread_id: string <= 32 chars [A-Za-z0-9_.:-], text: string, path?: string,
start?: int >= 1, end?: int)`. `path`, `start`, `end`: as in `answer_review_question` (the lines
the reply is about; `path` needs `start`, `end` defaults to it; `path` must resolve inside the
project, WSL mapping included).

* `text` is cleaned (`clean_text`, multiline) and cut at 3900 UTF-16 units (the model is told
  when it was shortened); empty → error.
* The agent cannot resolve or reopen a thread, edit or delete a message: only add one.
* Result: `Reply added to thread <id>.` (+ ` The text was shortened to N characters.`).
* Errors (`isError`, short text for the model; nothing kept): bad arguments (up to 8, input
  quoted at most 40 characters); unknown thread; thread is not awaiting a reply from this
  terminal / window / project (also: already replied 3 times to this prompt, prompt older than 12 hours)
  ending in "reply in the terminal instead"; thread resolved ("the user resolved this
  thread; reply in the terminal"); thread has 100 messages.
* `answer_review_question(question_id, answer, …)` is unchanged on the wire and in its
  descriptions; it looks the id up in the same store and adds an agent message (`answer`
  → `text`, `path/start/end` → `about`), under the same rules. Both tools accept both kinds
  of ids; their descriptions tell the model which prompt names which.
* Caps of the call: the endpoint's request cap (as the guide), 3900 units per text.

The host hears about a reply on the GUI thread (`BridgeHost.thread_replied(bridge, thread)`,
optional, as `question_answered`) → `registry.changed("threads")` → the page's `threads`
message and the pane's counts. Scope: the store's awaiting key is
`(Bridge.question_scope, root key, terminal)` — the per-window scope of questions and guides.

### The prompt the editor sends

Opened by *Comment* on the page's *Reply* (a thread with the agent as addressee) or by the
Agent changes list; target terminal chosen as for the other Claude actions (`with_target`).
The prompt box is prefilled with the block below and the cursor at its end; the reviewer
types the message after `My message:` (the typed part becomes the thread's user message; an
unchanged prefill is not sent; if the thread id was deleted from the text the prompt is sent
but the reply cannot be linked: status message, nothing awaiting). The thread is **created
when the prompt went out** (`on_delivered`), as questions are.

```
Review thread t3fa81c2d about a change in src/app.py lines 22-25
(checkpoint at 14:02, `agent` diff). Reply with the `reply_review_thread` tool
(thread_id: t3fa81c2d) so the reply shows in the editor's diff view, and say it here
briefly as well.
Thread so far:
[you, 14:05] Why three retries?
[claude, 14:06] …
My message:
```

The new first thread has no "Thread so far". The lines are named with the `@path#L22-25`
reference the other prompts already carry (`send` adds it). **Size cap** (`MAX_PROMPT_CONTEXT`,
6000 characters): the thread so far is built newest first until the cap, messages cut at 1200
characters each; the first message is always kept; omitted ones are replaced by a line
`[… N earlier messages omitted]`. The history of the user's own side is the user's text; the
agent's earlier replies are untrusted text echoed back into the prompt, so they are cleaned
again and fenced as quoted lines (each line prefixed `> `) — the sender label is the
editor's, never the text's.

### Markdown export

*Copy Thread as Markdown* (`review.copy_thread_markdown`, entry in the thread's menu and the
list): to the clipboard only, nothing is posted. Format:

```
**src/app.py:22-25** (checkpoint 14:02, resolved)

> ```
> <the anchor lines, at most 12>
> ```

**You** (2026-12-17 14:05): Why three retries?

**Claude** (2026-12-17 14:06): …
```

User text is as typed; agent text is as stored (cleaned). Outdated threads add a line
`(outdated: the code changed)` and the current lines.

### UI

* Agent diff tabs only for review threads (the page's *Comment on Line / Selection…* flow, thread blocks,
  reply, resolve / reopen already exist for merge requests; `ui/diffview/threads.py` supplies
  the same `threads` / `orphans` items and the ops through the controller's `init_extras`,
  caps `comment` and `resolve`; no suggestions, no pending review, no edit / delete in v1).
  A comment on rows spanning hunks is allowed (agent diffs have no such limit); the anchor is
  the rows' lines on one side.
* Every user message of an agent thread is a prompt: *Comment* / *Reply* open the prompt box
  (above), so the user can edit what is sent; the message appears in the thread when the
  prompt went out (as "sent"), the agent's reply when the tool call arrives.
* A comment needs a Claude Code terminal (no local-only notes in v1): without one the
  command does nothing and its status text says why.
* The prompt is typed as one bracketed paste (`ui/terminal/prompts.py` `paste_payload`), so
  the multi-line prefill reaches the terminal intact (a non-GUI test checks it).
* A thread list per diff tab (`review.show_threads`, `review.next_thread`,
  `review.previous_thread`) and the number of open threads per file in the Agent changes list
  (`AgentPaneModel.threads`, from the store's index: no I/O on the GUI thread).
* Ask the agent on agent diffs: an `ask` thread shows as a thread (not also as a hunk note, to avoid
  duplicates); on other diffs the provider `ask` keeps the note (*Asked …* / *Answer: …*,
  `outdated` as today) read from the same store.
* New context keys / commands / settings: none beyond the commands above (named
  `review.*`, titles + docstrings, `gen_docs.py`); no new setting.

### Tests

`tests/core/test_review_threads.py` (digest, placement, prompt cap, Markdown),
`tests/services/review/test_thread_store.py` (files, merge, bounds, pruning, awaiting rules),
`tests/services/claude_bridge/test_mcp_endpoint.py` (real HTTP, stand-in agent: both tools
reach the one store), scenario GUI tests `tests/ui/test_review_threads_scenarios_ui.py` (CI).

## Tests

- `tests/core/semantic_diff/` — Python vectors (cosmetic, rename, moved, fallbacks, and the
  negative vectors that must never be cosmetic), a mutation test over the editor's own
  modules (a mutation that changes the tree is never cosmetic; a layout change is);
  `tests/services/review/test_semantic_provider.py` — badges, folds, cache, cancellation,
  settings, registration; `tests/ui/diffview/test_semantic_channel.py` — the real provider
  through the channel (no window); `tests/ui/test_agent_diff_others.py` — the other files of an
  agent change; GUI: `tests/ui/diffview/test_semantic_tab.py`.

- `tests/core/test_review_annotations.py` — cleaning, tokens, facts, merge order / caps /
  bad entries / hostile text, line marks (bounds, caps, several providers), wire form.
- `tests/services/review/test_review_providers.py` — registry order, ids, listeners,
  failing / slow / wrong providers, cancellation, actions.
- `tests/ui/diffview/test_annotations_channel.py` (no window) — the controller + channel
  with a fake host and `tests/fake_review.FakeProvider`: init field, late message, versions,
  cancellation on a new document and on close, `review.enabled`, `changed` / unregister,
  `hunkAction` and its refusals.
- `tests/services/review/test_current.py`, `tests/ui/diffview/test_current_sources.py` — "is
  the new side the current file?": texts, encodings, limits; the real git / agent / history
  sources.
- `tests/ui/diffview/test_review_js.py` (node) — `review.js` with hostile text parsed back
  with Python's HTML parser: only the page's tags / attributes, the text intact; line marks:
  the checks, the marks of a row, several on one line.
- GUI (`-m gui`, CI): `tests/ui/diffview/test_review_assist_tab.py` — a real diff tab with
  the fake provider: badges, notes, folded hunk, *Show lines* / *Collapse*, *Mark reviewed*,
  the setting off, cancellation when the tab closes, line marks of two providers;
  `tests/ui/diffview/test_diff_page.py` — the rendered line marks (both layouts, folded
  hunks, scrolling, copying, a message with only marks).

## Reviewed state (the `reviewed` provider, order 10)

| Module | What |
|---|---|
| `core/review/state.py` | `hunk_key`, `ReviewState` (marks, counts, `prune`, `prune_age`, `cap`, file form). Pure. |
| `services/review/state_store.py` | `ReviewStore` (files), `ReviewService` (project lookup, states loaded once off the GUI thread, `set_reviewed`, saves on one worker thread). |
| `services/review/reviewed.py` | `ReviewedProvider`, `set_keys` / `set_hunks` (what `on_action` and the commands call), `unreviewed_staged` (the commit warning). |
| `ui/diffview/reviewed.py` | The `review.*` command bodies, context keys, status text; work on the channel's merged annotations. |
| `ui/reviewed/subsystem.py` | The status field `review_state`, the context keys. |
| `App.review_state` | The service, made on first use; a change posts `registry.changed("reviewed")`. |

**Hunk key** (a contract): `sha256("u3k-review-hunk-v1\0" + part(path) + "-" + n + "\0" +
part(removed line)... + "+" + m + "\0" + part(added line)...)`, first 32 hex digits, where
`part(s)` = `len(utf8(s)) ":" utf8(s)` and `path` is relative to the deepest open project root
(`/` separators, spelt as on disk) — the **git repository** containing the file, else the
deepest open project root, else the source's own path; opening a sub-folder in another window
changes nothing. No line numbers, no context. A
diff's file comes from `DiffFacts.worktree` (so an agent diff, which names a file by its base
name, still gets the same key); hunks with no changed line get no annotation.

**Store file** (a contract): `<user data>/review/<id>.json`, where `<id>` is
`core.history_policy.project_id` of that repository / root (`_noproject` without one; the
local history's own ids are untouched):
`{"version": 1, "hunks": {"<key>": {"t": <unix seconds, marked or last seen>, "p": "<path>"}}}`.
Written atomically; a file that is corrupt, not version 1, nested too deep or over 16 MB is
moved to `<id>.json.bak` and the project starts empty. A file that exists but cannot be read
(OS error after 4 tries) makes the project read-only for the session: marks live in memory
and are never saved over it. A save reads the file again and merges: union of marks, newer
time wins, keys this process unmarked since its last save stay removed (tombstones);
marks added by another process are not loaded into this one's memory. The last save at exit
runs through the worker, waiting at most 10 s. On load marks older than 90
days and beyond 50 000 (oldest first) are dropped; a mark seen in a shown diff is refreshed
once a day. `ReviewState.prune(live)` exists for a caller that knows the keys of *every*
current diff; nothing calls it, because one diff cannot tell (a hunk marked in an agent diff
is absent from the working tree diff).

**Counts.** The channel computes `(reviewed, with a state)` when it merges (one pass over the
annotations it already holds) and tells the tab through `on_counts`; the status field and
context keys read that — no rescan, no hashing on the GUI thread.

**Commit warning.** `ui/git/bridge.py` `commit`: with `review.enabled` and
`review.warn_on_commit`, inside the commit's coroutine (so off the GUI thread) and before the
commit empties the index: `git diff --cached -U3` → `unreviewed_staged` (keys hashed on a
worker thread, the project's state loaded on demand) with a 5 s limit (`REVIEW_CHECK_S`),
then the commit; the status message says "— N unreviewed hunks". A failure is only logged. A
file with non-ASCII changed lines is decoded with the encoding the diff tab detects for the
staged file (`core.diffdoc.line_text`), so the keys match; over 5 MB of changed lines the check
is skipped ("too large to check"); on a timeout the hashing thread is told to stop.

**`review.mark_file` and folds.** Like the line operations, it never marks unseen hunks:
when a provider collapsed hunks, the first call sends the page `{"op": "openFolds"}` (opens
every folded hunk) and a status message; the second call acts (`AnnotationChannel.folds_shown`,
reset by a new document). **Keys** (diff tab only, `diff_focus`): Ctrl+K Ctrl+M mark hunk,
Ctrl+K Ctrl+Shift+M unmark, Ctrl+K Ctrl+J / Ctrl+K Ctrl+Shift+J next / previous unreviewed.

**Editor marks** (`ui/git/review_marks.py`, `EditorReviewMarks`, one per window's `GitBridge`).
An editor tab of a file that differs from HEAD shows a dot in the gutter and a bar on the
minimap at the first line of each hunk not marked reviewed. Not on the keystroke path: the
bridge calls `refresh(view, doc)` after the change gutter was painted (`_gutter_tick`), on
save, when the repository status changed (`_on_repo_changed`), and `refresh_all(force=True)`
runs when `registry.changed("reviewed")` fires (`App.review_providers.subscribe`, made on
first use) or `review.enabled` / `review.editor_marks` change. The job (`run_async`, off the
GUI thread): `git diff -U3 HEAD -- <file>` (the *file on disk*: a tab with unsaved edits,
a large file, an untracked / ignored / unmerged file or one without a status entry shows no
marks and runs no job) → `unreviewed_hunks` → the first changed line of each unreviewed hunk
(`Hunk.first_change_line`). The result carries a generation number and the view's
`change_counter`; a stale one is dropped. The key of a refresh is `(change_counter,
base_key, HEAD oid)`: the same key is not recomputed.

*Bounded work.* A window runs at most `MAX_JOBS` (4) `git diff` jobs at once (an
`asyncio.Semaphore` inside the job); each document has one job (`GitDoc.review_job`, a new
refresh cancels the old one); a burst is coalesced per document with
`dispatcher.post_latest`. Each document caches `HunkCache` (the version key, the review
project, every hunk's content key and first line): when marks change
(`registry.changed("reviewed")`) the cache is asked which keys are unmarked
(`unmarked_indices`: set lookups on the GUI thread) — no `git diff`, no hashing. A new diff
runs only when the key changed. `hide()` forgets the key (so the same version shows again
from the cache) and cancels the job; while the tab has unsaved edits it keeps the plugin
column's width if only our dots needed it, so the text does not jump.

*Known edge.* The editor diffs against HEAD, the diff tab's *working* diff compares the
working tree with the index. A staged hunk next to an unstaged one can merge into one HEAD
hunk whose changed lines (and so key) match neither tab's hunks: it shows as unreviewed
until the staged part is committed or the rest is staged. Nothing handles
this on purpose. Off (`review.editor_marks` false or
`review.enabled` false): nothing is computed, existing marks are removed.

`diff_hunk_keys` in `services/review/reviewed.py` is the **one** key computation: the commit
warning (`unreviewed_staged`) and the editor (`unreviewed_hunks`) both call it, with the
decoding of the diff tab (`read` gives the bytes of the diff's new side: the index for the
staged diff, the working file for the editor). Do not hash hunks anywhere else.

Look: the gutter dot is a cell of the plugin margin column with the owner
`("untitled3000", "review")` (`ui/plugins/margins.py`: tooltip, edits move it with its line,
styles per theme; there is no free marker number, and a margin text style in the git change
margin would clash with that column's text), colour theme key `review_unreviewed`. The minimap
bar is indicator 15 (`ui/editor/review_decor.py`): hidden in editors, a full box in the
minimap (`ui/minimap.define_shared_decorations`). The column shows with `MARGIN_PLUGIN`'s
width only while a tab has marks.

**Tests.** `tests/core/test_review_state.py`, `tests/services/review/test_review_state_store.py`,
`tests/ui/diffview/test_reviewed_channel.py` (real provider, no window); scenario GUI tests
`tests/ui/diffview/test_reviewed_scenarios_ui.py` (CI); editor marks:
`tests/services/review/test_editor_marks.py`, `tests/ui/test_review_marks.py` (no window),
`tests/ui/test_editor_review_marks_ui.py` (scenario GUI tests, CI).

## Running the tests with coverage (`review.run_coverage`)

The producing side of the coverage marks; the provider that reads the files is separate.

| Module | What |
|---|---|
| `services/review/coverage_run.py` | The steps (`run_coverage`), `resolve_target`, `prepare`, `parse_extra_args`; the seam `Target` with `LocalTarget` and `WslTarget` (`PlainTarget` = the defaults). wx-free. |
| `services/review/coverage_docker.py`, `core/review/coverage_command.py` | The Docker target (`resolve_docker_target`, `DockerTarget`) and the pure part: the test command -> `coverage run ...`, the launcher / killer programs. |
| `ui/coverage_run/controller.py` | The window side: checks before a start, Debug Console output through the `Dispatcher`, the status field, cancel / close. |
| `ui/coverage_run/commands.py`, `subsystem.py` | `review.run_coverage`, `review.cancel_coverage`; the status field `coverage_run` (click = cancel); workspace hook (switching away ends the run), `on_close`. |

**Steps** (all through `services/dap/build.run_build`, so the output streams and `stop` kills the
process tree): probe that coverage and pytest import in the project's Python (never installs) ->
`coverage run -m pytest <review.coverage_command>` (or the command of `review.coverage_test_command`, see below) -> `coverage combine` when `.coverage.*` files
exist -> `coverage json -i --fail-under=0 -o coverage.json.new` (a `fail_under` in the project's
config must not fail the step; `-i` tolerates a vanished source file). A report is made for exit
codes 0 and 1 only (`REPORT_CODES`: one rule for every target and test command; for a command that
is not pytest a failing run is 1 as well, and `_tests_message(pytest=False)` words the rest). `coverage.json` is replaced first, `run.json` last: a reader that sees
the new report with the old `started` only errs towards "stale".

**Contract with the reader** (`.untitled/local/coverage/`): `coverage.json` = `coverage json`
output; `run.json` = `{"started": <epoch seconds>}` taken just before the tests start;
`.coverage` = the data file (`COVERAGE_FILE`). After a report the controller calls
`registry.changed("coverage")` when the review providers' registry exists.

**File work** (`_clear_data`, `_write_started`, `_publish` ...) runs in `asyncio.to_thread`, never on
the shared loop (a `\\wsl.localhost` folder is slow); `.new` files are unlinked before they are
written. The probe prints the missing module names on its **last line**; any other failure shows
the probe's own output (the only captured output, its tail, 8000 characters). The controller joins
the output of a run in `Output` (one posted callback per flush, 2 MB cap) and, once the window is
closing, touches nothing (a crash is still logged; the diff tabs are still told of a report).
`COVERAGE_FILE` wins over `[run] data_file` in the project's config (checked with coverage.py 7.18,
with and without `parallel`).

**The Python** is `services/dap/python.resolve_interpreter` with the project.json value and
`debuggee_env`; the `bundled` and `editor` results are refused, and so is a `path` result that is the editor's own
interpreter or lies in its virtual environment (`uv run` puts that first on `PATH`). `backend_transport` (as for plugin
backends) decides between this machine, WSL and Docker. **WSL**: the Python is looked up through the
`\\wsl.localhost` share (`.venv` / `venv` / project.json); the command is
`core/wsl.wsl_command`, whose wrapper turns the kill of `wsl.exe` into SIGTERM / SIGKILL of the
program's process group inside the distribution, so cancel needs nothing of its own.

**Docker** (`services/review/coverage_docker.py`). `resolve_target` raises `DockerRequired` (a
`CoverageError`) when `backend_transport` says `"docker"` (the rule is unchanged); the controller
(`_resolve`) then awaits `resolve_docker_target(root, extra, DockerSettings)` instead - the docker CLI is
async - racing it with `stop` (an engine that does not answer ends with the cancel; `DockerCli`
timeouts give the message). It picks the service and the mode with the functions of *Docker: Run
Tests* (`default_service`, `choose_mode`, the `ContainerMapper`, `compose_command`) and the command
from project.json `test_command` / `docker.test_command` (`coverage_command.coverage_args`: pytest,
`python -m pytest`, `python <script>`, `python -m <module>`; extra arguments for pytest only; a
shell line or any other program is an `UnsupportedCommand` with the list of what works). The
working folder is `to_container(root)`, `COVERAGE_FILE` and the report path are mapped the same
way, so `coverage json` (run there) names files relative to the project: `lookup` of stream D
matches them exactly (tested). No mount for the project or the report folder, or a read-only one,
is a message; `compose run` gets `--no-deps` (nothing is started that the user did not start).

Extra `Target` members: `needs_pytest` (the probe), `tests_args`, `install_hint`, `start_failed`
(docker's 125-127 = could not run), `terminate()`. **Cancel**: `run_build` kills the local
`docker` client; `step` then awaits `target.terminate()`. Mode `exec` (by the container's id, not
`compose exec`, so the kill reaches the very container): every step is
`python -c <LAUNCHER> /tmp/u3k-cov-<token>-<n>.pid python <args>`; the launcher (base64, one line:
no quoting through `docker` / `wsl.exe`) makes a session, writes its process group id to the file
and runs the command; the second `docker exec` runs the KILLER, which `killpg`s that group only
(or leaves `<file>.stop` when the launcher is not up yet, which makes it exit). Mode `run`: the
container is named `u3k-cov-<token>-<n>`, `docker rm -f <name>` ends it. Nothing is killed by a program
name or a pattern. The window close waits `CLOSE_WAIT` (2 s) for the run; a slower kill goes on in
the loop. **Tests**: `tests/services/review/test_coverage_docker.py` (fake docker, with the new
`matches` / `files` of `tests/fake_docker.py`), `tests/core/review/test_coverage_command.py` (the
launcher / killer for real on POSIX), `tests/services/review/test_coverage_docker_real.py`
(`U3K_TEST_DOCKER=1`: one-off and running container, cancel ends the process), controller cases in
`tests/ui/test_coverage_controller.py`.

**Setting** `review.coverage_command`: a list of strings (exact argv, no shell, no quoting that
differs between Windows, POSIX and WSL); machine scope (`core/settings_scope.py`), it chooses
arguments of a program the folder's tests run.

**Setting** `review.coverage_test_command`: a string (default `"pytest"`), machine scope. It is
the Docker `test_command` for this machine and WSL: `coverage_run.parse_test_command` splits it
with `docker_pane.parse_command` and turns it into a `CoverageCommand` with
`coverage_command.coverage_args` (an unsupported one is a `CoverageError` with the "Possible: ..."
text). The controller reads the setting on the GUI thread when the run starts and, after
`resolve_target` answered, `coverage_run.with_test_command(target, value)` gives a `LocalTarget` /
`WslTarget` its `command` (any other target, i.e. Docker, is returned as it is, so a bad value never
blocks a Docker run). The target always runs *its own* Python: `CoverageCommand.python` is
ignored and only `command.args` (after the interpreter) is used; `tests_args(extra)` appends the
`review.coverage_command` arguments for a pytest command only; `needs_pytest` is False for any
other command, which makes the probe check coverage alone (`PROBE_COVERAGE`).

**Tests.** `tests/services/review/test_coverage_run.py` with the fake `tests/fake_coverage.py`
(exit codes, cancel in every step with a child process, a hung process, output that is not UTF-8,
parallel files, which Python); scenario GUI tests `tests/ui/test_coverage_run_ui.py` (CI).
