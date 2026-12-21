"""Badges for symbol / completion kinds (``core.symbols.kind_label`` keys): a letter and a
colour, drawn as text in lists and as small bitmaps in tree controls."""

from __future__ import annotations

import wx

from untitled3000.ui.fonts import mono_face

KINDS: dict[str, tuple[str, str]] = {
    "function": ("ƒ", "#b180d7"),
    "method": ("m", "#b180d7"),
    "constructor": ("c", "#b180d7"),
    "class": ("C", "#ee9d28"),
    "interface": ("I", "#75beff"),
    "struct": ("S", "#ee9d28"),
    "module": ("M", "#c8c8c8"),
    "namespace": ("N", "#c8c8c8"),
    "package": ("P", "#c8c8c8"),
    "property": ("p", "#75beff"),
    "field": ("f", "#75beff"),
    "variable": ("v", "#75beff"),
    "constant": ("K", "#4fc1ff"),
    "enum": ("E", "#ee9d28"),
    "enum_member": ("e", "#75beff"),
    "keyword": ("k", "#c586c0"),
    "snippet": ("s", "#8b8f97"),
    "text": ("t", "#8b8f97"),
    "file": ("F", "#c8c8c8"),
    "folder": ("D", "#c8c8c8"),
    "type_parameter": ("T", "#ee9d28"),
    "unit": ("u", "#8b8f97"),
    "value": ("=", "#8b8f97"),
    "color": ("#", "#8b8f97"),
    "reference": ("r", "#8b8f97"),
    "event": ("!", "#ee9d28"),
    "operator": ("o", "#8b8f97"),
    "string": ('"', "#ce9178"),
    "number": ("1", "#b5cea8"),
    "boolean": ("b", "#569cd6"),
    "array": ("[", "#8b8f97"),
    "object": ("{", "#8b8f97"),
    "key": ("k", "#75beff"),
    "null": ("∅", "#8b8f97"),
}
UNKNOWN = ("·", "#8b8f97")
# dot in the badge's corner for a member's visibility (``Symbol.visibility``), like the
# lock icons of JetBrains' Structure view: green public, amber protected, red private
VISIBILITY_COLOURS: dict[str, str] = {
    "public": "#5fb95f",
    "protected": "#e5b04a",
    "private": "#e06c75",
}


def badge(kind: str) -> tuple[str, str]:
    return KINDS.get(kind, UNKNOWN)


class KindImages:
    """``wx.ImageList`` with one badge bitmap per kind (for ``wx.TreeCtrl``)."""

    def __init__(self, size: int = 16, background: str = "#1e1f22") -> None:
        self.size = size
        self.background = background
        self.list = wx.ImageList(size, size)
        items = [*KINDS.items(), ("", UNKNOWN)]
        # one strip, one MemoryDC: ~1 ms instead of ~60-80 ms for a DC per badge (the
        # Outline pane builds this on the startup path); ImageList.Add splits the strip
        strip = wx.Bitmap(size * len(items), size)
        dc = wx.MemoryDC(strip)
        dc.SetBackground(wx.Brush(wx.Colour(background)))
        dc.Clear()
        dc.SetFont(wx.Font(wx.FontInfo(8).FaceName(mono_face()).Bold()))
        for i, (_kind, (letter, col)) in enumerate(items):
            dc.SetTextForeground(wx.Colour(col))
            w, h = dc.GetTextExtent(letter)
            dc.DrawText(letter, i * size + (size - w) // 2, (size - h) // 2)
        dc.SelectObject(wx.NullBitmap)
        first = self.list.Add(strip)
        if self.list.GetImageCount() != len(items):  # pragma: no cover - not split: one by one
            self.list.RemoveAll()
            first = 0
            for i in range(len(items)):
                self.list.Add(strip.GetSubBitmap(wx.Rect(i * size, 0, size, size)))
        self._index: dict[str, int] = {kind: first + i for i, (kind, _) in enumerate(items)}

    def index(self, kind: str, visibility: str = "") -> int:
        """Image of ``kind``; with a known ``visibility`` the badge gets a coloured dot in
        its corner (drawn the first time it is asked for)."""
        base = self._index.get(kind, self._index[""])
        dot = VISIBILITY_COLOURS.get(visibility)
        if dot is None:
            return base
        key = f"{kind if kind in self._index else ''}:{visibility}"
        found = self._index.get(key)
        if found is None:
            found = self._index[key] = self.list.Add(self._with_dot(kind, dot))
        return found

    def _with_dot(self, kind: str, dot: str) -> wx.Bitmap:
        size = self.size
        letter, col = badge(kind)
        bmp = wx.Bitmap(size, size)
        dc = wx.MemoryDC(bmp)
        dc.SetBackground(wx.Brush(wx.Colour(self.background)))
        dc.Clear()
        dc.SetFont(wx.Font(wx.FontInfo(8).FaceName(mono_face()).Bold()))
        dc.SetTextForeground(wx.Colour(col))
        w, h = dc.GetTextExtent(letter)
        dc.DrawText(letter, (size - w) // 2 - 2, (size - h) // 2 - 1)  # room for the dot
        r = max(2, size // 6)
        dc.SetPen(wx.Pen(wx.Colour(self.background), 1))
        dc.SetBrush(wx.Brush(wx.Colour(dot)))
        dc.DrawCircle(size - r - 1, size - r - 1, r)
        dc.SelectObject(wx.NullBitmap)
        return bmp
