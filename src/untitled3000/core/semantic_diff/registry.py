"""Which analyzer reads which language (pure, no wx).

A language id is a syntax id of :mod:`untitled3000.core.syntax` (``python``, ``yaml`` …).
Python has its own analyzer (:class:`~.python.PythonAnalyzer`); every other language gets the
whitespace rule (:class:`~.whitespace.WhitespaceAnalyzer`) — with the indentation kept
unless the language is in :data:`INDENT_FREE` (leading whitespace does not change what the
code means there, a multi-line string apart), and for JSON also without the spaces next to
its punctuation. Whitespace inside a line is never ignored.
Another analyzer joins with :func:`register` (a later language pack);
nothing of this is in the plugin API.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from untitled3000.core.disposable import Disposable
from untitled3000.core.review.annotations import DiffFacts
from untitled3000.core.semantic_diff.model import CancelCheck, Options, Verdict
from untitled3000.core.semantic_diff.python import PythonAnalyzer
from untitled3000.core.semantic_diff.whitespace import WhitespaceAnalyzer
from untitled3000.core.syntax import REGISTRY, detect_syntax

#: languages whose leading whitespace is layout only (the whitespace rule may ignore it)
INDENT_FREE = frozenset({"json", "javascript", "css", "cpp", "sql"})


class Analyzer(Protocol):
    """Says which hunks of one file's diff are cosmetic / a rename / moved code. Runs off
    the GUI thread; pure (no I/O); checks ``cancel`` between its steps. Never raises for
    code it cannot read: it falls back to the whitespace rule itself. ``facts.others`` (other
    files of the diff) may relate hunks across files."""

    def analyze(
        self, facts: DiffFacts, options: Options, *, cancel: CancelCheck | None = None
    ) -> tuple[Verdict, ...]: ...


_ANALYZERS: dict[str, Analyzer] = {"python": PythonAnalyzer()}
_LOOSE = WhitespaceAnalyzer(keep_indent=False)
_STRICT = WhitespaceAnalyzer(keep_indent=True)
#: JSON: spaces next to its punctuation are layout too (outside strings)
_JSON = WhitespaceAnalyzer(keep_indent=False, tight=True)
#: languages where trailing whitespace may be a hard line break or data (the fallback knows)
_TRAILING_AWARE = {
    lang: WhitespaceAnalyzer(keep_indent=True, language=lang)
    for lang in ("markdown", "yaml", "shell")
}
#: the languages with a whitespace rule of their own (a pack language extending one gets it)
_KNOWN = frozenset({"json", *_TRAILING_AWARE, *INDENT_FREE})


def register(language: str, analyzer: Analyzer) -> Disposable:
    """Let ``analyzer`` read ``language`` (replacing the one it had until disposed)."""
    before = _ANALYZERS.get(language)
    _ANALYZERS[language] = analyzer

    def undo() -> None:
        if _ANALYZERS.get(language) is analyzer:
            if before is None:
                del _ANALYZERS[language]
            else:
                _ANALYZERS[language] = before

    return Disposable(undo)


def analyzer_for(language: str) -> Analyzer:
    """The analyzer of ``language``: its own, else the whitespace rule."""
    got = _ANALYZERS.get(language)
    if got is not None:
        return got
    # a language pack's language says it itself (``diff_ignores_indentation``), else it is
    # treated like the language it extends
    for x in REGISTRY.family(language):
        flag = REGISTRY.get(x).diff_ignores_indentation if REGISTRY.known(x) else None
        if flag is not None:
            return _LOOSE if flag else _STRICT
        if x in _KNOWN:
            language = x
            break
    if language == "json":
        return _JSON
    if language in _TRAILING_AWARE:
        return _TRAILING_AWARE[language]
    return _LOOSE if language in INDENT_FREE else _STRICT


def language_of(path: str, associations: Mapping[str, str] | None = None) -> str:
    """The language id of ``path`` (``files.associations`` first, like the editor)."""
    return detect_syntax(path, associations)


def analyze(
    facts: DiffFacts,
    options: Options,
    *,
    language: str | None = None,
    associations: Mapping[str, str] | None = None,
    cancel: CancelCheck | None = None,
) -> tuple[Verdict, ...]:
    """The verdicts of ``facts``' hunks by the analyzer of its language (``language``, else
    from the path)."""
    lang = language or language_of(facts.path, associations)
    return analyzer_for(lang).analyze(facts, options, cancel=cancel)
