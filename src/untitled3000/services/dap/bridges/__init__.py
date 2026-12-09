"""Debug adapters the editor ships itself: small programs that speak DAP with the editor's
client on stdin / stdout and a debugger's own protocol on the other side.

* :mod:`~untitled3000.services.dap.bridges.php` — Xdebug (DBGp over TCP), PHP;
* :mod:`~untitled3000.services.dap.bridges.node` — the V8 inspector (Chrome DevTools
  Protocol over a WebSocket), Node.js.

Each runs as its own process, ``<editor python> -m untitled3000.services.dap.bridges.<name>``
(an installed build answers that itself: ``untitled3000.__main__.FROZEN_PYTHON_MODULES``),
started by its :class:`~untitled3000.services.dap.adapters.DebugAdapter` in
:mod:`untitled3000.services.dap.web`. :mod:`.server` is what they share: the DAP side.
Nothing here imports wx or the editor's UI.
"""
