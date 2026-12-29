"""Buffer metadata. Scintilla owns the text; this tracks everything else about a document."""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from untitled3000.core.textfile import TextFormat

_ids = itertools.count(1)
_untitled = itertools.count(1)


class TextSource(Protocol):
    """Read access to a buffer's text (implemented by the ui editor adapter)."""

    def get_text(self) -> str: ...

    def get_line_count(self) -> int: ...


@dataclass(eq=False)
class Buffer:
    path: Path | None = None
    fmt: TextFormat = field(default_factory=TextFormat)
    syntax: str = "plain"
    # the user picked the syntax (View: Set Syntax): never re-detected (restore, packs)
    syntax_chosen: bool = False
    mixed_eol: bool = False
    disk_mtime_ns: int | None = None
    disk_size: int | None = None
    # content hash of the loaded bytes while (disk_mtime_ns, disk_size) was too fresh to trust
    # (LoadedText.digest; coarse-mtime file systems), else None
    disk_digest: bytes | None = None
    # undecodable bytes were replaced by U+FFFD on load (LoadedText.lossy): saving asks
    # first; ``suggested_encodings`` decode the file without loss (best first)
    lossy: bool = False
    suggested_encodings: tuple[str, ...] = ()
    id: int = field(default_factory=lambda: next(_ids))
    # names the buffer's hot-exit files in the session (``b`` + a random UUID): unique across
    # processes — a per-process counter let two running editors overwrite each other's text
    session_id: str = field(default_factory=lambda: f"b{uuid.uuid4().hex}")
    untitled_index: int | None = None
    deleted_on_disk: bool = False  # the file vanished while open (text kept, save recreates it)
    conflict: bool = False  # changed on disk while the buffer had unsaved edits
    title: str | None = None  # tab title of an untitled buffer ("a.py (diff)"); hot exit keeps it
    # plugin name -> its JSON object for this tab (View.set_state, core/view_state.py); the
    # session keeps it, untitled tabs included
    plugin_state: dict[str, dict[str, Any]] = field(default_factory=dict)
    # a preview-only tab (Plugin API 1.3.0): the key of the preview provider that shows the
    # file; its text is never read into the editor and the tab is never saved
    preview_only: str | None = None
    # a transient report tab (generated text such as the Plugin API warnings): never in the
    # session, never offered for saving, never listed as unsaved; it is simply closed
    transient: bool = False

    def __post_init__(self) -> None:
        if self.path is None and self.untitled_index is None:
            self.untitled_index = next(_untitled)

    @property
    def is_untitled(self) -> bool:
        return self.path is None

    @property
    def display_name(self) -> str:
        if self.path is not None:
            return self.path.name
        return self.title or f"untitled-{self.untitled_index}"

    def mark_saved(self, path: Path, mtime_ns: int, size: int) -> None:
        self.path = path
        self.disk_mtime_ns = mtime_ns
        self.disk_size = size
        self.disk_digest = None
        self.lossy = False  # what is on disk now is what the editor shows
        self.suggested_encodings = ()
