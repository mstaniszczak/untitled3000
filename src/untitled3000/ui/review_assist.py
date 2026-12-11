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
* 80 — diagnostics: the errors and warnings on the changed lines

A provider's module is imported here, inside the function, so its cost lands on the first
diff tab and not on the editor's start.
"""

from __future__ import annotations

import itertools
import logging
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
    from pathlib import Path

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

    registry.register(AskProvider(app.review_questions, lambda: on[0], ask), order=ORDER)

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


def ask_changed(app: Any) -> None:
    """A question was asked or answered (GUI thread): the open diff tabs run the ask provider
    again. Does nothing before the first diff tab."""
    registry = getattr(app, "_review_providers", None)
    if registry is not None:
        registry.changed("ask")
