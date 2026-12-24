"""Plugin commands: the plugin manager (install / update / enable / disable / uninstall) and
tools for plugin authors (reload, log). Design: ARCHITECTURE §10, ``docs/user/plugins.md``."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from untitled3000.core.commands import CommandContext, CommandSet

if TYPE_CHECKING:
    from untitled3000.services.plugin_backend import PluginBackend
    from untitled3000.services.plugin_manager import UpdateInfo
    from untitled3000.ui.plugins.host import PluginHost, PluginRecord

commands = CommandSet(owner="builtin")

_STATE = {
    "inactive": "not loaded yet",
    "active": "running",
    "failed": "failed",
    "disabled": "disabled",
    "invalid": "invalid",
    "env_missing": "environment missing",
}


def _host(ctx: CommandContext) -> PluginHost:
    return ctx.app.plugins


def open_folder(path: object) -> None:
    """Show a folder in the file manager (module-level so tests can replace it)."""
    import wx

    wx.LaunchDefaultApplication(str(path))


def _describe(rec: PluginRecord, host: PluginHost) -> str:
    """``version · <source> · pinned · permissions · update: … · state`` for the plugin
    lists (source: repository, folder, tag —
    :func:`~untitled3000.core.plugin_source.source_label`)."""
    from untitled3000.core.plugin_source import source_label

    parts = [rec.version or "?", "built-in" if rec.builtin else ""]
    entry = host.store.get(rec.name) if not rec.builtin else None
    if entry is not None:
        parts.append(
            source_label(entry.repo_url, entry.subdir, entry.ref, entry.ref_kind, entry.tag_prefix)
        )
        if entry.pinned:
            parts.append("pinned")
    parts.append(_permissions_note(rec, host))
    parts.append(_api_warnings_note(rec, host))
    mgr = host._manager
    upd = mgr.updates.get(rec.name) if mgr is not None else None
    if upd is not None:
        parts.append(f"update: {_ref_text(upd.latest, upd.tag_prefix)}")
    envs = host._envs
    if envs is not None and envs.busy(rec.name):
        parts.append("creating its environment…")
    else:
        parts.append(_STATE.get(rec.state, rec.state))
    return " · ".join(p for p in parts if p)


def _api_warnings_note(rec: PluginRecord, host: PluginHost) -> str:
    """One line for a plugin that used retired Plugin API names this session (API 1.11.0);
    empty for everyone else."""
    n = host.api_warnings.count(rec.name)
    if not n:
        return ""
    return f"uses {n} retired API name{'s' if n != 1 else ''} — Plugins: Show API Warnings"


def _permissions_note(rec: PluginRecord, host: PluginHost) -> str:
    """``may change any setting`` for a granted permission (API 1.6.0); one the manifest asks
    for but the user never accepted (files changed on disk): ``permission not given: …``."""
    from untitled3000.core.plugin_permissions import describe
    from untitled3000.ui.plugins.host_services import granted_permissions

    if rec.manifest is None or not rec.manifest.permissions:
        return ""
    have = granted_permissions(host, rec)
    missing = [p for p in rec.manifest.permissions if p not in have]
    notes = [describe(p for p in rec.manifest.permissions if p in have)]
    if missing:
        notes.append(f"permission not given: {', '.join(missing)}")
    return " · ".join(n for n in notes if n)


def _ref_text(ref: str, prefix: str) -> str:
    from untitled3000.core.plugin_source import short_tag

    return short_tag(ref, prefix)


def _pick(
    ctx: CommandContext,
    records: list[PluginRecord],
    then: Callable[[PluginRecord], None],
    placeholder: str,
    empty: str,
) -> None:
    from untitled3000.ui.palette import QuickItem

    if not records:
        ctx.window.set_status_message(empty)
        return
    host = _host(ctx)
    items = [QuickItem(r.title, _describe(r, host), r) for r in records]
    ctx.window.quick_panel().show(items, lambda it: then(it.payload), placeholder=placeholder)


def _records(ctx: CommandContext) -> list[PluginRecord]:
    return sorted(_host(ctx).records.values(), key=lambda r: (r.builtin, r.title.casefold()))


def _named(ctx: CommandContext, name: str) -> PluginRecord | None:
    rec = _host(ctx).records.get(name)
    if rec is None:
        ctx.window.show_error(f"No plugin named {name!r}")
    return rec


# -- the manager ------------------------------------------------------------------------------
@commands.command("plugins.install_from_url", title="Plugins: Install from URL…")
def install_from_url(
    ctx: CommandContext,
    url: str | None = None,
    ref: str | None = None,
    branch: str | None = None,
    path: str | None = None,
    prefix: str | None = None,
) -> None:
    """Install a plugin from a git repository: at its newest version tag (`v1.2.3`) unless
    you give a tag (`ref`) or a `branch`. A plugin in a folder of a repository of several
    plugins (a monorepo): `path` = the folder, its version tags are `<folder>/v1.2.3`
    (another `prefix` if needed). In the prompt type `<url>`, `<url> <tag>`,
    `<url> branch:<name>`, `<url> path:<folder> [tag:<tag>]` or `<url>#<folder>`. Without
    git, GitHub / GitLab repositories (and `.zip` URLs) are downloaded as an archive. The
    plugin is checked before it is enabled; nothing is left behind on failure."""
    from untitled3000.core.plugin_source import (
        SpecError,
        default_prefix,
        full_tag,
        normalize_subdir,
        parse_spec,
    )

    text = url
    if text is None:
        from untitled3000.ui import dialogs

        def check(text: str) -> str:
            try:
                parse_spec(text)
            except SpecError as e:
                msg = str(e)
                return msg[:1].upper() + msg[1:]
            return ""

        text = dialogs.ask_name(
            ctx.window,
            "Plugin repository (git URL or local path); optionally a tag after a space, "
            "or branch:<name>.\nA plugin in a folder of a repository of several plugins: "
            "<url>#<folder> or <url> path:<folder> [tag:<tag>].\nPlugins run with the "
            "editor's full rights — install only code you trust.",
            "https://github.com/",
            check,
        )
        if text is None:
            return
    try:
        spec = parse_spec(text)  # the arguments path / prefix / ref / branch win over it
        subdir = normalize_subdir(path) if path is not None else spec.subdir
    except SpecError as e:
        ctx.window.show_error(f"Install from URL: {e}")
        return
    if prefix is None:
        prefix = spec.tag_prefix if path is None else default_prefix(subdir)
    to_ref, kind = spec.ref, spec.kind
    if branch:
        to_ref, kind = branch, "branch"
    elif ref:
        to_ref, kind = full_tag(ref, prefix), "tag"
    _host(ctx).manager.install(spec.url, ref=to_ref, kind=kind, subdir=subdir, tag_prefix=prefix)


@commands.command("plugins.find_language_pack", title="Plugins: Find a Language Pack for This File")
def find_language_pack(ctx: CommandContext) -> None:
    """Look in the editor's list of known language packs for one that handles the active
    file (also when the file already has a syntax: a pack may be better) and offer to install
    it in a bar above the file. Says so when none is known."""
    _host(ctx).pack_offers.find_for(ctx.window)


@commands.command("plugins.reset_pack_offers", title="Plugins: Reset Ignored Pack Offers")
def reset_pack_offers(ctx: CommandContext) -> None:
    """Forget the extensions you answered "Never" to in the bar that offers a language pack
    for a file no installed language handles (and the offers made in this session), so they
    are offered again."""
    n = _host(ctx).pack_offers.reset(ctx.window)
    ctx.window.set_status_message(
        f"Pack offers reset ({n} ignored)" if n else "No ignored pack offers"
    )


@commands.command("plugins.list", title="Plugins: Manage Installed Plugins")
def list_plugins(ctx: CommandContext) -> None:
    """List the built-in and installed plugins (version, source: repository, folder and tag,
    pinned, a known update, state); choosing one offers enable / disable, update, choose
    version, pin / unpin, reload, uninstall and open folder. The first entry updates all
    plugins with a known update (or checks for updates)."""
    from untitled3000.ui.palette import QuickItem

    host = _host(ctx)
    records = _records(ctx)
    frame = ctx.window
    items: list[QuickItem] = []
    if any(not r.builtin for r in records):
        n = len(host.manager.updates)
        if n:
            items.append(
                QuickItem(
                    f"Update all ({n})",
                    "install every update found (pinned plugins stay)",
                    lambda: frame.run_command("plugins.update_all"),
                )
            )
        else:
            items.append(
                QuickItem(
                    "Check for Updates",
                    "ask the plugins' repositories for newer versions",
                    lambda: frame.run_command("plugins.check_updates"),
                )
            )
    offers = host.pack_offers
    packs = offers.available()
    if not records and not items and not packs:
        frame.set_status_message("No plugins")
        return
    for r in records:
        items.append(QuickItem(r.title, _describe(r, host), lambda r=r: _actions(ctx, r)))
    for p in packs:  # the "Language packs" section: known packs that are not installed
        items.append(
            QuickItem(
                f"Language pack: {p.display_name}",
                f"not installed — {p.description}",
                lambda p=p: offers.install(frame, p),
            )
        )
    frame.quick_panel().show(
        items, lambda it: it.payload(), placeholder="Plugins (built-in and installed)…"
    )


def _actions(ctx: CommandContext, rec: PluginRecord) -> None:
    from untitled3000.ui.palette import QuickItem

    host = _host(ctx)
    frame = ctx.window
    acts: list[tuple[str, str, Callable[[], None]]] = []
    if rec.state == "disabled":
        acts.append(("Enable", "", lambda: frame.run_command("plugins.enable", {"name": rec.name})))
    else:
        acts.append(
            ("Disable", "", lambda: frame.run_command("plugins.disable", {"name": rec.name}))
        )
        acts.append(
            (
                "Reload",
                "re-read the code",
                lambda: frame.run_command("plugins.reload", {"name": rec.name}),
            )
        )
    envs = host._envs
    if envs is not None and envs.busy(rec.name):
        acts.append(
            (
                "Cancel Environment",
                "stop creating its Python environment",
                lambda: frame.run_command("plugins.cancel_environment", {"name": rec.name}),
            )
        )
    elif rec.state == "env_missing":
        acts.insert(
            0,
            (
                "Retry Environment",
                rec.error or "create its Python environment again",
                lambda: frame.run_command("plugins.retry_environment", {"name": rec.name}),
            ),
        )
    entry = host.store.get(rec.name) if not rec.builtin else None
    if entry is not None and entry.repo_url:
        upd = host.manager.updates.get(rec.name)
        hint = f"to {_ref_text(upd.latest, upd.tag_prefix)}" if upd else "newest tag / branch tip"
        if entry.pinned:
            hint += " (unpins it)"
        acts.append(
            ("Update", hint, lambda: frame.run_command("plugins.update", {"name": rec.name}))
        )
        acts.append(
            (
                "Choose Version…",
                "update, downgrade or pin to one of its version tags",
                lambda: frame.run_command("plugins.choose_version", {"name": rec.name}),
            )
        )
        if entry.pinned:
            acts.append(
                (
                    "Unpin",
                    "offer its updates again",
                    lambda: frame.run_command("plugins.unpin", {"name": rec.name}),
                )
            )
        else:
            here = _ref_text(entry.ref, entry.tag_prefix) or rec.version
            acts.append(
                (
                    f"Pin at {here}",
                    "no update notices, skipped by Update all and auto update",
                    lambda: frame.run_command("plugins.pin", {"name": rec.name}),
                )
            )
    if not rec.builtin:
        acts.append(
            ("Uninstall", "", lambda: frame.run_command("plugins.uninstall", {"name": rec.name}))
        )
    acts.append(
        (
            "Open Folder",
            str(rec.path),
            lambda: frame.run_command("plugins.open_folder", {"name": rec.name}),
        )
    )
    if host.api_warnings.count(rec.name):
        acts.append(
            (
                "Show API Warnings",
                _api_warnings_note(rec, host),
                lambda: frame.run_command("plugins.show_api_warnings"),
            )
        )
    if rec.error:
        acts.append(("Show Log", rec.error, lambda: frame.run_command("plugins.show_log")))
    if rec.notes:  # language pack conflicts (API 1.8.0)
        acts.append(
            ("Conflicts", "; ".join(rec.notes), lambda: frame.run_command("plugins.show_log"))
        )
    items = [QuickItem(t, h, fn) for t, h, fn in acts]
    frame.quick_panel().show(items, lambda it: it.payload(), placeholder=f"{rec.title}: …")


@commands.command("plugins.enable", title="Plugins: Enable Plugin…")
def enable(ctx: CommandContext, name: str | None = None) -> None:
    """Enable a disabled plugin (no restart needed)."""
    if name is None:
        recs = [r for r in _records(ctx) if r.state == "disabled"]
        _pick(ctx, recs, lambda r: enable(ctx, r.name), "Enable plugin…", "No disabled plugins")
        return
    rec = _named(ctx, name)
    if rec is None:
        return
    if _host(ctx).enable(name):
        ctx.window.set_status_message(f"Enabled {rec.title}")
    else:
        ctx.window.show_error(f"{rec.title} cannot run: {rec.error or rec.state}")


@commands.command("plugins.disable", title="Plugins: Disable Plugin…")
def disable(ctx: CommandContext, name: str | None = None) -> None:
    """Disable a plugin without uninstalling it: it is stopped at once and everything it
    added (commands, key bindings, menu entries, decorations) is removed."""
    if name is None:
        recs = [r for r in _records(ctx) if r.state != "disabled"]
        _pick(ctx, recs, lambda r: disable(ctx, r.name), "Disable plugin…", "No enabled plugins")
        return
    rec = _named(ctx, name)
    if rec is None:
        return
    _host(ctx).disable(name)
    ctx.window.set_status_message(f"Disabled {rec.title}")


@commands.command("plugins.uninstall", title="Plugins: Uninstall Plugin…")
def uninstall(ctx: CommandContext, name: str | None = None) -> None:
    """Uninstall a plugin installed from a URL: stop it, move its folder to the Recycle Bin
    and remove it from the installed list (asks first)."""
    if name is None:
        recs = [r for r in _records(ctx) if not r.builtin]
        _pick(
            ctx, recs, lambda r: uninstall(ctx, r.name), "Uninstall plugin…", "No installed plugins"
        )
        return
    rec = _named(ctx, name)
    if rec is None:
        return
    if rec.builtin:
        ctx.window.show_error(f"{rec.title} is built in — disable it instead")
        return
    from untitled3000.ui import dialogs

    if not dialogs.confirm(
        ctx.window,
        f"Uninstall the plugin {rec.title}?\n\nIts folder goes to the Recycle Bin:\n{rec.path}",
        action="Uninstall",
    ):
        return
    from untitled3000.ui.plugins.secrets import offer_forget_after_uninstall

    host = _host(ctx)
    title = rec.title
    host.manager.uninstall(name, then=lambda: offer_forget_after_uninstall(host, name, title))


@commands.command("plugins.forget_secrets", title="Plugins: Forget Saved Secrets…")
def forget_secrets(ctx: CommandContext, name: str | None = None) -> None:
    """Delete the passwords and tokens a plugin saved in the system's credential store
    (Windows Credential Manager, the macOS Keychain, the Secret Service on Linux) — also
    of plugins already uninstalled. Without `name`: a list of the plugins with saved
    secrets. Asks first; the plugin asks for them again when it needs them."""
    from untitled3000.ui.palette import QuickItem
    from untitled3000.ui.plugins.secrets import forget, in_background

    host = _host(ctx)
    frame = ctx.window
    if name is not None:
        forget(host, frame, name)
        return

    def got(saved: dict[str, list[str]]) -> None:
        if not frame:
            return
        if not saved:
            frame.set_status_message("No plugin has saved secrets")
            return
        items = []
        for plugin, keys in saved.items():
            rec = host.records.get(plugin)
            title = rec.title if rec is not None else f"{plugin} (not installed)"
            count = f"{len(keys)} saved secret" + ("" if len(keys) == 1 else "s")
            items.append(QuickItem(title, count, plugin))
        frame.quick_panel().show(
            items, lambda it: forget(host, frame, it.payload), placeholder="Forget the secrets of…"
        )

    in_background(ctx.app, host.secrets.saved, on_done=got)


@commands.command("plugins.update", title="Plugins: Update Plugins…")
def update(ctx: CommandContext, name: str | None = None) -> None:
    """Update a plugin to its newest version tag (or its branch's newest commit); updating
    a pinned plugin unpins it. `name` `"*"` = every update the last check found. Without a
    name: the list of updates (*Plugins: Show Plugin Updates*), or check now when none is
    known."""
    mgr = _host(ctx).manager
    if name == "*":
        if mgr.updates:
            mgr.update(sorted(mgr.updates))
        else:
            mgr.check_updates()
        return
    if name is not None:
        if _named(ctx, name) is not None:
            mgr.update([name])
        return
    show_updates(ctx)


def open_link(url: str) -> None:
    """Open a web page in the browser — http / https / mailto only (module-level so tests
    can replace it)."""
    from untitled3000.ui.external import open_external

    open_external(url)


def _update_text(u: UpdateInfo) -> str:
    if u.kind == "branch":
        return f"{u.current} → {u.latest} (branch)"
    return f"{_ref_text(u.current, u.tag_prefix)} → {_ref_text(u.latest, u.tag_prefix)}"


@commands.command("plugins.show_updates", title="Plugins: Show Plugin Updates")
def show_updates(ctx: CommandContext) -> None:
    """The list of plugin updates found by the last check, `old → new` with each plugin's
    CHANGELOG (GitHub / GitLab repositories): *Update all* first; choosing a plugin offers
    update, open CHANGELOG and choose version. Checks now when no update is known. The
    update notice in the status bar opens this list."""
    from untitled3000.ui.palette import QuickItem

    host = _host(ctx)
    mgr = host.manager
    frame = ctx.window
    if not mgr.updates:

        def after() -> None:
            if mgr.updates and frame:
                show_updates(ctx)

        mgr.check_updates(then=after)
        return
    ups = sorted(mgr.updates.values(), key=lambda u: u.name)
    items = [
        QuickItem(
            f"Update all ({len(ups)})",
            "",
            lambda: mgr.update([u.name for u in ups]),
            detail="install every update below (each is checked before it replaces the old)",
        )
    ]
    for u in ups:
        rec = host.records.get(u.name)
        title = rec.title if rec is not None else u.name
        items.append(
            QuickItem(
                title,
                _update_text(u),
                lambda u=u, title=title: _update_actions(ctx, u, title),
                detail=f"CHANGELOG: {u.changelog}" if u.changelog else "no CHANGELOG link",
            )
        )
    frame.quick_panel().show(
        items, lambda it: it.payload(), placeholder="Plugin updates (old → new)…"
    )


def _update_actions(ctx: CommandContext, u: UpdateInfo, title: str) -> None:
    from untitled3000.ui.palette import QuickItem

    frame = ctx.window
    mgr = _host(ctx).manager
    target = _ref_text(u.latest, u.tag_prefix) if u.kind == "tag" else "the branch's tip"
    acts: list[QuickItem] = [
        QuickItem(f"Update to {target}", _update_text(u), lambda: mgr.update([u.name]))
    ]
    if u.changelog:
        changelog = u.changelog
        acts.append(
            QuickItem("Open CHANGELOG", "in the browser", lambda: open_link(changelog), changelog)
        )
    acts.append(
        QuickItem(
            "Choose Version…",
            "another version, or pin it",
            lambda: frame.run_command("plugins.choose_version", {"name": u.name}),
        )
    )
    frame.quick_panel().show(acts, lambda it: it.payload(), placeholder=f"{title}: …")


@commands.command("plugins.update_all", title="Plugins: Update All Plugins")
def update_all(ctx: CommandContext) -> None:
    """Update every installed plugin that has a newer version — the updates the last check
    found, or a check right now first. Pinned plugins stay at their version."""
    _host(ctx).manager.update_all()


def _installed(ctx: CommandContext, *, pinned: bool | None = None) -> list[PluginRecord]:
    """User plugins installed from a URL (only the pinned / unpinned ones with ``pinned``)."""
    store = _host(ctx).store
    out = []
    for r in _records(ctx):
        e = store.get(r.name) if not r.builtin else None
        if e is not None and e.repo_url and (pinned is None or e.pinned == pinned):
            out.append(r)
    return out


@commands.command("plugins.choose_version", title="Plugins: Choose Plugin Version…")
def choose_version(ctx: CommandContext, name: str | None = None, tag: str | None = None) -> None:
    """Install another version of a plugin: pick one of its version tags (newest first,
    pre-releases included) to update or downgrade. A version other than the newest also
    **pins** the plugin there (no update notices; *Plugins: Unpin Plugin…* releases it);
    the newest unpins it. `tag`: install that tag (`v1.2.0`, or the full `vim/v1.2.0`) without
    asking."""
    if name is None:
        _pick(
            ctx,
            _installed(ctx),
            lambda r: choose_version(ctx, r.name, tag),
            "Choose the version of plugin…",
            "No plugins installed from a URL",
        )
        return
    rec = _named(ctx, name)
    if rec is None:
        return
    host = _host(ctx)
    entry = host.store.get(name)
    if entry is None or not entry.repo_url:
        ctx.window.show_error(f"{rec.title} was not installed from a URL")
        return
    mgr = host.manager
    frame = ctx.window

    def offer(tags: list[str]) -> None:
        from untitled3000.core.plugin_source import full_tag, newest_tag, tag_version
        from untitled3000.ui.palette import QuickItem

        newest = newest_tag(tags, entry.tag_prefix)
        if tag is not None:
            wanted = full_tag(tag, entry.tag_prefix)
            if wanted not in tags:
                frame.show_error(f"{rec.title} has no version tag {wanted}")
                return
            mgr.set_version(name, wanted, newest=newest)
            return
        if not tags:
            frame.set_status_message(f"{rec.title}: no version tags in its repository")
            return
        items = []
        for t in tags:
            notes = []
            if t == entry.ref:
                notes.append("installed" + (", pinned" if entry.pinned else ""))
            if t == newest:
                notes.append("newest")
            else:
                v = tag_version(t, entry.tag_prefix)
                if v is not None and v.is_prerelease:
                    notes.append("pre-release")
                notes.append("pins it here")
            items.append(QuickItem(_ref_text(t, entry.tag_prefix), " · ".join(notes), t))
        frame.quick_panel().show(
            items,
            lambda it: mgr.set_version(name, it.payload, newest=newest),
            placeholder=f"{rec.title}: install version…",
        )

    mgr.versions(name, offer)


@commands.command("plugins.pin", title="Plugins: Pin Plugin Version…")
def pin(ctx: CommandContext, name: str | None = None) -> None:
    """Keep a plugin at its installed version: no update notices, and *Update all* and
    `plugins.auto_update` leave it alone (you can still update it or choose a version)."""
    if name is None:
        recs = _installed(ctx, pinned=False)
        _pick(ctx, recs, lambda r: pin(ctx, r.name), "Pin plugin…", "No plugins to pin")
        return
    rec = _named(ctx, name)
    if rec is not None and _host(ctx).manager.pin(name, True) is not None:
        ctx.window.set_status_message(f"Pinned {rec.title} at {rec.version}")


@commands.command("plugins.unpin", title="Plugins: Unpin Plugin…")
def unpin(ctx: CommandContext, name: str | None = None) -> None:
    """Release a pinned plugin: its updates are offered again (the next check)."""
    if name is None:
        recs = _installed(ctx, pinned=True)
        _pick(ctx, recs, lambda r: unpin(ctx, r.name), "Unpin plugin…", "No pinned plugins")
        return
    rec = _named(ctx, name)
    if rec is not None and _host(ctx).manager.pin(name, False) is not None:
        ctx.window.set_status_message(f"Unpinned {rec.title}; its updates are offered again")


@commands.command("plugins.check_updates", title="Plugins: Check for Updates")
def check_updates(ctx: CommandContext) -> None:
    """Ask the plugins' repositories for newer version tags (git ls-remote — nothing is
    downloaded or changed). Found updates are offered, never installed silently (unless
    `plugins.auto_update` is on)."""
    _host(ctx).manager.check_updates()


@commands.command("plugins.retry_environment", title="Plugins: Retry Plugin Environment…")
def retry_environment(ctx: CommandContext, name: str | None = None) -> None:
    """Create the Python environment of a plugin again — one marked *environment missing*
    (its packages could not be installed, e.g. while offline, or the creation was
    cancelled). The plugin starts once its environment is ready."""
    host = _host(ctx)
    if name is None:
        recs = [r for r in _records(ctx) if r.state == "env_missing"]
        _pick(
            ctx,
            recs,
            lambda r: retry_environment(ctx, r.name),
            "Retry the environment of plugin…",
            "No plugin is missing its environment",
        )
        return
    rec = _named(ctx, name)
    if rec is None:
        return
    if host.envs.busy(name):
        ctx.window.set_status_message(f"The environment of {rec.title} is being created")
    elif not host.envs.retry(name):
        ctx.window.set_status_message(f"{rec.title} needs no Python environment")


@commands.command("plugins.cancel_environment", title="Plugins: Cancel Plugin Environment…")
def cancel_environment(ctx: CommandContext, name: str | None = None) -> None:
    """Stop creating a plugin's Python environment (uv is stopped, nothing half-built is
    left). The plugin stays installed, marked *environment missing*, until *Plugins: Retry
    Plugin Environment…*."""
    host = _host(ctx)
    if name is None:
        envs = host._envs
        recs = [r for r in _records(ctx) if envs is not None and envs.busy(r.name)]
        _pick(
            ctx,
            recs,
            lambda r: cancel_environment(ctx, r.name),
            "Cancel the environment of plugin…",
            "No plugin environment is being created",
        )
        return
    rec = _named(ctx, name)
    if rec is not None and not host.envs.cancel(name):
        ctx.window.set_status_message(f"No environment of {rec.title} is being created")


# -- for plugin authors ---------------------------------------------------------------------
@commands.command("plugins.reload", title="Plugins: Reload Plugin…")
def reload(ctx: CommandContext, name: str | None = None) -> None:
    """Stop a plugin, re-read its plugin.json and code from disk and start it again — for
    plugin authors, after editing a plugin."""
    if name is None:
        recs = [r for r in _records(ctx) if r.state != "disabled"]
        _pick(ctx, recs, lambda r: reload(ctx, r.name), "Reload plugin…", "No enabled plugins")
        return
    rec = _named(ctx, name)
    if rec is None:
        return
    if _host(ctx).reload(name):
        ctx.window.set_status_message(f"Reloaded {rec.title}")
    else:
        ctx.window.show_error(f"{rec.title}: {rec.error or rec.state} (Plugins: Show Log)")


@commands.command("plugins.restart_backend", title="Plugins: Restart Plugin Backend…")
def restart_backend(
    ctx: CommandContext, plugin: str | None = None, name: str | None = None
) -> None:
    """Stop a plugin backend — the separate process in which a plugin runs a database driver
    or another library — and start it again: after it was given up (it crashed three times
    within a minute) or when it hangs. Lists the backends of the running plugins
    (`plugin` / `name` pick one directly)."""
    host = _host(ctx)
    found = [b for b in host.backends.backends(plugin) if name is None or b.name == name]
    if not found:
        ctx.window.set_status_message("No plugin backend is running")
        return

    def restart(b: PluginBackend) -> None:
        rec = host.records.get(b.key.plugin)
        title = rec.title if rec is not None else b.key.plugin
        ctx.window.set_status_message(f"Restarting the backend {b.name!r} of {title}…")
        b.restart()

    if len(found) == 1 and (plugin is not None or name is not None):
        restart(found[0])
        return
    from untitled3000.ui.palette import QuickItem

    items = []
    for b in found:
        rec = host.records.get(b.key.plugin)
        title = rec.title if rec is not None else b.key.plugin
        state = "given up" if b.gave_up else b.state
        hint = " · ".join(p for p in (state, f"env {b.spec.env}", b.key.root) if p)
        items.append(QuickItem(f"{title}: {b.name}", hint, b))
    ctx.window.quick_panel().show(
        items, lambda it: restart(it.payload), placeholder="Restart plugin backend…"
    )


@commands.command("plugins.show_log", title="Plugins: Show Log")
def show_log(ctx: CommandContext) -> None:
    """Open the Plugins log in a tab: what plugins wrote, why one could not load, the
    tracebacks of plugin errors. The tab follows new entries while it is open."""
    _host(ctx).manager.show_log(ctx.window)


@commands.command("plugins.show_api_warnings", title="Plugins: Show API Warnings")
def show_api_warnings(ctx: CommandContext) -> None:
    """Open a read-only tab listing what plugins used that the Plugin API is retiring (API
    1.11.0): per plugin and deprecated name the call sites, what to use instead, when it goes
    and where the migration guide is. For plugin authors: ordinary use shows nothing. The tab
    follows new hits while it is open; the hits restart with the editor."""
    _host(ctx).manager.show_api_warnings(ctx.window)


@commands.command("plugins.open_folder", title="Plugins: Open Plugins Folder")
def open_plugins_folder(ctx: CommandContext, name: str | None = None) -> None:
    """Open the folder of a plugin (`name`) or the folder of the installed plugins in the
    file manager."""
    if name is not None:
        rec = _named(ctx, name)
        if rec is not None:
            open_folder(rec.path)
        return
    folder = ctx.app.paths.plugins_dir
    folder.mkdir(parents=True, exist_ok=True)
    open_folder(folder)


# -- plugin web panes (API 1.2.0) -------------------------------------------------------------
@commands.command("plugins.toggle_pane", title="Plugins: Toggle Pane…")
def toggle_pane(ctx: CommandContext, pane: str | None = None) -> None:
    """Show or hide a plugin's pane (a web pane or a tree view) — `pane` is
    `<plugin name>.<pane id>` (the View menu and plugins' key bindings pass it); without it,
    pick one from the list. A pane of a plugin that is not running yet starts the plugin
    first."""
    from untitled3000.ui.palette import QuickItem

    frame = ctx.window
    ui = _host(ctx).ui
    if pane is None:
        rows = [QuickItem(title, key, key) for key, title in ui.pane_titles()]
        if not rows:
            frame.set_status_message("No plugin has a pane")
            return
        frame.quick_panel().show(
            rows, lambda row: ui.toggle_pane(frame, str(row.payload)), placeholder="Toggle pane…"
        )
        return
    if not ui.toggle_pane(frame, pane):
        frame.show_error(f"No plugin pane {pane!r}")
