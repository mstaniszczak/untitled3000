# Project configuration (`.untitled/project.json`)

A project is just a folder. The optional file `.untitled/project.json` inside it holds what
is specific to this project. It is JSON with comments (`//`, `/* */`) and trailing commas,
and **every key is optional**.

- **Project: Open Project Settings** (File menu) opens the file. When it does not exist
  yet, the editor creates it with a commented template that lists every key. Uncomment what
  you need.
- **Docker: Configure Project…** (Docker menu) does the same, and fills the `"docker"`
  section from your compose file: the services to choose from, a default service and the
  test command. When the file exists without a `"docker"` section, the command adds one
  (in place of a commented-out `// "docker": …` line, else at the end) and opens the file
  there; your comments and layout stay as they are. If the file is open in a tab, the
  section goes into the tab (**Ctrl+Z** takes it back; save to apply), otherwise it is
  written to the file. With a `"docker"` section already there, the file just opens at it.
  A file with a syntax error is not changed: it opens at the error, and the status bar
  says what is wrong.
- **Saving applies it at once.** This also works for changes made outside the editor (a
  `git pull`, another editor): the file is watched while the project is open. For a project
  inside WSL, an outside change is noticed within about five seconds.
- An existing file is never overwritten — at most the `"docker"` section is added, as above.

`.untitled/project.json` and `.untitled/launch.json` are meant to be committed. Next to them
the editor keeps its own state of the project in a separate folder, which is not.

## The local folder (`.untitled/local/`)

Since 0.7.1 the editor remembers a project **in the project folder**:

| File | What |
|---|---|
| `.untitled/local/session.json` | the project's session: pane layout, tabs, carets, folds, tab groups, floating windows, the tree's open folders, breakpoints and watches |
| `.untitled/local/plugin-storage/<plugin>.json` | what plugins keep per project (only in [trusted folders](settings.md#trusted-folders)) |
| `.untitled/local/history/` | the [local history](local-history.md) of the project's files (versions kept on save, before a reload, before a Git discard) |
| `.untitled/local/.gitignore` | contains `*`: git ignores the whole folder (this file too), so nothing in it is ever committed and your own `.gitignore` is not touched |

So the layout and the tabs move with the folder (rename it, move it, copy it to another
disk — the tabs follow; unsaved changes are found too). The folder is hidden in the Files
tree and never shows up in Go to File, Find in Files or a MicroPython sync.

What stays in the editor's data folder: **unsaved changes** and their undo history (they may
hold text you would not want in the project, and can be large), the window without a project,
your default pane layout and the list of trusted folders. The editor also keeps the session
and the local history there, as before, when the project folder cannot hold it: a network share, a
mapped network drive, a drive root or your home folder, or a folder it cannot write to (the
log then says so once). The first time you open a project with this version its session is
moved into the project by the first save.

### How the editor tells your session from someone else's (signing)

A session file inside a project can come from anywhere: you wrote it, or it arrived with a
repository you cloned, a folder a colleague sent you, an archive you unpacked. A session can
ask for things you did not choose — a pane layout that shows the terminal (which starts a
shell), breakpoint conditions, plugin state, tabs of files elsewhere on your disk or on a
network share. So the editor has to know whether **it** wrote the file.

- **The key.** The first time the editor saves a project session it creates a random secret
  key in its data folder: `project-state.key` (Windows: `%APPDATA%\Untitled3000\`, Linux:
  `~/.local/share/Untitled3000/`, macOS: `~/Library/Application Support/Untitled3000/`).
  The key never leaves that folder: it is not written into any project, not sent anywhere,
  and there is one per installation (per user account on a computer).
- **Signing.** Every time the editor saves `.untitled/local/session.json` it adds a
  `"signature"` line: a checksum (HMAC-SHA256) computed from the whole content of the session
  **and** the key. Anyone can read the signature; nobody can compute a valid one for
  different content without the key.
- **Checking.** When a project is opened, the editor recomputes the checksum. If it matches,
  the session is **yours** — written by this installation and not changed since — and it is
  restored in full, whether or not the folder is trusted. If the signature is missing or
  does not match, the session is **foreign** and the rules below apply.

What signing is **not**: it is not encryption (the session stays a readable JSON file — do
not put it in a public repository if your open tabs are private; the folder ignores itself
for git for that reason), and it does not say *who* wrote a foreign session, only that this
installation did not.

When your own session counts as foreign, and what to do:

| Situation | Why | What happens / what to do |
|---|---|---|
| You copied or synced the project to **another computer** (or another user account) | that installation has a different key | restored as foreign once; [trust the folder](settings.md#trusted-folders) to get the layout too. The next save signs it with that computer's key, and from then on it is that computer's own |
| You **reinstalled** the editor or deleted its data folder | the key is gone; a new one is created | every project's session is foreign once, then signed again by the next save. To avoid this, keep `project-state.key` when you move or back up the data folder |
| You **edited `session.json` by hand** | the content no longer matches the signature | foreign once; the next save signs what was restored |
| The key file is damaged (empty, cut short) | no valid key | the editor replaces it with a new key; until then it keeps sessions in its data folder instead of writing unsigned ones into projects |

A foreign session never becomes yours by itself: the editor signs only what it actually
restored (for an untrusted folder that is the reduced, safe part), never the foreign file as
it was.

**Cloned repositories and other sessions you did not write.** A session your installation
did not sign is *foreign*:

- If the editor also has your own copy of the project's session (in its data folder), yours
  is used and kept — a foreign file never replaces it, whatever it claims.
- In a folder that is **not trusted**, a foreign session restores **only views**: the tabs of
  files inside the project with their carets, folds and tab groups, floating editor windows
  and the tree's open folders. It does not restore the pane layout (your default is used, so
  no terminal starts), breakpoints, watches or the last debug configuration, plugins' pane
  and tab state, preview-only tabs (they open as text), or tabs of files outside the project.
- In a **trusted** folder it also restores the pane layout, debug state and plugins' state
  (trusting a folder means trusting what is in it) — but still never tabs outside the
  project, on network shares or naming devices, and never unsaved text of another project.
- A session file the editor cannot read (damaged, far too large) is ignored and left where it
  is; the next save replaces it.

If `.untitled` or `.untitled/local` is a link or junction to another folder, the editor
does not use it: the session and plugin storage stay in its data folder.

**Plugin storage in trusted folders:** trusting a folder also means using the plugin state
stored in it — a `.untitled/local/plugin-storage/` file that was force-added to git or came
with a pull is read in place of the copy in the editor's data folder.

**A session file someone force-added to git:** the folder's `.gitignore` cannot hide a file
git already tracks, so git shows `.untitled/local/session.json` as modified after every save.
Remove it from the repository (`git rm --cached .untitled/local/session.json`) to stop that.

## All keys

```jsonc
{
  "name": "shop",                       // shown in the title bar and the project list
  "exclude": ["node_modules", "dist"],  // hidden from the Files pane, Goto Anything, Find in Files
  "python": ".venv",                    // the Python that runs and debugs the project
  "settings": { "editor": { "tab_size": 2 } },           // project settings
  "syntax": { "python": { "editor": { "rulers": [88] } } }, // per-syntax project settings
  "terminal": { "default_profile": "wsl", "claude_profile": "claude" },
  "micropython": { "sync_root": "esp32" },
  "review": { "critical_paths": ["src/payments/**"], "sensitive_calls": ["send_email"] },
  "docker": {
    "service": "web",
    "test_command": "pytest -q",
    "compose_files": ["../deploy/docker-compose.yml"],
    "project_directory": "../deploy",
    "env_files": ["../deploy/.env"],
    "project_name": "shop",
    "profiles": ["dev"],
  },
}
```

| Key | What it does | More |
|---|---|---|
| `name` | The display name (default: the folder name). | |
| `exclude` | gitignore-style patterns hidden from the Files pane, the file index and search. `.gitignore` is used anyway. | [Settings](settings.md#per-project-settings) |
| `python` | The project's interpreter for running and debugging: a venv folder, a path or a command. Default: `.venv` / `venv`, then `python` on `PATH`. | [Debugging](debugging.md#which-python) |
| `settings` | Any setting, for this project only. It wins over your user settings. A setting at the top of the file (e.g. `"files"`) is not read; the settings check says so. | [Settings](settings.md#precedence) |
| `syntax` | Per-syntax settings for this project. | [Settings](settings.md) |
| `terminal` | `default_profile`: the profile new terminals start with. `claude_profile`: the one Claude Code uses. | [Terminal](terminal.md) |
| `claude` | Only `config_dir`: Claude Code's configuration folder for this project's Claude Code terminals (another login). The other `claude.*` settings (presets …) go into `"settings"`. | [Claude Code](claude-code.md) |
| `micropython` | `port`, `baudrate`, `sync_root`, `device_root`, `sync_exclude` … for this project. | [MicroPython](micropython.md#settings) |
| `review` | Your own rules for the review assist's risk triage: `critical_paths` (glob patterns; a hunk in such a file is at least *sensitive*), `sensitive_calls` (names of calls or imports that are *sensitive*: `send_email`, `billing.*`, `payments.charge`), `test_paths` (recorded; see the guide). They only ever raise a hunk's risk, never lower it, and run nothing, so they apply in a folder you have not trusted too. | [Risk triage](review-assist.md#risk-triage) |
| `docker` | docker compose options, see below. | [Docker](docker.md) |

Keys that choose a program — `"python"`, `"claude": {"config_dir"}` and the settings of
the scope *machine* inside `"settings"` (`search.rg_path`, `git.path`, language server
commands, terminal profiles …) — apply only when you **trust** the folder; otherwise they
are ignored and the Problems pane says so. See [Trusted folders](settings.md#trusted-folders).

### `"docker"`

| Key | What it does | Default |
|---|---|---|
| `service` | The project's main service. *Open Shell*, *Run Tests in Container*, the container packages for the language server and the debug pickers use it first. | the only service, else the first running one |
| `test_command` | What *Docker: Run Tests in Container* runs, in the project's folder inside the container. | setting `docker.test_command` (`pytest`) |
| `compose_files` | The compose files to use instead of compose's own choice. Several files are merged in order. A path can be relative to the project, absolute, or `~/…`. **It may point outside the project**, for example to a separate deployment repository. | `compose.yaml` / `docker-compose.yml` (plus its `*.override.*`) in the project |
| `project_directory` | `docker compose --project-directory`: the folder that relative paths in the compose file start from. | the first compose file's folder |
| `env_files` | `docker compose --env-file`: variables for the compose file itself (not for the containers; those are `env_file:` in the compose file). | `.env` in the project directory |
| `project_name` | `docker compose -p`. Set it to the name your own scripts use, so you see the same containers. | the project directory's name |
| `profiles` | Compose profiles to enable. | none |

Paths in `compose_files`, `project_directory` and `env_files`:

- On Windows, Linux and macOS a relative path is relative to the project folder.
- For a project **inside WSL** (`\\wsl.localhost\<distro>\…`) docker runs in the
  distribution, so the paths are Linux paths there: `../deploy/compose.yml`,
  `/home/you/deploy/compose.yml` or `~/deploy/compose.yml`. A `\\wsl.localhost\…` path of
  the same distribution and a `C:\…` path (as `/mnt/c/…`) work too. `~` is the home folder
  the project lies in (`/home/<you>`). For a project outside `/home/<user>`, write the full
  path.

### Example: compose files in a separate repository

The code is in `~/projects/acme/api`. The compose file, its env files and the build
scripts live in a deployment repository. The compose file is used from
`~/projects/acme/stack/docker-compose.yml`, and that compose file mounts the code with
`../api:/app`. Open `~/projects/acme/api` as the project and write:

```jsonc
// ~/projects/acme/api/.untitled/project.json
{
  "docker": {
    "compose_files": ["../stack/docker-compose.yml"],
    "service": "api",
    "test_command": "python manage.py test",
  },
}
```

How the parts fit together:

- Compose resolves the compose file's relative paths (`../api`, build contexts) against
  the compose file's folder, as it does when you run `docker compose` there.
- The default project name is that folder's name (`stack`), so the editor sees the same
  containers as your `make` / `docker compose` commands in that folder. If your scripts use
  `-p` or `COMPOSE_PROJECT_NAME`, set `project_name` to the same value.
- The editor maps paths through the bind mount (`../api` → `/app`). Shell, Run Tests,
  debugging (`pathMappings`) and the container packages therefore work for the project's
  files, although the compose file is elsewhere.
- One-time setup scripts of the deployment repository (copying files, cloning) stay yours
  to run. The editor only runs `docker compose` commands.

If the named file does not exist, the Docker pane says which path it tried.
