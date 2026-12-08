"""Review assist: where the built-in annotation providers join (``docs/dev/review-assist.md``).

:func:`install_providers` runs once, when the first diff tab asks for
``App.review_providers`` — never at startup. Each review assist feature registers its
provider here with its fixed ``order`` (the merge order of badges and notes):

* 10 — reviewed state per hunk
* 20 — semantic diff: cosmetic / rename / moved
* 30 — the agent's review guide notes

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
    """Register the built-in providers of ``app`` in ``registry``."""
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


def guide_changed(app: Any) -> None:
    """A guide arrived (GUI thread): the open diff tabs run the guide provider again. Does
    nothing before the first diff tab (the provider then reads the store when it is made)."""
    registry = getattr(app, "_review_providers", None)
    if registry is not None:
        registry.changed("guide")
