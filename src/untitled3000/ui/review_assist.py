"""Review assist: where the built-in annotation providers join (``docs/dev/review-assist.md``).

:func:`install_providers` runs once, when the first diff tab asks for
``App.review_providers`` — never at startup. Each review assist feature registers its
provider here with its fixed ``order`` (the merge order of badges and notes):

* 10 — reviewed state per hunk
* 20 — semantic diff: cosmetic / rename / moved
* 30 — the agent's review guide notes
* 40 — risk triage: a badge with the risk class, the reasons in its tooltip

A provider's module is imported here, inside the function, so its cost lands on the first
diff tab and not on the editor's start.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from untitled3000.services.review import ProviderRegistry


AGENT_GUIDE_SETTING = "review.agent_guide"
ENABLED_SETTING = "review.enabled"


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
    from untitled3000.services.review.risk import ORDER, RiskProvider
    from untitled3000.services.review.semantic import SETTINGS, SemanticProvider

    semantic = registry.get("semantic")
    provider = RiskProvider(
        app.review_state, semantic if isinstance(semantic, SemanticProvider) else None
    )
    registry.register(provider, order=ORDER)

    def on_settings(changed: set[str]) -> None:
        if any(k == s or k.startswith(s + ".") for k in changed for s in SETTINGS):
            registry.changed(provider.id)

    app.settings.subscribe(on_settings)  # as long as the application (like the registry)

    # the project's rules and dependency files: saving one makes the open diff tabs ask again
    from untitled3000.core.events import BufferSaved

    def saved(ev: BufferSaved) -> None:
        if is_risk_input(ev.path):
            provider.context.invalidate()
            registry.changed(provider.id)

    app.bus.on(BufferSaved, saved, owner="review-risk")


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
