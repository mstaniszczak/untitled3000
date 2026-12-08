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

When a Claude Code terminal started by the editor finishes a turn that changed files, it
can hand you a **guide** to its work: a summary, the files or line ranges to read first
(in order), short notes on specific lines, and things that deserve extra attention.

- **Notes** appear on the hunks of the diff tabs, labelled *Agent* and *local only*. They
  are the agent's own words: untrusted text, shown as plain text, never posted to a pull
  request. A note marked *Outdated* was written for lines or a hunk that changed since.
- **The tour** is in the Agent changes pane, above the file list: the summary, the things
  to check and the reading order. Click a step to open that file's diff at its line;
  *Review: Next Tour Step* and *Review: Previous Tour Step* walk through it.
- **Guide text is only taken** when every path in it is inside the project; otherwise the
  agent is told what was wrong and may try again.

The editor does this by passing a small local MCP server (`untitled3000`) and a
permission for its one tool, `submit_review_guide`, to the `claude` it starts, next to
the hooks. Your own MCP servers keep working. The permission is passed so that you are not
asked each time; this has not been checked in every Claude Code version - if Claude Code
asks, allow the tool once. A terminal profile with its own `--settings` keeps it: the tool
then asks you the first time.

Agents do not know about the tool unless told: **Review: Copy Agent Instructions** copies
a short snippet to paste into your project's `CLAUDE.md` (the editor never edits it).

To switch it off set `"review.agent_guide": false` (the endpoint stops answering at once;
Claude Code terminals started afterwards get no flags). `review.enabled: false` switches
it off too.
