"""What the Git Log remembers per project: the filter row and the favourite refs.

One small file in the user data folder (``git-log-views.json``, next to ``git-log-columns.json``;
never in ``project.json`` or the settings), ``{"projects": {<project key>: entry}}`` with at most
:data:`MAX_PROJECTS` entries (the oldest are forgotten). An entry::

    {"filters": {"text", "regex", "match_case", "author", "since", "until", "refs",
                 "all_branches"},
     "favorites": ["refs/heads/main", "refs/tags/v1", ...]}

Path filters are never remembered (Show History starts from its own path). Everything read is
checked: a hand-edited or damaged file gives defaults, never an error. Blocking file access:
call :func:`read_entry` / :func:`write_entry` off the GUI thread. No wx.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from untitled3000.core.jsonstore import atomic_write_json, load_json
from untitled3000.services.git.history import check_date

FILE_NAME = "git-log-views.json"
# Caps chosen so a full file always fits the read limit: one project's entry is at most about
# 300 + 300 + 2 * 100 (texts, dates) + 50 * 204 (refs) + 100 * 204 (favourites) = ~31.5 kB plus
# its key (at most MAX_KEY); 100 projects are < 3.5 MB, against READ_LIMIT (8 MB).
READ_LIMIT = 8_000_000
MAX_PROJECTS = 100
MAX_KEY = 1024
MAX_TEXT = 300
MAX_DATE = 100
MAX_REF = 200
MAX_REFS = 50
MAX_FAVORITES = 100
REF_PREFIXES = ("refs/heads/", "refs/remotes/", "refs/tags/")


def _text(v: Any) -> str:
    return v[:MAX_TEXT] if isinstance(v, str) else ""


def _date(v: Any) -> str:
    text = _text(v).strip()
    if len(text) > MAX_DATE:
        return ""
    try:
        check_date(text)
    except ValueError:
        return ""
    return text


def _refs(v: Any) -> list[str]:
    out: list[str] = []
    if isinstance(v, list):
        for r in v:
            ok = isinstance(r, str) and (r == "HEAD" or r.startswith(REF_PREFIXES))
            if ok and len(r) <= MAX_REF and r not in out:
                out.append(r)
            if len(out) >= MAX_REFS:
                break
    return out or ["HEAD"]


def favorite_refs(v: Any) -> list[str]:
    """``v`` as a list of full ref names (branches, remote branches, tags), without
    duplicates and anything else."""
    out: list[str] = []
    if isinstance(v, list):
        for r in v:
            if (
                isinstance(r, str)
                and r.startswith(REF_PREFIXES)
                and len(r) <= MAX_REF
                and r not in out
            ):
                out.append(r)
            if len(out) >= MAX_FAVORITES:
                break
    return out


def clean_filters(v: Any) -> dict[str, Any] | None:
    """A ``filters`` object as stored: the known keys with the right types; None when ``v``
    is not an object."""
    if not isinstance(v, dict):
        return None
    return {
        "text": _text(v.get("text")),
        "regex": v.get("regex") is True,
        "match_case": v.get("match_case") is True,
        "author": _text(v.get("author")),
        "since": _date(v.get("since")),
        "until": _date(v.get("until")),
        "refs": _refs(v.get("refs")),
        "all_branches": v.get("all_branches") is True,
    }


def clean_entry(v: Any) -> dict[str, Any]:
    """A project's entry with only valid parts (``filters`` and / or ``favorites``)."""
    out: dict[str, Any] = {}
    if not isinstance(v, dict):
        return out
    filters = clean_filters(v.get("filters"))
    if filters is not None:
        out["filters"] = filters
    if "favorites" in v:
        out["favorites"] = favorite_refs(v["favorites"])
    return out


def read_entry(path: Path, key: str) -> dict[str, Any]:
    """The remembered entry of project ``key`` (``{}`` when there is none)."""
    data = load_json(path, max_bytes=READ_LIMIT, max_depth=6)
    projects = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        return {}
    return clean_entry(projects.get(key))


def write_entry(path: Path, key: str, update: dict[str, Any]) -> None:
    """Merge ``update`` (``filters`` and / or ``favorites``) into project ``key``'s entry; the
    newest entry goes last and the file keeps at most :data:`MAX_PROJECTS` projects."""
    if len(key) > MAX_KEY:
        return
    data = load_json(path, max_bytes=READ_LIMIT, max_depth=6)
    projects = data.get("projects") if isinstance(data, dict) else None
    projects = dict(projects) if isinstance(projects, dict) else {}
    entry = clean_entry(projects.pop(key, None))
    entry.update(clean_entry(update))
    projects[key] = entry
    if len(projects) > MAX_PROJECTS:
        for k in list(projects)[: len(projects) - MAX_PROJECTS]:
            del projects[k]
    atomic_write_json(path, {"projects": projects})
