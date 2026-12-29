"""Flash budget of a sync (pure, wx-free): how full the board's file system is after the
plan is applied, and the text of the Board Info dialog.

The estimate rounds every file up to the file-system block (``BoardFacts.fs_block``; unknown
= :data:`DEFAULT_BLOCK`, shown as "about"), adds one block per directory the plan creates
and follows the order the sync works in: uploads (a file is written beside the old one and
renamed over it, so the peak is the old and new copy together), then the deletes.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from untitled3000.core.mpy_probe import BoardFacts
from untitled3000.core.paths import human_size

DEFAULT_BLOCK = 4096


@dataclass(frozen=True, slots=True)
class FlashFacts:
    """What the board said about its file system (bytes)."""

    total: int
    free: int
    block: int | None = None  # None = not reported: DEFAULT_BLOCK, "about"

    @property
    def used(self) -> int:
        return max(0, self.total - self.free)


def flash_facts(facts: BoardFacts | None) -> FlashFacts | None:
    """``FlashFacts`` from a probe answer; ``None`` when the board did not report its size."""
    if facts is None or not facts.fs_total or facts.fs_free is None:
        return None
    if facts.fs_total <= 0 or facts.fs_free < 0:
        return None
    block = facts.fs_block if facts.fs_block and facts.fs_block > 0 else None
    return FlashFacts(facts.fs_total, min(facts.fs_free, facts.fs_total), block)


@dataclass(frozen=True, slots=True)
class FlashEstimate:
    used_before: int
    used_after: int
    peak: int  # highest use while the sync runs (old and new copy of a replaced file)
    total: int
    added: int  # rounded bytes of new files
    replaced: int  # rounded bytes written over changed files (the new size)
    freed: int  # rounded bytes of removed and replaced old files
    block: int
    approximate: bool  # the block size was a guess

    @property
    def fits(self) -> bool:
        return self.peak <= self.total

    @property
    def over_by(self) -> int:
        return max(0, self.peak - self.total)

    def line(self) -> str:
        """``after sync: 1.31 MB of 1.41 MB used`` (``about`` when the block size is a guess)."""
        about = "about " if self.approximate else ""
        return (
            f"after sync: {about}{human_size(self.used_after, binary=True)} of "
            f"{human_size(self.total, binary=True)} used"
        )

    def warning(self) -> str | None:
        if self.fits:
            return None
        return (
            f"The board's file system is too small for this sync: it needs "
            f"{human_size(self.peak, binary=True)} while copying, the board has "
            f"{human_size(self.total, binary=True)}."
        )


def round_up(size: int, block: int) -> int:
    """``size`` rounded up to whole blocks (an empty file still takes a block)."""
    if block <= 0:
        return max(0, size)
    return max(1, -(-max(0, size) // block)) * block


def estimate_flash(
    uploads: Iterable[tuple[int, int | None]],
    deletes: Iterable[int],
    *,
    new_dirs: int,
    board: FlashFacts,
) -> FlashEstimate:
    """``uploads``: ``(new size, old size on the board or None)`` in upload order;
    ``deletes``: sizes of the board files that are removed; ``new_dirs``: directories created."""
    block = board.block or DEFAULT_BLOCK
    running = board.used + new_dirs * block
    peak = running
    added = replaced = freed = 0
    for new, old in uploads:
        new_r = round_up(new, block)
        peak = max(peak, running + new_r)
        running += new_r
        if old is None:
            added += new_r
        else:
            old_r = round_up(old, block)
            running -= old_r
            replaced += new_r
            freed += old_r
    for size in deletes:
        d = round_up(size, block)
        running -= d
        freed += d
    return FlashEstimate(
        used_before=board.used,
        used_after=max(0, running),
        peak=peak,
        total=board.total,
        added=added,
        replaced=replaced,
        freed=freed,
        block=block,
        approximate=board.block is None,
    )


# -- Board Info ---------------------------------------------------------------------------


def _mb(n: int | None) -> str:
    return "unknown" if n is None else human_size(n, binary=True)


def describe_board(facts: BoardFacts) -> str:
    """The lines of the Board Info dialog (every missing fact says ``unknown``)."""
    fw = facts.version_str or "unknown"
    lines = [f"Firmware: MicroPython {fw}"]
    if facts.build:
        lines.append(f"Build: {facts.build}")
    lines.append(f"Machine: {facts.machine or 'unknown'}")
    if facts.platform:
        lines.append(f"Port: {facts.platform}")
    if facts.mem_free is not None and facts.mem_alloc is not None:
        lines.append(f"RAM: {_mb(facts.mem_free)} free of {_mb(facts.mem_free + facts.mem_alloc)}")
    else:
        lines.append(f"RAM: {_mb(facts.mem_free)} free")
    if facts.fs_total is not None and facts.fs_free is not None:
        used = max(0, facts.fs_total - facts.fs_free)
        lines.append(
            f"Flash: {_mb(facts.fs_free)} free of {_mb(facts.fs_total)} ({_mb(used)} used)"
        )
    else:
        lines.append("Flash: unknown")
    if facts.freq is not None:
        lines.append(f"CPU frequency: {facts.freq / 1_000_000:g} MHz")
    else:
        lines.append("CPU frequency: unknown")
    if facts.mpy_version is not None:
        sub = f".{facts.mpy_sub}" if facts.mpy_sub is not None else ""
        arch = facts.arch or "no native code"
        lines.append(f".mpy format: {facts.mpy_version}{sub} ({arch})")
    else:
        lines.append(".mpy format: unknown")
    return "\n".join(lines)
