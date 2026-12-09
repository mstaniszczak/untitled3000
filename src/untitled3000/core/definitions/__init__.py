"""Built-in go to definition: works without a language server (Ctrl+click, F12).

The editor asks the language server and the plugins' definition providers first
(``ui/lsp/navigation.py``); when they find nothing — or there is no server for the file,
or it has not indexed the project yet — it asks :func:`find_definitions`, which reads the
project's files:

=================  ===========================================================================
syntax             what is resolved (module)
=================  ===========================================================================
``php``            classes (Composer PSR-4 / class map), methods, properties, constants,
                   variables, functions (``php.py``)
``html`` ``twig``  CSS classes / ids → the stylesheet rule, ``on…`` handlers and
                   ``<script>`` code → the JavaScript function, ``href`` / ``src`` files
                   (``markup.py``; also the markup of PHP files)
``css`` ``scss``   ``$variables``, ``@mixin``, ``@function``, ``%placeholders``, ``--custom``
``sass`` ``less``  properties, ``@import`` / ``@use`` files (``styles.py``)
``javascript``     functions, classes, variables, imported module files (``scripts.py``)
``typescript``
=================  ===========================================================================

What belongs to a framework — Symfony's routes, Twig extensions, templates, translation
keys, Stimulus controllers — is not here: the Symfony Map plugin answers it through its
definition provider.

Pure and thread-safe (no wx): the editor runs it in a worker thread. Positions in, a
list of :class:`~untitled3000.core.definitions.common.Location` (0-based line, UTF-8 byte
column) out; several → the editor shows a list.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from untitled3000.core.definitions.common import Location, ProjectIndex, forget, index_for

__all__ = [
    "SYNTAXES",
    "Location",
    "ProjectIndex",
    "Request",
    "find_definitions",
    "forget",
    "supports",
]

log = logging.getLogger(__name__)

SYNTAXES = frozenset(
    {"php", "twig", "html", "css", "scss", "sass", "less", "javascript", "typescript"}
)


@dataclass(frozen=True, slots=True)
class Request:
    """``offset``: a *character* offset into ``text`` (the open tab's text)."""

    syntax: str
    text: str
    offset: int
    path: str | None = None
    root: str | None = None
    overrides: dict[str, str] = field(default_factory=dict)  # other unsaved tabs


def supports(syntax: str | None) -> bool:
    return syntax in SYNTAXES


def find_definitions(req: Request, index: ProjectIndex | None = None) -> list[Location]:
    """The definitions of what is at ``req.offset`` (``[]``: nothing found / not code)."""
    from untitled3000.core.definitions import markup, php, scripts, styles

    if not supports(req.syntax):
        return []
    path = req.path or ""
    overrides = dict(req.overrides)
    if path:
        overrides[path] = req.text
    index = index or index_for(req.root, overrides)
    text = req.text.replace("\r\n", "\n")
    offset = max(0, min(req.offset, len(text)))
    if len(text) != len(req.text):  # CRLF: the offset counts the \r characters
        offset -= req.text.count("\r\n", 0, req.offset)
    try:
        match req.syntax:
            case "php":
                return php.definitions(index, path, text, offset)
            case "twig" | "html":
                return markup.definitions(index, path, text, offset, req.syntax)
            case "css" | "scss" | "sass" | "less":
                return styles.definitions(index, path, text, offset, req.syntax)
            case _:
                return scripts.definitions(index, path, text, offset, req.syntax)
    except RecursionError, ValueError, IndexError, OSError, re.error:
        log.exception("built-in definition lookup failed")
        return []
