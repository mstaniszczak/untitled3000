# Review assist

Nobody reads every line an AI agent writes. The review assist helps you read a diff in the
order and depth it deserves: it marks what you have already reviewed, folds away changes
that only touch formatting, and shows the agent's own notes next to the code it changed. It
works in the **DIFF** tabs you already use — a git diff (*Git: Diff File*, the Changes
pane), a commit, a pull / merge request and the Agent changes review.

Everything it shows sits on the **hunks** of a diff tab:

- **labels** on a hunk's header (for example *cosmetic*);
- a **collapsed hunk**: its lines folded into the header row with a short summary
  (*cosmetic: 12 lines*). **Show lines** unfolds it, **Collapse** folds it again; moving the
  cursor into it, a search match or jumping to one of its lines unfolds it too. *Next
  change* (Alt+F5) passes folded hunks over;
- **notes** under a hunk, in the look of a review comment, labelled with who wrote them
  (*Agent*). They are only shown in the editor and never posted to a pull / merge request;
  *Outdated* means the hunk changed since the note was written;
- the **reviewed** state of a hunk (*✓ Reviewed* / *Not reviewed*) and buttons for it on
  the header.

The work runs in the background and only while a diff tab is open; a diff shows at once and
the review assist's parts appear when they are ready. Notes and labels may come from an
agent: they are shown as plain text, never as links or formatting, and nothing in them
runs.

To switch it all off set `"review.enabled": false` (Preferences: Settings); the diff tabs
then show plain hunks.

## Reviewed hunks

Every hunk of a diff tab shows *Not reviewed* and a **Mark reviewed** button on its header;
a reviewed hunk shows *✓ Reviewed* and **Mark unreviewed**.

- **The mark follows the content, not the place.** A hunk is recognised by its file and the
  lines it removes and adds — not by line numbers. Lines moving above it keep it reviewed;
  if the hunk's changed lines change, it is unreviewed again. The same change is reviewed
  in every diff that shows it: marked in *Git: Diff File* it is marked in the staged diff
  and in the Agent changes review. (Two hunks of one file with identical changed lines share
  a mark.)
- **Pull / merge requests.** The mark is local to this editor. It does not touch GitHub's
  per-file *Viewed* checkbox.
- **Commands.** `review.mark_hunk` / `review.unmark_hunk` act on the hunk at the diff's cursor
  (**Ctrl+K Ctrl+M** / **Ctrl+K Ctrl+Shift+M**), `review.next_unreviewed` /
  `review.prev_unreviewed` move the cursor to the next / previous unreviewed hunk, wrapping
  round (**Ctrl+K Ctrl+J** / **Ctrl+K Ctrl+Shift+J**). The keys work only while a diff tab has
  the focus. `review.mark_file` / `review.clear_file` (no keys) mark / unmark every hunk of the
  diff; if the review assist folded some hunks, the first `review.mark_file` only opens them
  and says so — look, then run it again. Context keys for your own bindings: `review_hunk`,
  `review_unreviewed`.
- **Status bar.** While a diff tab is active the field *N/M reviewed* counts its hunks;
  clicking it goes to the next unreviewed hunk. It is hidden without a diff tab.
- **Commit warning.** After a commit the status bar says how many of the hunks you staged
  were not marked reviewed ("Committed abc1234 — 3 unreviewed hunks"). It never blocks the
  commit; `review.warn_on_commit` (default `true`) turns it off. A staged diff of more than
  5 MB is not checked ("too large to check").
- **In the editor.** An editor tab of a file that differs from `HEAD` of its git repository
  marks each hunk you have not reviewed: a dot (hover for the hint) in the gutter and a bar
  on the minimap at the hunk's first line, in their own colour (theme key
  `review_unreviewed`). Mark the hunk in the diff tab, or mark the whole file, and the dot
  goes; unmark it and it comes back. The marks follow the saved file: a tab with unsaved
  edits, an untracked file and a large file show none. `review.editor_marks` (default `true`)
  turns them off; nothing is computed then (they also need `review.enabled`).
  The editor compares the file with `HEAD`, a diff tab's working changes with the index: when
  you have staged part of a change and the rest is right next to it, the two can form one hunk
  in the editor that matches neither of the diff tab's hunks, and it shows as unreviewed even
  though you reviewed both parts. Committing the staged part (or staging the rest) makes the hunks match again.
- **Where it is kept.** In the editor's data folder, one small file per git repository
  (`review/<id>.json`); marks not seen for 90 days are forgotten. It does not matter which
  folder you opened: a file belongs to the repository that contains it (outside git, to the
  deepest open project folder; otherwise to "no project"). Two editor windows or processes
  merge their marks when they save; if one process unmarks a hunk the other still holds in
  memory, the other's next save can bring it back.

## Cosmetic changes, renames and moved code

*Coming in 0.9.0.*

## The agent's review guide

*Coming in 0.9.0.*
