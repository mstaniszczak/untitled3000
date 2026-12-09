"""CSS, SCSS, Sass and Less: rules, variables, mixins.

* :func:`class_definitions` / :func:`id_definitions` — the rules whose selector has
  ``.name`` / ``#name``: the open file's ``<style>`` blocks first, then the project's
  stylesheets (``.css``, ``.scss``, ``.sass``, ``.less``; not ``node_modules``, minified
  files or ``public/build``). SCSS / Less nesting is followed, so ``.btn { &-primary {} }``
  defines ``.btn-primary``;
* in a stylesheet: ``$variable`` (``ns.$variable``) → ``$variable:``, ``@include name`` →
  ``@mixin name``, ``name(…)`` → ``@function name``, ``@extend %placeholder`` /
  ``@extend .class``, ``var(--x)`` → ``--x:``, Less ``@variable`` → ``@variable:``;
  searched in the file, then the files it ``@use`` / ``@forward`` / ``@import``\\ s
  (partials ``_name.scss``, ``index`` files, ``~package`` / ``package`` in
  ``node_modules``), then the whole project; ``url(…)`` / ``@import '…'`` → the file.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable

from untitled3000.core.definitions.common import (
    Location,
    ProjectIndex,
    blank,
    location,
    name_pattern,
    same_path,
    token_at,
)

STYLE_EXTS = (".css", ".scss", ".sass", ".less")
MAX_IMPORT_DEPTH = 12
MAX_PARENT_SELECTORS = 40  # of a nested rule (a long selector list times its children)


# -- selectors with nesting -----------------------------------------------------------------------
_LEXEMES = re.compile(
    r"""/\*.*?(?:\*/|\Z)                       # a block comment
      | (?P<line>//[^\n]*)                       # a line comment (SCSS, Less)
      | url\(\s*[^'")\s][^)\n]*\)               # an unquoted url(//host/x;y) is a value
      | "(?:[^"\\\n]|\\.)*"? | '(?:[^'\\\n]|\\.)*'?   # strings
      | \#\{[^{}\n]*\}                           # interpolation: its braces open no rule
    """,
    re.S | re.X,
)


def _clean(text: str, *, line_comments: bool = True) -> str:
    """Comments, strings and ``#{…}`` blanked — same length, same line breaks — so that
    braces, semicolons and commas inside them do not count. ``line_comments`` False for
    plain CSS, where ``//`` is not a comment."""

    def repl(m: re.Match[str]) -> str:
        if m.group("line") is not None and not line_comments:
            return "//" + _clean(m.group(0)[2:], line_comments=False)
        return blank(m)

    return _LEXEMES.sub(repl, text)


def _split_selectors(sel: str) -> list[tuple[str, int]]:
    """Top-level comma-separated parts with their offsets in ``sel``."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(sel):
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append((sel[start:i], start))
            start = i + 1
    parts.append((sel[start:], start))
    return parts


_PUNCT = re.compile(r"[{};]")


def rules(text: str, *, line_comments: bool = True) -> list[tuple[str, int, int]]:
    """Every rule of a stylesheet: ``(full selector, offset of the part in the text, end)``;
    nested selectors are joined with their parents (``&`` replaced)."""
    clean = _clean(text, line_comments=line_comments)
    out: list[tuple[str, int, int]] = []
    stack: list[list[str] | None] = []  # selector lists; None for an at-rule block
    seg_start = 0
    for m in _PUNCT.finditer(clean):
        i, ch = m.start(), m.group()
        if ch == "{":
            raw = clean[seg_start:i]
            stripped = raw.strip()
            parents = next((s for s in reversed(stack) if s is not None), [""])
            if not stripped or stripped.startswith("@") or stripped.endswith(":"):
                stack.append(None)  # an at-rule (@media …) or a nested property (font: {)
            else:
                full: list[str] = []
                for part, off in _split_selectors(raw):
                    p = part.strip()
                    if not p:
                        continue
                    at = seg_start + off + (len(part) - len(part.lstrip()))
                    for parent in parents[:MAX_PARENT_SELECTORS]:
                        joined = p.replace("&", parent) if "&" in p else f"{parent} {p}".strip()
                        full.append(joined)
                        out.append((joined, at, at + len(p)))
                stack.append(full or None)
        elif ch == "}" and stack:
            stack.pop()
        seg_start = i + 1
    return out


def _sass_rules(text: str) -> list[tuple[str, int, int]]:
    """Indented Sass: selectors are lines without ``:`` declarations (no nesting joins)."""
    out = []
    pos = 0
    for line in text.split("\n"):
        s = line.strip()
        if (
            s
            and not s.startswith(("@", "$", "//", "+", "="))
            and (":" not in s or s.startswith(("&", ".", "#")))
        ):
            at = pos + line.index(s)
            out.append((s, at, at + len(s)))
        pos += len(line) + 1
    return out


def _selector_pattern(sigil: str, name: str) -> re.Pattern[str]:
    """Matches a selector that names ``.name`` / ``#name`` (a stylesheet escapes special
    characters: the class ``md:flex`` is written ``.md\\:flex``)."""
    escaped = re.sub(r"([^\w-])", r"\\\1", name)
    alt = re.escape(name) if escaped == name else f"(?:{re.escape(name)}|{re.escape(escaped)})"
    return re.compile(re.escape(sigil) + alt + r"(?![\w\-\\])")


def _point(text: str, start: int, end: int, sigil: str, name: str) -> tuple[int, int]:
    """The ``.name`` inside a raw selector part, else the ``&`` that builds it."""
    raw = text[start:end]
    i = raw.find(sigil + name)
    if i >= 0:
        return start + i + 1, start + i + 1 + len(name)
    j = raw.find("&")
    if j >= 0:
        k = j + 1
        while k < len(raw) and re.match(r"[\w\-]", raw[k]):
            k += 1
        return start + j, start + k
    return start, end


def _style_blocks(text: str) -> list[tuple[int, int]]:
    return [
        (m.start(1), m.end(1))
        for m in re.finditer(r"<style\b[^>]*>(.*?)(?:</style|\Z)", text, re.S | re.I)
    ]


def _stylesheets(index: ProjectIndex) -> list[str]:
    files = [f for f in index.files(STYLE_EXTS) if not f.endswith((".min.css", ".map"))]
    if index.root is None:
        return files
    assets = os.path.join(index.root, "assets") + os.sep
    return sorted(files, key=lambda f: (not f.startswith(assets), f))


def _build_rules(path: str) -> Callable[[str], list[tuple[str, int, int]]]:
    low = path.lower()
    if low.endswith(".sass"):
        return _sass_rules
    if low.endswith(".css"):
        return lambda text: rules(text, line_comments=False)
    return rules


def _rules_of(index: ProjectIndex, path: str) -> list[tuple[str, int, int]]:
    return index.memo("css-rules", path, _build_rules(path)) or []


def _selector_definitions(
    index: ProjectIndex, path: str, text: str, sigil: str, name: str
) -> list[Location]:
    out: list[Location] = []
    label = f"{sigil}{name}"
    has = _selector_pattern(sigil, name).search
    tail = re.split(r"[^\w-]", name)[-1]  # a cheap test before the regex (escapes aside)
    own_ext = os.path.splitext(path)[1].lower() if path else ""
    blocks = [(0, len(text))] if own_ext in STYLE_EXTS else _style_blocks(text)
    for a, b in blocks:
        chunk = text[a:b]
        own_rules = (
            _build_rules(path)(chunk)
            if own_ext in STYLE_EXTS
            else rules(chunk, line_comments=False)
        )
        for sel, s, e in own_rules:
            if tail in sel and has(sel) is not None:
                p, q = _point(chunk, s, e, sigil, name)
                out.append(location(path, text, a + p, a + q, f"{label} — {sel.strip()}"))
    for f in _stylesheets(index):
        if path and same_path(f, path):
            continue
        ftext = index.read(f)
        if ftext is None:
            continue
        probe = name.split("-")[0] if sigil == "." else name
        if probe not in ftext and "&" not in ftext:
            continue
        for sel, s, e in _rules_of(index, f):
            if tail in sel and has(sel) is not None:
                p, q = _point(ftext, s, e, sigil, name)
                out.append(location(f, ftext, p, q, f"{label} — {sel.strip()}"))
                if len(out) >= 60:
                    return out
    return _dedupe(out)


def _dedupe(locs: list[Location]) -> list[Location]:
    seen, out = set(), []
    for loc in locs:
        key = (loc.path, loc.line)
        if key not in seen:
            seen.add(key)
            out.append(loc)
    return out


def class_definitions(index: ProjectIndex, path: str, text: str, name: str) -> list[Location]:
    return _selector_definitions(index, path, text, ".", name)


def id_definitions(index: ProjectIndex, path: str, text: str, name: str) -> list[Location]:
    return _selector_definitions(index, path, text, "#", name)


# -- imports --------------------------------------------------------------------------------------
_IMPORT = re.compile(r"""@(?:use|forward|import)\s+((?:(['"])[^'"]+\2\s*,?\s*)+)""")


def _import_targets(text: str) -> list[str]:
    out = []
    for m in _IMPORT.finditer(text):
        out += re.findall(r"""['"]([^'"]+)['"]""", m.group(1))
    return out


def resolve_import(index: ProjectIndex, base_file: str, spec: str) -> str | None:
    """The file of ``@use 'x'`` (``_x.scss``, ``x/_index.scss``, ``x.css``, ``~pkg/x``,
    ``pkg/x`` in ``node_modules``)."""
    if spec.startswith(("sass:", "http:", "https:", "//")) or spec.startswith("url("):
        return None
    bases = [os.path.dirname(base_file)] if base_file else []
    spec_n = spec
    if spec.startswith("~"):
        spec_n = spec[1:]
        bases = []
    if index.root is not None:
        bases += [
            os.path.join(index.root, "node_modules"),
            os.path.join(index.root, "assets", "styles"),
            os.path.join(index.root, "assets"),
        ]
    head, tail = os.path.split(spec_n)
    names = []
    if os.path.splitext(tail)[1] in STYLE_EXTS:
        names += [tail, "_" + tail]
    else:
        for ext in (".scss", ".sass", ".css", ".less"):
            names += [tail + ext, "_" + tail + ext]
        names += [
            os.path.join(tail, f"{p}index{ext}")
            for p in ("_", "")
            for ext in (".scss", ".sass", ".css")
        ]
    for base in bases:
        for n in names:
            p = os.path.normpath(os.path.join(base, head, n))
            if os.path.isfile(p):
                return p
    return None


def _import_closure(index: ProjectIndex, path: str, text: str) -> list[tuple[str, str]]:
    """``(path, text)`` of the files imported by ``path``, depth-first, each once."""
    out: list[tuple[str, str]] = []
    seen = {path}

    def walk(p: str, t: str, depth: int) -> None:
        if depth > MAX_IMPORT_DEPTH:
            return
        for spec in _import_targets(t):
            f = resolve_import(index, p, spec)
            if f is None or f in seen:
                continue
            seen.add(f)
            ft = index.read(f)
            if ft is None:
                continue
            out.append((f, ft))
            walk(f, ft, depth + 1)

    walk(path, text, 0)
    return out


def _search_staged(
    index: ProjectIndex, path: str, text: str, pattern: re.Pattern[str], title: str
) -> list[Location]:
    """Matches of ``pattern`` (group 1 = the name): the file, its imports, the project."""
    own = [location(path, text, m.start(1), m.end(1), title) for m in pattern.finditer(text)]
    if own:
        return own
    imported = []
    for f, t in _import_closure(index, path, text):
        imported += [location(f, t, m.start(1), m.end(1), title) for m in pattern.finditer(t)]
    if imported:
        return imported
    project = []
    for f in _stylesheets(index):
        if same_path(f, path):
            continue
        t = index.read(f)
        if t is None:
            continue
        project += [location(f, t, m.start(1), m.end(1), title) for m in pattern.finditer(t)]
    return project


# -- the entry point ------------------------------------------------------------------------------
def definitions(
    index: ProjectIndex, path: str, text: str, offset: int, syntax: str
) -> list[Location]:
    sass = syntax in ("scss", "sass")
    tok = token_at(text, offset, r"\w\-$@%.#")
    if tok is None:
        return []
    a, b = tok
    word = text[a:b]
    # namespaced members: ``vars.$gap``, ``mixins.button()``
    if "." in word and not word.startswith("."):
        ns, _, rest = word.rpartition(".")
        if re.fullmatch(r"[\w\-]+", ns) and rest:
            a += len(ns) + 1
            word = rest
    line_start = text.rfind("\n", 0, a) + 1
    before = text[line_start:a]
    after = text[b:]

    # url(…) / @import '…'
    sm = re.search(
        r"""(?:url\(\s*|@(?:use|forward|import)\s+)(['"]?)([^'")]*)$""", text[line_start:offset]
    )
    if sm is not None and (sm.group(1) or "url(" in sm.group(0)):
        spec_end = re.match(r"""[^'")\s]*""", text[offset:])
        spec = sm.group(2) + (spec_end.group(0) if spec_end else "")
        if spec:
            if "url(" in sm.group(0):
                p = os.path.normpath(os.path.join(os.path.dirname(path), spec.split("?")[0]))
                return [Location(p, 0, 0, None, spec)] if os.path.isfile(p) else []
            f = resolve_import(index, path, spec)
            return [Location(f, 0, 0, None, spec)] if f else []

    if word.startswith("--") or (word.startswith("-") and before.endswith("-")):
        name = word if word.startswith("--") else "-" + word
        pattern = re.compile(r"(" + re.escape(name) + r")\s*:")
        return _custom_property(index, path, text, pattern, name)
    if word.startswith("$"):
        name = word[1:]
        pattern = re.compile(r"(?m)^[ \t]*(\$" + name_pattern(name, sass=True) + r")\s*:")
        return _search_staged(index, path, text, pattern, f"${name}")
    if word.startswith("@") and syntax == "less":
        name = word[1:]
        pattern = re.compile(r"(?m)^[ \t]*(@" + re.escape(name) + r")\s*:")
        return _search_staged(index, path, text, pattern, f"@{name}")
    if word.startswith("%"):
        name = word[1:]
        pattern = re.compile(r"(?m)^[ \t]*(%" + name_pattern(name, sass=True) + r")\b(?![\w-])")
        return _search_staged(index, path, text, pattern, f"%{name}")
    if word.startswith(".") and re.search(r"@extend\s+$", before):
        return class_definitions(index, path, text, word[1:])
    word = word.lstrip("@.#%")
    if not word:
        return []
    if re.search(r"@include\s+(?:[\w\-]+\.)?$", before) or (sass and before.rstrip().endswith("+")):
        pattern = re.compile(
            r"(?m)(?:@mixin\s+|^=)(" + name_pattern(word, sass=True) + r")\b(?![\w-])"
        )
        return _search_staged(index, path, text, pattern, f"@mixin {word}")
    if sass and after.startswith("("):
        pattern = re.compile(r"@function\s+(" + name_pattern(word, sass=True) + r")\s*\(")
        found = _search_staged(index, path, text, pattern, f"@function {word}")
        if found:
            return found
        pattern = re.compile(r"@mixin\s+(" + name_pattern(word, sass=True) + r")\b(?![\w-])")
        return _search_staged(index, path, text, pattern, f"@mixin {word}")
    return []


def _custom_property(
    index: ProjectIndex, path: str, text: str, pattern: re.Pattern[str], name: str
) -> list[Location]:
    out = [location(path, text, m.start(1), m.end(1), name) for m in pattern.finditer(text)]
    for f in _stylesheets(index):
        if same_path(f, path):
            continue
        t = index.read(f)
        if t is None or name not in t:
            continue
        out += [location(f, t, m.start(1), m.end(1), name) for m in pattern.finditer(t)]
        if len(out) >= 60:
            break
    return _dedupe(out)
