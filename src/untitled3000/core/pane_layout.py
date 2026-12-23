"""AUI perspective strings (pane layouts) — pick out and put back single panes. No wx.

``wx.aui.AuiManager.SavePerspective()`` writes ``layout2|name=files;caption=Files;…|
name=outline;…|dock_size(4,0,0)=262|``: a header, one part per pane, then the dock sizes.
``|`` and ``;`` inside values are escaped with a backslash.

Panes that come and go while the window lives (a plugin's web pane: created when the plugin
runs, removed when it stops) are missing from the perspective saved meanwhile, so their
place would be forgotten. ``ui/panes.py`` keeps their parts (:func:`pane_parts`) while they
are absent and puts them back into every saved perspective (:func:`with_parts`).
"""

from __future__ import annotations

from collections.abc import Mapping

HIDDEN = 1 << 1  # wxAuiPaneInfo's optionHidden bit of a part's ``state=``


def split_parts(text: str, sep: str = "|") -> list[str]:
    """``text`` split at every ``sep`` that is not escaped (escapes stay as they are)."""
    parts: list[str] = []
    cur: list[str] = []
    escaped = False
    for ch in text:
        if escaped:
            cur.append(ch)
            escaped = False
        elif ch == "\\":
            cur.append(ch)
            escaped = True
        elif ch == sep:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def part_name(part: str) -> str | None:
    """The pane name of a pane part (``name=files;…`` → ``files``), else None."""
    if not part.startswith("name="):
        return None
    out: list[str] = []
    escaped = False
    for ch in part[5:]:
        if escaped:
            out.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ";":
            break
        else:
            out.append(ch)
    return "".join(out)


def part_shown(part: str) -> bool | None:
    """Whether a pane part shows its pane: its ``state=`` bit field without the hidden flag
    (None: no readable ``state``). How a pane absent while a layout was loaded (a plugin's
    pane before the plugin runs) is known to be shown in it."""
    for field in split_parts(part, ";"):
        key, eq, value = field.partition("=")
        if eq and key == "state":
            try:
                return not int(value) & HIDDEN
            except ValueError:
                return None
    return None


def pane_parts(text: str) -> dict[str, str]:
    """Every pane part of a perspective by pane name (the last one wins)."""
    out: dict[str, str] = {}
    for part in split_parts(text):
        name = part_name(part)
        if name:
            out[name] = part
    return out


def with_parts(text: str, parts: Mapping[str, str]) -> str:
    """``text`` plus the pane parts of ``parts`` whose pane it does not contain, inserted
    after its last pane part (before the dock sizes). An empty ``text`` stays empty."""
    if not text or not parts:
        return text
    items = split_parts(text)
    present = {part_name(p) for p in items}
    extra = [p for name, p in parts.items() if name not in present and part_name(p) == name]
    if not extra:
        return text
    last = max((i for i, p in enumerate(items) if part_name(p)), default=0)
    return "|".join(items[: last + 1] + extra + items[last + 1 :])


# -- a plugin pane's first width (API 1.10.0) ---------------------------------------------------
MIN_PANE_WIDTH = 120  # DIP: the narrowest first width a plugin can ask for
MAX_PANE_WIDTH = 1200  # DIP: the widest
MIN_PANE_CAP = 60  # DIP: the half-window cap never goes below the pane's minimum size
PLUGIN_COLUMN_LAYER = 2  # AUI layer of a pane that asked for a width: its own column, outside
# the Files / minimap column (layer 0) and the debugger's panes (layer 1)


def check_pane_width(value: object) -> int | None:
    """The width (DIP) a plugin asked for its pane, clamped to ``MIN_PANE_WIDTH`` ..
    ``MAX_PANE_WIDTH``; ``None`` stays ``None`` (no request). ``TypeError`` for a non-integer
    (``bool`` included), ``ValueError`` for a width of zero or less."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"width must be a whole number of DIPs, not {value!r}")
    if value <= 0:
        raise ValueError(f"width must be positive, not {value!r}")
    return max(MIN_PANE_WIDTH, min(MAX_PANE_WIDTH, value))


def first_width(dock: str, width: int | None, window_width: int | None = None) -> int | None:
    """The width (DIP) a pane docked at ``dock`` is first shown with, or ``None`` (the default
    size: shares the column's width). Only a ``"right"`` pane gets a column of its own; a
    ``"left"`` pane (beside the Files tree) and a ``"bottom"`` one ignore ``width``. With
    ``window_width`` (the window's client width, DIP) it is at most half of it."""
    if width is None or dock != "right":
        return None
    if window_width is not None:
        width = min(width, max(MIN_PANE_CAP, window_width // 2))
    return width
