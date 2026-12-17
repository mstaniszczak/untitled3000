# Docker support

User guide: [Docker](../user/docker.md). Design: ARCHITECTURE §9c. Everything goes through
the `docker` / `docker compose` **CLI** on the AsyncRuntime — no Docker SDK, no socket API —
the same model as git / gh / glab: one subprocess model, no new dependency, and it behaves
the same against Docker Desktop, a WSL2 engine and a remote context.

```
core/docker.py                the seam (pure): compose config / ps / events parsing, project.json
                              "docker", where the CLI runs (DockerPlace), ContainerMapper
services/docker/cli.py        the seam (no wx): DockerCli — detect, run, compose, stream, stream_bytes,
                              config, ps; configured_cli() builds one from settings + project.json
core/docker_pane.py           the pane's pure logic: rows, operations, explanations, back-off, logs
core/terminal_profiles.py     the compose profile kind: ComposeLaunch, compose_command, compose_workdir
core/syntax.py, ui/editor/lexers.py   Dockerfile syntax (bash lexer + instruction keywords)
ui/docker/subsystem.py        the window subsystem (pane, context keys, workspace hooks, menu, resolver)
ui/docker/controller.py       DockerController — frame.ext.get("docker"): per-project state, streams
ui/docker/pane.py             DockerPane: header, tool row, explanation, services list, Output / log tabs
ui/docker/commands.py         docker.* commands
core/docker_debug.py, services/docker/debug.py, ui/docker_debug/   debugging in a container
                              (see "Debugging in a container" below)
services/docker/sitepackages.py, ui/docker_packages/   container packages for the LSP (see below)
tests/fake_docker.py          the fake docker CLI every automated test uses
tests/fixtures/docker_sample/ our own sample project (Django: web + worker, code bind-mounted at /app)
```

## The seam (`core/docker.py`, `services/docker/cli.py`)

Shared by the pane, debugging and the language-server work; extend it additively, with tests.

- **Where docker runs** — `docker_place(root)`: on the host for Windows / Linux / macOS
  projects, inside the distribution for `\\wsl.localhost\<distro>\…` (`wsl.exe -d <distro>
  --cd <linux cwd> docker …`, via `core/wsl.wsl_command`) so relative paths, contexts and the
  `docker` group are the distribution's. `docker_argv(place, args, docker=…)`; the host
  command prefix is injectable (`[python, fake_docker.py, state]` in tests), inside WSL it is
  always the distribution's `docker`.
- **`configured_cli(root, docker_path=…, project=raw, docker=…)`** — the one way every
  feature builds its CLI: the setting `docker.docker_path` (`docker_command(path)`; host
  projects only) and the project.json `"docker"` compose files / profiles; an explicit
  `docker` command prefix (the fake in tests) wins.
- **`DockerCli(root, docker=…, options=ComposeOptions(…))`** —
  `DockerCli.for_project(root, project_docker(raw), docker=…)` applies `.untitled/project.json`
  `"docker"` through `compose_options`; `compose_args(*args)` = `compose [-f …]
  [--project-directory …] [--env-file …] [-p …] [--profile …] <args>`;
  `with_compose_files(files)` (the debug override) keeps every other option;
  `project_cli(root, docker=…)` reads project.json fresh (in a thread) — debugging and the
  container packages use it when the pane has not checked the project yet;
  `run` / `compose` (to completion, `DockerError` with the CLI's first line);
  `detect()` → `DockerInfo(cli, engine, client/server/compose versions, problem)` (never
  raises: `version --format json` + `compose version --short`);
  `config()` → `ComposeProject`, `ps()` → `[ContainerState]`;
  `stream(args, merge_stderr=False, check=False)` → batches of lines of a long-running
  command; leaving the `async for` or cancelling the task kills the process tree (job object
  / process group); `merge_stderr` because compose prints the progress of `up`, `build`,
  `pull`, `stop` on stderr; `check` raises `DockerError(returncode=…)` on a non-zero exit;
  a missing CLI is a `DockerError` too.
- **Parsing** — `parse_compose_config` (bind mounts, ports, working_dir, build),
  `parse_ps` (one JSON object per line in Compose ≥ 2.21, an array before),
  `parse_event` (`compose events --json`: `{"action", "attributes": {"name", …}, "id",
  "service", "time", "type"}` measured on v2.39; `health_status: healthy` actions;
  `ComposeEvent.changes_state` = a container event after which `ps` may differ).
- **Paths** — `ContainerMapper.for_service(service, place)`: editor path ↔ container path
  from the bind mounts, composed with the WSL `PathMapper` (UNC → Linux → container);
  identity for Windows / Linux / macOS (`/Users/…` bind sources). `to_container`,
  `to_editor`, `path_mappings()` (debugpy). `to_editor`, like every container → editor
  join (`docker_packages.local_path`, `plugin_backend.BackendPaths.to_local`,
  `mpy_paths.DevicePathMapper.to_local`), goes through `core.paths.safe_join`: a name that
  Windows reads as another place (`\\evil\share\x.py`, `C:x`, `con.py`) or a `..` gives
  `None` instead of a path outside the mount.
- **project.json** — `project_docker(raw)` → `ProjectDocker(service, compose_files,
  profiles, test_command, project_directory, env_files, project_name)` (paths as written;
  `PROJECT_DOCKER_KEYS` lists the keys for the template and the docs);
  `compose_options(cfg, place)` → `ComposeOptions` with every path absolute **as the CLI
  sees it** (`cli_path`: relative to the project — it may leave it —, absolute, `~/…`; for a
  WSL project UNC paths of the same distribution and `C:\…` become Linux paths, `~` is
  `wsl_home(project)` = `/home/<user>` / `/root`, never a `$HOME` query) plus readable
  `problems`; `editor_path` maps back for existence checks;
  `compose_file_present(root, cfg, environ)` (configured files — also outside the project —,
  `COMPOSE_FILE` for host projects, else `find_compose_file`); `missing_compose_files` for
  the pane's explanation. The mapping still comes from the bind mounts of `compose config`,
  so a compose file in a sibling deployment folder that mounts the code folder maps the
  project like a local one (fixture `tests/fixtures/docker_split`).
- **project.json changes** — each window watches the open projects' `.untitled/project.json`
  (`ProjectOpener.watch_config` → `Application.watch_project_config`, reference counted;
  a missing file is watched too). A watcher event or a save in the editor
  (`Application.on_file_saved`) → `Application.project_config_changed(root)`: the project
  settings layer is read again and `ProjectConfigChanged(root)` goes out on the bus. The
  Docker pane re-detects a project it had checked (`cli_for` returns None meanwhile), the
  packages controller re-reads compose presence / service, the debug pickers read the
  service each time (`_load`).
- **The template** — `core/project_template.py` (pure) + `ui/project_settings.py`:
  *Project: Open Project Settings* / *Docker: Configure Project…* create a commented
  project.json (`open(…, "x")`, never overwriting) — the latter with the compose services
  from `compose config` (timeout 20 s; a failure only adds a comment). An existing file
  without `"docker"` gets the same section through `project_template.add_docker_section` →
  `jsonc_edit.add_member` (replaces a top-level `// "docker": …` comment line, else appends;
  the file's indentation step and line endings): into the open tab as one undo step
  (`_replace_text`, the differing middle only), else read with `read_text_file` and written
  with `write_text_file(atomic=True)` keeping its encoding / EOL, then
  `project_config_changed`. `jsonc_edit.member_at` finds an existing section (the caret
  goes there) or raises `JsoncError` (the file only opens at the error).

## The pane (`ui/docker/`)

`frame.ext.get("docker")` → `DockerController`; one `ProjectDockerState` per open project
(by `path_key`): `state` (`checking`, `no_compose`, `no_cli`, `no_engine`, `no_compose_v2`,
`error`, `ready`), the `DockerCli`, `DockerInfo`, compose project, containers → rows, the
running events stream, the operation and its Output buffer, the log streams, recent commands.

- **Lazy.** `install` creates an empty panel and the controller — nothing else; no docker
  process until the pane is shown (`on_shown` → `on_pane_shown` → `detect`) or a `docker.*`
  command runs (`ensure_ready(then)`: detects, then runs `then(state)` or shows the pane
  with the explanation). The startup bench stays where it was.
- **Detection** (`detect`, on the runtime): project.json + compose file (in a thread — UNC
  paths), `detect()`, then `config()` + `ps()`. A newer detection (Refresh) bumps
  `state.gen`; older results are dropped.
- **Live updates.** While the pane is visible and the project is current: `compose events
  --json` through `DockerCli.stream`; a batch with a `changes_state` event schedules a `ps`
  refresh (debounced 0.3 s, coalesced while one runs). When the stream ends or fails it is
  restarted after `Backoff` (1 s doubling to 30 s, back to 1 s after a run of ≥ 30 s) with a
  refresh for what was missed. Hiding the pane (`on_layout_change`), parking the project
  (`WorkspaceHook.parked`) and closing the window cancel the task — which kills the process.
- **Operations** (`run_action(action, service | None)` → `core/docker_pane.operation`):
  `--ansi never` + `up -d` / `stop` / `restart` / `up -d --build` / `pull --ignore-buildable`,
  streamed with `merge_stderr` + `check` into the Output buffer (`LogBuffer`, ANSI stripped),
  `✔` / `✖ (exit code N)` / `■ cancelled`; one per project; `cancel_operation` cancels the
  future (kills the tree); afterwards `ps` again. Operations keep running across a project
  switch (they are finite); their output stays in that project's buffer.
- **Logs** (`show_logs(service)`): `compose logs -f --tail N --no-color <service>` per tab,
  lines through `strip_ansi` into a `LogBuffer(docker.max_lines)`; the view (`OutputView`, a
  read-only STC) deletes the dropped lines from its start and follows the end while the
  caret is on the last line. Parking stops the stream and keeps the text.
- **Explanations** — `core/docker_pane.explain(state, problem, distro, platform)`: what is
  missing and how to fix it (Docker Desktop's WSL integration for a WSL project, `systemctl`
  / the `docker` group on Linux, `docker.docker_path` for a GUI app on macOS without the
  shell's `PATH`). Never installs or starts anything.

## Compose terminals

The `compose` profile kind ([terminal.md](terminal.md)) needs docker's answer before it can
start, so the subsystem registers `DockerController.resolve_compose` as the terminal's
profile resolver for that kind. It runs on the loop (it reads only settings snapshotted on
the GUI thread): project.json, the compose file check, `config()` + `ps()`, the service
(options → profile `service` → project.json → `default_service`: the only / first running /
first), the mode (`choose_mode(docker.run_mode, running)`: `exec`, or `run --rm` when the
service is not running), `-w` (`compose_workdir`: the requested folder through the
`ContainerMapper`, else `working_dir`), the command (options → profile `args` →
`SHELL_FALLBACK`), the profile's `env` as `-e`. It returns a `ComposeLaunch` whose program is
the host docker (`DockerCli.docker`, i.e. `docker.docker_path` / the fake in tests) or
`docker` inside the distribution for a WSL project — which then runs through the login
shell like the other WSL profiles. `open_shell(service, folder)` / `run_command(service,
argv, folder)` call `TerminalManager.new_terminal(docker.terminal_profile, options=…)`;
commands keep their tab (`close_on_exit="never"`).

## Dockerfile highlighting

Scintilla has no Dockerfile lexer. The bash lexer covers what a Dockerfile is made of
(`#` comments, strings, `$VAR` / `${VAR}`, here-documents, `\` continuations of `RUN`
lines); the instructions are added as its keywords (`LEXERS["dockerfile"]`, case-sensitive
— upper case is the convention). `SyntaxDef.patterns` (case-insensitive globs, checked after
known extensions) gives `Dockerfile.*`; `Dockerfile`, `Containerfile` and `*.dockerfile` are
names / extensions.

## Tests

- `tests/core/test_docker.py`, `tests/services/docker/test_docker_cli.py` — the seam
  (parsing, placement, mapping for Windows / WSL / Linux / macOS, events, project.json,
  streams with stderr and exit codes, against `tests/fake_docker.py`).
- `tests/core/test_docker_pane.py` — rows, operations, explanations per platform / WSL,
  back-off, ANSI, the log buffer, default service, mode, command parsing.
- `tests/core/test_terminal_profiles.py` — `compose_command`, `compose_workdir`, compose
  launches on Windows / WSL / posix.
- `tests/ui/test_docker_ui.py` — the pane in a real window against the fake docker and a
  temp copy of the sample project: nothing at startup, each state, live updates through
  events, back-off, streams stopped by hiding / switching / closing, operations + cancel,
  logs (plain, bounded), Open Shell / Run Tests / the compose profile in real terminals.
- `tests/services/docker/test_docker_real.py` — opt-in (`U3K_TEST_DOCKER=1`, marker
  `docker_integration`): builds and runs a temp copy of the sample project on the real engine
  under a unique compose project name (`u3k-test-<random>`), checks ps / events / logs /
  exec, and removes it (`down --rmi local -v`).

The fake docker: a JSON state file maps a command key (arguments joined by spaces, compose's
`-f` / `--profile` dropped) to `stdout` / `stderr` / `rc`, or to `lines` + `delay`
(+ `forever`) for streams; every call is appended to a JSONL file. Tests rewrite the state
file to change what the next docker process answers.

## Debugging in a container

No new debug adapter: debugpy runs **inside** the container (`python -m debugpy --listen
0.0.0.0:5678 …`) and the M4 DAP client attaches over TCP. Docker support adds what runs
there, how paths map and the container's lifecycle around the session.

| Module | Role |
|---|---|
| `core/docker_debug.py` | pure: the `"docker"` launch block (`DockerDebugSpec`), `wrap_command` / templates, the override (`override_document` → JSON), ports (`plan_port`), `propose_mappings`, `unmapped_files`, `listening` (`/proc/net/tcp`), launch.json entries (`new_entry`, `entry_jsonc`) |
| `services/docker/debug.py` | `DockerDebugRunner` (AsyncRuntime): start a service in debug mode or a one-off container, wait for debugpy, restart, restore, remove; through `DockerCli` (so WSL projects run docker in the distribution) |
| `ui/docker_debug/` | subsystem: `DockerDebugController` (`frame.ext.get("docker_debug")`), the `docker.*` debugging commands, dialogs, context key `docker_debug_service` |
| `ui/debug/launch.py` / `control.py` | public entry points for the controller: `DebugBridge.launch_config(config, variables=, root=)` and `control(what, fn)`. The three docker controllers read `project.json` through `core.docker.read_project_docker(root)` and the pane picks its service with `ProjectDockerState.default_service()` |
| `ui/debug/bridge.py` | hooks: `_launch` hands configurations with a `"docker"` block to the controller; `_check_mappings`; `restart` / `stop` / `_ended` delegate; `_reveal_frame` for `sourceReference` frames |
| `core/jsonc_edit.append_to_list` | adds the new configuration to `.untitled/launch.json` keeping comments |

### The `"docker"` block

A normal `attach` configuration (`connect`, `pathMappings`) plus our block:

```jsonc
"docker": {"service": "web", "mode": "service" | "run", "command": [...], "port": 5678,
           "installDebugpy": false}
```

`core.launch` passes unknown keys through (`LaunchConfig.extra`), so no launch.json schema
change was needed. `spec_from_extra` validates it (after `resolve`, so `${…}` works in the
command); `without_docker` drops it before the manager starts the session — debugpy never
sees it. `connect.port` is the **host** port; `docker.port` debugpy's port in the container.

### Start sequence (F5 on a Docker configuration)

1. `DebugBridge._launch` → inputs, save, console, panes as usual → `controller.prepare(config,
   variables, ready=…, failed=…)`. `bridge.alive` is already true (`_starting`), so Stop
   during the container start calls `controller.cancel()` (the asyncio task is cancelled,
   the docker process tree killed by `services.process`).
2. `DockerDebugRunner.start` on the AsyncRuntime:
   - `"service"`: `override_path(cache_root(), root, svc)` ← `override_text(...)`;
     `docker compose -f <base files> -f <override> up -d <svc>`. **Base files**:
     `DockerCli.compose_files` or `core.docker.default_compose_files(root)` — an own `-f`
     turns compose's discovery off, so `COMPOSE_FILE` (env / `.env`; for a WSL project
     only its `.env`, split on `:`) or `compose.yaml` +
     `compose.override.yaml` are passed explicitly. In WSL the override path is handed over
     as `/mnt/<drive>/…` (`DockerPlace.host_mapper.to_target`).
   - `"run"`: `compose run -d --name u3k-debug-<project>-<svc>-<token> --label … -p
     127.0.0.1:<host>:<container> <svc> <command>` — no `--rm`: the editor removes it
     (`rm -f`) at the end, so a failed container's logs stay readable.
3. **Waiting**: `exec … cat /proc/net/tcp /proc/net/tcp6` (fallback: a `python -c` reader)
   until a LISTEN socket on the port. A TCP connect from the host is no proof — **Docker
   Desktop's port proxy accepts connections before anything listens in the container**.
   Each round also reads the state (`compose ps` / `docker ps -a --filter name=`): exited →
   logs → `DebugpyMissing` ("No module named debugpy") or `ContainerExited(logs=…)`.
   Timeout: `debug.docker_start_timeout_s` (the `up` itself has its own long timeout: it
   may build).
4. `ready(replace(config, host, port, extra=without_docker(...)))` → `_start_session` →
   `_check_mappings` → `DebugManager.start`.

`DebugpyMissing` → `failed` + `dialogs.ask_install_debugpy`; yes → the same configuration
again with `installDebugpy` (`with_debugpy_install`: `sh -c '"$1" -m pip install … debugpy
&& exec "$@"' sh <argv…>` — argv quoting intact).

### Around the session

- `debug.restart` / `docker.restart_debug_service` → `controller.restart()`: detach
  (`terminate` = disconnect for attach), `session_ended` sees `_restarting`, then
  `_launch` again with `_restart_next` → `compose restart <svc>` before `up -d` (a no-op
  for an unchanged override) and the wait. One-off: removed and started again.
- `session_ended` (from `_ended`): one-off → `rm -f`; service → `debug.docker_after_stop`
  (`ask` → `dialogs.ask_restore`, `restore` → `runner.restore` = `up -d` with the base
  files only, `keep`).
- `_services` (root, service) → the services this window put into debug mode (also after a
  cancelled start): context key `docker_debug_service`, *Run Service Normally Again*.

### debugpy facts (measured: debugpy 1.8.22, python:3.12-slim, Docker Desktop 28.4)

- **`clientOS`**: pydevd assumes the client runs the debuggee's OS. A Windows client's
  breakpoints in a Linux container were all *"Breakpoint in file that does not exist"* until
  `"clientOS": "windows"` was sent — `PythonAdapter.prepare` now adds it to every
  `connect` attach (`"unix"` elsewhere; a configuration's own value wins) and normalises
  `pathMappings[*].localRoot` (`${workspaceFolder}/src` → `D:\proj\src`).
- Frames under a mapping come back as editor paths (`D:\…`, or `\\wsl.localhost\…` for a WSL
  project — verified end to end). **Unmapped** frames (site-packages) come back as
  `\usr\local\lib\python3.12\…` (client separators) with `sourceReference > 0`; the DAP
  `source` request returns their text.

### Library sources (`_reveal_frame`)

A frame with `source.source_reference > 0`:

1. `frame.ext.get("docker_sitepackages")`, if provided (the LSP part's site-packages cache):
   `local_source(project_root: Path | None, container_path: str) -> Path | None` — must be
   cheap (no docker call; at most a stat). `container_path` is POSIX
   (`core.docker_debug.container_path` undoes debugpy's backslashes). A path → that file
   opens at the line. Measured on the real engine (debugpy 1.8.22, Windows and WSL
   projects): a library frame comes with a `sourceReference`, and with a copy the lookup
   opens the cached file (`test_real_docker_breakpoint_in_with_vat`). The lookup creates the
   controller and starts loading a project not looked at yet, so the next frame finds the
   copy; `library_note(root, path)` says once in the Debug Console that no copy exists yet
   and how to make one.
2. Otherwise `DebugManager.source(ref, path)` → a read-only tab *"<name> (container,
   read-only)"* (one per container path, reused), the line selected. The execution arrow is
   not drawn there (the tab has no path).

### The breakpoint check

`DebugBridge._check_mappings` — any `attach` with `pathMappings` (not only Docker): resolve,
then `unmapped_files(files with enabled breakpoints, mappings)` → one console line per file
(`NOT_MOUNTED`) + a status message. `relative_to` compares Windows paths case-insensitively,
WSL UNC paths by distribution + Linux path in any spelling (`\\wsl$`, `\\?\UNC\…`, `/`),
POSIX exactly.

### Security

The debug port is published as `127.0.0.1:<port>:<port>` only (override and one-off `-p`).
A compose file that publishes the debug port on all interfaces or on a non-loopback
address is used as is, with a warning (`plan_port`). debugpy = remote code execution for
whoever reaches the port. `network_mode: host` (`ComposeService.network_mode`,
`host_network`): nothing can be published and `0.0.0.0` inside is every interface of the
computer, so `listen_host` gives `127.0.0.1` for the generated commands (`template_command`,
`wrap_command(host=…)`), `plan_port` connects to the container port itself, the one-off
run attaches to the container port too, and `DockerDebugRunner.start` refuses a command
whose `--listen` is not loopback (`exposed_listen`).
Service names land where docker parses options (`up -d <service>`, `exec -T <service>`,
`restart`, `run`); docker has no `--end-of-options`, so names are validated instead:
`core.docker.valid_service_name` (compose's `[a-zA-Z0-9][a-zA-Z0-9_.-]*`) —
`parse_compose_config` skips other names, `spec_from_extra` rejects them, and
`DockerDebugRunner.restart_service` / `restore` and `sitepackages.discover` refuse them
before calling docker.

### Tests

- `tests/core/test_docker_debug.py` — pure: commands, override JSON, ports, mappings for
  Windows / WSL / POSIX / macOS (`/Users/…`; the POSIX-host proposals run on Linux / in
  WSL), templates, launch.json round trip.
- `tests/services/docker/test_docker_debug_runner.py` — the runner against
  `tests/fake_docker.py` (calls recorded; responses keyed without `-f` pairs).
- `tests/ui/test_docker_debug_ui.py` — the bridge + controller with the fake docker and the
  fake adapter: attach, the warning, Stop → restore, Restart, the install offer, Stop while
  starting, templates into launch.json, read-only library tabs, the `docker_sitepackages`
  lookup. **Opt-in real engine** (`U3K_TEST_DOCKER=1` + `U3K_TEST_DOCKER_E2E=1`, marker
  `docker_integration`, parametrised `windows` / `wsl`): copies
  `tests/fixtures/docker_sample` to a temp folder (unique compose project name, the web port
  moved to a free one in the copy's `compose.override.yaml`), template → F5 → breakpoint in
  `with_vat` hit through HTTP → the frame maps to the editor's file → evaluate → a Django
  frame's source → continue → Stop → normal again; `down --rmi local -v` afterwards.
  `U3K_TEST_DOCKER=1` alone stays read-only (`test_docker_cli.py`).

## Language servers: container packages

User guide: [Docker → Language servers and container packages](../user/docker.md#language-servers-and-container-packages).
Option (a) of ROADMAP M10: the container's packages are copied into a per-image cache and
basedpyright (on the host) gets the folders as `extraPaths`.

| Module | Role |
|---|---|
| `core/docker_packages.py` | pure: `DISCOVER_SCRIPT` + `parse_facts`, `package_roots`, `pick_service` / `image_ref`, cache layout (`project_key`, `image_key`, `copy_dir_name`, `Manifest`, `ProjectState`, `choose_active`, `prune_plan`), `lsp_overlay`, `local_path`, `tar_target`, `wants_hint`, the details text (`PackagesStatus`, `status_lines`, `config_snippet`) |
| `services/docker/sitepackages.py` | `current_image`, `discover`, `copy_root`, `refresh`, `PackagesCache` (the folder; blocking — call through `asyncio.to_thread`) |
| `services/lsp/servers.py`, `manager.py` | settings overlays: `merge_overlay`, `effective_settings(overlays=…)`, `LspManager.set_overlay` ([lsp](lsp.md)) |
| `ui/lsp/hub.py` | `set_overlay(root, …)` per project, `detail_providers`, `menu_providers` |
| `ui/docker_packages/` | `controller.py` (app-wide `PackagesController`), `subsystem.py` (status field, workspace hook, window activation, the lazy `docker_sitepackages` service), `commands.py` |

### Discovery

`DISCOVER_SCRIPT` runs with the service's `python3` (else `python`):
`compose exec -T <svc> python3 -c … <bind targets>` when the service runs **the current
image**, else `compose run --rm --no-deps -T --entrypoint python3 <svc> -c …` (the service's
environment and mounts, no dependencies started, no entrypoint script). It prints one JSON
line (the last `{…}` line is taken — an entrypoint may print before it): `sys.version_info`,
`sys.platform`, `sysconfig` stdlib / platstdlib, `site.getsitepackages()` + purelib /
platlib + user site, and every existing `sys.path` folder with its `realpath` and — for the
library folders outside the bind targets — file count and size without `__pycache__` /
`*.pyc` (so the copy has a real percentage). Python ≥ 3.6, no third-party imports.

`package_roots`: keep site / dist-packages and every folder outside the standard library;
drop folders under a bind mount (the project's own code, local already), the standard
library (basedpyright has typeshed), `*.zip` and duplicates by real path.

### The copy

Measured on the Django sample (Docker Desktop 28.4, Windows 11; 5001 files, 53.5 MB after
dropping 2259 bytecode entries):

| Method | Windows host | WSL project (docker in the distro, archive through `wsl.exe`) |
|---|---|---|
| `docker cp <ctr>:<dir> -` → tar on stdout, unpacked by us | ≈ 3.2 s | ≈ 2.9–3.6 s |
| `docker compose exec -T <svc> tar -C <dir> --exclude=__pycache__ -cf - .` | ≈ 4.2 s | ≈ 3.2 s |

`docker cp … -` was chosen: same speed (the unpacking on Windows dominates), works for a
stopped / created container, needs nothing in the image (no `tar`), and the bytes arrive
unchanged through `wsl.exe` (compared file by file). A whole refresh — compose config, image
inspect, ps, discovery (`compose run`), `docker create`, copy, prune — took 7.5 s on Windows
and 10.2 s for the WSL project.

`refresh(cli, root, cache, service, keep, progress, stage)`:

1. `compose config` → the service → its image name (`image:` or `<project>-<service>`);
   `docker image inspect --format {{.Id}}` → the image id (missing → "not built yet": we
   never build implicitly).
2. The source container: the running one when `docker inspect --format {{.Image}}` equals
   the image id (so packages `pip install`ed into it are copied too), else
   `docker create --label untitled3000.purpose=python-packages-copy <image id> true` (never
   started; `docker rm -f` in `finally`, also on cancel).
3. Discovery (above), then per root `copy_root`: `DockerCli.stream_bytes(["cp", f"{ctr}:{real}",
   "-"])` feeds a bounded queue; a worker thread reads it as `tarfile` stream (`r|`) and
   writes regular files (`tar_target`: strip `site-packages/`, skip bytecode, `..` /
   absolute names and — on Windows — names it cannot store; hard links become copies,
   symlinks are skipped and counted). Windows paths get the `\\?\` prefix (deep package
   trees exceed 260 characters).
4. Into `<copy>.partial`; then `manifest.json` (written last = complete) and a rename to
   `<copy>`; prune.

Cancel = cancel the asyncio task: the docker process tree is killed (`stream_bytes`), the
worker thread stops at its next read, the partial folder and the temporary container are
removed; the previous copy stays in use.

### The cache

`core.paths.cache_dir() / "docker-sitepackages"` (`U3K_HOME/cache` in tests; the same root
as the debug overrides — `core.docker_debug.cache_root()` returns `cache_dir()`):

```
<project key>/                 sha256(path_key(root))[:16] — one key for every spelling
  project.json                 ProjectState: root, enabled (= consent), dismissed, service
  36b42da15077/                one copy: the image key (12 hex digits)
    manifest.json              service, image id + name, source, python, platform, roots, copied_at
    0/ 1/ …                    one folder per copied sys.path root (short names: path length)
  36b42da15077-2/              a later copy of the same image (manual refresh)
  9f00ba11aa22.partial/        being written
```

`choose_active(manifests, image_id)`: the newest copy of the current image (or the newest
at all when the engine does not answer). `prune_plan(entries, keep, protect)`: per image
only its newest copy, at most `keep` images (newest first), incomplete folders and
`.partial` leftovers older than an hour; never the copy in use. Folders that Windows cannot
delete right now (a file still open) are retried at the next prune. Copies are new folders,
never renamed in place: basedpyright may be watching the old one.

For a WSL project the cache is on **Windows**: the language servers run on Windows
(docs/user/wsl.md), docker runs in the distribution (`DockerCli` placement), and the
archive is unpacked on our side, so no path ever has to be translated between the two.

### basedpyright

`lsp_overlay(copy_dir, manifest)` = `{"basedpyright": {"analysis": {"extraPaths": [<copy>/0,
…]}}}`, given to `LspHub.set_overlay(root, "docker", …)` → `LspManager.set_overlay` →
`workspace/didChangeConfiguration`; basedpyright re-reads its configuration (no restart).
Verified against basedpyright 1.40's source and the opt-in test:

- import resolution order is stubPath (`typings`) → the execution root (project code) →
  **`extraPaths`** → typeshed stdlib → the interpreter's search paths (site-packages) →
  typeshed third-party stubs — so a host `.venv` cannot shadow the container's packages;
- `pythonVersion` / `pythonPlatform` are **not** client settings (only a config file or the
  interpreter set them) — the details tab shows the container's values and the
  `[tool.basedpyright]` lines (`config_snippet`);
- with a `[tool.basedpyright]` section the client `extraPaths` still apply (when the file
  sets no `extraPaths` itself) — `test_sitepackages_real.py` checks it.

### The controller (`ui/docker_packages/controller.py`)

App-wide (`controller(app)`; every window provides a `LazyPackages` proxy as
`docker_sitepackages`, so nothing is imported while the window is built; a shown project is
looked at 1 s later). Per project (`ProjectPackages`): compose file present, local venv,
`project.json` `docker.service`, `ProjectState`, the copy in use, the current image id, the
running job.

- `project_shown` → load (executor) → overlay for the active copy → `check`.
- `check` (open, window activation every `docker.python_packages_check_s`, `image_changed`
  from the Docker pane): `current_image(manifest.image_ref)`; another image → a cached copy
  of it (switch), else with consent + `docker.python_packages_auto_refresh` → `start`, else
  a "stale" notice once per image.
- `refresh(frame)` (command): service = project.json → `docker.service` → the remembered
  pick → `pick_service(config)` → quick panel when several qualify. `start` runs
  `sitepackages.refresh` with `run_async`; `stage` / `progress` come from the loop / worker
  thread through `dispatcher.post_latest`.
- The offer: a hub listener subscribes to each project's `DiagnosticStore` (also to the
  ones that existed before the controller — `attach_existing` —, and it looks at the
  diagnostics already in the store when subscribing and after loading) until `wants_hint`
  (compose, no venv, no copy, no consent, not dismissed, `reportMissingImports` /
  `reportMissingModuleSource`) → `offer`: `ProjectPackages.offer` for the session — the
  status field shows *⇣ Copy container packages — click* (click = `field_clicked`: cancel a
  running copy, else copy) and so does the Docker pane's packages line — plus a transient
  `set_status_action`. The offer persists nothing. (Before, one transient message was
  shown and `hinted` saved at once; any later status message replaced it within seconds
  and it never came back. The old `hinted` key is ignored.) `ProjectState.dismissed`:
  *Docker: Clear…* and *Docker: Stop Offering…* set it.
- The Docker pane's line: `pane_line(root)` → `core.docker_packages.PaneLine` (text and
  button: copy / refresh / cancel) and `pane_action(frame)`; `_refresh_ui` calls
  `DockerController.packages_changed()` in every window of the project.

### The `docker_sitepackages` service (for the debugger and the pane)

```python
svc = frame.ext.get("docker_sitepackages")
svc.local_source(project_root, container_path)  # the debugger's call (_reveal_frame):
    # -> the cached file or None; never calls docker (creates the controller if needed)
svc.library_note(project_root, container_path)  # "" or advice for the Debug Console
svc.pane_line(root); svc.pane_action(frame)     # the Docker pane's packages line / button
svc.local_path("/usr/local/lib/python3.12/site-packages/django/http/response.py", root=None)
    # -> Path to the cached file, or None (not copied / not a library file / *.pyc);
    #    root=None looks in every project with a copy; one stat on the local disk
svc.path_mappings(root)   # -> [(container folder, local copy folder)], both spellings of a
                          #    symlinked sys.path entry; e.g. for a DAP source lookup
svc.image_changed(root)   # the pane rebuilt / pulled the service: check now
svc.status(root)          # PackagesStatus | None (what the details tab shows)
```

GUI thread only. `local_path` maps with `core.docker_packages.local_path` (both the
`sys.path` spelling and the real path of a root; the most specific root wins).

### Tests

| Test | What |
|---|---|
| `tests/core/test_docker_packages.py` | discovery parsing (+ the script on this Python), roots, services, keys (Windows / WSL / POSIX spellings), manifests, pruning, overlay, container → cache mapping, archive names (Windows rules), hint, details text |
| `tests/services/docker/test_sitepackages.py` | `refresh` with the fake docker: new / running / outdated container, `python` fallback, not built, failed copy, refresh again + prune, cancel, `current_image`, cache state, deep Windows paths, WSL argv |
| `tests/services/docker/test_docker_cli.py` | `stream_bytes`: binary safety, errors, kill on leave |
| `tests/services/lsp/test_units.py`, `test_manager.py` | `merge_overlay`, `effective_settings(overlays)`, `set_overlay` without restart |
| `tests/ui/test_docker_packages_ui.py` | the window with the fake docker: command, status field, overlay, details, service question, auto refresh / reuse / stale, hint, clear, cancel |
| `tests/services/docker/test_sitepackages_real.py` | opt-in: the sample built on the real engine (unique `COMPOSE_PROJECT_NAME`, `down --rmi local -v` afterwards), real basedpyright: Django resolves and go to definition opens the copied `response.py` (Windows project, with `[tool.basedpyright]`, WSL project); copy from the running container after a change inside it |

`tests/docker_helpers.py` (`DockerSampleEnv`) holds the sample + fake docker answers.
