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

*Coming in 0.9.0.*

## Cosmetic changes, renames and moved code

*Coming in 0.9.0.*

## The agent's review guide

*Coming in 0.9.0.*
