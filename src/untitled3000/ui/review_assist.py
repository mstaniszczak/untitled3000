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


def install_providers(app: Any, registry: ProviderRegistry) -> None:
    """Register the built-in providers of ``app`` in ``registry`` (each feature adds its own)."""
    from untitled3000.services.review.reviewed import ReviewedProvider

    registry.register(ReviewedProvider(app.review_state), order=10)
    install_semantic(app, registry)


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
