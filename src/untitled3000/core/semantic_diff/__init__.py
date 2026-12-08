"""Semantic diff (pure, no wx, no I/O): which hunks of a diff change no code.

Per hunk of one file's diff (:class:`~untitled3000.core.review.annotations.DiffFacts`) an
analyzer says whether it is **cosmetic** (only formatting, ordinary comments, the order of
the names inside one ``from`` import), only **reorders imports**, **looks like a rename**
(equal after replacing one identifier) or **moves** a definition unchanged. The rule is
strict equality of normalised syntax trees, never a similarity score: a false "cosmetic"
would hide a real change, so when in doubt a hunk is not.

* :mod:`.model` — :class:`Options`, :class:`Verdict`, :class:`Move`, cancellation;
* :mod:`.python` — the Python analyzer (``ast``);
* :mod:`.whitespace` — the fallback: equal up to the amount of whitespace;
* :mod:`.registry` — language id → analyzer; :func:`analyze`.

``services/review/semantic.py`` runs it off the GUI thread for the diff tabs
(``docs/dev/review-assist.md``).
"""

from untitled3000.core.semantic_diff.model import (
    BASIS_AST,
    BASIS_WHITESPACE,
    COSMETIC,
    IMPORTS,
    MOVED,
    RENAME,
    Cancelled,
    Move,
    Options,
    Verdict,
)
from untitled3000.core.semantic_diff.registry import analyze, analyzer_for, language_of, register

__all__ = [
    "BASIS_AST",
    "BASIS_WHITESPACE",
    "COSMETIC",
    "IMPORTS",
    "MOVED",
    "RENAME",
    "Cancelled",
    "Move",
    "Options",
    "Verdict",
    "analyze",
    "analyzer_for",
    "language_of",
    "register",
]
