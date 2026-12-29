"""The editor's implementation of ``untitled3000.api`` (one :class:`PluginRuntime` per
active plugin; views and windows are thin wrappers made on demand).

Every call *into* plugin code (commands, event handlers, quick panel / open_file callbacks,
``run_async`` results) goes through :meth:`PluginRuntime.guard`: an exception is written
to the Plugins log and reported once in the status bar — it never reaches the editor.

Positions: the API speaks *character* offsets, Scintilla UTF-8 *byte* offsets; the
conversion uses ``PositionRelative`` / ``CountCharacters`` (linear in the offset — fine
for v1, wxPython has no line character index).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from untitled3000.ui.plugins.wx_context import _Commands as _Commands
from untitled3000.ui.plugins.wx_context import _contained as _contained
from untitled3000.ui.plugins.wx_context import _Events as _Events
from untitled3000.ui.plugins.wx_context import _Logger as _Logger
from untitled3000.ui.plugins.wx_context import _no_exit as _no_exit
from untitled3000.ui.plugins.wx_context import _Settings as _Settings
from untitled3000.ui.plugins.wx_context import _Task as _Task
from untitled3000.ui.plugins.wx_fields import _StatusField as _StatusField
from untitled3000.ui.plugins.wx_fields import _TextInputHook as _TextInputHook
from untitled3000.ui.plugins.wx_positions import _int as _int
from untitled3000.ui.plugins.wx_positions import _region as _region
from untitled3000.ui.plugins.wx_positions import to_byte as to_byte
from untitled3000.ui.plugins.wx_positions import to_bytes as to_bytes
from untitled3000.ui.plugins.wx_positions import to_char as to_char
from untitled3000.ui.plugins.wx_positions import to_chars as to_chars
from untitled3000.ui.plugins.wx_runtime import _FIELD_NAME as _FIELD_NAME
from untitled3000.ui.plugins.wx_runtime import DEFAULT_HIGHLIGHT as DEFAULT_HIGHLIGHT
from untitled3000.ui.plugins.wx_runtime import PluginRuntime as PluginRuntime
from untitled3000.ui.plugins.wx_view import CARET_INS_MASK as CARET_INS_MASK
from untitled3000.ui.plugins.wx_view import WxView as WxView
from untitled3000.ui.plugins.wx_view import _document as _document
from untitled3000.ui.plugins.wx_view import _place_of as _place_of
from untitled3000.ui.plugins.wx_view import widget_of as widget_of
from untitled3000.ui.plugins.wx_window import WxWindow as WxWindow
from untitled3000.ui.plugins.wx_window import frame_of as frame_of

if TYPE_CHECKING:
    pass
