"""Import plan: what will be written where, what is skipped and why — then apply it.

:func:`build_plan` reads the Sublime resources (blocking I/O: run it off the GUI thread),
converts them and computes the *new text* of every target file without writing anything.
:meth:`ImportPlan.preview_text` is what the user confirms; :func:`apply_plan` writes the
files, each previous version backed up next to it (``settings.jsonc.sublime-backup-<time>``).

Targets (all in our config folder):

* settings → ``settings.jsonc`` (members set in place, comments kept);
* ``<Syntax>.sublime-settings`` → ``syntax/<id>.jsonc``;
* key bindings → ``keymap.jsonc`` (appended after a header comment);
* a colour scheme → ``themes/sublime-<name>.jsonc`` (a new theme), plus ``"theme"`` in the
  settings when it should become the active one.

A value already in effect (user or default) is not written again, so importing twice
changes nothing.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from untitled3000.core import jsonc, jsonc_edit
from untitled3000.core.importers import color_scheme as cs
from untitled3000.core.importers import keymap_import as km
from untitled3000.core.importers.resources import ImportSourceError, ResourceIndex, loads
from untitled3000.core.importers.settings_import import (
    SettingsConversion,
    SkippedItem,
    convert_settings,
    syntax_for,
)
from untitled3000.core.jsonstore import atomic_write_text
from untitled3000.core.keymap import Binding
from untitled3000.core.paths import AppPaths
from untitled3000.core.settings import Settings, SettingsLoader

PARTS = ("settings", "keymap", "color_scheme")
DEFAULT_SETTINGS_TEMPLATE = "{\n}\n"
DEFAULT_KEYMAP_TEMPLATE = "[\n]\n"
_NOT_SYNTAX = {"preferences", "package control", "distraction free", "default"}
_MISSING = object()


class PlanConflict(RuntimeError):
    """A target file changed between the preview and applying the plan."""


@dataclass
class FileChange:
    path: Path
    before: str | None  # None = the file does not exist yet
    after: str
    title: str  # "Settings", "Python settings", "Key bindings", "Theme …"
    lines: list[str] = field(default_factory=list)  # one per change, for the preview


@dataclass
class ImportPlan:
    source: str  # where Sublime's files were found
    changes: list[FileChange] = field(default_factory=list)
    skipped: dict[str, list[SkippedItem]] = field(default_factory=dict)
    unchanged: list[str] = field(default_factory=list)  # values already in effect
    notes: list[str] = field(default_factory=list)
    theme: str | None = None  # name of the theme the plan writes (and maybe activates)

    @property
    def is_empty(self) -> bool:
        return not self.changes

    def skip(self, section: str, what: str, reason: str) -> None:
        self.skipped.setdefault(section, []).append(SkippedItem(what, reason))

    def preview_text(self) -> str:
        out = [f"Import from Sublime Text — {self.source}", ""]
        if not self.changes:
            out += ["Nothing to write: everything is already in effect or has no equivalent.", ""]
        for ch in self.changes:
            state = "new file" if ch.before is None else "merged; the old file is backed up"
            out.append(f"{ch.title} → {ch.path}  ({state})")
            out += [f"    {line}" for line in ch.lines]
            out.append("")
        for section, items in self.skipped.items():
            if not items:
                continue
            out.append(f"Not imported — {section}:")
            width = min(max(len(i.what) for i in items), 44)
            out += [f"    {i.what.ljust(width)}  {i.reason}" for i in items]
            out.append("")
        if self.unchanged:
            out.append("Already in effect (not written again):")
            out += [f"    {u}" for u in self.unchanged]
            out.append("")
        if self.notes:
            out.append("Notes:")
            out += [f"    {n}" for n in self.notes]
            out.append("")
        return "\n".join(out).rstrip() + "\n"


@dataclass(frozen=True)
class Targets:
    """Where our files live (``AppPaths`` plus the shipped defaults)."""

    user_settings: Path
    user_keymap: Path
    syntax_dir: Path
    themes_dir: Path
    default_settings: Path
    settings_template: str = DEFAULT_SETTINGS_TEMPLATE
    keymap_template: str = DEFAULT_KEYMAP_TEMPLATE


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None


def _fmt(v: Any) -> str:
    return jsonc_edit.dumps_inline(v)


def _source_obj(index: ResourceIndex, resource: str, plan: ImportPlan, section: str) -> Any:
    try:
        return loads(index.read_text(resource), source=resource)
    except (jsonc.JsoncError, OSError, ImportSourceError) as e:
        plan.skip(section, PurePosixPath(resource).name, f"cannot read: {e}")
        return None


def _load_settings(targets: Targets) -> Settings:
    settings = Settings()
    loader = SettingsLoader(
        settings,
        default_file=targets.default_settings,
        user_file=targets.user_settings,
        user_syntax_dir=targets.syntax_dir,
    )
    loader.load_all()
    if loader.errors:
        raise ImportSourceError(
            "fix your settings first: " + "; ".join(f"{e.path}: {e.message}" for e in loader.errors)
        )
    return settings


def _apply_settings(
    text: str,
    conv: SettingsConversion,
    settings: Settings,
    *,
    syntax: str | None,
    lines: list[str],
    plan: ImportPlan,
    section: str,
) -> str:
    for m in conv.mapped:
        current = settings.get(m.key, _MISSING, syntax=syntax)
        if current == m.value:
            where = f" for {syntax}" if syntax else ""
            plan.unchanged.append(f"{m.key} = {_fmt(m.value)}{where}   ← {m.source_key}")
            continue
        text = jsonc_edit.set_member(
            text, m.key.split("."), m.value, note=f"from Sublime: {m.source_key}"
        )
        was = (
            "" if current is _MISSING else f"  ({_origin(settings, m.key, syntax)} {_fmt(current)})"
        )
        note = f"  — {m.note}" if m.note else ""
        lines.append(
            f"{m.key} = {_fmt(m.value)}{was}   ← {m.source_key}: {_fmt(m.source_value)}{note}"
        )
    return text


def _origin(settings: Settings, key: str, syntax: str | None) -> str:
    """Which layer gives the current value: "yours" or "default"."""
    user = settings.layer("user")
    trees = [user.general] + ([user.syntax.get(syntax, {})] if syntax else [])
    return "yours:" if any(_has(t, key) for t in trees) else "default:"


def _has(tree: Mapping[str, Any], key: str) -> bool:
    node: Any = tree
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def _scheme_change(
    index: ResourceIndex,
    ref: str,
    targets: Targets,
    base_theme: Mapping[str, Any],
    plan: ImportPlan,
) -> tuple[FileChange | None, str | None]:
    """The theme file for scheme ``ref`` (None if it cannot be read) and its theme name."""
    section = "colour scheme"
    resource = index.find(ref)
    if resource is None:
        plan.skip(section, ref, "not found in Sublime's packages")
        return None, None
    scheme, origin = load_scheme(index, resource, plan)
    if scheme is None:
        return None, None
    stem = PurePosixPath(resource).stem
    display = str(scheme.get("name") or stem)
    try:
        conv = cs.convert(scheme, name=f"{display} (Sublime)", base_theme=base_theme)
    except cs.SchemeError as e:
        plan.skip(section, resource, str(e))
        return None, None
    slug = cs.theme_slug(stem)
    path = targets.themes_dir / f"{slug}.jsonc"
    after = cs.render_theme(conv.theme, origin=origin)
    before = _read(path)
    lines = [
        f"theme {slug!r} from {origin}",
        f"colours from globals: {', '.join(conv.mapped_globals) or '—'}",
        f"{len(conv.theme['scopes'])} syntax styles from {len(scheme.get('rules') or [])} rules",
    ]
    if conv.unmapped_globals:
        plan.skip(section, "globals", "no equivalent colour: " + ", ".join(conv.unmapped_globals))
    for w in conv.warnings:
        plan.skip(section, display, w)
    if before == after:
        plan.notes.append(f"theme {slug!r} is already up to date")
        return None, slug
    return FileChange(path, before, after, f"Theme {display}", lines), slug


def load_scheme(
    index: ResourceIndex, resource: str, plan: ImportPlan | None = None
) -> tuple[dict[str, Any] | None, str]:
    """A scheme in the ``.sublime-color-scheme`` shape with its ``Packages/User`` override
    merged in, and a description of its origin."""
    section = "colour scheme"
    origin = index.location(resource)
    try:
        if resource.lower().endswith(".tmtheme"):
            scheme = cs.parse_tmtheme(index.read_bytes(resource), source=resource)
        else:
            scheme = cs.parse_color_scheme(index.read_text(resource), source=resource)
    except (cs.SchemeError, jsonc.JsoncError, OSError, ImportSourceError) as e:
        if plan is not None:
            plan.skip(section, resource, f"cannot read: {e}")
        return None, origin
    stem = PurePosixPath(resource).stem
    override = f"Packages/User/{stem}.sublime-color-scheme"
    if override != resource and override in index:
        try:
            scheme = cs.merge_override(
                scheme, cs.parse_color_scheme(index.read_text(override), source=override)
            )
            origin += f" + {index.location(override)}"
        except (cs.SchemeError, jsonc.JsoncError, OSError) as e:
            if plan is not None:
                plan.skip(section, override, f"override not applied: {e}")
    return scheme, origin


def list_schemes(index: ResourceIndex) -> list[tuple[str, str]]:
    """``(resource, package)`` of every colour scheme, by name. User overrides of another
    package's scheme (same file name) are not listed separately."""
    names = index.names((".sublime-color-scheme", ".tmtheme"))
    elsewhere = {PurePosixPath(r).stem for r in names if not r.startswith("Packages/User/")}
    out: list[tuple[str, str]] = []
    for r in names:
        parts = PurePosixPath(r).parts
        pkg = parts[1] if len(parts) > 2 else ""
        if pkg == "User" and PurePosixPath(r).stem in elsewhere:
            continue
        out.append((r, pkg))
    return sorted(out, key=lambda t: (PurePosixPath(t[0]).stem.lower(), t[1]))


def build_plan(
    index: ResourceIndex,
    targets: Targets,
    *,
    parts: Iterable[str] = PARTS,
    scheme: str | None = None,
    base_theme: Mapping[str, Any],
    existing_bindings: Iterable[Binding] = (),
    known_commands: Iterable[str] | None = None,
    platform: str = "Windows",
) -> ImportPlan:
    """Everything the import would do. ``parts``: ``settings`` (incl. per-syntax files and
    the scheme named by ``color_scheme``), ``keymap``, ``color_scheme`` (``scheme``, a
    resource or file name, becomes the active theme). Blocking I/O; writes nothing."""
    parts = set(parts)
    plan = ImportPlan(index.install.describe())
    for err in index.errors:
        plan.notes.append(err)
    settings = _load_settings(targets)
    user = "Packages/User/"
    settings_text = _read(targets.user_settings)
    settings_before = settings_text
    settings_text = settings_text if settings_text is not None else targets.settings_template
    settings_lines: list[str] = []

    if "settings" in parts:
        section = "settings"
        merged: dict[str, Any] = {}
        found = False
        for name in ("Preferences.sublime-settings", f"Preferences ({platform}).sublime-settings"):
            if user + name not in index:
                continue
            found = True
            obj = _source_obj(index, user + name, plan, section)
            if isinstance(obj, dict):
                merged.update(obj)
            elif obj is not None:
                plan.skip(section, name, "must contain an object")
        if not found:
            plan.notes.append("no Packages/User/Preferences.sublime-settings found")
        conv = convert_settings(merged)
        plan.skipped.setdefault(section, []).extend(conv.skipped)
        settings_text = _apply_settings(
            settings_text,
            conv,
            settings,
            syntax=None,
            lines=settings_lines,
            plan=plan,
            section=section,
        )
        if conv.color_scheme:
            change, slug = _scheme_change(index, conv.color_scheme, targets, base_theme, plan)
            if change is not None:
                plan.changes.append(change)
            if slug is not None:
                plan.theme = slug
                settings_text = _set_theme(
                    settings_text,
                    slug,
                    settings,
                    settings_lines,
                    plan,
                    f"{conv.color_scheme_key}: {_fmt(conv.color_scheme)}",
                )
        elif found:
            plan.notes.append(
                "color_scheme is not set (Sublime's default is Mariana) — use "
                '"Preferences: Import Colour Scheme from Sublime Text…" to convert one'
            )
        # per-syntax settings files
        syntax_changes: dict[Path, FileChange] = {}
        for r in index.names((".sublime-settings",)):
            if not r.startswith(user) or "/" in r[len(user) :]:
                continue
            stem = PurePosixPath(r).stem
            base = stem.split(" (")[0].lower()
            if base in _NOT_SYNTAX:
                continue
            sid = syntax_for(stem)
            if sid is None:
                plan.skip(
                    "per-syntax settings",
                    PurePosixPath(r).name,
                    "a package's settings or a syntax we do not have",
                )
                continue
            obj = _source_obj(index, r, plan, "per-syntax settings")
            if not isinstance(obj, dict):
                continue
            sconv = convert_settings(obj, per_syntax=True)
            plan.skipped.setdefault(f"{stem} settings", []).extend(sconv.skipped)
            spath = targets.syntax_dir / f"{sid}.jsonc"
            pending = syntax_changes.get(spath)  # e.g. JavaScript and JSX → javascript
            sbefore = pending.before if pending else _read(spath)
            stext = pending.after if pending else (sbefore or DEFAULT_SETTINGS_TEMPLATE)
            slines: list[str] = []
            stext = _apply_settings(
                stext,
                sconv,
                settings,
                syntax=sid,
                lines=slines,
                plan=plan,
                section=f"{stem} settings",
            )
            if not slines:
                continue
            if pending:
                pending.after = stext
                pending.title += f" + {stem}"
                pending.lines += slines
            else:
                change = FileChange(spath, sbefore, stext, f"{stem} settings", slines)
                syntax_changes[spath] = change
                plan.changes.append(change)

    if "color_scheme" in parts and scheme:
        change, slug = _scheme_change(index, scheme, targets, base_theme, plan)
        if change is not None:
            plan.changes.append(change)
        if slug is not None:
            plan.theme = slug
            settings_text = _set_theme(
                settings_text, slug, settings, settings_lines, plan, "the imported scheme"
            )

    if settings_lines:
        plan.changes.insert(
            0,
            FileChange(
                targets.user_settings, settings_before, settings_text, "Settings", settings_lines
            ),
        )

    if "keymap" in parts:
        _keymap_change(index, targets, plan, existing_bindings, known_commands, platform)
    return plan


def _set_theme(
    text: str, slug: str, settings: Settings, lines: list[str], plan: ImportPlan, why: str
) -> str:
    current = settings.get("theme", _MISSING)
    if current == slug:
        plan.notes.append(f"the theme {slug!r} is already active")
        return text
    was = (
        f"  ({_origin(settings, 'theme', None)} {_fmt(current)})" if current is not _MISSING else ""
    )
    lines.append(f"theme = {_fmt(slug)}{was}   ← {why}")
    return jsonc_edit.set_member(text, ["theme"], slug, note="from Sublime: color_scheme")


def _keymap_change(
    index: ResourceIndex,
    targets: Targets,
    plan: ImportPlan,
    existing: Iterable[Binding],
    known: Iterable[str] | None,
    platform: str,
) -> None:
    section = "key bindings"
    entries: list[Any] = []
    names: list[str] = []
    for name in km.keymap_files(platform):
        r = f"Packages/User/{name}"
        if r not in index:
            continue
        obj = _source_obj(index, r, plan, section)
        if isinstance(obj, list):
            entries += obj
            names.append(name)
        elif obj is not None:
            plan.skip(section, name, "must contain a list")
    if not names:
        plan.notes.append(f"no Packages/User/Default ({platform}).sublime-keymap found")
        return
    conv = km.convert_keymap(entries, existing=existing, known_commands=known, platform=platform)
    plan.skipped.setdefault(section, []).extend(conv.skipped)
    if not conv.bindings:
        return
    before = _read(targets.user_keymap)
    text = before if before is not None else targets.keymap_template
    header = f"--- imported from Sublime Text ({', '.join(names)}) ---"
    try:
        after = jsonc_edit.append_items(
            text, [km.format_entry(b.entry) for b in conv.bindings], header=header
        )
    except jsonc.JsoncError as e:
        plan.skip(section, str(targets.user_keymap), f"your keymap cannot be parsed: {e}")
        return
    lines = []
    for b in conv.bindings:
        extra = f"  (replaces {b.replaces})" if b.replaces else ""
        note = f"  — {b.note}" if b.note else ""
        lines.append(f"{km.format_entry(b.entry)}{extra}{note}")
    plan.changes.append(FileChange(targets.user_keymap, before, after, "Key bindings", lines))


@dataclass
class ApplyResult:
    written: list[Path] = field(default_factory=list)
    backups: list[Path] = field(default_factory=list)


def backup_path(path: Path, now: datetime) -> Path:
    return path.with_name(f"{path.name}.sublime-backup-{now:%Y%m%d-%H%M%S}")


def apply_plan(plan: ImportPlan, *, now: datetime | None = None) -> ApplyResult:
    """Write the plan's files (backing up each existing one). Refuses — before writing
    anything — if a target changed since the plan was built."""
    now = now or datetime.now()
    for ch in plan.changes:
        if _read(ch.path) != ch.before:
            raise PlanConflict(f"{ch.path} changed since the preview — run the import again")
    result = ApplyResult()
    for ch in plan.changes:
        if ch.before is not None:
            bak = backup_path(ch.path, now)
            n = 1
            while bak.exists():
                bak = bak.with_name(f"{backup_path(ch.path, now).name}-{n}")
                n += 1
            bak.write_bytes(ch.path.read_bytes())
            result.backups.append(bak)
        ch.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(ch.path, ch.after, user_file=True)  # a link stays a link
        result.written.append(ch.path)
    return result


def targets_for(paths: AppPaths, default_settings: Path, **templates: str) -> Targets:
    """:class:`Targets` of our config folder (``templates``: ``settings_template``,
    ``keymap_template`` for files that do not exist yet)."""
    return Targets(
        user_settings=paths.user_settings,
        user_keymap=paths.user_keymap,
        syntax_dir=paths.syntax_settings_dir,
        themes_dir=paths.config_dir / "themes",
        default_settings=default_settings,
        **templates,
    )
