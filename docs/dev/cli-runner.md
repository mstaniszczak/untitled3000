# CliRunner: one way to run git, gh / glab and docker

`services/cli.py` (no wx) runs a command-line program to completion. The three tool
wrappers — `services/git/runner.py` (`GitRunner`), `services/forge/runner.py`
(`ForgeCli`) and `services/docker/cli.py` (`DockerCli.run`) — build the argv, the
environment and the `wsl.exe` wrapping themselves and hand a ready `Launch` to
`CliRunner.run`. A bug in timeouts, killing or logging is fixed once, there.

## What `CliRunner` owns

- the process (`services/process.py`: no console window, job object, the **whole tree**
  killed on timeout, cancellation or an early exit);
- `timeout` (None = unlimited), `input` on stdin (closed afterwards), `max_output` (stdout
  cut, the program stopped, `CliResult.cut`), a custom `communicate` hook (git's
  `--progress` parsing of stderr);
- `stream(launch)`: an async generator of stdout chunks while the program runs (git's long
  `log`); same process and log rules, no timeout, a non-zero exit at the end raises `CliExit`,
  closing the generator or cancelling the consumer kills the tree (record `cancelled`);
- the command log (`CommandLog`, `log=None` = nothing recorded): a record at the start and
  one at the end with state `ok` / `failed` / `timeout` / `cancelled`, the stderr tail and
  the exit code; a `launch.wsl` run that `wsl_failure` explains is recorded as `failed`
  with that reason;
- credentials never reach the log: `redact` / `redact_argv` replace `scheme://user:pw@`,
  `--token x`, `password=…`, `Authorization: …` headers and well-known token prefixes
  (`ghp_`, `github_pat_`, `glpat-`) with `***` in the logged argv, display and stderr (not
  in what is run);
- typed failures: `CliTimeout`, `CliNotFound` (`FileNotFoundError`), `CliStartError` (other
  `OSError`) — each caller maps them to its own error.

## What stays with the callers (intentional differences)

| | git | gh / glab | docker |
|---|---|---|---|
| environment | editor's minus repository variables, prompts / pager / editor off, `LC_ALL=C`, trust overrides | editor's minus `GH_REPO` …, prompts / colours / notifiers off, git trust overrides | editor's plus `env` (inherit when empty) |
| WSL | distribution's git, falls back to Git for Windows (retried after 60 s when WSL itself failed) | distribution's CLI, falls back for good | `wsl.exe` always for a WSL project, no fall-back |
| log | yes (shared with forge) | yes (the same list) | none |
| retries | lock files on write commands | none | none |
| errors | `GitError` / `GitTimeout` / `GitNotFound` | `ForgeError` subclasses / `ForgeTimeout` / `ForgeToolNotFound` | `DockerError` with a one-line reason |
| default timeout | 120 s (network 900 s) | 60 s (network 600 s) | 30 s (detect 15 s) |

Not on the runner: `DockerCli.stream` / `stream_bytes` (long-running line / byte streams,
killed when the `async for` ends) — they use `process.running` directly.

## Redaction trade-offs (log only)

Redaction is a best-effort filter for what the log shows, not a security boundary: an
unusual secret format passes, and a value after `token:` / `password=` is hidden even when
it is only a word. Each logged argument is cut at 4096 characters and only the last 4000
characters of stderr are searched, so the patterns stay linear on huge input. `-t` is not
treated as a token option (it is `--title` / `--tags`).
