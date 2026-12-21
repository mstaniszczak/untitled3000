# Forge service (code review: GitHub PRs, GitLab MRs)

`services/forge/` talks to the code review host of a repository — **GitHub** pull requests
through the user's `gh` CLI, **GitLab** merge requests (gitlab.com and self-hosted) through
`glab` — behind one provider interface and one model. It is wx-free and asyncio, like the git
service it builds on. Authentication is always the CLI's own login (`gh auth login`,
`glab auth login`); we never read, store or print a token, and never install a CLI. The UI
(Code Review pane, inline threads, review submit) is described in "UI side" below.

## Layers

| Module | Role |
|---|---|
| `core/review_lines.py` | pure line mapping: `LineMap` between two versions of a file (from two texts or from diff hunks), `find_diff_line`, `old_line_outside_hunks`, `gitlab_positions` |
| `services/forge/remotes.py` | pure: remote URL parsing (`parse_remote_url`), host → provider (`provider_for_host`), `detect_repo` → `RepoRef` |
| `services/forge/errors.py` | the exception hierarchy and `map_error` (HTTP status / GraphQL error type / messages → typed error) |
| `services/forge/runner.py` | `ForgeCli`: the only place that starts `gh` / `glab`; env, stdin bodies, JSON, paging, timeouts, cancel, command log, auth status |
| `services/forge/models.py` | the shared model (frozen dataclasses) |
| `services/forge/provider.py` | `ForgeRepo` (abstract base, the UI-facing API): branch info, create with push check, line mapping, suggestion edits |
| `services/forge/github.py` | `GitHubRepo`: GraphQL + REST through `gh api`, `gh pr checkout` |
| `services/forge/gitlab.py` | `GitLabRepo`: GitLab REST v4 through `glab api`; checkout is plain git |
| `services/forge/suggestions.py` | pure: suggestion blocks in comments, suggestion → `LineEdit` |
| `services/forge/service.py` | `ForgeService`: owns both CLIs and the command log, detects the provider, caches one `ForgeRepo` per (worktree, remote) |
| `services/forge/reviews.py` | the review inbox (M9): `ReviewInbox` polls every logged-in host for review requests waiting for me; the "waiting" rules per host, back-off, sorting — see "Review requests waiting for me" |
| `services/forge/config.py` | `ForgeSettings` / `settings_from(get)` for the `"forge"` settings section |
| `tests/fake_forge.py` (not shipped) | the fake `gh` / `glab` (stdlib-only script) + `FakeForgeCli` + API-shaped builders, for tests and UI tests |

## Threading

Everything is a coroutine for the `AsyncRuntime` loop: the UI calls
`run_async(runtime, dispatcher, repo.get(7), on_done=…, on_error=…)`. Cancelling the
returned future kills the CLI's process tree (job object on Windows). The command log calls
its subscribers on the loop thread (wrap with `dispatcher.post`). Results are frozen
dataclasses, safe to hand to the GUI thread. A `ForgeRepo` keeps small caches (viewer login,
auth state, changed files per head commit) and must be used from the loop thread only.

## Provider detection

`ForgeService.detect(git, remote=None)` / `open(...)`:

1. Remote order: `remote` if given; else the current branch's remote
   (`branch.<name>.remote`), then `origin`, then the other remotes in `git remote` order.
   The first remote whose URL is on a known host wins.
2. URL forms: `https://host[:port]/path(.git)`, `http://`, `ssh://[user@]host[:port]/path`,
   `git+ssh://`, `git://`, scp-like `[user@]host:path`. Credentials in URLs are dropped.
   Local paths (`C:/x`, `/srv/x`, `file://`, UNC) are skipped.
3. Hosts: `github.com` (+ `ssh.github.com`, its SSH-over-443 alias) and `forge.github_hosts`
   → GitHub; `gitlab.com` (+ `altssh.gitlab.com`) and `forge.gitlab_hosts` → GitLab. Without a
   setting, a host whose first label is `github` (with ≥ 2 dots) or `gitlab` is guessed as that
   kind. Settings entries may be URLs; host and non-default port count. SSH aliases from
   `~/.ssh/config` are not resolved (put the alias itself in the setting).
4. Paths: GitHub exactly `owner/repo`; GitLab any depth (`group/sub/project`, the REST
   project id is the URL-encoded path `group%2Fsub%2Fproject`).
5. `RepoRef(provider, host, path, remote, url)`; `host` is what `--hostname` gets (with the
   port of an HTTPS remote on a non-default port).

**Fork workflows**: with `origin` = your fork and the branch tracking `origin`, the fork is
detected. Pass `remote="upstream"` to `open()` to work on the upstream repository; `create`
then opens the PR from the fork (`head = "you:branch"`, GitLab: created in the fork with
`target_project_id`).

`open()` raises, in order: `ForgeDisabled` (`forge.enabled = false`), `NoForgeRemote`,
`ForgeToolNotFound` (the CLI is missing — `hint` has install instructions; checked before any
process runs), `ForgeNotLoggedIn` (`hint`: ``Run `gh auth login --hostname H` in a
terminal.``; skipped with `check_auth=False`).

## Runner (`ForgeCli`)

- Executable: `forge.gh_path` / `forge.glab_path`, else PATH; or an explicit `argv` prefix
  (tests: the fake). `ForgeToolNotFound(tool, searched)` with `hint`.
- Environment: the editor's, plus `GH_PROMPT_DISABLED=1`, `GH_NO_UPDATE_NOTIFIER=1`,
  `GH_NO_EXTENSION_UPDATE_NOTIFIER=1`, `GH_SPINNER_DISABLED=1`, `GH_PAGER=cat` (gh);
  `NO_PROMPT=1`, `GLAB_NO_PROMPT=1`, `GLAB_CHECK_UPDATE=false`, `GLAB_SEND_TELEMETRY=false`,
  `GLAB_PAGER=cat` (glab); `PAGER=cat`, `NO_COLOR=1`, `CLICOLOR=0`, `TERM=dumb` (both);
  removed: `GH_REPO`, `GITLAB_REPO`, `GH_FORCE_TTY`, `FORCE_HYPERLINKS`. Processes come from
  `services/process.py` (`CREATE_NO_WINDOW`, job object, tree kill).
- `api(endpoint, *, method, body, host, paginate)`: `<tool> api [--method M] [--hostname H]
  [--paginate] <endpoint> [--header "Content-Type: application/json" --input -]` — the JSON
  body goes through **stdin** (no Windows quoting problems, no command-line length limit; the
  header matters for GitLab, which ignores an untyped body). `--paginate` output (one JSON
  value per page, back to back) is merged into one list.
- `graphql(query, variables, *, host, write)`: `api [--hostname H] graphql --input -` with
  `{"query", "variables"}` on stdin; a response with `errors` raises even when the CLI exits 0.
  Every document is a **named operation** (`query ForgePullRequest …`) — the fake routes on it.
- Timeouts: `API_TIMEOUT` 60 s per call, `NETWORK_TIMEOUT` 600 s for checkout.
  `ForgeTimeout` after killing the tree; cancellation → `CancelledError` (tree killed).
- **Command log**: the same `CommandLog` class as git (pass `log=git_runner.log` to
  `ForgeService` for one combined list). Records carry `display = ("gh", "api", …)`;
  `record.command_line` is `gh api --hostname github.com graphql --input -`,
  `record.tool` is `"gh"` / `"glab"` / `"git"`, `stdin_size` the body size. Writes
  (`method != GET`, mutations, checkout) have `write=True`.
- **WSL repositories** (`forge.gh_wsl_mode`, default `"windows"`; `forge.glab_wsl_mode`,
  default `"inside"`): `ForgeService.repo_for` binds the CLI to the repository
  (`cli.at(git.root)`, a copy sharing settings, caches and the log). With mode `"inside"`
  every call of that copy — `api`, `graphql`, `auth status` — runs the distribution's CLI
  the same way the git runner runs git ([git.md](git.md), "WSL transport"):
  `wsl.exe -d D --cd / --exec env -u GH_REPO … NO_COLOR=1 GLAB_NO_PROMPT=1 … sh -c
  RUN_SCRIPT u3k <repo> glab api …` — the variables above minus the Windows environment
  (`ForgeCli(wsl_env=…)` adds some; tests: `PATH` to a fake glab), bodies on stdin as
  always (no temp files anywhere in forge, so no Windows paths to translate), no terminal,
  cancel kills it. The login and config are the distribution's (`glab auth login` in a WSL
  terminal). `check_available()` (async, used by `ForgeService.open`) probes `<tool>
  --version` inside once per distribution; missing / `wsl.exe` failing → the Windows CLI,
  announced once through `on_notice` (the forge hub shows it like an error). An explicit
  `argv` (the fake CLI) always runs on Windows. Records carry `wsl = (distro, cwd)`:
  `wsl.exe -d Ubuntu-22.04 --cd /home/me/p glab api …`. Unbound calls
  (`ForgeService.auth_status(ref)`) use the Windows CLI.
- `auth_status(host) -> AuthStatus(tool, host, logged_in, user, scopes, detail)`:
  `gh auth status --hostname H --json hosts` (fallback: the text form of older gh);
  `glab auth status --hostname H` (text: "Logged in to H as USER"). Never raises for "not
  logged in".
- `logged_in_hosts() -> list[AuthStatus]`: every host of the CLI's own config —
  `gh auth status --json hosts` (all keys of `hosts`), the text of `glab auth status`
  (`parse_auth_hosts_text`: a line without indentation names a host, its block says
  whether it is logged in). Self-hosted GitLab servers come from here.
- `api_conditional(endpoint, *, host, etag) -> ApiResponse(status, headers, data)`: a
  conditional GET, `api --include [--hostname H] [--header "If-None-Match: E"] <endpoint>`.
  Both CLIs answer a `304` with exit code 1, `<tool>: HTTP 304` on stderr and the headers
  on stdout (verified: gh 2.98, glab 1.126) → `ApiResponse(304, headers, None)`;
  `parse_include` splits the status line, headers (lower-case names) and body; errors raise
  like `api()` with `ForgeError.retry_after` from `Retry-After` / an exhausted
  `X-RateLimit-*` / GitLab `RateLimit-*` reset (`retry_after(headers, now)`).

### Errors

`ForgeException` (base, `hint` attribute) →

| Error | When |
|---|---|
| `ForgeDisabled`, `NoForgeRemote(remotes)`, `ForgeToolNotFound(tool, searched)`, `ForgeNotLoggedIn(tool, host, detail)` | from `open()` |
| `BranchNotPushed(branch, reason="no_upstream"\|"ahead", ahead)` | `create()` without `push=True` |
| `NotInDiff(path, line, reason)` | `position_for()`: the host would refuse the comment |
| `ForgeUnsupported` | GitHub un-approve, GitLab `merge(method="rebase")` |
| `ForgeError(argv, returncode, stdout, stderr, tool, status, api_message, error_type)` | a CLI call failed; `.summary` (one line), `str()` (readable) |
| ↳ `ForgeAuthError` | 401, "Bad credentials", gh exit code 4 — `hint`: log in again |
| ↳ `ForgePermissionError` | 403 (not rate limiting), GraphQL `FORBIDDEN` |
| ↳ `ForgeNotFound` | 404, GraphQL `NOT_FOUND` (also: a private repository without access) |
| ↳ `ForgeRateLimited` | 429, 403 + rate-limit message, GraphQL `RATE_LIMITED` |
| ↳ `ForgeValidationError` | 400 / 409 / 422, GraphQL `UNPROCESSABLE` (`api_message` = the host's reason, e.g. "A pull request already exists for acme:feature.") |
| ↳ `ForgeTimeout(timeout)` | the call timed out |

`api_message` comes from REST `errors[].message` / `message` (GitLab: also
`{"message": {"field": ["is invalid"]}}` and `{"error": …}`) or GraphQL `errors[].message`.

## Model (`services/forge/models.py`)

All **1-based lines**, UTC-aware `datetime`s, repository-relative `/` paths.

- `ChangeRequest(provider, number, title, state: "open"|"closed"|"merged", url, author, body,
  draft, source_branch, target_branch, head_sha, base_sha, start_sha, node_id, created,
  updated, labels, reviewers: tuple[Reviewer], reviews: tuple[Review], review_decision:
  "approved"|"changes_requested"|"review_required"|None, approvals_required, approvals_left,
  mergeable: "mergeable"|"conflicting"|"unknown", merge_status (raw), checks: ChecksSummary,
  comments_count, threads_count, additions, deletions, changed_files, cross_repository,
  maintainer_can_modify, source_repository, source_project_id, target_project_id)`; `.ref` → `#12` / `!12`,
  `.is_open`. `number` is the PR number / the MR **iid**. GitHub `base_sha` is the base
  branch tip (`start_sha == base_sha`); GitLab has the three `diff_refs` (only from `get()`;
  list items have just `head_sha`).
- `Reviewer(login, state: "requested"|"approved"|"changes_requested"|"commented"|"dismissed"|
  "pending", team)`; `Review(author, state, submitted)` — the latest verdict per person
  (GitLab: one `approved` per approver).
- `ChecksSummary(state: "success"|"failure"|"pending"|"neutral"|"none", runs, url)` +
  `.counts`; `CheckRun(name, status: "queued"|"in_progress"|"completed", conclusion, url,
  workflow)`. GitHub: the head commit's check runs and commit statuses; GitLab: the head
  pipeline's jobs (`workflow` = stage; `allow_failure` failures count as `neutral`).
- `ChangedFile(path, status: "added"|"modified"|"deleted"|"renamed"|"copied", old_path,
  additions, deletions, patch, binary)`; `.diff()` / `.hunks()` parse `patch` with
  `core.gitdiff` (`DiffLine.old_lineno` / `new_lineno`).
- `ReviewThread(id, path, side: "old"|"new", line, start_line, start_side, original_line,
  original_start_line, commit, old_path, resolved, resolvable, outdated, resolved_by,
  comments, diff_hunk, position, viewer_can_resolve, viewer_can_reply)`; `.is_range`,
  `.first`. GitHub: `line` is in the current diff, None when outdated (then
  `original_line` @ `commit`). GitLab: `line == original_line` @ `commit` (the position's
  `head_sha`); `outdated` = made on an older MR version; `path=None` for a resolvable
  discussion not attached to a file.
- `Suggestion(text, lines_above, lines_below, host_id, applied)` — `host_id` / `applied`:
  GitLab's suggestion entity of a diff note (the body's blocks in order).
- `Comment(id, author, body, created, updated, edited, url, database_id, kind:
  "review"|"general", pending, system, viewer_can_edit, viewer_can_delete, suggestions)`;
  `.is_suggestion`. `pending` = part of the viewer's pending review / a GitLab draft note
  (id `draft:<n>`).
- `DiffPosition(path, side, line, old_path, start_line, start_side, old_line, new_line,
  start_old_line, start_new_line, kind, start_kind, head_sha, base_sha, start_sha, in_diff)`;
  `.is_range`. Everything both hosts need: GitHub `side`/`line`/`start_*`; GitLab the diff
  refs + `old_line`/`new_line` (both for context lines) + kinds for `line_range`.
- `PendingReview(id, comments_count, draft_ids)` — GitHub: the pending review's node id;
  GitLab: `"drafts"` + the draft note ids.
- `Page[T](items, next_cursor, total)`, `AuthStatus`, `Suggestion(text, lines_above,
  lines_below)`, `ThreadLocation(path, line, start_line, exact, outdated, reason)`,
  `LineEdit(path, start, end, lines, exact)` + `.text`, `CreateResult(change_request, pushed,
  warnings)`.

## API (`untitled3000.services.forge`)

```python
service = ForgeService(settings_from(settings.get), log=git_runner.log)
repo = await service.open(git_repo)          # ForgeRepo (GitHubRepo | GitLabRepo)
repo.kind                                    # "github" | "gitlab"
repo.ref                                     # RepoRef(provider, host, path, remote, url)
repo.comments_outside_diff / can_unapprove / can_request_changes   # capability flags
service.update_settings(new_settings)        # paths / hosts / list limit changed
```

| `ForgeRepo` method | Notes |
|---|---|
| `auth_status() -> AuthStatus`, `ensure_auth()` | `ensure_auth` raises `ForgeNotLoggedIn`; cached until `auth_status()` is called again (do that after a `ForgeAuthError`) |
| `viewer() -> str`, `default_branch() -> str` | viewer cached |
| `list_change_requests(filter="open", *, limit=None, cursor=None) -> Page[ChangeRequest]` | `filter`: `open` `mine` `review_requested` `assigned` `closed` `merged` `all`; newest updated first; `limit` default `forge.list_limit` (max 100); `cursor = page.next_cursor`. GitHub: `repository.pullRequests` / search (`author:@me`, `review-requested:@me`, `assignee:@me`); GitLab: `state` + `scope=created_by_me` / `assigned_to_me` / `reviewer_username=<viewer>`, page numbers as cursors, conditional (`If-None-Match` with the endpoint's last `ETag`; `304` → the kept page) |
| `get(number) -> ChangeRequest` | full: reviewers, reviews, checks (GitHub one GraphQL query; GitLab MR + approvals + pipeline jobs) |
| `find_by_branch(branch, *, source_path=None)`, `current()` | `current()` = the checked-out branch's open change request (else the latest closed / merged one) via `get()`; None when detached / none |
| `files(cr) -> list[ChangedFile]`, `file(cr, path)` | `file` uses a per-head-commit cache |
| `threads(cr) -> list[ReviewThread]` | all pages; pending comments included (GitLab draft notes merged into their discussions or as new threads `draft:<id>`) |
| `comments(cr) -> list[Comment]` | the conversation (`kind="general"`) |
| `create(title, body="", *, base=None, draft=False, reviewers=(), labels=(), push=False) -> CreateResult` | from the checked-out branch; see "Create" |
| `set_draft(cr, draft) -> ChangeRequest` | GitHub `convertPullRequestToDraft` / `markPullRequestReadyForReview`; GitLab `Draft: ` title prefix |
| `checkout(cr) -> str` | local branch name; GitHub `gh pr checkout N --repo R` in the worktree; GitLab git fetch (see below) |
| `merge(cr, method="merge", *, delete_branch=False)` | guarded by `cr.head_sha`; the UI asks first |
| `add_comment(cr, position, body, *, review=None) -> Comment` | a new thread; with `review` it is pending |
| `reply(cr, thread, body, *, review=None) -> Comment` | |
| `set_resolved(cr, thread, resolved)` | |
| `add_general_comment(cr, body)`, `edit_comment(cr, comment, body)`, `delete_comment(cr, comment)` | own comments (`viewer_can_edit`) |
| `review_state(cr) -> (threads, pending)` | `threads` and `pending_review` side by side (GitLab: the draft notes asked for once) |
| `recheck(cr) -> ChangeRequest` | the change request's commits, state and title now; what no diff shows (GitLab: approvals, pipeline jobs) is left out — GitLab: one request, `get` takes two steps |
| `pending_review(cr)`, `start_review(cr) -> PendingReview` | `start_review` returns the existing one if any |
| `submit_review(cr, review, verdict, body="") -> warnings` | `verdict`: `approve` / `request_changes` / `comment`; `review=None` = a review without line comments (needs `body` except for approve) |
| `discard_review(cr, review)`, `approve(cr)`, `unapprove(cr)` | `unapprove`: GitLab only |
| `map_thread(cr, thread, *, text=None) -> ThreadLocation` | see "Line mapping" |
| `position_for(cr, path, line, *, start_line=None, text=None) -> DiffPosition` | raises `NotInDiff` |
| `suggestion_edit(cr, thread, comment, *, index=0, text=None) -> LineEdit` | the editor applies it; committing is the user's job |
| `branch_info() -> BranchInfo \| None` | name, remote, remote_branch, upstream, ahead, behind |
| `commented_lines(cr, threads) -> {id: text \| None}` | the commented line of GitLab threads of other versions (`patch.needs_text`), from `git show` |
| `has_commit(sha)`, `merge_base(cr) -> str \| None` | the diff view's old side: GitHub `git merge-base base_sha head_sha`, GitLab `diff_refs.base_sha`; None when a commit is not local |
| `fetch_change_request(cr)` | `git fetch --no-tags <remote> <head ref> refs/heads/<target>` into `FETCH_HEAD` only (GitHub `refs/pull/N/head`, GitLab `refs/merge-requests/N/head`); no branch is created or moved |
| `checked_out(cr) -> bool` | HEAD is the head commit, or the checked-out branch is the source branch and contains it |
| `viewed_files(cr) -> {path: "viewed" \| "unviewed" \| "changed"}`, `set_viewed(cr, path, viewed)` | GitHub: GraphQL `PullRequest.files { path viewerViewedState }` (VIEWED / UNVIEWED / DISMISSED), `markFileAsViewed` / `unmarkFileAsViewed` (`pullRequestId` = `cr.node_id`); GitLab (`viewed_local`): `repo.viewed_store` (a `ViewedStore`: get / set of JSON), key `viewed:<kind>:<host>:<project>:<number>` → `{path: patch_hash(file)}`; a mark at another hash reads back as `changed` |
| `commit_suggestion(cr, thread, comment, index, message) -> new head sha` | not checked out: GitHub — the file at `head_sha` from the contents API (`GET repos/{head repo}/contents/{path}?ref=<head>`), `suggestion_at_head` + `suggestions.apply_to_text` (keeps line endings), `PUT …/contents/{path}` with the blob `sha` (GitHub refuses it when the file changed on the branch) and `branch`; a fork only with `maintainerCanModify` (or as its owner), else a clear error. GitLab — `PUT suggestions/:id/apply` (`commit_message`), then `get()` for the new head; the id and `applied` come from the diff note's `suggestions` (`Suggestion.host_id`). Outdated / old-side threads, closed change requests and applied suggestions are refused |

`position_from_diff(cr, file, end_line, start_line=None) -> DiffPosition` builds a position
from `DiffLine`s shown in a diff view (also removed lines, which the working tree lacks).

### Diff tabs (`services/forge/patch.py`, `core/patch_lines.py`)

A change request's diff shown as text (the UI's diff tab) is commentable row by row:

- `patch_text(files)` builds the text (per file `diff --git` / `---` / `+++` + the host's
  hunks, in order); `core.patch_lines.parse_patch_text(text) -> PatchMap` maps each row
  (0-based) to a `PatchLine(row, file, hunk, kind, old_line, new_line, text)` or None
  (headers, `\ No newline`, outside hunks). Hunks are read by the `@@` counts. `PatchLine
  .side` / `.line`: `-` → old, `+` and context → new (context keeps `old_line`).
  `PatchMap.files[i]` is `files[i]`. Test vectors: `tests/vectors/patch_lines/`.
- `PatchMap.selection(a, b) -> PatchRange(start, end)`: the first / last commentable row
  of the selection, each with its own side; `RangeError.code` `not_in_diff` /
  `crosses_hunks` / `crosses_files` (neither host accepts a range across hunks).
- `position_from_patch(cr, file, rng) -> DiffPosition` (via `position_from_diff`), with
  `cr`'s diff refs — the version the tab was read at. The hosts get:

  | | GitHub (REST / GraphQL) | GitLab (`position`) |
  |---|---|---|
  | removed row | `line` = old number, `side: LEFT` | `old_line` |
  | added row | `line` = new number, `side: RIGHT` | `new_line` |
  | context row | new number, `RIGHT` | `old_line` + `new_line` |
  | range | + `start_line` / `start_side` (`startLine` / `startSide`) of the first row | + `line_range {start, end}`: `line_code` from GitLab's counters, `type` `"old"` / `"new"` / null |

  `suggestion_allowed(rng)`: both ends on the new side (the UI refuses a ```` ```suggestion
  ```` body otherwise).
- `place_threads(pmap, files, threads, head_sha=, texts=) -> [PatchThread(thread, row,
  reason)]`: the row `PatchMap.find(file, side, line)` (the last line of a range; `line`,
  else `original_line`), kept only when this diff still shows the commented line: GitHub —
  the last line of `diff_hunk` equals the row's text (covers outdated threads and a diff
  older than the threads); GitLab — `position.head_sha == head_sha` (made on this
  version), else the commented line's text from `git show` (`texts`; new side at the
  position's head, old side at its base) must equal the row's; missing commit → not placed.
  `ForgeRepo.threads_in_patch(cr, pmap, files, threads)` does those git reads.

### Create

`create()` needs the branch on the remote. No upstream branch, or unpushed commits →
`BranchNotPushed` (`reason` `no_upstream` / `ahead`) — **decision**: we never push silently;
the UI asks ("Push and create?") and calls again with `push=True`, which runs
`git push --set-upstream <remote> <branch>` (or a plain push of the branch when it is
ahead) through the `GitRepo`, so it is in the git command log. The head is the branch's
upstream name on its remote; when that remote is another repository (a fork) the head is
`owner:branch` (GitHub) or the MR is created in the fork with `target_project_id` (GitLab).
GitHub: `POST repos/{o}/{r}/pulls` (+ `requested_reviewers` — `org/team` entries become team
reviewers — and `issues/{n}/labels`); GitLab: `POST projects/{id}/merge_requests` with
`reviewer_ids` (usernames resolved by `GET users?username=`) and `labels`. Reviewers / labels
that fail are `warnings`; the change request exists by then.

### GitLab checkout

Same project: `git fetch <remote> +refs/heads/B:refs/remotes/<remote>/B`, then `git switch B`
or `git switch --track -c B <remote>/B`. Fork MR: `git fetch <remote>
+refs/merge-requests/N/head:refs/remotes/<remote>/merge-requests/N` and a local branch `mr/N`
(fast-forwarded when it exists). All through `GitRepo.git(…, write=True)`.

### GitHub checkout of a WSL repository

`gh pr checkout` would run Git for Windows over `\\wsl.localhost` (slow, and not the
distribution's git config / keys / hooks), so for a repository under a WSL path
`GitHubRepo.checkout` uses `checkout_with_git` — plain git through the git service (inside
the distribution): same repository → `fetch <remote> +refs/heads/B:refs/remotes/<remote>/B`,
`switch --track -c B <remote>/B` (or `switch B` + `merge --ff-only`); fork →
`fetch <remote> +refs/pull/N/head:refs/remotes/<remote>/pr/N`, local branch named like the
head branch (`<owner>-<branch>` when an unrelated local branch has that name, like gh),
`branch.<b>.remote` = the fork's URL (protocol of our remote) and `branch.<b>.merge` =
`refs/heads/<head>`, so a push goes to the fork and `current()` finds the PR again
(`_remote_path` parses a URL in `branch.<b>.remote`). Everything else in GitHub support
is `gh api` without a working tree (cwd unused); remote detection reads `git remote -v`
through the git service, i.e. inside WSL.

### Reviews

| | GitHub | GitLab |
|---|---|---|
| single comment | REST `POST pulls/{n}/comments` (`commit_id`, `path`, `line`, `side`, `start_line`, `start_side`) | `POST …/discussions` with `position` |
| reply | REST `POST pulls/{n}/comments/{id}/replies`; pending: GraphQL `addPullRequestReviewThreadReply` with the review id | `POST …/discussions/{id}/notes`; pending: draft note `in_reply_to_discussion_id` |
| resolve | GraphQL `resolveReviewThread` / `unresolveReviewThread` | `PUT …/discussions/{id}` `{"resolved": bool}` |
| start review | `addPullRequestReview(pullRequestId, commitOID)` → PENDING | nothing (draft notes are the review) |
| review comment | `addPullRequestReviewThread(pullRequestReviewId, path, line, side, startLine, startSide, subjectType: LINE)` | `POST …/draft_notes` with `position` |
| submit | `submitPullRequestReview(event: APPROVE / REQUEST_CHANGES / COMMENT, body)`; without a pending review REST `POST pulls/{n}/reviews` | body as a draft note, `POST …/draft_notes/bulk_publish`, then `POST …/approve` for approve; **request changes** → warning (not in the REST API) |
| discard | `deletePullRequestReview` | `DELETE …/draft_notes/{id}` each |
| approve / unapprove | approve = submit APPROVE; unapprove → `ForgeUnsupported` | `POST …/approve` (`sha` guard; after a 401 / 409 re-sent without it, then the MR is read again and an approval on a newer head is revoked; an empty `head_sha` is first read from the MR) / `POST …/unapprove` |

GitLab positions: `position_type: "text"`, `base_sha` / `start_sha` / `head_sha` (from the
MR's `diff_refs`; a list item is upgraded with `get()` first), `old_path`, `new_path`,
`new_line` (added), `old_line` (removed) or both (context). Multi-line: `line_range: {start,
end}` with `line_code = sha1(path)_<old_pos>_<new_pos>` (GitLab's diff parser counters,
`core.review_lines.gitlab_positions`), `type` `"new"` / `"old"` / null and the lines.

Suggestions (`suggestions.py`): GitHub ```` ```suggestion ```` replaces the commented line or
range; GitLab ```` ```suggestion:-A+B ```` also A lines above and B below. Longer fences and
`~~~` work; an empty block deletes the lines; an unterminated block is not a suggestion.

## Line mapping

`core.review_lines.LineMap` maps 1-based lines A → B (`forward`) and B → A (`backward`)
from changed blocks (`diff_blocks` of two texts — the gutter's patience diff — or the hunks
of a diff). Unchanged lines move by the size changes before them (`exact=True`); a line inside
a changed block maps to the same offset in the replacement, or — when only removed — to the
line that now follows (`exact=False`, clamped to the last line).

- **Thread → editor** (`map_thread`): new side: from `cr.head_sha` (or, outdated, from the
  comment's `commit` with `original_line`) to the current text — the working-tree file, or
  `text` (an unsaved buffer). Needs `git show <commit>:<path>` locally: after `fetch` /
  `checkout`; otherwise `line=None` + `reason`. Old side: the line is located in the
  change request's diff (context line → its new line, exact; removed line → the line that
  follows, not exact), then mapped head → current. `exact=False` means "the commented line
  itself changed"; the UI can show the thread dimmed at the nearest line.
- **Editor → new comment** (`position_for`): current line → head line (`LineMap` head ↔
  current; a line changed locally → `NotInDiff("changed locally")`) → the PR diff line. GitHub
  accepts only lines inside the hunks (changed lines + ~3 context lines) and a range within
  one hunk (`NotInDiff` otherwise); GitLab also accepts unchanged lines outside the hunks
  (`in_diff=False`, both line numbers from the hunk offsets). Files not in the change request
  or deleted → `NotInDiff`. The head commit must be local.
- `suggestion_edit` = `map_thread` + the suggestion's range → `LineEdit` (`exact=False` if the
  thread is outdated or the lines moved inexactly — confirm before applying).

## Review requests waiting for me (`services/forge/reviews.py`)

The review inbox answers "which pull / merge requests wait for **my** review" across every
repository — one query per host, not per repository. `ReviewInbox(gh, glab, settings)` uses
the service's two `ForgeCli`s; the UI (`ui/forge/inbox.py`) owns one per app.

**Definition**: open, I am a requested reviewer, and I have no current review / approval;
a re-request counts as waiting again.

| | GitHub (`github_waiting`) | GitLab (`gitlab_waiting`, `gitlab_is_waiting`) |
|---|---|---|
| candidates | one GraphQL search `ForgeReviewInbox` per host: `is:pr is:open review-requested:@me archived:false sort:updated-desc` (`forge.review_team_requests: false` → `user-review-requested:@me`), 50 per page, up to 4 pages, with the viewer, `headRefOid`, `reviewRequests` (users / teams) and `latestReviews` (author, state, `commit.oid`) | `GET merge_requests?scope=all&state=opened&reviewer_username=<me>&per_page=100&order_by=updated_at&sort=desc` (one page) |
| waiting | **personally requested** → waiting (GitHub drops a personal request when the reviewer submits a review and adds it back on a re-request, so one that is there is current — also a re-request without new commits); **only a team** requested → waiting unless my latest review with state APPROVED / CHANGES_REQUESTED / COMMENTED is at `headRefOid` (PENDING = not submitted, DISMISSED = no longer counts); nothing requested on the live node (search index lag) → not waiting | my reviewer `state` from `…/:iid/reviewers` (GitLab 16+): `unreviewed` / `review_started` / `unapproved` → waiting (a re-request sets `unreviewed`, even after an approval); `reviewed` / `requested_changes` → done; `approved` → done while `…/:iid/approvals` lists me in `approved_by`, waiting when a push reset it; no state (older GitLab, `…/reviewers` 404 → not asked again) → waiting unless approved |
| conditional | none: the search sends no `ETag` (`Cache-Control: no-cache`, checked with gh 2.98) and GraphQL is a POST; the interval is the limit (cost 1 point per poll; the search API itself allows 30 / min) | every GET with `If-None-Match` (`api_conditional`); the per-merge-request GETs only when its `(updated_at, sha)` changed — a review, an approval, a re-request and a push add a system note, which touches `updated_at` — or every `GITLAB_REVALIDATE` (30 min) as a safety net; `…/approvals` only when the state does not decide (`gitlab_needs_approvals`); 4 in parallel per host |

Measured on a real gitlab.com account (glab 1.126 inside WSL, GitLab 19.7): 36 merge
requests listing me as a reviewer, states only `unreviewed` / `approved` (20 / 16), every
`approved` one also in `approved_by`; the first poll ≈ 17 s (each call through `wsl.exe`),
an unchanged inbox one 304 per poll.

**Hosts** (`_discover`): `logged_in_hosts()` of the Windows CLIs and, for each WSL
distribution among `set_roots(...)` (the UI passes the known repositories' roots) whose
`forge.<tool>_wsl_mode` is `"inside"`, the distribution's CLI (`cli.at(root)`); the same
(tool, host) twice → the first (Windows). A missing CLI (`ForgeToolNotFound`) or a host that
is not logged in is not polled; `InboxSnapshot.hint` says why (quietly — the UI never shows
a dialog for it). With no host at all nothing runs again until `rediscover()` (settings
change, a repository's forge opened — maybe after a login —, a manual refresh); with hosts,
the logins are read again every `REDISCOVER` (30 min) and after an auth error.

**Timing**: `poll_interval(forge.review_poll_seconds)` — `None` for 0 (off), else at least
`REVIEW_POLL_MIN` (60 s); default 300. The caller (UI) schedules `poll()`; a host that
succeeded is skipped until 90 % of the interval passed (so extra `poll()`s do not hammer
it; `poll(force=True)` ignores this and every back-off). A failure keeps the host's last
items and backs off `backoff_delay(interval, failures, retry_after)` =
`interval * 2**failures`, at most `MAX_BACKOFF` (1 h, or the interval when longer), at least
`Retry-After`. `is_network_error` (timeouts, "error connecting to", "dial tcp" …) marks it
`offline` — offline thus pauses polling by backing off; `SourceStatus` carries `ok`,
`error` (`rate limited` / `offline` / the summary), `retry_in`, `count`.

**Result**: `InboxSnapshot(items, sources, hint, polled_at)`; `items` are `WaitingReview`
(provider, host, repo path, number, title, url, author, draft, updated, head_sha, reason —
`requested` / `re-requested` / `team <slug>` / `approval reset` —, project_id), newest update
first, deduplicated by `key`; `for_repo(provider, host, path)` (case-insensitive, `:443`
ignored), `new_items(previous, current)` (none without a previous snapshot),
`merge_items(rows, waiting, add_missing=…)` (the pane's order), `describe(snapshot)` (one
line per host).

## Testing with the fakes

`tests/fake_forge.py` is a **standard-library-only script**: `python -I fake.py
<state.json> <args…>` behaves like `gh` / `glab` for the commands we use, answering from a
scripted state file and appending every call (argv, stdin, parsed body / GraphQL variables,
cwd, selected env vars) to a JSON-lines file — under a lock file, because the editor runs
many fake processes at once and appends are not atomic on Windows (unlocked, records of
concurrent calls overwrote or garbled each other, and a test waited in vain for a call that
was made). `FakeForgeCli` writes the state and reads the calls (complete lines only):

```python
fake = FakeForgeCli(tmp_path, "gh").login("github.com", "alice")
fake.graphql("ForgePullRequest", {"repository": {"pullRequest": pr_node(7)}}, vars={"number": 7})
fake.rest("GET", "repos/acme/widgets/pulls/7/files?per_page=100", None, pages=[[rest_file()]])
fake.rest("POST", "repos/acme/widgets/pulls", {"message": "Validation Failed"}, status=422)
fake.command(["pr", "checkout"], git=[["switch", "-c", "review-7"]])   # runs git in cwd
service = ForgeService(gh_argv=fake.argv, glab_argv=glab_fake.argv)
...
fake.calls("graphql ForgeSubmitReview")[0]["vars"]["event"] == "APPROVE"
```

Routing: `api graphql` → `"graphql <OperationName>"` (+ optional `vars` subset); `api <ep>` →
`"<METHOD> <endpoint>"` (endpoint with its query string; `*` wildcards; optional `body`
subset); newest route first; a route's responses are consumed in order (the last repeats).
Responses: `status` (≥ 400 → JSON body on stdout, `<tool>: <message> (HTTP n)` on stderr,
exit 1 — like the real CLIs), `json`, `pages` (for `--paginate`), `sleep`, `stderr`, `rc`,
`text`, `headers` and `etag` (`rest(…, etag=…, headers=…)`): with `api --include` the
status line and headers come first; a request whose `If-None-Match` equals `etag` gets
`304` (headers only, `<tool>: HTTP 304`, exit 1). Unknown `api` routes answer 404 with `fake: no route for …` in the message.
`auth status` (gh: `--json hosts` and text; glab: text) and `--version` are built in from
`login()` / `logout()`. Builders shaped like the real APIs: `pr_node`, `thread_node`,
`review_comment_node`, `check_run`, `status_context`, `rest_file`, `rest_comment`, `gl_mr`,
`gl_job`, `gl_note` (with `suggestions`), `gl_suggestion`, `gl_position`, `gl_discussion`,
`gl_diff`, `gl_draft_note`, `gl_user`; for the diff view `viewed_files` (the
`ForgeViewedFiles` answer), `rest_contents` (a contents API file), `pr_node(maintainer_can_modify=…)`;
for the review inbox `inbox_pr_node` / `inbox_search` (the `ForgeReviewInbox` answer),
`gl_reviewer` (`…/reviewers` entry, `state=None` = older GitLab), `gl_approvals`.
`tests/services/forge/fixtures/gh_*.json` are anonymised captures of real `gh` output
(read-only calls on a public repository) used by the parser tests.

The tests (`tests/services/forge/`, `tests/core/test_review_lines.py`) cover detection,
auth, env, stdin bodies, paging, error mapping, timeout / cancel, the command log, every
operation's request on both providers, multi-line positions and `line_code`, pending reviews
with each verdict, GitLab draft notes, suggestions, and line mapping against real temporary
repositories (worktree edits, unsaved buffers, outdated threads, old side, missing commits).
`test_forge_integration.py` (marker `forge_integration`) runs read-only against the real `gh`
when it is installed and logged in (auth status, listing PRs of the project repository).
**Tests never write to a real repository on GitHub / GitLab.**

## Verified only against the real hosts

- Read-only with the real `gh` 2.98: auth status JSON; every GitHub query (list,
  search filters with `@me`, view with checks / reviews / review requests, branch lookup,
  threads incl. outdated ones, pending review, files, conversation comments, default branch)
  against a public repository; mutation documents and input types validated by the GitHub
  schema without executing them (introspection + documents sent without their required
  variables, which GitHub rejects before running anything).
- Not verified yet (manual click test): the diff view's calls — GitHub `ForgeViewedFiles`,
  `markFileAsViewed` / `unmarkFileAsViewed`, the contents API commit of a suggestion (own
  branch and a fork with maintainer edits); GitLab `suggestions/:id/apply` and the notes'
  `suggestions` field. GitHub mutations on a real PR (single / range
  comments, replies — REST replies while a pending review exists —, resolve, pending review
  submit with each verdict, draft ↔ ready, create, checkout, merge). **All of GitLab** (`glab`
  is not installed here): auth status text, `--input -` + Content-Type with `glab api`,
  list scopes, diff refs, `diffs` vs `changes`, discussions and positions (`line_range`,
  `line_code`, `type` for context lines), draft notes + `bulk_publish`, approve / unapprove,
  `Draft:` titles, fork MRs and `refs/merge-requests/N/head` checkout.

## UI side (`ui/forge/`)

| Module | Role |
|---|---|
| `ui/forge/hub.py` | `ForgeHub` = `Application.forge`: one `ForgeService` (created on first use, `log=app.git.runner.log`), one `ForgeState` per git repository (keyed like the git hub's `RepoState`) |
| `ui/forge/bridge.py` | `ForgeBridge` = `MainFrame.forge`: follows the window's repository (tick), status bar, the pane and Problems entries; the rest is in mixins over `ForgeHost`. `ThreadItem`, `PatchTab`, `ReviewDoc` are re-exported |
| `ui/forge/host.py` | `ForgeHost`: fields, the per-view records (`ThreadItem`, `PatchTab`, `ReviewDoc`), constants, cross-part method declarations (type-check only) |
| `ui/forge/threads.py` | `ThreadsMixin`: review threads in the editor and in diff tabs (mapping, bubbles, menus, next thread) |
| `ui/forge/comments.py` | `CommentsMixin`: replies, resolve, edit / delete, suggestions, new comments, pending reviews (`_post_with_review` is the one "ask, start a review if wanted, post" path) |
| `ui/forge/patches.py` | `PatchesMixin`: diff tabs of a change request (open, refresh, jump to a thread) |
| `ui/forge/requests.py` | `RequestsMixin`: open in browser, refresh, draft, checkout, merge, create |

The hub's reload (`ForgeState.reload`, a `core.hub_ops.ReloadGate`) and `run()` share their skeleton with the git hub.
| `ui/forge/pane.py` | `ReviewPane` (AUI pane `review`, right of the minimap, layer 1; caption by provider) |
| `ui/forge/decor.py` | Scintilla painting: bubble marker, anchors, annotations with extended styles |
| `ui/forge/dialogs.py` | every modal question (comment box, text, submit, create, merge, confirm) + `open_url`; tests monkeypatch the module |
| `ui/forge/model.py` | pure: status text, error → `Problem`, annotation text + styles, details HTML, comment line ranges, default titles |
| `ui/forge/inbox.py` | review requests waiting for me: `InboxController` = `ForgeHub.inbox` (the app's poll), `InboxView` = `ForgeBridge.inbox` (the window's counter, waiting rows, quick panel) |
| `ui/commands/forge_cmds.py` | the `forge.*` commands (menu **Code Review**) |

**Startup.** Nothing at startup: `main_frame` imports only `bridge` / `pane` (and the app
`hub`), which reach `model`, `dialogs` and `decor` through `ui.forge.LazyModule` (imported
on first attribute access; tests still patch the real modules). The bridge's first tick
runs 1.5 s after the window opens; the service is imported then.

**ForgeState** (per repository): `repo` (`ForgeRepo` or None), `status` (`idle` →
`opening` → `ok` | `disabled` | `no_remote` | `tool_missing` | `not_logged_in` | `error`)
with `problem` (`model.Problem(status, message, hint)` from `classify_error`; the hint is
the service's: install / `gh auth login --hostname H`), the **current branch's** change
request (`current`), its `threads`, the viewer's `pending` review, the changed paths
(`files`, new and old), `branch_key` (git `(head, oid)` it was loaded for), `version`
(grows when any of it changed), `busy` (operation label), `error` (the last refresh failed;
older data kept). `ForgeHub.load(fs)`: `open(check_auth=False)` + `auth_status()` (never
cached, so a new login is noticed) → `current()` → `threads` → `pending_review` → `files`,
all in one coroutine; concurrent calls coalesce. `ForgeHub.run(fs, coro, label=…,
on_done=…, reload=True)` runs an operation and reloads afterwards; errors go to `report`
(status bar with the hint; an auth error resets the state to `not_logged_in`). Listeners
(`hub.listeners`) are called on the GUI thread.

**Bridge tick** (1 s): `sync_repo()` follows `git.project_state or git.current_state()`;
an `idle` state is loaded when `forge.status_bar` is on or the pane is shown; an `ok` state
is reloaded when the git branch key changed (checkout, commit, pull) and every
`forge.refresh_seconds` while `frame.IsActive()` (an `error` state — e.g. offline when the
project opened — is retried at the same interval). Window activation reloads when the
interval passed. Commands use `need_repo()` (retries a failed state — the CLI may be
installed by now), `need_current()` (the checked-out branch's change request; open ones only
for comments) or `target()` (the pane's selection when the pane is shown, else the current
one).

**Threads in the editor.** `update_view(view)` runs for the active view (page change, file
opened) and for views already decorated whenever the state changed: when
`forge.threads_in_editor` is not `"off"` and the file (repository-relative) is in
`fs.files`, every thread of that path is mapped with `map_thread(cr, t,
text=view.GetText())` on the loop (the *buffer*, so unsaved edits count); typing during the
mapping maps again. Results become `ThreadItem`s with an **anchor** marker (24,
`STC_MARK_EMPTY`, in no margin) per thread with a line — Scintilla moves markers with the
text, so `MarkerLineFromHandle` is the thread's line after edits, without remapping.
`paint(doc)` groups the visible items (resolved ones only with `show_resolved()`) by anchor
line and builds one annotation per line (`model.thread_lines` → `model.annotation` = text +
a styles string, one style byte per UTF-8 byte, lines padded to one width) plus the bubble
marker (23) in `MARGIN_SYMBOLS` (widened to `decor.margin_width` — 14 px at the normal
zoom — when narrower, restored afterwards; made sensitive — a click on a line without a
thread still selects the line). Scintilla does not scale marker images, so
`EVT_STC_ZOOM` re-renders the bubble at the new text height (`decor.define_marker`) and
the widened margin follows the zoom both ways.
`ReviewDoc.key = (repository, version, number)` avoids remapping when nothing changed;
`remap(view)` forces it (after Apply Suggestion).

Annotation styles are **extended styles** (`ReleaseAllExtendedStyles` +
`AllocateExtendedStyles(8)` + `AnnotationSetStyleOffset(base)`), relative numbers 1–5
(`S_HEAD`, `S_BODY`, `S_DIM`, `S_CODE` for suggestion blocks, `S_NOTE`) — never 0: wx passes
the styles string as a C string. `StyleClearAll` resets them, so `reconfigured(view)`
defines them again. Annotations live in the document (the minimap shares it but keeps them
hidden — `AnnotationSetVisible` is per view); git blame uses the *EOL* annotations, so both
coexist. The view's `SetModEventMask` keeps annotation changes out of `EVT_STC_MODIFIED`.

**Apply suggestion**: `suggestion_edit(cr, thread, comment, text=buffer)` → `LineEdit`;
`exact=False` → `dialogs.confirm`; the buffer must not have changed meanwhile
(`change_counter`); `apply_edit` replaces lines `start..end` with the buffer's EOL inside
`view.undo_group()` (one undo step; a last line without a line end keeps having none).

**New comments**: `model.comment_lines(anchor, caret)` (a selection ending at column 0
leaves that line out) → `position_for(cr, rel, line, start_line=…, text=buffer)` +
`pending_review` → `dialogs.ask_comment` (*Add Single Comment* / *Start a Review* / *Add to
Review (n pending)*) → `add_comment(…, review=pending or start_review())`. `NotInDiff` →
`show_error("Cannot comment on line N: <reason>")`. Replies work the same way.

**Diff tabs** (`show_patch(cr, f, threads=…)`, the pane's *diff* link with the pane's
threads): `git.open_text_tab` + a `PatchTab(view, fs, cr, files, pmap, threads, …)` in
`bridge.patches` (by `id(view)`; the same file of the same change request again → that tab,
re-filled when the head differs). `cr` is the version the files were read at. Threads:
`fs.threads` when it is the checked-out one (`is_current`), else the tab's own copy, read
with `repo.threads(cr)` and again whenever `fs.last_load` moved past `tab.loaded_at`
(every state reload, also after each operation). `update_view` → `_update_patch_view`:
`repo.threads_in_patch` on the loop → `ThreadItem`s with `ThreadLocation(line=row+1)` and
anchors — `paint`, `visible`, `threads_at`, the bubble menu and `item_at_caret` work as in a
file tab. The symbols margin stays visible and sensitive in a diff tab: a click on a
commentable row without a thread → `margin_comment` (that row, or the selection it lies
in); with threads the bubble menu adds *New Comment on This Line…*. `thread_context(view)`
gives the commands (reply / resolve / edit / delete) the tab's change request.
`add_comment` → `_comment_in_patch`: `model.comment_lines` → `pmap.selection` (`RangeError`
→ status bar) → `position_from_patch`; then on the loop `get(number)` (+ `pending_review`
for the checked-out one); a different `head_sha` → `dialogs.confirm` → `refresh_patch`
(get + files, `_set_patch` re-fills the read-only text keeping the scroll position) and
nothing is posted; else `dialogs.ask_comment(…, allow_review=is_current, suggestions=
suggestion_allowed(rng))` and a body with a suggestion on the old side is refused.
*Apply Suggestion* in a diff tab: checked-out change request and new-side threads only →
opens the working-tree file and runs the file tab's `apply_suggestion` there.
`forge.refresh` also runs `refresh_patch` for every diff tab of the window's repository;
`next_thread` in a diff tab cycles its rows.

**The diff view** (0.6.0): *Files changed* → *diff* in the pane calls
`ForgeBridge.show_diff`, which opens the file in a diff tab (`ui/diffview/review.py`:
threads on rows, comments, suggestions, the review bar, *Viewed* — see
[diffview.md](diffview.md), "Review"); `show_patch` (above) stays as *Diff: Show as Text*
and the fallback without the diff view. **Code Review: Refresh** refreshes those tabs too.

**Create**: `default_branch` + `head_message` + remote branches → `dialogs.ask_create`
(defaults: the last commit's subject / body) → `create(…, push=False)`; `BranchNotPushed` →
`dialogs.confirm("… Push it and create?")` → `create(…, push=True)` (the push goes through
the `GitRepo`, so it is in the command log). Success: the git status refreshes, the pane
shows and selects it (`select_number(reload=True)` reloads the list when it is not in it),
`dialogs.confirm` offers the browser.

**Pane**: built on first show (`wx.html` imported then). `state_changed()` (from the
bridge) resets the list when the repository changes and refreshes the details when the
selected one is the current branch's and the state version changed. The list is
`shown_rows()`: the current branch's first (●, bold), then the ones waiting for my review
(◆, bold; `reviews.merge_items` — with the *Open* / *Review requested* filters also those
the page lacks, as minimal `WaitingReview.change_request()` rows), then the page; *Load
more* uses the page cursor. The filter `"waiting"` (`model.PaneFilter`, not a service
filter) shows the inbox's ones of this repository without a request; `inbox_changed()`
refreshes rows and caption when the inbox has a new answer.

`load_list()` is stale-while-revalidate: the last answer per `(fs.key, filter)` is kept in
memory (`_cache`, 32 entries) and shown at once when the filter is chosen again, while the
request runs (`model.list_note` → *Updating…*; without one the list is empty, *Loading…*).
Only the answer of the latest request is shown (`_list_gen`); a late answer still updates
its own filter's cache entry unless a newer one is there. A failure empties the rows (and
drops the cache entry), sets `list_error` / `list_loaded = False`, shows the reason in the
note line with **Retry** (`retry_list()`), and `sync()` does not retry by itself. One filter
switch = **one** list request (first page only; no per-row requests); GitLab's is
conditional (`GitLabRepo` keeps `(ETag, page)` per list endpoint → `If-None-Match`, `304` =
the kept page). Inside WSL every request costs a `wsl.exe` start (0.3–1 s).

**Loading feedback.** `model.LoadTracker` (wx-free; `ReviewPane.loads`) holds which
request's details load and which filter's list loads, each with a token: a stale completion
(another row was clicked, a newer filter) never clears a newer load's state. The row loading
shows `model.spinner_text` in its first column (braille frames, so the theme colours apply);
a list with no rows of its own yet shows a *Loading…* placeholder row (item data
`PLACEHOLDER`). One `wx.Timer` advances the frame and runs only while a row spins and the
pane is visible.

Details = `get`, then `threads` + `comments` + `files` + the description rendered with
`core.markdown.render(…, RenderOptions(untrusted=True))` (worker thread: anyone who can
open a pull request writes it — no raw HTML, no image loads, links only http / https /
mailto) **side by side** (`provider.together`, a TaskGroup that
re-raises the first error as is; GitLab's `threads` and `comments` share one running
`…/discussions` request) → `model.details_html` (editor actions are
`model.action_href(nonce, …)` = `u3k:<nonce>:thread:<i>:open|reply|resolve`,
`u3k:<nonce>:comment:<i>:edit|delete`, `u3k:<nonce>:general`; `ReviewPane.nonce` is random
per pane and `click_link` follows only links with it; other links →
`dialogs.open_url` only when `core.external_urls.is_external_url`, else refused + logged). The caption follows the provider and the waiting count
(`model.pane_title(kind, waiting)` → `Pull Requests (2 to review)`; `update_caption`,
applied again after layout changes because perspectives store captions).

**Status bar**: `MainFrame.set_review_status(text)` appends `model.status_text(…)` to the
git field (`branch  ·  #12 …`), widening it to the text (max 520 px); a click on the field
with a review text opens a menu (show in the pane / browser / switch branch).

**Review inbox** (`ui/forge/inbox.py`). `InboxController` (one per app, `hub.inbox`):
`start()` on a window's first forge tick (1.5 s after it opened) schedules the first poll
`FIRST_DELAY` (5 s) later — nothing at startup —, then every `poll_interval(...)` through
`dispatcher.call_later`; each poll is `run_async(runtime, dispatcher, core.poll(...))`, so
the result arrives on the GUI thread; one poll at a time (`poll()` while one runs queues one,
keeping `force`). It knows the repositories' roots from `hub.states` (WSL distributions).
Paused (no timer, snapshot cleared) while `forge.enabled` is off, git is disabled or
`forge.review_poll_seconds` is 0; `settings_changed()` passes the settings on and restarts
after 1 s; `logged_in()` (a repository's forge opened) re-reads the logins when no host was
found; `use_cli` drops the core. `announce(new_items(...))` follows `forge.review_notify`:
`"status"` → `frame.set_status_action(text, view.pick)` in the active window, `"desktop"` →
also `show_desktop_notice` (`wx.adv.NotificationMessage`; tests monkeypatch it). Listeners
run on the GUI thread.

`InboxView` (one per window, `bridge.inbox`): a status field `reviews` (`StatusField`,
order 50, 110 px, `collapse_when_empty` — no room at 0; text `N to review`, all
repositories; its menu: `forge.show_waiting_reviews` when this repository has some,
`forge.pick_waiting_review`, `forge.refresh_review_requests`), `waiting_here()` (the
snapshot's items of the window's `RepoRef`), `pick()` (quick panel, newest first; one of
this repository → `bridge.show_in_pane(number)`, another → `dialogs.open_url`),
`show_here()` (`bridge.show_waiting()`: the pane with the `"waiting"` filter), `refresh()`
(`poll(force=True)`).

**Tests** (`tests/ui/test_forge_ui.py`): real temporary repositories (base / feature
commits, `origin` on github.com / gitlab.com with a local bare push URL) + the fake gh /
glab via `app.forge.use_cli(gh_argv=fake.argv, …)`; `tests/ui/conftest.py` points every
other GUI test at a CLI that fails at once (`NO_FORGE_CLI`), so no test reaches the real gh
/ glab. **The review inbox polls both CLIs whatever the repository's host**: a test that
scripts only one passes `NO_FORGE_CLI` for the other (`start()` does) — `use_cli(…=None)`
means the real CLI on PATH.

### Approval state and Problems entries

* `ChangeRequest.viewer_can_approve` / `viewer_has_approved` / `viewer_is_author` (None =
  unknown). GitLab: `user_can_approve` / `user_has_approved` of `GET …/approvals` + the cached
  viewer login (only `get`, not list entries). GitHub: `viewerDidAuthor` (-> cannot approve)
  and `viewerLatestReview` in `ForgePRCore`. `services/forge/approval.py:approval_blocker` is
  the single pure decision: the Submit Review dialog disables Approve with it, and
  `GitLabRepo.approve` uses it to name the reason of a refusal.
* Failed user operations: `ForgeHub.run(…, what=, cr=)` / `ForgeHub.report` add an entry to
  `hub.problems` (`ui/forge/problems.py`, rules in `core/review_problems.py`: one entry per
  (repo, operation, change request), cap 50, one "cannot load" per repo). Each window's
  Problems pane lists its own store (`hub.problems.window_store`, `ProblemsPane.add_store`)
  with only the entries of the repository the window shows (`RepoViewers`; `follow` on every
  repository switch, `release` on close); entries of a repository nobody shows any more are
  cleared, and `show_problem` ignores another repository's entry. Rows are `forge-review:<id>`
  pseudo URIs handled through `ProblemsPane.add_pseudo` (`ForgeBridge.show_problem`).
  `ForgeBridge.refresh` sets `hub.refresh_requested`; the next good load clears the repo's
  operation entries.

## Gaps / later

- GitLab "request changes" has no REST call: `submit_review` publishes the draft notes,
  then runs the GraphQL mutation `mergeRequestRequestChanges` (GitLab 16.9+). A refusal or
  a server without the mutation is a warning; the comments are published either way. GitLab
  reviewer states (reviewed / requested changes) are read only by the review inbox, not
  shown in the pane.
- GitHub "un-approve" does not exist (dismissing needs admin rights).
- File-level comments (GitHub `subjectType: FILE`, GitLab image notes) are read (`line=None`)
  but cannot be created.
- More than 100 comments in one GitHub thread: only the first 100 are read.
- SSH host aliases are not resolved; forks are detected from the branch's remote (pass
  `remote=` to choose).
- No webhooks / push updates: the UI polls (`forge.refresh_seconds`; the review inbox
  `forge.review_poll_seconds`). The inbox reads one GitLab page (100 merge requests) and up
  to 200 GitHub pull requests per host; GitHub search has no conditional requests.
- Review inbox: the first poll after a start announces nothing (no "seen" state is kept
  across restarts).
- UI: threads are shown in file tabs only for the checked-out branch's change request
  (other ones: in the pane and in their diff tabs); file-level comments are listed in the
  pane only. Diff tabs of a change request that is not checked out post single comments
  only (no pending review: **Submit Review** works on the checked-out one). The diff tab
  shows one file (the pane's *diff* link); `core.patch_lines` and `PatchTab` already handle
  several.
