"""Offering language packs (plugin API 1.8.0): the bar above a file no installed language
handles, the command that finds a pack for the active file, the dependencies of a pack and
the call the editor's own upgrade paths use (:meth:`PackOffers.offer_named`).

The rules (what is offered when) are pure and live in ``core/pack_offer.py``; the list of
known packs in ``core/pack_catalogue.py``. Installing goes through the plugin manager — the
same code as *Plugins: Install from URL* (permissions, code check, trust) — after a
confirmation naming the source. ``docs/dev/language-packs.md#offering-a-pack``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from untitled3000.core import pack_offer
from untitled3000.core.pack_catalogue import Catalogue, CataloguePack, shipped_catalogue
from untitled3000.core.pack_offer import PackOffer
from untitled3000.core.plugin_source import SpecError, parse_spec

if TYPE_CHECKING:
    from untitled3000.ui.editor.view import EditorView
    from untitled3000.ui.main_frame import MainFrame
    from untitled3000.ui.plugins.host import PluginHost
    from untitled3000.ui.plugins.records import PluginRecord

log = logging.getLogger(__name__)


class PackOffers:
    def __init__(self, host: PluginHost, catalogue: Catalogue | None = None) -> None:
        self.host = host
        self._catalogue = catalogue
        self.offered: set[str] = set()  # targets offered in this session
        self._pending: set[str] = set()  # targets whose offer waits for a look at launch.json

    # -- data ------------------------------------------------------------------------------
    @property
    def catalogue(self) -> Catalogue:
        return self._catalogue if self._catalogue is not None else shipped_catalogue()

    def installed(self) -> set[str]:
        """Names of the plugins that are installed (enabled or not) or built in."""
        return {*self.host.records, *(p.name for p in self.host.store)}

    def available(self) -> list[CataloguePack]:
        """The catalogue's packs that are not installed (the manager's list)."""
        return self.catalogue.not_installed(self.installed())

    def ignored(self) -> list[str]:
        return pack_offer.read_ignored(self.host.app.state.misc)

    # -- the offer for a file ----------------------------------------------------------------
    def consider(self, view: EditorView, first_line: str = "") -> None:
        """A file was opened: offer a pack if the rules say so. ``first_line`` is the file's
        first line as the opening code read it (used only when some pack matches by ``#!``).
        Cheap on the common path: a file with a syntax returns at once; otherwise the
        catalogue is matched before anything else is looked up."""
        path = view.buffer.path
        if path is None or view.buffer.syntax != pack_offer.PLAIN:
            return
        app = self.host.app
        if not bool(app.settings.get(pack_offer.SETTING, True)):
            return
        offer = pack_offer.decide(
            self.catalogue,
            path,
            first_line if self.catalogue.uses_shebangs else None,
            view.buffer.syntax,
            self.installed,
            ignored=self.ignored(),
            offered=self.offered | self._pending,
        )
        if offer is None:
            return
        from untitled3000.core import cpp_upgrade

        if offer.pack.name == cpp_upgrade.PACK:
            self._offer_cpp(view, offer)
        else:
            self.show(view, offer)

    def _offer_cpp(self, view: EditorView, offer: PackOffer) -> None:
        """The C / C++ upgrade path (0.10.0, ``core/cpp_upgrade.py``): the offer says "C / C++
        support is a plugin now" when the user had C / C++ configured, in the user settings or
        the ``project.json`` of the window's own project (checked here), or in that project's
        launch.json (read in a worker first)."""
        from untitled3000.core import cpp_upgrade

        page = getattr(view, "page", None)
        frame = getattr(page, "frame", None)
        root = getattr(frame, "project_root", None)
        layers: list[Any] = [self.host.app.settings.layer("user")]
        opener = getattr(frame, "opener", None)
        own = opener.layer_of(root) if opener is not None and root is not None else None
        if own is not None and own.data is not None:
            layers.append(own.data)  # this window's project, not the app-wide project layer
        if cpp_upgrade.settings_use_cpp(layers):
            self.show(view, offer, message=cpp_upgrade.MESSAGE)
            return
        if root is None:
            self.show(view, offer)
            return
        self._pending.add(offer.target)

        def looked(native: bool) -> None:
            self._pending.discard(offer.target)
            if not view or view.buffer.syntax != pack_offer.PLAIN:
                return  # closed, or the pack came in the meantime
            if offer.pack.name in self.installed() or offer.target in self.offered:
                return
            self.show(view, offer, message=cpp_upgrade.MESSAGE if native else None)

        self._in_background(lambda: cpp_upgrade.launch_file_uses_native(root), looked)

    def _in_background(self, fn: Callable[[], bool], done: Callable[[bool], None]) -> None:
        """``fn`` in a worker thread, ``done(result)`` on the GUI thread (False on an error)."""
        import asyncio

        from untitled3000.core.async_bridge import run_async

        async def work() -> bool:
            return await asyncio.get_running_loop().run_in_executor(None, fn)

        app = self.host.app
        run_async(
            app.runtime, app.dispatcher, work(), on_done=done, on_error=lambda _e: done(False)
        )

    def find_for(self, frame: MainFrame) -> None:
        """*Find a Language Pack for This File*: the offer for the active file, whatever its
        syntax and the "Never" list; says so when no known pack handles it."""
        view = frame.active_view()
        if view is None or view.buffer.path is None:
            frame.set_status_message("Open a file first")
            return
        offer = pack_offer.decide(
            self.catalogue,
            view.buffer.path,
            self._first_line(view),
            view.buffer.syntax,
            self.installed,
            forced=True,
        )
        if offer is None:
            frame.set_status_message(
                f"No language pack to install is known for {view.buffer.path.name}"
            )
            return
        self.show(view, offer, forced=True)

    def offer_named(self, frame: MainFrame, name: str, message: str | None = None) -> bool:
        """The same offer for the catalogue pack ``name`` (for the editor's own upgrade
        paths, e.g. "C++ support is a pack now"): the bar above the active file, or a
        confirmation when there is none. False: no such pack in the catalogue, or it is
        installed already."""
        pack = self.catalogue.get(name)
        if pack is None or name in self.installed():
            return False
        text = message or f"{pack.display_name} support is available as a plugin"
        view = frame.active_view()
        page = getattr(view, "page", None)
        actions: list[tuple[str, Callable[[], object]]] = [
            ("Install", lambda: self.install(frame, pack)),
            ("Not now", lambda: None),
        ]
        if page is None:
            if self._ask_install(frame, pack, text):
                self.install(frame, pack, confirmed=True)
            return True
        self._show_bar(page, text, actions)
        return True

    def show(
        self,
        view: EditorView,
        offer: PackOffer,
        *,
        forced: bool = False,
        message: str | None = None,
    ) -> None:
        """The bar above ``view``; ``message`` replaces the usual text (the upgrade path)."""
        page = getattr(view, "page", None)
        if page is None:
            return
        if page.IsShown():  # a background tab's bar does not use up the session's offer
            self.offered.add(offer.target)
        frame = page.frame
        pack = offer.pack
        actions: list[tuple[str, Callable[[], object]]] = [
            ("Install", lambda: self.install(frame, pack)),
            ("Not now", lambda: None),
        ]
        if not forced:
            actions.append((f"Never for {offer.label}", lambda: self.never(frame, offer)))
        self._show_bar(
            page,
            message or f"{pack.display_name} support is available as a plugin: {pack.description}",
            actions,
        )

    def _show_bar(
        self, page: Any, text: str, actions: list[tuple[str, Callable[[], object]]]
    ) -> None:
        def closing(fn: Callable[[], object]) -> Callable[[], None]:
            def run() -> None:
                page.hide_pack_offer()
                fn()

            return run

        page.show_pack_offer(text, [(label, closing(fn)) for label, fn in actions])

    def never(self, frame: MainFrame, offer: PackOffer) -> None:
        """Remember "Never" for the offer's target. It goes into the app state, which is
        written when a window closes (never from this click); a second editor instance does
        not own that state, so there it holds for this session only — the status bar says so."""
        app = self.host.app
        app.state.misc[pack_offer.STATE_KEY] = pack_offer.add_ignored(self.ignored(), offer.target)
        self._session_note(frame)

    def reset(self, frame: MainFrame | None = None) -> int:
        """Forget every "Never" and the offers of this session; returns how many "Never"s."""
        app = self.host.app
        n = len(self.ignored())
        app.state.misc.pop(pack_offer.STATE_KEY, None)
        self.offered.clear()
        if frame is not None:
            self._session_note(frame)
        return n

    def _session_note(self, frame: MainFrame) -> None:
        if getattr(self.host.app, "separate_instance", False):
            frame.set_status_message(
                "This answer holds for this session only (another editor window keeps the "
                "saved settings)"
            )

    @staticmethod
    def _first_line(view: EditorView) -> str:
        """The start of the file's first line (a bounded read: the line may be huge)."""
        from untitled3000.core.syntax import first_line_of

        end = min(view.GetLineEndPosition(0), 1024)
        return first_line_of(view.GetTextRangeRaw(0, end))

    # -- installing --------------------------------------------------------------------------
    def _ask_install(self, frame: MainFrame, pack: CataloguePack, text: str) -> bool:
        from untitled3000.ui import dialogs

        return dialogs.confirm(
            frame,
            f"{text}.\n\nInstall the plugin {pack.name} from\n{pack.url}\n\n"
            "Plugins run with the editor's full rights — install only code you trust.",
            action="Install",
        )

    def install(
        self,
        frame: MainFrame,
        pack: CataloguePack,
        then: Callable[[], None] | None = None,
        *,
        confirmed: bool = False,
        on_fail: Callable[[], None] | None = None,
    ) -> bool:
        """Confirm, then install ``pack`` the way *Install from URL* does; ``then`` after it
        is installed (or was already), ``on_fail`` when it is not (refused, failed). The open
        tabs are detected again by the host when the pack arrives."""
        if pack.name in self.installed():  # e.g. installed while a stale bar was shown
            frame.set_status_message(f"{pack.display_name} is already installed")
            if then is not None:
                then()
            return False
        if not confirmed and not self._ask_install(frame, pack, f"{pack.display_name} support"):
            if on_fail is not None:
                on_fail()
            return False
        try:
            spec = parse_spec(pack.url)
        except SpecError as e:
            frame.show_error(f"{pack.display_name}: {e}")
            if on_fail is not None:
                on_fail()
            return False
        started = self.host.manager.install(
            spec.url,
            ref=spec.ref,
            kind=spec.kind,
            subdir=spec.subdir,
            tag_prefix=spec.tag_prefix,
            then=(lambda _r: then()) if then is not None else None,
            on_fail=on_fail,
        )
        if not started and on_fail is not None:
            on_fail()
        return started

    # -- dependencies ------------------------------------------------------------------------
    def after_install(self, rec: PluginRecord) -> None:
        """A plugin was installed: offer the packs its manifest requires / recommends that are
        missing (required ones ticked, recommended unticked); never installs silently."""
        m = rec.manifest
        if m is None or not (m.requires_packs or m.recommends_packs):
            return
        have = self.installed()
        frame = self.host.app.active_window()
        cat = self.catalogue
        rows: list[tuple[CataloguePack, bool]] = []
        for names, required in ((m.requires_packs, True), (m.recommends_packs, False)):
            for n in names:
                if n in have:
                    continue
                pack = cat.get(n)
                if pack is None:
                    self.host.log.write(
                        rec.name,
                        "warning",
                        f"{'requires' if required else 'recommends'} the language pack "
                        f"{n!r}, which is not installed and not in the editor's list of "
                        "known packs: install it by hand (Plugins: Install from URL)",
                    )
                else:
                    rows.append((pack, required))
        if not rows:
            return
        if frame is None:  # no window to ask in: leave a trace in the plugins log
            for p, req in rows:
                self.host.log.write(
                    rec.name,
                    "warning",
                    f"{'requires' if req else 'recommends'} the language pack {p.name!r}, "
                    "which is not installed (no window to offer it in)",
                )
            return
        import wx

        from untitled3000.ui import dialogs

        labels = [
            f"{p.display_name} ({'required' if req else 'recommended'}) — {p.description}"
            for p, req in rows
        ]
        dlg = wx.MultiChoiceDialog(
            dialogs.owner(frame),
            f"{rec.title} works with these language packs. Tick the ones to install:",
            "Language packs",
            labels,
        )
        dlg.SetSelections([i for i, (_, req) in enumerate(rows) if req])
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
            chosen = [rows[i][0] for i in dlg.GetSelections()]
        finally:
            dlg.Destroy()
        self._install_chain(frame, chosen)

    def _install_chain(self, frame: MainFrame, packs: list[CataloguePack]) -> None:
        """Install ``packs`` one after the other; when one fails the rest is not started and
        the status bar and the log name every pack that was not installed."""
        if not packs:
            return
        first, rest = packs[0], packs[1:]

        def failed() -> None:
            names = ", ".join(p.name for p in packs)
            frame.set_status_message(f"Language packs not installed: {names}")
            for p in packs:
                self.host.log.write(p.name, "warning", "language pack was not installed")

        self.install(frame, first, then=lambda: self._install_chain(frame, rest), on_fail=failed)
