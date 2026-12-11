"""What a semantic diff analyzer is given and what it answers (pure, no wx, no I/O)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

#: the kinds of a :class:`Verdict`
COSMETIC = "cosmetic"
RENAME = "rename"
MOVED = "moved"
#: only the order of import statements changed (not cosmetic: modules run in another order)
IMPORTS = "imports"

#: how a verdict was reached: equal syntax trees, or equal lines ignoring whitespace
BASIS_AST = "ast"
BASIS_WHITESPACE = "whitespace"


class Cancelled(Exception):
    """The analysis was given up (its diff tab closed or shows another document)."""


#: ``cancel()`` is checked between the steps of an analysis; True raises :class:`Cancelled`
type CancelCheck = Callable[[], bool]


def check(cancel: CancelCheck | None) -> None:
    if cancel is not None and cancel():
        raise Cancelled


@dataclass(frozen=True, slots=True)
class Options:
    """What counts as cosmetic. ``comments``: a change of comments only is cosmetic
    (``review.comments_are_cosmetic``); ``docstrings``: a change of docstrings only is
    cosmetic (``review.docstrings_are_cosmetic``). Other string literals never are."""

    comments: bool = True
    docstrings: bool = False
    #: internal: compare runs of import statements as sets (the *imports reordered* check)
    import_runs: bool = False


@dataclass(frozen=True, slots=True)
class Move:
    """One definition of a hunk that moved unchanged. ``outgoing``: it was removed here and
    added at ``path`` / ``line`` (True) or added here, removed there (False); ``path``: the
    other file (None: this one); ``line``: the definition's first line on the other side
    (new side when outgoing, old side when not); ``hunk``: the other hunk (same file only)."""

    name: str
    outgoing: bool
    line: int
    path: str | None = None
    hunk: int | None = None
    #: same parent scope, nothing it moved across binds or reads its name (see python.py);
    #: False: "moved (scope or order changed)"
    context_kept: bool = True


@dataclass(frozen=True, slots=True)
class Verdict:
    """What the analysis says about one hunk (hunks it says nothing about have none).

    * ``cosmetic`` — the hunk changes no code: its parts have equal normalised syntax trees
      (``basis`` ``ast``) or, for a file that is not analysed as code, its lines are equal
      ignoring whitespace (``basis`` ``whitespace``);
    * ``rename`` — the code is equal after replacing the identifier ``rename[0]`` with
      ``rename[1]``; ``places``: the hunks of this file with that rename;
    * ``moved`` — the hunk only removes or adds whole definitions that are unchanged
      elsewhere (``moves``)."""

    hunk: int
    kind: str
    basis: str = BASIS_AST
    rename: tuple[str, str] | None = None
    places: int = 0
    moves: tuple[Move, ...] = ()
