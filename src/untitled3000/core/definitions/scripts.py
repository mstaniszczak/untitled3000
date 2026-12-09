"""JavaScript / TypeScript: functions by name, and module paths.

* :func:`function_definitions` — ``function name(``, ``const name = (…) =>`` /
  ``= function``, ``name(…) {`` methods, ``name: function``, ``window.name =``,
  ``export function name``: the open file first (its ``<script>`` blocks in a template),
  then the project's scripts (``assets/`` first; not ``node_modules``, ``public/build``,
  minified files);
* in a script: ``import … from './x'`` / ``require('./x')`` / ``import('./x')`` → the file
  (extensions and ``index`` files tried), any other identifier → its function, class or
  variable declaration.
"""

from __future__ import annotations

import json
import os
import re

from untitled3000.core.definitions.common import (
    Location,
    ProjectIndex,
    location,
    same_path,
    token_at,
)

SCRIPT_EXTS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".vue")
_NOT_METHODS = frozenset(
    [
        "if",
        "for",
        "while",
        "switch",
        "catch",
        "function",
        "return",
        "typeof",
        "new",
        "else",
        "do",
        "with",
    ]
)


def _patterns(name: str) -> list[re.Pattern[str]]:
    n = re.escape(name)
    return [
        re.compile(r"\bfunction\s*\*?\s*(" + n + r")\s*[(<]"),
        re.compile(
            r"\b(?:const|let|var)\s+(" + n + r")\s*(?::[^=\n]+)?=\s*(?:async\s+)?"
            r"(?:function\b|\([^)]*\)\s*(?::\s*[^=]+)?=>|[\w$]+\s*=>)"
        ),
        re.compile(
            r"(?m)^[ \t]*(?:(?:public|private|protected|static|async|get|set|override)\s+)*("
            + n
            + r")\s*\([^)]*\)\s*(?::\s*[^{]+)?\{"
        ),
        re.compile(r"\b(" + n + r")\s*:\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>)"),
        re.compile(r"\b(?:window|globalThis|self|exports|module\.exports)\.(" + n + r")\s*="),
        re.compile(r"\.prototype\.(" + n + r")\s*="),
        re.compile(r"\bclass\s+(" + n + r")\b"),
    ]


def _matches(path: str, text: str, name: str) -> list[Location]:
    out = []
    for p in _patterns(name):
        for m in p.finditer(text):
            if name in _NOT_METHODS:
                continue
            out.append(location(path, text, m.start(1), m.end(1), f"{name}()"))
    out.sort(key=lambda loc: (loc.line, loc.col))
    return out


def _scripts(index: ProjectIndex) -> list[str]:
    files = [f for f in index.files(SCRIPT_EXTS) if not re.search(r"[.-]min\.js$|\.d\.ts$", f)]
    if index.root is None:
        return files
    assets = os.path.join(index.root, "assets") + os.sep
    return sorted(files, key=lambda f: (not f.startswith(assets), f))


def function_definitions(index: ProjectIndex, path: str, text: str, name: str) -> list[Location]:
    if not name or name in _NOT_METHODS:
        return []
    own = _matches(path, text, name)
    if own:
        return own
    out: list[Location] = []
    for f in _scripts(index):
        if same_path(f, path):
            continue
        t = index.read(f)
        if t is None or name not in t:
            continue
        out += _matches(f, t, name)
        if len(out) >= 40:
            break
    return out


def resolve_module(index: ProjectIndex, base_file: str, spec: str) -> str | None:
    if not spec.startswith((".", "/")):
        if index.root is None:
            return None
        bases = [os.path.join(index.root, "node_modules"), os.path.join(index.root, "assets")]
    else:
        bases = [os.path.dirname(base_file)]
    for base in bases:
        p = os.path.normpath(os.path.join(base, spec))
        for cand in (
            [p] + [p + e for e in SCRIPT_EXTS] + [os.path.join(p, "index" + e) for e in SCRIPT_EXTS]
        ):
            if os.path.isfile(cand):
                return cand
        pkg = os.path.join(p, "package.json")
        if os.path.isfile(pkg):
            try:
                data = json.loads(index.read(pkg) or "{}")
            except ValueError:
                data = {}
            main = (data.get("module") or data.get("main")) if isinstance(data, dict) else None
            if isinstance(main, str) and os.path.isfile(os.path.join(p, main)):
                return os.path.normpath(os.path.join(p, main))
    return None


def definitions(
    index: ProjectIndex, path: str, text: str, offset: int, syntax: str
) -> list[Location]:
    line_start = text.rfind("\n", 0, offset) + 1
    head = text[line_start:offset]
    m = re.search(r"""(?:\bfrom\s+|\bimport\s*\(?\s*|\brequire\s*\(\s*)(['"])([^'"]*)$""", head)
    if m is not None:
        rest = re.match(r"""[^'"]*""", text[offset:])
        spec = m.group(2) + (rest.group(0) if rest else "")
        f = resolve_module(index, path, spec)
        return [Location(f, 0, 0, None, spec)] if f else []
    tok = token_at(text, offset, r"\w$")
    if tok is None:
        return []
    a, b = tok
    name = text[a:b]
    if re.match(r"\d", name) or name in _NOT_METHODS:
        return []
    own = _matches(path, text, name)
    if own:
        return own
    # imported by name: look in that module before the rest of the project
    imp = re.search(
        r"\bimport\s+(?:[\w$]+\s*,\s*)?\{[^}]*?\b(?:([\w$]+)\s+as\s+)?"
        + re.escape(name)
        + r"\b[^}]*\}\s*from\s*(['\"])([^'\"\n]+)\2",
        text,
    )
    if imp is not None:
        module = resolve_module(index, path, imp.group(3))
        mtext = index.read(module) if module else None
        if module and mtext is not None:
            hit = _matches(module, mtext, imp.group(1) or name)
            if hit:
                return hit
    found = function_definitions(index, path, text, name)
    if found:
        return found
    # a variable / import binding in the file
    decl = re.compile(
        r"\b(?:const|let|var|import)\s+(?:\{[^}]*?\b|\*\s+as\s+)?(" + re.escape(name) + r")\b"
    )
    for dm in decl.finditer(text):
        if dm.start(1) != a:
            return [location(path, text, dm.start(1), dm.end(1), name)]
    return []
