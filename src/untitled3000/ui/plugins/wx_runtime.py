"""The editor's implementation of ``untitled3000.api.PluginContext``: one
:class:`PluginRuntime` per active plugin (``ui/plugins/wx_api.py`` re-exports it).

Every call *into* plugin code (commands, event handlers, quick panel / open_file callbacks,
``run_async`` results) goes through :meth:`PluginRuntime.guard`: an exception is written
to the Plugins log and reported once in the status bar — it never reaches the editor.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import site
import sys
from collections.abc import Callable, Coroutine, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from untitled3000 import api
from untitled3000.core.async_bridge import run_async
from untitled3000.core.commands import CommandContext as CoreContext
from untitled3000.core.disposable import Disposable
from untitled3000.ui.plugins.wx_context import (
    _Commands,
    _contained,
    _Events,
    _Logger,
    _no_exit,
    _Settings,
    _Task,
)
from untitled3000.ui.plugins.wx_decorations import DEFAULT_HIGHLIGHT as DEFAULT_HIGHLIGHT
from untitled3000.ui.plugins.wx_decorations import RuntimeDecorations
from untitled3000.ui.plugins.wx_fields import _StatusField, _TextInputHook
from untitled3000.ui.plugins.wx_view import WxView
from untitled3000.ui.plugins.wx_window import WxWindow

if TYPE_CHECKING:
    from untitled3000.services.plugin_env import EnvInfo
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.plugins.host import PluginHost, PluginRecord


_FIELD_NAME = re.compile(r"[A-Za-z0-9_]+")


class PluginRuntime(api.PluginContext):
    """The :class:`api.PluginContext` of one activation of a plugin."""

    def __init__(self, host: PluginHost, record: PluginRecord) -> None:
        self.host = host
        self.record = record
        self.subscriptions = api.Subscriptions()
        self.stopped = False
        self._commands = _Commands(self)
        self._events = _Events(self)
        self._settings = _Settings(self)
        self._log = _Logger(self)
        self._tasks: set[_Task] = set()
        self.decorations = RuntimeDecorations(self)  # highlights, carets, undo groups
        self._site_paths: list[str] = []  # sys.path entries of its environment
        self._secrets: api.Secrets | None = None  # ctx.secrets (API 1.2)
        self._debug: api.Debug | None = None  # ctx.debug (API 1.3)

    # -- PluginContext ---------------------------------------------------------------------
    @property
    def name(self) -> str:
        return self.record.name

    @property
    def version(self) -> str:
        return self.record.manifest.version if self.record.manifest else ""

    @property
    def path(self) -> Path:
        return self.record.path

    @property
    def commands(self) -> api.Commands:
        return self._commands

    @property
    def events(self) -> api.Events:
        return self._events

    @property
    def settings(self) -> api.Settings:
        return self._settings

    @property
    def log(self) -> api.Logger:
        return self._log

    @property
    def window(self) -> api.Window | None:
        frame = self.host.app.active_window()
        return WxWindow(frame, self) if frame is not None else None

    @property
    def environment(self) -> api.Environment:
        frame = self.host.app.active_window()
        info = self.host.envs.environment(self.record, frame.project_root if frame else None)
        return api.Environment(info.kind, info.ready, info.python, info.bin_dir, info.site_packages)

    def run_async[T](
        self,
        work: Callable[[], T] | Coroutine[Any, Any, T],
        *,
        on_done: Callable[[T], None] | None = None,
        on_error: Callable[[BaseException], None] | None = None,
    ) -> api.Task:
        app = self.host.app
        if inspect.iscoroutine(work):
            coro: Coroutine[Any, Any, T] = work
        elif callable(work):
            fn = work

            async def in_thread() -> T:
                return await asyncio.get_running_loop().run_in_executor(
                    app.runtime.plugin_executor, fn
                )

            coro = in_thread()
        else:
            raise TypeError("run_async needs a function or a coroutine")
        coro = _contained(coro)
        holder: list[_Task] = []

        def live() -> bool:
            t = holder[0] if holder else None
            if t is not None:
                self._tasks.discard(t)
            return not self.stopped and (t is None or not t.cancelled)

        def done(result: T) -> None:
            if live() and on_done is not None:
                self.guard("run_async on_done", on_done, result)

        def failed(exc: BaseException) -> None:
            if not live():
                return
            if on_error is not None:
                self.guard("run_async on_error", on_error, exc)
            else:
                self.host.report(self.record, "a background task failed", exc)

        fut = run_async(app.runtime, app.dispatcher, coro, on_done=done, on_error=failed)
        task = _Task(fut)
        holder.append(task)
        if not fut.done():
            self._tasks.add(task)
        return task

    def on_will_save(
        self,
        participant: api.SaveParticipant,
        *,
        order: int = 100,
        syntaxes: Sequence[str] | None = None,
        languages: Sequence[str] | None = None,
        timeout: float | None = None,
    ) -> Disposable:
        keyword = "syntaxes"
        if languages is not None:  # the retired spelling (reported by the api ABC's adapter)
            if syntaxes is not None:
                raise TypeError("on_will_save: give syntaxes= or languages=, not both")
            syntaxes, keyword = languages, "languages"
        d = self.host.saves.add(
            self, participant, order=order, languages=syntaxes, timeout=timeout, keyword=keyword
        )
        return self.subscriptions.add(d)

    def set_context(
        self, key: str, value: api.ContextValue | None, *, view: api.View | None = None
    ) -> None:
        if self.stopped:
            return
        if view is not None and not isinstance(view, WxView):
            raise TypeError("view must be an api.View of this editor")
        self.host.ui.context.set(self.name, key, value, view.id if view is not None else None)
        toolbars = getattr(self.host.app, "tab_toolbars", None)
        if toolbars is not None:
            toolbars.context_changed()  # their `when` clauses (API 1.2.0)

    def status_field(
        self,
        name: str,
        *,
        width: int = 150,
        order: int = 100,
        collapse_when_empty: bool = False,
        on_click: Callable[[], None] | None = None,
        menu: Callable[[], Sequence[tuple[str, str]]] | None = None,
    ) -> api.StatusField:
        if self.stopped:
            raise RuntimeError("the plugin has stopped")
        if not isinstance(name, str) or _FIELD_NAME.fullmatch(name) is None:
            raise ValueError(f"status field name {name!r}: use letters, digits and _")
        for what, value in (("width", width), ("order", order)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{what} must be an int, not {type(value).__name__}")
        if width <= 0:
            raise ValueError("width must be a positive number of pixels")
        if on_click is not None and menu is not None:
            raise ValueError("give on_click or menu, not both")
        for what, fn in (("on_click", on_click), ("menu", menu)):
            if fn is not None and not callable(fn):
                raise TypeError(f"{what} must be a function")
        field = _StatusField(
            self,
            name,
            width=width,
            order=order,
            collapse_when_empty=bool(collapse_when_empty),
            on_click=on_click,
            menu=menu,
        )
        self.host.ui.add_field(field)  # ValueError: the name is taken
        for frame in self.host.app.windows:
            if frame:
                field.attach(frame)
        self.subscriptions.add(field.dispose)
        return field

    def on_text_input(
        self, handler: api.TextInputHandler, *, when: str | None = None
    ) -> Disposable:
        from untitled3000.core.when import compile_when

        if self.stopped:
            raise RuntimeError("the plugin has stopped")
        if not callable(handler):
            raise TypeError("a text input handler must be a function")
        if when is not None and not isinstance(when, str):
            raise TypeError(f"when must be a str, not {type(when).__name__}")
        pred = compile_when(when) if when else None  # WhenError is a ValueError
        hook = _TextInputHook(self, handler, pred)
        return self.subscriptions.add(self.host.ui.add_text_hook(hook))

    # -- API 1.2: providers
    def hover_provider(
        self,
        fn: api.HoverProvider,
        *,
        syntaxes: Sequence[str] | None = None,
        globs: Sequence[str] | None = None,
        timeout: float = 1.0,
    ) -> Disposable:
        return self._add_provider("hover", fn, syntaxes, globs, timeout)

    def definition_provider(
        self,
        fn: api.DefinitionProvider,
        *,
        syntaxes: Sequence[str] | None = None,
        globs: Sequence[str] | None = None,
        timeout: float = 2.0,
        fallback: bool = False,
    ) -> Disposable:
        return self._add_provider("definition", fn, syntaxes, globs, timeout, fallback=fallback)

    # -- API 1.9: outline, project files
    def outline_provider(
        self,
        fn: api.OutlineProvider,
        *,
        syntaxes: Sequence[str],
        prefer: bool = False,
        timeout: float = 5.0,
    ) -> Disposable:
        return self._add_provider("outline", fn, syntaxes, None, timeout, prefer=prefer)

    def project_files(self, root: Path | None = None) -> api.ProjectFiles | None:
        from untitled3000.api import ProjectFiles

        app = self.host.app
        if root is None:
            frame = app.active_window()
            active = frame.project_root if frame is not None else None
            if active is None:
                return None
            idx = app.index_of(active)
            if idx is None:  # the project is still opening: its index is made at the end
                return ProjectFiles(active, (), 0, False)
            where: Path = active
        else:
            if not isinstance(root, str | Path):
                raise TypeError(f"root must be a Path, not {type(root).__name__}")
            idx = app.index_of(Path(root))
            if idx is None:
                return None
            where = Path(root)
        ready = bool(idx.index.ready)  # before the snapshot: a scan ending between is not "ready"
        version, paths = idx.index.snapshot()
        return ProjectFiles(where, paths, version, ready)

    # -- API 1.3: completion
    def completion_provider(
        self,
        fn: api.CompletionProvider,
        *,
        syntaxes: Sequence[str] | None = None,
        globs: Sequence[str] | None = None,
        trigger_characters: Sequence[str] = (),
        timeout: float = 1.0,
    ) -> Disposable:
        return self._add_provider("completion", fn, syntaxes, globs, timeout, trigger_characters)

    def _add_provider(
        self,
        kind: Literal["hover", "definition", "completion", "outline"],
        fn: Any,
        syntaxes: Any,
        globs: Any,
        timeout: Any,
        trigger_characters: Any = (),
        fallback: Any = False,
        prefer: Any = False,
    ) -> Disposable:
        if self.stopped:
            raise RuntimeError("the plugin has stopped")
        d = self.host.provider_hub.add(
            self,
            kind,
            fn,
            syntaxes=syntaxes,
            globs=globs,
            timeout=timeout,
            trigger_characters=trigger_characters,
            fallback=fallback,
            prefer=prefer,
        )
        return self.subscriptions.add(d)

    # -- API 1.2: web
    def web_pane(
        self,
        pane_id: str,
        *,
        title: str | None = None,
        entry: str | None = None,
        placement: api.PanePlacement | None = None,
        width: int | None = None,
    ) -> api.WebSurface:
        return self.host.ui.web.create(
            self, pane_id, title=title, entry=entry, placement=placement, width=width
        )

    # -- API 1.2: previews
    def preview_provider(
        self,
        provider_id: str,
        *,
        title: str,
        entry: str = "web/index.html",
        syntaxes: Sequence[str] | None = None,
        globs: Sequence[str] | None = None,
        placement: api.PreviewPlacement = "side",
        mode: api.PreviewMode = "toggle",
        factory: api.PreviewFactory,
        debounce_ms: int = 300,
        content: str | None = None,
        applies: api.PreviewCondition | None = None,
        preview_only: Sequence[str] | None = None,
    ) -> api.PreviewProvider:
        from untitled3000.ui.plugins.previews import ProviderHandle, make_provider

        if self.stopped:
            raise RuntimeError("the plugin has stopped")
        provider = make_provider(
            self,
            provider_id,
            title=title,
            entry=entry,
            syntaxes=syntaxes,
            globs=globs,
            placement=placement,
            mode=mode,
            factory=factory,
            debounce_ms=debounce_ms,
            content=content,
            applies=applies,
            preview_only=preview_only,
        )
        handle = ProviderHandle(provider, self.host.app.previews.add(provider))
        self.subscriptions.add(handle)
        return handle

    def tab_toolbar(
        self,
        toolbar_id: str,
        *,
        syntaxes: Sequence[str] | None = None,
        globs: Sequence[str] | None = None,
        items: Sequence[api.ToolbarItem],
    ) -> api.TabToolbar:
        from untitled3000.ui.plugins.toolbars import PluginTabToolbar

        if self.stopped:
            raise RuntimeError("the plugin has stopped")
        bar = PluginTabToolbar(self, toolbar_id, syntaxes=syntaxes, globs=globs, items=items)
        bar.registration = self.host.app.tab_toolbars.add(bar)
        self.subscriptions.add(Disposable(bar.dispose))
        return bar

    # -- API 1.3: diagnostics
    def diagnostics(self, name: str) -> api.DiagnosticCollection:
        if self.stopped:
            raise RuntimeError("the plugin has stopped")
        return self.host.diagnostics.collection(self, name)

    # -- API 1.3: debugging
    @property
    def debug(self) -> api.Debug:
        if self._debug is None:
            self._debug = self.host.debug.api_for(self)
        return self._debug

    # -- API 1.8: language servers
    @property
    def lsp(self) -> api.Lsp:
        from untitled3000.ui.plugins.wx_lsp import WxLsp

        return WxLsp(self)

    # -- API 1.3: file watching
    def watch(
        self,
        paths_or_globs: str | Path | Sequence[str | Path],
        fn: Callable[[Sequence[api.FileEvent]], None],
        *,
        root: str | Path | None = None,
        debounce_ms: int = 200,
        recursive: bool = True,
    ) -> Disposable:
        if self.stopped:
            raise RuntimeError("the plugin has stopped")
        return self.host.watches.watch(
            self, paths_or_globs, fn, root=root, debounce_ms=debounce_ms, recursive=recursive
        )

    # -- API 1.3: tree views
    def tree_view(
        self,
        view_id: str,
        *,
        title: str | None = None,
        provider: api.TreeDataProvider,
        placement: api.PanePlacement | None = None,
        show_filter: bool = False,
        width: int | None = None,
    ) -> api.TreeView:
        return self.host.ui.trees.create(
            self,
            view_id,
            title=title,
            provider=provider,
            placement=placement,
            show_filter=show_filter,
            width=width,
        )

    # -- API 1.2: backends
    def backend(
        self,
        name: str = "main",
        *,
        module: str | None = None,
        env: api.BackendEnv = "plugin",
        args: Sequence[str] = (),
        restart: bool = True,
    ) -> api.Backend:
        if self.stopped:
            raise RuntimeError("the plugin has stopped")
        return self.host.backends.backend(
            self, name, module=module, env=env, args=args, restart=restart
        )

    # -- API 1.2: secrets
    @property
    def secrets(self) -> api.Secrets:
        if self._secrets is None:
            from untitled3000.ui.plugins.secrets import for_runtime

            self._secrets = for_runtime(self)  # made on first use
        return self._secrets

    # -- API 1.4: trusted folders
    def is_trusted(self, path: Path | str | None = None) -> bool:
        if path is None:
            frame = self.host.app.active_window()
            root = frame.project_root if frame is not None else None
            return self.host.app.trust.is_trusted(root)
        if not isinstance(path, str | Path):
            raise TypeError(f"path must be a Path or str, not {type(path).__name__}")
        return self.host.app.trust.is_trusted(path)

    # -- API 1.3: storage
    @property
    def storage(self) -> api.Storage:
        return self.host.storages.global_store(self.name)

    @property
    def project_storage(self) -> api.Storage | None:
        frame = self.host.app.active_window()
        root = frame.project_root if frame is not None else None
        return self.host.storages.project_store(self.name, root) if root is not None else None

    def project_storage_for(self, project_root: Path) -> api.Storage:
        if not isinstance(project_root, str | Path):
            raise TypeError(f"project_root must be a Path, not {type(project_root).__name__}")
        return self.host.storages.project_store(self.name, Path(project_root))

    # -- API 1.3: clipboard
    @property
    def clipboard(self) -> api.Clipboard:
        from untitled3000.ui.plugins.host_services import WxClipboard

        return WxClipboard()

    # -- editor side -------------------------------------------------------------------------
    def add_site_packages(self, info: EnvInfo) -> None:
        """A ready private environment's site-packages (and its ``.pth`` entries) on
        ``sys.path`` while the plugin is active — appended: the editor's own packages win."""
        sp = info.site_packages
        if info.kind != "plugin" or not info.ready or sp is None or not sp.is_dir():
            return
        before = set(sys.path)
        site.addsitedir(str(sp))
        self._site_paths = [p for p in sys.path if p not in before]

    def remove_site_packages(self) -> None:
        for p in self._site_paths:
            while p in sys.path:
                sys.path.remove(p)
        self._site_paths = []

    def guard(self, what: str, fn: Callable[..., Any], *args: Any) -> Any:
        """Call plugin code; an exception goes to the Plugins log (returns None then)."""
        if self.stopped:
            return None
        try:
            return fn(*args)
        except (Exception, SystemExit) as e:  # sys.exit() in a plugin never ends the editor
            self.host.report(self.record, f"{what} failed", _no_exit(e))
            return None

    def command_context(self, ctx: CoreContext) -> api.CommandContext:
        window = WxWindow(ctx.window, self) if ctx.window is not None else None
        view = WxView(ctx.view, self) if ctx.view is not None else None
        return api.CommandContext(window, view, ctx.source)

    def view(self, ed: EditorView) -> WxView:
        return WxView(ed, self)

    def dispose(self) -> list[BaseException]:
        """Stop: cancel tasks, undo subscriptions, end open undo groups, remove decorations,
        restore carets."""
        self.stopped = True
        for t in list(self._tasks):
            t.cancel()
        self._tasks.clear()
        errors = self.subscriptions.dispose_all()
        self.host.ui.plugin_stopped(self.name)
        self.decorations.dispose(errors)
        self.remove_site_packages()
        return errors
