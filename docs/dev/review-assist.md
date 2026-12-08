# Review assist (0.9.0)

> **Status:** the frame is built — the model, the provider registry, the per-hunk channel of
> the diff tab and the page's rendering. No built-in provider yet: the reviewed state, the
> semantic diff and the agent's review guide each add one.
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
| `core/review/annotations.py` | any | The model: `HunkAnnotation` (+ `Badge`, `Note`, `HunkAction`), the facts a provider gets (`DiffFacts`, `HunkFacts`, `facts_of`), cleaning / caps (`clean_text`, `clean`), the merge (`combine`, `merge`), the wire form (`MergedHunk.wire`, `wire`). Pure, no wx. |
| `services/review/providers.py` | GUI (registry) / loop (runs) | `AnnotationProvider` / `ActionProvider` protocols, `ProviderRegistry`, `run_provider` / `run_action` (timeouts, a failing provider isolated, cancellation passed through). No wx. |
| `ui/diffview/annotations.py` | GUI | `AnnotationChannel`: one per diff tab, hangs on its `DiffController`: starts a run per document, merges, sends; routes `hunkAction`. No wx (tests drive it with a fake page / host). |
| `ui/review_assist.py` | GUI | `install_providers(app, registry)`: where the built-in providers register. |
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
  fixed order: **10 reviewed state, 20 semantic diff, 30 the agent's review guide**.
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

## Messages

Additive to the [diff view protocol](diffview.md#page---host-protocol).

**Host → page**

- `init` gains `annotations`: the merged list of the document, when every provider answered
  before the init went out (the controller waits for the annotations like for the syntax
  colours, at most `STYLE_WAIT` = 150 ms); else `[]` and the rest follows.
- `{"op": "annotations", "version": int, "hunks": [...]}` — the **whole** merged list of
  document `version` (not a delta), sent when a provider answers after the init, when a
  provider runs again (`changed`, an action) or a provider leaves. The page drops one for
  another version.

Each item of `annotations` / `hunks`:

```jsonc
{
  "hunk": 3,                                  // index into doc.hunks of that version
  "key": "9f2c…" | null,                      // content key (informative for the page)
  "badges": [{"kind": "cosmetic", "text": "cosmetic", "tooltip": "Only formatting changed"}],
  "collapsed": "cosmetic: 12 lines" | null,
  "notes": [{"author": "agent", "text": "Why: …", "outdated": false}],
  "reviewed": true | false | null,
  "actions": [{"provider": "reviewed", "id": "mark", "label": "Mark reviewed", "tooltip": "…"}]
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
`folded`, `openKey`. Everything goes through `DiffModel.esc` — text, `title` and data
attributes; no DOM, no HTML sink (guard in `test_page_files.py`).

`diff.js`:

- `S.ann` (hunk → annotation of the shown version); a hunk whose annotation changed gets its
  blocks re-rendered (`h:<i>`, `n:<i>` block versions).
- The hunk bar shows `headHtml` after the header and `actsHtml` before the staging buttons.
- Notes: a block after the hunk's last line (`type: "notes"`).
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
- `diffview.stats()` adds `annotated`, `hidden`, `notes` (`threads` counts review threads
  only).
- CSS: `.rv` (bar part), `.rv-state` (`.ok` / `.rv-no`), `.rv-b.k-<kind>` (cosmetic /
  moved / rename in the accent colour), `.rv-folded`, `.rv-sum`, `.rv-notes`, `.rv-text`
  — theme variables only, both themes.

## The Agent changes pane

The pane (the tour of the agent's review guide, below, is its only provider-like content). The pane is a page of its own (`agent_changes.js`) listing
files, not hunks; when it needs the providers' results (the tour, grouping by risk) it should
run the same `services.review` providers on the facts of each listed file (one
`facts_of` per file diff) and merge with `core.review.annotations.merge` — not open a
second protocol for the DIFF tab. The DIFF tab of an agent change (source kind `agent`)
already gets the channel like every diff tab.

## The agent's review guide

A Claude Code terminal gets the guide through MCP, not through a file or a shim:

| Piece | Where |
|---|---|
| Schema v1, validation, anchors, tour | `core/review/guide.py` (pure) |
| The tool: definition + `handle(arguments, GuideContext)` | `services/review/guide_tool.py` (no HTTP: other agents register the same tool on their transport) |
| Store (latest per terminal, one per matched turn; bounded in memory) | `services/review/guides.py`, `App.review_guides` |
| Provider `guide` (order 30) | `services/review/guide_provider.py` |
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

The `permissions.allow` rule `mcp__untitled3000__submit_review_guide` in the `--settings`
document is **not verified in a real interactive session**.

## Tests

- `tests/core/test_review_annotations.py` — cleaning, tokens, facts, merge order / caps /
  bad entries / hostile text, wire form.
- `tests/services/review/test_review_providers.py` — registry order, ids, listeners,
  failing / slow / wrong providers, cancellation, actions.
- `tests/ui/diffview/test_annotations_channel.py` (no window) — the controller + channel
  with a fake host and `tests/fake_review.FakeProvider`: init field, late message, versions,
  cancellation on a new document and on close, `review.enabled`, `changed` / unregister,
  `hunkAction` and its refusals.
- `tests/ui/diffview/test_review_js.py` (node) — `review.js` with hostile text parsed back
  with Python's HTML parser: only the page's tags / attributes, the text intact.
- GUI (`-m gui`, CI): `tests/ui/diffview/test_review_assist_tab.py` — a real diff tab with
  the fake provider: badges, notes, folded hunk, *Show lines* / *Collapse*, *Mark reviewed*,
  the setting off, cancellation when the tab closes.
