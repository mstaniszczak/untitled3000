"""Settings problems as diagnostics: unknown keys, wrong types, missing themes.

``app.settings_problems`` (:class:`SettingsProblems`).

The settings files — the user file, ``<config>/syntax/*.jsonc`` and the project's
``.untitled/project.json`` — are checked with :mod:`untitled3000.core.settings_check` after
the window is up, whenever one of them is saved, when the project changes and when plugins
change the known settings. Reading and checking run on the runtime's executor; the results
come back through the Dispatcher into one app-wide :class:`~core.diagnostics.DiagnosticStore`
(server ``"settings"``):

* the Problems pane of every window lists them (``ProblemsPane.add_store``);
* an open settings file shows them as squiggles at the key (``LspBridge.repaint``) and
  Ctrl+K, Ctrl+I at the caret shows the message; edits move them until the next save;
* after startup and after saving a settings file, a status-bar notice "settings: 3 problems
  — click to see" opens the Problems pane (only problems not reported before, on a project
  switch).

Nothing here ever rejects a file: the loader applies the valid keys regardless.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.async_bridge import Cancellable
from untitled3000.core.disposable import Disposable
from untitled3000.core.events import SettingsChanged

if TYPE_CHECKING:
    from untitled3000.core import settings_check as sc
    from untitled3000.core.diagnostics import DiagnosticStore
    from untitled3000.ui.app import Application
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

SERVER = "settings"  # the diagnostics' "server" (and source) in the store
STARTUP_DELAY = 1.5  # s after start(): the window is up and the session restored
DEBOUNCE = 0.15  # s: several triggers (save + SettingsChanged) → one check
NOTICE_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class CheckInput:
    """What one check needs, gathered on the GUI thread (cheap)."""

    default_file: Path
    user_file: Path
    syntax_dir: Path  # <config>/syntax: its *.jsonc files are listed in the worker
    project_file: Path | None
    theme_dirs: tuple[Path, ...]
    plugin_tree: dict[str, Any]
    open_namespaces: tuple[str, ...]
    project_trusted: bool = True  # False: the project file's machine settings are ignored
    aliases: dict[str, str] = field(default_factory=dict[str, str])  # plugins' (API 1.8.0)


def theme_names(dirs: Iterable[Path]) -> set[str]:
    """Names of the themes in ``dirs`` (``<name>.jsonc``)."""
    out: set[str] = set()
    for d in dirs:
        try:
            out.update(p.stem for p in d.glob("*.jsonc") if p.is_file())
        except OSError:
            continue
    return out


def run_check(inp: CheckInput) -> dict[Path, list[sc.SettingsProblem]]:
    """Read and check every file (blocking: run it on the executor). Missing files have no
    problems; an unreadable one is one problem at its start."""
    from untitled3000.core import settings_check as sc  # not on the startup path
    from untitled3000.core.syntax import all_syntaxes

    schema = sc.build_schema(
        sc.default_tree_from_text(inp.default_file.read_text(encoding="utf-8-sig")),
        plugin_tree=inp.plugin_tree,
        open_namespaces=inp.open_namespaces,
        syntaxes=[s.id for s in all_syntaxes()],
        aliases=inp.aliases,
    )
    themes = theme_names(inp.theme_dirs)
    files: list[tuple[Path, str]] = [(inp.user_file, "settings")]
    if inp.syntax_dir.is_dir():
        for p in sorted(inp.syntax_dir.glob("*.jsonc")):
            files.append((p, "syntax"))
    if inp.project_file is not None:
        files.append((inp.project_file, "project"))
    out: dict[Path, list[sc.SettingsProblem]] = {}
    for path, kind in files:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            out[path] = []
            continue
        except (OSError, UnicodeDecodeError) as e:
            out[path] = [
                sc.SettingsProblem(
                    f"cannot read the file: {e}", "", 0, 0, 0, 0, 0, 0, sc.ERROR, "parse"
                )
            ]
            continue
        out[path] = sc.check_settings_text(
            text,
            schema,
            kind="syntax" if kind == "syntax" else "project" if kind == "project" else "settings",
            theme_names=themes,
            trusted=kind != "project" or inp.project_trusted,
        )
    return out


def _fingerprint(path: Path, p: sc.SettingsProblem) -> tuple[str, str, str]:
    return (str(path).casefold(), p.key, p.message)


class SettingsProblems:
    def __init__(self, app: Application) -> None:
        self.app = app
        self._store: DiagnosticStore | None = None
        self._timer: Cancellable | None = None
        self._pending_notify: str | None = None  # "all" | "new" | None
        self._generation = 0
        self._reported: set[tuple[str, str, str]] = set()  # problems a notice already named
        self.last: dict[Path, list[sc.SettingsProblem]] = {}
        self.running = False  # a check is on its way (tests)
        self._subs: list[Disposable] = [
            app.bus.on(SettingsChanged, self._on_settings_changed, owner="settings_problems")
        ]

    @property
    def store(self) -> DiagnosticStore:
        """The diagnostics of the settings files (created on first use: keeps startup lean)."""
        if self._store is None:
            from untitled3000.core.diagnostics import DiagnosticStore

            self._store = DiagnosticStore()
            for w in self.app.windows:
                self.attach_window(w)
        return self._store

    def attach_window(self, frame: MainFrame) -> None:
        """A window lists and paints the settings problems (once there are any)."""
        if self._store is not None and frame:
            frame.problems.add_store(self._store)
            frame.lsp.watch_store(self._store)

    @property
    def count(self) -> int:
        return sum(len(v) for v in self.last.values())

    # -- triggers ---------------------------------------------------------------------------
    def start(self) -> None:
        """After the window is up: the first check, with a notice when something is wrong."""
        self.schedule(notify="all", delay=STARTUP_DELAY)

    def file_saved(self) -> None:
        """A settings file was saved (``Application.on_file_saved``)."""
        self.schedule(notify="all")

    def project_changed(self) -> None:
        self.schedule(notify="new")

    def _on_settings_changed(self, evt: SettingsChanged) -> None:
        # the plugins layer (defaults of contributed settings) changes the schema
        if self._store is not None or self.last:
            self.schedule(notify=None)

    def schedule(self, *, notify: str | None, delay: float = DEBOUNCE) -> None:
        order = {None: 0, "new": 1, "all": 2}
        if order[notify] > order[self._pending_notify]:
            self._pending_notify = notify
        if self._timer is not None:
            self._timer.cancel()
        self._timer = self.app.dispatcher.call_later(delay, self._run)

    # -- checking ---------------------------------------------------------------------------
    def _input(self) -> CheckInput:
        app = self.app
        loader = app.settings_loader
        plugin_tree = dict(app.settings.layer("plugins").general)
        plugins = getattr(app, "plugins", None)
        names = tuple(getattr(plugins, "records", {}) or {}) if plugins is not None else ()
        return CheckInput(
            default_file=loader.default_file,
            user_file=loader.user_file,
            syntax_dir=loader.user_syntax_dir,
            project_file=loader.project_file,
            theme_dirs=tuple(app.theme_dirs()),
            plugin_tree=plugin_tree,
            open_namespaces=tuple(n for n in names if n not in plugin_tree),
            project_trusted=loader.project_trusted(),
            aliases=app.settings.aliases,
        )

    def _run(self) -> None:
        self._timer = None
        if not self.app.runtime.running:
            return
        notify, self._pending_notify = self._pending_notify, None
        self._generation += 1
        gen = self._generation
        inp = self._input()
        self.running = True
        fut = self.app.runtime.run_blocking(run_check, inp)

        def done(f: Any) -> None:
            def apply() -> None:
                if gen != self._generation:
                    return  # a newer check is on its way
                self.running = False
                try:
                    result = f.result()
                except Exception:
                    log.exception("settings check failed")
                    return
                self._apply(result, notify)

            self.app.dispatcher.post(apply)

        fut.add_done_callback(done)

    def _apply(self, result: dict[Path, list[sc.SettingsProblem]], notify: str | None) -> None:
        from untitled3000.core.diagnostics import Diagnostic, Severity
        from untitled3000.core.textpos import Pos, Span
        from untitled3000.core.uris import path_to_uri, uri_key

        store = self.store
        seen: set[str] = set()
        for path, problems in result.items():
            uri = path_to_uri(str(path))
            seen.add(uri_key(uri))
            diags = [
                Diagnostic(
                    Span(Pos(p.line, p.col), Pos(p.end_line, p.end_col)),
                    p.message,
                    Severity(p.severity),
                    source=SERVER,
                    code=p.code,
                    server=SERVER,
                )
                for p in problems
            ]
            store.set(uri, SERVER, diags)
        for uri in list(store.uris()):
            if uri_key(uri) not in seen:
                store.set(uri, SERVER, [])  # e.g. the project file of the previous project
        self.last = result
        prints = {_fingerprint(path, p) for path, ps in result.items() for p in ps}
        if notify == "all" or (notify == "new" and prints - self._reported):
            self._notice(self.count)
        if notify is not None:
            self._reported = prints

    def _notice(self, count: int) -> None:
        frame = self.app.active_window()
        if frame is None or not frame:
            return
        if count == 0:
            return
        from untitled3000.core.settings_check import summary

        frame.set_status_action(
            summary(count), lambda: self.show(frame), timeout=NOTICE_TIMEOUT_S, polite=True
        )

    def show(self, frame: MainFrame | None = None) -> None:
        """The click on the notice: the Problems pane, with the settings problems."""
        frame = frame if frame is not None and frame else self.app.active_window()
        if frame is None:
            return
        frame.run_command("view.show_problems", None, "menu")

    # -- editor views ------------------------------------------------------------------------
    def for_uri(self, uri: str) -> tuple[Any, ...]:
        """The settings diagnostics of a file (none before the first check)."""
        return self._store.get(uri) if self._store is not None else ()

    def close(self) -> None:
        for s in self._subs:
            s.dispose()
        self._subs.clear()
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
