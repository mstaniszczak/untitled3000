# Git service

Everything git is the `git` CLI (no pygit2); the service is wx-free and asyncio, the UI
side is in `ui/git/` (see "UI side" below). Built for the gutter,
inline blame, file status, Changes pane, commit, branches and fetch/pull/push; designed so the
a fuller git client (history graph, per-line staging, "Show Git command", 3-way merge — maybe later,
on demand) can build on the same pieces.

## Layers

| Module | Role |
|---|---|
| `core/line_changes.py` | `line_changes(base, current)` for the gutter: added / modified / deleted regions in current-text lines (+ the base range, for "revert change") |
| `core/gitdiff.py` | parse `git diff` output (bytes, faithful) into `FileDiff` / `Hunk` / `DiffLine`; build patches for whole hunks or selected lines (staging, unstaging, discarding) |
| `core/conflicts.py` | find `<<<<<<<` / `\|\|\|\|\|\|\|` / `=======` / `>>>>>>>` blocks, resolve one (ours / theirs / both / base) |
| `services/git/commandlog.py` | `CommandLog` ring buffer of `CommandRecord`s + subscribers |
| `services/git/runner.py` | `GitRunner.run()`: the only place that starts git; env, timeouts, lock retry, progress parsing |
| `services/git/parsers.py` | pure parsers: `status --porcelain=v2 -z`, `for-each-ref`, `log -z`, `blame --porcelain`, `push --porcelain`, `remote -v` |
| `services/git/models.py` | result dataclasses (immutable, thread-safe) |
| `services/git/repo.py` | `discover()`, `GitRepo` (one worktree): the UI-facing async API |
| `services/git/config.py` | `GitSettings` / `settings_from(get)` for the `"git"` settings section |
| `core/wsl.py`, `services/wsl.py` | WSL transport: `wsl_command` (argv + `RUN_SCRIPT` wrapper), `host_path`; `WslPrograms` probe cache (see "WSL transport") |

`core/` modules know nothing about processes; `parsers.py` does no I/O — both are tested with
synthetic data, including cases a Windows filesystem cannot produce (newlines and tabs in
paths, non-UTF-8 names).

## Threading

- `GitRepo` methods are coroutines for the `AsyncRuntime` loop. The UI calls them with
  `run_async(runtime, dispatcher, repo.status(), on_done=…, on_error=…)`; cancelling the
  returned future kills the git process tree (job object on Windows).
- Writes of one `GitRepo` are serialised by an `asyncio.Lock` (two writes would fight over
  `index.lock`); reads run concurrently. Make one `GitRepo` per worktree and keep it.
- `CommandLog` subscribers and progress callbacks are called **on the loop thread** — wrap
  them with `dispatcher.post` / `post_latest`. `CommandLog.entries()` is a thread-safe
  snapshot.
- `merge_state()` reads files in `.git` via `asyncio.to_thread`.
- `line_changes`, `find_conflicts`, `parse_diff`, `build_patch` are pure and fast; the UI may
  call them on the GUI thread for one file (5k lines: ~4 ms) or in the executor.

## Runner

Every command: `git --no-pager -c core.quotepath=false -c color.ui=false
-c i18n.logOutputEncoding=UTF-8 <args>` (raw UTF-8 paths, no colours) with:

| Variable | Why |
|---|---|
| `GIT_TERMINAL_PROMPT=0` | a credential prompt fails instead of hanging (Git Credential Manager windows still work) |
| `GIT_OPTIONAL_LOCKS=0` (read-only commands) | `status` / `diff` never take `index.lock` while the user runs git in a terminal |
| `LC_ALL=C`, `LANGUAGE=C` | English messages we can match (`no such path`, `does not have any commits`) |
| `GIT_EDITOR=:` | git never waits for an editor (`pull` merges keep the default message) |
| `GIT_PAGER=cat`, `GIT_MERGE_AUTOEDIT=no` | belt and braces |
| removed: `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, … | inherited from a hook / terminal they would redirect git to another repository |

- The executable comes from `git.path` (empty = PATH, then the MinGit bundled with an
  installed Windows build: `core.bundled.program("git")` → `<tools>/git/cmd/git.exe`),
  resolved once; `GitNotFound` if absent. A configured `git.path` that does not exist is an
  error, never the bundled git. Repositories inside WSL keep using the distribution's git
  through `wsl.exe` (the bundle only matters for the Git-for-Windows fallback).
- Timeouts: `DEFAULT_TIMEOUT` 120 s for local commands; `NETWORK_TIMEOUT` 900 s for
  fetch / pull / push and commit (hooks, signing prompts). On timeout the tree is killed and
  `GitTimeout` (a `GitError`) is raised.
- Write commands failing with `Unable to create '….lock': File exists` (another git is
  running) are retried after 0.1 / 0.25 / 0.5 s.
- `progress=callback`: stderr is read incrementally, split on `\r` / `\n`, lines like
  `Receiving objects:  45% (450/1000)` become `Progress(phase, percent, current, total,
  remote, done, line)`; other lines are kept as the command's stderr (messages, errors).
- `max_output=n`: git is stopped once more than `n` bytes of stdout came; the first ones are
  returned with `GitOutput.cut` (a listing nobody can bound in advance).
- `runner.stream(args, cwd=…)`: an async generator of stdout chunks while git runs (one
  process, for `log` of a long history). Same argv, environment, WSL transport, untrusted-folder
  overrides and command-log entry as `run` (read-only, no retry); a non-zero exit at the end
  raises `GitError` (chunks already yielded stay valid); closing it (`contextlib.aclosing`) or
  cancelling the consumer kills git and its children (log state `cancelled`). No timeout: the
  consumer sets the pace. Built on `CliRunner.stream` (`services/cli.py`).
- Errors: `GitException` (base) → `GitError(argv, returncode, stdout_tail, stderr)` (+
  `.command` as typed by a user, `.summary` = first meaningful line without `fatal:`),
  `GitTimeout`, `GitNotFound`, `NotARepository`. Hook output (pre-commit, commit-msg) ends up
  in `str(error)`.

### Command log ("Show Git command")

`runner.log` is a `CommandLog(maxlen=git.command_log_size)`. Each command is published twice
with the same `id`: at start (`state="running"`) and at the end (`ok` / `failed` /
`cancelled` / `timeout`, `duration`, `returncode`, `stderr_tail`, `stdin_size`). `write`
tells read-only commands from changing ones. `record.command_line` is the command as a user
would type it (`git status --porcelain=v2 -z …`, POSIX quoting) — for "copy" / "run in
terminal". Subscribe with `runner.log.subscribe(fn) -> Disposable`. The forge service
(`gh` / `glab`, [forge](forge.md)) can log into the same `CommandLog`: its records carry
`display` (`("gh", "api", …)`), which `command_line` prefers; `record.tool` is `"git"`,
`"gh"` or `"glab"`.

`GitRepo.git(*args, write=…, input=…, progress=…)` runs anything else through the same path
(logged, serialised when writing) — later features (rebase, cherry-pick, stash, tags) start
there before they get typed wrappers.

### WSL transport (git inside the distribution)

A repository under `\\wsl.localhost\<distro>\…` (any spelling, see `core/paths.wsl_parts`)
is run by **the distribution's own git** when `git.wsl_mode` is `"inside"` (default).
Git for Windows over the 9P file share is ~10× slower (`git status` on a real project:
3.6–4.0 s vs 0.3–0.4 s) and refuses the repositories anyway ("dubious ownership", see
`git.trust_wsl_repositories`, which is now only the fallback path; `core/wsl.git_trust_env`
adds `safe.directory=<trusted folder>` and `<trusted folder>/*` — needs Git 2.46+ for the
`/*` form — for the trusted folder that contains the repository, nothing for an untrusted
one).

### Untrusted folders

`GitRunner(trust=…)` (the app passes `RepoHub.trusted_root`, backed by `app.trust`) gets
the trusted folder of a command's cwd, or None. For an untrusted cwd the runner lists the
repository's configuration first (`core/git_safety.LIST_ARGS`, itself run with the fixed
overrides; cached 2 s, commands started meanwhile share one listing, `forget_trust()`
clears it) and runs the command with
`core/git_safety`'s overrides — `GIT_CONFIG_COUNT` / `KEY_n` / `VALUE_n` entries (command
scope, inherited by git's own children and by the git of `gh` / `glab`; passed into WSL
too) plus a few flags (`--no-ext-diff --no-textconv`, `--ignore-submodules=dirty`,
`--upload-pack` / `--receive-pack`). The module docstring lists every key and what was
measured. `RepoHub._fetch_all` skips untrusted repositories; `RepoHub.trust_changed()`
clears the cached lists and refreshes. `ForgeCli.set_trust` gives gh / glab the same
environment. `run(own=True)` skips the check for a folder of the editor's own (the plugin
manager's plugins folder and the clones it makes there); `cwd=None` runs in the process's
current folder, so commands that need no repository should still pass a folder of their
own (see `PluginManager._git`).

**argv** (`core/wsl.wsl_command`, built by `GitRunner._run_once`):

```
wsl.exe -d <distro> --cd / --exec env -u GIT_DIR … [-u GIT_OPTIONAL_LOCKS] K=V … \
    sh -c RUN_SCRIPT u3k <linux_cwd> git --no-pager -c core.quotepath=false … <args>
```

- `--exec` (no shell) hands every argument over unchanged — verified with spaces, quotes,
  backslashes, Polish letters, empty strings, newlines, `:(literal)` pathspecs, `%PATH%`,
  `$HOME`. stdin / stdout are binary-exact (1 MB of all byte values, CRLF, NULs, `-z`).
- Windows environment variables do not cross into Linux (only `WSLENV` ones), so `env`
  carries ours: the same `GIT_TERMINAL_PROMPT=0`, `GIT_PAGER`, `GIT_EDITOR=:`,
  `GIT_MERGE_AUTOEDIT`, `GIT_OPTIONAL_LOCKS=0` (reads), `LANGUAGE=C` as on Windows, but
  `LC_ALL=C.UTF-8` (English messages, UTF-8 for hooks); the redirecting variables
  (`GIT_DIR` …) are unset. `GitRunner(wsl_env=…)` / `run(env=…)` add variables (tests:
  `GIT_CONFIG_GLOBAL=/dev/null`); the Windows-side `env=` is not passed.
- `RUN_SCRIPT` (POSIX sh, see its comment in `core/wsl.py`): `cd` itself (exit 128 if the
  directory is gone — `wsl.exe --cd <missing>` prints an error and exits **0** without running
  anything), then runs git under `setsid` (no controlling terminal) and forwards a hang-up
  as SIGTERM (then SIGKILL after 3 s) to git's process group.
- The `wsl.exe` process itself gets `WSL_UTF8=1` (its own messages in UTF-8) and no Windows
  cwd (`--cd /`).

**Why `setsid`.** A program started by `wsl.exe` has a controlling terminal (a pseudo
terminal of the WSL relay, even with `CREATE_NO_WINDOW` and piped stdio — measured): `ssh`
asking for a key passphrase or a new host key, `gpg`'s pinentry … would wait on `/dev/tty`
forever, unaffected by `GIT_TERMINAL_PROMPT=0`. In its own session they get "No such device
or address" and fail at once (test: a fake `GIT_SSH_COMMAND` reading `/dev/tty` fails in
~0.5 s). The catch: killing `wsl.exe` hangs that terminal up, which killed the old
foreground process but not a `setsid` one — so the wrapper stays in the terminal's session,
traps HUP and kills git's group (git removes its `index.lock` on SIGTERM).

**Cancellation / timeouts** work as on Windows: the runner kills `wsl.exe` (job object), the
wrapper gets SIGHUP and terminates git with its hooks / ssh / remote helpers (tests: a
`pre-commit` hook `sleep` is gone within a second of cancelling; `GitTimeout` likewise).
Lock retries and `--progress` parsing are unchanged (git's stderr arrives in real time).

**Path translation** — explicit, never guessed per output line:

| Direction | Rule |
|---|---|
| cwd | `\\wsl.localhost\<distro>\x\y` → `--cd`-like `cd /x/y` in the wrapper |
| arguments | every path argument in `repo.py` is repository-relative (`relpath`, `:(literal)` pathspecs, `blame -- rel`, `show rev:rel`, `apply -` via stdin) — the same on both sides; `/dev/null` (`diff --no-index`) exists on both |
| outputs | `GitOutput.wsl_distro` is set when git ran inside; `discover()` maps `rev-parse --show-toplevel --git-dir --git-common-dir` and `branches()` maps `%(worktreepath)` with `core/wsl.host_path` → `\\wsl.localhost\<distro>\…` (canonical). Status, diff, blame, log, ls-files paths are repository-relative: untouched |

`merge_state()` and `watch()` keep using the `.git` files through the share (Windows paths).
New code that passes an **absolute** path to git, or parses one from its output, must
translate it the same way.

**Mode / fallback.** `wsl_target(cwd)` decides per command: not a WSL path, or
`wsl_mode="windows"` → Git for Windows. Otherwise the distribution is probed once per run
(`services/wsl.WslPrograms.probe`: `wsl.exe -d X --cd / --exec env git --version`, cached,
concurrent callers share one probe, off the GUI thread — it boots a stopped distribution).
Probe failure (git not installed → exit 127, unknown distribution → `wsl.exe` exit
`0xFFFFFFFF` with its message, timeout 60 s) or a later `wsl.exe` service error / missing
`wsl.exe` → that distribution falls back to Git for Windows (with the `safe.directory`
trust), announced **once** per run through `GitRunner.on_notice` (the hub shows it like a
git error) and the log. The command that hit a service error is re-run with Git for Windows
(git never started). A fallback caused by a service error while a command ran (WSL did not
answer, e.g. after the computer slept) is tried again after `FALLBACK_RETRY_S` (60 s); a
failed probe or a missing `wsl.exe` keeps the fallback for the rest of the run. Changing
`git.wsl_mode` forgets probes and fallbacks.

Git for Windows on a WSL path always runs with `core.fileMode=false` (command scope,
`core/wsl.git_share_env`): the repository's own `core.fileMode=true` would list every
executable file as modified, because Windows does not see the executable bit over the share.

**Command log.** Records of commands run inside carry `wsl = (distro, linux_cwd)` and
`display = ("git", …args)`; `command_line` is `wsl.exe -d Ubuntu-22.04 --cd /home/me/p git
status --porcelain=v2 …` — runnable in a Windows terminal (without our environment and
wrapper). `GitError.command` / `GitOutput.argv` show the git argv (`git …`).

**Credentials, config, hooks**: the distribution's — `~/.gitconfig`, SSH keys / agent,
credential helper, hooks — exactly like a WSL terminal. Note that `wsl.exe --exec` starts no
login shell: an `SSH_AUTH_SOCK` exported in `~/.bashrc` (keychain …) is not seen, so a key
with a passphrase cannot be unlocked — ssh fails at once instead of prompting (no
terminal; `ssh-askpass` is used only if installed, through WSLg).

**Measured** (Windows 11 26200, WSL 3.0.1, Ubuntu-22.04 running, git 2.34.1 inside; through
the service, min / median of 3–5 runs, a real project, read-only):

| | inside (wsl.exe) | Git for Windows over the share |
|---|---|---|
| `wsl.exe … --exec true` (pure overhead) | 0.28 / 0.31 s | — |
| `git --version` | 0.30 s | 0.015 s |
| `status --porcelain=v2` | 0.30 / 0.36 s (git itself: ~5 ms) | 3.18 / 3.31 s |
| `status --ignored=matching` (the hub's refresh) | 0.31 / 0.33 s | 3.31 / 3.45 s |
| `for-each-ref` (branches) | 0.32 / 0.33 s | 1.13 / 1.23 s |
| `blame` of one file | 0.35 / 0.39 s | 0.28 / 0.30 s |
| `diff` (worktree) | 0.34 / 0.41 s | 0.24 / 0.25 s (one run 13.5 s) |
| `cat-file` (`show`, gutter base) | 0.28 / 0.30 s | 0.08 / 0.09 s |

The ~0.3 s per call is `wsl.exe` itself (process start + VM relay), not git. Whatever scans
the worktree (status — every refresh, every few seconds) is 10× faster inside; single-file
commands pay the 0.3 s instead of the share's latency. A persistent helper process inside
the distribution would cut the overhead to milliseconds if it ever matters (not done: needs
a framing protocol and its own cancellation).

## API (`untitled3000.services.git`)

```python
runner = GitRunner(settings.path or None, log_size=settings.command_log_size)
loc = await discover(path, runner)            # RepoLocation(root, git_dir, common_dir) | None
repo = await GitRepo.open(path, runner)       # raises NotARepository
repo.relpath(abs_or_rel) -> "dir/file.txt"    # repo-relative "/" path; ValueError outside
repo.watch() -> RepoWatch(files, dirs)        # index, HEAD, refs/, packed-refs, MERGE_HEAD …
```

| Method | Notes |
|---|---|
| `status(paths=None, *, ignored=False, untracked=True) -> Status` | `--porcelain=v2 -z --branch --show-stash --untracked-files=all` |
| `read_blobs([(oid, path), …], *, config=None, max_output=None) -> dict[int, bytes]` | many files with one process (`cat-file --batch --filters`), as `show(filters=True)`; what is not in the result was not answered: use `show` |
| `show(rev, path, *, filters=False) -> bytes \| None` | `rev=""` index, `":1"`/`":2"`/`":3"` conflict stages; `filters` = checkout conversions (autocrlf) |
| `diff(paths=None, *, staged=False, context=3, renames=False, rev=None) -> list[FileDiff]` | worktree↔index, index↔HEAD (`staged`), or vs `rev`; works before the first commit |
| `stage(paths=None)` | `add -A` (also marks conflicts resolved) |
| `unstage(paths=None)` | `restore --staged`; before the first commit `reset -q` |
| `discard(paths=None, *, untracked=False)` | `restore --worktree`; untracked paths raise ValueError unless `untracked=True` (`clean -f -d`) |
| `apply(patch, *, cached=False, reverse=False, check=False)` | `apply --whitespace=nowarn [--cached] [-R] [--check] -` |
| `stage_hunk / unstage_hunk / discard_hunk(fd, hunk) -> bool` | `fd` from `diff()` (unstaged) / `diff(staged=True)` / `diff()`; False = nothing to do |
| `stage_lines / unstage_lines / discard_lines(fd, hunk, lines) -> bool` | `lines` = indices into `fd.hunks[hunk].lines` |
| `commit(message, *, amend=False, allow_empty=False, signoff=False) -> oid` | message via stdin `-F -`; `None` + `amend` keeps the message; hooks run |
| `head_message() -> str \| None` | None before the first commit |
| `blame(path, *, contents=None, rev=None, lines=None) -> list[BlameLine]` | `--porcelain`; `contents` = unsaved buffer (`--contents -`); `lines` = (first, last), 0-based (`-L`); [] for files not in HEAD |
| `log(path=None, rev="HEAD", limit=100, skip=0, *, follow=False) -> list[Commit]` | `-z --format=%H%x00%P…`; [] on an unborn branch / unknown rev |
| `log_stream(refs=(), filters=None, order="topo", limit=None, *, portion=2000)` | async generator of `list[LogRow]`: one `git log` process, see "History" below |
| `refs() -> RefSnapshot` | branches, remote-tracking branches, tags (`for-each-ref`) + where HEAD is |
| `resolve_commit(text) -> oid \| None` | `rev-parse --verify <text>^{commit}`; None for unknown / ambiguous / not a commit |
| `commit_files(oid) -> list[ChangedFile]` | `show --name-status -z -M -m --first-parent`; renames carry the old path |
| `branches(*, remotes=True) -> list[Branch]` | `for-each-ref` (`%00` separated): upstream, ahead/behind, gone, subject, date, worktree |
| `checkout(name, *, detach=False, track=False)` | `switch`; `track` for `origin/x` → local `x` |
| `create_branch(name, start=None, *, checkout=True)`, `delete_branch(name, *, force=False)` | |
| `checkout_commit(oid)` | `switch --detach`; a dirty tree git refuses → GitError with its message |
| `create_tag(name, oid, message=None)` | name checked with `check-ref-format` (GitError "not a valid tag name"); a message → annotated (`-a -F -`) |
| `is_merge_commit(oid)` | more than one parent |
| `cherry_pick(oid)`, `revert(oid) -> PickResult` | `--no-edit`, merge commits `-m 1` (`PickResult.mainline`); a conflict is a result (`state="conflict"`, `conflicted`; the operation stays in progress), not an error; other failures (dirty tree, unknown commit) raise GitError |
| `continue_operation(op)`, `abort_operation(op)` | `op` = `"cherry_pick"` / `"revert"`: `--continue` (returns a `PickResult`) / `--abort` |
| `untracked_in_the_way(oid)` | untracked / ignored files on disk that a hard reset / checkout of `oid` overwrites (`ls-tree -r` minus `ls-files`, existing) |
| `reset(oid, mode)` | `soft` / `mixed` / `hard` (`ValueError` otherwise); the caller keeps a copy of what `hard` overwrites |
| `files_changed_since(oid) -> list[ChangedFile]` | `diff --name-status -z -M <oid>`: commit ↔ working tree (tracked files); `A` = only in the tree |
| `remotes() -> list[Remote]` | `remote -v` |
| `fetch(remote=None, *, prune=True, all_remotes=False, progress=None) -> str` | returns git's messages |
| `pull(*, rebase=None, ff_only=False, progress=None) -> str` | `rebase=None` = git config; `--no-edit` |
| `push(remote=None, branch=None, *, set_upstream=False, force_with_lease=False, progress=None) -> PushResult` | `--porcelain` parsed; rejected → GitError |
| `merge_state() -> MergeState` | merge / rebase (head name, onto, step/total) / am / cherry-pick / revert / bisect + conflicted paths (`ls-files -u`) |
| `current_selection(fd, selection, *, staged=False) -> (FileDiff, selection) \| None` | moves a hunk / line selection of `fd` (shown earlier) onto the current `diff()` of its file; None when a selected hunk changed. The pane applies the patch built from that, never from a stale diff. `diff_is_current(fd)`: the whole diff is unchanged |
| `git(*args, input=None, write=False, timeout=…, ok=(0,), progress=None) -> GitOutput` | escape hatch |

**Option-like values.** Revisions, branch, start point and remote names go after
`--end-of-options` (`EOO`, git 2.24+), so a value starting with `-` (a remote's branch name,
a typed name) is never read as an option. `blame` reads everything after it as revisions
(the path too), so it refuses a revision starting with `-` instead.

**Long path lists.** `stage` / `unstage` / `discard` pass pathspecs on the command line up to
`ARGV_BUDGET` (8000 characters); beyond that `add` / `restore` / `reset` read them
NUL-separated from stdin (`--pathspec-from-file=- --pathspec-file-nul`, git 2.25+), and
`ls-files` / `clean`, which cannot, run in batches (`_chunks`). Windows limits a whole
command line to 32 767 characters.

`parse_remotes` accepts the partial clone filter git prints after the kind
(`url (fetch) [blob:none]`). `parse_diff` skips combined diffs (`diff --cc` of an unmerged
path) instead of reading them as header lines of the previous file.

Result types (all frozen dataclasses): `Status(branch: BranchStatus, entries, stash_count)`
with `get(path)`, `staged`, `unstaged`, `conflicted`, `untracked`, `clean`;
`StatusEntry(path, kind, index, worktree, orig_path, score, conflict, submodule, mode_*,
oid_*)` with `staged`, `unstaged`, `conflicted`, `intent_to_add`; `Branch`, `Remote`,
`Commit`, `BlameLine(line, orig_line, commit: BlameCommit, filename)` (commits shared between
lines; `uncommitted` = all-zero oid), `PushResult(url, refs: PushRef…, messages)`,
`MergeState`, `RepoWatch`. Lines in blame are **0-based**; line numbers in `gitdiff` follow git
(**1-based**).

## Diffs and staging patches

`diff()` runs `git diff --no-color --no-ext-diff --no-textconv --no-relative --src-prefix=a/
--dst-prefix=b/ -U<n> --no-renames` (renames opt-in): independent of the user's
`diff.noprefix` / `diff.mnemonicPrefix` / `diff.external` / textconv config, and every path is
diffed on its own, which is what hunk staging needs. There is no `-z` for patches, so the
parser handles git's quoting: C-quoted names (`"a/tab\there"`), the trailing TAB git adds to
`---`/`+++` names containing spaces, `diff.suppressBlankEmpty`, and reads hunk bodies by the
counts in the `@@` header (a removed line `--- x` is not a header). Contents stay bytes: `\r`
of CRLF files and any encoding survive, so rebuilt patches apply byte-exactly.

Patch rules (`build_patch(fd, {hunk: lines | None}, reverse=…)`; `hunk_patch`,
`lines_patch` are shortcuts). Patches are always applied **forward** (no `-R`) to the target:

| Operation | Diff | `reverse` | Applied to |
|---|---|---|---|
| stage | `diff()` | False | index (`--cached`) |
| unstage | `diff(staged=True)` | True | index (`--cached`) |
| discard | `diff()` | True | worktree |

`reverse=True` inverts the hunk first (`+`↔`-`). Then: selected `+`/`-` lines stay changes, an
unselected `-` becomes context, an unselected `+` is dropped. Headers are recomputed exactly
(later hunks shifted by earlier ones), so no `--recount`. `\ No newline at end of file` stays
consistent (a no-EOL line that is no longer last gets its line break back). File headers:
`new file mode` when the target lacks the file (partial stage of an `add -N` file, partial
unstage of a staged deletion), `deleted file mode` when everything of a file deleted on the
source side is selected (unstaging every line of an added file makes it untracked again),
else a plain modification. Rename / mode information is not carried by hunk patches —
stage the whole file for those. Binary diffs have no hunks (`ValueError`).

`Hunk.change_groups()` gives the runs of `+`/`-` lines separated by context — the natural
"split hunk" units for a fuller git client. A property test (`tests/services/git/test_git_staging_property.py`)
stages / unstages / discards random hunks and lines of random edits (CRLF lines, missing final
newline, Polish text) and checks git's result against a Python model and that `diff --cached`
+ `diff` reassemble the change.

## Gutter: `line_changes`

Compare the **buffer text** with `show("", path)` (the index — the usual gutter baseline)
or `show("HEAD", path)`. Lines split like Scintilla (`\r\n`, `\r`, `\n`) and are compared
without terminators: a CRLF buffer against an LF blob (autocrlf) is not "all modified";
decode the blob with the buffer's encoding first. Algorithm: unique-line anchors (patience)
+ `difflib` in the gaps — ~4 ms for 5k lines with a few edits (plain `SequenceMatcher`:
~75 ms). `diff_blocks` compares the common start and end as strings before interning the
rest (100 000 lines, one edit: 37 ms); the reload line map (`core.reload.LineMap`) uses it
too. `LineChange(kind, start, end, base_start, base_end)`; `deleted` has `start == end`
= the line before which lines were removed.

## Conflicts

`find_conflicts(text, marker_size=7) -> list[Conflict]` (line spans of ours / base / theirs and
the marker lines, labels; diff3 / zdiff3 base sections; CRLF tolerant; malformed blocks
skipped) and `resolve(text, conflict, "ours" | "theirs" | "both" | "base") -> str` (everything
outside the block byte-identical). `show(":2", p)` / `show(":3", p)` give the full ours /
theirs versions for a 3-way view; `stage(p)` marks the file resolved.

## History (log stream, graph layout)

The Git Log view's service half (`history.py`, `graph.py`; no wx).

**Record format.** `GitRepo.log_stream` runs **one** `git log -z --decorate=full
--format=%H %P %an %ae %at %cn %ce %ct %D %s` (NUL between fields and records) with
`--topo-order` (default; keeps a branch's commits together) or `--date-order`, plus the
arguments of the filters. `LogParser` takes chunks of any size and returns `LogRow`s — a
`NamedTuple` (`oid, parents, author, author_email, author_time, committer, committer_email,
committer_time, subject, refs`); `refs` are `RefLabel(kind, name, current)` from `%D`
(`HEAD -> main`, `tag: v1`, remotes, a detached `HEAD`; full ref names tell a local
`origin/x` from a remote one). Rows are handed out in **portions** of `PORTION` = 2000;
paging with `--skip` would re-walk the history each time. Memory is kept small: a parent
string is the same object as the `oid` of its own row, names / e-mails are pooled, equal
author / committer times share one int. Measured on git/git (86,839 commits, `--all`):
~430 bytes per row, 0.12-0.36 s to the first portion, 0.8-1.1 s for everything (cold / warm).
A caller that stops early closes the generator (`contextlib.aclosing`); `limit` maps to
`--max-count`.

**Filters → arguments** (`LogFilters` → `log_args`, pure; `LogQuery.args`): text →
`--grep=…` (+ `--regexp-ignore-case` unless `match_case`; `--extended-regexp` for `regex`,
else `--fixed-strings`; they apply to `--author=` too); `--since=` / `--until=` (checked by `check_date`: a date, a time, `N unit ago`, `yesterday` …;
anything else raises `ValueError` when the `LogFilters` is made, because git reads garbage as
"now" and the list would silently be empty); refs → the
selected refs after `--end-of-options`, none → `--all`; paths → `--parents … -- <paths>`
(the parents are rewritten, so the graph joins the simplified history; `--follow` only with
exactly one path). Values are always glued (`--opt=value`) or placed after
`--end-of-options` / `--`, so user text is never an option. A 4–40 hex `text` sets
`LogQuery.hash_hint`: the caller asks `repo.resolve_commit(hint)` and jumps to the commit.

**Lanes** (`GraphLayout(max_lanes=24)`, `feed(rows) -> list[RowGraph]`). The classic "active
lanes" walk, our own code: a lane is a line waiting for one commit (the parent some earlier
row points at); a dict `oid → lane` makes every edge O(1). A commit takes the lane waiting
for it (a tip a new one); its first parent keeps that lane and its colour; further parents
join the lane that already waits for them (`MERGE_IN`) or open a new one (`BRANCH_OUT`).
State survives between portions, so feeding the rows one by one gives the same layout as all
at once. Each `RowGraph` is self-contained: `col`, `color`, `passing` (lanes behind the row;
the same tuple object as the row above while the lanes do not change), `own` (the node's
lower half), `top` (a line enters the node), `stub_in`; `segments = passing + own`:

```
 * M (A, B)   col 0   own: 0 straight, 0>1 branch-out
 |\
 * |  A       col 0   passing: 1       own: 0 straight
 | *  B       col 1   passing: 0       own: 1>0 merge-in   (R already waits in lane 0)
 |/
 *    R       col 0   top, no segments
```

**Width cap, never a hidden node.** A lane has a *logical id* (a counter, also its colour)
and, only while it is visible, a *display column* (`max_lanes` columns, a min-heap of free
ones: the lowest is taken first). A node always sits in a real column. When a commit needs
a column (a tip, or the commit of a collapsed lane) and none is free, the visible lane
**touched longest ago** (an LRU: a node placed, a parent assigned, a line merged in; rows a
lane merely passes do not count) is collapsed: it leaves in that row as a `STUB` segment
(`Segment(col, max_lanes, colour, STUB)`) and the node takes its column. A branch-out with
no free column is created collapsed (a stub, nobody is evicted); a merge-in to a collapsed
lane is a stub too. The commit found in a collapsed lane gets `stub_in` (an arrow above its
node). The overflow column `max_lanes` only holds arrows. `GraphLayout.collapses` counts
collapse events (each ends in one `stub_in` row once the history is complete).
The input must list every commit before its parents (`--topo-order` / `--date-order`; the
default order does not promise it). Colour indices grow without bound; the renderer takes
them modulo its palette.

**Measured** with `bench/git_log.py <repo>` (by hand, read-only, never in pytest) on git/git
(86,839 commits, `--all`, Windows 11, git 2.55; a hard case: 157 lanes waiting at once):
first portion 0.2-0.3 s, whole stream (git + parse) 1.0-1.1 s, layout in portions of 2000
0.22 s, rows ~430 bytes, layout ~310 bytes per row (a linear history shares the tuples: ~110);
with `max_lanes` 24, 18,069 rows carry a stub (at most 9 in one row), 6,180 lanes were
collapsed.

**Refs.** `refs()` → `RefSnapshot(refs: tuple[RefInfo], head_oid, head_branch, detached)`;
`RefInfo(full, name, kind, oid, upstream, current, symref, annotated)` (a tag's `oid` is the
tagged commit). `group_refs(refs)` builds the tree `Local` / `Remote` (one folder per
remote) / `Tags` by `/` prefixes (`RefNode(name, path, ref, children)`; folders first,
case-insensitive; `origin/HEAD` aliases left out).

**Changed files.** `commit_files(oid)`: `show --name-status -z -M --format= -m
--first-parent` — a merge against its first parent, a root commit all added;
`ChangedFile(status, path, old_path, score)`.

**Refresh.** `fingerprint()` also covers `refs/remotes`, `refs/tags` and every folder below
`refs/heads`, `refs/remotes`, `refs/tags` (at most `MAX_REF_DIRS` = 256; git replaces a ref
file, which changes its folder's time), plus `packed-refs` and the reftable backend
(`reftable/`, `tables.list`, git 2.45+): a fetch or a new tag changes it.

## What the UI watches

`repo.watch()` lists files / directories under `.git` whose changes mean "refresh status /
branches / merge state". Worktree file changes also call for a status
refresh, debounced by `git.status_debounce_ms`. `RepoHub` computes the file tree's
`TreeMarks` in the refresh worker, only for a status that changed (100 000 entries: ~0.45 s,
never on the GUI thread).

## Performance (Windows 11, git 2.55, measured with `bench/git_service.py`)

| | |
|---|---|
| process spawn (`git version` through the runner) | ~21 ms |
| `status` on 10 000 files (5 changed, 5 untracked) | ~105 ms |
| `blame` 5 000 lines, 31 commits | ~80 ms; `--contents` ~65 ms |
| `diff` of one 5k-line file | ~47 ms |
| `line_changes` 5 000 lines | ~4 ms |

Large repositories: `core.untrackedCache=true` and `core.fsmonitor=true` (user config) make
`status` much faster; we never override them.

## Testing

`tests/services/git/` runs against **real temporary repositories**: `conftest.py` sets
`GIT_CONFIG_GLOBAL` to an empty file and `GIT_CONFIG_NOSYSTEM=1` for the whole session, so the
user's signing, hooks, aliases and credential helpers cannot interfere; a session-scoped
template repository is copied per test (cheap) instead of being rebuilt. A bare repository in
the temp dir is the remote for fetch / pull / push. Covered: paths with spaces / Polish
letters / glob characters (`:(literal)` pathspecs), CRLF, binary, rename, delete, untracked,
ignored, conflicts and rebase state, initial commit (no HEAD), detached HEAD, linked
worktrees, hooks, lock retry, timeouts and cancellation (process tree killed), the command
log. `tests/core/test_gitdiff.py`, `test_line_changes.py`, `test_conflicts.py` cover the pure
parts. Windows refuses `"`, `*`, tabs and newlines in file names — those cases are tested in
`test_git_parsers.py` with synthetic git output.

WSL: `tests/core/test_wsl_transport.py` and `tests/services/git/test_git_wsl.py` cover the
pure parts (argv, environment, translation, modes, probe cache, fallback notice) without WSL.
`test_git_wsl_integration.py` (marker `wsl_integration`, helpers in `tests/wsl_helpers.py`)
needs a **running** distribution with git (never boots one): it creates
`/tmp/u3k-test-<random>` inside it (work repository + bare remote, git config isolated with
`GIT_CONFIG_GLOBAL=/dev/null`) and drives it through `\\wsl.localhost\…`: discover, status
with spaces / Polish names, hunk staging and commit via stdin, blame `--contents -`,
branches, push / fetch / pull with progress, cancel and timeout (hook processes gone),
a `/dev/tty` prompt failing fast, fallback when git is missing (`PATH=/nonexistent`), and the
GitHub checkout through git. Deselect with `-m "not wsl_integration"`.

## UI side (`ui/git/`)

| Module | Role |
|---|---|
| `ui/git/hub.py` | `RepoHub` (`Application.git`, app level): one `RepoState` per repository (`GitRepo` + cached `Status` / `MergeState` / file-tree marks, `version`), one shared `GitRunner`; discovery cache per folder ("no repository" for `NEGATIVE_TTL` = 10 s, then a cheap look for a `.git` above the folder, from the bridge's poll / window activation: a later `git init` is noticed); debounced status refresh; `run()` for operations (each running one is a `RunningOp` in `RepoState.ops`: `busy` = the newest label, `op_future` = the newest cancellable one; an operation clears only its own entry), error report, refresh afterwards, cancellation; optional periodic fetch |
| `ui/git/bridge.py` | `GitBridge` (`MainFrame.git`, per window): lifetime, attach / detach of views, repository and tree handling, file tree colours, status bar branch field. The rest is in mixins over `GitHost` (below); `GitDoc`, `TEXT_CONFLICTS` and `has_conflict_markers` are re-exported |
| `ui/git/host.py` | `GitHost`: the bridge's fields and the cross-part method declarations (type-check only); constants; `GitDoc` (`view.git_doc`), built from `GutterFields` / `BlameFields` / `ReviewFields` (flat attribute names) |
| `ui/git/gutter.py` | `GutterMixin`: change gutter, index base text, conflict blocks (next / accept) |
| `ui/git/blame.py` | `BlameMixin`: inline blame of the caret line |
| `ui/git/operations.py` | `OperationsMixin`: stage / unstage / discard, hunks and lines, commit, branches, fetch / pull / push, diff tabs |
| `ui/git/log_controller.py` | `GitLogController` (`frame.ext.get("git_log")`): the repository and filters the Git Log shows, the load (a generation number per load; the future of an older one is cancelled, which kills its `git log`), the details of the selected commit (`commit_message` + `commit_files`), `jump_to`, refresh on `RepoHub.history_listeners` (debounced; `repo.refs()` first, the log is read again only when HEAD or a ref moved; `reload(keep=True)` swaps the new list in at the end keeping selection and scroll), remembered column widths (`<data>/git-log-columns.json`) |
| `ui/git/log_pane.py` | `GitLogPane`: filter row, ref tree, `_Details`; built on first show |
| `ui/git/log_list.py` | `CommitList` / `CommitListPanel`: the own-paint list and its header (below) |
| `ui/git/log_commands.py`, `log_subsystem.py` | `git.show_log`, `git.show_history`, `git.copy_commit_hash`, `view.toggle_git_log` and the commit actions (`git.checkout_commit`, `create_branch_at`, `create_tag_at`, `cherry_pick`, `revert_commit`, `reset_to_commit`, `compare_with_local`, `cherry_pick_continue/_abort`, `revert_continue/_abort`; enabled when a commit is selected / the operation is in progress); the subsystem installs the pane (bottom, hidden) |
| `ui/git/log_actions.py` | `CommitActions` (`controller.actions`): asks (`ui/git/dialogs.py`: `confirm`, `choose`, `ask_text`, `ask_tag`), runs the git call through `RepoHub.run` (command log, git's message on error), then `poll_all_now` + `reload(keep=True)`; `controller.select_after_reload(oid)` selects the new commit of a cherry-pick / revert once the new list has it. Reset Hard: `HistoryRecorder.checkpoint_files` (one checkpoint id, reason `revert`) **before** `repo.reset`; `CheckpointError` → no reset. `plan_checkpoint` (a dry run) feeds the Reset Hard question (`ResetPlan`: files lost, untracked in the way, files Local History will not keep with the reason); no backup folder is made for those (warn only). Pure helpers (`files_losing_changes`, `reset_question`, `branches_at`) are tested without a window. The banner of a stopped cherry-pick / revert is in `GitLogPane` (`operation_changed`, fed by the hub's status listeners). Compare with Local lists the files in the quick panel (no room needed in the details) and opens `diffview.sources.CommitVsWorking` |
| `services/git/logview.py` | wx-free: `LogModel`, `stream_history` (reads `log_stream` and lays the lanes out on the loop's thread), dates, badges, lane palettes, ref selection → log refs |
| `core/hub_ops.py` | shared by the git and the forge hub: `ReloadGate` (one reload at a time, one more if asked meanwhile) and `run_operation` (finish once, then the callbacks) |
| `ui/git/pane.py` | `GitPane` — the dockable `git` pane ("Changes"), built on first show |
| `ui/git/model.py` | pure helpers, no wx (unit-tested in `tests/ui/test_git_model.py`): relative dates, blame text, status → tree marks (folders: most important child), sections, hunk at a line, worktree → index line mapping, change navigation, conflict block replacement |
| `ui/git/dialogs.py` | the modal questions (confirm discard, branch name) — tests monkeypatch them |
| `ui/commands/git_cmds.py` | the `git.*` commands + `view.toggle_git` |
| `ui/diffview/` | the diff view's host ([diffview](diffview.md)): `DiffTab`, the git sources (working / staged / untracked / commit / compare), syntax colours, staging from rows; `git.diff_file`, `git.diff_file_staged` and the pane's file activation open it (`GitBridge.open_diff` → `diffview.open_git`); `open_text_diff` is the text fallback (`diff.web_view: false`, no web view engine) |
| `ui/commands/diff_cmds.py` | the `diff.*` commands |
| `ui/editor/git_decor.py` | painting only: change bars (markers 14–16, margin `MARGIN_GIT`), blame EOL annotation (style 200), conflict line backgrounds (markers 17–19, 21) |

**G4 polish.** Remembered per project (`services/git/log_views.py`, `<data>/git-log-views.json`,
`{"projects": {<project key>: {"filters", "favorites"}}}`, validated on read, newest 200
projects): the controller reads the entry before the first open of a project (`open()` is
deferred until it arrived), writes after every accepted `set_filters` / favourite toggle (one
write at a time, merged requests), never the path chips; remembered refs that the repository
lacks make the first load fail once and fall back to `HEAD`. Ref search:
`history.filter_refs` / `cap_refs` (pure) + `GitLogPane.apply_ref_search`; the result goes into
a second, small tree (`pane.found`, at most `SEARCH_SHOW_MAX` refs) shown instead of the full
tree, which is left alone (measured: one wx tree delete / insert costs ~0.1-0.5 ms, so
filtering the 3000-tag tree itself took seconds; the capped rebuild takes < 50 ms). The ref
selection is controller state: `_merged_refs` changes only the refs the visible tree shows, so
a search never rewrites `filters.refs`. The full tree is rebuilt from scratch only when more
than `REBUILD_ABOVE` nodes change at once. Favourites group:
`history.favorites_node`, paths `favorites/<full ref>`. List keys are keymap entries under
context key `git_log_list_focus` (commands `git.log_select_next` / `_previous`,
`git.log_open_diff`, `git.copy_commit_hash`), not handlers in the list. Lane colours:
`logview.theme_lane_palette(theme)` (optional `git_lane_0..7` ui colours, else git /
diagnostic / syntax colours, each moved towards black or white to reach 3:1 contrast with the
list background); `CommitList.stub_at` finds the arrow under the mouse (same geometry as the
paint) and `logview.stub_partner` the other end of the lane (same colour, forward to the
`stub_in` row / backward to the stub row; None when not loaded or a merged line of another
colour).

**Git Log list (`log_list.py`).** The list paints itself (`EVT_PAINT`, `AutoBufferedPaintDC`) and
draws only the rows of the update region. The G0 spike (git/git, 87k rows) measured a stock
`VListBox` at 26 ms per page with rows that draw nothing, an own-paint list at ~6 ms (p95
12 ms): so **one** `GraphicsContext` per paint draws the graph column of all visible rows
(straight lines grouped per colour into one `StrokeLineSegments`, curves into one path per
colour, nodes last), text goes through the DC (`gc.DrawText` is 20 times slower), pens, brushes
and fonts are made once per theme / DPI (`_Style`). The scroll window is a plain
`wx.ScrolledWindow` with one scroll unit per row: a `VScrolledWindow` calls its Python height
callback for every row each time the count changes (40 ms at 40 000 rows while a load keeps
adding rows). Lane colours are the palette of `logview.py` modulo its size (a `RowGraph` colour
is a lane counter). Selection, keys, hit-testing and the tooltip are ours; the window's name is
the selected row's text (subject, author, date) for screen readers. `render(dc, box)` draws into
any DC (the smoke test paints a page into a memory DC; use a 24-bit bitmap there, GDI text on a
32-bit one has no alpha). Loads: `stream_history` runs on the AsyncRuntime, each portion (1000
rows) is parsed and laid out there and handed over with `dispatcher.post`; the GUI thread only
extends the model and calls `rows_added` (O(1) scrollbar update). **Load more** continues the
same `GraphLayout` with `git log --skip=N`. Closing the pane (`on_layout_change`) cancels the
load and marks the list stale; showing it reads again.

**Startup.** Nothing git-related runs on the startup path: `GitBridge` schedules `start()`
0.6 s after the window is created; it imports `services.git` (+ `core.line_changes`,
`core.conflicts`) in the executor, then attaches the open views and locates the project's
repository. Before that, `attach()` is a no-op (start attaches everything).

**Status refresh** (`RepoHub.refresh`, debounced by `git.status_debounce_ms`, coalesced, one
in flight per repository, `status --porcelain=v2 --ignored=matching` + `merge_state()`):
after our own operations (immediately), on save, on project tree events
(`ProjectIndex.listeners` — `.git` itself is ignored by the tree watcher, so our own index
writes cause no loops), on window activation and by the poll timer: every
`git.status_poll_seconds` (default 5) for the repositories of the shown workspace while the
window is active. Listeners are told only about real changes (`Status` / `MergeState`
compare by value; index blob ids are part of the entries, so staging a hunk of an already
staged file is a change too).

The project's repository, when the project's native tree watch covers its whole work tree
(`ProjectIndex.tree_watched`, `GitBridge._tree_watched`), gets its work-tree changes as
tree events, so its poll first compares `GitRepo.fingerprint()` — `(mtime_ns, size)` of
`index`, `HEAD`, the other `*_HEAD` files, `packed-refs`, `config`, `refs`, `refs/heads`
and the rebase / sequencer folders, taken before each status — and runs the status only
when it changed (a commit or `git add` in a terminal) or `WATCHED_FULL_POLL` (60 s) passed
(ignored and excluded paths send no tree events). Other repositories (WSL, network shares,
a tab's repository outside the project) are polled in full as before. The Changes pane
rebuilds its tree only while shown; a hidden one catches up when shown (`GitPane.sync`).

**Gutter.** `GitDoc.base` = `show("", rel)` decoded with the buffer's encoding (BOM
stripped). It is reloaded only when the file's status fingerprint changes (entry kind,
`XY`, index / HEAD blob ids; HEAD oid for clean files). Edits restart a 300 ms timer (one
`call_later` per burst, re-armed by the tick itself); the tick copies the text and runs
`line_changes` + `find_conflicts` in the executor; a result for an outdated
`change_counter` is dropped and recomputed. Untracked / ignored / conflicted files have no
base → no bars (the margin is hidden). Large files (`files.large_file_threshold_mb`) get no
gutter and no blame. The marks painted last are kept as line ranges per kind
(`GitDoc.painted`, `model.marker_runs`): while no line was inserted or removed (Scintilla's
markers move with their lines; the modification handler resets it) the next paint adds /
deletes only the lines whose marks changed (`model.marker_runs_diff`), otherwise it starts
over.

**Blame.** Only for the active tab, cached per `change_counter` (and HEAD oid): moving the
caret within the same text version updates the annotation at once; after an edit the
annotation is removed and `blame --contents -` (the buffer encoded in its encoding) runs
0.6 s after typing stopped. **Never use `EOLAnnotationClearAll` per caret move**: Scintilla
sends one modification notification per line (to every view of the document, incl. the
minimap) — on a 25k-line file that was a 7.7 s freeze. `GitBridge._set_blame` touches only
the old and new line (the annotated line is tracked through line insertions / deletions in
the `EVT_STC_MODIFIED` handler). Files longer than 401 lines are blamed in a window of
±200 lines around the caret (`model.blame_window`, `-L`; `GitDoc.blame_range`): a caret
moving out of it asks again (after 0.15 s). At 50 000 lines a whole-file blame cost git
0.44 s and the event loop ~55 ms of parsing per typing pause; the window 0.29 s / < 1 ms.

**File tree.** `Sidebar.decorate(path, is_dir) -> colour | None` + `refresh_decorations()`
(applied to new children in `_populate` too). The bridge merges the marks of every known
repository overlapping the project root (nested repositories found when their files are
opened).

**Operations.** Everything goes through `RepoHub.run(state, coro, label=…, on_done=…,
cancellable=…)`: result / error on the GUI thread, then an immediate status refresh. Errors
go to the status bar (`GitError.summary`) and in full (`str(error)`, incl. hook output) to
the Changes pane's output box. Hunk / line operations build **one patch per file** from the
`FileDiff` the pane shows (`build_patch(fd, {hunk: None | lines})`) and `apply` it
(`--cached` for stage / unstage, the worktree for discard) — staging several hunks of one
file one by one would use stale line numbers. Hunk commands at the caret re-run `diff` for
the saved file; *unstage* maps the caret's worktree line to the index through the unstaged
diff (`model.worktree_to_index_line`). Cancelling (`RepoHub.cancel`) cancels the future
(the runner kills git's process tree); `run_async` is silent about cancellation, so the
hub runs the clean-up itself.

**Decisions.** Untracked files: no gutter (VS Code's choice; the tree shows them). Diff tabs
(the diff view and the text fallback) and hunk commands use the *saved* file (git's view);
the gutter and blame use the *buffer*.
Saving a conflicted file stages it (`git.stage_resolved_on_save`) only for a text conflict
(`both_modified` / `both_added`) whose tab had conflict markers (`GitDoc.had_markers`) and has
none left: binary and modify/delete conflicts never have markers. Commit is allowed with
nothing staged while a merge without conflicts is in progress (concluding it). The pane
docks left below Outline, hidden by default; key bindings avoid Ctrl+M (never delivered on
Windows) and Ctrl+Alt+letter (AltGr on Polish keyboards).

**Tests.** `tests/ui/test_git_ui.py` runs the real UI against temporary repositories with
the same isolation as the service tests (`GIT_CONFIG_GLOBAL` = empty file,
`GIT_CONFIG_NOSYSTEM`, author / committer variables) and `git.status_debounce_ms = 20`.

## Gaps / later

- No submodule operations (status shows their flags); no stash / rebase wrappers yet (use
  `repo.git(...)`). Cherry-pick takes one commit (no ranges); an empty cherry-pick (already in
  HEAD) stops like a conflict with no files: Abort leaves it.
- Hunk patches do not carry renames or mode changes (whole-file staging does).
- `blame` of a file not in HEAD returns [] (the UI shows nothing / "not committed").
- `log` is minimal (the history list uses `log_stream`, see "History").
- Compare with Local lists
  tracked files only (untracked files are not in `git diff <commit>`);
  a renamed file's DIFF tab shows the new path only.
- A history with more commits than git's `--topo-order` can order without reading everything
  (the Linux kernel: ~1.3M commits) is read to the end unless the caller sets `limit`.
