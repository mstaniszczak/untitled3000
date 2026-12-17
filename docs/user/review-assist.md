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

The **semantic diff** reads both sides of a file and labels the hunks that change no code,
so you can pass over them, and the hunks that only rearrange code, so you know what to look
for:

- **cosmetic** — the hunk only changes formatting (spacing, line breaks, quotes, the
  spelling of a number), comments, blank lines or the order of the names inside one
  `from x import (a, b)`. For Python the code on both sides is parsed and compared: the
  hunk is cosmetic only when the code it replaces and the code it puts in are *exactly* the
  same program — any change of a name, an operator, a constant, a string, a default value,
  a decorator or the order of statements is not cosmetic. A cosmetic hunk is **folded**
  (*cosmetic: N lines*); **Show lines** unfolds it, and it never folds while the cursor is
  inside it. A comment that tools read — `# type:`, `# noqa`, `# pragma`, `# pylint:`,
  `# fmt:`, `# isort:`, `# mypy:`, `# pyright:`, `# ruff:` — is never cosmetic: adding,
  removing or changing one changes what a type checker, linter, formatter or coverage does.
- **imports reordered** — only the order of whole import statements changed. Not cosmetic
  and not folded: a module runs when it is imported, so its side effects now run in another
  order. `from __future__` imports never count as reordered.
- **looks like rename X → Y (N places)** — the code is the same after replacing one name
  with another. It is offered only for a name local to the changed function or class, or
  a name defined in this file that is gone from the new version while the new name was
  nowhere in the old one — never for an attribute (`o.get` → `o.pop`), a keyword argument,
  an imported name, a builtin (`int` → `str`) or a decorator taken from elsewhere. *N*
  counts the hunks of this file with that rename. It is a hint: no type information is used
  and other files are not checked. Renamed hunks stay unfolded.
- **moved from … / moved to …** — the hunk only removes (or adds) whole functions or classes
  that appear unchanged elsewhere in the same file (*line N*), in the same scope, and
  nothing they moved past uses their name. **moved (scope or order changed)** — the code is
  equal, but it now sits in another class, function or file, or it moved past a same-name
  definition or code that uses it (`x = f()` above its new place): check that it still
  behaves the same. In the Agent changes review, definitions moved to or from another
  changed Python file of the same change are found too. The tooltip names the definition
  and the other place. Moved hunks stay unfolded.

Files that are not Python, Python files that do not parse (a syntax error, Python 2, a
template) and big Python files (over 120 000 characters — parsing them would make the
editor stutter) get a simpler, strict rule: a hunk is cosmetic only when its lines differ
in trailing whitespace, in line endings (CRLF / LF) and — for languages where it does not
matter (JSON, JavaScript / TypeScript, CSS, C / C++, SQL) — in indentation. Blank lines count as lines: adding or removing one is not
cosmetic here. Whitespace
*inside* a line is never ignored: it can be part of a string, a regex or a `content:`
value, or separate two words (`/tmp /foo` is not `/tmp/foo`, `"a b"` is not `"a  b"`); in
JSON, spaces outside strings (next to `{ } [ ] , :` too) are layout. Indentation counts
everywhere else (YAML, Makefiles, Markdown, Python that does not parse ...) and in a
JavaScript / C++ / SQL file that may hold a multi-line string (a backtick, a raw string, a
line with an odd number of quotes). Trailing whitespace counts after a line-continuation
backslash, as the two-space line break of Markdown, in YAML files with a `|` / `>` block,
in shell files with a here-document and in Python files with a triple-quoted string. Its
tooltip says the file was not read as code. An added or deleted file is never cosmetic, nor is a changed `#!` line
or encoding declaration.

Labels are **hints**, not a review: nothing is hidden for good, every folded hunk is one
click away, and a hunk the analysis is not sure about gets no label at all. Settings
(Preferences: Settings):

- `"review.collapse_cosmetic": true` — fold cosmetic hunks (false: only the label);
- `"review.comments_are_cosmetic": true` — false: a changed comment is not cosmetic;
- `"review.docstrings_are_cosmetic": false` — true: a changed docstring is cosmetic (other
  strings never are).

## Risk triage

Every hunk of a diff tab gets a badge saying how much attention it deserves —
**risk: api change**, **dependency**, **sensitive**, **logic** or **test** — and the
tooltip lists the *reasons* ("calls `subprocess.run`", "removes public function `load`"). A
hunk that matches several classes gets the first of this list:

1. **api** — a changed signature or a removed public (non-underscore) function, method or
   class, a change of `__all__` (a public export of a JS / TS file in other languages);
2. **dependency** — `pyproject.toml` dependencies, `requirements*.txt`, lock files,
   `package.json` dependencies, an import of a third-party package that no `pyproject.toml`
   or `requirements*.txt` of the project declares (the reason says which check applied; a
   declared package imported somewhere new is not a dependency change);
3. **sensitive** — subprocesses, SQL, file access, network, authentication, `eval` /
   `exec`, secrets (a literal given to `password` / `token` / `api_key`, a secret read from
   the environment). A call you removed is named too ("removes the call to …");
4. **logic** — any other change of code;
5. **test** — a change in a test file (a `test` / `tests` / `__tests__` / `spec` folder,
   `test_*.py`, `*_test.py`, `*.spec.ts`, …; not `scripts/test.sh`), unless it changes a
   dependency. The reasons still say what the test code does ("in a test file; calls
   `subprocess.run`"), and a `conftest.py` that does something sensitive is *sensitive*
   because pytest runs it by itself;
6. **cosmetic** — only when the semantic diff is *sure* the code did not change (the badge
   is its cosmetic one, and only that folds the hunk).

Python is read as code. Other languages, and Python that does not parse or is very large,
are judged by their path and by words on the changed lines; the reason then says "read as
text". **These are heuristics.** The reason is always shown, a class is never a verdict and
**nothing is hidden because of it**: a hunk is never folded by its risk.

**Built-in critical paths.** A change in files that run or ship code is at least
**sensitive** even when no word on the line gives it away; the reason says
"in critical path `<pattern>` (built-in default)". Built in: `.github/workflows/**`,
`.gitlab-ci.yml`, `Dockerfile*`, `docker-compose*.yml` / `compose*.yml` (and `.yaml`),
`*.sh`, `*.bash`, `*.ps1`, `*.psm1`, `*.bat`, `*.cmd`, `.env*` (not `.env.example`,
`.env.sample`, `.env.template`), `setup.py`, `setup.cfg`, `package.json`, `.npmrc`. A hunk
that changes only comments or blank lines is not raised, and a *dependency* change in
`setup.py` / `setup.cfg` / `package.json` stays *dependency*. `pyproject.toml` is not on the
list as a whole (its dependency sections are *dependency*, and an `index-url` is found by
text, below). The list is the setting `review.default_critical_paths`: edit it to add or
remove paths (an entry starting with `!` excludes a name), or set it to `[]` to switch the
built-in paths off; the signals below stay. Being a *machine* setting it is read from your
own settings, and a project's `.untitled/project.json` cannot change it unless you trust the
folder, so a folder you have not checked cannot empty it.

**Built-in signals in scripts and manifests** (in the changed lines, read as text; they do
not depend on the list above): a download piped into a shell or interpreter
(`curl … | sh`, `wget … | sudo bash`, `bash -c "$(curl …)"`), PowerShell
`Invoke-Expression` / `iex` and `powershell -enc` / `-EncodedCommand`, `rm -rf` of an
absolute or home path, `curl` / `wget` with an option or a URL in scripts, CI files,
Dockerfiles and Makefiles, an unquoted `API_TOKEN=value` (a name with TOKEN, SECRET, PASSWORD, KEY or
API and a value of 3+ characters; `KEY=` and `KEY=${OTHER}` are not) in `.env*` files,
`preinstall` / `install` / `postinstall` / `prepare` scripts in `package.json`,
`index-url` / `extra-index-url` / `[[tool.uv.index]]`, and `install_requires` (and the
like) in `setup.py` / `setup.cfg`, which count as *dependency*. HTML files (`.html`,
`.htm`) are read too: a `<script src>` from a remote URL and `eval(` are *sensitive*; the
text of the page is not. `CMakeLists.txt` is read as code (`execute_process`,
`file(DOWNLOAD …)`); other `.md` / `.txt` / `.svg` files are still not scanned.

**Your own rules.** `.untitled/project.json` may add to the built-in lists:

```jsonc
"review": {
  "critical_paths": ["src/orders/**", "*.pem"],  // a hunk in these files is at least "sensitive"
  "sensitive_calls": ["send_email", "billing.*"],  // calls / imports that are "sensitive"
  "test_paths": ["spec_helpers/**"]               // recorded; see below
}
```

Patterns support `*`, `?` and `**` only (at most 8 wildcards in one entry; longer ones are
ignored). Rules only **raise** a hunk, never lower it, so a folder you have not trusted cannot use
them to make a change look harmless (they run nothing, so they apply there too). Because
moving a hunk down to *test* would lower it, `test_paths` does not change a class; it only
adds a note to the reason. Patterns use `*` (inside a name), `**` (any folders), a bare name
matches at any depth (`auth` = the folder or file `auth` anywhere); `sensitive_calls`
matches a call by its name (`send_email` also matches `mail.send_email`, `billing.*` the
names below `billing`). In files read as text (not Python) each dotted name on a changed
line is matched the same way, so `billing.*` works there too. The settings check points out
a value that is not a list of strings.

**In the Agent changes list.** The *By file* / *By risk* switch above the list (or the
commands *Review: Group Agent Changes by Risk* / *by File*) lists the changed **hunks**
under the class headings, most important first; each line shows the file, the changed
lines, and the reason, and a click opens the diff at the hunk (the list is checked again when a file changes, so a
click on a list that was just replaced is ignored). Beyond 200 hunks the rest of
each class is counted ("N more"); files whose content before the change is unknown, binary
or very large are counted as not analysed. `"review.default_grouping": "risk"` starts the
list that way.

## Complexity

When a change makes a **Python function clearly more complex**, the first hunk that touches
it gets a badge such as **`parse: 6 → 14`**; the tooltip lists every function of that hunk
(the badge shows the worst).

The number is the *cyclomatic complexity* of the function: 1, plus 1 for each `if` / `elif`,
`for`, `while`, `except` handler, conditional expression (`a if c else b`), extra operand of
`and` / `or`, `for` clause and `if` of a comprehension, and `case` of a `match`. A nested
function counts on its own, not in the function around it; a method is `Class.method`.

- A function that already existed is labelled when its complexity rose by at least
  `"review.complexity_min_increase"` (default `3`). A fall is never shown.
- A function that is *new* in the diff is labelled (`name: new → 12`) when its complexity is
  at least `"review.complexity_warn"` (default `10`; `0` = never for new functions).
- `"review.complexity_min_increase": 0` switches the whole feature off.

**This is a heuristic.** Functions are matched by their name (with the class or function
around them), so a **renamed or moved function counts as new**. Several definitions of one
name (`@overload`, a property's getter and setter) are matched in order when both sides have
the same number of them; when the number changed, that name is left out (which one is new is
a guess), unless the name is new altogether (the most complex one is shown as new). The badge sits on the first hunk that really *changes a line* of the function (context
lines do not count; a change inside a nested function belongs to that function). Only Python files are looked at, and nothing is
shown for a file that does not parse or is very large (over 120 000 characters). A badge
never folds or hides a hunk.

## Test coverage of the changed lines

When your project has a **coverage report**, the diff shows which of the **changed lines no
test ran**: a solid strip at the left edge of the line, and a badge on the hunk, such as
**`3 of 12 changed lines not covered`**. Lines the report does not list (comments, blank
lines, the continuation of a long statement) are not counted; a hunk whose changed lines all
ran has no badge. A Python file that is not in the report at all gets the badge **`not in the
coverage data`** on its first hunk, for example a new file that no test imports.

**Making the report.** Untitled 3000 reads what coverage.py writes, nothing else:

```
python -m coverage run -m pytest
python -m coverage json          # coverage.json  (or: python -m coverage xml  ->  coverage.xml)
```

Leave `coverage.json` or `coverage.xml` in the project folder, or name the file with the
setting `"review.coverage_file"` (relative to the project; empty = look in the project folder
and in `.untitled/local/coverage/`, and use the newest). The setting is a *machine* setting: a
folder's own project settings can set it only when you trust the folder. A report made inside
Docker works too — the paths in it (`/app/shop/cart.py`) are only compared with your file's
path, never opened; run the tests there with the project mounted and the report written to the
project folder:

```
docker compose run --rm app sh -c "python -m coverage run -m pytest && python -m coverage json"
```

**When the data may be old.** If you saved the file *after* the tests started, the marks turn
dashed and the badge says **`... not covered, data older than file`**: the line numbers may no
longer fit. Run the tests again. The start of the tests is taken from the `run.json` the editor's own
test run writes, else from the report's own time (when it has a time zone), else from its file
time.

**When nothing is shown.** The diff must show the file as it is on disk now (not a commit, a
staged version, an earlier turn of the agent or a tab with unsaved changes). A report in the
project folder or in `.untitled/local/coverage/` that is a link or junction (or behind a linked
folder) is not used; a report you name in `"review.coverage_file"` may be a link, it is your own
choice. A report larger than 20 MB, broken, or one that cannot be told apart for this file (two
files it lists could both be it) is ignored; so is a path in it that nothing else vouches for
(a lone `cart.py` could be any `cart.py`). The badge `not in the coverage data` appears only
for a Python file that is not a test and sits beside files the report does cover (in the same
top-level folder of the project, for a file in the project folder: beside other files there).
The time of a `coverage.json` written without a time zone is not trusted (a container may use
another clock): the report's file time is used instead.

**Updating.** A new report in the project folder updates the open diffs when the editor sees
the file change (it does not for a file your `.gitignore` hides, or on a network share or in
WSL: the next refresh of the diff reads it). A report you name outside every project is watched;
a report written by the editor's own run updates them at once.

## Diagnostics on the changed lines

A diff tab marks the errors (red), warnings and information the editor already knows - from the
language servers, the settings problems and plugins - on the **added lines** they cover; the
tooltip has the message, the source and the code. A label on the hunk counts them (`2 errors,
1 warning`).

- In an **agent change** (checkpoint against the current text) only the *new* problems are
  counted (`2 new errors`): one the file already had at the checkpoint (same source, code and
  message) is "was there before" - still marked, not counted. If the editor has no record of the
  checkpoint, or the file was not checked then (it was not open, or a server was still working
  on it), nothing is claimed and all are counted.
- Shown only when the diff displays the file as it is now: an old commit, staged text or most
  past turns of the agent show nothing (a turn whose result is still the current text does show
  the marks, without "new").
- The marks are as fresh as the servers' last answer: just after a file changes on disk (an agent
  edited it, above all one that is not open) they can sit on the old lines for a moment.
- A file nobody has checked gets a quiet label `diagnostics: not checked` on its first hunk;
  open the file in a tab to get its problems. The editor never starts a language server for this.
- `"review.diagnostics": false` switches it off.

## Ask the agent about a hunk

Every hunk of a diff tab has an **Ask the agent** button on its header (and the command
*Review: Ask the Agent About This Hunk* asks about the hunk at the cursor). It opens the prompt
box at the bottom of the window, prefilled with the file, the changed lines and a *question
id*; type your question after it and press **Enter**. The prompt goes to your project's Claude
Code terminal exactly like the other Claude actions (the same target choice, the same waiting
while Claude Code is busy, `claude.auto_submit`); without a Claude Code terminal the status
bar says so and nothing else happens.

- The agent answers in the terminal as usual. If it calls its `answer_review_question` tool
  (it is asked to), the answer is added to the question's **review thread**: on an agent diff
  the question is a thread of the page (reply, resolve, copy as Markdown - see below), on any
  other diff the hunk shows a note, labelled *Agent* and *local only*: "Asked - the answer will
  appear here; see the terminal" until then. An agent that never calls the tool leaves the
  answer in the terminal only.
- A note marked *Outdated* was written for lines whose content changed since.
- The question appears only once the prompt went out (or waits for a busy Claude Code); a prompt
  that is cancelled, replaced by a newer waiting one or refused leaves nothing. If you delete the
  question id from the text, the prompt is still sent but the answer cannot be linked to the hunk.
- A question the agent answered is kept per project (`.untitled/local/review-threads/`) until you
  resolve it (the hunk's *Resolve question* button, or the thread's *Resolve*). A question nobody
  can answer any more - asked more than 12 hours ago, its terminal closed, or the editor
  restarted - is dropped, and "Asked" shows only while the agent can still answer. An answer
  for an unknown or old question, or from another terminal, is refused and the agent is told to
  answer in the terminal. Each editor window keeps its own record of what you took back, so
  another window of the same project can drop a question that is still waiting. Answers are untrusted text, shown as plain text
  and never posted to a pull request.
- It uses the same local MCP server as the review guide, so `review.agent_guide` (and
  `review.enabled`) must be on.

## Review threads with the agent

In the diff of an agent change (the *Agent changes* list: a file's diff since a checkpoint, or a
turn) you can talk with Claude Code the way you would in a merge request: comment on any lines,
the agent answers in the same thread, you answer back, and you resolve it when you are satisfied.

* **Start a thread.** Select lines (or put the cursor on one) and use *Comment...* in the context
  menu or *Review: Comment on Lines with the Agent...*. Type the comment; the prompt box of
  Claude Code opens with the thread id, the file and lines and, for a reply, the thread so far.
  Press Enter to send it. The thread appears in the diff only when the prompt went out. It
  needs a Claude Code started by the editor's terminal; without one the command says so.
* **The agent's reply** arrives through its `reply_review_thread` tool and shows in the thread
  as "Claude". It may answer up to three times to one prompt (answer, fix, say so). It cannot
  resolve a thread. If it only answers in the terminal, nothing shows in the diff.
* **Reply, resolve, reopen** with the buttons of the thread. Your next message is a new prompt.
* **Outdated.** When the lines changed, the thread stays where it was and says *the code
  changed* with the lines as they are now. Threads are found again by their lines' content, so
  they also show in other diffs of the same file (another checkpoint, a turn).
* **Kept per project** in `.untitled/local/review-threads/` until you resolve them. When the
  history of checkpoints is trimmed, open threads stay, resolved ones go with their checkpoint.
* **The list.** The Agent changes list shows the number of open threads of each file; *Review:
  Show Review Threads* lists the threads of the open diff.
* **Export.** *Review: Copy Thread as Markdown* puts a thread on the clipboard for a merge
  request comment or a commit message. Nothing is posted.

The questions of *Ask the agent about a hunk* are threads too (kept until you resolve them).
*Review: Next Review Thread* / *Previous Review Thread* move over the open threads of a diff.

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
- **A turn at a time.** Choose *This turn* (or *Review: Show Last Turn*) in the Agent
  changes pane to see only what the agent changed for one prompt; the guide of that turn
  and its tour apply, and the pane says how many lines and files the turn changed and warns
  when a turn is unusually big (`review.turn_warn_lines`, `review.turn_warn_files`; `0` =
  off). See [Agent changes](agent-changes.md#one-turn-at-a-time).
- **Per window.** A guide (and a question you asked) belongs to the window whose terminal
  sent it: two windows on the same project, each with its own Claude Code, keep their own
  tour and their own answers, and closing one terminal drops only its guides. The notes
  still show on the hunks of a diff tab in any window. Guides and questions are kept in
  memory only: they are gone when you close the editor.
- **Guide text is only taken** when every path in it is inside the project; otherwise the
  agent is told what was wrong and may try again.

The editor does this by passing a small local MCP server (`untitled3000`) and a
permission for its two tools, `submit_review_guide` and `answer_review_question` (see
[Ask the agent](#ask-the-agent-about-a-hunk)), to the `claude` it starts, next to
the hooks. Your own MCP servers keep working. The permission is passed so that you are not
asked each time; this has not been checked in every Claude Code version - if Claude Code
asks, allow the tool once. A terminal profile with its own `--settings` keeps it: the tool
then asks you the first time.

Agents do not know about the tool unless told: **Review: Copy Agent Instructions** copies
a short snippet to paste into your project's `CLAUDE.md` (the editor never edits it); it covers
both tools.

To switch it off set `"review.agent_guide": false` (the endpoint stops answering at once;
Claude Code terminals started afterwards get no flags). `review.enabled: false` switches
it off too.

## Run the tests with coverage

*Review: Run Tests with Coverage* runs the project's tests under
[coverage.py](https://coverage.readthedocs.io) and keeps the report for the diff tabs (the marks
that use it come with them). It runs `python -m coverage run -m pytest`, then `coverage json`, in
the project's folder.

- **Which Python.** The project's own, the one the debugger would use: `"python"` in
  `.untitled/project.json`, else the project's `.venv` / `venv`, else `python` on `PATH`. Never
  the Python that ships with the editor, and never the editor's own (also not when `python` on
  `PATH` happens to be the editor's environment). A project inside WSL runs
  in its distribution. A project whose Python lives in a Docker container runs there: see
  *Tests in a Docker project* below.
- **Nothing is installed.** If coverage or pytest is missing in that Python, the Debug Console and
  the status bar say so and show how to add them (`<python> -m pip install coverage pytest`, or
  `uv add --dev coverage pytest`); you do it, in your own environment.
- **It runs what is saved on disk.** Unsaved changes in open tabs are not part of the run: save
  first.
- **Output** streams into the Debug Console; the status bar shows the start, the result and a
  *Coverage: running* field (click it to cancel). The run refuses to start while a debug session
  runs (the console belongs to it), when one runs already in this project, and in a folder that is
  not trusted (the editor asks, as it does for debugging). It never starts by itself.
- **The report** is made when the tests ran, also when some of them fail (exit code 0 or 1); not
  when pytest could not start, was interrupted (for example by collection errors), collected
  nothing, or the run was cancelled, nor when another test command ends with a code other than 0
  or 1. It goes to `.untitled/local/coverage/` (`coverage.json`, the data file
  `.coverage` and `run.json` with the moment the tests started); a new report replaces the old
  one (the report first, then `run.json`: if that second step fails the marks may look older than
  they are, and the console says so), and a failed or cancelled run leaves the old one. A project that configures
  coverage's parallel mode is combined first.
- **Cancel** (*Review: Cancel Coverage Run*, or the status field) kills the whole process tree.
  So does closing the window or switching the window to another project (in WSL as well).
- **Tests in a Docker project.** When the project's Python is in a container (the rule of the
  Python choice above: no `"python"` in project.json and no `.venv`, but a compose file or
  `"docker": {"service"}`), the tests run in the container. The service and the way are those of
  *Docker: Run Tests in Container*: the project's `"docker": {"service"}` (else the only or first
  running service), and `docker.run_mode` (`auto`: `docker exec` into the running container, else
  a new container that is removed afterwards - without its dependencies: start those yourself in
  the Docker pane). The command is the project's `"docker": {"test_command"}` (else the setting
  `docker.test_command`) and must be `pytest ...`, `python -m pytest ...` or `python <script> ...`
  (`python manage.py test`); it runs as `python -m coverage run ...`. `make`, `tox`, `uv run` or a
  shell line cannot be run under coverage: the message says so. `review.coverage_command` is added
  to a pytest command only. The project must be bind-mounted (`volumes: - .:/app`, not read-only):
  the report is written to `.untitled/local/coverage/` through the mount, with file names relative
  to the project. Coverage and pytest must be in the image: nothing is installed or started for
  you (only an image that was never built or pulled is made by Compose first, which takes a while). Cancel ends the tests *inside* the container (a new container is removed), also when
  you close the window (the editor waits for that at most 2 seconds; a slower Docker may leave
  them running). Docker inside a WSL distribution works too.
- **`review.coverage_command`** - extra arguments for pytest, a list with one string per argument
  (`["-x", "tests/unit"]`), `[]` by default. A list rather than a command line: nothing is split
  or quoted, so it means the same on Windows, Linux and inside WSL. A machine setting: a project's
  own `project.json` can set it only in a trusted folder.
- **`review.coverage_test_command`** - what runs the tests on this machine and in WSL, `"pytest"`
  by default. The same forms as the Docker test command (POSIX quoting): `pytest ...`,
  `python -m pytest ...`, `python <script> ...` or `python -m <module> ...`. For a Django project
  that is not pytest:

  ```jsonc
  "review.coverage_test_command": "python manage.py test"
  ```

  (with pytest-django, the default `pytest` works too). `python` in it always means the project's
  own Python the run chose (never another interpreter, whatever path the command names), and
  only the arguments after it are used. `review.coverage_command` is added to a pytest command
  only. When the tests are not pytest only coverage must be installed, and the report is made on
  the same rule (exit code 0 or 1). `make`, `tox`, `uv run` or a shell line are refused with the
  list of what works, before anything starts. A machine setting like the one above. A Docker
  project keeps using its own `test_command`.
