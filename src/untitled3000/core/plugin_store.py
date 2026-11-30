"""The installed-plugins list: ``<user data>/plugins.json`` (ARCHITECTURE §10).

``{name: {"repo_url", "ref", "ref_kind", "version", "enabled", "source", "installed",
"subdir", "tag_prefix", "commit", "pinned"}}`` — one entry per user plugin (its code lives
in ``<user data>/plugins/<name>/``), plus an entry ``{"builtin": true, "enabled": false}``
for every built-in plugin the user disabled.

* ``ref`` is what the install is pinned to: a tag (``ref_kind: "tag"``, the default — the
  newest semver tag at install time) or a branch (``"branch"``, only when asked for).
  Never the moving HEAD of the default branch.
* ``source`` is how the code came: ``"git"`` (a clone; updates by fetch + checkout),
  ``"zip"`` (an archive download, used when git is missing) or ``"local"`` (put there by
  hand, e.g. while writing a plugin: no source URL, never updated).
* ``subdir`` is the plugin's folder in a **monorepo** (``"vim"``; ``""`` = the repository
  root) and ``tag_prefix`` the prefix of its version tags (``"vim/"`` for ``vim/v1.2.3``;
  ``""`` = plain ``v1.2.3`` tags). Both empty = a plugin at the root of its own repository.
  The plugin's files are always ``plugins/<name>/`` (a monorepo folder is moved up).
* ``commit`` is the commit a git install was made from (branch update checks compare it
  with the remote branch); ``pinned`` holds the plugin at its version: update checks,
  *Update all* and ``plugins.auto_update`` skip it.
* The four fields above are written only when set, so older records stay unchanged.

Pure data + JSON (de)serialisation; the file is written atomically
(:mod:`untitled3000.core.jsonstore`) and a corrupt file is moved aside, never crashing
the editor.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal

from untitled3000.core import jsonstore

log = logging.getLogger(__name__)

type RefKind = Literal["tag", "branch", ""]
type Source = Literal["git", "zip", "local"]


@dataclass(frozen=True, slots=True)
class InstalledPlugin:
    name: str
    repo_url: str = ""
    ref: str = ""
    ref_kind: RefKind = ""
    version: str = ""
    enabled: bool = True
    source: Source = "local"
    builtin: bool = False
    installed: str = ""  # ISO date-time of the install / last update
    subdir: str = ""  # folder of the plugin in a monorepo ("" = the repository root)
    tag_prefix: str = ""  # its version tags are <tag_prefix><version>
    commit: str = ""  # the commit installed (git installs)
    pinned: bool = False  # held at this version: no update notices / auto updates

    @property
    def pinned_to_tag(self) -> bool:
        return self.ref_kind == "tag" and bool(self.ref)

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("name")
        if self.builtin:  # built-ins only record the user's choice
            return {"builtin": True, "enabled": self.enabled}
        d.pop("builtin")
        for key in _OPTIONAL:  # written only when set: older records stay as they were
            if not d[key]:
                d.pop(key)
        return d


_OPTIONAL = ("subdir", "tag_prefix", "commit", "pinned")


def _from_json(name: str, obj: Any) -> InstalledPlugin | None:
    if not isinstance(obj, dict):
        return None

    def s(key: str) -> str:
        v = obj.get(key, "")
        return v if isinstance(v, str) else ""

    ref_kind = s("ref_kind")
    source = s("source") or ("git" if s("repo_url") else "local")
    return InstalledPlugin(
        name=name,
        repo_url=s("repo_url"),
        ref=s("ref"),
        ref_kind=ref_kind if ref_kind in ("tag", "branch") else "",  # type: ignore[arg-type]
        version=s("version"),
        enabled=obj.get("enabled", True) is not False,
        source=source if source in ("git", "zip", "local") else "local",  # type: ignore[arg-type]
        builtin=obj.get("builtin") is True,
        installed=s("installed"),
        subdir=s("subdir"),
        tag_prefix=s("tag_prefix"),
        commit=s("commit"),
        pinned=obj.get("pinned") is True,
    )


class PluginStore:
    """In-memory view of ``plugins.json``; :meth:`save` writes it back."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._items: dict[str, InstalledPlugin] = {}

    def load(self) -> PluginStore:
        data = jsonstore.load_json(self.path)
        self._items = {}
        if data is None:
            return self
        if not isinstance(data, dict):
            log.warning("%s: expected an object, ignored", self.path)
            return self
        for name, obj in data.items():
            item = _from_json(str(name), obj)
            if item is None:
                log.warning("%s: bad entry %r ignored", self.path, name)
                continue
            self._items[item.name] = item
        return self

    def save(self) -> None:
        jsonstore.atomic_write_json(
            self.path, {n: p.to_json() for n, p in sorted(self._items.items())}
        )

    def get(self, name: str) -> InstalledPlugin | None:
        return self._items.get(name)

    def __contains__(self, name: object) -> bool:
        return name in self._items

    def __iter__(self) -> Iterator[InstalledPlugin]:
        return iter(sorted(self._items.values(), key=lambda p: p.name))

    def user_plugins(self) -> list[InstalledPlugin]:
        return [p for p in self if not p.builtin]

    def put(self, item: InstalledPlugin) -> None:
        self._items[item.name] = item

    def remove(self, name: str) -> InstalledPlugin | None:
        return self._items.pop(name, None)

    def set_enabled(self, name: str, enabled: bool, *, builtin: bool = False) -> InstalledPlugin:
        cur = self._items.get(name)
        if cur is None:
            cur = InstalledPlugin(name, builtin=builtin)
        item = replace(cur, enabled=enabled)
        if item.builtin and item.enabled:
            self._items.pop(name, None)  # the default state of a built-in needs no entry
        else:
            self._items[name] = item
        return item

    def is_enabled(self, name: str) -> bool:
        item = self._items.get(name)
        return item is None or item.enabled
