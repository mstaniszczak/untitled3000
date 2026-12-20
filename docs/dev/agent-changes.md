# Agent changes review (the model and the store)

When an AI agent (today: Claude Code in the editor's terminal, connected through the
[IDE bridge](claude-bridge.md)) changes files, the review lists the files changed since a
**checkpoint**, shows each as a diff (content at the checkpoint ↔ now) and lets the user
accept or revert per file or per hunk. Everything is local: no agent SDK, no network.

This page describes the wx-free part — the pure model (`core/agent_changes.py`) and the
store (`services/agent_changes/`) — and, at the end, [the UI](#the-ui) built on it: the
Claude Code hooks, the diff source, the "Agent changes" pane and the commands (user guide:
[Agent changes](../user/agent-changes.md)).

## The model

* **Checkpoint** `(id, time_ms, project_root, label, origin, session)`; `origin` is
  `prompt` (the editor handed a prompt to an agent), `manual` (the user asked for one) or
  `turn_end` (the agent finished a turn). Ids are `cp-<time ms>-<12 hex>`: unique, sortable,
  a safe file name. `session` is an opaque tag (`valid_session`: 1–80 of `A-Za-z0-9._:-`;
  `""` = none) shared by the checkpoints of one agent session — the store only keeps it;
  the UI uses it to pick the default start of the list (below).
* **The chain.** A project's checkpoints form one sequence, oldest first. Every change is
  noted against the *newest* checkpoint, so a file without a record in checkpoint N did not
  change while N was the newest: **its content at N is the earliest record at or after N**
  (`record_at`), or — no record at all — what is on disk now. That answers both "since
  checkpoint N" (`changes(cp)`) and "between N and M" (`changes(cp, until=cp_m)`; a later
  feature compares turn by turn).
* **File record** (per checkpoint and file): its **pre-image** (content at the checkpoint;
  `None` = not resolved yet) and `noted` (a change was seen while the checkpoint was newest).
* **Pre-image** `(kind, exists, digest, size, where, snapshot_id, git_oid, git_path,
  reason)`. `exists`: True, False = the file did not exist (a new file: **revert =
  delete**), None = unknown (kind `unknown`; never read it as "absent"). `digest` is the
  SHA-256 of the bytes; `where` says where the bytes are kept: `history` (a local-history
  snapshot), `memory` (history keeps nothing; gone after a restart), `git` (a blob), `""`
  (nowhere: compared by digest, never restored). `revertible` is only a hint for the list;
  what a revert does is decided by `revert_plan` (below).

### Pre-image kinds and their order

Best first (`RANK`); when two describe a file's content at a checkpoint the better one stays:

| kind | where it comes from | exact? |
|---|---|---|
| `disk` | read by the store when the checkpoint was taken (see below) | yes |
| `source` | the agent's protocol gave the old text (e.g. the old side of `openDiff`) | yes, if recorded before the change |
| `buffer` | the editor's buffer, in sync with the disk | yes, if clean |
| `git_blob` | git listed the file as neither changed, staged, untracked nor ignored at the checkpoint: the blob at the checkpoint's commit (`cat-file --filters`) | yes (modulo `assume-unchanged` / filters) |
| `history` | the newest local-history version at or before the checkpoint time with a reason that says it was on disk (`BASELINE_REASONS`: `save`, `agent` — not `reload`, which may hold a dirty buffer's text, nor `revert`, which may hold a buffer's text before a restore); `agent` versions of other checkpoints count (they were on disk) | may be stale (`revert_plan` sets `stale_risk`) |
| `unknown` | none of the above: listed (while the file exists), no revert, `reason` for the UI | — |
| `accepted` | a baseline the user accepted (never replaced by the others) | — |

**"Did not exist" is only concluded from a positive check** (`_locate`): the commit exists
and its listing (`ls-tree -r -t -z -l <head>^{commit}`, [below](#git-processes)) has no such
entry, and
the nearest existing folder above it is a folder of that commit — not a submodule (gitlink)
or a file; on a case-insensitive file system (`case_insensitive_fs`: Windows except WSL
projects, a probed macOS volume) no name differing only in case either. A submodule on the
way, a failing filter (`cat-file --filters` exits 128, e.g. a required LFS filter missing), a
blob over 32 MiB or any git error gives `unknown` with a reason — never "absent", whose revert
would delete the file. Gitlinks are found at resolution time (the folder's entry type in the
commit), so no list of submodules has to be kept with the checkpoint.

**Which repository** (`CheckpointData.git_for(path)`): a checkpoint holds the facts of the
repository holding the project root (`git`) and of the repositories nested inside the
project (`nested`, see below); a file's facts are those of the **innermost** one holding it
(the shortest relative path). A nested repository's facts win even when they are incomplete
(its status failed or timed out: recorded as `complete` False) — the outer repository never
vouches for a file inside a nested one. A nested repository that was *not* found (deeper
than the search, over the cap) falls back to the outer facts, which are safe there: git
lists an embedded repository as an untracked or ignored `dir/` (not clean), and a
submodule is a gitlink on the way (`unknown`, above). So a registered submodule that the
search finds uses its own commit (innermost wins); one it does not find stays `unknown`.

**Case.** Records are keyed by `core.agent_changes.file_key`: `path_key`, case-folded on
Windows except for WSL paths (`core.paths.is_wsl_path` — a Linux file system, where `Foo.txt`
and `foo.txt` are two files and keep two records). macOS and Linux keys keep the case: on a
case-insensitive macOS volume two spellings of one file give two records that read the same
file (shown twice, never two files merged). Git's case-insensitive lookup is gated on the
probe (`case_insensitive_fs`: Windows → not WSL; elsewhere `samefile` of a name and its
swapped-case spelling, once per project), so on a case-sensitive file system a name that
differs only in case from a committed one is a different file that did not exist. Windows
folders with per-directory case sensitivity are treated as case-insensitive (known gap).

`source`, `buffer` and `disk` are *recorded* by the caller (`record_pre_image`); `git_blob`
and `history` are *resolved* when the changes are listed, for a noted file without a
recorded pre-image, and kept (an `unknown` is looked for again next time).

A recorded pre-image is kept only while it can describe the checkpoint: **before a change
of the file was noted**, or — once one was — when `as_of_ms` (the time the content was the
file's, e.g. a clean buffer's last load / save) is not after the checkpoint. The old side of
a second edit is the result of the first, not the checkpoint's content.

### What a new checkpoint records

`new_checkpoint` runs `git status --porcelain=v2 -z --branch --untracked-files=normal
--ignored=matching` (the facts: commit + every listed path, at most 5000, else
"incomplete": nothing counts as clean) and reads (`disk` pre-images, at most 200 files /
32 MiB, each within `history.max_file_kb`): every file of the previous checkpoint (noted
ones first — that makes the range "previous ↔ this one" exact; the bytes are stored for
this checkpoint even when the previous one holds the same, since that one can be pruned) and the files git lists as changed or untracked (they have no exact
source otherwise; the files of a wholly untracked folder, which status lists as `dir/`, come
from one `git ls-files --others --exclude-standard -- <dir> <dir> …` within the same caps;
ignored files are not read). The files are read several at a time, in this order and within
these bounds (`_capture`: at most `CAPTURE_AHEAD` files beyond the byte bound are read for
nothing), and kept while the next ones are read. `git status` runs while `rev-parse` checks
that the repository is still the one found last time (`_fresh_status`); when it is not, the
one there now is asked instead. **Hand the prompt to the agent only after
`new_checkpoint` returned**: a file it changes meanwhile would be captured changed.

Checkpoints of one project are **serialised** (an `asyncio.Lock` per project, FIFO, so they
get their times in the order of the calls; unrelated projects do not wait for each other; a
failed one releases the lock): the time is taken from the chain's newest entry, so a second
checkpoint must not read the chain before the first is published — the Stop hook and the
next prompt (typed while the agent worked) arrive milliseconds apart. `new_checkpoint(...,
before=fn)` awaits `fn()` inside that order, before the chain is read: the scan of a project
without file events ([below](#projects-without-file-events-the-scan)) runs there, so the
newest checkpoint stays the newest while it runs and a checkpoint asked for meanwhile comes
after the new one. `fn` must be bounded and must not take a checkpoint of the same project
(it would wait for itself); nothing else of the store waits for the order (listing, accept,
notes, `capture_before_write`, other projects).

**Changes git saw, noted late** (`_note_from_status`, on the writer before the capture):
every file the new status lists as changed / untracked (not ignored) that the previous
checkpoint's facts of the *same* repository vouched for as clean, at the *same* commit, is
noted against the previous checkpoint. It changed while that one was the newest, whether or
not an event said so — what a project without file events cannot see otherwise (a deleted
file: the scan finds modified files only; a file moved keeping its time), and a late or
lost watcher event. A staged rename (`git mv a b`) notes the old path too (status's
`orig_path`), so `a` is listed as deleted. After a commit (the heads differ) nothing is
concluded. **Whose changes:** git cannot tell who changed a file, so everything that
changed since the previous checkpoint lands in its range — also the user's own edits made
between a turn's end and the next prompt, or while the editor was closed. They show only
when that older checkpoint (or an earlier one) is selected — the default, the last prompt,
starts after them — and a revert asks first when the content may be stale and keeps a
backup of what it replaces.

**Nested repositories.** The same status runs in every repository found inside the project
folder — a project folder that is no repository but holds several (`parcels/.git`,
`util/.git`), a clone in an ignored folder, a submodule (`.git` file) — and their changed /
untracked files are captured too (after the project repository's, within the same caps):

* **The search** (`services/agent_changes/repos.py`, `nested_repos`): folders at most
  `REPO_DEPTH` (3) levels below the root holding a `.git` folder or file, at most
  `MAX_NESTED_REPOS` (32); `.git` folders are not entered, links / junctions not followed.
  Pruned (never looked into): the built-in ignored names, installed dependencies whatever
  `history.exclude` says (`core.agent_scan.REPO_PRUNE`: `node_modules`,
  `bower_components`, `.venv`, `venv`, `.tox`, `.nox`, `site-packages` — a package with a
  `.git` is no repository of the project), `.untitled/local` and the bare names of
  `history.exclude`. A WSL project runs `find` inside the distribution
  (`wsl_command`, argv only: the path is the `cd` argument; `core.agent_scan.
  repo_find_args`: `-xdev -maxdepth 4 -name .git -prune -printf '%h\0' -o ( … ) -prune`;
  6 s, 1 MiB); when it cannot run, and for any other project: a breadth-first `os.scandir`
  walk on the scans' threads (20 000 entries, 2 s). The editor's git hub only discovers the
  repository *above* a file, so there is nothing to reuse.
* **Skipped after the search**: a folder whose repository shares the git common dir of the
  project's repository (a linked worktree of it, e.g. `.claude/worktrees/<name>`): it is
  the same repository, not a nested one — no status, no facts, nothing captured; its files
  get the project repository's facts, which list the worktree folder as untracked or
  ignored (not clean).
* **Cached per project** (monotonic clock) for `NESTED_TTL_S` (60 s): the prompt and the
  turn-end checkpoint of one exchange share one search. A search that failed, timed out or
  hit a bound is reused only for `NESTED_RETRY_S` (10 s); a change of `history.exclude`
  searches again. A repository created within the minute is found by a later checkpoint
  (until then its files fall back as described above).
* **Bounded**: the project repository's status runs alongside the nested stage: the search
  (`SEARCH_BUDGET_S`, 6 s), then the nested statuses, at most `NESTED_CONCURRENCY` (4) at a
  time, each within `NESTED_STATUS_TIMEOUT` (8 s) and all within `NESTED_BUDGET_S` (8 s)
  counted from when they start — a slow project status costs them nothing (cancelling
  kills git's process tree). So the nested stage ends within about 14 s, under the prompt
  gate's 20 s. A repository not done in time, or whose `rev-parse --show-toplevel` is not
  that folder, is recorded with incomplete facts; the other repositories and the
  checkpoint are not affected. The project repository's status keeps its own 30 s limit,
  as before.
* **Cost** for a project that is one ordinary repository: one depth-3 walk of its folders
  (pruned as above; about 100 `scandir` calls and 1 300 entries for this editor's own
  repository — milliseconds, while `git status` itself reads the whole tree) run
  alongside that status, at most once a minute. Finding nothing, the checkpoint and its
  file are exactly as before.

### Listing changes

For every file with a record in the range: base = its content at the checkpoint, target =
its content at `until` (a record) or the disk now (hashed off the loop, or `current` given by
the caller). `change_kind`: equal digests → not listed (a file changed and changed back);
absent at both ends → not listed (created and removed again); `exists` False → `added`;
absent now → `deleted`; else `modified`. An `unknown` base is listed only while the file
exists (nothing says a vanished temporary file ever existed). **A rename** is a delete plus
an add (history is per path).

`changes(cp, paths=[...])` looks at (hashes, resolves, returns) those files only — what a
diff tab of one file needs; `truncated` still speaks of the whole checkpoint. The current
files are read and hashed on `IO_THREADS` (8) threads of the store's own. A listing looks
for the missing pre-images of **all** its files together (`_resolve_all`); one listing of a
project does that at a time, so one that waited finds what the other one found.

### Git processes

Starting git is what costs — about 1.5 s per process inside WSL, however little it does —
so nothing is asked twice, and many questions are one process:

* **A commit is listed once** (`_commit_tree`): `ls-tree -r -t -z -l <head>^{commit}`, kept
  for the last `TREES_KEPT` (8) commits / 16 MiB of listings (`blobs.TreeCache`; a commit
  never changes). It says which file holds a path, its type, mode and stored size, and that
  a path is not there. Over `TREE_MAX_OUTPUT` (8 MiB) or `TREE_TIMEOUT` (20 s), when it
  fails, or in a partial clone (the sizes would make git download every file), the files
  are asked for one by one (`ls-tree <head> -- <path>`); entries found are kept either way.
* **Blobs are read together** (`_read_blobs`, `GitRepo.read_blobs`): one `cat-file --batch
  --filters` per repository and up to 8 MiB / 500 files, at most 4 at a time, its output
  bounded (`BATCH_OUTPUT`). The size in a batch is the one *before* the conversions, so a
  random mark starts each record and a content counts only when the record right after it
  is the one asked for next. A symbolic link (a batch would convert its target like a
  text), a path with a line break or a blank in front, and a big file are read alone, and
  so is whatever a batch did not answer: a required filter that fails ends the whole
  process — the file it stopped at is read alone, the ones after it in another batch.
* **The bytes stay** in `blobs.ByteCache` (64 MiB, by SHA-256, least recently used out):
  what a listing reads to learn a digest is what `pre_image_bytes` shows next.
  `prefetch(changes)` fills it for a list (a new run starts with an empty one). It only
  saves *reading*: every rule (the repository holding the file now, the commit of the
  facts, size, digest, `GIT_BLOB_LIMIT`) is checked as before, and the bytes kept in memory
  because history keeps nothing are elsewhere. `revert_plan` uses it too: an entry is found
  by the SHA-256 the pre-image was recorded with, so it is exactly the content to put back.

| | processes |
|---|---|
| first listing | 1 per commit concerned + 1 per repository (+ `rev-parse` after a restart) |
| the next ones, and showing every file | 0 |
| showing files after a restart | `prefetch`: `rev-parse`, 1 per commit, 1 per repository |
| reverting files that were listed | 0 (`work.plan_reverts` prefetches) |

`tests/services/agent_changes/test_git_processes.py` counts them.

### Accept and revert

* **Accept** = the change leaves the review: `accept(cp, path, new_baseline)` replaces the
  file's baseline at `cp` — the current bytes for the whole file, the old text with the
  accepted hunks applied for a per-hunk accept, `None` to accept a deletion. A baseline equal
  to the file on disk goes to local history; a merged text that was never on disk is no
  version of the file and is kept in memory only (its digest always).
* **Revert** goes through **one call order** — nothing else may decide it:
  1. `changes(cp)` lists the change (with `current_digest`, what the file was then);
  2. right before writing, the UI reads the bytes it is about to overwrite (the file, or the
     open buffer's encoded text) and calls `plan = await revert_plan(change, current)`
     (`current` None = the file does not exist now);
  3. it acts on `plan.action` only: `write` → put `plan.data` (the pre-image, read now and
     checked against its digest) into the file through the document layer, so open buffers
     follow and local history records a `revert` version; `delete` → delete the file (it did
     not exist at the checkpoint); `none` → show `plan.reason` and do nothing — e.g. the
     file changed since the list was made (`REASON_STALE`: refresh), the pre-image is
     unknown or its bytes are gone (pruned history, memory after a restart), the change is
     a range between two checkpoints, or the path leads through a link / junction outside
     the project (`REASON_OUTSIDE`);
  4. `plan.stale_risk` (a `history` pre-image: the newest local-history version, which may
     predate edits made outside the editor) → ask before writing (after the answer, go back
     to step 2: the file may have changed while the question was open).

  Links: files are read with the link followed, but a dangling link is never "did not exist"
  (it is skipped at a checkpoint and unhashed when listed), and a file whose real location
  is outside the project is neither read at a checkpoint nor reverted.

  `pre_image_bytes` is for *showing* the diff only: its `None` means "did not exist",
  "unknown" or "gone" alike. Per-hunk revert: the current text with the chosen rows restored
  from `plan.data` (`core/hunk_restore.restore_rows`), written the same way; the baseline is
  unchanged.

### Known limits of the attribution and the pre-images

* **Checkout conversions.** A `git_blob` pre-image is the blob as `git cat-file --filters`
  gives it — with the working-tree conversions (`core.autocrlf`, `.gitattributes` `eol` /
  `text`, smudge filters). When those settings changed since the checkout, the pre-image can
  differ from the bytes that were on disk: the diff shows that, and a revert writes the
  converted form. **The rule** (`_show_checked_out`): the pre-image is what the
  checkout's own git writes. git inside WSL, or any path that is not a WSL path: the
  `--filters` output as it is. Git for Windows reading a repository on a WSL path (`git.wsl_mode`
  "windows", or the fallback when git inside WSL cannot run; `GitRunner.wsl_target` is
  None there) converts like the Linux git that made the checkout: the read runs with
  `core.eol=lf` and `core.autocrlf` = the repository's own (`--local`) value, else `false`
  (command scope, `GitRepo.show(config=…)`) — the Windows system / global
  `autocrlf=true` does not apply, `.gitattributes` (`eol=crlf`, `-text`, filters) still
  does. A recorded pre-image is verified by digest and size on every read; one that no
  longer matches reads as "no longer available".
  **Known limit (local Windows):** git calls a file clean whatever its line endings when
  the conversion is end-of-line only, so an LF file in an `autocrlf` / `text=auto`
  repository (saved by an editor that writes LF) gets git's CRLF form as its pre-image: the
  diff shows every line changed and a revert would write CRLF. Only a capture at the
  checkpoint (a changed file, or a file of the previous checkpoint) is exact there.
* **Late notes.** File-watcher notes arrive after the fact: a change the agent made right
  before a new checkpoint can be noted after it and land against the newer checkpoint (its
  range then shows no change there, the older one does). A pre-image is always recorded for
  the **newest** checkpoint; one whose content is from before it (`as_of_ms`, e.g. a clean
  buffer loaded earlier) counts when no change was noted since — so if the file changed
  between the content's time and that checkpoint and the note came late, the newest
  checkpoint's range also shows the earlier change. Both errors show more, never less, and
  the revert guard (`current_digest`) still refuses to overwrite anything not listed.
* **After a restart.** Memory-only pre-images and accepted baselines that were never on disk
  (`where == "memory"`) are gone: they read as `REASON_LOST`, the change stays listed but is
  not revertible; the checkpoints themselves, history and git pre-images survive.

## On disk

```
<project>/.untitled/local/agent-changes/<checkpoint-id>.json   eligible project (signed)
<data>/agent-changes/<project-id>/<checkpoint-id>.json         otherwise (not signed)
<project>/.untitled/local/history/ … or <data>/history/…       the pre-images (local history)
```

**Which place**: the rules of local history (`LocalState.store_dir(root, "agent-changes",
writing=…)`, shared with `history_dir`): the project's folder when it is eligible, no write
into it failed in this process and `.untitled` / `local` / `agent-changes` are no link or
junction; else the data folder (`<project-id>` = `history_policy.project_id`). A failed
write into the project calls `LocalState.failed(root)` (as history does: the project's state
uses the data folder for the rest of the run). Reading looks at both places; a checkpoint
found in both: the copy with the larger `saved_ms` wins.

**File format** (`core.agent_changes.to_doc` / `from_doc`; a contract — change it only with
a new `version`, or with an optional field an older build may ignore):

```json
{"format": "u3k-agent-checkpoint", "version": 1,
 "id": "cp-1764800000000-0123456789ab", "time_ms": 1764800000000,
 "root": "C:\\work\\proj", "label": "", "origin": "prompt",
 "session": "t1-0a1b2c3d",                                    (optional, 0.8.1)
 "git": {"repo_root": "C:\\work\\proj", "head": "<40 or 64 hex>|null",
         "dirty": ["src/a.py", "build/"], "complete": true} | null,
 "nested_git": [{"repo_root": "C:\\work\\proj\\parcels", "head": …, "dirty": […],
                 "complete": true}, …],                       (optional, 0.8.1)
 "files": [{"path": "C:\\work\\proj\\src\\a.py", "noted": true,
            "pre": {"kind": "disk", "exists": true, "digest": "<sha256>", "size": 12,
                    "where": "history", "snapshot_id": "<project-id>-p:42"} | null}],
 "overflow": false, "saved_ms": 1764800000123,
 "signature": "hmac-sha256:…"}
```

`nested_git` (the facts of the nested repositories) is written only when there are some, so
a project of one repository writes exactly the old document. It needed no new `version`: an
older build ignores the field (`from_doc` reads known keys only; the signature covers the
whole document either way) and reads `git` as before — for the folder of several
repositories that is today's "no facts", and a `git_blob` pre-image resolved from a nested
repository then reads as gone (its commit is not in the outer repository, and the bytes are
checked against the digest anyway).

Written atomically (temp + replace), coalesced (one write per burst of notes), ASCII JSON.
Local history keeps the bytes as `reason="agent"`, `checkpoint_id=<id>` snapshots
(`entries_for_checkpoint(id)` lists them).

### Checkpoints found in a project folder

A project folder can arrive with someone else's `.untitled/local/` (an archive, a copied
folder). Unlike a local-history version — shown only when the user opens a file's timeline —
a checkpoint would be **listed by the review on its own** and offers *revert*, and a forged
"added" file would invite a revert that deletes it. So, on top of local history's rules:

* **Signed.** A checkpoint written into a project carries an HMAC of its content made with
  the session signer (`LocalState.signer`, key in the data folder). A file there that does
  not verify — unsigned, another installation's, edited — is **ignored**: never listed, never
  changed, moved or deleted (not even by pruning). Without a usable key the checkpoint goes
  to the data folder. The signed body includes a context string (`SIGN_CONTEXT`, not stored
  in the file), so a signature the same key made for other state (a session) never verifies
  as a checkpoint.
* **Bounded.** A checkpoint file in a project folder is read only up to 4 MiB
  (`PROJECT_DOC_BYTES`; a bigger one of ours is written to the data folder instead). A
  listing looks at the newest 2000 names and reads at most 64 MiB per place
  (`LOAD_SCAN_FILES` / `LOAD_SCAN_BYTES`); only files that verify count toward the 200 loaded
  ones (`LOAD_MAX_FILES`), so newer junk cannot push ours out unless it exceeds those bounds.
* **Checked anyway** (`from_doc`): format and version, id pattern (and file name = id), the
  root must be the project's (`file_key`), every file path inside it
  (`history_policy.safe_entry_path`: no `..`, UNC / device spelling, drive switch), kinds /
  `where` from the known sets and consistent, digests / oids / snapshot ids by pattern, git
  paths as safe relative parts, the repository root must contain or lie in the project
  (a `nested_git` root: strictly inside it, a safe path there, each listed once and not the
  `git` one, at most 32), sizes
  and counts bounded (16 MiB per file in the data folder, 4 MiB in a project, at most
  200 files per place, `MAX_FILES` records, 5000
  git paths, label 200 / reason 256 characters). Anything off: the whole file is ignored.
* **Bytes are verified**: `pre_image_bytes` returns bytes only when their SHA-256 equals the
  recorded digest (a replaced history store or git object cannot change what is restored). A
  git blob is read only from the repository whose facts hold the file (`git_for`) — for the
  project's facts the one `discover` finds for the project now, for nested facts the one
  `discover` finds at the recorded root — only when its root is the recorded one, and only
  at that repository's recorded commit.
* **Links**: the folders on the way (`store_dir`) and each checkpoint file (`lstat`) — a link
  or junction is not read; a file is not written through one.

## API

```python
from untitled3000.services.agent_changes import AgentChanges

svc = AgentChanges(history, local_state=app.local_state, git_runner=runner,
                   keep=lambda: core.agent_changes.keep_from(settings.get))
# or AgentChanges.from_settings(settings, history, local_state=..., git_runner=...)

await svc.new_checkpoint(project_root, *, label="", origin="manual",
                         session="", before=None) -> Checkpoint   # one at a time per project
svc.checkpoint_pending(project_root) -> bool               # loop thread: one is being taken
svc.note_changed(project_root, *paths) -> None             # any thread, returns at once
await svc.capture_before_write(project_root, path, *, deadline=None) -> bool
await svc.record_pre_image(project_root, path, data: bytes | None, kind="source",
                           *, as_of_ms=None, encoding_info=None) -> bool
await svc.changes(cp, *, until: Checkpoint | None = None,
                  current: Mapping[path, bytes | None] | None = None,
                  paths: Collection[path] | None = None) -> ChangeSet   # paths: only these
await svc.prefetch(changes) -> None                        # read their bytes together, ahead
await svc.revert_plan(change, current: bytes | None) -> RevertPlan   # the only way to revert
await svc.pre_image_bytes(change) -> bytes | None          # for showing; None: absent / unknown / gone
await svc.target_bytes(change) -> bytes | None             # a range's end (None: the disk)
await svc.accept(cp, path, new_baseline: bytes | None, *, encoding_info=None) -> bool
await svc.checkpoints(project_root) -> list[Checkpoint]    # newest first
await svc.prune(project_root) -> int
await svc.flush(); svc.wait_idle(timeout) -> bool; svc.shutdown()
svc.history_enabled -> bool                                # False: revert is limited
```

`ChangeSet(checkpoint, until, changes: tuple[Change, ...], truncated, history_enabled)` is
iterable. `Change(path, kind, pre_image, checkpoint_id, current_digest, target,
target_checkpoint_id)`; `kind` ∈ `added | modified | deleted`; `revertible` (a hint).
`RevertPlan(action: "write" | "delete" | "none", data, reason, stale_risk)`; the pure part
is `core.agent_changes.plan_revert(change, current_digest)`.

`capture_before_write` is for an agent that announces a write before making it (Claude
Code's `PreToolUse` hook): it reads the file (`_read_capped`: the file-size limit, regular
files only, no link leading out of the project), records it as a `source` pre-image of the
newest checkpoint — absent = the agent creates the file — and notes the file. `deadline`
(`time.monotonic()`) is when the agent stops waiting: content read after it may already be
the new one, so it is not recorded (it would make the change invisible: content before ==
content now) and the file is only noted. A file noted before (changed earlier while this
checkpoint was the newest) keeps what it has.

`note_changed`, `record_pre_image` and `capture_before_write` take the **project root**, not
a checkpoint: they always apply to the project's newest checkpoint (the chain needs that). No public call
raises for an I/O problem (logged; `False` / `None` / an empty result); a wrong `origin` or
`kind` raises `ValueError`.

### Threading

Coroutines run on the `AsyncRuntime` loop (GUI callers: `run_async` + `Dispatcher`,
[threading](threading.md)). The model changes on one writer thread (`DaemonThreadPool(1)`,
FIFO: notes, records and checkpoints apply in the order they were asked) under a lock;
reading and hashing a listing's or a checkpoint's files run on 8 threads of the store's
own, other file work on the loop's default executor, git on the loop, local history on its
own threads. The caches of `blobs.py` belong to the loop thread. `note_changed` only queues. At exit call `wait_idle(timeout)`
(or `await flush()`) before the runtime stops, then `shutdown()`.

## Limits

| | |
|---|---|
| `agent_changes.keep_checkpoints` (setting, default `100`, 1…1000) | checkpoints kept per project; older ones are dropped after every new checkpoint (their files deleted; their local-history versions stay and age out by `history.*`). A turn takes two checkpoints and the pane's default list starts at the session's first prompt: once that one is pruned the list starts at the oldest prompt of the session still kept, and the changes of the pruned turns are gone from it (the records of a dropped checkpoint are not merged into its neighbour) — hence 100 (about 50 turns), not the 20 of the first version |
| `MAX_FILES` = 1000 | files one checkpoint tracks; more → `ChangeSet.truncated` |
| exclusion | outside the project, the project folder itself, `.untitled/local/`, any `.git` folder, `history.exclude` (local history's list and matcher, relative to the project) |
| capture | 200 files / 32 MiB per checkpoint, each ≤ `history.max_file_kb` |
| memory | 64 MiB of pre-images across projects (history off / skipped files), each ≤ `history.max_file_kb`; bytes no record uses are freed when a record is replaced or accepted, and when full the bytes of the oldest checkpoints (older than the one storing) make room — those pre-images then read as lost (`REASON_LOST`) |
| byte cache | 64 MiB of pre-images to show again (see [git processes](#git-processes)); separate from *memory*: nothing is lost when it is full |
| hashing | a current file over 256 MiB is not hashed: it counts as changed |

## For the UI

* **When to take a checkpoint**: before handing a prompt to the agent (`prompt`; await it,
  then send), on the user's command (`manual`), when the agent finished a turn (`turn_end`).
* **Feed it**: the project's file watcher → `note_changed(root, *paths)` for content
  changes, creations and deletions (the editor's ignore rules may filter first; build
  outputs that are not in `history.exclude` would otherwise fill the list) — or, where the
  tree is not watched, a scan for modified files ([below](#projects-without-file-events-the-scan)). The bridge's
  `openDiff` → `record_pre_image(root, path, old_bytes or None, "source")` *before* the
  change lands. Before a reload replaces a **clean** buffer →
  `record_pre_image(root, path, buffer_bytes, "buffer", as_of_ms=<its last load / save>)`.
* **Show**: `changes(cp)` on refresh (debounced); diff `pre_image_bytes(change)` against the
  disk (or `target_bytes` for a range); decode with the editor's text rules (the store keeps
  bytes). `history_enabled` False → say "local history is off: revert is limited";
  `not change.revertible` → show `change.pre_image.reason`.
* **Act**: revert = the call order above (`revert_plan` with the bytes about to be
  overwritten, then act on its action only); accept =
  `accept(cp, path, bytes_shown)` with the bytes the user saw (not re-read: a change that
  arrived meanwhile stays in the review).

Residual risks: changes the watcher misses are attributed to a later range (the
`disk` capture of the next checkpoint limits this to one range); git's `assume-unchanged` /
`skip-worktree` files look clean; a `history` pre-image may be older than the checkpoint's
content (branch switch, edit outside the editor) — it is labelled as such; a pre-image whose
history version was pruned (age / size limits of local history) cannot be restored any more
but is still compared by digest.

## The UI

A window subsystem (`ui/agent_changes/subsystem.py`, [extension points](extensions.md));
the store is one per application, `Application.agent_changes`, created on first use (a
checkpoint, a note, the pane listing) — startup and users who never use it pay nothing. At
exit `wait_idle` runs before the local history drains and the runtime stops, `shutdown`
after it. The pure part (hook decisions, accept maths, encodings, the pane model, page
messages) is `core/agent_review.py`.

### The hooks (`ui/agent_changes/hooks.py`)

Each is a few lines calling the store on the runtime; none blocks the GUI thread.
`agent_changes.enabled` false turns all of them off; `agent_changes.cli_hooks` false only
the Claude Code hooks (the last four rows).

| Hook | Wired at | Store call |
|---|---|---|
| prompt | `TerminalManager.before_prompt(terminal_id, root, text, proceed)`, called by `_type` — the lowest paste point, so a prompt sent at once and one typed later from the queue both pass — before any key (also the clear keys of `replace`) | `await new_checkpoint(root, label=<prompt head>, origin="prompt")`, then `proceed()` types the prompt (also after a failure or `GATE_TIMEOUT_S` = 20 s). While the gate is open the terminal counts as busy (`Terminal.gating`): a new prompt is queued |
| openDiff | `ClaudeBridgeService.open_diff_listeners(root, path, bytes, as_of_ms)`, from `DiffController.open`: the bytes of `new_file_path` read in the same executor job as the old text, before the diff tab is shown (Claude Code writes only after Accept) | `record_pre_image(root, path, bytes or None, "source", as_of_ms=<read time>)` — the store drops it when a change was already noted and the read is after the checkpoint |
| watcher | a listener on the project index's tree events (`ProjectIndex.listeners`: the one tree watch of the project, its ignore predicate = `exclude` + `.gitignore`), subscribed when a workspace is shown and when a checkpoint is taken; events of a burst are drained once per GUI turn | `note_changed(root, *paths)` when `should_note(enabled, connected, has_checkpoint)` — a Claude Code session of *this* project is connected (`bridge_of(root).connected`) and the project has a checkpoint (asked once per project after a restart); `tree_note_paths`: files only, ignored ones out, `Moved` = old + new path, `Rescan` only refreshes the pane |
| turn end | `TerminalManager.on_turn_end(listener)`: armed when the editor pressed Enter after its prompt (not with `claude.auto_submit` off), checked every 0.25 s with `services/terminal/prompt.TurnWatch` | `new_checkpoint(root, origin="turn_end")` — in a project without tree events after the scan below; for a terminal whose `claude` sends hook events: dropped after its `Stop`, else deferred `STOP_GRACE_S` (see below) |
| hook: prompt | `ClaudeBridgeService.on_hook(terminal_id, root, event, done)` for Claude Code's `UserPromptSubmit` HTTP hook ([claude-bridge.md](claude-bridge.md#claude-code-hooks)) — every prompt, also one typed straight into Claude Code | `new_checkpoint(root, label=prompt_label(prompt), origin="prompt")` (after the scan below in a project without tree events), then `done()` sends the hook's `200` — Claude Code waits for it (at most `PROMPT_ANSWER_CAP_S` = 8 s). Skipped (`done()` at once) when it is the editor's own prompt — see below |
| hook: stop | the same, Claude Code's `Stop` HTTP hook | `done()` at once, then as *turn end* |
| hook: pre-tool | the same, `PreToolUse` of the file-writing tools (`core.claude_hooks.WRITE_TOOLS`: `Edit`, `Write`, `MultiEdit`, `NotebookEdit`); the bridge has mapped the tool's file to an editor path inside the project (`tool_file`) | `capture_before_write(root, path, deadline=received + PRE_TOOL_ANSWER_CAP_S)`, then `done()` — Claude Code writes only after the answer (at most 3 s) |
| hook: post-tool | the same, `PostToolUse` (the tool succeeded) | `done()` at once, `note_changed(root, path)`, the pane refreshes (debounced) |

**Tool hooks are the exact source.** For a Claude Code with hooks, "the agent changed this
file" comes from the agent itself: every `Edit` / `Write` / `NotebookEdit` call — of the
main agent or of a subagent (`agent_id` in the payload), during a turn or after its `Stop`
(a background subagent) — names its file before and after the write. No git state, ignore
rule, file event or scan is involved, so a file `.gitignore` hides (the agent's own plans
and notes) is listed like any other, in a WSL project at once, and with its real content
before the write (no "old content unknown" for a file outside git). What the tools do not
cover — a shell command the agent runs (`sed -i`, a formatter, `git mv`), a Claude Code
without hook events — is still found by the watcher / the scan / `git status` below, with
their limits (ignored files left out; no attribution).

**Sessions** (`AgentHooks.session_of`). Every checkpoint the hooks take carries the
session tag of its terminal: `<terminal id>-<8 hex>`, made at the terminal's first
checkpoint and dropped when its target leaves the registry (the `claude` process ended or
the terminal closed) — so one tag per `claude` process; the gate, the prompt hook, `Stop`
and the heuristic turn end all pass it. It is deliberately **not** Claude Code's own
`session_id`, which `/clear` and `/resume` replace: the review is about the files, and a
tag changing mid-work would drop the earlier changes from the default list. The tag is not
persisted outside the checkpoints: after a restart of the editor the next prompt starts a
new session (the old list stays reachable in the chooser).

**The turn end is a heuristic**: over when Claude Code printed something since the submit,
at least `MIN_TURN_S` (2 s) passed and the idle heuristic (`IdleTracker.state`: quiet
output, no "working" line, an empty input box — or the user's next draft) says it is at its
prompt; a permission dialog keeps it running. A long silent pause inside a turn can end it
early (one extra checkpoint: the later changes go to the next range). `turn_pending(root)`
(a prompt of the editor waits, is being typed or its turn has not ended) is what the revert
warning uses.

**The hooks replace the guesses, without duplicates.** A prompt the editor sends passes the
gate (a `prompt` checkpoint) and is then submitted, so Claude Code fires `UserPromptSubmit`
for it too. The gate leaves a **mark** per prompt (`AgentHooks._gates`: per terminal a deque
of at most `GATE_MARKS_MAX` = 8 marks, each `(prompt_key(text), clock)`); a prompt hook of
that terminal consumes the mark whose key equals `prompt_key(event.prompt)` and takes no
checkpoint. Marks older than `GATE_MATCH_S` (300 s — the scale of
`terminal.claude.queue_timeout_s`; text matching makes a generous window safe) are dropped.
`prompt_key` (`core/agent_review.py`): control characters dropped (the paste drops them),
every whitespace run — CR LF / LF, tabs, indentation, trailing newlines — one space,
stripped. Anything else does not match (e.g. Claude Code reporting a `[Pasted text …]`
placeholder): **no match → a checkpoint**, because a doubled checkpoint is harmless and a
lost one is not. So an editor prompt or slash command that never fires the hook leaves a
mark that matches nothing; a prompt queued long is still matched; two editor prompts in one
turn are both matched.

**Turn ends.** The first hook event of a terminal marks it (`AgentHooks._hooked`); from
then on its `Stop` is the turn end. A prompt hook opens its turn (`_turn_open`), `Stop`
closes it. The `TurnWatch` heuristic (which once ended a turn 4 s after the prompt while
Claude Code was still working) for such a terminal: **dropped** when the turn is closed
(Stop came first — the same turn); otherwise **deferred** `STOP_GRACE_S` (10 s, a
dispatcher timer): a `Stop` or a prompt hook meanwhile cancels it (Stop makes the
`turn_end`; a new prompt's checkpoint closes the range), else it makes the `turn_end` and
closes the turn — the fallback for a turn ended by Esc, after which `Stop` may not fire
(unverified). One `turn_end` per turn in either order; a deferred end that fired in a long
silent pause is followed by the real `Stop`'s (as before the hooks). Without hook events (an
older Claude Code, an untrusted folder, a profile's own `--settings`, `cli_hooks` off)
nothing changes: the heuristic counts at once.

**Forgetting.** A terminal's marks, hook state and deferred end are dropped when its target
leaves the registry (`TerminalManager.targets.on_change`: the process ended or the terminal
closed — also one that never connected), when *its* Claude Code session disconnects
(`client_listeners`: the terminals served by a connected client before and not now; another
terminal connecting changes nothing), when `agent_changes.cli_hooks` is turned off (the
heuristic works at once again; running `claude`s still call, their events are answered and
ignored) and when the review is turned off. `Stop` with `stop_hook_active` (another Stop
hook made Claude Code continue) adds a second `turn_end` — harmless (an empty range).

### Projects without file events (the scan)

Besides openDiff and Claude Code's tool hooks (which cover its file tools only), the
watcher row above is the only source of "this file changed". A
project whose tree watch is not native — `core.watch` backend `"none"`: a WSL folder
(`\\wsl.localhost\…`), another network share, `files.watch.force_polling`, a native watch that
could not be created; `ProjectIndex.tree_watched` False once `watch_started` — gets no event
at all. For those the review **scans**: the files whose modification time is after the
newest checkpoint are noted exactly like watcher events. A watched project never scans.

* **When** (`AgentHooks.unwatched_scan`; `core.agent_scan.needs_scan`): before the
  turn-end checkpoint and before the checkpoint of Claude Code's prompt hook
  (`work.checkpoint_after_scan`), and when the pane lists the changes (`refresh_now`:
  `work.scan_and_note` before `list_rows`, only while the pane is shown, like every
  refresh). No timer. Not before the editor's prompt gate or a manual checkpoint (the gate
  must stay fast).
* **Scan + checkpoint are one unit** (`checkpoint_after_scan` → `new_checkpoint(...,
  before=scan)`): the scan and its `note_changed` run inside the project's checkpoint
  order, so the turn's boundary is fixed when `Stop` arrives, not when the scan ends. A
  prompt sent right after `Stop` (typed while the agent worked: Claude Code submits it
  milliseconds later) waits for the scan and the turn end — prompt 1 → turn end 1 →
  prompt 2, the scan's files in turn 1, turn 2 starting from the state the turn end
  captured. (Before 0.9.0 the turn end was skipped when another checkpoint came during its
  scan, and a prompt hook's checkpoint when the turn end came during the prompt's scan:
  two turns merged into one.) The scan is awaited at most `work.SCAN_CAP_S` (20 s); a
  scan that fails or is cut still gives the checkpoint, with the outcome incomplete. **The
  cost**: the next checkpoint waits for the scan — typically a second or two on WSL (the
  `find` through `wsl.exe`), at most the cap plus the checkpoint itself; the checkpoints
  themselves usually cost more (`test_e2e_wsl.py::test_wsl_prompt_sent_right_after_stop`
  on a busy machine: `find` 0.7–1.1 s, each checkpoint with the git facts of four
  repositories 3–6 s: the prompt's checkpoint was ready 7–8 s after it was asked for —
  as when the two scans overlapped). Claude Code's prompt hook is answered after
  `PROMPT_ANSWER_CAP_S` (8 s) at the latest; the prompt's checkpoint is then still taken,
  in its place, but late — what the agent writes before it is published lands in the range
  before it (see "Known limits"). A **prompt that follows a checkpoint still being taken**
  (`AgentChanges.checkpoint_pending` when it is asked for — the turn end above) does not
  scan: that checkpoint is published right before it, its own scan would only cover the
  moment between them and the answer Claude Code waits for would wait for a second scan.
  So the prompt waits for: the rest of the turn end's scan + the turn-end checkpoint + its
  own checkpoint.
* **Which checkpoint**: the notes go to the checkpoint the scan was *for* — the newest when
  it began (`note_changed(..., checkpoint_id=…)`; pruned meanwhile: the newest). Before a
  checkpoint that is the newest until the new one; for the pane's scan a checkpoint can be
  taken meanwhile, and a file the agent changed after it is found by the next scan, since
  that one. The watcher keeps noting against the newest.
* **One scan per project at a time** (`scan.ScanGate`): a request while one runs waits for
  it — the same start time gets its result, another one runs after it. Every scan is
  bounded, so a waiter is too. The walk and the ignore filter run on the scans' own daemon
  threads (`scan.pool()`, 4), awaited at most their budget + 10 s; a share that hangs inside
  one call keeps that thread, and the project starts no second one until it ends (the scan
  answers "incomplete" meanwhile) — the loop's default executor and the exit are never held.
* **The same rule as the watcher**: only while `should_note` holds — the review on, a
  Claude Code session of *this* project connected; the checkpoint is the scan's own start
  (the newest; none = no scan). Results go through the index's ignore rule
  (`idx.is_ignored(path, False)`, the rule of its tree watch: `exclude` + `.gitignore`) and
  `note_changed` (`tracked_rel`: `.git`, `.untitled/local`, `history.exclude`); at most
  `max_files` paths. A file noted again (a scan finds it every time) writes nothing.
* **How** (`services/agent_changes/scan.py`, `modified_since`): a WSL project runs `find`
  inside the distribution — `wsl_command` (the git runner's wrapper: `cd`, own session,
  killed with `wsl.exe`) with the constant script `core.agent_scan.FIND_SCRIPT` (`date
  +%s%N`, then `exec find "$@"`): the project's path travels only as the `cd` argument,
  names never pass a shell. `find . -xdev -ignore_readdir_race ( -name .git -o … -o -path
  */.untitled/local ) -prune -o -type f -mmin -N -printf '%T@\t%p\0'` — `-xdev`: a mount
  point inside the project (`/mnt/c`, `/proc`) is not walked; pruned: the built-in names, `.untitled/local` and
  the bare names of the project's `exclude` and `history.exclude` (`node_modules`,
  `.venv/` …, `prune_names`); `-mmin` (the checkpoint's age + 5 min, in the distribution's
  own clock) is only a pre-filter. Capped: 15 s, 8 MiB of output, 50 000 records. When
  `wsl.exe` or `find` cannot be used (no WSL, a `find` without `-printf`, an exit code
  other than 0, or 1 unless the clock line came and stderr holds only "Permission denied" /
  "No such file or directory" lines — files the agent removed while find ran), or the project is no WSL path: a walk
  (`os.scandir` on a worker thread, links not followed, the same pruning plus every folder
  the index ignores), at most 100 000 entries and 5 s. Names a Windows path cannot hold
  (`\ : * ? " < > |`, control characters) or that are no UTF-8 are skipped (logged); text
  before the clock line or a record (a `wsl.exe` warning) is dropped without losing either.
* **The clock** (`core.agent_scan.threshold_ns`): checkpoint times are the editor's clock,
  file times the file system's (the WSL VM's clock can drift from Windows'). For WSL the
  scan's first line is the distribution's clock; the offset = that clock − the editor's
  clock **when the line arrived** — any delay makes the offset smaller and the threshold
  earlier: more files, never fewer. A file counts when its mtime > checkpoint + offset −
  50 ms (`SLACK_MS`: Linux stamps files with the coarse timer tick, a write right after the
  checkpoint can carry a time a few ms before it). A clock that is not measured — a
  network share, a mapped network drive (`classify_path` "remote"), WSL when `find` could
  not run or printed no clock — gets offset 0 and 2 s slack (`UNMEASURED_SLACK_MS`); a local
  disk (`force_polling`, a failed watch): offset 0, 50 ms. So a file changed more than the slack before the checkpoint is not reported; one
  changed just before it can be (then its pre-image usually resolves to the same content —
  e.g. a `save` version — and it is not listed). A clock correction of the VM between the
  change and the scan can still hide a change (rare). A file moved or copied with its old
  modification time kept (`mv`, `cp -p`, unpacking an archive) is not found, nor is a
  deletion.
* **Incomplete**: a bound hit (time, output, records, entries, `max_files`) or a failure
  gives `complete` False: the checkpoint id goes to `AgentHooks.scan_cut` (in memory; a
  later complete scan of the same checkpoint removes it) and the pane says the list may be
  incomplete (`agent_review.SCAN_INCOMPLETE`) for every range that includes it
  (`scan_incomplete`). What was found is noted anyway.

What such a project then shows: a file in a repository (the project's or one nested in it,
[above](#what-a-new-checkpoint-records)) gets its git pre-image like anywhere else. Without
git facts for it a noted file's pre-image is the newest `save` /
`agent` local-history version before the checkpoint, else `unknown` (listed while it
exists, no left side in the diff, no revert, accept works; a deleted file with an unknown
pre-image is not listed). The turn-end checkpoint captures every noted file as `disk`, so a
file changed again in a later turn has an exact pre-image.

### The diff source (`ui/diffview/agent.py`, kind `agent`)

`AgentDiff(store, change, checkpoint)`: left = `pre_image_bytes(change)`, right = the open
tab's text (`buffer_provider` → `(text, TextFormat)`, synced on the GUI thread) else the
disk; both decoded with one format (`agent_review.text_format`: the tab's, else detected from
the bytes like the editor opens files; `decode` = `history_ui.decode_version`). Each load
lists the file's change again with the bytes shown as `current` (`changes(cp, current=…,
paths=[file])`: this file only, never the whole project), so `current_digest` is what the diff shows. **A missing left side** —
`agent_review.before_missing(change, before)`: the pre-image is unknown, or its bytes cannot
be read now (pruned history, memory lost at a restart, a snapshot id that never resolves,
e.g. the `_noproject:…` ids of 0.8.0 checkpoints, a git object that is gone) — gives **no
rows** (`Loaded.file["unavailable"]`: `controller.build` makes an empty document, `diff.js`
shows the text instead of "No changes"), no caps and the reason in the detail line: never
the whole file as added. The pane's rows use the same function (`work.list_rows`, the first
`COUNT_FILES` rows): no counts, no revert, the reason as the row's state. Title `DIFF: name
(agent 14:02)`.

Row operations (`core.diffview.ROW_OPS`, `sources.CAP_NAMES`, page buttons in `diff.js`):
**`keep`** (*Accept hunk / lines*) — baseline = `accepted_baseline(old, new, doc, rows)` =
the current text with every *other* change row reverted (`None` when every row of a deleted
file is accepted) → `accept(cp, path, encode(baseline), encoding_info=…)`,
`BufferEdit(text=None)` (state only). **`undo`** (*Revert hunk / lines*) — read the bytes
about to be replaced, `revert_plan` must say `write` (`delete` → "revert the whole file";
`stale_risk` → `confirm()` asks on the GUI, then plan again), `plan.data` decoded must equal
the diff's left side, then `restore_rows` and, like *Revert File*, by where the file is:
**open in a tab** (`buffer_text`, synced on the GUI thread right before the operation) →
`BufferEdit(path, text, base=current)`: one undo step in the tab, not saved; **not open** →
`_write_reverted`: the text encoded with the diff's format (refused when the bytes do not
round-trip: `NOT_EXACT_REVERT`), the file must still hold the planned bytes, the replaced
bytes go to the local history (`work.keep_backup`; no copy → `confirm()` asks once), an
atomic write, `BufferEdit(text=None)` — the host opens nothing. Before 2026-12-07 a file
that was not open was opened in the background and changed in that tab, unsaved: Marcin's
revert of a hunk "did nothing to the file" (the disk, Claude Code, git and the list all
kept the agent's text). Each revert is logged (`agent changes: N lines of … reverted on
disk / in its open tab`), a failed row operation of any diff tab too (`diff tab …: undo of
N rows failed: …`, `ui/diffview/controller.py`). The ids are not
`accept` / `revert` so no `ReviewController` extra op can shadow them.

### The pane (`ui/agent_changes/pane.py`, `review.py`, `work.py`)

A web page (`data/webview/diff/agent_changes.html` / `.js` / `.css`, reusing `diff.css` and
the Edit Preview pane's `edit_preview.css`) in an `AgentChangesPane`. `AgentReview` keeps an
`agent_review.PaneModel` (checkpoints, chosen checkpoint, rows, notes, failures, busy) and
sends `model.wire()`; page messages are validated by `parse_command` (paths must be listed
rows, actions from `ACTIONS`). A `select` message is answered with the state: *Accept
file* / *Revert file* are enabled by the selected row (`enabled_actions`); the page keeps
its table while the rows are the same, so the two clicks of a double click hit one row.
Refresh: debounced (0.4 s), on the runtime: `work.list_changes` gives the rows at once
(`checkpoints`, `changes`; no file content is read), flagged `FileRow.pending`; then
`work.count_changes` counts the first 200 files (≤ 2 MiB), 8 at a time, after
`store.prefetch` of chunks of 50, and hands the results to the GUI in batches (every 0.3 s,
`AgentReview._counted` → `PaneModel.update_rows`: order, selection and failures do not
move; the page updates the cells in place). A pending row offers no *Revert file*, and
*Revert all* waits until no row is pending (`before_missing` is not known yet; `revert_plan`
guards a revert anyway). `work.list_rows` is the same with every row counted (tests, e2e).
**One job at a time** (`ui/agent_changes/flight.py`, `SingleFlight`): the listing, the turn
counter and the by-risk triage each run once; a request for the same question (project,
checkpoint choice, turn) while it runs makes it run once more after it, a finished listing
is shown when it answers what is asked now; another question cancels the running job (its
coroutine is cancelled) and starts at once. The scan outcome (`hooks.scanned`) is posted as
soon as the scan ends, whatever happens to the listing. **Count cache**
(`work.CountCache`, bounded LRU, shared by the listing and `turn_stats`): counts by
(pre-image digest, current / target digest, fallback encoding); a change with a missing or
`UNHASHED` digest is not cached. A pending row of an unchanged file keeps the numbers of
the list on screen. Nothing while no place of the list is on screen (it refreshes when one is shown). A new
checkpoint, a turn end and every `PostToolUse` ask for a refresh, so the list follows the
agent without *Refresh*. It follows the user too: a saved tab whose file is listed
(`AgentReview.file_saved`, the bus's `BufferSaved` — a revert made in a tab reaches the disk
with no other signal in a project without file events or while no Claude Code is
connected), and a hunk / lines operation of an agent diff tab (`AgentDiff.on_changed`,
without the delay: a *Revert file* right after it must not be planned with the old list).

**Two places, one model.** A window has two `AgentChangesPane`s (`AgentReview.views()`),
each with a page of its own (built the first time its place is shown) fed the same state:

- **the tab of a Claude Code terminal** (`AgentReview.embed(terminals)`, called one
  dispatcher turn after the subsystems installed): a `TabView` of the Terminal pane
  ([terminal.md](terminal.md#the-manager-uiterminalmanagerpy)), key
  `agent_review.TAB_VIEW`, for terminals with `is_claude` — *Console* | *Agent changes* at
  the bottom of the pane. This is where the list is used; it came from Marcin's click test
  (2026-12-07): a pane of its own next to the terminal made every pane small.
- **the AUI pane** `PaneSpec("agent_changes", "Agent changes", "bottom", (700, 260),
  visible=False)`: the fallback for a project without a Claude Code terminal (manual
  checkpoints). While the list's tab is on screen (`label_shown()`) the pane is hidden
  again (`_retire_pane`, posted from `pane_shown`): a saved layout or a pane opened before
  Claude Code was started must not leave a second, smaller copy next to the terminal.

`agent.show_changes` (`AgentReview.toggle`) picks the place: the project's Claude Code
terminal (`claude_terminal()`: the current tab when it is one, else the newest running,
else the newest) → `reveal` + `show_tab_view(…, TAB_VIEW)`, back to the console when the
list has the focus; none → the AUI pane as before. `is_shown()`, the context key
`agent_changes_pane` and `change_for` look at both places. With several Claude Code
terminals in a project each tab shows the same project list (the store is per project; a
list per terminal would start from the terminal's session tag — not done).

**The tab's label and the dot** (pure: `agent_review.tab_title`, `console_marked`): the
label carries the number of listed rows (`push()` asks the manager to re-read titles when
it changes). The label is on screen whenever the Terminal pane shows a Claude Code terminal
(`label_shown()`), so refreshes also run while the console is looked at; such a listing
leaves out the scan of a project without file events (`_unscanned`: the hooks' own scans at
a turn's end and the tool hooks keep the notes current) and the list is listed again, with
the scan, when it is shown. The dot
on *Console*: `AgentHooks.on_attention(terminal_id, why)` — `"done"` on `Stop` and on a
heuristic turn end that counts, `"waiting"` when a file tool's `PreToolUse` was answered and
no `PostToolUse` came within `TOOL_WAIT_S` (2.5 s: Claude Code asks for permission after
`PreToolUse`; a denied or failed tool leaves the dot until the next event), `""` on a
prompt, a tool event or the editor's own prompt. `AgentReview.attention` keeps the mark
only while that terminal's tab shows the list; going back to the console (`TabView.left`)
drops it.

**The default start** (`agent_review.default_checkpoint`; `work.list_rows` uses the same):
the **first prompt of the newest agent session** — the oldest `prompt` checkpoint carrying
the session tag of the newest one — so the list is cumulative for one conversation. It was
"the newest `prompt` / `manual` checkpoint" before, which is wrong by design: Claude Code
fires `UserPromptSubmit` for prompts nobody typed (a background subagent handing back, a
finished background task — no payload field tells them apart) and for prompts that change
nothing, and each emptied the list (the failure of 2026-12-07: the hand-back's checkpoint
came one minute after the edit). Rules: a `manual` checkpoint newer than every prompt is
the start; one taken inside the newest session replaces that session's first prompt; one
older than the session does not count; a prompt without a tag (an older build's) is its
own start; only `turn_end` checkpoints → the newest. The cost is deliberate: the list may
hold files of earlier turns the user has seen — accept takes them off — but never loses a
turn's changes (**more shown, never less**).

**The chooser** (`agent_review.chooser`): `prompt` and `manual` checkpoints only — a
`turn_end` checkpoint stays in the store (the chain, the captures and the scan need it)
but "since the end of a turn" holds nothing the agent did, and half the entries being empty
by nature read as "the feature shows nothing". One is offered only when nothing else
exists or it is the chosen one. The turns, which use those end checkpoints as the end of a
range, are a second group of the same box (below, "Review per turn"). The default start's entry is marked (`SESSION_START`) when
it is not simply the newest prompt; labels of injected prompts come from
`INJECTED_PROMPTS` (`prompt_label`). Picking an entry clears the rows and shows
"Loading…" until its listing arrived (the previous checkpoint's rows were shown until then).

**Review per turn** (`core/agent_turns.py`, pure). The chooser above hides the `turn_end`
checkpoints on purpose — the list *since* one holds only what happened after the agent
stopped. They are not lost: a turn is the pair *prompt checkpoint → turn-end checkpoint of
the same session*, and the store already lists any range (`changes(start, until=end)`; an
accept or revert is refused there, `REASON_RANGE`). Whether the pair is reliable is the
question `pair_turns` answers; the rule (newest first, over `AgentChanges.checkpoints`):

* a checkpoint carries `session` (`<terminal id>-<8 hex>`, one per `claude` process). Pairing
  is **per session**: a `prompt` opens a turn, the **last** `turn_end` of that session before
  its next prompt ends it. *Last*, not first: a heuristic end of a turn that paused is
  followed by the real `Stop` (see "Turn ends"), and what the agent did between them is the
  turn's;
* **no end** before the session's next prompt (an interrupted turn whose `Stop` never came,
  two prompts in a row) → **no turn**: where it stopped is unknown, and a range up to the
  next prompt would hold the user's own edits. The newest prompt with no end yet is a turn
  that is still running → none either (a turn exists only once it ended);
* a **late end does not stretch a turn over the user's edits**: once a `manual` checkpoint
  (or another session's prompt) was taken after a turn's end, a later `turn_end` of that
  session is not taken as its end (a manual checkpoint *before* the first end is spanned);
* a `turn_end` with **no prompt** before it (pruned, or an older build) is skipped;
* `manual` checkpoints and any checkpoint **without a session** (an older build's) neither
  start nor end a turn; a manual one inside a turn does not matter — the range spans it;
* two terminals of one project working at once: the turn is `shared` when another session's
  **interval** — its prompt up to its end, or up to its next prompt, or to now while it
  still runs — overlaps the turn's span (not only when one of its checkpoints lies inside).
  git, the watcher and the scan cannot tell whose edits are whose, so the range may hold the
  other agent's changes; the chooser entry says so. Tool-hook notes would allow telling them
  apart; not used yet;
* checkpoints of the same millisecond order as prompt, manual, turn end (`_TIE`), never by
  the random part of their ids. (The store's chain is ordered by id, so such a pair would
  list an empty range there; a turn takes at least two seconds, so it does not happen.)

What a turn leaves out (known limits): writes after `Stop` by background subagents land in
the range after the turn's end (they are in "since", not in the turn); a deleted folder
whose files got no events is found by the next capture, i.e. by the next turn; the end is
the *last* `turn_end` seen before the next prompt, so an end that never came cuts a turn
short rather than extending it.

The pane (`PaneModel`): `turns` (`pair_turns`, set with the checkpoints), `selected_turn`
(`"last"` — follows the newest complete turn — or a start id; None = "since", which a
checkpoint choice sets), `turn` / `until` / `checkpoint` (a turn's start). The chooser
values are `turn:last` and `turn:<start id>` (`at.LAST` / `at.PREFIX`) next to the plain
checkpoint ids, so `parse_command` and the page protocol did not change; the wire state
gained `turns`, `choice` (the select's value), `counter` (`{text, warning}`). A turn
that disappears (pruned) falls back to the default list. `work.list_rows(…, turn=…)` lists
`changes(start, until=end)`; counts of a range are taken against the end's bytes
(`work.end_bytes`: `target_bytes`, else the disk). **A turn is read-only everywhere**:
`PaneModel.enabled_actions` turns Accept / Revert off, `AgentReview.accept` / `revert` /
`revert_file` refuse with a message (`refuse_turn`: the palette commands, the menu and the
tour go through them), and `AgentDiff(…, until=end)` is a separate path (`_range_texts`):
no buffer, no "now", no `live`, caps `keep` / `undo` off, `apply_rows` raises. An accept
would move the baseline *at the turn's start*, a revert would write the start's content
over everything that came after the turn — the wrong side.

**Two lines of defence against a wrong-side write.** The UI: `change_for()` returns None
for an active diff tab whose `(checkpoint, until)` differs from the range the list shows
(`tab_mismatch` — a turn's tab left open after the chooser went back to "since", a tab of
checkpoint A while the list shows B), and `agent.accept_file` / `revert_file` /
`accept_all` / `revert_all` / `accept_hunk` / `revert_hunk` are disabled (greyed out) while
the list shows a turn or the tab is a turn's. Below the UI: every `Change` listed with
`until` has `ranged=True` (also when `target` is None, the range ending at the disk);
`plan_revert` answers `REASON_RANGE` for it and `work.accept_files` refuses it.

**The counter.** `work.turn_stats` lists the turn and counts +/- lines of its first
`COUNT_FILES` files (≤ 2 MiB each) on the runtime — the GUI thread only compares the result
(`AgentReview.count_turn`: one job at a time, single-flight like the listing; a turn
already counted — same start and end — is not counted again; accept, revert and *Refresh*
forget the numbers). Lines = removed + added; `TurnStats.uncounted` files make it "at
least". It runs after a listing and when a checkpoint is taken (so the status bar hint also
comes while the list is hidden, as long as a limit is on). Settings `review.turn_warn_lines`
(1000) and `review.turn_warn_files` (20), `0` = off (`parse_limit`: not a number, negative,
infinite or NaN → off, above 10^9 → 10^9; the settings check flags such values), read on every push: over a limit
(`over_limits`: strictly more) → a line in the pane's notes, and — for the *last* turn only,
once per turn — a status bar hint. Wording is neutral ("the task was probably too big for
one review"); nothing is blocked.

**Logging** (INFO, logger names under `untitled3000`, every line starts `agent changes:`;
enough to reconstruct a report from `untitled3000.log` alone): each hook event and gate
(`ui.agent_changes.hooks`: prompt hook / the editor's own prompt / Stop with the number of
background tasks / a tool about to write and having written a file, with the subagent id /
heuristic turn ends), each checkpoint (`services.agent_changes.service`: id, origin,
session, files captured, repositories with git facts and how many incomplete, seconds),
each batch of noted files (count, checkpoint, the first 8 paths; separately the ones `git
status` named), each scan (`ui.agent_changes.work`: method, files, complete or why not,
seconds), each listing of the store (since which checkpoint, how many of the tracked files
differ) and of the pane (`ui.agent_changes.review`: rows, start, chosen or default).

Whole files (`work.py`): **accept** reads the file and accepts it only when its digest is the
listed `current_digest`. **Revert** = `plan_reverts` (an open tab's text encoded with its
format, else the file, then `revert_plan`; a tab with unsaved edits does not hold what the
change was listed with, so `_plan_for_tab` lists the file again with the tab's text as its
content — `changes(checkpoint, current=…)`, as the diff tab does — and plans that change;
no change left = `TAB_AT_CHECKPOINT`, which the GUI answers by saving the tab through
`frame.save_view`: the write is async, its end is `BufferSaved`, which lists again), then on the
GUI: `stale_risk` files asked once
and planned again, `delete` files asked once, `none` → the reason in the pane (and in the
status bar when that file is all there was: `revert_status`); `write` into
an open tab = `replace_all_text` after checking the tab still has the planned text; other
files = `apply_on_disk` (the file must still be the planned bytes; the replaced bytes go to
the local history as `revert`; write atomically / delete to the recycle bin where there is
one). A revert into a tab is remembered (`AgentReview._in_tab`: path_key -> the text the
tab got); at each `push` a listed row is `in_tab` while that tab is open, dirty and still has
exactly that text (the page row then says `IN_TAB` and has a Save button posting
`{type: "save", path}`); `tabs_changed` (dirty / closed / active-tab events) re-pushes. Typing
fires none of those events, so the page may still show the Save button of a tab typed in since:
`save_reverted` checks the tab's text again and runs the revert (which saves the tab) only when
it is still the reverted text; otherwise it says so and pushes the row as it is now.
A revert while `claude_working` (connected and `turn_pending`) asks first.

Commands (`commands.py`): `review.show_last_turn` (the list on the last complete turn), `agent.new_checkpoint`, `agent.show_changes`, `agent.open_diff`,
`agent.accept_file`, `agent.revert_file`, `agent.accept_all`, `agent.revert_all`,
`agent.accept_hunk`, `agent.revert_hunk` (no default keys). Context keys:
`agent_changes_pane`, `agent_diff`, `agent_has_changes`. Menus: Claude → *Agent Changes*,
*New Checkpoint*; View → *Agent Changes*.

Rules of the UI:

* **Hooks follow the setting**: with `agent_changes.enabled` false none is attached (no
  gate, no turn watch, no openDiff read, no index listener); they attach / detach on a
  setting change. Each gate has a one-shot token (`Terminal.gate_id`): a late `proceed` of
  an older gate does nothing; input typed into Claude Code while the gate was open stops
  the prompt (`failed` event) unless `if_input` is `append`. The watcher drops events at
  once while Claude Code of the project is not connected; bursts over 500 events are
  filtered on the runtime. It subscribes when the index is created
  (`Application.index_listeners`) and when a client connects (`client_listeners`).
* **No write without a copy**: `work.apply_on_disk` awaits `keep_backup` (a `revert`
  version, or the newest version already holds the bytes) before writing / deleting;
  without one (history off, too big, failure) or without a recycle bin for a delete it
  returns `NO_BACKUP`, and the pane asks once per batch before `without_backup=True`.
  Each file of a batch is guarded on its own (`apply_all`); any error clears `busy`.
* **Accept with a dirty tab**: *Accept file* takes the disk's bytes (checked against the
  listed digest); per-hunk accept is refused while the tab's text differs from the disk
  (`DIRTY_TAB`) and when the bytes do not decode / encode back exactly (`NOT_EXACT`).
  Accept stores into the checkpoint the changes were listed against (`accept_target`).
* **Revert into an open tab** keeps the tab's line endings (`text_for_buffer`); an agent's
  LF ↔ CRLF conversion is undone exactly only by reverting the closed file. Read-only tabs
  are refused with a reason. A tab with unsaved edits is reverted from what it shows (one
  undo step: the unsaved text is not lost); a **saved** tab whose text is not what was
  listed means the file changed meanwhile (`REASON_STALE`: refresh). Every revert from
  the list is logged (`agent changes: revert: …`, with the reasons of the files left).

Known limits (not done yet): the default list is per session, not per turn, and holds the
user's own edits made between turns when only the watcher / scan / `git status` saw them
(no attribution there; tool-hook files are the agent's by construction, but the list does
not mark which is which — a turn leaves the user's edits out by its range); every checkpoint captures the files of the previous one, so a
long session's captures grow with the files touched; `Stop` fires while background
subagents still run (their writes are noted against the `turn_end` checkpoint — listed,
since the default start is older); a tool hook whose answer was not held long enough
(`PRE_TOOL_ANSWER_CAP_S`) leaves the file noted without its content before (`PostToolUse`'s
`tool_response.originalFile` could fill that gap — text, not bytes; not used); the `buffer` pre-image before a reload replaces a clean buffer
(see "Feed it" above); a range between two checkpoints in the pane other than a turn; a deleted folder whose files get no per-file events is caught
only by the next checkpoint's capture; openDiff's pre-image can race a late watcher note
(the store then keeps whichever its rules allow, more shown, never less); the prompt
event `sent` of a queued prompt is emitted when typing starts, before the gate's
checkpoint is stored; a prompt whose checkpoint is not published within
`PROMPT_ANSWER_CAP_S` (8 s: a slow `git status`, a slow scan of the turn end before it in a
project without file events) is answered without it — the checkpoint is still taken, in
order, but the agent may already write: those first writes belong to the range before it
(the previous turn, or between the turns) and the prompt's capture may hold their new
content.

Tests: `tests/core/test_agent_turns.py` (pairing, the odd cases, the counter),
`tests/ui/test_agent_turns_model.py` (chooser, read-only, counter), `tests/services/agent_changes/test_turns.py`
(the real store: a turn's range, counts, the diff source, GUI scenarios in
`tests/ui/test_agent_scenarios_ui.py`, "review per turn"); `tests/ui/test_agent_hooks.py`, `test_agent_diff.py`, `test_agent_pane_model.py`
(no wx: fakes of the store, the terminal, the bridge, the index); the scan:
`tests/core/test_agent_scan.py`, `tests/services/agent_changes/test_unwatched_scan.py` (a
fake `wsl.exe` runner: no distribution needed); nested repositories:
`tests/services/agent_changes/test_nested_repos.py` (real temp repositories, a fake runner
for WSL).

**Scenarios in a real window** (`tests/ui/test_agent_scenarios_ui.py`, `gui`; helpers in
`tests/ui/agent_scenario.py`): what a user does, start to end. A project has a Claude Code
terminal on a fake PTY; `ClaudeSession` is its `claude` — it reads the `--settings`
document from the command line the editor started it with and the token from its
environment, posts the hooks over real HTTP (`UserPromptSubmit`, `PreToolUse` /
`PostToolUse` only for tools with a matcher, `Stop`), writes files between the tool hooks,
changes files without hooks (`bash`) and can open the IDE connection (`connect`). `Dom`
drives the pages of the running editor — the list's buttons, rows, chooser and keys, a diff
tab's hunk and selection buttons — with real clicks (an element must exist and be enabled)
and reads them back. Each scenario ends with the file on disk, the tab's text, the list and
the status bar: a turn's files and the tab's count, accept / revert of files that are open,
not open, unsaved, created, deleted, changed behind the list or changed again; hunk and
line operations; the *Console* dot; the *Since* chooser; the pane of its own after the
terminal is closed; shell changes in a git repository, a nested repository, a project
without file events, an ignored file, CRLF; a prompt sent from the editor and the "Claude
Code is still working" question. A new behaviour of the review gets a scenario here.

**End to end** (`tests/services/agent_changes/test_e2e_wsl.py`, marker `wsl_e2e`): the
services built as `ui/app.py` builds them (`LocalState`, `LocalHistory.from_settings`,
`AgentChanges.from_settings`, a real `GitRunner`), fresh objects between the steps (a
restart), the scan, `work.list_rows` / `plan_reverts` / `apply_all`, against a project
folder that is no repository holding four (`.gitignore`, `* text=auto`, `.pyc` piles, a
file dirty before the prompt) — two turns, byte-exact pre-images, revert of everything.
The **session scenarios** drive the real `AgentHooks` over that store (fakes only for the
terminal, the bridge and the index; the hook events are the ones the bridge delivers) and
assert what the pane lists by default: `session_scenario` — a planning turn, the edit, a
subagent's hand-back reported as a prompt, a prompt changing nothing (the 2026-12-07
failure: the list was empty after the hand-back); `tool_session_scenario` — the same with
tool hooks: files `.gitignore` hides, a file written twice, one changed by a shell command
(the scan), one written by a subagent after `Stop`, then a restart and a new session.
Opt-in on Windows: `U3K_TEST_WSL_DISTRO=Ubuntu-22.04 uv run pytest
tests/services/agent_changes/test_e2e_wsl.py` (the project is created under the
distribution's `/tmp/u3k-e2e-<random>` and removed afterwards; git inside the distribution,
Git for Windows over `\\wsl.localhost` with and without `autocrlf`, an untrusted folder).
Without the variable only the local control (the same shape on a temp folder, fed by
`note_changed`) runs.
