"""The Live chart's parser and buffer (core/mpy_chart.py)."""

from __future__ import annotations

import math
import time

import pytest

from untitled3000.core.mpy_chart import (
    DEFAULT_MAX_POINTS,
    MAX_FEED_CHARS,
    MAX_MAX_POINTS,
    MAX_SERIES,
    MIN_MAX_POINTS,
    ChartBuffer,
    clamp_max_points,
    parse_line,
)


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("1 2 3", [("1", 1.0), ("2", 2.0), ("3", 3.0)]),
        ("1,2,3", [("1", 1.0), ("2", 2.0), ("3", 3.0)]),
        ("1.5\t-2e3;+.5", [("1", 1.5), ("2", -2000.0), ("3", 0.5)]),
        ("  7  ", [("1", 7.0)]),
        ("1,,2 ;; 3,", [("1", 1.0), ("2", 2.0), ("3", 3.0)]),
        ("temp:21.5 hum=40", [("temp", 21.5), ("hum", 40.0)]),
        ("temp: 21.5, hum = 40", [("temp", 21.5), ("hum", 40.0)]),
        ("a:1 a:2", [("a", 2.0)]),
        ("\x1b[K1 2", [("1", 1.0), ("2", 2.0)]),
        (">>> 1 2", [("1", 1.0), ("2", 2.0)]),
        (">>> >>> a:3", [("a", 3.0)]),
    ],
)
def test_lines_that_are_data(line: str, expected: list[tuple[str, float]]) -> None:
    assert parse_line(line) == expected


@pytest.mark.parametrize(
    "line",
    [
        "",
        ">>> ",
        ">>> print(1)",
        "Traceback (most recent call last):",
        '  File "main.py", line 3, in <module>',
        "ValueError: bad",
        "1 2 x",
        "1,5 abc",
        "12:30:45",
        "temp:21.5 C",
        "temp:abc",
        "1e999",
        "nan",
        "inf",
        "nan nan",
        "a:nan",
        "1e301 -1e999",
        "...5",
        "...",
        "\u0663 \u0664",
        "1_000",
        "0x10",
        "-",
        "=5",
        "x" * 3000,
        " ".join(["1"] * (MAX_SERIES + 1)),
    ],
)
def test_lines_that_are_not_data(line: str) -> None:
    assert parse_line(line) is None


def test_non_finite_values_are_gaps_unless_the_whole_line_is() -> None:
    row = parse_line("nan 2 inf -Infinity 4")
    assert row is not None
    assert [v for _, v in row if v == v] == [2.0, 4.0] and len(row) == 5
    assert parse_line("a:nan b:3") is not None
    big = parse_line("1e301 5")  # too big to chart: a gap, never an Infinity axis
    assert big is not None and big[0][1] != big[0][1] and big[1][1] == 5.0
    b = ChartBuffer(clock=Clock())
    b.feed("nan 2\n")
    assert b.rows()[0][1][0] != b.rows()[0][1][0] and b.rows()[0][1][1] == 2.0


def test_a_continuation_prompt_needs_its_space() -> None:
    assert parse_line("... 5") == [("1", 5.0)]
    assert parse_line("...5") is None


def test_a_comma_always_separates() -> None:
    assert parse_line("1,5") == [("1", 1.0), ("2", 5.0)]


def test_columns_and_gaps() -> None:
    b = ChartBuffer(clock=Clock())
    assert b.feed("1 2\n3\n4 5 6\n") == 3
    assert b.names == ["1", "2", "3"]
    rows = b.rows()
    assert [r[1][0] for r in rows] == [1, 3, 4]
    assert math.isnan(rows[1][1][1]) and math.isnan(rows[0][1][2])
    assert rows[2][1] == [4.0, 5.0, 6.0]


def test_named_series_are_added_and_stable() -> None:
    b = ChartBuffer(clock=Clock())
    b.feed("a:1\na:2 b:5\nb:6\n")
    assert b.names == ["a", "b"]
    rows = b.rows()
    assert math.isnan(rows[0][1][1]) and math.isnan(rows[2][1][0])
    assert rows[1][1] == [2.0, 5.0]


def test_series_are_capped() -> None:
    b = ChartBuffer(clock=Clock())
    for i in range(MAX_SERIES + 5):
        b.feed(f"n{i}:1\n")
    assert len(b.names) == MAX_SERIES
    assert len(b) == MAX_SERIES + 5  # the extra ones keep their (empty) samples


def test_half_lines_across_chunks() -> None:
    b = ChartBuffer(clock=Clock())
    assert b.feed("12") == 0
    assert b.feed(".5 3") == 0
    assert b.feed("\r\n7 8\r") == 2  # a lone CR ends a line too
    assert b.feed("\n") == 0
    assert [r[1] for r in b.rows()] == [[12.5, 3.0], [7.0, 8.0]]


def test_crlf_cr_and_noise_between_data() -> None:
    b = ChartBuffer(clock=Clock())
    b.feed(">>> \r\nTraceback (most recent call last):\r\n1 2\r\n  File x\r\nKeyError\r\n3 4\r\n")
    assert len(b) == 2


def test_overlong_line_is_skipped_to_its_end() -> None:
    b = ChartBuffer(clock=Clock())
    b.feed("1 " * 3000)  # no newline, far over the line cap
    assert b._carry == ""
    b.feed("1 1 1\n5 6\n")  # the end of the long line is ignored, the next line counts
    assert [r[1] for r in b.rows()] == [[5.0, 6.0]]


def test_ring_buffer_drops_the_oldest() -> None:
    b = ChartBuffer(max_points=MIN_MAX_POINTS, clock=Clock())
    b.feed("".join(f"{i}\n" for i in range(1000)))
    assert len(b) == MIN_MAX_POINTS
    assert b.total == 1000
    assert [r[1][0] for r in b.rows()][:2] == [900.0, 901.0]
    b.set_max_points(MIN_MAX_POINTS)
    for _ in range(5):
        b.feed("".join(f"{i}\n" for i in range(1000)))
    assert len(b) == MIN_MAX_POINTS and len(b._times) < 10 * MIN_MAX_POINTS  # compacted


def test_max_points_is_bounded() -> None:
    assert clamp_max_points(5) == MIN_MAX_POINTS
    assert clamp_max_points(10**9) == MAX_MAX_POINTS
    assert clamp_max_points("x") == DEFAULT_MAX_POINTS
    assert clamp_max_points(True) == DEFAULT_MAX_POINTS
    assert clamp_max_points(5000) == 5000


def test_times_are_monotone_and_spread_within_a_chunk() -> None:
    clock = Clock()
    b = ChartBuffer(clock=clock)
    b.feed("1\n")
    clock.t += 0.1
    b.feed("".join(f"{i}\n" for i in range(10)))
    times = [t for t, _ in b.rows()]
    assert times == sorted(times)
    assert times[0] == 0.0
    assert times[-1] == pytest.approx(0.1)
    assert len(set(times[1:])) == 10  # not all the same instant
    clock.t += 30  # a long silence does not stretch the next chunk over 30 s
    b.feed("1\n2\n")
    assert b.rows()[-1][0] == pytest.approx(30.1)
    assert 29.9 < b.rows()[-2][0] <= b.rows()[-1][0]


def test_clear_starts_over() -> None:
    clock = Clock()
    b = ChartBuffer(clock=clock)
    b.feed("a:1\n")
    b.dropped = 7
    v = b.version
    b.clear()
    assert b.dropped == 0
    assert b.version > v and len(b) == 0 and b.names == [] and b.total == 0
    clock.t += 5
    b.feed("z:1\n")
    assert b.names == ["z"] and b.rows()[0][0] == 0.0


def test_window_by_samples_and_seconds() -> None:
    clock = Clock()
    b = ChartBuffer(clock=clock)
    for i in range(10):
        clock.t += 1.0
        b.feed(f"{i}\n")
    snap = b.snapshot("samples", 3)
    assert snap["hi"][0] == [7.0, 8.0, 9.0] and snap["count"] == 3
    snap = b.snapshot("seconds", 2.5)
    assert [v for v in snap["hi"][0]] == [7.0, 8.0, 9.0]
    assert b.snapshot("all")["count"] == 10
    assert b.snapshot("samples", 1000)["count"] == 10


def test_decimation_keeps_min_and_max() -> None:
    b = ChartBuffer(clock=Clock())
    values = [0.0] * 1000
    values[333] = 99.0
    values[777] = -42.0
    b.feed("".join(f"{v}\n" for v in values))
    snap = b.snapshot("all", buckets=50)
    assert len(snap["t"]) == 50 == len(snap["lo"][0]) == len(snap["hi"][0])
    assert max(snap["hi"][0]) == 99.0 and min(snap["lo"][0]) == -42.0
    assert snap["t"] == sorted(snap["t"])
    raw = b.snapshot("all", buckets=5000)
    assert len(raw["t"]) == 1000 and raw["lo"][0] == raw["hi"][0]


def test_decimation_with_gaps() -> None:
    b = ChartBuffer(clock=Clock())
    b.feed("a:1\n" * 100 + "b:2\n" * 100)
    snap = b.snapshot("all", buckets=10)
    assert snap["lo"][0][0] == 1.0 and snap["lo"][0][-1] is None
    assert snap["hi"][1][0] is None and snap["hi"][1][-1] == 2.0
    raw = b.snapshot("all", buckets=1000)
    assert raw["hi"][1][0] is None


def test_csv() -> None:
    b = ChartBuffer(clock=Clock())
    b.feed("a:1 b:2\na:3\n")
    lines = b.to_csv().splitlines()
    assert lines[0] == "time_s,a,b"
    assert lines[1].endswith(",1.0,2.0")
    assert lines[2].endswith(",3.0,")
    assert ChartBuffer().to_csv() == "time_s\n"


def test_a_flood_is_cut_and_counted() -> None:
    b = ChartBuffer(clock=Clock())
    flood = "1 2 3\n" * (MAX_FEED_CHARS // 4)  # ~1.5 MB
    b.feed(flood)
    assert b.dropped > 0 and len(b) <= DEFAULT_MAX_POINTS


def test_speed_khz_stream() -> None:
    """50 000 lines in small chunks (a few ms of serial each) parse in well under a second
    per 10 000 lines, and a snapshot of a full buffer is fast."""
    b = ChartBuffer(clock=time.monotonic)
    chunk = "".join(f"{i} {i * 2} {i % 7}.5\n" for i in range(50))
    start = time.perf_counter()
    for _ in range(1000):
        b.feed(chunk)
    parse_s = time.perf_counter() - start
    assert b.total == 50_000
    assert parse_s < 1.5, parse_s  # measured ~0.12 s
    start = time.perf_counter()
    for _ in range(5):
        b.snapshot("all", buckets=1200)
    assert (time.perf_counter() - start) / 5 < 0.1


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"op": "clear"}, ("clear", None)),
        ({"op": "export"}, ("export", None)),
        ({"op": "pause", "on": True}, ("pause", True)),
        (
            {"op": "view", "window": "seconds", "value": 30, "width": 640},
            ("view", ("seconds", 30.0, 640)),
        ),
        ({"op": "view", "window": "all", "width": 5}, ("view", ("all", 0.0, 50))),
        (
            {"op": "view", "window": "samples", "value": 100, "width": 99999},
            ("view", ("samples", 100.0, 2000)),
        ),
    ],
)
def test_commands_from_the_page(data: object, expected: object) -> None:
    from untitled3000.core.mpy_chart import parse_command

    assert parse_command(data) == expected


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {},
        {"op": "pause"},
        {"op": "pause", "on": 1},
        {"op": "format"},
        {"op": "view", "window": "years", "value": 1, "width": 100},
        {"op": "view", "window": "all", "value": True, "width": 100},
        {"op": "view", "window": "all", "value": -1, "width": 100},
        {"op": "view", "window": "all", "value": float("nan"), "width": 100},
        {"op": "view", "window": "all", "value": 1},
    ],
)
def test_bad_commands_from_the_page(data: object) -> None:
    from untitled3000.core.mpy_chart import parse_command

    assert parse_command(data) is None


def test_a_setting_change_bumps_the_version() -> None:
    b = ChartBuffer(max_points=500, clock=Clock())
    v = b.version
    b.set_max_points(500)
    assert b.version == v
    b.set_max_points(300)
    assert b.version > v and b.max_points == 300


def test_snapshot_until_total_ignores_newer_samples() -> None:
    b = ChartBuffer(clock=Clock())
    b.feed("".join(f"{i}\n" for i in range(10)))
    frozen = b.total
    b.feed("".join(f"{i}\n" for i in range(10, 15)))
    snap = b.snapshot("samples", 3, until_total=frozen)
    assert snap["hi"][0] == [7.0, 8.0, 9.0] and snap["total"] == frozen
    assert b.snapshot("all", until_total=frozen)["count"] == 10
    assert b.snapshot("all")["count"] == 15


def test_decimated_flag() -> None:
    b = ChartBuffer(clock=Clock())
    b.feed("1\n2\n3\n")
    assert not b.snapshot("all", buckets=10)["decimated"]
    assert b.snapshot("all", buckets=2)["decimated"]


def test_snapshot_speed_at_the_largest_buffer() -> None:
    b = ChartBuffer(max_points=MAX_MAX_POINTS, clock=Clock())
    assert MAX_MAX_POINTS == 200_000
    for base in range(0, MAX_MAX_POINTS, 10_000):
        b.feed("".join(f"{i} {i % 13} {i % 7}\n" for i in range(base, base + 10_000)))
    assert len(b) == MAX_MAX_POINTS
    start = time.perf_counter()
    for _ in range(3):
        b.snapshot("all", buckets=1200)
    per = (time.perf_counter() - start) / 3
    assert per < 0.1, per  # measured ~17 ms; the pane also lengthens its tick when > 30 ms
