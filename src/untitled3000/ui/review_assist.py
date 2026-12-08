"""Review assist: where the built-in annotation providers join (``docs/dev/review-assist.md``).

:func:`install_providers` runs once, when the first diff tab asks for
``App.review_providers`` — never at startup. Each review assist stream registers its
provider here with its fixed ``order`` (the merge order of badges and notes):

* 10 — reviewed state per hunk (C6.1)
* 20 — semantic diff: cosmetic / rename / moved (C6.2)
* 30 — the agent's review guide notes (C6.3)

A provider's module is imported here, inside the function, so its cost lands on the first
diff tab and not on the editor's start.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from untitled3000.services.review import ProviderRegistry


def install_providers(app: Any, registry: ProviderRegistry) -> None:
    """Register the built-in providers of ``app`` in ``registry`` (none yet: the review
    assist's frame only — the streams add theirs)."""
    del app, registry
