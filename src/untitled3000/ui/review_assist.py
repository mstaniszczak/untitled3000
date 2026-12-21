"""Review assist: where the built-in annotation providers join (``docs/dev/review-assist.md``).

:func:`install_providers` runs once, when the first diff tab asks for
``App.review_providers`` — never at startup. Each review assist feature registers its
provider here with its fixed ``order`` (the merge order of badges and notes):

* 10 — reviewed state per hunk
* 20 — semantic diff: cosmetic / rename / moved
* 30 — the agent's review guide notes
* 40 — risk triage: a badge with the risk class, the reasons in its tooltip
* 50 — ask the agent about a hunk (the action, the question and answer notes)
* 60 — complexity: a badge when a Python function got clearly more complex
* 70 — coverage: marks on the changed lines no test ran, a count per hunk
* 80 — diagnostics: the errors and warnings on the changed lines

A provider's module is imported here, inside the function, so its cost lands on the first
diff tab and not on the editor's start.
"""

from __future__ import annotations

import itertools
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from untitled3000.services.review import ProviderRegistry


log = logging.getLogger(__name__)

AGENT_GUIDE_SETTING = "review.agent_guide"
ENABLED_SETTING = "review.enabled"
CRITICAL_SETTING = "review.default_critical_paths"
DIAGNOSTICS_SETTING = "review.diagnostics"


def agent_guide_wanted(settings: Any) -> bool:
    """The agent's review guide is on: ``review.enabled`` and ``review.agent_guide``."""
    return bool(settings.get(ENABLED_SETTING, True)) and bool(
        settings.get(AGENT_GUIDE_SETTING, True)
    )


def install_providers(app: Any, registry: ProviderRegistry) -> None:
    """Register the built-in providers of ``app`` in ``registry`` (each feature adds its own)."""
    from untitled3000.services.review.reviewed import ReviewedProvider

    registry.register(ReviewedProvider(app.review_state), order=10)
    install_semantic(app, registry)
    install_guide(app, registry)
    install_risk(app, registry)
    install_ask(app, registry)
    install_complexity(app, registry)
    install_coverage(app, registry)
    install_diagnostics(app, registry)


def install_semantic(app: Any, registry: ProviderRegistry) -> None:
    """The semantic diff (order 20). Its settings are read here, on the GUI thread, into an
    immutable snapshot the provider reads off the GUI thread; a change of one of them
    replaces the snapshot and runs the provider again in the open diff tabs."""
    from untitled3000.services.review.semantic import (
        ORDER,
        SETTINGS,
        SemanticProvider,
        settings_of,
    )

    settings = app.settings
    provider = SemanticProvider(settings_of(settings.get))
    registry.register(provider, order=ORDER)

    def on_settings(changed: set[str]) -> None:
        if not any(k == s or k.startswith(s + ".") for k in changed for s in SETTINGS):
            return
        snapshot = settings_of(settings.get)
        if snapshot != provider.settings:
            provider.settings = snapshot
            registry.changed(provider.id)

    settings.subscribe(on_settings)  # as long as the application (like the registry)


def install_guide(app: Any, registry: ProviderRegistry) -> None:
    """The agent's review guide (order 30): agent notes on the hunks of the diff tabs."""
    from untitled3000.services.review.guide_provider import ORDER, GuideProvider

    settings = app.settings
    # the provider runs on the runtime's loop: it reads a snapshot taken here, on the GUI thread
    on = [agent_guide_wanted(settings)]
    registry.register(GuideProvider(app.review_guides, lambda: on[0]), order=ORDER)

    def changed(keys: set[str]) -> None:
        if any(k in (ENABLED_SETTING, AGENT_GUIDE_SETTING, "review") for k in keys):
            on[0] = agent_guide_wanted(settings)
            registry.changed("guide")

    # the registry lives as long as the application
    settings.subscribe(changed)


def install_risk(app: Any, registry: ProviderRegistry) -> None:
    """Risk triage (order 40). It reads the semantic diff's exact cosmetic verdicts from that
    provider's cache, so it runs again when the settings that change them do."""
    from untitled3000.core.review.risk import paths_from
    from untitled3000.services.review.risk import ORDER, RiskProvider
    from untitled3000.services.review.semantic import SETTINGS, SemanticProvider

    semantic = registry.get("semantic")
    provider = RiskProvider(
        app.review_state, semantic if isinstance(semantic, SemanticProvider) else None
    )
    provider.default_critical = paths_from(app.settings.get(CRITICAL_SETTING, None))
    registry.register(provider, order=ORDER)

    def on_settings(changed: set[str]) -> None:
        if any(k in (CRITICAL_SETTING, "review") for k in changed):
            provider.default_critical = paths_from(app.settings.get(CRITICAL_SETTING, None))
            registry.changed(provider.id)
        elif any(k == s or k.startswith(s + ".") for k in changed for s in SETTINGS):
            registry.changed(provider.id)

    app.settings.subscribe(on_settings)  # as long as the application (like the registry)

    # the project's rules and dependency files: saving one makes the open diff tabs ask again
    from untitled3000.core.events import BufferSaved

    def saved(ev: BufferSaved) -> None:
        if is_risk_input(ev.path):
            provider.context.invalidate()
            registry.changed(provider.id)

    app.bus.on(BufferSaved, saved, owner="review-risk")


def install_complexity(app: Any, registry: ProviderRegistry) -> None:
    """Complexity delta (order 60). Its two settings are read here, on the GUI thread, into an
    immutable snapshot the provider reads off the GUI thread; a change replaces the snapshot
    and runs the provider again in the open diff tabs."""
    from untitled3000.services.review.complexity import (
        ORDER,
        SETTINGS,
        ComplexityProvider,
        settings_of,
    )

    settings = app.settings
    provider = ComplexityProvider(settings_of(settings.get))
    registry.register(provider, order=ORDER)

    def on_settings(changed: set[str]) -> None:
        if not any(k in (*SETTINGS, "review") for k in changed):
            return
        snapshot = settings_of(settings.get)
        if snapshot != provider.settings:
            provider.settings = snapshot
            registry.changed(provider.id)

    settings.subscribe(on_settings)  # as long as the application (like the registry)


def install_coverage(app: Any, registry: ProviderRegistry) -> None:
    """Coverage of the changed lines (order 70). ``review.coverage_file`` is read here, on the
    GUI thread, into a snapshot the provider reads off it.

    **Nothing is watched for a user without coverage data.** A ``coverage.json`` /
    ``coverage.xml`` in a project's root is noticed through the tree events the project's index
    already gets (not when the project's ignore rules hide the file or the watch is not native:
    the next refresh of the diff reads it anyway). Only a report named by the setting that is
    outside every open project gets a watch of its own — one at a time, dropped when the
    setting changes. A run of the editor's own tests calls ``registry.changed("coverage")``
    itself (``.untitled/local`` is hidden from the watcher)."""
    from untitled3000.core.paths import path_key
    from untitled3000.services.review.coverage import (
        ORDER,
        ROOT_REPORTS,
        SETTINGS,
        CoverageProvider,
        settings_of,
    )

    settings = app.settings
    provider = CoverageProvider(app.review_state.open_root, settings_of(settings.get))
    registry.register(provider, order=ORDER)

    def rewatch() -> None:  # GUI thread
        named = provider.settings.file
        wanted = Path(named) if named and Path(named).is_absolute() else None
        if wanted is not None and app.review_state.open_root(wanted) is not None:
            wanted = None  # inside a project: the project's own events are enough
        key = path_key(wanted) if wanted is not None else None
        if key == provider.watched:
            return
        if provider.watched is not None and provider.watched_path is not None:
            app.watcher.unwatch_file(provider.watched_path)
        provider.watched = key
        provider.watched_path = wanted
        if wanted is not None:
            app.watcher.watch_file(wanted)

    def hook(root: Path, index: Any) -> None:
        def event(ev: Any) -> None:
            if ev.path.name in ROOT_REPORTS and path_key(ev.path.parent) == path_key(root):
                registry.changed(provider.id)

        index.listeners.append(event)

    for index in list(getattr(app, "indexes", {}).values()):
        hook(index.root, index)
    app.index_listeners.append(hook)  # the indexes made later
    rewatch()

    def on_settings(changed: set[str]) -> None:
        if not any(k in (*SETTINGS, "review") for k in changed):
            return
        snapshot = settings_of(settings.get)
        if snapshot != provider.settings:
            provider.settings = snapshot
            rewatch()
            registry.changed(provider.id)

    settings.subscribe(on_settings)


def coverage_disk_event(app: Any, path: Path) -> None:
    """The file watcher reported ``path`` (GUI thread): the one report outside every project
    that :func:`install_coverage` watches makes the open diff tabs ask the provider again."""
    from untitled3000.core.paths import path_key

    registry = getattr(app, "_review_providers", None)
    if registry is None:
        return
    provider = registry.get("coverage")
    if provider is not None and path_key(path) == getattr(provider, "watched", None):
        registry.changed("coverage")


def diagnostics_wanted(settings: Any) -> bool:
    """The diagnostics on the changed lines are on: ``review.enabled`` and
    ``review.diagnostics``."""
    return bool(settings.get(ENABLED_SETTING, True)) and bool(
        settings.get(DIAGNOSTICS_SETTING, True)
    )


def diagnostics_source(app: Any) -> Any:
    """The GUI-thread side of the diagnostics provider (``ui/review_diagnostics.py``), made on
    first use; the language server bridge tells it about changes through
    ``app._review_diagnostics`` (None until then: nothing to tell)."""
    source = getattr(app, "_review_diagnostics", None)
    if source is None:
        from untitled3000.ui.review_diagnostics import DiagnosticsSource

        source = app._review_diagnostics = DiagnosticsSource(app)
    return source


def checkpoint_taken(app: Any, checkpoint: Any, root: Any) -> None:
    """An agent checkpoint was taken (GUI thread): keep the diagnostics of this moment, to
    tell later which of them are new. Only a checkpoint a list can start at (``prompt``,
    ``manual``): a ``turn_end`` one is only the end of a range (its diffs name no checkpoint),
    so nothing is kept for it. Never raises: it runs before the agent gets its prompt."""
    try:
        if checkpoint.origin != "turn_end" and diagnostics_wanted(app.settings):
            diagnostics_source(app).record(
                checkpoint.id, root, checkpoint.session, checkpoint.origin
            )
    except Exception:
        log.exception("recording the diagnostics of a checkpoint failed")


def install_diagnostics(app: Any, registry: ProviderRegistry) -> None:
    """Diagnostics on the changed lines (order 80). The provider runs on the loop and gets
    its data from the source, which reads the stores on the GUI thread; a change of a file
    a diff tab shows runs it again (debounced), the setting switches it on and off."""
    from untitled3000.services.review.diagnostics import ORDER, DiagnosticsProvider

    settings = app.settings
    source = diagnostics_source(app)
    source.on_change = lambda: registry.changed("diagnostics")
    on = [diagnostics_wanted(settings)]
    registry.register(DiagnosticsProvider(source.take, lambda: on[0]), order=ORDER)

    def changed(keys: set[str]) -> None:
        if any(k in (ENABLED_SETTING, DIAGNOSTICS_SETTING, "review") for k in keys):
            on[0] = diagnostics_wanted(settings)
            if not on[0]:
                source.forget()
            registry.changed("diagnostics")

    settings.subscribe(changed)  # as long as the application (like the registry)


def is_risk_input(path: Any) -> bool:
    """``path`` is a file the risk triage reads: ``.untitled/project.json``, a
    ``pyproject.toml`` or a ``requirements*.txt``."""
    from untitled3000.services.review.risk import _REQ_FILE  # pyright: ignore[reportPrivateUsage]

    p = Path(str(path))
    if p.name == "project.json":
        return p.parent.name == ".untitled"
    return p.name.lower() == "pyproject.toml" or bool(_REQ_FILE.match(p.name))


def guide_changed(app: Any) -> None:
    """A guide arrived (GUI thread): the open diff tabs run the guide provider again. Does
    nothing before the first diff tab (the provider then reads the store when it is made)."""
    registry = getattr(app, "_review_providers", None)
    if registry is not None:
        registry.changed("guide")


def install_ask(app: Any, registry: ProviderRegistry) -> None:
    """Ask the agent about a hunk (order 50): the hunk action and the notes of the
    questions asked. The action opens the prompt box in the active window."""
    from untitled3000.services.review.ask_provider import ORDER, AskProvider

    settings = app.settings
    on = [agent_guide_wanted(settings)]

    def ask(facts: Any, hunk: Any) -> None:  # on the runtime's loop
        app.dispatcher.post(lambda: ask_in_active_window(app, facts, hunk))

    def resolved() -> None:  # on the runtime's loop
        app.dispatcher.post(lambda: threads_changed(app))

    registry.register(AskProvider(app.review_threads, lambda: on[0], ask, resolved), order=ORDER)

    def changed(keys: set[str]) -> None:
        if any(k in (ENABLED_SETTING, AGENT_GUIDE_SETTING, "review") for k in keys):
            on[0] = agent_guide_wanted(settings)
            registry.changed("ask")

    settings.subscribe(changed)


_SCOPES = itertools.count(1)


def ask_scope(frame: Any) -> str:
    """The id of ``frame`` as the questions' scope (terminal ids are per window); made on
    first use and never reused within a run."""
    scope = getattr(frame, "_ask_scope", None)
    if scope is None:
        scope = f"w{next(_SCOPES)}"
        frame._ask_scope = scope
    return scope


def tab_of_facts(app: Any, facts: Any) -> tuple[Any, Any] | None:
    """``(window, diff tab)`` whose shown document the ``facts`` were made from."""
    from untitled3000.ui import diffview

    for frame in list(getattr(app, "windows", ())):
        if not frame:
            continue
        for tab in diffview.all_tabs(frame):
            ch = getattr(tab.controller, "annotations", None)
            if ch is not None and ch.facts() is facts:
                return frame, tab
    return None


def ask_in_active_window(app: Any, facts: Any, hunk: Any) -> None:
    """The *Ask the agent* action of a hunk (GUI thread): the prompt box of the window that
    owns the diff tab the hunk is in (the active window when none is found), about that
    hunk."""
    from untitled3000.ui import diffview
    from untitled3000.ui.diffview import ask

    found = tab_of_facts(app, facts)
    if found is not None:
        ask.ask_hunk(found[0], facts, hunk, found[1])
        return
    frame = app.active_window()
    if frame is not None:
        ask.ask_hunk(frame, facts, hunk, diffview.active_tab(frame))


def threads_changed(app: Any) -> None:
    """A review thread was created, replied to or resolved (GUI thread): the open agent diff
    tabs and the Agent changes list show them again (``ThreadStore.notify``)."""
    store = getattr(app, "_review_threads", None)
    if store is not None:
        store.notify()
    ask_changed(app)  # the notes of the questions on the other diffs


def ask_changed(app: Any) -> None:
    """A question was asked or answered (GUI thread): the open diff tabs run the ask provider
    again. Does nothing before the first diff tab."""
    registry = getattr(app, "_review_providers", None)
    if registry is not None:
        registry.changed("ask")
