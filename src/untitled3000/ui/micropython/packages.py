"""MicroPython: micropython-lib packages (mip) — the pickers, questions and messages of
``micropython.install_package`` / ``remove_package`` / ``restore_packages`` /
``list_packages`` (one controller per window, ``bridge.packages()``).

The work is ``services/micropython/mip.py`` (host-side install into ``lib/`` of the sync
root, recorded in ``.untitled/project.json``); the files reach the board through the normal
sync. Nothing here runs by itself: a project folder's recorded packages are only listed
until the user picks a command, and **restoring a list in a folder that is not trusted asks
first, naming every source** the list would download from.

The service is imported on first use (the UI modules never import it at startup).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.ui.micropython import dialogs

if TYPE_CHECKING:
    from untitled3000.services.micropython.mip import Http, InstallResult, Mip
    from untitled3000.ui.micropython.bridge import DeviceBridge

log = logging.getLogger(__name__)

OTHER_SOURCE = "other"  # payload of the picker's "install from another source" row


class PackagesController:
    def __init__(self, bridge: DeviceBridge) -> None:
        self.bridge = bridge
        self.http: Http | None = None  # tests inject a fake site; None = the real one
        self.busy = False  # one package operation at a time per window

    # ------------------------------------------------------------------ helpers

    @property
    def _frame(self) -> Any:
        return self.bridge.frame

    def _root(self) -> Path | None:
        root = self._frame.project_root
        if root is None:
            self._frame.set_status_message("MicroPython packages: open a project folder first")
        return root

    def _mip(self) -> Mip | None:
        from untitled3000.core import mpy_packages as mp
        from untitled3000.services.micropython.mip import Mip

        index = self.bridge.app.settings.get("micropython.mip_index", mp.DEFAULT_INDEX)
        try:
            return Mip(http=self.http, index=index if isinstance(index, str) else "")
        except mp.PackageError as e:
            self._frame.show_error(f"MicroPython packages: micropython.mip_index: {e}")
            return None

    def _say(self, text: str) -> None:
        self._frame.set_status_message(f"MicroPython packages: {text}")

    def _progress(self, text: str) -> None:  # worker thread
        self.bridge.app.dispatcher.post(lambda: self._say(text))

    def _board_mpy(self) -> int | None:
        """The connected board's .mpy bytecode version (``sys.implementation._mpy`` bits
        0-7, filled in by the device probe at connect), else ``None``."""
        from untitled3000.core.mpy_probe import decode_mpy

        info = self.bridge.info if self.bridge.connected else None
        version = decode_mpy(getattr(info, "mpy", None))[0]
        return version if version else None

    def _run(self, what: str, make: Any, done: Any, root: Path) -> None:
        """``make(mip, sync_root, target)`` → a coroutine (``target``: the active target's name
        in the settings of this operation); ``done(result)`` on the GUI thread."""
        mip = self._mip()
        if mip is None:
            return
        if self.busy:
            self._say("another package operation is still running")
            return
        self.busy = True
        bridge = self.bridge
        snap = bridge._snapshot()[0]

        async def go() -> Any:
            resolved = await bridge._resolve(snap, root)
            return await make(mip, resolved.target.local_root(root), resolved.target.name)

        def finished(result: Any) -> None:
            self.busy = False
            self.bridge.app.project_config_changed(root)
            done(result)

        def failed(exc: BaseException) -> None:
            self.busy = False
            bridge.report(f"MicroPython packages: {what}", exc)

        bridge._submit(go(), what, finished, failed)

    def _statuses(self, mip: Mip, root: Path, on_done: Any) -> None:
        """The recorded packages with their file states, then ``on_done(list, lib)`` (``lib``:
        the folder the packages live in)."""
        bridge = self.bridge
        snap = bridge._snapshot()[0]

        async def go() -> Any:
            resolved = await bridge._resolve(snap, root)
            sync_root = resolved.target.local_root(root)
            return await mip.check_installed(
                root=root, sync_root=sync_root, target=resolved.target.name
            ), sync_root / "lib"

        bridge._submit(go(), "list packages", lambda out: on_done(*out))

    # ------------------------------------------------------------------ install

    def install(self, spec: str | None = None) -> None:
        """Install ``spec``, or pick from the index (and a row for another source)."""
        root = self._root()
        if root is None:
            return
        if spec:
            self._install(spec, root)
            return
        mip = self._mip()
        if mip is None:
            return
        self._say("loading the package index…")

        def listed(entries: dict[str, Any]) -> None:
            self._pick(entries, root)

        def failed(exc: BaseException) -> None:
            self.bridge.report("MicroPython packages: the package index", exc)
            self._ask_spec(root)  # a github: / URL spec does not need the index

        self.bridge._submit(mip.index_entries(), "package index", listed, failed)

    def _pick(self, entries: dict[str, Any], root: Path) -> None:
        from untitled3000.ui.palette import QuickItem

        items = [
            QuickItem(
                "Other source…",
                "",
                OTHER_SOURCE,
                detail="github:org/repo, gitlab:…, codeberg:… or an https:// link",
            )
        ]
        items += [
            QuickItem(e.name, e.version, e.name, detail=e.description or e.path)
            for e in sorted(entries.values(), key=lambda e: e.name)
        ]

        def chosen(it: Any) -> None:
            if it.payload == OTHER_SOURCE:
                self._ask_spec(root)
            else:
                self._install(str(it.payload), root)

        self._frame.quick_panel().show(
            items, chosen, placeholder="Install a micropython-lib package (mip)…"
        )

    def _ask_spec(self, root: Path) -> None:
        spec = dialogs.ask_text(
            self._frame,
            "Package: name, name@version, github:org/repo[/path][@ref], gitlab:… , "
            "codeberg:… or an https:// link to a package.json / .py / .mpy",
        )
        if spec:
            self._install(spec, root)

    def _install(self, spec: str, root: Path) -> None:
        mpy = self._board_mpy()
        self._say(f"installing {spec}…")

        def make(mip: Mip, sync_root: Path, target: str) -> Any:
            return mip.install(
                spec,
                root=root,
                sync_root=sync_root,
                mpy=mpy,
                progress=self._progress,
                target=target,
            )

        def done(res: InstallResult) -> None:
            self._report_install(spec, res, mpy)

        self._run(f"install {spec}", make, done, root)

    def _report_install(self, spec: str, res: InstallResult, mpy: int | None) -> None:
        names = ", ".join(f"{r.name} {r.version}".strip() for r in res.records)
        n = len(res.written) + len(res.unchanged)
        msg = f"installed {names} ({n} file{'s' if n != 1 else ''} in lib/). "
        msg += "Run MicroPython: Sync Project to the Board to upload."
        notes: list[str] = []
        if mpy is None and self.bridge.connected:
            notes.append("the board reports no .mpy bytecode version: plain .py files were chosen")
        elif mpy is None:
            notes.append("no board was connected: plain .py files were chosen")
        if res.kept:
            notes.append("kept (changed or shared): " + ", ".join(f"lib/{p}" for p in res.kept))
        if res.removed:
            notes.append("removed old files: " + ", ".join(f"lib/{p}" for p in res.removed))
        self._say(msg)
        if notes:
            dialogs.show_text(
                self._frame,
                "MicroPython packages",
                f"Installed {names} for '{spec}'.\n\n" + "\n".join(f"- {n}" for n in notes),
            )

    # ------------------------------------------------------------------ remove

    def remove(self) -> None:
        root = self._root()
        mip = self._mip()
        if root is None or mip is None:
            return

        def listed(statuses: list[Any], lib: Path) -> None:
            from untitled3000.ui.palette import QuickItem

            if not statuses:
                self._say("no packages are recorded in this project")
                return
            items = [
                QuickItem(
                    s.record.name,
                    s.record.version,
                    s.record.name,
                    detail=f"{len(s.record.files)} files · {s.record.source}",
                )
                for s in statuses
            ]
            self._frame.quick_panel().show(
                items,
                lambda it: self._remove(str(it.payload), root),
                placeholder="Remove an installed package…",
            )

        self._statuses(mip, root, listed)

    def _remove(self, name: str, root: Path) -> None:
        if not dialogs.confirm(
            self._frame,
            f"Remove {name} from lib/? Its unchanged files are deleted; files you changed "
            "stay. Nothing on the board changes until the next sync (with "
            "sync_delete_remote on, the sync also deletes them there).",
            action="Remove",
        ):
            return

        def make(mip: Mip, sync_root: Path, target: str) -> Any:
            return mip.remove([name], root=root, sync_root=sync_root, target=target)

        def done(res: Any) -> None:
            self._say(f"removed {name} ({len(res.removed)} files)")
            if res.kept:
                dialogs.show_text(
                    self._frame,
                    "MicroPython packages",
                    f"{name} was removed from the project's package list.\n\n"
                    "These files stay in lib/ (changed since the install, or used by another "
                    "package):\n" + "\n".join(f"  lib/{p}" for p in res.kept),
                )

        self._run(f"remove {name}", make, done, root)

    # ------------------------------------------------------------------ restore

    def restore(self) -> None:
        root = self._root()
        mip = self._mip()
        if root is None or mip is None:
            return
        trusted = bool(self.bridge.app.trust.is_trusted(root))

        def listed(statuses: list[Any], lib: Path) -> None:
            if not statuses:
                self._say("no packages are recorded in this project")
                return
            sources = sorted({s.record.source for s in statuses})
            if not trusted:
                ok = dialogs.confirm(
                    self._frame,
                    "This project folder is not trusted. Restoring writes into "
                    f"{lib}\nand downloads the recorded packages from:\n\n"
                    + "\n".join(f"  {s}" for s in sources)
                    + "\n\nDownload them?",
                    action="Download",
                )
                if not ok:
                    return
            self._restore(root)

        self._statuses(mip, root, listed)

    def _restore(self, root: Path) -> None:
        self._say("restoring the recorded packages…")

        def make(mip: Mip, sync_root: Path, target: str) -> Any:
            return mip.restore(
                root=root,
                sync_root=sync_root,
                progress=self._progress,
                target=target,
            )

        def done(res: InstallResult) -> None:
            self._say(
                f"restored: {len(res.written)} file{'s' if len(res.written) != 1 else ''} "
                f"written, {len(res.unchanged)} already in place. "
                "Run MicroPython: Sync Project to the Board to upload."
            )

        self._run("restore", make, done, root)

    # ------------------------------------------------------------------ list

    def show_list(self) -> None:
        root = self._root()
        mip = self._mip()
        if root is None or mip is None:
            return

        label = self.bridge.target_label()  # the target the list was asked for

        label = self.bridge.target_label()  # the target the list was asked for

        def listed(statuses: list[Any], lib: Path) -> None:
            if not statuses:
                text = "No packages are recorded in this project's .untitled/project.json."
                if label:
                    text = f"No packages are recorded for target {label}."
            else:
                lines: list[str] = []
                for s in statuses:
                    r = s.record
                    state = "ok"
                    if s.missing or s.modified:
                        state = f"{len(s.missing)} missing, {len(s.modified)} changed"
                    lines.append(f"{r.name} {r.version}  ({len(r.files)} files, {state})")
                    lines.append(f"    {r.source}")
                    lines += [f"    missing: lib/{p}" for p in s.missing]
                    lines += [f"    changed: lib/{p}" for p in s.modified]
                text = "\n".join(lines)
            dialogs.show_text(
                self._frame,
                f"MicroPython packages ({label})" if label else "MicroPython packages",
                text,
            )

        self._statuses(mip, root, listed)
