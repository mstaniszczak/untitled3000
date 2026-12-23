"""Syntax definitions known to the editor (id, file patterns, comment tokens).

The ui maps a syntax id to a Scintilla lexer and style mapping; core only needs ids for
per-syntax settings, comment toggling and later LSP server selection.

The editor's own definitions are :data:`SYNTAXES`. Language packs (plugins, API 1.8.0,
``docs/dev/language-packs.md``) add more through :data:`REGISTRY`
(:meth:`SyntaxRegistry.register`, undone by the returned ``Disposable``): a pack's
definition with the id of one of the editor's replaces it while registered (never
``plain`` / ``python``: :data:`RESERVED_IDS`); two packs with one id — the first by owner
(plugin) name wins. :func:`get_syntax`, :func:`all_syntaxes` and :func:`detect_syntax` see
the effective set.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import PurePath

from untitled3000.core.disposable import Disposable

#: the bracket pairs of a syntax that does not name its own
DEFAULT_BRACKETS: tuple[tuple[str, str], ...] = (("(", ")"), ("[", "]"), ("{", "}"))
#: pairs Scintilla can match (``BraceMatch``)
MATCHABLE_BRACKETS: tuple[tuple[str, str], ...] = (*DEFAULT_BRACKETS, ("<", ">"))
#: ids only the editor defines: no language pack replaces them
RESERVED_IDS = frozenset({"plain", "python"})
#: how much of the first line shebangs / prefixes see
FIRST_LINE_CHARS = 256


@dataclass(frozen=True, slots=True)
class SyntaxDef:
    id: str
    name: str
    extensions: tuple[str, ...] = ()
    filenames: tuple[str, ...] = ()
    line_comment: str | None = None
    block_comment: tuple[str, str] | None = None
    #: lower-case globs for names that neither ``filenames`` nor a known extension match
    #: (``dockerfile.*`` → ``Dockerfile.dev``); matched case-insensitively
    patterns: tuple[str, ...] = ()
    #: interpreter names of a ``#!`` first line (``php`` matches ``#!/usr/bin/env php``),
    #: used when no file name rule matched (language packs; API 1.8.0)
    shebangs: tuple[str, ...] = ()
    #: literal texts the first line starts with (``<?php``), used after the shebangs
    first_line_prefixes: tuple[str, ...] = ()
    #: bracket pairs highlighted by ``editor.match_brackets`` (from :data:`MATCHABLE_BRACKETS`)
    brackets: tuple[tuple[str, str], ...] = DEFAULT_BRACKETS
    #: ASCII characters that belong to a word besides letters, digits and ``_``
    word_chars: str = ""
    #: the language this one is split off from: its per-syntax settings, servers and the
    #: editor's tables apply when this one is not named itself (one level)
    extends: str | None = None
    #: (extension, LSP languageId) pairs: what servers are told for such files
    lsp_ids: tuple[tuple[str, str], ...] = ()
    #: the review's whitespace rule may ignore leading whitespace (it is layout only);
    #: None = the editor's own table decides (``core/semantic_diff/registry.py``)
    diff_ignores_indentation: bool | None = None

    def lsp_id(self, path: str | PurePath | None) -> str:
        """The ``languageId`` sent to language servers for ``path`` (longest suffix of
        :attr:`lsp_ids`, else the syntax id)."""
        if path is None or not self.lsp_ids:
            return self.id
        table = dict(self.lsp_ids)
        for suffix in _suffixes(PurePath(path).name.lower()):
            if suffix in table:
                return table[suffix]
        return self.id


SYNTAXES: tuple[SyntaxDef, ...] = (
    SyntaxDef("plain", "Plain Text", ("txt", "log")),
    SyntaxDef("python", "Python", ("py", "pyw", "pyi"), ("SConstruct", "SConscript"), "#"),
    SyntaxDef(
        "json",
        "JSON",
        ("json", "jsonc", "json5", "sublime-settings", "sublime-keymap", "code-workspace"),
        (".babelrc", ".eslintrc", ".prettierrc", ".stylelintrc", "composer.lock", "symfony.lock"),
        "//",
        ("/*", "*/"),
        # JSON with comments: servers know it as ``jsonc``; plain ``.json`` stays ``json``
        lsp_ids=(
            ("babelrc", "jsonc"),
            ("code-workspace", "jsonc"),
            ("eslintrc", "jsonc"),
            ("json5", "jsonc"),
            ("jsonc", "jsonc"),
            ("stylelintrc", "jsonc"),
        ),
    ),
    SyntaxDef("markdown", "Markdown", ("md", "markdown", "mdown"), (), None, ("<!--", "-->")),
    SyntaxDef("toml", "TOML", ("toml",), ("Pipfile",), "#"),
    # NEON (PHPStan's phpstan.neon) is close enough to YAML for colours and comments
    SyntaxDef("yaml", "YAML", ("yaml", "yml", "neon"), (), "#"),
    SyntaxDef(
        "ini",
        "INI",
        ("ini", "cfg", "conf", "properties", "editorconfig"),
        (".editorconfig", ".gitconfig", ".npmrc"),
        ";",
    ),
    SyntaxDef("html", "HTML", ("html", "htm", "xhtml", "jinja", "j2"), (), None, ("<!--", "-->")),
    SyntaxDef(
        "xml",
        "XML",
        ("xml", "xsd", "xsl", "svg", "csproj", "xlf", "xliff"),
        (),
        None,
        ("<!--", "-->"),
        patterns=("*.xml.dist",),  # phpunit.xml.dist, phpcs.xml.dist
    ),
    SyntaxDef("css", "CSS", ("css", "scss", "less"), (), None, ("/*", "*/")),
    SyntaxDef(
        "javascript",
        "JavaScript",
        ("js", "mjs", "cjs", "jsx", "ts", "mts", "cts", "tsx"),
        (),
        "//",
        ("/*", "*/"),
        # the one JavaScript syntax announces TypeScript / JSX files by their own ids
        lsp_ids=(
            ("cts", "typescript"),
            ("jsx", "javascriptreact"),
            ("mts", "typescript"),
            ("ts", "typescript"),
            ("tsx", "typescriptreact"),
        ),
    ),
    SyntaxDef("shell", "Shell", ("sh", "bash", "zsh"), (".bashrc", ".profile"), "#"),
    SyntaxDef("batch", "Batch", ("bat", "cmd"), (), "REM"),
    SyntaxDef("powershell", "PowerShell", ("ps1", "psm1", "psd1"), (), "#", ("<#", "#>")),
    SyntaxDef("sql", "SQL", ("sql",), (), "--", ("/*", "*/")),
    SyntaxDef("makefile", "Makefile", ("mk", "mak"), ("Makefile", "makefile", "GNUmakefile"), "#"),
    SyntaxDef("diff", "Diff", ("diff", "patch"), ()),
    SyntaxDef(
        "dockerfile",
        "Dockerfile",
        ("dockerfile", "containerfile"),
        ("Dockerfile", "Containerfile", "dockerfile", "containerfile"),
        "#",
        patterns=("dockerfile.*", "containerfile.*"),
    ),
    SyntaxDef(
        "gitignore", "Git Ignore", (), (".gitignore", ".gitattributes", ".dockerignore"), "#"
    ),
)


@dataclass(frozen=True, slots=True)
class Conflict:
    """Two packs define the same syntax id: ``winner``'s is used, ``loser``'s skipped."""

    kind: str  # "language" | "extension" | "filename" | "pattern"
    key: str  # the id, extension, file name or pattern
    winner: str
    loser: str


@dataclass(slots=True)
class _Entry:
    defn: SyntaxDef
    owner: str
    seq: int
    rank: tuple[int, str] = (0, "")


class SyntaxRegistry:
    """The editor's syntaxes plus the ones language packs register (module doc)."""

    def __init__(self, core: tuple[SyntaxDef, ...]) -> None:
        self._core = core
        self._entries: list[_Entry] = []
        self._seq = 0
        #: bumped on every change: views compare it to know they must detect again
        self.generation = 0
        # an immutable snapshot, replaced whole on every change: readers on other threads
        # (detection in workers, the LSP loop) never see a half-built one
        self._snapshot = _Index(core, [])
        self._listeners: list[Callable[[], None]] = []

    # -- changes ---------------------------------------------------------------------------
    def register(
        self, defn: SyntaxDef, owner: str, rank: tuple[int, str] | None = None
    ) -> Disposable:
        """Add ``defn`` for the plugin ``owner``; dispose the result to remove it again.
        ``rank``: the owner's place among packs (default ``(0, owner)``: by name)."""
        if defn.id in RESERVED_IDS:
            raise ValueError(f"the syntax id {defn.id!r} is reserved for the editor")
        self._seq += 1
        entry = _Entry(defn, owner, self._seq, rank or (0, owner))
        self._entries.append(entry)
        self._changed()

        def remove() -> None:
            if entry in self._entries:
                self._entries.remove(entry)
                self._changed()

        return Disposable(remove)

    def subscribe(self, fn: Callable[[], None]) -> Disposable:
        """``fn()`` after every change (registration or removal)."""
        self._listeners.append(fn)
        return Disposable(lambda: self._listeners.remove(fn) if fn in self._listeners else None)

    def _changed(self) -> None:
        self._snapshot = _Index(self._core, list(self._entries))
        self.generation += 1
        for fn in list(self._listeners):
            fn()

    # -- the effective set ------------------------------------------------------------------
    def _index(self) -> _Index:
        return self._snapshot

    def get(self, syntax_id: str) -> SyntaxDef:
        idx = self._index()
        return idx.by_id.get(syntax_id) or idx.by_id["plain"]

    def known(self, syntax_id: str) -> bool:
        return syntax_id in self._index().by_id

    def all(self) -> tuple[SyntaxDef, ...]:
        return self._index().ordered

    def family(self, syntax_id: str) -> tuple[str, ...]:
        """``syntax_id`` and the language it :attr:`~SyntaxDef.extends` (if that exists)."""
        d = self._index().by_id.get(syntax_id)
        if d is None or not d.extends or d.extends == syntax_id:
            return (syntax_id,)
        return (syntax_id, d.extends)

    def wire_syntax(self) -> dict[str, str]:
        """LSP languageId → the syntax that announces it (``typescript`` → ``javascript``),
        for the ids that are not a syntax themselves."""
        idx = self._index()
        return {
            wire: s.id
            for s in idx.ordered
            for _, wire in s.lsp_ids
            if wire != s.id and wire not in idx.by_id
        }

    def owner(self, syntax_id: str) -> str:
        """The plugin whose definition of ``syntax_id`` is used ("" = the editor's)."""
        return self._index().owners.get(syntax_id, "")

    def conflicts(self) -> list[Conflict]:
        return list(self._index().conflicts)

    def detect(
        self,
        path: str | PurePath | None,
        associations: Mapping[str, str] | None = None,
        first_line: str | None = None,
    ) -> str:
        return self._index().detect(path, associations, first_line)


def _suffixes(lower_name: str) -> list[str]:
    """``a.blade.php`` → ``["blade.php", "php"]`` (longest first); ``.bashrc`` → ``["bashrc"]``."""
    parts = lower_name.split(".")
    return [s for s in (".".join(parts[i:]) for i in range(1, len(parts))) if s]


class _Index:
    """Lookup tables of one state of the registry: packs (by owner name, then registration
    order) before the editor's definitions at every detection step."""

    def __init__(self, core: tuple[SyntaxDef, ...], entries: list[_Entry]) -> None:
        packs: list[_Entry] = sorted(entries, key=lambda e: (e.rank, e.seq))
        self.conflicts: list[Conflict] = []
        self.owners: dict[str, str] = {}
        pack_defs: list[SyntaxDef] = []
        for e in packs:
            if e.defn.id in self.owners:
                if self.owners[e.defn.id] != e.owner:
                    self.conflicts.append(
                        Conflict("language", e.defn.id, self.owners[e.defn.id], e.owner)
                    )
                continue
            self.owners[e.defn.id] = e.owner
            pack_defs.append(e.defn)
        core_defs = [s for s in core if s.id not in self.owners]
        self.ordered: tuple[SyntaxDef, ...] = (*core_defs, *pack_defs)
        self.by_id = {s.id: s for s in self.ordered}
        self.tiers: tuple[_Tier, ...] = (
            _Tier(pack_defs, self.owners, self.conflicts),
            _Tier(core_defs),
        )

    def detect(
        self,
        path: str | PurePath | None,
        associations: Mapping[str, str] | None,
        first_line: str | None,
    ) -> str:
        if path is None and first_line is None:
            return "plain"
        if path is not None:
            name = PurePath(path).name
            if associations:
                for pattern, sid in associations.items():
                    if fnmatch.fnmatch(name, pattern) and sid in self.by_id:
                        return sid
            for tier in self.tiers:
                if name in tier.by_name:
                    return tier.by_name[name]
            lower = name.lower()
            for suffix in _suffixes(lower):
                for tier in self.tiers:
                    if suffix in tier.by_ext:
                        return tier.by_ext[suffix]
            for tier in self.tiers:
                for pattern, sid in tier.patterns:
                    if fnmatch.fnmatchcase(lower, pattern):
                        return sid
        if first_line:
            line = first_line[:FIRST_LINE_CHARS]
            program = shebang_program(line)
            if program is not None:
                for tier in self.tiers:
                    for name, sid in tier.shebangs:
                        if _program_matches(program, name):
                            return sid
            for tier in self.tiers:
                for prefix, sid in tier.prefixes:
                    if line.startswith(prefix):
                        return sid
        return "plain"


class _Tier:
    def __init__(
        self,
        defs: list[SyntaxDef],
        owners: Mapping[str, str] | None = None,
        conflicts: list[Conflict] | None = None,
    ) -> None:
        self.by_ext: dict[str, str] = {}
        self.by_name: dict[str, str] = {}
        self.patterns: list[tuple[str, str]] = []
        self.shebangs: list[tuple[str, str]] = []
        self.prefixes: list[tuple[str, str]] = []

        def claim(table: dict[str, str], kind: str, key: str, sid: str) -> None:
            if key not in table:
                table[key] = sid
            elif owners is not None and conflicts is not None:
                winner, loser = owners.get(table[key], ""), owners.get(sid, "")
                if winner != loser:
                    conflicts.append(Conflict(kind, key, winner, loser))

        for s in defs:
            for ext in s.extensions:
                claim(self.by_ext, "extension", ext.lower(), s.id)
            for name in s.filenames:
                claim(self.by_name, "filename", name, s.id)
            self.patterns += [(p, s.id) for p in s.patterns]
            self.shebangs += [(b, s.id) for b in s.shebangs]
            self.prefixes += [(x, s.id) for x in s.first_line_prefixes]


def shebang_program(line: str) -> str | None:
    """The interpreter a ``#!`` line runs: the program's file name, through ``env`` (its
    options, ``-S`` and ``NAME=value`` skipped). None for any other line."""
    if not line.startswith("#!"):
        return None
    words = line[2:].split()
    if not words:
        return None
    prog = re.split(r"[\\/]", words[0])[-1]
    if prog == "env":
        rest = [w for w in words[1:] if not w.startswith("-") and "=" not in w]
        if not rest:
            return None
        prog = re.split(r"[\\/]", rest[0])[-1]
    return prog or None


def _program_matches(program: str, name: str) -> bool:
    """``php8.3`` / ``php-8`` run ``php``: the name plus a version suffix."""
    if program == name:
        return True
    return program.startswith(name) and set(program[len(name) :]) <= set("0123456789.-")


REGISTRY = SyntaxRegistry(SYNTAXES)


def get_syntax(syntax_id: str) -> SyntaxDef:
    return REGISTRY.get(syntax_id)


def is_known(syntax_id: str) -> bool:
    """Some definition (the editor's or a registered pack's) has this id."""
    return REGISTRY.known(syntax_id)


def all_syntaxes() -> tuple[SyntaxDef, ...]:
    return REGISTRY.all()


def first_line_of(text: str | bytes | None) -> str:
    """The first line of a file's text (or its UTF-8 bytes), at most
    :data:`FIRST_LINE_CHARS` characters, without its line break: what detection reads for
    ``#!`` lines and first-line prefixes. Cheap on a large text (only its start is read)."""
    if not text:
        return ""
    head = text[: FIRST_LINE_CHARS * 4]
    if isinstance(head, bytes):
        head = head.decode("utf-8", "replace")
    head = head.lstrip("\ufeff")
    return head.split("\n", 1)[0].split("\r", 1)[0][:FIRST_LINE_CHARS]


def detect_syntax(
    path: str | PurePath | None,
    associations: Mapping[str, str] | None = None,
    first_line: str | None = None,
) -> str:
    """Syntax id for a file: ``associations`` (glob → syntax id) win, then exact file names,
    extensions (the longest suffix first: ``a.blade.php`` tries ``blade.php``, then
    ``php``), the syntaxes' ``patterns`` and — only when ``first_line`` (the file's first
    line) is given and no name rule matched — their ``shebangs``, then their
    ``first_line_prefixes``. At each step
    the language packs' definitions come before the editor's."""
    return REGISTRY.detect(path, associations, first_line)
