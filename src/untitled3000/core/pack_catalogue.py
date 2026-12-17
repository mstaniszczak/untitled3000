"""The catalogue of known language packs (plugin API 1.8.0), shipped with the editor.

``data/pack_catalogue.json`` lists the packs of the plugins repository: per pack its plugin
name, display name, install URL (what *Install from URL* accepts, e.g. a monorepo
``<repo>#<folder>``), the language ids, extensions, file names and shebang interpreters it
handles, and a one-line description. Nothing is fetched: the editor offers a pack for a file
that no installed syntax handles (``docs/dev/language-packs.md#offering-a-pack``).

:func:`parse_catalogue` checks the shapes (size caps; a wrong entry is skipped with a
message, never fatal), :class:`Catalogue.match` finds the packs for a file — by file name,
extension (the longest suffix first, like ``core/syntax.py``) or the interpreter of a ``#!``
first line. The offer rules live in :mod:`untitled3000.core.pack_offer`.

Pure: no ``wx``, no network.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from pathlib import Path, PurePath
from typing import Any

from untitled3000.core.paths import package_data_dir
from untitled3000.core.syntax import shebang_program

CATALOGUE_FILE = "pack_catalogue.json"
MAX_CATALOGUE_BYTES = 256 * 1024
MAX_PACKS = 500
MAX_LIST = 256  # entries of one list (extensions, file names, ...)
MAX_TEXT = 300  # one text (description, URL)

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_LANG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_EXT_RE = re.compile(r"^[A-Za-z0-9_+~-][A-Za-z0-9_.+~-]{0,31}$")  # no leading dot; kept lower case
_SHEBANG_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,64}$")
_KEYS = frozenset(
    {
        "name",
        "display_name",
        "description",
        "url",
        "languages",
        "extensions",
        "filenames",
        "shebangs",
    }
)


@dataclass(frozen=True, slots=True)
class CataloguePack:
    name: str  # the plugin's name (= its folder in the plugins repository)
    display_name: str
    description: str
    url: str  # what *Install from URL* accepts
    languages: tuple[str, ...] = ()
    extensions: tuple[str, ...] = ()  # lower case, without the dot
    filenames: tuple[str, ...] = ()  # lower case, exact names
    shebangs: tuple[str, ...] = ()  # interpreter names (``php`` also matches ``php8.3``)

    def handles(self, path: str | PurePath | None, first_line: str | None = None) -> bool:
        """True when this pack's file rules claim the file."""
        return self.match_kind(path, first_line) is not None

    def match_kind(self, path: str | PurePath | None, first_line: str | None = None) -> str | None:
        """``"filename"``, an extension (without the dot), ``"shebang"`` or None."""
        if path is not None:
            name = PurePath(path).name.lower()
            if name in self.filenames:
                return "filename"
            parts = name.split(".")
            for i in range(1, len(parts)):
                suffix = ".".join(parts[i:])
                if suffix and suffix in self.extensions:
                    return suffix
        if first_line and self.shebangs:
            prog = shebang_program(first_line)
            if prog is not None and any(_prog_is(prog, s) for s in self.shebangs):
                return "shebang"
        return None


def _prog_is(program: str, name: str) -> bool:
    if program == name:
        return True
    return program.startswith(name) and set(program[len(name) :]) <= set("0123456789.-")


@dataclass(frozen=True, slots=True)
class Catalogue:
    packs: tuple[CataloguePack, ...] = ()
    problems: tuple[str, ...] = ()

    @property
    def uses_shebangs(self) -> bool:
        """Some pack matches by ``#!`` line: only then is a file's first line worth reading."""
        return any(p.shebangs for p in self.packs)

    def get(self, name: str) -> CataloguePack | None:
        return next((p for p in self.packs if p.name == name), None)

    def match(
        self, path: str | PurePath | None, first_line: str | None = None
    ) -> list[CataloguePack]:
        """The packs handling the file, in catalogue order."""
        return [p for p in self.packs if p.handles(path, first_line)]

    def not_installed(self, installed: Iterable[str]) -> list[CataloguePack]:
        have = set(installed)
        return [p for p in self.packs if p.name not in have]


def _text(obj: dict[str, Any], key: str, where: str, problems: list[str]) -> str | None:
    v = obj.get(key)
    if not isinstance(v, str) or not v.strip():
        problems.append(f"{where}: {key!r} must be a non-empty string")
        return None
    if len(v) > MAX_TEXT:
        problems.append(f"{where}: {key!r} is longer than {MAX_TEXT} characters")
        return None
    return v.strip()


def _list(
    obj: dict[str, Any], key: str, rx: re.Pattern[str], where: str, problems: list[str]
) -> tuple[str, ...] | None:
    v = obj.get(key, [])
    if not isinstance(v, list) or len(v) > MAX_LIST:
        problems.append(f"{where}: {key!r} must be a list of at most {MAX_LIST} strings")
        return None
    out: list[str] = []
    for x in v:
        if not isinstance(x, str) or not rx.match(x):
            problems.append(f"{where}: {key!r} has an invalid entry {x!r}")
            return None
        if x not in out:
            out.append(x)
    return tuple(out)


def _pack(obj: Any, i: int, problems: list[str]) -> CataloguePack | None:
    where = f"packs[{i}]"
    if not isinstance(obj, dict):
        problems.append(f"{where}: must be an object")
        return None
    for k in obj:
        if k not in _KEYS:
            problems.append(f"{where}: unknown key {k!r} ignored")
    n = obj.get("name")
    if not isinstance(n, str) or not _NAME_RE.match(n):
        problems.append(f"{where}: 'name' must be a plugin name")
        return None
    where = f"packs[{i}] ({n})"
    display = _text(obj, "display_name", where, problems)
    desc = _text(obj, "description", where, problems)
    url = _text(obj, "url", where, problems)
    if url is not None and not url.startswith("https://"):
        problems.append(f"{where}: 'url' must be an https:// URL")
        url = None
    langs = _list(obj, "languages", _LANG_RE, where, problems)
    exts = _list(obj, "extensions", _EXT_RE, where, problems)
    names = _list(obj, "filenames", re.compile(r"^[^\\/\s][^\\/]{0,127}$"), where, problems)
    shebangs = _list(obj, "shebangs", _SHEBANG_RE, where, problems)
    if None in (display, desc, url, langs, exts, names, shebangs):
        return None
    assert display and desc and url
    assert langs is not None and exts is not None and names is not None and shebangs is not None
    if not (exts or names or shebangs):
        problems.append(f"{where}: needs extensions, filenames or shebangs")
        return None
    return CataloguePack(
        name=n,
        display_name=display,
        description=desc,
        url=url,
        languages=langs,
        extensions=tuple(e.lower() for e in exts),
        filenames=tuple(f.lower() for f in names),
        shebangs=shebangs,
    )


def parse_catalogue(obj: Any) -> Catalogue:
    """A catalogue from its JSON value. A wrong entry is skipped (and named in ``problems``);
    a wrong top level gives an empty catalogue."""
    problems: list[str] = []
    if not isinstance(obj, dict) or not isinstance(obj.get("packs"), list):
        return Catalogue((), ("the catalogue must be an object with a 'packs' list",))
    if obj.get("version") != 1:
        return Catalogue((), (f"unsupported catalogue version {obj.get('version')!r}",))
    raw = obj["packs"]
    if len(raw) > MAX_PACKS:
        problems.append(f"more than {MAX_PACKS} packs: the rest is ignored")
        raw = raw[:MAX_PACKS]
    packs: list[CataloguePack] = []
    seen: set[str] = set()
    for i, o in enumerate(raw):
        p = _pack(o, i, problems)
        if p is None:
            continue
        if p.name in seen:
            problems.append(f"packs[{i}]: duplicate pack {p.name!r} ignored")
            continue
        seen.add(p.name)
        packs.append(p)
    return Catalogue(tuple(packs), tuple(problems))


def load_catalogue(path: Path | None = None) -> Catalogue:
    """Read a catalogue file (default: the shipped one); unreadable → empty, with a problem."""
    f = path or package_data_dir() / CATALOGUE_FILE
    try:
        if f.stat().st_size > MAX_CATALOGUE_BYTES:
            return Catalogue((), (f"{f.name} is larger than {MAX_CATALOGUE_BYTES} bytes",))
        return parse_catalogue(json.loads(f.read_text(encoding="utf-8")))
    except (OSError, ValueError) as e:
        return Catalogue((), (f"cannot read {f.name}: {e}",))


@cache
def shipped_catalogue() -> Catalogue:
    return load_catalogue()
