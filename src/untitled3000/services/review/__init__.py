"""Review assist: providers of per-hunk annotations (``docs/dev/review-assist.md``).

The pure model is :mod:`untitled3000.core.review`; this package holds what runs: the
:class:`~.providers.ProviderRegistry` and how a provider is run (off the GUI thread, with a
timeout, a failing provider isolated). Import-light: the diff tab imports it when the first
diff is shown, nothing at startup.
"""

from untitled3000.services.review.providers import (
    ActionProvider,
    AnnotationProvider,
    ProviderRegistry,
    run_action,
    run_provider,
)

__all__ = [
    "ActionProvider",
    "AnnotationProvider",
    "ProviderRegistry",
    "run_action",
    "run_provider",
]
