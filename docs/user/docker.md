# Docker

Untitled 3000 works with projects that run in **docker compose**: a pane with the
project's services and their containers, live logs, a shell inside a container, tests
or any command run in a container, debugging in a container and code intelligence for the
packages installed in the image — for projects on Windows, inside WSL, on Linux and on
macOS. Everything goes through the `docker` / `docker compose` command line you already use;
the editor never installs, starts or reconfigures Docker by itself.

What you need: Docker with **Compose v2** (`docker compose version` answers) — Docker
Desktop on Windows and macOS, Docker Engine (with the `docker-compose-plugin`) or Docker
Desktop on Linux — and a compose file: in the project folder (`compose.yaml`, `compose.yml`,
`docker-compose.yaml` or `docker-compose.yml`), or anywhere else — another folder, a separate
deployment repository — named in `.untitled/project.json`
([Compose files in another folder](#compose-files-in-another-folder-or-repository)).
**Docker: Configure Project…** creates that file for you, filled from the compose file
(or adds the `"docker"` section to the file you already have).
Compose files are highlighted as YAML,
Dockerfiles (`Dockerfile`, `Containerfile`, `Dockerfile.dev`, `*.dockerfile`) as Dockerfiles.

Nothing Docker-related runs when the editor starts: Docker is checked the first time you
show the Docker pane or run a *Docker:* command, so a stopped or missing engine never slows
the editor down.

## The Docker pane

*Docker: Toggle Docker Pane* (Docker menu ▸ Docker Pane) shows the project's services:

| Column | Shows |
|---|---|
| Service | the compose service (a container of a service that is no longer in the compose file is marked so) |
| State | `running`, `exited (137)`, `running 1/2` (replicas), `not created` … — green when running, red when something is wrong (unhealthy, restarting, exited with an error), grey when stopped |
| Health | `healthy` / `unhealthy` / `starting` for services with a health check |
| Ports | published ports, e.g. `127.0.0.1:8000→8000` |
| Containers | the container names |

While the pane is visible it follows `docker compose events`, so a container started or
stopped elsewhere (a terminal, Docker Desktop) shows up within a moment. Hiding the pane or
switching to another project stops following (setting `docker.live`).

**Actions** — buttons above the list act on the selected service, **All ▾** on every
service; the same in the right-click menu of a service and as commands:

| Button | Runs | Command |
|---|---|---|
| Start | `docker compose up -d <service>` (creates missing containers) | `docker.start_service`, `docker.start_all` |
| Stop | `docker compose stop <service>` | `docker.stop_service`, `docker.stop_all` |
| Restart | `docker compose restart <service>` | `docker.restart_service`, `docker.restart_all` |
| Rebuild | `docker compose up -d --build <service>` (services with a `build:` section) | `docker.rebuild_service`, `docker.rebuild_all` |
| Pull | `docker compose pull --ignore-buildable <service>` | `docker.pull_service`, `docker.pull_all` |
| Logs | live logs (below) | `docker.show_logs` |
| Shell | a shell in the container (below) | `docker.open_shell` |
| Refresh | check Docker again and reload | `docker.refresh` |
| Copy Python packages for code intelligence | copy the service's packages for the language server ([below](#language-servers-and-container-packages)); *Refresh Python Packages* once copied, *Cancel Copying* while it runs | `docker.refresh_python_packages` |

Under the buttons a line says what is copied for the language server, for example
*Python packages of web copied 2026-11-29 10:15 (5001 files, 53.5 MB) — the language server
uses them*, or the progress while a copy runs.

An action's output goes to the **Output** tab below the list (`$ docker compose …`, then
docker's own progress, then *✔ done* or *✖ failed (exit code N)*). **Cancel**
(`docker.cancel_operation`) stops a long build or pull; what docker already did stays done.
One action runs at a time per project.

## Logs

Double-click a service (or **Logs**, or *Docker: Show Logs…*) for a log tab next to Output:
the last 500 lines (`docker.log_tail`), then new lines as they come
(`docker compose logs -f`). Colours are removed; a tab keeps at most `docker.max_lines`
lines. The tab scrolls with new output while you are at its end. Closing the tab ends the
stream; after a project switch the text stays and the tab says *stopped* — Logs again
restarts it.

## A shell in a container

**Shell** in the pane, or *Docker: Open Shell…* (pick the service), opens a terminal tab
running

```
docker compose exec -w <folder> <service> bash      (sh when the image has no bash)
```

- `<folder>` is **the folder of the file you are editing, as seen inside the container** —
  through the service's bind mounts (`.:/app` → `D:\proj\catalog` is `/app/catalog`). When
  no bind mount covers it: the service's `working_dir`.
- A service that is not running gets a new container instead
  (`docker compose run --rm …`, removed when you exit); setting `docker.run_mode`:
  `"auto"` (default), `"exec"`, `"run"`.

**Step by step — a shell in the folder of the current file:**

1. Open a file of the project, e.g. `catalog/views.py`, and click into it. That file's
   folder is the one the shell starts in.
2. Show the Docker pane and select the service (e.g. `web`), then click **Shell**. Or run
   *Docker: Open Shell…* from the Command Palette or the Docker menu and pick the service.
   It does not ask when there is only one.
3. A terminal tab *web (compose)* opens. `pwd` prints `/app/catalog`: the file's folder as
   the container sees it.

For a project inside WSL it is the same; the terminal runs docker inside the distribution.
With no file open (or a file outside the project) the shell starts in the project folder.

The same is available as a terminal profile, **Compose Shell** (`compose`), in
*Terminal: New Terminal…*. Configure it next to the other profiles:

```jsonc
"terminal": {
  "profiles": {
    "compose": { "service": "web" },                                    // always this service
    "django_shell": { "name": "Django shell", "kind": "compose",
                      "args": ["python", "manage.py", "shell"] }        // a command instead of the shell
  }
}
```

The profile's `env` goes into the container (`docker compose exec -e NAME=value`).

**The project's default service** — used by the compose profile, *Run Tests* and as the
first choice in the pickers — goes into `.untitled/project.json`.
**Docker: Configure Project…** creates the file when it is missing: the services of your
compose file are listed, a default service and the test command are filled in, and every
other key is explained in a comment. When the file exists but has no `"docker"` section,
the command adds the same section to it — your comments and formatting are kept; in an open
tab it is one undoable edit (save to apply). With a section already there, the command opens
the file at it; a file with a syntax error is left alone and opens at the error.

```jsonc
{
  "docker": {
    "service": "web",                       // the default service
    "test_command": "pytest -q",            // what Docker: Run Tests in Container runs
    "compose_files": ["compose.yaml", "compose.dev.yaml"],  // instead of compose's own choice
    "profiles": ["dev"]                     // compose profiles to enable
  }
}
```

Without `service`: the only service, else the first running one, else the first one.
**Saving project.json applies it at once**, with no Refresh needed. The Docker pane checks
again, and *Run Tests*, debugging and the container packages use the new values. A change
made outside the editor is picked up as well. All keys are listed in
[Project configuration](project-json.md#docker).

### Compose files in another folder or repository

Sometimes the compose files, env files and build scripts live in a separate repository,
and the code repository has none. Open the **code folder** as the project and name the
compose file in its `.untitled/project.json`:

```jsonc
{
  "docker": {
    "compose_files": ["../deploy/docker-compose.yml"],  // relative, absolute or ~/…
    // "project_directory": "../deploy",   // compose --project-directory, if your scripts use one
    // "env_files": ["../deploy/.env"],    // compose --env-file
    // "project_name": "shop",             // compose -p: the same name your scripts use
    "service": "web",
  },
}
```

- Every docker compose command of the editor gets these options, including the Docker
  pane, shells, Run Tests, debugging and the container packages.
- Compose resolves the compose file's relative paths (`../shop:/app`, `build.context`)
  from the compose file's folder, as when you run `docker compose` there yourself. The
  default project name is that folder's name, so you see the same containers as your own
  scripts.
- The editor maps paths through the **bind mounts**. A compose file elsewhere that mounts
  the code folder (`../shop:/app`) therefore gives the same mapping as a compose file in
  the project.
- **Inside WSL** the paths are paths in the distribution (`~/projects/deploy/…` works;
  `~` is the home folder the project lies in).
- If the named file does not exist, the pane says which path it tried.
- Setup scripts of the deployment repository (copying files, cloning other repositories)
  stay yours to run once. The editor only runs `docker compose`.

## Running tests and commands in a container

- *Docker: Run Tests in Container* (`docker.run_tests`) — runs `pytest` (or the project's
  `test_command`, else the setting `docker.test_command`) in the default service, in the
  project folder as seen in the container, in a new terminal tab.
  *Review: Run Tests with Coverage* uses the same service, mode and command in a Docker project
  (see [review assist](review-assist.md#run-the-tests-with-coverage)).
- *Docker: Run Command in Service…* (`docker.run_in_service`, also in a service's
  right-click menu) — pick the service, type a command (`python manage.py migrate`,
  `pytest tests/test_pricing.py -x` …; quoting as in a Linux shell); recent commands are
  offered again.

Both use `docker compose exec` when the service runs and `docker compose run --rm` when it
does not; the tab stays open after the command ends so you can read its output.

## Projects inside WSL

For a project inside WSL (`\\wsl.localhost\<distro>\…`) every docker command runs **inside
that distribution** (`wsl.exe -d <distro> … docker …`) — the distribution's own docker, its
contexts and its `docker` group, with the project's Linux paths. Shells and commands in
containers start from the distribution too. With Docker Desktop this needs its **WSL
integration** for the distribution: *Docker Desktop ▸ Settings ▸ Resources ▸ WSL integration*
▸ turn the distribution on ▸ *Apply & restart*. A Docker Engine installed inside the
distribution works the same way (start it there: `sudo service docker start`). The setting
`docker.docker_path` does not apply to WSL projects.

## Troubleshooting

The pane says what is missing instead of showing the list:

| The pane says | What to do |
|---|---|
| *This project has no compose file.* | Add `compose.yaml` (or one of the other names) to the project folder, or name your files — also in another folder or repository — in `.untitled/project.json` `"docker": {"compose_files": [...]}` (*Docker: Configure Project…*). |
| *The compose file named in .untitled/project.json was not found.* | The pane shows the path it tried: fix `compose_files` (relative to the project, absolute or `~/…`; for a project inside WSL a path in the distribution) and save. |
| *The docker command was not found.* | Install Docker Desktop (Windows / macOS) or Docker Engine (Linux). Installed while the editor was running? Restart the editor, or set `docker.docker_path` to the program (e.g. `C:/Program Files/Docker/Docker/resources/bin/docker.exe`; on macOS an editor started from the Dock does not see your shell's `PATH`: `/usr/local/bin/docker`). |
| *The docker command was not found inside WSL (Ubuntu).* | Turn on Docker Desktop's WSL integration for that distribution (above), or install Docker Engine inside it. |
| *The Docker engine is not running.* | Start Docker Desktop (or `sudo systemctl start docker` on Linux), then **Refresh**. |
| *… permission denied* | Your user may not use the Docker socket: `sudo usermod -aG docker $USER`, then log out and in (for WSL: `wsl --terminate <distro>`). |
| *docker compose (Compose v2) is missing.* | Docker Desktop includes it; with Docker Engine install `docker-compose-plugin`. The old `docker-compose` (v1) is not supported. |

Other things to check:

- **A shell tab ends at once with "service … is not running"** — `docker.run_mode` is
  `"exec"`; use `"auto"` or start the service.
- **The shell opens in `/` or the wrong folder** — the folder only maps through bind mounts
  (`volumes: - .:/app`); code copied into the image has no editor-side path, so the service's
  `working_dir` is used.
- **Logs show nothing** — the service has not printed anything in its last
  `docker.log_tail` lines yet, or its container was never created (*Start* it).
- **Slow on `D:\` with Docker Desktop** — bind mounts of Windows folders are slow in Docker
  Desktop itself; a project inside WSL is much faster.

## Debugging in a container

Your Python runs in a docker compose service; the editor's debugger attaches to it. Nothing
in your project changes: the editor never edits your compose files or your image.

### Quick start (Django)

1. Open the project folder (the one with `compose.yaml` / `docker-compose.yml`).
2. **Debug → Docker: New Debug Configuration…** → *Django runserver in a container* →
   pick the service (e.g. `web`). A configuration *Docker: web (Django)* is added to
   `.untitled/launch.json` and shown.
3. Set a breakpoint in a view (F9) and press **F5** (choose *Docker: web (Django)* the
   first time).
4. The editor starts the service in **debug mode**, waits until the debugger listens in the
   container and attaches. Open the page in the browser: the editor stops at your breakpoint
   with the call stack, variables, watches and the Debug Console as usual.
5. **Shift+F5** stops debugging. The editor asks whether to run the service **normally
   again** (or keeps it in debug mode, see `debug.docker_after_stop`).

Code changed? Django's auto-reloader is off while debugging (`--noreload`: the debugger can
follow only one process). **Ctrl+Shift+F5** (Debug: Restart) — or *Docker: Restart Debug
Service* — restarts the service with the new code and attaches again.

### What "debug mode" does

*Docker: Run Service in Debug Mode…* (and F5 on a Docker configuration):

- writes a small **compose override** into the editor's cache folder (not your project),
  which replaces the service's command with the same command under debugpy
  (`python -m debugpy --listen 0.0.0.0:5678 manage.py runserver 0.0.0.0:8000 --noreload`)
  and publishes the debug port **on 127.0.0.1 only** — never on all network interfaces:
  whoever reaches the debug port can run any code in the container;
  a service with `network_mode: host` shares your computer's network, so there debugpy
  listens on `127.0.0.1:5678` instead (nothing is published; a configuration whose own
  command listens on `0.0.0.0` is refused with a message). A compose file that publishes
  the debug port on all interfaces or on another computer-visible address (`192.168.…`)
  gets a warning in the Debug Console;
- starts it with `docker compose -f <your compose files> -f <override> up -d <service>`;
- waits until debugpy listens inside the container (the first start may build the image),
  then attaches.

*Docker: Run Service Normally Again* runs `docker compose up -d <service>` with your files
only: the normal command, the debug port closed.

The command picker also offers each service with **its own command under debugpy**: a
`python …` command gets debugpy in front (Django `runserver` also gets `--noreload`);
`pytest`, `celery`, `uvicorn`, `flask` and `django-admin` run as `python -m …`. A command
run through a shell (`sh -c …`), gunicorn or no command at all cannot be wrapped: pick a
template instead and put the command there.

### Templates

| Template | Runs in the container | Then |
|---|---|---|
| Django runserver | `python -m debugpy --listen 0.0.0.0:5678 manage.py runserver 0.0.0.0:8000 --noreload` in the service | attach on 127.0.0.1:5678; the service stays up after you detach |
| The service's own command | its compose `command` with debugpy in front | the same |
| pytest | `python -m debugpy --listen 0.0.0.0:5678 --wait-for-client -m pytest` in a **one-off container** (`docker compose run`) | attach on 127.0.0.1:5679; the container is removed when debugging ends |
| A script | the active file (it must be in a bind mount) the same way | the same |

The one-off runs use port 5679 on your computer, so they work while the service is in
debug mode on 5678. Change the arguments (`pytest -k …`) in the configuration's
`"docker"` → `"command"`.

**The one-off container exists only while it runs.** Its name is `u3k-debug-<service>-…`,
and it is removed as soon as the run ends (pytest finished, or you pressed Shift+F5). To see
it, run `docker ps` **while the debugger is stopped at a breakpoint** or while the tests
run. Afterwards `docker ps -a` no longer lists it, which is intended: nothing is left
behind.

### The configuration

```jsonc
{
  "name": "Docker: web (Django)",
  "type": "python",
  "request": "attach",
  "connect": {"host": "127.0.0.1", "port": 5678},
  "pathMappings": [{"localRoot": "${workspaceFolder}", "remoteRoot": "/app"}],
  "redirectOutput": true,  // the program's output goes to the Debug Console
  "docker": {
    "service": "web",
    "mode": "service",     // "service": the service in debug mode; "run": a one-off container
    "command": ["python", "-m", "debugpy", "--listen", "0.0.0.0:5678",
                "manage.py", "runserver", "0.0.0.0:8000", "--noreload"],
    // "port": 5678,       // debugpy's port inside the container
    // "installDebugpy": true, // pip install debugpy in the container first (see below)
  },
}
```

Without the `"docker"` block it is a plain attach: start the container yourself with
debugpy listening and press F5.

### Paths: `pathMappings`

The debugger sees `/app/catalog/views.py`; the editor has `D:\shop\catalog\views.py`.
**`pathMappings`** connect the two — without them breakpoints never bind. The template
proposes them from the service's **bind mounts** (`volumes: [".:/app"]` → `${workspaceFolder}`
↔ `/app`), most specific first. It also tells you what cannot work:

- a service **without a bind mount** runs code baked into its image — your edits are not
  what runs there, and breakpoints cannot bind: mount the project;
- a **named volume** (`data:/app/data`) has no copy on your computer;
- a working folder outside every mount.

When debugging starts, breakpoints in files outside every `localRoot` are listed in the
Debug Console: *this breakpoint can't bind: the file is not mounted into the container*.

### Projects inside WSL

For a project in `\\wsl.localhost\<distro>\…` docker runs **inside the distribution** (as
for git): the compose file's paths are Linux paths there, and the proposed `localRoot`s are
the editor's `\\wsl.localhost\…` paths. With Docker Desktop (WSL integration on) the debug
port is published on Windows' 127.0.0.1 as well; with an engine installed in the
distribution itself WSL forwards it.

### Library code

By default the debugger shows and stops only in **your own code** ("just my code"). Step
Into on a call into Django steps over it, and the call stack leaves the library frames
out. To step into libraries, turn that off with `"justMyCode": false` in the
configuration in `.untitled/launch.json` (Debug → *Open launch.json*):

```jsonc
{
  "name": "Docker: web (Django)",
  "type": "python",
  "request": "attach",
  "justMyCode": false,        // also stop in and step into Django and other packages
  // … the rest as the template wrote it
}
```

The setting `debug.just_my_code` does the same for every configuration that does not set
it.

Where the library's source comes from:

- **With the container's packages copied** for the language server (*Copy Python packages
  for code intelligence* in the Docker pane, or *Docker: Refresh Container Python
  Packages*): the editor opens the **local copy**, e.g.
  `…\docker-sitepackages\…\0\django\core\handlers\base.py`. It is an ordinary file, so go
  to definition and search work in it.
- **Without a copy:** the source is fetched from the debugger and shown **read-only** in a
  tab such as *base.py (container, read-only)*. The Debug Console then says once how to get
  the copy. Copy the packages, then select the frame again in the Call Stack.
- The Python standard library (`/usr/local/lib/python3.12/…`) is never copied; it always
  opens read-only.

### debugpy missing in the image

The debug command needs **debugpy inside the container**. If the image does not have it,
the editor says so: add `debugpy` to the image's requirements (e.g. a dev requirements file)
and rebuild. For a quick try it offers **Install for this run**: the debug container then
runs `pip install debugpy` each time it starts (needs network; the image and your files stay
as they are) — that is `"installDebugpy": true` in the configuration.

### Settings

`debug.docker_port` (5678), `debug.docker_start_timeout_s` (120),
`debug.docker_after_stop` (`ask` / `restore` / `keep`) — see the
[settings reference](reference/settings.md).

### Not yet

Django's auto-reloader under the debugger (only `--noreload`; restart instead), debugging
child processes (gunicorn workers, Celery prefork), Docker contexts on other machines (the
attach host is always 127.0.0.1).

## Language servers and container packages

When a project runs in **docker compose**, its Python dependencies (Django, DRF, …) often
exist only inside the image — there is no `.venv` on your side. basedpyright, which runs in
the editor, then cannot see them: `from django.http import JsonResponse` is underlined as
*could not be resolved*, completion and hover know nothing about Django, and go to
definition stops at the import.

Untitled 3000 fixes that by **copying the container's packages** to a cache on your
computer and telling basedpyright to read them:

1. Start the copy, in any of these ways:
   - the **Copy Python packages for code intelligence** button in the Docker pane;
   - **Docker: Refresh Container Python Packages** (Command Palette, or Docker menu ▸
     *Copy Python Packages…*);
   - the LSP field in the status bar → *Refresh Container Python Packages*;
   - the offer in the status bar ([below](#the-offer-in-the-status-bar)).

   Nothing is copied until you do one of these the first time.
2. The editor asks the service's Python where its packages are (`site-packages`, and any
   other folder on its `sys.path` that is neither the standard library nor your
   bind-mounted code), then copies them — without `__pycache__` / `*.pyc`. The progress is
   shown in the status bar on the right, as `⇣ web packages 45% (2210 files) — click to
   cancel`, and in the Docker pane's packages line. A small project takes a few seconds.
   **"Click to cancel"** means: click that status-bar text, or the pane's **Cancel
   Copying** button, or run **Docker: Cancel Copying Container Python Packages**. The copy
   stops, the partly copied files are deleted, and the previous copy (if any) stays in use.
3. basedpyright gets the copied folders as `extraPaths` right away — no restart. Imports
   resolve, completion and hover know the library, and **F12** on `JsonResponse` opens
   `django/http/response.py` from the copy. Debugging in a container can use the same files
   to show the library code you step into.

The copied files are for reading: they are what the container has, including compiled
`.so` extensions that only Linux can load (basedpyright only reads their stubs and source).

### Which service

The editor copies from the project's **Python service**:

- the one named in `.untitled/project.json` — `{"docker": {"service": "web"}}` — or in the
  `docker.service` setting;
- else the only service that builds an image (`build:`) or uses a Python image
  (`python:3.12-slim` …);
- else it asks once (*Which service runs the project's Python?*) and remembers your answer
  for the project.

The image must exist: build or start the service once first (`docker compose build web`,
or from the Docker pane). If the service is **running** its own image, the copy comes from
that running container; otherwise a temporary container is created from the image (never
started) and removed again.

### Keeping the copy up to date

The copy is a snapshot. It has to be refreshed when the container's packages change:

- **After a rebuild (new image)** — done for you. When the project opens, when the window
  comes back to the front (at most every `docker.python_packages_check_s` seconds) and after
  a rebuild from the Docker pane, the editor compares the service's image id with the one
  the copy came from (`docker image inspect`, a fraction of a second). A new image is copied
  again by itself (`docker.python_packages_auto_refresh`, on by default; once you copied
  for a project). Going back to an image copied before reuses that copy without copying.
  With auto refresh off the status bar says *the image changed — container packages are
  stale; click to copy them again*.
- **After `pip install` into a running container** (no rebuild — the image id does not
  change, so nothing notices): run **Docker: Refresh Container Python Packages** yourself.
  It copies from the running container, so the new package is included.

Until you refresh, the editor works with the old packages: a newly installed package shows
as an unresolved import, an upgraded one shows its old functions and signatures, a removed
one still resolves. The *Language Servers* tab (status bar → LSP field → *Language
Servers…*) shows what is in use:

```
container packages: web @ image 36b42da15077, copied 2026-11-28 22:41 (5001 files, 53.5 MB)
  container Python 3.12.16 on Linux
  extraPaths: C:\Users\me\AppData\Local\Untitled3000\Cache\docker-sitepackages\…\0
  cache folder: C:\Users\me\AppData\Local\Untitled3000\Cache\docker-sitepackages\…
```

or, after a rebuild with auto refresh off,
`stale — the image changed (now 9f00ba11aa22): run Docker: Refresh Container Python Packages`.

### The offer in the status bar

Take a compose project **without a local `.venv`**. When basedpyright reports an unresolved
import there (open e.g. `catalog/views.py`; the underline under `django.http` appears after a
moment), two things happen:

- The status bar briefly shows *Imports unresolved: this project's packages live in its
  Docker image — click to copy them for code intelligence*.
- A field on the right of the status bar keeps showing **⇣ Copy container packages —
  click** for the rest of the session, even after other messages have replaced the first
  one. The Docker pane's packages line says the same.

Clicking either one starts the first copy; ignoring them copies nothing. The offer goes away
once a copy exists. **Docker: Stop Offering Container Python Packages** turns it off for the
project, and `docker.python_packages_hint: false` turns it off everywhere.

### A local `.venv` as well

basedpyright looks in the copied folders **before** the interpreter's own site-packages, so
a host `.venv` does not shadow the container's packages: the container's version of Django
wins. Packages that exist only in the `.venv` (your linters, test tools) still resolve.

### Python version and platform

basedpyright analyses your code for the Python version and platform of the interpreter it
uses on your side (on Windows: platform `Windows`, so `os.getuid()` or `fcntl` may be
flagged). Editor settings cannot change that — only a configuration file can. The
*Language Servers* tab shows the container's values and, when they differ, the lines to
add, e.g. in `pyproject.toml`:

```toml
[tool.basedpyright]
pythonVersion = "3.12"
pythonPlatform = "Linux"
```

With such a section basedpyright takes its options from the file (e.g. `typeCheckingMode`
— set it there too if you changed it in the editor); the container packages keep working.

### Disk space, where the cache lives, clearing it

A copy takes about as much space as the packages in the container — 50–100 MB for a small
Django app, a few hundred MB for a big stack. Per project the editor keeps one copy per
image version, at most `docker.python_packages_keep` (default 2: the current image and the
previous one, so switching branches back and forth does not copy every time); older ones
are deleted after each copy.

The cache is a folder per project under:

| System | Folder |
|---|---|
| Windows (also for projects inside WSL) | `%LOCALAPPDATA%\Untitled3000\Cache\docker-sitepackages` |
| Linux | `~/.cache/Untitled3000/docker-sitepackages` |
| macOS | `~/Library/Caches/Untitled3000/docker-sitepackages` |

**Docker: Clear Container Python Packages** deletes the current project's copies. The
status bar then says, for example, *Removed the copied Python packages of web (53.5 MB); the
language server no longer uses them*. Afterwards the imports are unresolved again,
automatic refreshes stop, and the offer does not come back until you copy again yourself.
Deleting the whole `docker-sitepackages` folder by
hand (with the editor closed) is safe too: nothing in it is needed — it is rebuilt by the
next refresh.

### Container packages for projects inside WSL

For a project in `\\wsl.localhost\<distro>\…` docker runs **inside the distribution**
(Docker Desktop's WSL integration, or an engine installed there), like git. The packages
come back through `wsl.exe` and are stored in the **Windows** cache, because the language
servers run on Windows. If `docker` is missing in the distribution, turn on Docker
Desktop → Settings → Resources → WSL integration for it.

### Settings

| Setting | Default | |
|---|---|---|
| `docker.service` | `""` | the Python service (also `"docker": {"service": …}` in `.untitled/project.json`) |
| `docker.python_packages_auto_refresh` | `true` | copy again by itself when the image changes (after your first copy) |
| `docker.python_packages_keep` | `2` | copies (image versions) kept per project |
| `docker.python_packages_hint` | `true` | offer the copy (status bar, Docker pane) for unresolved imports |
| `docker.python_packages_check_s` | `30` | how often to check the image when the window comes back to the front |

See also [Code intelligence](language-servers.md) and [Projects inside WSL](wsl.md).
