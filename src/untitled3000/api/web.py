"""Web views of a plugin (API 1.2.0): its own HTML / JS UI in a dockable pane or a modal
dialog. Re-exported by :mod:`untitled3000.api`; author guide: ``docs/dev/plugins.md``, "Web
views (API 1.2.0)".

The pages come from the plugin's ``web/`` folder only (served through the editor, ES
modules and ``fetch`` of local files work), with no network access. In the page the bridge
``window.u3k`` is always there::

    u3k.onMessage((msg) => render(msg));   // surface.post(msg) arrives here
    u3k.post({run: "select 1"});           // → surface.on_message(fn)
    u3k.setState({tab: 2});                // → surface.state (panes: kept in the session)
    u3k.close({ok: true});                 // dialogs: the result
    await u3k.postBlob("shot.png", blob);  // → surface.on_blob(fn) (API 1.3.0)

Messages are JSON values (dict / list / str / int / float / bool / None); binary data
larger than a message goes with ``u3k.postBlob``.
"""

from __future__ import annotations

import abc
import concurrent.futures
from collections.abc import Callable, Generator
from typing import Any, Literal

from untitled3000.api.host import Pending
from untitled3000.core.disposable import Disposable

__all__ = [
    "MAX_BLOB_BYTES",
    "MAX_MESSAGE_BYTES",
    "MAX_STATE_BYTES",
    "PanePlacement",
    "WebDialog",
    "WebSurface",
]

type PanePlacement = Literal["right", "left", "bottom"]

MAX_MESSAGE_BYTES = 4 * 1024 * 1024
"""The largest message a page may send (JSON text, UTF-8); bigger ones are dropped."""
MAX_STATE_BYTES = 512 * 1024
"""The largest state (:meth:`WebSurface.set_state` / ``u3k.setState``)."""
MAX_BLOB_BYTES = 64 * 1024 * 1024
"""The largest ``u3k.postBlob`` (bytes; API 1.3.0)."""


class WebSurface(abc.ABC):
    """A plugin page shown by the editor: a pane (:meth:`PluginContext.web_pane`) or a
    dialog (:meth:`Window.web_dialog`). Added in API 1.2.0.

    Every method is called on the GUI thread. Nothing fails when the page is not loaded
    yet (messages wait for it) or there is no web view engine at all (Linux without
    WebKitGTK, Windows without WebView2: the surface shows why, messages are dropped and
    logged once)."""

    @property
    @abc.abstractmethod
    def id(self) -> str:
        """``<plugin name>.<pane id>`` for a pane, ``<plugin name>.dialog.<n>`` for a
        dialog."""

    @abc.abstractmethod
    def post(self, message: Any) -> None:
        """Send a JSON value to the page's ``u3k.onMessage`` handlers. Before the page has
        loaded the messages wait (in order, the newest 1000); a pane shown in several windows
        gets it in each. ``TypeError``: not JSON data; ``ValueError``: larger than 64 MB as JSON."""

    @abc.abstractmethod
    def on_message(self, handler: Callable[[Any], None]) -> Disposable:
        """``handler(message)`` for every ``u3k.post(message)`` of the page (on the GUI
        thread; an exception goes to the Plugins log). Added to the plugin's subscriptions;
        ``dispose()`` removes the handler."""

    # -- API 1.3: blobs
    @abc.abstractmethod
    def on_blob(self, handler: Callable[[str, bytes], None]) -> Disposable:
        """``handler(name, data)`` for every ``u3k.postBlob(name, blob)`` of the page — binary
        data larger than a message can carry (a screenshot of a big 3D view, an exported
        file), up to :data:`MAX_BLOB_BYTES`. Added in API 1.3.0.

        * In the page: ``await u3k.postBlob(name, blob)`` — ``blob`` a ``Blob`` (a canvas's
          ``toBlob``, a ``File``), an ``ArrayBuffer`` or a typed array; ``name`` a str of 1
          to 256 characters, yours to choose (it tells blobs apart). The promise resolves
          once everything is sent and rejects for a bigger blob or a bad name.
        * The data travels in chunks over the page's bridge (no network, the page's CSP
          stays as it is); ``handler`` gets it whole, as ``bytes``, on the GUI thread —
          once per blob, after its last chunk. A blob that arrives broken (the page
          reloaded meanwhile) is dropped and noted in the Plugins log.
        * Added to the plugin's subscriptions; ``dispose()`` removes the handler."""

    @property
    @abc.abstractmethod
    def state(self) -> Any:
        """The page's saved state (``u3k.setState`` or :meth:`set_state`; None at first).
        A pane's state is kept in the window's session, so it survives a restart."""

    @abc.abstractmethod
    def set_state(self, state: Any) -> None:
        """Replace the state (a JSON value, at most :data:`MAX_STATE_BYTES`); the page sees
        it as ``u3k.state`` the next time it loads (:meth:`reload`, a restart)."""

    @abc.abstractmethod
    def reload(self) -> None:
        """Load the page again (e.g. after you changed its files)."""

    @abc.abstractmethod
    def focus(self) -> None:
        """Show the surface (a pane in the active window) and put the keyboard focus into
        the page."""

    @property
    @abc.abstractmethod
    def visible(self) -> bool:
        """On screen in some window: a pane that is shown (not closed, not hidden behind
        another tab of its dock, its window not minimised); a tab's preview that is shown
        in the selected tab of its group; a dialog until it closes. (Before API 1.3.0 a
        pane counted as visible in a minimised window, a preview while its tab was in the
        background.)"""

    @abc.abstractmethod
    def on_visible(self, handler: Callable[[bool], None]) -> Disposable:
        """``handler(visible)`` each time :attr:`visible` changes (on the GUI thread, once
        the change has settled — at most once per event-loop turn): stop pushing data to a
        page nobody sees and catch up when it is shown again. Added to the plugin's
        subscriptions; ``dispose()`` removes the handler. Added in API 1.3.0."""


class WebDialog(WebSurface, Pending[Any]):
    """A modal dialog with a plugin page (:meth:`Window.web_dialog`) — and the result the
    page ends it with. Added in API 1.2.0; a :class:`~untitled3000.api.Pending` since API
    1.11.0.

    Await it in a coroutine (``result = await dialog``, e.g. inside
    :meth:`PluginContext.run_async`), or get the result on the GUI thread with
    :meth:`then` (like every ``Pending``, ``fn`` runs soon after the call, never inside it,
    also when the dialog has closed already). The result is what the page passed to
    ``u3k.close(result)``; ``None`` when the user pressed Escape or closed the dialog, or the
    plugin stopped. Cancelling the awaiting task (a timeout, ``Task.cancel()``) leaves the
    dialog open for the user to close; cancelling :meth:`future` itself closes it with ``None``."""

    @property
    @abc.abstractmethod
    def done(self) -> bool:
        """The dialog has closed."""

    @abc.abstractmethod
    def result(self) -> Any:
        """The result; ``RuntimeError`` while the dialog is open."""

    @abc.abstractmethod
    def then(
        self, fn: Callable[[Any], None], on_error: Callable[[BaseException], None] | None = None
    ) -> None:
        """Call ``fn(result)`` on the GUI thread once the dialog has closed (soon after this
        call when it already has, never inside it). A dialog does not fail, so ``on_error``
        is only accepted for the sake of :class:`~untitled3000.api.Pending` (API 1.11.0). The
        delivery is unchanged: never inside this call, also for a closed dialog."""

    @abc.abstractmethod
    def close(self, result: Any = None) -> None:
        """Close the dialog from the plugin's side with ``result``."""

    @abc.abstractmethod
    def future(self) -> concurrent.futures.Future[Any]:
        """The result as a :class:`concurrent.futures.Future` (set on the GUI thread)."""

    def __await__(self) -> Generator[Any, None, Any]:
        import asyncio

        # shield: cancelling the awaiting task must not cancel the dialog's own future
        return asyncio.shield(asyncio.wrap_future(self.future())).__await__()
