"""Where a plugin comes from: the install spec, per-plugin version tags, labels and links.

Pure logic behind the plugin manager (``services/plugin_manager.py``) and its UI; wx-free,
no I/O. Test vectors: ``tests/vectors/plugin_source/``.

**Install spec** — what the user types into *Plugins: Install from URL…*
(:func:`parse_spec`)::

    <url>                                   the newest version tag (v1.2.3) of the repository
    <url> <tag>  |  <url> tag:<tag>         exactly that tag
    <url> branch:<name>                     the branch (moves; only when asked for)
    <url> path:<dir> [tag:<t> | branch:<b>] the plugin in folder <dir> of a monorepo
    <url>#<dir> [tag:<t> | branch:<b>]      the same, shorter
    ... prefix:<p>                          the plugin's tag prefix (default: see below)

A plugin in a folder of a **monorepo** has its own version tags ``<prefix><version>``; the
prefix defaults to the folder's last component plus ``/`` (``path:plugins/vim`` → tags
``vim/v1.2.3``). A tag given without the prefix gets it (``#vim tag:v0.1.0`` installs the
tag ``vim/v0.1.0``). Without a folder there is no prefix: plain ``v1.2.3`` tags, as before.

**Versions** — :func:`tag_version` reads a tag of a plugin (its prefix, then a semantic
version), :func:`newest_tag` / :func:`version_tags` pick among the tags of a repository;
tags of other plugins (another prefix) are never considered.
"""

from __future__ import annotations

import math
import re
import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from untitled3000.core import semver
from untitled3000.core.plugin_store import RefKind

#: ``plugins.check_interval_hours``: default and minimum (hours)
DEFAULT_CHECK_INTERVAL_HOURS = 12.0
MIN_CHECK_INTERVAL_HOURS = 1.0
CHANGELOG_FILE = "CHANGELOG.md"
SEP = chr(0x203A)  # "repo SEP dir @ tag" in the plugin lists (a single right angle quote)

_SPEC_MESSAGES = {
    "empty": "type the URL of the plugin's git repository",
    "empty_path": "the plugin's folder is empty (path:<dir> or <url>#<dir>)",
    "bad_path": "the plugin's folder must be a relative path inside the repository",
    "duplicate_path": "give the plugin's folder once (path:<dir> or <url>#<dir>)",
    "duplicate_ref": "give one tag or one branch",
    "unknown_option": "unknown option (use path:, tag:, branch: or prefix:)",
}


class SpecError(ValueError):
    """A bad install spec; ``code`` is stable (``empty``, ``empty_path``, ``bad_path``,
    ``duplicate_path``, ``duplicate_ref``, ``unknown_option``)."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        msg = _SPEC_MESSAGES.get(code, code)
        super().__init__(f"{msg}: {detail}" if detail else msg)


@dataclass(frozen=True, slots=True)
class InstallSpec:
    url: str
    subdir: str = ""  # the plugin's folder in the repository ("" = the repository root)
    ref: str | None = None  # full tag name or branch; None = the newest version tag
    kind: RefKind | None = None  # "tag" / "branch" with ``ref``
    tag_prefix: str = ""  # the plugin's tags are <tag_prefix><version>


# -- the spec ----------------------------------------------------------------------------------
def normalize_subdir(text: str) -> str:
    """``text`` as a repository-relative folder: ``/`` separators, no leading / trailing
    slash, no ``.`` parts; ``..`` or a drive → :class:`SpecError` ``bad_path``; nothing
    left → ``empty_path``."""
    raw = text.strip().replace("\\", "/")
    if re.match(r"^[A-Za-z]:", raw) or raw.startswith("//"):
        raise SpecError("bad_path", text)
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise SpecError("bad_path", text)
    if not parts:
        raise SpecError("empty_path")
    return "/".join(parts)


def default_prefix(subdir: str) -> str:
    """The tag prefix of a plugin in ``subdir``: its last component + ``/`` ("" at the root)."""
    return f"{PurePosixPath(subdir).name}/" if subdir else ""


def full_tag(tag: str, prefix: str) -> str:
    """``tag`` with the plugin's prefix (a tag that already has it stays as it is)."""
    return tag if not prefix or tag.startswith(prefix) else prefix + tag


def parse_spec(text: str) -> InstallSpec:
    """The install spec typed by the user (module docstring); :class:`SpecError` when it
    cannot be read."""
    tokens = text.split()
    if not tokens:
        raise SpecError("empty")
    url, hash_sign, frag = tokens[0].partition("#")
    if not url:
        raise SpecError("empty")
    subdir: str | None = normalize_subdir(frag) if hash_sign else None
    ref: str | None = None
    kind: RefKind | None = None
    prefix: str | None = None
    seen_ref = False
    for tok in tokens[1:]:
        key, colon, value = tok.partition(":")
        if not colon:  # a bare word: a tag (today's "<url> v1.2.0")
            key, value = "tag", tok
        if key == "path":
            if subdir is not None:
                raise SpecError("duplicate_path")
            subdir = normalize_subdir(value)
        elif key in ("tag", "branch"):
            if seen_ref:
                raise SpecError("duplicate_ref")
            seen_ref = True
            if value:  # "tag:" alone: the newest version tag, as before
                ref, kind = value, key  # type: ignore[assignment]
        elif key == "prefix":
            prefix = value
        else:
            raise SpecError("unknown_option", tok)
    subdir = subdir or ""
    if prefix is None:
        prefix = default_prefix(subdir)
    if ref is not None and kind == "tag":
        ref = full_tag(ref, prefix)
    return InstallSpec(url, subdir, ref, kind, prefix)


# -- versions ----------------------------------------------------------------------------------
def tag_version(tag: str, prefix: str) -> semver.Version | None:
    """The version a tag of the plugin stands for (``vim/v1.2.3`` with prefix ``vim/``);
    None for tags of other plugins and tags that are not versions."""
    if prefix:
        if not tag.startswith(prefix):
            return None
        tag = tag[len(prefix) :]
    return semver.parse_tag(tag)  # "vim/v1.2.3" without a prefix: not a version


def short_tag(tag: str, prefix: str) -> str:
    """The tag without the plugin's prefix, for display (``vim/v1.2.3`` → ``v1.2.3``)."""
    return tag[len(prefix) :] if prefix and tag.startswith(prefix) else tag


def version_tags(tags: Iterable[str], prefix: str) -> list[str]:
    """The plugin's version tags, newest first, pre-releases included; two spellings of
    one version (``v1.0.0`` / ``1.0.0``): the first listed is kept."""
    seen: dict[semver.Version, str] = {}
    for tag in tags:
        v = tag_version(tag, prefix)
        if v is not None and v not in seen:
            seen[v] = tag
    return [seen[v] for v in sorted(seen, reverse=True)]


def newest_tag(tags: Iterable[str], prefix: str, *, include_prerelease: bool = False) -> str | None:
    """The plugin's newest version tag (None: there is none); pre-releases only with
    ``include_prerelease``."""
    for tag in version_tags(tags, prefix):
        v = tag_version(tag, prefix)
        assert v is not None
        if include_prerelease or not v.is_prerelease:
            return tag
    return None


def is_newer_tag(candidate: str, current: str, prefix: str) -> bool:
    """``candidate`` is a higher version of the plugin than ``current`` (False when either
    is not a version tag of the plugin)."""
    a, b = tag_version(candidate, prefix), tag_version(current, prefix)
    return a is not None and b is not None and a > b


# -- repositories: labels and links ------------------------------------------------------------
_HOSTED_RE = re.compile(
    r"^(?:https?://|ssh://git@|git@)(?P<host>github\.com|gitlab\.com)[/:](?P<path>[^?#]+?)"
    r"(?:\.git)?/?$"
)


def hosted_repo(url: str) -> tuple[str, str] | None:
    """``("github.com" | "gitlab.com", "owner/repo")`` for a repository on GitHub / GitLab."""
    m = _HOSTED_RE.match(url.strip())
    if m is None or "/" not in m.group("path"):
        return None
    return m.group("host"), m.group("path").strip("/")


def repo_label(url: str) -> str:
    """A short name of the repository: ``github.com/owner/repo``; other URLs without the
    scheme and ``.git``."""
    hosted = hosted_repo(url)
    if hosted is not None:
        return f"{hosted[0]}/{hosted[1]}"
    text = url.strip()
    if text.startswith("file://"):
        text = text.removeprefix("file://")
        if re.match(r"^/[A-Za-z]:", text):  # file:///D:/x → D:/x
            text = text[1:]
    text = re.sub(r"^[a-z][a-z0-9+.-]*://", "", text)
    text = text.rstrip("/")
    return text.removesuffix(".git") or url


def source_label(repo_url: str, subdir: str, ref: str, ref_kind: str, tag_prefix: str) -> str:
    """``repo SEP dir @ tag`` (:data:`SEP`) for the plugin lists (``@ branch <name>`` for a
    branch; no ``@`` without a ref, e.g. a zip archive)."""
    out = repo_label(repo_url) if repo_url else ""
    if subdir:
        out += f" {SEP} {subdir}"
    if ref:
        out += f" @ branch {ref}" if ref_kind == "branch" else f" @ {short_tag(ref, tag_prefix)}"
    return out.strip()


def changelog_url(repo_url: str, subdir: str, ref: str) -> str | None:
    """The web page of the plugin's ``CHANGELOG.md`` at ``ref`` (a tag or branch) for
    GitHub / GitLab repositories; None for other hosts or without a ref."""
    hosted = hosted_repo(repo_url)
    if hosted is None or not ref:
        return None
    host, path = hosted
    file = f"{subdir}/{CHANGELOG_FILE}" if subdir else CHANGELOG_FILE
    q = urllib.parse.quote(ref, safe="/")
    blob = "blob" if host == "github.com" else "-/blob"
    return f"https://{host}/{path}/{blob}/{q}/{urllib.parse.quote(file, safe='/')}"


# -- periodic update checks --------------------------------------------------------------------
def clamp_check_interval(hours: Any) -> float:
    """``plugins.check_interval_hours`` as a number of hours, never below the minimum."""
    try:
        h = float(hours)
    except TypeError, ValueError:
        return DEFAULT_CHECK_INTERVAL_HOURS
    if math.isnan(h):
        return DEFAULT_CHECK_INTERVAL_HOURS
    return max(MIN_CHECK_INTERVAL_HOURS, h)


def check_due(last: float | None, now: float, interval_hours: Any) -> bool:
    """A periodic update check may run (times in seconds): never checked, the interval
    has passed, or the last check lies in the future (the clock was changed)."""
    if last is None or last > now:
        return True
    return now - last >= clamp_check_interval(interval_hours) * 3600.0
