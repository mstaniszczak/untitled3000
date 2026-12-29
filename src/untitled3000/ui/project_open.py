"""Opening a folder as the window's project without file-system calls on the GUI thread.

``frame.open_folder(root, restore=False)`` (the workspace manager's path) shows the project
at once — title, the Files pane caption, an empty file tree area — and reads what the
project needs in the background: ``.untitled/project.json`` (project settings + ``exclude``)
and the ignore rules (``.gitignore`` files above the root, ``.git/info/exclude``). Back on the
GUI thread (:meth:`ProjectOpener._ready`) it applies the settings layer, creates the
project index (built in the background) and the file tree (listed in the background),
expands the folders the session remembered and lets git / debug know.

Trusted folders (``app.trust``, :mod:`untitled3000.ui.trust`): the background step also
resolves the folder's real path and looks for the programs a ``.venv`` / ``venv`` holds that
the editor would run; the settings layer of an untrusted folder is applied without its
machine settings (``SettingsLoader``) and, when the folder names something to run, the user
is asked once whether to trust it.

On ``\\\\wsl.localhost`` / network shares each of those reads costs milliseconds to tens of
milliseconds; doing them here keeps the first paint and the first tab independent of them
(docs/dev/threading.md "Startup").
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from untitled3000.core import startup_trace as trace
from untitled3000.core.async_bridge import run_async
from untitled3000.core.ignore import IgnoreRules, clean_excludes
from untitled3000.core.paths import display_name, path_key
from untitled3000.core.settings import ProjectLayer, read_project_layer
from untitled3000.core.trust import real_path, venv_programs

if TYPE_CHECKING:
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)


def _log_read_failure(exc: BaseException) -> None:
    log.warning("reading the project settings failed: %s", exc)


@dataclass
class ProjectPrep:
    """What a project needs from disk before its tree / index exist (worker thread)."""

    layer: ProjectLayer
    rules: IgnoreRules
    real: str | None = None  # the folder with symbolic links resolved
    programs: tuple[str, ...] = ()  # programs of its .venv / venv the editor would run


def prepare(root: Path, programs: tuple[str, ...] = ("python",)) -> ProjectPrep:
    """Read project.json and the ignore rules; resolve the folder's real path and find which
    of ``programs`` its virtual environment holds (blocking: run it in the executor)."""
    layer = read_project_layer(root / ".untitled" / "project.json")
    return ProjectPrep(
        layer,
        IgnoreRules.for_root(root, layer.excludes),
        real_path(root),
        venv_programs(root, programs),
    )


def venv_candidates(frame: MainFrame) -> tuple[str, ...]:
    """Programs the editor would take from a project's virtual environment: the
    interpreter and the language servers' programs given by name."""
    out = ["python"]
    servers = frame.app.settings.get("lsp.servers") or {}
    if isinstance(servers, dict):
        for spec in servers.values():
            cmd = spec.get("command") if isinstance(spec, dict) else None
            if isinstance(cmd, list) and cmd and isinstance(cmd[0], str):
                name = cmd[0]
                if name and not ("/" in name or "\\" in name):
                    out.append(Path(name).stem if name.lower().endswith(".exe") else name)
    return tuple(dict.fromkeys(out))


class ProjectOpener:
    """``frame.opener``: the shown project's background preparation."""

    def __init__(self, frame: MainFrame) -> None:
        self.frame = frame
        self._generation = 0
        self._expand: dict[str, list[str]] = {}  # project key → folders to expand when ready
        self._layers: dict[str, ProjectLayer] = {}  # project key → last applied project.json
        self._pending = 0  # preparations in flight
        self._watched: dict[str, Path] = {}  # project key → root whose project.json is watched

    @property
    def pending(self) -> bool:
        """A project is still being prepared (tests wait for this)."""
        return self._pending > 0

    def open(self, root: Path) -> None:
        """Show ``root`` as the project now; its tree, index and settings follow."""
        frame = self.frame
        frame.project_root = root
        frame.app.recent_projects.add(root)
        frame.panes.pane("files").Caption(display_name(root))
        frame.files_pane.set_loading(display_name(root))
        frame.panes.update()
        frame._update_title(frame.active_view())
        self._generation += 1
        gen = self._generation
        app = frame.app

        self._pending += 1
        names = venv_candidates(frame)

        async def work() -> ProjectPrep:
            return await asyncio.get_running_loop().run_in_executor(None, prepare, root, names)

        def done(prep: ProjectPrep) -> None:
            self._pending -= 1
            if gen == self._generation and frame and frame.project_root == root:
                self._ready(root, prep)

        def failed(exc: BaseException) -> None:
            self._pending -= 1
            log.warning("preparing project %s failed: %s", root, exc)
            if gen == self._generation and frame and frame.project_root == root:
                empty = ProjectPrep(
                    ProjectLayer(root / ".untitled" / "project.json", None, []),
                    IgnoreRules.for_root(root, use_ignore_files=False),
                )
                self._ready(root, empty)

        run_async(app.runtime, app.dispatcher, work(), on_done=done, on_error=failed)

    def cached_layer(self, root: Path) -> ProjectLayer | None:
        """``root``'s project.json as applied last (None: not read in this window)."""
        return self._layers.get(path_key(root))

    def cancel(self) -> None:
        """The project was closed / parked before it was ready."""
        self._generation += 1

    def resume_settings(self, root: Path) -> None:
        """A warm project is shown again: its settings layer from the cache at once (no
        read on the GUI thread), then re-read in the background in case project.json
        changed outside the editor meanwhile."""
        frame = self.frame
        loader = frame.app.settings_loader
        cached = self._layers.get(path_key(root))
        loader.set_project_layer(
            cached or ProjectLayer(root / ".untitled" / "project.json", None, [])
        )
        app = frame.app
        app.settings_problems.project_changed()

        async def work() -> ProjectLayer:
            file = root / ".untitled" / "project.json"
            return await asyncio.get_running_loop().run_in_executor(None, read_project_layer, file)

        def done(layer: ProjectLayer) -> None:
            if frame and frame.project_root == root:
                self._layers[path_key(root)] = layer
                loader.set_project_layer(layer)  # notifies only if something changed
                self.sync_excludes(root, layer)
                app.trust.check(frame, root)

        run_async(app.runtime, app.dispatcher, work(), on_done=done, on_error=_log_read_failure)

    # -- .untitled/project.json --------------------------------------------------------------
    def watch_config(self, root: Path) -> None:
        """Watch ``root``'s project.json while the project is open in this window (shown or
        warm); a change reaches every feature at once (``Application.project_config_changed``)."""
        key = path_key(root)
        if key not in self._watched:
            self._watched[key] = root
            self.frame.app.watch_project_config(root)

    def unwatch_config(self, root: Path | None) -> None:
        if root is None:
            return
        found = self._watched.pop(path_key(root), None)
        if found is not None:
            self.frame.app.unwatch_project_config(found)

    def unwatch_all(self) -> None:
        for root in list(self._watched.values()):
            self.unwatch_config(root)

    def config_changed(self, root: Path) -> None:
        """``root``'s project.json changed: its settings layer is read again (in the
        background) when it is the shown project, else when it is shown next."""
        frame = self.frame
        self._layers.pop(path_key(root), None)
        if (
            not frame
            or frame.project_root is None
            or path_key(frame.project_root) != path_key(root)
        ):
            return
        app = frame.app

        async def work() -> ProjectLayer:
            file = root / ".untitled" / "project.json"
            return await asyncio.get_running_loop().run_in_executor(None, read_project_layer, file)

        def done(layer: ProjectLayer) -> None:
            if (
                frame
                and frame.project_root is not None
                and path_key(frame.project_root) == path_key(root)
            ):
                self._layers[path_key(root)] = layer
                app.settings_loader.set_project_layer(layer)  # notifies only if it changed
                app.settings_problems.project_changed()  # ignored keys of an untrusted folder
                self.sync_excludes(root, layer)
                app.trust.check(frame, root)

        run_async(app.runtime, app.dispatcher, work(), on_done=done, on_error=_log_read_failure)

    def layer_of(self, root: Path) -> ProjectLayer | None:
        """The ``project.json`` last read for this window's project ``root`` (None: not read
        yet). The app's settings hold the project layer of one window at a time; this is
        the window's own (as written in the file: nothing held back)."""
        return self._layers.get(path_key(root))

    def sync_excludes(self, root: Path, layer: ProjectLayer) -> None:
        """project.json's ``exclude`` list changed: the project's file index takes new
        ignore rules (built in the background: reading the ignore files is slow on WSL /
        network shares) and rebuilds; the file tree follows."""
        app = self.frame.app
        idx = app.index_of(root)
        if idx is None or layer.data is None:
            return  # no index yet, or an unreadable project.json (keep the last rules)
        excludes = layer.excludes
        if idx.rules.excludes == clean_excludes(excludes):
            return

        async def work() -> IgnoreRules:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, IgnoreRules.for_root, root, excludes)

        def done(rules: IgnoreRules) -> None:
            if app.index_of(root) is idx:
                app.project_index(root, excludes, rules=rules)

        def failed(exc: BaseException) -> None:
            log.warning("reading the ignore rules of %s failed: %s", root, exc)

        run_async(app.runtime, app.dispatcher, work(), on_done=done, on_error=failed)

    def expand_when_ready(self, root: Path | None, rels: list[str]) -> None:
        """Folders to expand in ``root``'s tree (now if the tree exists, else once ready)."""
        if root is None or not rels:
            return
        sb = self.frame.sidebar
        if sb is not None and path_key(sb.root) == path_key(root):
            with trace.span("restore_expand_relative"):
                sb.expand_relative(rels)
        else:
            self._expand[path_key(root)] = list(rels)

    def _ready(self, root: Path, prep: ProjectPrep) -> None:
        from untitled3000.core.ignore import tree_ignored_mode
        from untitled3000.core.project import CONFIG_DIR
        from untitled3000.core.project_state import LOCAL_DIR
        from untitled3000.ui.main_frame import is_hidden
        from untitled3000.ui.sidebar import DEFAULT_IGNORED, Sidebar

        frame = self.frame
        app = frame.app
        with trace.span("project_ready"):
            app.trust.note_folder(root, prep.real, prep.programs)
            app.settings_loader.set_project_layer(prep.layer)  # SettingsChanged → tabs
            self._layers[path_key(root)] = prep.layer
            self.watch_config(root)
            for err in prep.layer.errors:
                app.show_error(f"Settings error: {err.message}")
            app.settings_problems.project_changed()  # check its project.json too
            pindex = app.project_index(root, prep.layer.excludes, rules=prep.rules)
            frame.sidebar = Sidebar(
                frame.files_pane,
                app,
                root,
                on_open=frame.open_file,
                # the project's ignore rules: greyed out / hidden / shown (files.tree_ignored)
                ignored=pindex.is_ignored,
                # never shown: .git, caches, the editor's own .untitled/local; hidden files
                # with files.show_hidden off
                hidden=lambda p, is_dir: (
                    p.name in DEFAULT_IGNORED
                    or (p.name == LOCAL_DIR and p.parent.name == CONFIG_DIR)
                    or (not app.settings.get("files.show_hidden", True) and is_hidden(p))
                ),
                mode=lambda: tree_ignored_mode(app.settings.get("files.tree_ignored", "dim")),
            )
            frame.sidebar.apply_theme(app.theme)
            frame.files_pane.set_content(frame.sidebar)
            rels = self._expand.pop(path_key(root), None)
            if rels:
                frame.sidebar.expand_relative(rels)
            frame.git.project_changed()
            frame.debug.project_changed()
            app.trust.check(frame, root)  # asks (later) when it names programs to run
        trace.mark("project_ready")
