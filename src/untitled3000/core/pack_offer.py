"""When to offer a language pack for a file (plugin API 1.8.0): the pure rules.

:func:`decide` picks the catalogue pack (``core/pack_catalogue.py``) to offer for a file:

* automatic (a file just opened): only when ``plugins.offer_packs`` is on, no syntax but
  ``plain`` handles the file, a catalogue pack that is not installed does, and the file's
  *target* (its extension, else its file name, else the shebang) was neither ignored with
  "Never" nor offered already in this session;
* ``forced`` (the command *Find a Language Pack for This File*): the same without the
  setting, the "Never" list, the per-session limit and the syntax check — a pack may be
  better than the syntax a file already has.

"Never" is kept in the app state (``GlobalState.misc["pack_offer_ignored"]``, a list of
targets, :data:`MAX_IGNORED` at most); :func:`read_ignored` / :func:`add_ignored` handle it.

No ``wx``, no I/O.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any

from untitled3000.core.pack_catalogue import Catalogue, CataloguePack

SETTING = "plugins.offer_packs"
STATE_KEY = "pack_offer_ignored"
MAX_IGNORED = 500
PLAIN = "plain"


@dataclass(frozen=True, slots=True)
class PackOffer:
    pack: CataloguePack
    target: str  # what "Never" remembers: ``ext:cpp``, ``name:makefile``, ``shebang:php``
    label: str  # how the user knows it: ``.cpp``, ``Makefile``, ``these scripts``


def target_of(
    pack: CataloguePack, path: str | PurePath | None, first_line: str | None
) -> PackOffer:
    """The target of ``pack``'s match for the file (the pack must handle it)."""
    kind = pack.match_kind(path, first_line)
    name = PurePath(path).name if path is not None else ""
    if kind == "filename":
        return PackOffer(pack, f"name:{name.lower()}", name)
    if kind == "shebang":
        return PackOffer(pack, f"shebang:{pack.name}", "these scripts")
    if kind:
        return PackOffer(pack, f"ext:{kind}", f".{kind}")
    return PackOffer(pack, f"pack:{pack.name}", pack.display_name)


def decide(
    catalogue: Catalogue,
    path: str | PurePath | None,
    first_line: str | None,
    syntax_id: str,
    installed: Collection[str] | Callable[[], Collection[str]],
    *,
    enabled: bool = True,
    ignored: Collection[str] = (),
    offered: Collection[str] = (),
    forced: bool = False,
) -> PackOffer | None:
    if not forced and (not enabled or syntax_id != PLAIN):
        return None
    matches = catalogue.match(path, first_line)  # first: nearly every file matches nothing
    if not matches:
        return None
    have = installed() if callable(installed) else installed  # last: it walks the plugins
    for pack in matches:
        if pack.name in have:
            continue
        offer = target_of(pack, path, first_line)
        if not forced and (offer.target in ignored or offer.target in offered):
            continue
        return offer
    return None


def read_ignored(misc: Mapping[str, Any]) -> list[str]:
    raw = misc.get(STATE_KEY)
    if not isinstance(raw, list):
        return []
    out = [x for x in raw if isinstance(x, str) and 0 < len(x) <= 200]
    return out[-MAX_IGNORED:]


def add_ignored(ignored: list[str], target: str) -> list[str]:
    """``ignored`` plus ``target`` (once, newest last, capped)."""
    return [*(x for x in ignored if x != target), target][-MAX_IGNORED:]
