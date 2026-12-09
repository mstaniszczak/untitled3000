"""HTML (also the markup of Twig and PHP files): what an attribute value points at.

* ``class="btn btn-primary"`` (also ``:class``, ``className``, ``class:list``) → the CSS
  rule of that class (``styles.py``), ``id="main"`` → ``#main``;
* ``onclick="save()"`` and any other ``on…`` attribute, code in ``<script>`` → the
  JavaScript function (``scripts.py``);
* ``<link href="…">`` / ``<script src="…">`` / ``<img src="…">`` with a relative path →
  the file.
"""

from __future__ import annotations

import os
import re

from untitled3000.core.definitions import scripts, styles
from untitled3000.core.definitions.common import Location, ProjectIndex, token_at

_ATTR = re.compile(r"""([\w:@.\-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.S)


def attribute_at(text: str, offset: int) -> tuple[str, int, int] | None:
    """``(attribute name, value start, value end)`` of the attribute value containing
    ``offset`` inside an HTML tag."""
    lt = text.rfind("<", 0, offset)
    if lt < 0:
        return None
    gt = text.rfind(">", lt, offset)
    # a ``>`` inside a Twig expression or an attribute value does not close the tag
    if gt >= 0 and not _inside_quotes(text, lt, gt):
        return None
    end = text.find(">", offset)
    while end >= 0 and _inside_quotes(text, lt, end):
        end = text.find(">", end + 1)
    if end < 0:
        end = len(text)
    for m in _ATTR.finditer(text, lt, end):
        g = 2 if m.group(2) is not None else 3
        if m.start(g) <= offset <= m.end(g):
            return m.group(1).lower(), m.start(g), m.end(g)
    return None


def _inside_quotes(text: str, a: int, i: int) -> bool:
    quote = ""
    for ch in text[a:i]:
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
    return quote != ""


def in_script(text: str, offset: int) -> bool:
    open_at = text.lower().rfind("<script", 0, offset)
    if open_at < 0:
        return False
    close = text.lower().rfind("</script", open_at, offset)
    gt = text.find(">", open_at)
    return close < 0 and 0 <= gt < offset


def in_style(text: str, offset: int) -> bool:
    open_at = text.lower().rfind("<style", 0, offset)
    if open_at < 0:
        return False
    close = text.lower().rfind("</style", open_at, offset)
    gt = text.find(">", open_at)
    return close < 0 and 0 <= gt < offset


# -- the entry point ------------------------------------------------------------------------------
_CLASS_CHARS = r"\w\-:/@.\[\]%!"


def definitions(
    index: ProjectIndex, path: str, text: str, offset: int, syntax: str
) -> list[Location]:
    if in_style(text, offset):
        return styles.definitions(index, path, text, offset, "css")
    if in_script(text, offset):
        return scripts.definitions(index, path, text, offset, "javascript")
    attr = attribute_at(text, offset)
    if attr is None:
        return []
    name, va, vb = attr
    value = text[va:vb]
    rel = offset - va
    if name in (
        "class",
        ":class",
        "classname",
        "class:list",
        "v-bind:class",
        "ngclass",
        "[ngclass]",
    ):
        tok = token_at(value, rel, _CLASS_CHARS)
        if tok is None:
            return []
        cls = value[tok[0] : tok[1]].strip(".:")
        if not cls or "{" in cls or "}" in cls:
            return []
        return styles.class_definitions(index, path, text, cls)
    if name == "id":
        tok = token_at(value, rel, r"\w\-")
        return styles.id_definitions(index, path, text, value[tok[0] : tok[1]]) if tok else []
    if (name.startswith("on") and len(name) > 2) or name.startswith(("@", "v-on:", "x-on:")):
        tok = token_at(value, rel, r"\w$")
        if tok is None:
            return []
        return scripts.function_definitions(index, path, text, value[tok[0] : tok[1]])
    if name in ("href", "src", "action", "data-src") and value and "{" not in value:
        return _file_reference(index, path, value)
    return []


def _file_reference(index: ProjectIndex, path: str, value: str) -> list[Location]:
    if re.match(r"^[a-z][\w+.-]*:|^#|^//", value):
        return []
    clean = value.split("?", 1)[0].split("#", 1)[0]
    bases = [os.path.dirname(path)] if path else []
    if index.root is not None:
        bases += [os.path.join(index.root, "public"), index.root]
    for base in bases:
        p = os.path.normpath(
            os.path.join(base, clean.lstrip("/") if clean.startswith("/") else clean)
        )
        if os.path.isfile(p):
            return [Location(p, 0, 0, None, value)]
    return []
