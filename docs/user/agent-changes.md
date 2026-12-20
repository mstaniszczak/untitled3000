# Agent changes: review what Claude Code changed

When Claude Code (running in the editor's terminal, see [Claude Code](claude-code.md))
changes your files, the **Agent changes** list — a tab of the Claude Code terminal, next
to its *Console* — holds every file changed since a
**checkpoint**. Open a file as a diff — its content at the checkpoint against its text now —
and **accept** or **revert** the change: the whole file, all files, or one hunk / some lines.
Everything stays on your computer.

## Checkpoints

A checkpoint is a snapshot of where the project stood. The list always says "changed since
this checkpoint". One is taken:

- **before every prompt the editor sends to Claude Code** (the prompt box, *Claude ▸ Explain
  this* and the other presets): the editor takes the checkpoint first and types the prompt
  only after it is stored (a prompt is never lost: if the checkpoint takes longer than 20
  seconds or fails, the prompt is sent anyway);
- **before every prompt you type straight into Claude Code** in the editor's terminal:
  Claude Code waits until the checkpoint is stored (at most 8 seconds) before it works on
  the prompt. A prompt the editor sends gets one checkpoint, not two. Claude Code also
  reports prompts nobody typed — a background subagent handing its result back, a
  background task that finished — and they get a checkpoint as well, named *(a subagent
  reported back)* / *(a background task finished)*;
- **when Claude Code finishes a turn** — Claude Code itself tells the editor. Without that
  signal (see below) the editor guesses it for a prompt it sent: Claude Code back at its
  empty prompt, nothing printed for a moment. That guess comes from what the terminal shows,
  the same one that decides when a waiting prompt is typed; a long pause in the middle of a
  turn can look like an end;
- **when you ask**: *Agent: New Checkpoint* (Claude menu → *New Checkpoint*, or the pane's
  button).

How the editor learns about prompts you type, about the end of a turn and about the files
Claude Code writes: when it starts Claude Code in its terminal, it passes Claude Code
**hooks** on the command line (`--settings`): Claude Code then tells the editor, over a
local connection with a secret only that session knows, when a prompt is submitted, when a
turn ends, and **every time one of its file tools (Edit, Write, NotebookEdit) is about to
write a file and has written it** — also when a subagent does. Before the write the editor
reads the file (Claude Code waits for that, at most 3 seconds), so it knows exactly what
the file held; after it the file appears in the pane. **Nothing is written to Claude
Code's settings files** (neither yours nor the project's), and a Claude Code you start
elsewhere is not affected. This needs a Claude Code version with HTTP hooks; Claude Code
may also hold hooks back until you trust the folder (its first-run question). Without them
— an older Claude Code, an untrusted folder, a terminal profile that passes its own
`--settings` (the editor then leaves it alone), or `agent_changes.cli_hooks` set to `false`
— checkpoints are taken only before the prompts the editor sends (take one yourself with
*Agent: New Checkpoint* before typing a prompt), the turn end is guessed, and changed files
are found the slower ways described under Limits. The setting applies to Claude Code
terminals started after the change.

Checkpoints of one project are taken one after another, in the order they were asked for,
so two prompts in quick succession never end up as one turn.

The newest 100 checkpoints per project are kept (`agent_changes.keep_checkpoints`); a
turn takes two, so a Claude Code session of more than about 50 turns loses its oldest
turns from the list (accept or revert what you reviewed before that). The
setting `agent_changes.enabled` (default `true`) turns the automatic checkpoints and the
file watching off; the pane and your own checkpoints keep working.

## The list

A Claude Code terminal has two tabs at the bottom of the Terminal pane: **Console** — Claude
Code itself — and **Agent changes** — the list. Click one to switch; Claude Code keeps
running while you look at the list. The same Terminal pane holds both, so the review needs
no pane of its own and is as large as your terminal.

- **Agent changes (3)** — the tab says how many files are listed, also while you look at
  the console: you see the list grow without leaving Claude Code.
- **Console ●** — while you look at the list, a dot on *Console* says that Claude Code
  wants you: its turn ended, or it announced a change to a file and did not make it for a
  few seconds (it is probably asking for your permission). The dot goes when you switch to
  the console or when Claude Code works again.
- Each Claude Code terminal remembers which of its two tabs you left it on. Other
  terminals (PowerShell, a shell) have no bottom tabs. With several Claude Code terminals
  in one project, each shows the same list of the project.

*Agent: Show Changes* (Claude menu → *Agent Changes*, View menu → *Agent Changes*) shows the
Terminal pane with the project's Claude Code terminal on its **Agent changes** tab and puts
the keyboard there; run it again to go back to the console. In a project without a Claude
Code terminal (you take checkpoints yourself, see above) the same command shows a separate
**Agent changes** pane at the bottom instead — the same list. That pane hides by itself as
soon as the Terminal pane shows a Claude Code terminal: the list is never on screen twice.

On top of the list: **Since** — the checkpoint the list starts from, newest first
(time, why it was taken, the start of the prompt). Once the agent has finished a turn the
box is called **Show** and has a second group, **One turn** (see
[One turn at a time](#one-turn-at-a-time)).

Until you pick one, the list starts at **the first prompt of the current Claude Code
session** (one session = one Claude Code running in a terminal, from its first prompt until
it exits; the entry is marked *start of this Claude Code session*). So the list holds
everything Claude Code changed in this conversation and grows turn by turn: a follow-up
prompt, a "thanks", or a subagent reporting back never empties it. To shorten it, **accept**
what you have reviewed (accepted files leave the list), pick a later prompt in **Since** to
see only what changed from there on, or take a checkpoint yourself (*New checkpoint*): the
list then starts there. A new Claude Code (another terminal, or after a restart) starts a
new list with its first prompt; the earlier ones stay in **Since**. The checkpoints taken
at the end of a turn are not offered in **Since** (nothing the agent did lies after one).

### One turn at a time

A **turn** is what the agent did for one prompt of yours, from the checkpoint taken before
the prompt to the moment it stopped. The **One turn** group of the box lists them, newest
first: the time, the terminal and the start of the prompt. **This turn** is the last
complete one (it moves on by itself when the next turn ends); *Review: Show Last Turn*
opens the list on it from the command palette.

A turn shows only what changed **during** it — not your own edits before the prompt or
after the turn ended, which a list "since" a checkpoint also holds — and its diff tabs
(`DIFF: name (turn 14:02)`) compare the file at the start of the turn with the file at its
end, even when it changed again later. A turn is **read-only**: Accept and Revert (files
and hunks) are off there, because they work on "everything since a checkpoint"; pick a
checkpoint in **Since** to use them. The agent's review guide and its tour work on a turn
too.

A turn needs both ends. A prompt whose end was never seen (Claude Code was interrupted
and sent no stop, or a second prompt came first) and a turn that is still running are not
listed. When another terminal took part meanwhile the entry says so — its changes can be
in the list, because the editor cannot tell the two agents' edits apart.

Next to the box the pane says **how big the turn was**: "This turn changed 120 lines in
4 files" (lines removed + lines added; "at least" when some files could not be counted —
very large or unreadable ones). The numbers are for the turn you have chosen, else the last
complete one. A turn over a limit gets a quiet line in the notes and one note in the status
bar when it ends ("the task was probably too big for one review") — a hint to give the
agent smaller tasks, nothing is blocked:

- `"review.turn_warn_lines": 1000` — lines (removed + added) over which a turn is
  flagged; `0` = off;
- `"review.turn_warn_files": 20` — files over which a turn is flagged; `0` = off.

The list updates by itself while Claude Code works: a file appears when one of Claude
Code's file tools has written it, and the whole list is refreshed when the turn ends. Each
row: the file, *added* / *modified* / *deleted*, lines added / removed, and — when a revert
is not possible — why.

- **Enter** or a **double click** opens the file's diff tab (`DIFF: name (agent 14:02)`).
- The buttons and the right-click menu: **Accept file**, **Revert file**, **Accept all**,
  **Revert all**, **New checkpoint**, **Refresh**.
- Notes at the top say when there is no checkpoint yet, when more than 1000 files changed
  (only the first 1000 are listed), when the search for changed files in a WSL or network
  project stopped early (see Limits) and when local history is off.

**By file or by risk.** The *By file* / *By risk* switch above the list changes what it
shows: *By risk* lists the changed hunks under the headings Public API, Dependencies,
Sensitive code, Logic, Tests and Cosmetic (most important first), each with its file, lines
and the reason; a click opens the diff at the hunk. While a turn is shown, *By risk* sorts
what that turn changed (its end is the recorded one, not the file on disk now). See
[Risk triage](review-assist.md#risk-triage).

## Accept or revert

**Accept** means "this change is fine": the file leaves the list and stays as it is. In a
diff tab, *Accept hunk* / *Accept lines* accept part of a file; the rest stays listed.
*Accept file* always takes the file as it is **on disk**; *Accept hunk / lines* is refused
while the file's tab has unsaved edits (save or discard them first), and for a file whose
content cannot be shown as text exactly (accept the whole file instead).

**Revert** puts the file back the way it was at the checkpoint:

- a file **open in a tab** changes in the tab — one undo step, not saved (Save writes it,
  Undo takes it back), like restoring from local history. The file stays on the list until
  the tab is saved (the list shows what is on disk). Its row says **reverted in the open
  tab, not saved** and has a **Save** button that saves the tab; the row leaves the list
  once it is saved. Typing in the tab, undoing, or closing it ends that state. Revert File /
  Revert All on such a file **saves its tab** (the status bar says "saved from an open
  tab"); a save that cannot be done is that file's failure, the other files go on;
- a tab with **unsaved edits** — a hunk you just reverted there, your own typing — is
  reverted the same way: its text is replaced by the checkpoint's, and Undo brings the
  unsaved text back. When the tab already has the checkpoint's text (you reverted all its
  hunks there, or an earlier Revert did), nothing is left to change: Revert saves the tab;
- a revert into an open tab keeps the tab's line endings: when the agent only changed
  line endings (LF ↔ CRLF), close the tab and revert the file to get the exact bytes back;
- a file that is **not open** is written on disk; the text it replaces is kept in the
  local history first (*Local History: Show File History* finds it as *Before discard*);
- a file the agent **created** is deleted to the recycle bin after one question for all
  such files;
- **nothing is overwritten or deleted without a copy**: when the local history cannot keep
  the content being replaced (history is off, the file is bigger than
  `history.max_file_kb`, the history failed) or a deleted file cannot go to a recycle bin
  (network drives, WSL), those files are left alone and you are asked once for all of them
  whether to revert them anyway, for good;
- in a diff tab, *Revert hunk* / *Revert lines* put back just those lines, by the same
  rule as a whole file: a file **open in a tab** changes in its tab (one undo step, nothing
  saved — save it to make the revert final); a file that is **not open** is written on
  disk at once, with the text it replaces kept in the local history (no copy possible →
  you are asked first). The status bar says which of the two happened.

The editor asks before a revert when Claude Code is still working on the last prompt (its
next edit could undo yours), and when the content to restore comes from the local history
and may be older than the checkpoint. A file that changed since the list was made is not
touched (refresh and try again). Failures are listed in the pane, the summary goes to the
status bar.

## Limits

- **Who changed what.** Files written by Claude Code's own file tools (Edit, Write,
  NotebookEdit — also in a subagent) are known exactly, with their content before the
  write; they are listed even when `.gitignore` or the project's `exclude` list hides them
  (plans and notes the agent writes, for example). Everything else — a shell command
  Claude Code runs (`sed`, a formatter, `git mv`), a Claude Code without hooks — is found
  through the file watcher while Claude Code of the project is connected, or, in a WSL /
  network project, by a search (below). Neither can tell Claude Code's writes from those
  of other tools (a build, a formatter, git) or from **your own edits**: everything that
  changed since the checkpoint is listed, and ignored files are left out there. Accept
  what is not the agent's to take it off the list.
- **Revert goes back to the checkpoint**, including the edits *you* made to that file after
  it. Use the hunk / line revert in the diff tab to keep yours.
- **Local history off** (`history.enabled` false): the content before a change is kept in
  memory only, so after a restart those files can no longer be reverted (they stay listed).
- A file whose content at the checkpoint is not known (e.g. a file that was not tracked by
  git and not read), or whose old content is no longer available (pruned from the local
  history, kept in memory only before a restart, or recorded by an older version of the
  editor in a way it can no longer read), is listed without a revert, and its diff tab
  says so instead of showing the whole file as added.
- **Several repositories in one project.** A checkpoint records the git state of the
  project's repository and of the repositories inside the project folder (e.g. `parcels/`,
  `util/`, a submodule) — at most 3 folders deep and 32 repositories; folders the editor
  never looks into (`node_modules`, `.venv`, caches, `history.exclude` names) and
  worktrees of the project's own repository are skipped. Each file
  is compared with the commit of the innermost repository holding it. A repository deeper
  than that, or one created in the last minute, is not looked into: its files behave as in
  a folder without git (inside a submodule found that way: no revert).
- **WSL projects and network shares** send no file events. For changes not made by
  Claude Code's file tools the editor looks for files modified since the newest checkpoint
  instead: when Claude Code finishes a turn, before a prompt typed into Claude Code (with
  hooks) and whenever the pane refreshes (so a file changed by a shell command shows up
  when the turn ends, or on **Refresh**). The search at the end of a turn belongs to that
  turn: a message you typed while Claude Code was working, which it sends right when the
  turn ends, waits for it (usually a few seconds, at most 20), so each turn lists only its
  own files; a search that is cut at that limit still gives the turn's end, and the list
  says it may be incomplete. In WSL the search runs inside the distribution (`find`);
  elsewhere it walks the folder, at most 5 seconds and 100 000 entries — when a search
  stops early, a note says the list may be incomplete. Deleted files are not found this
  way; inside a git repository they show up once the turn ends (the turn-end checkpoint's
  `git status` lists them — not after the agent committed). Git cannot tell who changed a
  file: edits **you** made between the end of a turn and the next prompt are listed too
  (the default list covers the whole session). A file in no git repository (neither the
  project folder nor a repository inside it) has no git content to compare with: a changed file is listed, but without the old side
  of the diff and without revert, unless the local history has a version of it from before
  the checkpoint — or it was already changed in an earlier turn. Files written by Claude
  Code's file tools do not have this limit (their old content is read before the write).
- **A turn that "ends" while a subagent still works.** Claude Code reports the end of a
  turn although a background subagent goes on; what that subagent writes afterwards is
  still listed (its file tools report to the editor too), and its hand-back shows up as a
  prompt of its own in **Since**.
- **Troubleshooting.** The editor's log (*Help: Open Log File*) has a line for
  every checkpoint (why it was taken, how many files it captured), every hook event, every
  file noted as changed and every listing of the pane (since which checkpoint, how many
  files) — search it for `agent changes:`.

## This or Claude Code's rewind?

Claude Code's own `/rewind` (Esc Esc) restores its conversation and the files it edited
through its own tools. Use it when you want to undo a whole turn and go on from there in
the conversation. Use the Agent changes list to **review** files one by one, to keep part
of a change, to see changes made by commands Claude Code ran (which its rewind does not
track), and to see your own edits next to the agent's.

Developer notes: [the model, the store and the UI](../dev/agent-changes.md).
