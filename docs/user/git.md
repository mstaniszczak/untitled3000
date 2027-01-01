# Git

When a file or the open folder is inside a **git repository**, Untitled 3000 shows what
changed and lets you stage, commit, switch branches and talk to remotes without leaving the
editor. Everything is done by the `git` command line (set `git.path`, else the one on
`PATH`; the installed Windows editor brings **MinGit**, the minimal Git for Windows, used
when neither is there — macOS uses the system's git / Xcode Command Line Tools, Linux the
distribution's). The editor never runs git on the window's thread, so
typing is never slowed down by it. `git.enabled: false` turns all of it off.

## In the editor

| What | How it looks / how to use it |
|---|---|
| **Change bars** | a thin bar next to the text: **green** added lines, **blue** modified lines, a **red** arrow where lines were deleted — your *unsaved* text compared with the staged (index) version of the file, updated a moment after you stop typing. Untracked files have no bars (the file tree marks them). `git.gutter` |
| Next / previous change | **Alt+F5** / **Alt+Shift+F5** jump between the bars (wrap around) |
| **Inline blame** | after the end of the caret line: `Marcin, 3 days ago · Fix things` (author, when, commit subject); lines you changed but did not commit show `You · not committed yet`. It appears when you stop typing and only in the active tab. *Git: Toggle Inline Blame* switches it for the window; `git.blame_inline` is the default |
| Stage / unstage / discard the change at the caret | **Ctrl+K, Ctrl+S** stage hunk, **Ctrl+K, Ctrl+Shift+S** unstage hunk, **Ctrl+K, Ctrl+Z** discard hunk (asks first). Hunks come from the *saved* file — save first |
| Whole file | *Git: Stage File*, *Unstage File*, *Discard File Changes…* (Git menu / palette) |
| Diff | *Git: Diff File* opens the [diff view](#diff-view) of the saved file (index → file) with the cursor on the caret's line; *Git: Diff File (Staged)* shows what is staged (last commit → index) |
| A line's commit | *Diff: Show Commit Diff of This Line* — what the commit of the caret line (blame) changed in this file |
| Compare with a branch | *Diff: Compare File with Branch…* — pick a branch: what the current branch changed in this file since it left that branch (like a pull request: from the merge base) |

## File tree

Files and folders in the Files pane are coloured by their status: **modified** (yellow),
**added** / **untracked** (green), **deleted** (red), **renamed** (green), **merge conflict**
(red), **ignored** (dimmed). A folder takes the colour of its most important changed file,
so changed files are easy to find even in collapsed folders. The colours are theme keys
(`git_tree_modified`, `git_tree_added`, `git_tree_untracked`, `git_tree_deleted`,
`git_tree_renamed`, `git_tree_conflicted`, `git_tree_ignored`).

## Changes pane

**Ctrl+Shift+G** (*View: Toggle Changes Pane*) shows the pane for the repository of the
active tab (or of the open folder). Like every pane it can be docked anywhere, floated or
stacked as a tab.

![The Changes pane below the file tree: the branch with Fetch / Pull / Push, staged, changed and untracked files, the commit message box; the file tree colours the changed files and the editor shows change bars](images/git-changes.png)

- **Header**: repository and branch with ahead ↑ / behind ↓ counts (and `MERGING`,
  `REBASING 2/5` … during an operation); click the branch to switch. Buttons **Fetch**,
  **Pull**, **Push**, **↻** (refresh) and **Cancel** while a fetch / pull / push runs
  (progress also in the status bar).
- **Sections**: *Merge Conflicts*, *Staged Changes*, *Changes*, *Untracked*. Expand a file to
  see its hunks and diff lines (green `+`, red `-`).
- **Stage / Unstage / Discard** act on the selection — select sections, files, hunks or
  individual `+`/`-` lines (Ctrl+click / Shift+click to select several). The same actions
  are in the right-click menu; **Space** stages (unstages in *Staged Changes*), **Delete**
  discards. Discarding always asks; deleting an untracked file needs an explicit
  confirmation.
- **Enter** / double-click on a **file** opens its [diff view](#diff-view); on a hunk or a
  line it opens the file there (*Open File* in the right-click menu opens any file). *Diff*
  opens the diff view too.
- **Commit box**: type the message (several lines are fine) and press **Ctrl+Enter** or
  *Commit*. **Amend** replaces the last commit and fills in its message. If a hook (for
  example `pre-commit`) rejects the commit, its full output appears under the button.

The status refreshes by itself after saves, after every git command the editor runs, when
files change in the project, when you come back to the window, and every few seconds while
the window is active (`git.status_poll_seconds`) — so a commit made in a terminal shows up
too.

## Diff view

A diff opens in its own tab, **DIFF: a.py** (`(staged)`, `(abc1234)` for a commit,
`(main…feature)` for a branch compare; the tab's tooltip says what is compared). It shows
the **whole file** like GitHub / GitLab do: unchanged lines with both line numbers, removed
lines in red, added lines in green, the changed **words** inside a changed line highlighted,
and the file's **syntax colours** (the editor's own, with your theme). Opening the same diff
again selects its tab; it refreshes by itself when the file is saved or the repository
changes (a stage, a commit, a checkout). When nothing is changed any more it says *No
changes* — the tab stays until you close it (**Ctrl+W** or the tab's ×). Diff tabs are not
reopened with the session.

A pull / merge request's file (the Code Review pane's *Files changed* → *diff*) opens
here too, as **DIFF: a.py (#12)** with its review threads, new comments, suggestions, the
review bar and *Viewed* — see [Code review → Comments in the diff](code-review.md#comments-in-the-diff).

- **Unified / Split**: one column (removed above added) or side by side (old file left, new
  file right) — the switch in the tab's top bar or *Diff: Toggle Layout*; `diff.layout` is
  where new tabs start. Shift + mouse wheel scrolls a long line sideways.
- **Ignore whitespace**: the checkbox in the top bar or *Diff: Toggle Ignore Whitespace*
  hides changes that only touch spaces, tabs or line endings (`diff.ignore_whitespace` for
  new tabs). Single lines and hunks cannot be staged while it is on (whole files can).
- **Staging lines and hunks**: click a line number to select it, Shift+click or drag in the
  number gutter for more lines; a small bar offers *Stage / Unstage / Discard lines* and
  *Copy*. Every hunk has its own *Stage hunk* / *Discard hunk* buttons (*Unstage hunk* in a
  staged diff) and the top bar has *Stage / Unstage / Discard file*. Right-click a line for
  the same actions, *Open in Editor* and *Copy*. Discarding always asks first; an untracked
  file is staged or deleted as a whole. Binary files, renamed files and mode changes are
  staged as a whole too.
- **Open in Editor**: double-click a line, **Enter** or **F12** — the file opens at that line
  (a removed line goes to the nearest line of the new version; a deleted file's old version
  opens read-only).
- **Minimap**: a diff longer than the page has a narrow strip at its right edge that shows the
  whole diff scaled to the page: added lines green, removed red (in side-by-side view the
  removed ones on the left half, the added ones on the right), and the review assist's marks
  on top - a strip on the left for lines no test ran, one on the right for diagnostics. A box
  marks the visible part: click the strip to jump there, drag to scroll, or use the wheel over
  it. Folded hunks and collapsed files show what the page shows. A diff that fits on the page
  has no strip. `diff.minimap` (default on) turns it off; the change applies to open tabs.
- **Diff as Text**: *Diff: Show as Text* opens the classic unified diff in a read-only text
  tab (to copy or save it as a patch).
- Very large files (more than `diff.max_lines` lines on a side) show only the changed parts,
  without syntax colours.

**Keys** while the diff has the keyboard focus:

| Key | |
|---|---|
| ↑ ↓ PgUp PgDn Home End | move the cursor line; with **Shift** select lines |
| **Alt+F5** / **Alt+Shift+F5**, or `]` / `[` | next / previous change (the status bar says *Change 3 of 7*) |
| **Ctrl+K, Ctrl+S** or `s` | stage the selected lines, else the hunk at the cursor |
| **Ctrl+K, Ctrl+Shift+S** or `u` | unstage them (a staged diff) |
| **Ctrl+K, Ctrl+Z** or `x` | discard them (asks first) |
| **F12** or **Enter** | open the file in the editor at the cursor line |
| **Ctrl+F** | find in the diff: a find bar at the top right (see below) |
| **F3** / **Shift+F3** | next / previous match |
| **Escape** | close the find bar, else clear the selection |
| **Ctrl+C** | copy the selected text, else the selected lines (without line numbers) |

**Find in the diff**: **Ctrl+F** (*Find: Find…*) opens a find bar inside the diff (a selected
word becomes the query). It searches the text of both sides, also the lines that are not on
screen, as plain text (no regex, no replace). The bar shows *3 / 17*; **Enter** / **Shift+Enter**
(or **F3** / **Shift+F3**, the arrows) go to the next / previous match, the **Aa** button
makes it case-sensitive, **Escape** closes the bar and gives the focus back to the diff. All
matches are highlighted, the current one stronger, in the split and the unified layout; the
cursor line follows the current match. The query stays when the diff refreshes. Lines that
are not loaded (the *… lines not loaded …* rows of a pull / merge request diff that shows
only the changed parts) are not searched: load them first. A diff shown as text (see below)
is an ordinary editor tab with the usual find panel.

Every other editor shortcut (Ctrl+Shift+P, Ctrl+Tab, Ctrl+W …) works in the diff too.

**Without the diff view** — `diff.web_view: false`, or no web view engine (WebView2 on
Windows, WebKitGTK on Linux) — diffs open as unified diff text in a read-only tab, like
before 0.6.0.

![A diff tab opened by Git: Diff File as text: added lines in green, removed lines in red, hunk headers with the enclosing class](images/git-diff.png)

Colours: the theme keys `diff_added_background`, `diff_removed_background`,
`diff_added_word`, `diff_removed_word`, `diff_filler` (the empty side of a split line) and
`diff_hunk_background`; a theme without them gets colours made from `git_added` /
`git_deleted`.

## Branches and remotes

- The status bar shows the branch (`main ↑1 ↓2`); click it, or **Ctrl+K, Ctrl+G**
  (*Git: Switch Branch…*), for a list of local and remote branches. Choosing a remote branch
  (`origin/feature`) checks out the local `feature`, created to track it if needed.
  *+ Create New Branch…* (or *Git: Create Branch…*) creates one at the current commit and
  switches to it.
- When the branch has a GitHub pull request / GitLab merge request, the field also shows it
  (`feature/x · #12 ✓ approved · 2 threads`); a click then offers a menu — see
  [Code review](code-review.md).
- *Git: Fetch* (all remotes, prunes deleted branches), *Git: Pull* (merge or rebase as your
  git config says), *Git: Push* (the first push of a new branch sets its upstream). Sign-in
  prompts of Git Credential Manager work as usual; git never waits for a terminal prompt.
- `git.fetch_interval_minutes` fetches in the background (off by default).

## Merge conflicts

Files with conflicts are listed under *Merge Conflicts*. In the editor the conflict blocks
are coloured: **ours** (the upper part, green tint), **theirs** (the lower part, blue tint),
the base of a `diff3` block (grey) and the marker lines.

- *Git: Next / Previous Merge Conflict* (**Ctrl+K, Ctrl+N** = next) jumps between blocks.
- *Git: Accept Ours (Current)*, *Accept Theirs (Incoming)*, *Accept Both* resolve the block
  at the caret — one undo step each.
- When you remove the last conflict markers of a file and save it, **saving stages it**
  (marks it resolved; `git.stage_resolved_on_save`). Only files that had markers in the
  tab count: a conflict without markers — a binary file, or a file changed on one side and
  deleted on the other — is never staged by saving; use *Mark as Resolved (Stage)* in the
  pane, which also asks if the open tab still has markers.
- When every conflict is resolved, **Commit** concludes the merge even if the result has no
  changes against the current branch (nothing staged).

## Which git commands ran?

*Git: Show Git Commands* lists the git commands the editor ran (and the `gh` / `glab` calls
of code review), newest first. Each entry shows:

- **the command itself** first — `git status --porcelain=v2 …`, `glab api projects/…` (too
  long for the line: shortened in the middle, so its start and its end stay visible);
- on the right the time, how long it took and the result (`ok`, `failed · exit 128`,
  `timeout` …); a failed one is marked **✗** and drawn in the error colour;
- below it the **first error line** of a failed command and **where it ran**: the folder
  (`D:\…\project`) or, inside WSL, `WSL Ubuntu-22.04 · /home/…/project`.

Rest the mouse on an entry to see everything about it: the whole command (wrapped), the
folder, the exit code, the duration and the end of its error output. Choose one to copy the
command line — paste it into a terminal to see exactly what the editor did.
`git.command_log_size` sets how many are kept.

For a project inside WSL the copied command reads like
`wsl.exe -d Ubuntu-22.04 --cd /home/me/project git status --porcelain=v2 …` — the git that
really ran (see below); pasted into a Windows terminal it does the same. The environment
the editor passes to it (and its own small wrapper script) is never part of the log.

## Projects inside WSL

(Overview of everything WSL: [Projects inside WSL](wsl.md).)

For a project opened from a Linux distribution (`\\wsl.localhost\Ubuntu-22.04\home\me\…`)
the editor runs **the distribution's own git** (through `wsl.exe`), not Git for Windows over
the file share:

- It is much faster where it matters: the status (file tree colours, Changes pane,
  refreshed every few seconds) takes ~0.3 s instead of 3–4 s.
- It is the same git as in your WSL terminal: its `~/.gitconfig`, SSH keys, credential
  helper and hooks apply. Install git in the distribution (`sudo apt install git`) and set
  up keys / credentials there.
- It never waits for input: a password prompt, an SSH key passphrase without an agent or a
  new host key confirmation make the command fail with git's message instead of hanging
  (log in / add the key in a WSL terminal, then retry). Note that the editor does not start
  a login shell, so an ssh-agent started from `~/.bashrc` is not seen.
- Cancelling a fetch / pull / push (or a timeout) stops git inside the distribution too.
- If git is not installed in the distribution (or `wsl.exe` fails), the editor says so once
  and uses Git for Windows over `\\wsl.localhost` instead (slower). When WSL itself stopped
  answering (for example after the computer slept), the distribution's git is tried again
  after a minute.

`git.wsl_mode`: `"inside"` (default) or `"windows"` (always Git for Windows; then
`git.trust_wsl_repositories` keeps it from refusing those repositories as "dubious
ownership" — for the [trusted folder](settings.md#trusted-folders) that holds the
repository only, not the whole distribution). Code review of such projects: see [Code review](code-review.md#projects-inside-wsl).

## Repositories in folders you have not trusted

A repository's own configuration (`.git/config`) and hooks come with the folder. In a
folder that is not [trusted](settings.md#trusted-folders) the editor's git therefore runs
with that configuration made harmless, so a plain status refresh never starts a program
the folder names:

- the repository's hooks do not run (also not on commit); the file system monitor
  (`core.fsmonitor`), filters, textconv, external diff and merge drivers it defines are
  off — files that depend on such a filter may show their raw content or another status;
- its credential helpers, ssh command, askpass and gpg program are replaced by yours (or
  the standard ones); remotes that are local folders or `ext::` are refused;
- submodules are not recursed into (the status shows only a submodule's new commits, not
  its modified files);
- there is no background fetch (`git.fetch_interval_minutes`): fetch with a click.

The same applies to the git that `gh` / `glab` start. Trusting the folder (**Project:
Trust This Folder**) lifts all of it.

## History (Git Log)

*Git: Show Log* (`git.show_log`, also *View: Toggle Git Log Pane*) opens the **Git Log** pane
at the bottom (drag it to another side or out into its own window like any pane). It shows
the commit graph of the repository of the active tab, else of the project's. With several
repositories open the one of the active tab wins; there is no picker yet. Nothing is read
until you open the pane, and nothing keeps running while it is closed.

- **Refs** (left): `HEAD`, *Local*, *Remote* (one folder per remote) and *Tags*, grouped by
  the `/` in their names (`feature/…`, `release/…`). The log shows the selected refs
  (several: their union); `HEAD` is selected at first. *All branches* in the filter row shows
  every branch whatever is selected. The box above the tree narrows it to refs whose name
  contains your text (any case; matches keep their folders; **Esc** clears it). A search
  lists at most 200 refs (then "N more — refine the search") and opens its folders only when
  there are about 100 matches or fewer; the ref selection of the log is not changed by it. Right-click
  a branch or tag, or run *Git: Toggle Favourite Branch or Tag* (`git.toggle_favorite_ref`)
  on the selected one, to star it: starred refs get a star and are also listed in a
  **Favourites** group on top. Favourites are remembered per project.
- **List** (middle): a lane graph (a circle is a commit, a hollow square a merge, each branch
  has a colour), the message with badges for `HEAD`, local and remote branches and tags (at
  most three and "+N"), the author and the date (relative; the exact time is in the
  tooltip). Up / Down / PageUp / PageDown / Home / End move, and so do **j** (down) and **k**
  (up) while the list has the focus; **Enter** opens the DIFF of the first changed file of
  the selected commit (a commit has no combined diff; the other files are in the details);
  **Ctrl+C** copies the hash and **Ctrl+Shift+C** the short hash. The keys work only in the
  list, never in a filter box (context key `git_log_list_focus`; rebind them in your
  keymap). The right-click menu copies the hash and runs the commit actions (see below).
  Drag the column borders in the header; the widths are remembered per project. Branch
  colours come from the theme (light and dark alike; a theme may define `git_lane_0` ..
  `git_lane_7`). When a line has no room (more than `git.log.max_lanes` branches at once) it
  ends in a small arrow at the right edge of the graph: hover it to see how far away the
  other end of the lane is, click it to jump there.
- **Filters** (above): text in the message, with *Aa* (match case) and *.\** (regular
  expression, also for the author), an author, **Since** and **Until** dates (`2026-12-01`,
  `2 weeks ago`, `yesterday`; other text is refused with a red hint and git does not run),
  and path chips. The filters of a project (not its path chips) are remembered: they come
  back when you open the pane again or restart the editor (the file
  `git-log-views.json` in the user data folder). A text that looks like a hash
  (4 to 40 hex digits) jumps to that commit instead of searching the messages. A mistake
  (a broken regular expression) is shown under the filter row.
- **Details** (right): the hash (*Copy*), author, committer when different, parents (a
  click selects that commit, reading on if it is not loaded yet), refs, the whole message
  and the **changed files**. A click or Enter on a file opens its **DIFF** tab for that
  commit (for a merge: against its first parent).
- **Show History** (`git.show_history`; file tree, tab menu, *Git* menu): the log narrowed to
  one file or folder. A single file is followed across renames. The path chip above the
  list removes the filter. Show History starts from the whole history of that path: a text,
  author or ref filter typed earlier is cleared (the repository's other filters are not
  kept for it).
- **Refresh**: when a commit, checkout, fetch, tag or branch change moves a ref (also one
  made in a terminal) the list is read again in the background; the selected commit and the
  scroll position stay.
- **Limits**: the history is read in portions, so the list is usable at once. At
  `git.log.max_commits` (200000) it stops; the last row, *Load more commits…*, reads on.
  `git.log.order` chooses `"topo"` (default) or `"date"` order.

### Commit actions

Right-click a commit (or use the *Git* menu / palette on the selected one). Every action
runs in the background, shows git's own message when git refuses, and reads the log again;
nothing is stashed for you, so a working tree git cannot work in (local changes in the way)
is left alone.

- **Checkout…** (`git.checkout_commit`): when a branch points at the commit you choose
  "Switch to branch X" or "Detached HEAD at abc1234"; otherwise HEAD is detached at once (the
  status bar shows `(detached abc1234)`; commits made there belong to no branch).
- **New Branch Here…** (`git.create_branch_at`): asks for a name; the branch is created at the
  commit and not checked out (Checkout… switches to it).
- **New Tag Here…** (`git.create_tag_at`): a name (checked like git does) and an optional
  message; with a message the tag is annotated.
- **Cherry-Pick** / **Revert** (`git.cherry_pick`, `git.revert_commit`): a new commit on the
  current branch. A merge commit is taken against its first parent (`-m 1`); it asks first and
  says so. The new commit is selected in the list afterwards. When conflicts stop it, the Git
  Log shows a banner "Cherry-pick in progress": resolve the files in the Changes pane, stage
  them, then **Continue** (`git.cherry_pick_continue`, `git.revert_continue`) or **Abort**
  (`git.cherry_pick_abort`, `git.revert_abort`; asks, the resolutions so far are lost).
- **Reset Here ▸ Soft / Mixed / Hard…** (`git.reset_to_commit`, argument
  `mode`): each asks, naming the branch and the target. *Soft* keeps the index and the files,
  *Mixed* resets the index, *Hard* resets the files too. Hard lists the files that lose their
  changes (staged, unstaged) and the untracked or ignored files that files of the target
  commit would overwrite (git does that without asking; other untracked and ignored files are
  not touched). Before it resets it keeps a copy of them in **Local History** (reason "Before
  discard") so you can restore them from there. If a file cannot be read or written, nothing
  is reset. Files Local History does not keep by its rules (too big: `history.max_file_kb`,
  binary, excluded by `history.exclude`) are named in the question with the reason and a
  warning: there is no other backup for them. With Local History off the question says in
  capitals that the changes cannot be restored. After the reset the status bar says how many
  files were kept and how many were not.
- **Compare with Local…** (`git.compare_with_local`): a list of the files that differ between
  the commit and the working tree (tracked files); choosing one opens a diff tab, the commit's
  version against the file on disk.

## Settings

All under `git` (see the [settings reference](reference/settings.md)): `enabled`, `path`,
`gutter`, `blame_inline`, `fetch_interval_minutes`, `status_debounce_ms`,
`status_poll_seconds`, `stage_resolved_on_save`, `command_log_size`,
`trust_wsl_repositories`, `wsl_mode`.
The diff view: `diff.web_view`, `diff.layout`, `diff.ignore_whitespace`, `diff.word_diff`,
`diff.max_lines`.

## Not yet (later milestones)

Stash, tag management (deleting and pushing tags), rebase and a 3-way merge view are not part
of the editor yet. The Git Log changes history only through the commit actions above.
Submodules are shown but not managed.
