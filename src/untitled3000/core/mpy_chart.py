"""The Live chart's data (docs/dev/micropython.md, "Live chart"): a parser for the numbers a
MicroPython program prints, and the capped sample buffer behind the chart. Pure, no ``wx``.

**What a line may be** (everything else is ignored: prompts, tracebacks, half lines, text):

* a REPL prompt (``>>> ``) in front of a line is skipped (the program's first line of output
  follows the prompt);
* only numbers separated by spaces, tabs, commas or ``;`` - columns, series ``1``, ``2`` ...
  (``12 3.5 -7``, ``1,2,3``, ``0.5;0.7``);
* ``name:value`` or ``name=value`` pairs (any number per line) - named series
  (``temp:21.5 hum=40``; spaces around the ``:`` / ``=`` are allowed: ``temp: 21.5``).

A comma always separates - there is no decimal comma (``1,5`` is two columns). Terminal
control sequences (``ESC [ ... K``) are removed before the line is read. Several separators in
a row count as one.

**The series set is stable**: a new name adds a series (up to :data:`MAX_SERIES`), a value
missing from a line leaves a gap (``NaN`` in the columns, ``null`` for the page).

**Cost**: :meth:`ChartBuffer.feed` is incremental (a line split across chunks is joined), keeps
at most ``max_points`` samples (oldest dropped) and never reads more than
:data:`MAX_FEED_CHARS` per call (the oldest text of a flood is dropped and counted in
``dropped``), so a board printing kHz lines cannot grow memory or freeze the window.
"""

from __future__ import annotations

import math
import re
import time
from bisect import bisect_left
from collections.abc import Callable
from typing import Any

DEFAULT_MAX_POINTS = 20_000
MIN_MAX_POINTS = 100
MAX_MAX_POINTS = 200_000
MAX_SERIES = 32
MAX_NAME = 32
MAX_LINE_CHARS = 2_000  # a longer line is not numbers worth charting
MAX_FEED_CHARS = 262_144  # text read per feed() call; the oldest of a flood is dropped
SPREAD_S = 0.25  # samples of one chunk are spread over at most this much time

MAX_ABS = 1e300  # a bigger value is treated as not finite (it would blank the axes)
_NUM = r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?"
_VALUE = rf"(?:{_NUM}|[+-]?(?:nan|inf|infinity))"  # nan / inf become a gap
_VALUE_RE = re.compile(_VALUE, re.ASCII | re.IGNORECASE)
_PAIR_RE = re.compile(
    rf"([A-Za-z_][\w.\-]{{0,{MAX_NAME - 1}}}):({_VALUE})", re.ASCII | re.IGNORECASE
)
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
_PAIR_SPACE_RE = re.compile(r"\s*([:=])\s*")
_SEP_RE = re.compile(r"[\s,;]+")
_PROMPT_RE = re.compile(r"^(?:(?:>>>|\.\.\.) )+")


def clamp_max_points(value: Any) -> int:
    """The ``micropython.chart_max_points`` setting, bounded (a bad value: the default)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_MAX_POINTS
    return max(MIN_MAX_POINTS, min(MAX_MAX_POINTS, value))


def parse_line(line: str) -> list[tuple[str, float]] | None:
    """The ``(series, value)`` pairs of one line (no line ending), or None when the line is
    not chart data. Columns are named ``"1"``, ``"2"`` ..."""
    if len(line) > MAX_LINE_CHARS:
        return None
    if "\x1b" in line:
        line = _ANSI_RE.sub("", line)
    line = _PROMPT_RE.sub("", line).strip(" \t\r\x00\x08,;")  # output after a REPL prompt
    if not line:
        return None
    tokens = _SEP_RE.split(line)
    if tokens and not tokens[-1]:
        tokens.pop()
    if not tokens or len(tokens) > MAX_SERIES:
        return None
    if all(_VALUE_RE.fullmatch(tok) for tok in tokens):
        out = [(str(i), _finite(tok)) for i, tok in enumerate(tokens, 1)]
        return out if any(v == v for _, v in out) else None
    if not (line[0].isascii() and (line[0].isalpha() or line[0] == "_")):
        return None
    tokens = _SEP_RE.split(_PAIR_SPACE_RE.sub(":", line.replace("=", ":")))
    if tokens and not tokens[-1]:
        tokens.pop()
    if not tokens or len(tokens) > MAX_SERIES:
        return None
    pairs: dict[str, float] = {}
    for tok in tokens:
        m = _PAIR_RE.fullmatch(tok)
        if m is None:
            return None
        pairs[m.group(1)] = _finite(m.group(2))
    return list(pairs.items()) if any(v == v for v in pairs.values()) else None


def _finite(text: str) -> float:
    try:
        v = float(text)
    except ValueError, OverflowError:
        return math.nan
    return v if math.isfinite(v) and abs(v) <= MAX_ABS else math.nan


class ChartBuffer:
    """Parser state + the capped samples. ``clock`` (seconds, monotonic) is injectable."""

    def __init__(
        self, max_points: int = DEFAULT_MAX_POINTS, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.max_points = clamp_max_points(max_points)
        self._clock = clock
        self.names: list[str] = []
        self._index: dict[str, int] = {}
        self._times: list[float] = []  # seconds since the first sample after clear()
        self._cols: list[list[float]] = []  # parallel to _times, one per series, NaN = gap
        self._start = 0  # samples before this index are dropped (trimmed lazily)
        self._carry = ""  # the unfinished last line
        self._skip_rest = False  # an over-long line: ignore until its end
        self._origin: float | None = None
        self._last_feed = 0.0  # clock time of the previous feed that made samples
        self._last_t = 0.0
        self.version = 0  # bumps with every change (the pane sends only when it changed)
        self.total = 0  # samples accepted since clear()
        self.dropped = 0  # characters dropped from floods

    # -- ingest -----------------------------------------------------------------------------
    def __len__(self) -> int:
        return len(self._times) - self._start

    def set_max_points(self, value: Any) -> None:
        new = clamp_max_points(value)
        if new != self.max_points:
            self.max_points = new
            self._trim()
            self.version += 1

    def clear(self) -> None:
        self.names.clear()
        self._index.clear()
        self._times.clear()
        self._cols.clear()
        self._start = 0
        self._carry = ""
        self._skip_rest = False
        self._origin = None
        self._last_t = 0.0
        self.total = 0
        self.dropped = 0
        self.version += 1

    def feed(self, text: str) -> int:
        """Read ``text`` (a chunk of the board's output, any split); returns the samples
        added."""
        if not text:
            return 0
        if len(text) > MAX_FEED_CHARS:
            self.dropped += len(text) - MAX_FEED_CHARS
            text = text[-MAX_FEED_CHARS:]
            self._carry = ""  # the cut text starts mid-line: its first line is garbage
            self._skip_rest = True
        text = self._carry + text
        parts = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self._carry = parts.pop()
        rows: list[list[tuple[str, float]]] = []
        for i, line in enumerate(parts):
            if i == 0 and self._skip_rest:
                continue  # the end of a line that was too long
            if not line:
                continue
            row = parse_line(line)
            if row is not None:
                rows.append(row)
        if parts:
            self._skip_rest = False
        if self._skip_rest or len(self._carry) > MAX_LINE_CHARS:
            self._carry = ""
            self._skip_rest = True
        if not rows:
            return 0
        now = self._clock()
        if self._origin is None:
            self._origin = now
            self._last_feed = now
        span = min(max(now - self._last_feed, 0.0), SPREAD_S)
        base = now - span - self._origin
        n = len(rows)
        for i, row in enumerate(rows, 1):
            self._add(max(base + span * i / n, self._last_t), row)
        self._last_feed = now
        self._trim()
        self.version += 1
        return n

    def _add(self, t: float, row: list[tuple[str, float]]) -> None:
        size = len(self._times)
        for name, _ in row:
            if name not in self._index and len(self.names) < MAX_SERIES:
                self._index[name] = len(self.names)
                self.names.append(name)
                self._cols.append([math.nan] * size)
        self._times.append(t)
        self._last_t = t
        for col in self._cols:
            col.append(math.nan)
        for name, value in row:
            idx = self._index.get(name)
            if idx is not None:
                self._cols[idx][-1] = value
        self.total += 1

    def _trim(self) -> None:
        over = len(self._times) - self._start - self.max_points
        if over > 0:
            self._start += over
        if self._start > max(self.max_points // 4, 1024):  # compact now and then
            del self._times[: self._start]
            for col in self._cols:
                del col[: self._start]
            self._start = 0

    # -- reading ----------------------------------------------------------------------------
    def _window(self, kind: str, value: float, end: int) -> int:
        """The first sample index of the window (``seconds`` = last N s, ``samples`` = last N,
        anything else = all)."""
        if kind == "samples" and value >= 1:
            return max(self._start, end - int(value))
        if kind == "seconds" and value > 0 and end > self._start:
            return bisect_left(self._times, self._times[end - 1] - value, self._start, end)
        return self._start

    def snapshot(
        self,
        kind: str = "all",
        value: float = 0,
        buckets: int = 800,
        until_total: int | None = None,
    ) -> dict[str, Any]:
        """The window prepared for drawing: ``{"names", "t", "lo", "hi", "count", "total"}``.
        ``t`` has one entry per bucket (the bucket's last time); ``lo[s]`` / ``hi[s]`` the
        minimum / maximum of series ``s`` in the bucket (``None`` = a gap). With no more
        samples than ``buckets`` every sample is its own bucket (``decimated`` False, ``hi`` is
        ``lo``). ``until_total``: ignore samples added after ``total`` was that (a paused
        chart keeps showing what it showed)."""
        end = len(self._times)
        if until_total is not None:
            end = max(self._start, end - max(0, self.total - until_total))
        first = self._window(kind, value, end)
        count = end - first
        buckets = max(1, min(int(buckets), 4000))
        times: list[float] = []
        lo: list[list[float | None]] = [[] for _ in self.names]
        hi: list[list[float | None]] = [[] for _ in self.names]
        if count <= buckets:
            times = self._times[first:end]
            for s, col in enumerate(self._cols):
                vals = [None if v != v else v for v in col[first:end]]
                lo[s] = vals
                hi[s] = vals
        else:
            for b in range(buckets):
                a = first + count * b // buckets
                z = first + count * (b + 1) // buckets
                if z <= a:
                    continue
                times.append(self._times[z - 1])
                for s, col in enumerate(self._cols):
                    seg = [v for v in col[a:z] if v == v]
                    if seg:
                        lo[s].append(min(seg))
                        hi[s].append(max(seg))
                    else:
                        lo[s].append(None)
                        hi[s].append(None)
        return {
            "names": list(self.names),
            "t": times,
            "lo": lo,
            "hi": hi,
            "count": count,
            "total": self.total if until_total is None else until_total,
            "decimated": count > buckets,
        }

    def rows(self) -> list[tuple[float, list[float]]]:
        """Every sample in the buffer as ``(seconds, values per series)`` (NaN = gap)."""
        return [
            (self._times[i], [col[i] for col in self._cols])
            for i in range(self._start, len(self._times))
        ]

    def to_csv(self) -> str:
        """The whole buffer as CSV text (see :func:`format_csv`)."""
        return format_csv(self.names, self.rows())


def format_csv(names: list[str], rows: list[tuple[float, list[float]]]) -> str:
    """CSV text: ``time_s`` + one column per series, an empty field = a gap, ``\\n`` line
    ends (no quoting needed: series names never contain a comma or a quote)."""
    out = [",".join(["time_s", *names])]
    for t, vals in rows:
        out.append(",".join([f"{t:.6f}", *("" if v != v else repr(v) for v in vals)]))
    return "\n".join(out) + "\n"


# -- the page's messages ------------------------------------------------------------------------
WINDOWS = ("all", "seconds", "samples")
MIN_WIDTH, MAX_WIDTH = 50, 2000  # drawing buckets (pixels of the plot)


def _number(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def parse_command(data: Any) -> tuple[str, Any] | None:
    """Validate a message from the page: ``("view", (window, value, width))``,
    ``("pause", bool)``, ``("clear", None)``, ``("export", None)``; None = refused."""
    if not isinstance(data, dict):
        return None
    op = data.get("op")
    if op in ("clear", "export"):
        return op, None
    if op == "pause":
        on = data.get("on")
        return ("pause", on) if isinstance(on, bool) else None
    if op == "view":
        window = data.get("window")
        value = _number(data.get("value", 0))
        width = _number(data.get("width"))
        if window not in WINDOWS or value is None or width is None or not 0 <= value <= 1e9:
            return None
        return "view", (window, value, int(max(MIN_WIDTH, min(MAX_WIDTH, width))))
    return None
