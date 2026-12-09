"""PHP: go to the definition of the name under the caret without a language server.

* class / interface / trait / enum names (``use`` lines, ``new Foo``, type hints,
  ``Foo::class``, attributes): resolved with the file's ``namespace`` and ``use`` imports,
  then found through Composer's PSR-4 map (``composer.json`` and
  ``vendor/composer/autoload_psr4.php``), its class map, or a search of the project;
* members: ``$this->method()``, ``$this->property``, ``self::CONST``, ``static::create()``,
  ``parent::__construct()``, ``Foo::bar()``, ``$repo->find()`` when the type of ``$repo``
  is known (a parameter's type, ``= new Foo``, ``/** @var Foo $repo */``, a typed
  property, a method's return type in a chain ``$this->a()->b()``); looked up in the class,
  its parents and traits; an unknown receiver: every method of that name in the project;
* variables: the first place the variable appears in its function (a parameter, the first
  assignment) — what JetBrains calls the declaration;
* functions: ``foo()`` declared in the project;
* strings that are a class name (``'App\\Entity\\Post'``): the class.

What a framework adds to strings (Symfony's route names, templates, message keys) is a
plugin's business: its definition provider is asked before this lookup.

Markup outside ``<?php … ?>`` is HTML (``markup.py``).
"""

from __future__ import annotations

import functools
import os
import re
from dataclasses import dataclass, field

from untitled3000.core.definitions import markup
from untitled3000.core.definitions.common import (
    Location,
    ProjectIndex,
    args_end,
    location,
    token_at,
)
from untitled3000.core.paths import path_key
from untitled3000.core.php_outline import php_outline
from untitled3000.core.symbols import Symbol, SymbolKind

_IDENT = r"A-Za-z0-9_\x80-\uffff"
_QNAME = re.compile(
    r"\\?[A-Za-z_\x80-\uffff][\w\x80-\uffff]*(?:\\[A-Za-z_\x80-\uffff][\w\x80-\uffff]*)*"
)
_SCALARS = frozenset(
    [
        "int",
        "float",
        "string",
        "bool",
        "array",
        "object",
        "mixed",
        "void",
        "null",
        "never",
        "callable",
        "iterable",
        "false",
        "true",
        "resource",
        "numeric",
    ]
)
_KEYWORDS = frozenset(
    [
        "if",
        "else",
        "elseif",
        "while",
        "for",
        "foreach",
        "switch",
        "case",
        "default",
        "break",
        "continue",
        "return",
        "function",
        "fn",
        "class",
        "interface",
        "trait",
        "enum",
        "extends",
        "implements",
        "new",
        "clone",
        "use",
        "namespace",
        "public",
        "protected",
        "private",
        "static",
        "abstract",
        "final",
        "readonly",
        "const",
        "var",
        "echo",
        "print",
        "isset",
        "unset",
        "empty",
        "list",
        "array",
        "match",
        "throw",
        "try",
        "catch",
        "finally",
        "instanceof",
        "insteadof",
        "as",
        "and",
        "or",
        "xor",
        "global",
        "yield",
        "include",
        "require",
        "include_once",
        "require_once",
        "declare",
        "goto",
        "exit",
        "die",
    ]
)
MAX_PARENTS = 10
#: a type in ``@var``: ``Foo``, ``?Foo``, ``Foo|null``, ``array<int, Foo>``
_VAR_TYPE = r"[?\w\\|<>]+(?:,[ \t]?[?\w\\|<>]+)*"
MAX_GUESSES = 30


# -- the file's context: namespace and imports --------------------------------------------------
@dataclass
class FileContext:
    path: str
    text: str
    namespace: str = ""
    uses: dict[str, str] = field(default_factory=dict)  # alias (lower) -> FQCN
    functions: dict[str, str] = field(default_factory=dict)  # use function

    def resolve(self, name: str) -> str:
        """The fully qualified name of a class name written in this file."""
        if name.startswith("\\"):
            return name[1:]
        head, _, rest = name.partition("\\")
        full = self.uses.get(head.lower())
        if full is not None:
            return f"{full}\\{rest}" if rest else full
        return f"{self.namespace}\\{name}" if self.namespace else name


_NAMESPACE = re.compile(r"^\s*namespace\s+([\w\\]+)\s*[;{]", re.M)
_USE = re.compile(r"^use\s+(function\s+|const\s+)?([^;(]+);", re.M)


def file_context(path: str, text: str) -> FileContext:
    ctx = FileContext(path, text)
    m = _NAMESPACE.search(text)
    if m is not None:
        ctx.namespace = m.group(1).strip("\\")
    for m in _USE.finditer(text):
        kind = (m.group(1) or "").strip()
        body = " ".join(m.group(2).split())
        entries: list[str] = []
        if "{" in body:
            prefix, _, group = body.partition("{")
            for part in group.rstrip("}").split(","):
                if part.strip():
                    entries.append(prefix.strip() + part.strip())
        else:
            entries = [p.strip() for p in body.split(",") if p.strip()]
        for entry in entries:
            full, _, alias = entry.partition(" as ")
            full = full.strip().strip("\\")
            alias = (alias.strip() or full.rsplit("\\", 1)[-1]).lower()
            if kind == "function":
                ctx.functions[alias] = full
            elif kind == "":
                ctx.uses[alias] = full
    return ctx


# -- Composer: where a class lives --------------------------------------------------------------
_PSR4_LINE = re.compile(r"""^\s*'((?:[^'\\]|\\.)*)'\s*=>\s*array\((.*)\),?\s*$""", re.M)
_PATH_PART = re.compile(r"""\$(vendorDir|baseDir)\s*\.\s*'([^']*)'""")
_CLASSMAP_LINE = re.compile(
    r"""^\s*'((?:[^'\\]|\\.)*)'\s*=>\s*\$(vendorDir|baseDir)\s*\.\s*'([^']*)'""", re.M
)


def _unescape(s: str) -> str:
    return s.replace("\\\\", "\\").replace("\\'", "'")


def _composer_json_psr4(root: str, text: str) -> list[tuple[str, list[str]]]:
    import json

    try:
        data = json.loads(text)
    except ValueError:
        return []
    out: list[tuple[str, list[str]]] = []
    for section in ("autoload", "autoload-dev"):
        psr4 = (data.get(section) or {}).get("psr-4") or {}
        if not isinstance(psr4, dict):
            continue
        for prefix, dirs in psr4.items():
            dirs = [dirs] if isinstance(dirs, str) else list(dirs or [])
            out.append((prefix, [os.path.join(root, d) for d in dirs if isinstance(d, str)]))
    return out


def _psr4_file(root: str, text: str) -> list[tuple[str, list[str]]]:
    vendor = os.path.join(root, "vendor")
    out = []
    for m in _PSR4_LINE.finditer(text):
        dirs = []
        for base, rest in _PATH_PART.findall(m.group(2)):
            dirs.append((vendor if base == "vendorDir" else root) + _unescape(rest))
        out.append((_unescape(m.group(1)), dirs))
    return out


def _classmap_file(root: str, text: str) -> dict[str, str]:
    vendor = os.path.join(root, "vendor")
    return {
        _unescape(m.group(1)).lower(): (vendor if m.group(2) == "vendorDir" else root)
        + _unescape(m.group(3))
        for m in _CLASSMAP_LINE.finditer(text)
    }


def psr4_map(index: ProjectIndex) -> list[tuple[str, list[str]]]:
    """``(namespace prefix with trailing \\, [folders])``, longest prefix first."""
    if index.root is None:
        return []
    root = index.root
    pairs: list[tuple[str, list[str]]] = []
    cj = os.path.join(root, "composer.json")
    pairs += index.memo("composer-json", cj, lambda t: _composer_json_psr4(root, t)) or []
    af = os.path.join(root, "vendor", "composer", "autoload_psr4.php")
    pairs += index.memo("autoload-psr4", af, lambda t: _psr4_file(root, t)) or []
    return sorted(pairs, key=lambda p: -len(p[0]))


def _inside(root: str | None, path: str) -> bool:
    """Is ``path`` in the project folder (``vendor/`` included)? ``composer.json`` and the
    autoload files belong to the project: an absolute folder or ``../..`` in them must not
    make a click read files elsewhere on the disk."""
    if root is None:
        return False
    r = path_key(root).rstrip("\\/")
    p = path_key(path)
    return p == r or p.startswith((r + os.sep, r + "/"))


def class_file(index: ProjectIndex, fqcn: str) -> str | None:
    """The file declaring the class ``fqcn`` (PSR-4, then the class map); None if unknown."""
    fqcn = fqcn.strip("\\")
    for prefix, dirs in psr4_map(index):
        if prefix and not fqcn.lower().startswith(prefix.lower()):
            continue
        rest = fqcn[len(prefix) :].replace("\\", os.sep) + ".php"
        for d in dirs:
            p = os.path.normpath(os.path.join(d, rest))
            if _inside(index.root, p) and os.path.isfile(p):
                return p
    if index.root is not None:
        cm = os.path.join(index.root, "vendor", "composer", "autoload_classmap.php")
        mapping = index.memo("autoload-classmap", cm, lambda t: _classmap_file(index.root or "", t))
        if mapping:
            hit = mapping.get(fqcn.lower())
            if hit is not None and _inside(index.root, hit) and os.path.isfile(hit):
                return os.path.normpath(hit)
    return None


def _decl_pattern(short: str) -> re.Pattern[str]:
    return re.compile(
        r"^[ \t]*(?:#\[[^\n]*\][ \t]*)?(?:(?:abstract|final|readonly)\s+)*"
        r"(?:class|interface|trait|enum)\s+(" + re.escape(short) + r")\b",
        re.M | re.I,
    )


def find_class(index: ProjectIndex, fqcn: str) -> tuple[str, str, re.Match[str]] | None:
    """``(path, text, match of the declaration's name)`` of a class."""
    fqcn = fqcn.strip("\\")
    short = fqcn.rsplit("\\", 1)[-1]
    if not short or short.lower() in _SCALARS:
        return None
    pattern = _decl_pattern(short)
    path = class_file(index, fqcn)
    if path is not None:
        text = index.read(path)
        if text is not None:
            m = pattern.search(text)
            if m is not None:
                return path, text, m
    # not autoloadable (a project without Composer, a moved file): search the project
    ns = fqcn.rsplit("\\", 1)[0] if "\\" in fqcn else ""
    fallback: tuple[str, str, re.Match[str]] | None = None
    for f in index.files((".php",)):
        if short.lower() not in os.path.basename(f).lower() and fallback is not None:
            continue
        text = index.read(f)
        if text is None or short not in text:
            continue
        m = pattern.search(text)
        if m is None:
            continue
        nm = _NAMESPACE.search(text)
        if (nm.group(1).strip("\\") if nm else "") == ns:
            return f, text, m
        if fallback is None:
            fallback = (f, text, m)
    return fallback


# -- classes: members, parents ------------------------------------------------------------------
@dataclass
class ClassInfo:
    fqcn: str
    ctx: FileContext
    symbol: Symbol | None
    decl: re.Match[str] | None

    @property
    def path(self) -> str:
        return self.ctx.path


def class_info(index: ProjectIndex, fqcn: str) -> ClassInfo | None:
    found = find_class(index, fqcn)
    if found is None:
        return None
    path, text, m = found
    ctx = file_context(path, text)
    short = m.group(1)
    symbols = index.memo("php-outline", path, php_outline) or []
    sym = next((s for s in symbols if s.name.lower() == short.lower()), None)
    return ClassInfo(fqcn, ctx, sym, m)


def _class_header(info: ClassInfo) -> str:
    if info.decl is None:
        return ""
    text = info.ctx.text
    end = text.find("{", info.decl.end())
    return text[info.decl.start() : end if end >= 0 else len(text)]


def _class_body(info: ClassInfo) -> tuple[int, int]:
    text = info.ctx.text
    if info.symbol is None or info.decl is None:
        return 0, len(text)
    a = text.find("{", info.decl.end())
    return (a if a >= 0 else 0), _offset_of_pos(text, info.symbol.range.end)


@functools.lru_cache(maxsize=8)
def _line_starts(text: str) -> tuple[int, ...]:
    starts = [0]
    find = text.find
    i = find("\n")
    while i >= 0:
        starts.append(i + 1)
        i = find("\n", i + 1)
    return tuple(starts)


def _offset_of_pos(text: str, pos: tuple[int, int]) -> int:
    """The character offset of a ``Pos`` (0-based line, UTF-8 byte column)."""
    line, col = pos
    starts = _line_starts(text)
    if line >= len(starts):
        return len(text)
    start = starts[line]
    end = starts[line + 1] - 1 if line + 1 < len(starts) else len(text)
    line_text = text[start:end]
    if col <= 0:
        return start
    if line_text.isascii():
        return start + min(col, len(line_text))
    return start + len(line_text.encode("utf-8")[:col].decode("utf-8", "ignore"))


def parents(info: ClassInfo) -> list[str]:
    """``extends`` first, then the traits used in the body, then ``implements``."""
    header = _class_header(info)
    out: list[str] = []
    m = re.search(r"\bextends\s+([\w\\,\s]+?)(?:\bimplements\b|$)", header, re.S)
    if m is not None:
        out += [info.ctx.resolve(n.strip()) for n in m.group(1).split(",") if n.strip()]
    a, b = _class_body(info)
    body = info.ctx.text[a:b]
    for t in re.finditer(r"^[ \t]+use\s+([\w\\][\w\\,\s]*?)\s*[;{]", body, re.M):
        out += [info.ctx.resolve(n.strip()) for n in t.group(1).split(",") if n.strip()]
    m = re.search(r"\bimplements\s+([\w\\,\s]+)$", header, re.S)
    if m is not None:
        out += [info.ctx.resolve(n.strip()) for n in m.group(1).split(",") if n.strip()]
    return out


_MEMBER_KINDS = {
    "method": (SymbolKind.METHOD, SymbolKind.CONSTRUCTOR, SymbolKind.FUNCTION),
    "property": (SymbolKind.PROPERTY, SymbolKind.FIELD),
    "constant": (SymbolKind.CONSTANT, SymbolKind.ENUM_MEMBER),
}


def _own_member(info: ClassInfo, name: str, kinds: tuple[str, ...]) -> Symbol | None:
    if info.symbol is None:
        return None
    wanted = name.lstrip("$")
    for kind in kinds:
        for child in info.symbol.children:
            if child.kind not in _MEMBER_KINDS[kind]:
                continue
            cname = child.name.lstrip("$")
            same = cname.lower() == wanted.lower() if kind == "method" else cname == wanted
            if same:
                return child
    return None


def find_member(
    index: ProjectIndex, fqcn: str, name: str, kinds: tuple[str, ...]
) -> tuple[ClassInfo, Symbol] | None:
    """The member ``name`` of ``fqcn`` or of the first parent / trait / interface that has
    one (breadth-first, at most :data:`MAX_PARENTS` classes)."""
    queue, seen = [fqcn], set()
    while queue and len(seen) < MAX_PARENTS:
        cur = queue.pop(0)
        if cur.lower() in seen:
            continue
        seen.add(cur.lower())
        info = class_info(index, cur)
        if info is None:
            continue
        sym = _own_member(info, name, kinds)
        if sym is not None:
            return info, sym
        queue += parents(info)
    return None


def _symbol_location(info: ClassInfo, sym: Symbol, title: str = "") -> Location:
    s = sym.selection_range
    return Location(
        info.path,
        s.start.line,
        s.start.col,
        s.end.col if s.end.line == s.start.line else None,
        title,
    )


def _class_location(info: ClassInfo) -> Location:
    assert info.decl is not None
    return location(info.path, info.ctx.text, info.decl.start(1), info.decl.end(1), info.fqcn)


# -- types ----------------------------------------------------------------------------------------
def _first_class_type(ctx: FileContext, types: str) -> str | None:
    """The first class in a type (``?Foo``, ``Foo|null``, ``Collection<int, Foo>``)."""
    types = re.sub(r"<.*", "", types)
    for t in re.split(r"[|&()?\s]+", types):
        t = t.strip()
        if not t or t.lower() in _SCALARS:
            continue
        if t.lower() in ("self", "static", "$this"):
            return "self"
        if _QNAME.fullmatch(t):
            return ctx.resolve(t)
    return None


def property_type(info: ClassInfo, name: str) -> str | None:
    text = info.ctx.text
    n = re.escape(name.lstrip("$"))
    m = re.search(
        r"(?:public|protected|private|var|readonly)\s+(?:(?:static|readonly)\s+)*([?\w\\|&]+)\s+\$"
        + n
        + r"\b",
        text,
    )
    if m is not None:
        t = _first_class_type(info.ctx, m.group(1))
        if t is not None:
            return info.fqcn if t == "self" else t
    m = re.search(
        # no two neighbouring parts can match the same characters and every run is bounded:
        # a long run of blanks that is not a docblock must not make the search crawl
        r"@var[ \t]+(" + _VAR_TYPE + r")(?:[ \t]+\$" + n + r"\b)?[ \t]*(?:\n[ \t]*)?\*/"
        r"\s{0,80}(?:#\[[^\n]{0,300}\]\s{0,80}){0,5}"
        r"(?:public|protected|private|var)\b[^;]{0,300}\$" + n + r"\b",
        text,
    )
    if m is not None:
        t = _first_class_type(info.ctx, m.group(1))
        if t is not None:
            return info.fqcn if t == "self" else t
    return None


def method_return_type(info: ClassInfo, sym: Symbol) -> str | None:
    text = info.ctx.text
    start = _offset_of_pos(text, sym.selection_range.end)
    i = text.find("(", start)
    if i < 0:
        return None
    j = args_end(text, i + 1)
    m = re.match(r"\s*:\s*([?\w\\|&()]+)", text[j + 1 : j + 200])
    if m is not None:
        t = _first_class_type(info.ctx, m.group(1))
        if t is not None:
            return info.fqcn if t == "self" else t
    head = text[
        max(0, _offset_of_pos(text, sym.range.start) - 800) : _offset_of_pos(text, sym.range.start)
    ]
    doc = head.rfind("/**")
    if doc >= 0:
        r = re.search(r"@return\s+([?\w\\|<>,]+)", head[doc:])
        if r is not None:
            t = _first_class_type(info.ctx, r.group(1))
            if t is not None:
                return info.fqcn if t == "self" else t
    return None


# -- the code around the caret ------------------------------------------------------------------
def in_php(text: str, offset: int) -> bool:
    """Is ``offset`` inside ``<?php … ?>`` (or a file that never leaves PHP)?"""
    open_at = max(text.rfind("<?php", 0, offset), text.rfind("<?=", 0, offset))
    if open_at < 0:
        return False
    close = text.rfind("?>", open_at, offset)
    return close < 0


def _string_at(line: str, col: int) -> tuple[int, int, str] | None:
    """The quoted string of the line containing column ``col``: ``(start, end, quote)``
    of its contents."""
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if ch in "'\"":
            j = i + 1
            while j < n and line[j] != ch:
                j += 2 if line[j] == "\\" else 1
            if i < col <= j or (col == i + 1):
                return i + 1, min(j, n), ch
            i = j + 1
            continue
        comment = line[i : i + 2] in ("//", "/*") or (ch == "#" and line[i : i + 2] != "#[")
        if comment:
            return None
        i += 1
    return None


def _enclosing_function(symbols: list[Symbol], text: str, offset: int) -> tuple[int, int] | None:
    """Character range of the innermost function or method around ``offset``."""
    best: tuple[int, int] | None = None
    stack = list(symbols)
    while stack:
        s = stack.pop()
        if s.kind in (SymbolKind.METHOD, SymbolKind.FUNCTION, SymbolKind.CONSTRUCTOR):
            a, b = _offset_of_pos(text, s.range.start), _offset_of_pos(text, s.range.end)
            if a <= offset <= b and (best is None or a >= best[0]):
                best = (a, b)
        stack.extend(s.children)
    if best is None:
        return None
    # closures: ``function (…) use (…) {`` / ``fn (…) =>`` nested in the method
    a, b = best
    inner = list(re.finditer(r"\b(?:function|fn)\s*&?\s*\(", text[a:offset]))
    for m in reversed(inner):
        start = a + m.start()
        if m.start() == 0:
            break
        brace = text.find("{", start)
        if text[start:].startswith("fn"):
            return start, b
        if 0 <= brace < offset:
            end = _matching_brace(text, brace)
            if end >= offset:
                return start, end
    return best


def _matching_brace(text: str, i: int) -> int:
    depth = 0
    for j in range(i, len(text)):
        ch = text[j]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return j
    return len(text)


def _current_class(ctx: FileContext, symbols: list[Symbol], offset: int) -> ClassInfo | None:
    text = ctx.text
    for s in symbols:
        if s.kind in (SymbolKind.CLASS, SymbolKind.INTERFACE, SymbolKind.ENUM, SymbolKind.STRUCT):
            a, b = _offset_of_pos(text, s.range.start), _offset_of_pos(text, s.range.end)
            if a <= offset <= b:
                fqcn = f"{ctx.namespace}\\{s.name}" if ctx.namespace else s.name
                decl = _decl_pattern(s.name).search(text)
                return ClassInfo(fqcn, ctx, s, decl)
    return None


def variable_type(ctx: FileContext, scope: str, var: str) -> str | None:
    n = re.escape(var)
    for pattern in (
        r"([?\w\\|]+)\s+(?:&\s*)?(?:\.\.\.\s*)?\$" + n + r"\b\s*[,)=]",  # a typed parameter
        r"\$" + n + r"\s*=\s*new\s+([\w\\]+)",
        r"@var\s+([?\w\\|<>,]+)\s+\$" + n + r"\b",
        r"catch\s*\(\s*([\w\\|]+)\s+\$" + n + r"\b",
        r"\$" + n + r"\s*=\s*([\w\\]+)::(?:new|create|from|getInstance)\w*\s*\(",
    ):
        for m in re.finditer(pattern, scope):
            t = _first_class_type(ctx, m.group(1))
            if t is not None and t != "self":
                return t
    return None


@dataclass
class _Seg:
    name: str  # "$this", "$repo", "Foo", "find"
    call: bool


def _chain_before(text: str, end: int) -> list[_Seg] | None:
    """The receiver chain that ends at ``end`` (just before ``->`` / ``::``):
    ``$this->repo->findBy(…)`` → [$this, repo, findBy()]. None when it is not one."""
    segs: list[_Seg] = []
    i = end
    while True:
        j = i
        while j > 0 and text[j - 1] in " \t\r\n":
            j -= 1
        call = False
        if j > 0 and text[j - 1] == ")":
            depth, k = 0, j - 1
            while k >= 0:
                if text[k] == ")":
                    depth += 1
                elif text[k] == "(":
                    depth -= 1
                    if depth == 0:
                        break
                k -= 1
            if k < 0:
                return None
            call, j = True, k
            while j > 0 and text[j - 1] in " \t":
                j -= 1
        k = j
        while k > 0 and re.match(f"[{_IDENT}\\\\]", text[k - 1]):
            k -= 1
        if k > 0 and text[k - 1] == "$":
            k -= 1
        name = text[k:j]
        if not name:
            return None
        segs.append(_Seg(name, call))
        if name.startswith("$"):
            break  # a variable starts the chain
        p = k
        while p > 0 and text[p - 1] in " \t\r\n":
            p -= 1
        if text[max(0, p - 3) : p] == "?->":
            i = p - 3
        elif text[max(0, p - 2) : p] in ("->", "::"):
            i = p - 2
        else:
            break
    segs.reverse()
    return segs


def _eval_chain(
    index: ProjectIndex,
    ctx: FileContext,
    current: ClassInfo | None,
    scope: str,
    segs: list[_Seg],
) -> str | None:
    """The class of the value the chain evaluates to (None: unknown)."""
    if not segs:
        return None
    head = segs[0]
    t: str | None
    if head.name == "$this":
        t = current.fqcn if current else None
    elif head.name.startswith("$"):
        t = variable_type(ctx, scope, head.name[1:])
    elif head.name.lower() in ("self", "static"):
        t = current.fqcn if current else None
    elif head.name.lower() == "parent":
        ps = parents(current) if current else []
        t = ps[0] if ps else None
    elif head.call:
        return None  # a function's result
    else:
        t = ctx.resolve(head.name)
    for seg in segs[1:]:
        if t is None:
            return None
        kinds = ("method",) if seg.call else ("property",)
        hit = find_member(index, t, seg.name, kinds)
        if hit is None:
            return None
        info, sym = hit
        t = method_return_type(info, sym) if seg.call else property_type(info, sym.name)
    return t


# -- the entry point ------------------------------------------------------------------------------
def definitions(index: ProjectIndex, path: str, text: str, offset: int) -> list[Location]:
    if not in_php(text, offset):
        return markup.definitions(index, path, text, offset, "php")
    line, bol = _line(text, offset)
    col = offset - bol
    s = _string_at(line, col)
    if s is not None:
        return _string_definitions(index, path, text, line, bol, s)
    return _code_definitions(index, path, text, offset)


def _line(text: str, offset: int) -> tuple[str, int]:
    bol = text.rfind("\n", 0, offset) + 1
    eol = text.find("\n", offset)
    return text[bol : eol if eol >= 0 else len(text)], bol


def _string_definitions(
    index: ProjectIndex, path: str, text: str, line: str, bol: int, s: tuple[int, int, str]
) -> list[Location]:
    a, b, _q = s
    value = line[a:b]
    if re.fullmatch(r"\\?[A-Z][\w]*(?:\\\\?[A-Za-z_]\w*)+", value):  # 'App\\Entity\\Post'
        info = class_info(index, value.replace("\\\\", "\\"))
        return [_class_location(info)] if info is not None and info.decl is not None else []
    return []


def _code_definitions(index: ProjectIndex, path: str, text: str, offset: int) -> list[Location]:
    tok = token_at(text, offset, _IDENT + r"\\$")
    if tok is None:
        return []
    a, b = tok
    word = text[a:b]
    # a variable: ``$name`` (the caret on ``$`` or the name)
    if "$" in word:
        dollar = word.rfind("$")
        a += dollar
        word = word[dollar:]
    word = word.rstrip("\\")
    if not word or word == "$":
        return []
    ctx = file_context(path, text)
    symbols = php_outline(text)
    current = _current_class(ctx, symbols, offset)
    scope_range = _enclosing_function(symbols, text, offset)
    scope = text[scope_range[0] : scope_range[1]] if scope_range else text

    before = text[max(0, a - 400) : a].rstrip()
    after = text[b : b + 200].lstrip()
    is_call = after.startswith("(")
    member_arrow = before.endswith("->")
    member_static = before.endswith("::")

    if member_arrow or member_static:
        op_len = 3 if before.endswith("?->") else 2
        chain = _chain_before(text, len(text[:a].rstrip()) - op_len)
        name = word.lstrip("$")
        if member_static:
            kinds: tuple[str, ...]
            if word.startswith("$"):
                kinds = ("property",)
            elif name == "class":
                kinds = ()
            elif is_call:
                kinds = ("method",)
            else:
                kinds = ("constant", "property", "method")
        else:
            kinds = ("method", "property") if is_call else ("property", "method")
        t = _eval_chain(index, ctx, current, scope, chain) if chain else None
        if t is not None:
            if not kinds:
                info = class_info(index, t)
                return [_class_location(info)] if info and info.decl else []
            hit = find_member(index, t, name, kinds)
            if hit is not None:
                return [_symbol_location(hit[0], hit[1], f"{hit[0].fqcn}::{hit[1].name}")]
            info = class_info(index, t)
            if info is not None and info.decl is not None and not is_call:
                return []
        if member_arrow:
            return _guess_members(index, name, is_call)
        return []

    if word.startswith("$"):
        return _variable_definition(path, text, offset, a, word, scope_range, current)

    low = word.lower()
    if low in ("self", "static") and current is not None and current.decl is not None:
        return [_class_location(current)]
    if low == "parent" and current is not None:
        ps = parents(current)
        info = class_info(index, ps[0]) if ps else None
        return [_class_location(info)] if info and info.decl else []
    if low in _KEYWORDS or low in _SCALARS:
        return []
    prev_word = re.search(r"(\w+)\s*$", before)
    prev = prev_word.group(1).lower() if prev_word else ""
    if prev == "function" or (prev == "const" and not after.startswith(("\\", ";", ","))):
        return []  # the name being declared
    if after.startswith(":") and not after.startswith("::") and before.endswith(("(", ",")):
        return []  # a named argument
    if is_call and prev != "new":
        return _function_definitions(index, ctx, word)
    # an import (``use`` at the start of a line) or any other class name
    line_text, bol = _line(text, offset)
    imp = re.match(r"use\s+(function\s+|const\s+)?", line_text)
    if imp is not None and "(" not in line_text:
        group = re.match(r"use\s+(?:function\s+|const\s+)?([\w\\]+\\)\{", _statement(text, bol))
        alias = ctx.uses.get(low) if re.search(r"\bas$", before) else None
        fqcn = alias or ((group.group(1) if group else "") + word).strip("\\")
        kind = (imp.group(1) or "").strip()
        if kind == "function":
            return _function_definitions(index, ctx, fqcn)
        if kind == "const":
            return _constant_definitions(index, fqcn.rsplit("\\", 1)[-1])
    else:
        fqcn = ctx.resolve(word)
    info = class_info(index, fqcn)
    if info is None and "\\" not in word:
        info = class_info(index, word)  # a global class written without a use line
    if info is not None and info.decl is not None:
        return [_class_location(info)]
    if word.isupper() or "_" in word:
        return _constant_definitions(index, word)
    return []


def _statement(text: str, bol: int) -> str:
    """The ``use`` statement around the line starting at ``bol`` (a group import spans
    lines: ``use App\\{`` … ``};``), joined on one line."""
    start = text.rfind(";", 0, bol) + 1
    head = text.rfind("\nuse ", 0, bol + 1)
    start = max(start, head + 1 if head >= 0 else 0)
    end = text.find(";", bol)
    return " ".join(text[start : end if end >= 0 else len(text)].split())


def _variable_definition(
    path: str,
    text: str,
    offset: int,
    a: int,
    word: str,
    scope_range: tuple[int, int] | None,
    current: ClassInfo | None,
) -> list[Location]:
    if word == "$this":
        return [_class_location(current)] if current is not None and current.decl else []
    lo, hi = scope_range if scope_range else (0, len(text))
    pattern = re.compile(re.escape(word) + r"(?![\w\x80-\uffff])")
    for m in pattern.finditer(text, lo, hi):
        if m.start() == a:
            return []  # already at the first appearance
        return [location(path, text, m.start(), m.end(), word)]
    return []


def _guess_members(index: ProjectIndex, name: str, is_call: bool) -> list[Location]:
    """A receiver of unknown type: the project's methods (properties) named ``name``."""
    if is_call:
        pattern = re.compile(r"\bfunction\s+&?\s*(" + re.escape(name) + r")\s*\(", re.I)
    else:
        pattern = re.compile(
            r"(?:public|protected|private|var)\s+(?:[\w?\\|]+\s+)*\$(" + re.escape(name) + r")\b"
        )
    out: list[Location] = []
    for f in _project_php(index):
        text = index.read(f)
        if text is None or name not in text:
            continue
        for m in pattern.finditer(text):
            out.append(location(f, text, m.start(1), m.end(1), name))
            if len(out) >= MAX_GUESSES:
                return out
    return out


def _project_php(index: ProjectIndex) -> list[str]:
    files = index.files((".php",))
    if index.root is None:
        return files
    src = os.path.join(index.root, "src") + os.sep
    # the project's own code first (src/), then the rest (tests, lib …)
    return sorted(files, key=lambda f: (not f.startswith(src), f))


def _function_definitions(index: ProjectIndex, ctx: FileContext, word: str) -> list[Location]:
    name = word.rsplit("\\", 1)[-1]
    pattern = re.compile(r"^[ \t]*function\s+&?\s*(" + re.escape(name) + r")\s*\(", re.M | re.I)
    m = pattern.search(ctx.text)
    if m is not None:
        return [location(ctx.path, ctx.text, m.start(1), m.end(1), name)]
    out: list[Location] = []
    for f in _project_php(index):
        text = index.read(f)
        if text is None or name not in text:
            continue
        for m in pattern.finditer(text):
            # a top-level function: no class around it
            if re.search(
                r"^\s*(?:abstract\s+|final\s+)?(?:class|trait|interface|enum)\s",
                text[: m.start()],
                re.M,
            ):
                continue
            out.append(location(f, text, m.start(1), m.end(1), name))
    return out


def _constant_definitions(index: ProjectIndex, name: str) -> list[Location]:
    pattern = re.compile(
        r"""(?:\bconst\s+("""
        + re.escape(name)
        + r""")\s*=|\bdefine\s*\(\s*['"]("""
        + re.escape(name)
        + r""")['"])"""
    )
    out: list[Location] = []
    for f in _project_php(index):
        text = index.read(f)
        if text is None or name not in text:
            continue
        for m in pattern.finditer(text):
            g = 1 if m.group(1) else 2
            out.append(location(f, text, m.start(g), m.end(g), name))
    return out
