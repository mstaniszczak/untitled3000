"""Does a diff's new side show the file as it is **now**? (no wx)

Coverage data and diagnostics speak about line numbers of the current file. A diff may show
another text: a commit, an old turn of the agent, staged content, a pull request, a tab's
unsaved buffer. Marks by number would then sit on the wrong lines, so a provider asks first
and stays silent on False (``docs/dev/review-assist.md``):

* :func:`new_side_is_file` — the new side is what ``facts.worktree`` holds on disk now;
* :func:`new_side_is_text` — the new side is a text the caller has (an open tab's buffer,
  taken on the GUI thread).

Both compare whole texts, line endings and a byte order mark aside, and say False whenever
they are not sure. True holds for the moment of the call: the diff tab loads a new document
(and runs the providers again) when the file changes.
"""

from __future__ import annotations

import asyncio
import stat
from pathlib import Path

from untitled3000.core.review.annotations import DiffFacts

#: bytes of the file / characters of a text: anything bigger is not compared (False)
MAX_SIZE = 10_000_000

_BOM = "\ufeff"


def _normal(text: str) -> str:
    return text.removeprefix(_BOM).replace("\r\n", "\n").replace("\r", "\n")


def _new_side(facts: DiffFacts) -> str | None:
    """The new side's text (normalised) when the document's line numbers are that text's;
    None: no new side (a deleted file), an empty one (no lines), or not sure."""
    text = facts.new_text
    if not text or len(text) > MAX_SIZE or not facts.complete:
        return None
    text = _normal(text)
    lines = text.split("\n")
    # the hunks are git's (or a forge's) and the text was read on its own: a file that
    # changed in between has hunks with the numbers of another text
    for h in facts.hunks:
        for n, row in zip(h.added_at, h.added, strict=True):
            if n > len(lines) or lines[n - 1] != row.removeprefix(_BOM):
                return None
    return text


def _read(path: Path, encoding: str) -> str | None:
    """The file's text, None: not a regular file, too big, not readable, not ``encoding``."""
    try:
        if not stat.S_ISREG(path.stat().st_mode):  # before open(): a pipe would block it
            return None
        with open(path, "rb") as f:
            data = f.read(MAX_SIZE + 1)
        # strict: what the diff shows as U+FFFD may be anything
        return data.decode(encoding) if len(data) <= MAX_SIZE else None
    except OSError, ValueError, LookupError:
        return None


def new_side_is_text(facts: DiffFacts, text: str) -> bool:
    """The new side of the diff is ``text`` — e.g. the buffer of the file's open tab, which the
    caller took on the GUI thread. CPU work on big files: ``asyncio.to_thread`` in a
    provider."""
    if len(text) > MAX_SIZE:
        return False
    new = _new_side(facts)
    return new is not None and new == _normal(text)


async def new_side_is_file(facts: DiffFacts) -> bool:
    """The new side of the diff is what the file on disk (``facts.worktree``) holds now, read
    with the diff's encoding. False: a deleted file, no file, anything unsure. Reads and
    compares in a thread."""
    path = facts.worktree
    if path is None or not facts.new_text:
        return False

    def same() -> bool:
        text = _read(path, facts.encoding)
        return text is not None and new_side_is_text(facts, text)

    return await asyncio.to_thread(same)
