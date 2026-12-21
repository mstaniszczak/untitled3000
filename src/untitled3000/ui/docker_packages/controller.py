"""Container Python packages for the language servers — the app-level controller.

One :class:`PackagesController` per :class:`~untitled3000.ui.app.Application` (the cache and
the language servers are app-wide; every window provides the same object as
``frame.ext.get("docker_sitepackages")``). Per project it knows the compose file, the
consent (``project.json`` in the cache), the copy in use and a running copy job, and it

* points the project's basedpyright at the copy (``LspHub.set_overlay``: no restart);
* checks the service's image when the project is shown, when the window comes back to the
  front (``docker.python_packages_check_s``) and on :meth:`image_changed` (the Docker pane
  after a rebuild); a new image → the copy for it (already cached, or a new copy with
  ``docker.python_packages_auto_refresh``), else "stale";
* runs :func:`~untitled3000.services.docker.sitepackages.refresh` on the AsyncRuntime with
  progress in the status field (click = cancel); results come back through the Dispatcher;
* offers the first copy once (``docker.python_packages_hint``) when basedpyright reports an
  unresolved import in a compose project without a local venv — never copies on its own
  before the user asked once;
* answers the debugger: :meth:`local_path` maps a container path to the cached file.

Everything here runs on the GUI thread; file system work goes to the runtime's executor.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import logging
import sys
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core import docker_packages as dp
from untitled3000.core.async_bridge import run_async
from untitled3000.core.paths import cache_dir, path_key

if TYPE_CHECKING:
    from untitled3000.core.disposable import Disposable
    from untitled3000.services.docker.cli import DockerCli
    from untitled3000.services.docker.sitepackages import PackagesCache, RefreshResult
    from untitled3000.ui.app import Application
    from untitled3000.ui.lsp.hub import ProjectLsp
    from untitled3000.ui.main_frame import MainFrame

log = logging.getLogger(__name__)

STATUS_FIELD = "docker_packages"
REFRESH_COMMAND = "docker.refresh_python_packages"
REFRESH_TITLE = "Docker: Refresh Container Python Packages"
NOTICE_TIMEOUT_S = 30.0

_controllers: weakref.WeakKeyDictionary[Any, PackagesController] = weakref.WeakKeyDictionary()


def existing(app: Application) -> PackagesController | None:
    """The application's controller if one was created (no side effects)."""
    return _controllers.get(app)


def controller(app: Application) -> PackagesController:
    """The application's controller (created with the first window)."""
    c = _controllers.get(app)
    if c is None:
        c = _controllers[app] = PackagesController(app)
        c.attach_existing()
    return c


@dataclass
class ProjectPackages:
    root: Path
    loaded: bool = False
    load_started: bool = False
    loading: list[Callable[[], None]] = field(default_factory=list)  # run after loading
    has_compose: bool = False
    has_venv: bool = False
    configured_service: str = ""  # .untitled/project.json "docker": {"service": …}
    config: Any = None  # core.docker.ProjectDocker of project.json (compose files …)
    state: dp.ProjectState = field(default_factory=dp.ProjectState)
    active: dp.Manifest | None = None
    copy_dir: Path | None = None
    current_image: str | None = None
    job: concurrent.futures.Future[Any] | None = None
    service: str = ""  # of the running job
    progress: str = ""
    problem: str = ""
    last_check: float = 0.0
    told_stale: str = ""  # image id the user was told about
    offer: bool = False  # unresolved imports seen this session: the copy is offered
    started_at: float = 0.0


def read_project_config(root: Path) -> dict[str, Any]:
    """Whether the project uses compose (its files may lie outside it) and its
    ``"docker": {"service": …}`` (blocking: reads project.json and the compose files)."""
    import os

    from untitled3000.core.docker import compose_file_present, read_project_docker

    _raw, docker = read_project_docker(root)
    return {
        "compose": compose_file_present(root, docker, os.environ),
        "service": docker.service,
        "config": docker,
    }


class PackagesController:
    def __init__(self, app: Application) -> None:
        self.app = app
        self.docker_argv: list[str] | None = None  # tests: [python, fake_docker.py, state]
        self._cache: PackagesCache | None = None
        self.projects: dict[str, ProjectPackages] = {}
        self._store_subs: dict[int, Disposable] = {}  # id(ProjectLsp) → diagnostics sub
        hub = app.lsp
        hub.detail_providers.append(self.detail_lines)
        hub.menu_providers.append(self.menu_entries)
        hub.listeners.append(self._on_lsp_project)
        from untitled3000.core.events import ProjectConfigChanged

        self._config_sub = app.bus.on(ProjectConfigChanged, self._config_changed)

    # -- plumbing ---------------------------------------------------------------------------
    @property
    def cache(self) -> PackagesCache:
        if self._cache is None:
            from untitled3000.services.docker.sitepackages import PackagesCache

            self._cache = PackagesCache(cache_dir() / dp.CACHE_DIR_NAME)
        return self._cache

    def setting(self, key: str, default: Any) -> Any:
        value = self.app.settings.get(f"docker.{key}", default)
        return default if value is None else value

    def cli(self, root: Path) -> DockerCli:
        """The project's docker CLI: the Docker pane's (it follows project.json), else one
        from the project.json read when the project was loaded — compose files, project
        directory, env files and project name apply either way."""
        from untitled3000.services.docker.cli import DockerCli

        known_info = self.known(root)
        config = known_info.config if known_info is not None else None
        docker = self.docker_argv
        if docker is not None:  # tests: the fake
            return DockerCli.for_project(root, config, docker=docker)
        for window in [w for w in self.app.windows if w]:  # app-wide: any window's pane
            pane = window.ext.get("docker") if window.ext.has("docker") else None
            known = pane.cli_for(root) if pane is not None else None
            if known is not None:  # docker_path + project.json files / profiles
                return known
        from untitled3000.services.docker import docker_command

        prefix = docker_command(str(self.setting("docker_path", "") or ""))
        return DockerCli.for_project(root, config, docker=prefix)

    def info(self, root: Path) -> ProjectPackages:
        key = path_key(root)
        info = self.projects.get(key)
        if info is None:
            info = self.projects[key] = ProjectPackages(root)
        return info

    def known(self, root: Path | None) -> ProjectPackages | None:
        return self.projects.get(path_key(root)) if root is not None else None

    def _blocking[T](self, fn: Callable[..., T], *args: Any, then: Callable[[T], None]) -> None:
        async def work() -> T:
            import asyncio

            return await asyncio.to_thread(fn, *args)

        run_async(self.app.runtime, self.app.dispatcher, work(), on_done=then)

    def windows_of(self, root: Path) -> list[MainFrame]:
        key = path_key(root)
        return [
            w
            for w in list(self.app.windows)
            if w and w.project_root is not None and path_key(w.project_root) == key
        ]

    def _tell(self, root: Path, message: str, *, error: bool = False) -> None:
        for w in self.windows_of(root):
            if error:
                w.show_error(message)
            else:
                w.set_status_message(message, timeout=8)

    # -- loading ----------------------------------------------------------------------------
    def ensure_loaded(self, info: ProjectPackages, then: Callable[[], None] | None = None) -> None:
        if info.loaded:
            if then is not None:
                then()
            return
        if then is not None:
            info.loading.append(then)
        if info.load_started:
            return
        info.load_started = True
        root, cache = info.root, self.cache

        def load() -> dict[str, Any]:
            from untitled3000.services.lsp.servers import find_venv

            return {
                **read_project_config(root),
                "venv": find_venv(root) is not None,
                "state": cache.read_state(root),
                "active": cache.active(root),
            }

        self._blocking(load, then=lambda data: self._loaded(info, data))

    def _loaded(self, info: ProjectPackages, data: dict[str, Any]) -> None:
        info.loaded = True
        info.has_compose = bool(data["compose"])
        info.has_venv = bool(data["venv"])
        info.configured_service = str(data["service"])
        info.config = data["config"]
        info.state = data["state"]
        active = data["active"]
        if active is not None:
            self._use(info, active[0], active[1])
        callbacks, info.loading = info.loading, []
        for cb in callbacks:
            cb()
        self._refresh_ui(info)

    def _config_changed(self, ev: Any) -> None:
        """project.json changed: the compose files and ``"docker": {"service": …}`` are
        read again at once (the next copy uses them)."""
        info = self.known(ev.root)
        if info is None or not info.loaded:
            return
        root = info.root

        def got(data: dict[str, Any]) -> None:
            info.has_compose = bool(data["compose"])
            info.configured_service = str(data["service"])
            info.config = data["config"]
            self._refresh_ui(info)

        self._blocking(read_project_config, root, then=got)

    # -- workspace / window events ------------------------------------------------------------
    def project_shown(self, root: Path | None) -> None:
        if root is None:
            return
        info = self.info(root)
        self.ensure_loaded(info, lambda: self.check(info, "open"))
        for w in self.windows_of(root):
            self._show_field(w, info)

    def window_activated(self, frame: MainFrame) -> None:
        info = self.known(frame.project_root)
        if info is None or not info.loaded:
            return
        every = float(self.setting("python_packages_check_s", 30) or 0)
        if every > 0 and time.monotonic() - info.last_check >= every:
            self.check(info, "focus")

    def image_changed(self, root: Path) -> None:
        """The service may have a new image (the Docker pane rebuilt it): check now."""
        info = self.info(root)
        self.ensure_loaded(info, lambda: self.check(info, "rebuild"))

    # -- the image check ----------------------------------------------------------------------
    def check(self, info: ProjectPackages, reason: str) -> None:
        """Compare the service's image with the copy in use (one ``docker image inspect``)."""
        m = info.active
        if not info.has_compose or m is None or not m.image_ref or info.job is not None:
            return
        info.last_check = time.monotonic()
        from untitled3000.services.docker import sitepackages as sp

        def done(image: str | None) -> None:
            self._checked(info, image, reason)

        def failed(e: BaseException) -> None:
            log.debug("docker packages: image check failed: %s", e)
            info.current_image = None
            self._refresh_ui(info)

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            sp.current_image(self.cli(info.root), m.image_ref),
            on_done=done,
            on_error=failed,
        )

    def _checked(self, info: ProjectPackages, image: str | None, reason: str) -> None:
        info.current_image = image
        m = info.active
        if m is None or image is None or image == m.image_id:
            self._refresh_ui(info)
            return
        root, cache = info.root, self.cache

        def found(hit: tuple[dp.Manifest, Path] | None) -> None:
            if hit is not None:  # back to an image copied before: use that copy
                self._use(info, *hit)
                self._refresh_ui(info)
                return
            if info.state.enabled and bool(self.setting("python_packages_auto_refresh", True)):
                log.info("docker packages: %s has a new image (%s): refreshing", root, reason)
                self.start(info, m.service, manual=False)
                return
            self._refresh_ui(info)
            if info.told_stale != image:
                info.told_stale = image
                for w in self.windows_of(root):
                    w.set_status_action(
                        f"The {m.service} image changed — container packages are stale; "
                        "click to copy them again",
                        lambda w=w: self.refresh(w),
                        timeout=NOTICE_TIMEOUT_S,
                    )

        self._blocking(cache.active, root, image, then=found)

    # -- refreshing ---------------------------------------------------------------------------
    def refresh(self, frame: MainFrame) -> None:
        """``docker.refresh_python_packages``: copy the packages of the project's Python
        service (asks which service when several qualify)."""
        root = frame.project_root
        if root is None:
            frame.set_status_message("Open the folder with the compose file first")
            return
        info = self.info(root)
        self.ensure_loaded(info, lambda: self._refresh_loaded(frame, info))

    def _refresh_loaded(self, frame: MainFrame, info: ProjectPackages) -> None:
        if not info.has_compose:
            frame.set_status_message("No compose file (compose.yaml, docker-compose.yml) here")
            return
        if info.job is not None:
            frame.set_status_message("The container packages are being copied already")
            return
        configured = (
            info.configured_service or str(self.setting("service", "") or "") or info.state.service
        )
        if configured:
            self.start(info, configured, manual=True)
            return

        def picked(project: Any) -> None:
            pick = dp.pick_service(project)
            if pick.service:
                self.start(info, pick.service, manual=True)
            elif pick.candidates:
                self._ask_service(frame, info, pick.candidates)
            else:
                frame.show_error(f"Container packages: {pick.problem}")

        run_async(
            self.app.runtime,
            self.app.dispatcher,
            self.cli(info.root).config(),
            on_done=picked,
            on_error=lambda e: frame.show_error(f"Container packages: {e}"),
        )

    def _ask_service(self, frame: MainFrame, info: ProjectPackages, names: tuple[str, ...]) -> None:
        from untitled3000.ui.palette import QuickItem

        def chosen(item: QuickItem) -> None:
            name = str(item.payload)
            self._save_state(info, info.state.with_(service=name))
            self.start(info, name, manual=True)

        frame.quick_panel().show(
            [QuickItem(n, "compose service", n) for n in names],
            chosen,
            placeholder="Which service runs the project's Python? (remembered for the project)",
        )

    def start(self, info: ProjectPackages, service: str, *, manual: bool) -> None:
        from untitled3000.services.docker import sitepackages as sp

        if info.job is not None:
            return
        root = info.root
        dispatcher = self.app.dispatcher
        key = path_key(root)
        info.problem = ""
        info.offer = False  # taken up
        info.service = service
        info.progress = f"{service}: starting"
        info.started_at = time.monotonic()

        def stage(text: str) -> None:  # loop thread
            dispatcher.post_latest(("docker-packages-stage", key), lambda: self._stage(info, text))

        def progress(files: int, size: int, total_files: int | None, total: int | None) -> None:
            dispatcher.post_latest(
                ("docker-packages-progress", key),
                lambda: self._progress(info, files, size, total_files, total),
            )

        keep = int(self.setting("python_packages_keep", 2) or 1)
        info.job = run_async(
            self.app.runtime,
            dispatcher,
            sp.refresh(
                self.cli(root), root, self.cache, service, keep=keep, progress=progress, stage=stage
            ),
            on_done=lambda res: self._done(info, res, manual),
            on_error=lambda e: self._failed(info, e),
        )
        self._refresh_ui(info)

    def _stage(self, info: ProjectPackages, text: str) -> None:
        if info.job is None:
            return
        info.progress = f"{info.service}: {text}"
        self._refresh_ui(info)

    def _progress(
        self,
        info: ProjectPackages,
        files: int,
        size: int,
        total_files: int | None,
        total: int | None,
    ) -> None:
        if info.job is None:
            return
        if total:
            pct = min(100, size * 100 // max(total, 1))
            info.progress = f"{info.service} packages {pct}% ({files} files)"
        else:
            info.progress = f"{info.service} packages: {files} files, {dp.human_size(size)}"
        self._refresh_ui(info)

    def _done(self, info: ProjectPackages, res: RefreshResult, manual: bool) -> None:
        info.job = None
        info.progress = ""
        info.current_image = res.manifest.image_id
        info.told_stale = ""
        self._use(info, res.manifest, res.copy_dir)
        if not info.state.enabled or info.state.service != res.manifest.service:
            self._save_state(info, info.state.with_(enabled=True, service=res.manifest.service))
        m = res.manifest
        secs = time.monotonic() - info.started_at
        how = "" if manual else " (the image changed)"
        self._tell(
            info.root,
            f"Container packages of {m.service} copied{how}: {m.files} files, "
            f"{dp.human_size(m.bytes)} in {secs:.1f} s — the language server uses them now",
        )
        self._refresh_ui(info)

    def _failed(self, info: ProjectPackages, e: BaseException) -> None:
        info.job = None
        info.progress = ""
        info.problem = str(e) or type(e).__name__
        log.warning("docker packages: copying for %s failed: %s", info.root, info.problem)
        self._tell(info.root, f"Copying the container packages failed: {info.problem}", error=True)
        self._refresh_ui(info)

    def cancel(self, root: Path | None) -> bool:
        info = self.known(root)
        if info is None or info.job is None:
            return False
        info.job.cancel()  # kills docker, removes the partial copy (services/docker)
        info.job = None
        info.progress = ""
        self._tell(info.root, "Copying the container packages was cancelled")
        self._refresh_ui(info)
        return True

    def clear(self, frame: MainFrame) -> None:
        """``docker.clear_python_packages``: forget this project's copies and the consent."""
        root = frame.project_root
        if root is None:
            frame.set_status_message("No project")
            return
        info = self.info(root)
        self.cancel(root)
        cache = self.cache

        def wipe() -> int:
            size = cache.size(root)
            cache.clear(root)
            return size

        service = info.active.service if info.active is not None else info.state.service

        def wiped(size: int) -> None:
            info.active = info.copy_dir = info.current_image = None
            info.problem = ""
            info.offer = False
            # no automatic refreshes and no offer any more, until the user copies again
            self._save_state(info, dp.ProjectState(dismissed=True))
            self.app.lsp.set_overlay(root, dp.OVERLAY_NAME, None)
            self._tell(root, dp.removed_message(service, size))
            self._refresh_ui(info)

        self._blocking(wipe, then=wiped)

    def dismiss(self, frame: MainFrame) -> None:
        """``docker.dismiss_python_packages``: stop offering the copy for this project."""
        root = frame.project_root
        if root is None:
            return
        info = self.info(root)

        def loaded() -> None:
            info.offer = False
            self._save_state(info, info.state.with_(dismissed=True))
            frame.set_status_message(
                "The copy of the container's Python packages is no longer offered here "
                "(Docker: Refresh Container Python Packages still copies them)",
                timeout=8,
            )
            self._refresh_ui(info)

        self.ensure_loaded(info, loaded)

    # -- state ------------------------------------------------------------------------------
    def _use(self, info: ProjectPackages, m: dp.Manifest, copy_dir: Path) -> None:
        info.active, info.copy_dir = m, copy_dir
        self.app.lsp.set_overlay(info.root, dp.OVERLAY_NAME, dp.lsp_overlay(copy_dir, m))

    def _save_state(self, info: ProjectPackages, state: dp.ProjectState) -> None:
        info.state = state
        self._blocking(self.cache.write_state, info.root, state, then=lambda _r: None)

    # -- the hint ---------------------------------------------------------------------------
    def _on_lsp_project(self, proj: ProjectLsp) -> None:
        pid = id(proj)
        if not proj.docs:  # released
            sub = self._store_subs.pop(pid, None)
            if sub is not None:
                sub.dispose()
            return
        if pid in self._store_subs or not bool(self.setting("python_packages_hint", True)):
            return
        info = self.info(proj.root)
        if info.loaded and not self._may_offer(info):
            return
        self._store_subs[pid] = proj.store.subscribe(
            lambda uris, p=proj: self._diagnostics(p, uris)
        )
        # diagnostics published before this subscription (or before the project was
        # loaded) count too: look at everything the store has now, and again once loaded
        self.ensure_loaded(info, lambda p=proj: self._diagnostics(p, frozenset(p.store.uris())))

    def attach_existing(self) -> None:
        """Language servers that started before this controller existed (a session that
        restored Python tabs at startup): watch their diagnostics as well."""
        for proj in list(self.app.lsp.projects.values()):
            self._on_lsp_project(proj)

    def _may_offer(self, info: ProjectPackages) -> bool:
        return info.has_compose and not (
            info.state.dismissed or info.state.enabled or info.active is not None
        )

    def _diagnostics(self, proj: ProjectLsp, uris: frozenset[str]) -> None:
        info = self.known(proj.root)
        if info is None or not info.loaded or id(proj) not in self._store_subs:
            return
        codes = (d.code_text for u in uris for d in proj.store.get(u))
        if not dp.wants_hint(
            has_compose=info.has_compose,
            has_venv=info.has_venv,
            state=info.state,
            has_copy=info.active is not None,
            codes=codes,
            enabled=bool(self.setting("python_packages_hint", True)),
        ):
            if not self._may_offer(info):
                self._drop_sub(proj)
            return
        self._drop_sub(proj)
        self.offer(info)

    def offer(self, info: ProjectPackages) -> None:
        """Unresolved imports in a compose project without packages: the status field keeps
        offering the copy (click = copy) for the session — a status message alone was
        overwritten by the next one before anybody saw it — and the Docker pane shows it."""
        info.offer = True
        self._refresh_ui(info)
        for w in self.windows_of(info.root):
            w.set_status_action(
                "Imports unresolved: this project's packages live in its Docker image — "
                "click to copy them for code intelligence",
                lambda w=w: self.refresh(w),
                timeout=NOTICE_TIMEOUT_S,
            )

    def _drop_sub(self, proj: ProjectLsp) -> None:
        sub = self._store_subs.pop(id(proj), None)
        if sub is not None:
            self.app.dispatcher.post(sub.dispose)  # not while the store is emitting

    # -- what the UI shows ----------------------------------------------------------------------
    def status(self, root: Path) -> dp.PackagesStatus | None:
        info = self.known(root)
        if info is None or not info.loaded or not info.has_compose:
            return None
        return dp.PackagesStatus(
            service=info.active.service if info.active else info.service,
            active=info.active,
            copy_dir=info.copy_dir,
            current_image=info.current_image,
            copying=info.progress if info.job is not None else "",
            problem=info.problem,
            enabled=info.state.enabled,
            # the language servers run on the editor's side (Windows also for WSL projects)
            host_platform=dp.platform_label(sys.platform),
            extra=(
                f"  cache folder: {self.cache.project_dir(root)} "
                "(Docker: Clear Container Python Packages deletes it)",
            ),
        )

    def detail_lines(self, root: Path) -> list[str]:
        st = self.status(root)
        return dp.status_lines(st, refresh_command=REFRESH_TITLE) if st is not None else []

    def menu_entries(self, root: Path) -> list[tuple[str, str]]:
        info = self.known(root)
        if info is None or not info.has_compose:
            return []
        if info.job is not None:
            return [("Cancel Copying Container Packages", "docker.cancel_python_packages")]
        return [("Refresh Container Python Packages", REFRESH_COMMAND)]

    def field_text(self, info: ProjectPackages) -> str:
        if info.job is not None:
            return f"⇣ {info.progress} — click to cancel"
        if info.offer and info.loaded and self._may_offer(info):
            return "⇣ Copy container packages — click"
        return ""

    def field_clicked(self, frame: MainFrame) -> None:
        """The status field: cancel a running copy, else start the offered one."""
        info = self.known(frame.project_root)
        if info is None:
            return
        if info.job is not None:
            self.cancel(info.root)
        elif info.offer:
            self.refresh(frame)

    def pane_line(self, root: Path) -> dp.PaneLine | None:
        """The Docker pane's container packages line (None: not loaded / no compose; the
        project is loaded on the way)."""
        info = self.info(root)
        if not info.loaded:
            self.ensure_loaded(info, lambda: self._refresh_ui(info))
            return None
        st = self.status(root)
        return dp.pane_line(st, unresolved=info.offer) if st is not None else None

    def pane_action(self, frame: MainFrame) -> None:
        """The Docker pane's button: cancel a running copy, else copy / refresh."""
        info = self.known(frame.project_root)
        if info is not None and info.job is not None:
            self.cancel(info.root)
        else:
            self.refresh(frame)

    def _show_field(self, frame: MainFrame, info: ProjectPackages | None) -> None:
        if not frame or not frame.ext.has("docker_sitepackages"):
            return
        text = self.field_text(info) if info is not None else ""
        with contextlib.suppress(KeyError):
            frame.ext.status.set(STATUS_FIELD, text)

    def _refresh_ui(self, info: ProjectPackages) -> None:
        for w in self.windows_of(info.root):
            self._show_field(w, info)
            if w.ext.has("docker"):  # the Docker pane's packages line
                w.ext.get("docker").packages_changed()

    def window_project_changed(self, frame: MainFrame) -> None:
        self._show_field(frame, self.known(frame.project_root))

    # -- the debugger's lookup ----------------------------------------------------------------
    def local_path(self, container_path: str, root: Path | None = None) -> Path | None:
        """The cached copy of a library file inside the container (``/usr/local/lib/
        python3.12/site-packages/django/http/response.py`` → ``<cache>/…/0/django/http/
        response.py``), or ``None`` (not copied, not a library file, ``*.pyc``). Looks in
        ``root``'s copy, or in every project's copy when ``root`` is None. Cheap: one
        ``stat`` on the local cache."""
        infos = [self.known(root)] if root is not None else list(self.projects.values())
        for info in infos:
            if info is None or info.active is None or info.copy_dir is None:
                continue
            p = dp.local_path(info.copy_dir, info.active, container_path)
            if p is not None and p.is_file():
                return p
        return None

    def local_source(self, project_root: Path | None, container_path: str) -> Path | None:
        """The debugger's lookup (``ui/debug/bridge.py`` ``_reveal_frame``): the cached local
        copy of a library file inside the container, or ``None``. No docker call, at most a
        ``stat``; ``project_root`` None = any project's copy. A project not looked at yet
        (the frame stopped before the project was loaded) is loaded for the next lookup."""
        if project_root is not None:
            info = self.info(project_root)
            if not info.loaded:
                self.ensure_loaded(info)
        return self.local_path(container_path, project_root)

    def library_note(self, project_root: Path | None, container_path: str) -> str:
        """Why a library frame opens read-only from the container (for the Debug Console),
        "" when there is nothing to do about it."""
        info = self.known(project_root)
        if info is None or not info.loaded or not info.has_compose:
            return ""
        if info.active is None:
            return (
                "no local copy of the container's Python packages yet — run Docker: Refresh "
                "Container Python Packages, then select the frame again to open library "
                "files from the copy"
            )
        return ""  # copied; the standard library and the like are not (typeshed covers it)

    def path_mappings(self, root: Path) -> list[tuple[str, Path]]:
        """``(container folder, local copy folder)`` for every copied root of the project
        (both spellings of a root when its ``sys.path`` entry was a symlink)."""
        info = self.known(root)
        if info is None or info.active is None or info.copy_dir is None:
            return []
        out: list[tuple[str, Path]] = []
        for r in info.active.roots:
            for spelling in dict.fromkeys((r.container, r.real)):
                out.append((spelling, info.copy_dir / r.dir))
        return out

    def close(self) -> None:
        self._config_sub.dispose()
        for info in self.projects.values():
            if info.job is not None:
                info.job.cancel()
