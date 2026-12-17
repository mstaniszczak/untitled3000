"""The diff page's minimap logic ``data/webview/diff/minimap.js`` under node (skipped without
node): where each line lands on the strip (chunks stretched by blocks, folded lines taking no
room), how runs and marks merge, the box of the visible part, click / drag to a scroll
position, when the strip is there at all. The strip in a real web view: ``test_diff_page.py``
(GUI)."""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any

import pytest

from untitled3000.core.paths import package_data_dir

NODE = shutil.which("node")
MINIMAP = package_data_dir() / "webview" / "diff" / "minimap.js"

pytestmark = pytest.mark.skipif(NODE is None, reason="node not found")


def run(script: str, data: Any = None) -> Any:
    """Run ``script`` with ``MM`` (minimap.js) and ``data``; it returns a JSON-able value."""
    assert NODE is not None
    harness = (
        "const MM = require(process.argv[1]);\n"
        "const data = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
        f"const result = (function () {{ {script} }})();\n"
        "process.stdout.write(JSON.stringify(result));\n"
    )
    proc = subprocess.run(
        [NODE, "-e", harness, str(MINIMAP)],
        input=json.dumps(data),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# one chunk of `chunk` lines per entry of `sizes`; kinds / hidden / marks by line number
PLAN = """
const o = data;
const tops = [0];
o.sizes.forEach((s, i) => tops.push(tops[i] + s));
const kinds = o.kinds || {};
const hid = new Set(o.hidden || []);
const marks = o.marks || {};
return MM.plan({
  n: o.n, chunk: o.chunk, count: o.sizes.length,
  top: ci => tops[ci], size: ci => o.sizes[ci], offset: o.offset || 0,
  scrollHeight: o.scrollHeight || tops[tops.length - 1] + (o.offset || 0), height: o.height,
  kind: l => kinds[l] || 0, hidden: l => hid.has(l), mark: l => marks[l] || null,
});
"""


def plan(**kw: Any) -> dict[str, Any]:
    return run(PLAN, kw)


def test_runs_follow_the_lines_and_merge_neighbours() -> None:
    # 10 lines of 10 px = 100 px page, strip 50 px: 5 px per line
    got = plan(n=10, chunk=10, sizes=[100], height=50, kinds={2: 2, 3: 2, 4: 2, 7: 1, 8: 1})
    assert got["runs"] == [{"y": 10, "h": 15, "k": 2}, {"y": 35, "h": 10, "k": 1}]
    assert got["marks"] == []


def test_a_run_never_vanishes_and_kinds_do_not_merge() -> None:
    # a 50k-line page on a 100 px strip: every line is far under a pixel
    got = plan(n=50, chunk=100, sizes=[5000], height=5, kinds={10: 2, 11: 1})
    assert [(r["k"], r["h"]) for r in got["runs"]] == [(2, 1), (1, 1)]
    both = plan(n=4, chunk=100, sizes=[400], height=400, kinds={1: 3})
    assert both["runs"] == [{"y": 100, "h": 100, "k": 3}]


def test_blocks_stretch_their_chunk_and_the_offset_shifts_everything() -> None:
    # two chunks of 2 lines: the first holds a 60 px thread (80 px), the second is 20 px;
    # the head is 100 px tall (offset) -> 200 px page, strip 100 px (scale 0.5)
    got = plan(n=4, chunk=2, sizes=[80, 20], offset=100, height=100, kinds={0: 2, 3: 1})
    assert got["runs"] == [{"y": 50, "h": 20, "k": 2}, {"y": 95, "h": 5, "k": 1}]


def test_folded_lines_take_no_room() -> None:
    # 4 lines in one 40 px chunk, lines 1 and 2 folded away (the hunk bar replaces them)
    got = plan(n=4, chunk=4, sizes=[40], height=40, kinds={0: 2, 1: 2, 2: 2, 3: 1}, hidden=[1, 2])
    assert got["runs"] == [{"y": 0, "h": 20, "k": 2}, {"y": 20, "h": 20, "k": 1}]
    none = plan(n=2, chunk=2, sizes=[20], height=20, kinds={0: 2, 1: 2}, hidden=[0, 1])
    assert none["runs"] == []


def test_marks_keep_their_lane_and_kind() -> None:
    got = plan(
        n=6,
        chunk=6,
        sizes=[60],
        height=60,
        marks={
            1: {"bar": "uncovered", "sign": ""},
            2: {"bar": "uncovered", "sign": "diag-error"},
            3: {"bar": "uncovered-stale", "sign": ""},
            5: {"bar": "", "sign": "diag-error"},
        },
    )
    by = lambda lane: [(m["kind"], m["y"], m["h"]) for m in got["marks"] if m["lane"] == lane]  # noqa: E731
    assert by("bar") == [("uncovered", 10, 20), ("uncovered-stale", 30, 10)]
    assert by("sign") == [("diag-error", 20, 10), ("diag-error", 50, 10)]


def test_empty_or_unmeasured_pages_draw_nothing() -> None:
    assert plan(n=0, chunk=100, sizes=[], height=50, scrollHeight=0) == {"runs": [], "marks": []}
    assert plan(n=3, chunk=100, sizes=[30], height=0, kinds={0: 2}) == {"runs": [], "marks": []}


def test_a_fifty_thousand_line_page_is_planned_quickly() -> None:
    got = run(
        """
        const n = 50000, chunk = 100, count = 500;
        const t0 = Date.now();
        const r = MM.plan({
          n, chunk, count, top: ci => ci * 2000, size: ci => 2000, offset: 100,
          scrollHeight: count * 2000 + 100, height: 800,
          kind: l => (l % 7 === 0 ? 2 : l % 11 === 0 ? 1 : 0), hidden: () => false,
          mark: l => (l % 13 === 0 ? {bar: 'uncovered', sign: ''} : null),
        });
        return {runs: r.runs.length, marks: r.marks.length, ms: Date.now() - t0};
        """
    )
    assert 0 < got["runs"] < 50000 and got["marks"] > 0
    assert got["ms"] < 2000


def test_box_and_scroll_positions() -> None:
    got = run(
        """
        return [
          MM.boxOf(0, 500, 2000, 400),
          MM.boxOf(1500, 500, 2000, 400),
          MM.boxOf(0, 1, 1000000, 400),
          MM.boxOf(0, 500, 0, 400),
          MM.scrollFor(200, 500, 2000, 400),
          MM.scrollFor(0, 500, 2000, 400),
          MM.scrollFor(400, 500, 2000, 400),
        ];
        """
    )
    assert got == [
        {"y": 0, "h": 100},
        {"y": 300, "h": 100},
        {"y": 0, "h": 6},
        {"y": 0, "h": 400},
        750,
        0,
        1500,
    ]


def test_the_strip_is_only_there_when_the_page_scrolls() -> None:
    assert run("return [MM.needed(2000, 500), MM.needed(500, 500), MM.needed(501, 500)];") == [
        True,
        False,
        False,
    ]


INFO = {
    "diag-error": {"lane": "sign", "rank": 3},
    "diag-warning": {"lane": "sign", "rank": 2},
    "diag-info": {"lane": "sign", "rank": 1},
    "uncovered": {"lane": "bar", "rank": 2},
    "uncovered-stale": {"lane": "bar", "rank": 1},
}
ROW_MARKS = """
const rows = data.rows.map(([k, o, n]) => [k, o, n]);
return MM.rowMarks({rows, hunks: data.hunks, ann: data.ann, old: 1, new: 2, info: data.info});
"""


def mk(side: str, first: int, last: int, kind: str) -> dict[str, Any]:
    return {"side": side, "first": first, "last": last, "kind": kind}


def test_row_marks_take_the_highest_rank_per_lane_and_side() -> None:
    # rows: context 1/1, removed 2/-, added -/2, added -/3, context 3/4
    rows = [[" ", 1, 1], ["-", 2, None], ["+", None, 2], ["+", None, 3], [" ", 3, 4]]
    ann = {
        "0": {
            "marks": [
                mk("new", 2, 3, "uncovered"),
                mk("new", 3, 3, "uncovered-stale"),
                mk("new", 3, 4, "diag-warning"),
                mk("new", 3, 3, "diag-error"),
                mk("old", 2, 2, "diag-info"),
            ]
        }
    }
    got = run(
        ROW_MARKS, {"rows": rows, "hunks": [{"first": 0, "last": 4}], "ann": ann, "info": INFO}
    )
    assert got == {
        "1": {"bar": "", "sign": "diag-info"},
        "2": {"bar": "uncovered", "sign": ""},
        "3": {"bar": "uncovered", "sign": "diag-error"},
        "4": {"bar": "", "sign": "diag-warning"},
    }


def test_row_marks_ignore_unknown_kinds_and_other_hunks() -> None:
    rows = [[" ", 1, 1], [" ", 2, 2]]
    ann = {
        "0": {"marks": [mk("new", 1, 9, "nope")]},
        "5": {"marks": [mk("new", 1, 9, "uncovered")]},
    }
    got = run(
        ROW_MARKS, {"rows": rows, "hunks": [{"first": 0, "last": 1}], "ann": ann, "info": INFO}
    )
    assert got == {}


def test_merge_mark_keeps_the_higher_rank_per_lane() -> None:
    got = run(
        """
        const a = {bar: 'uncovered-stale', sign: ''};
        const b = {bar: 'uncovered', sign: 'diag-info'};
        return [MM.mergeMark(data, a, b), MM.mergeMark(data, null, b), MM.mergeMark(data, a, null)];
        """,
        INFO,
    )
    assert got == [
        {"bar": "uncovered", "sign": "diag-info"},
        {"bar": "uncovered", "sign": "diag-info"},
        {"bar": "uncovered-stale", "sign": ""},
    ]


def test_row_marks_of_a_huge_diff_with_many_wide_marks_are_quick() -> None:
    got = run(
        """
        const n = 50000;
        const rows = [];
        for (let i = 0; i < n; i++) rows.push([' ', i + 1, i + 1]);
        const kinds = ['diag-error', 'diag-warning', 'uncovered', 'uncovered-stale'];
        const marks = [];
        for (let i = 0; i < 2000; i++) {
          const first = (i * 25) % n + 1;
          marks.push({side: i % 2 ? 'old' : 'new', first, last: i % 3 ? first + 40000 : 10 ** 6,
                      kind: kinds[i % 4]});
        }
        const t0 = Date.now();
        const out = MM.rowMarks({rows, hunks: [{first: 0, last: n - 1}], ann: {0: {marks}},
                                 old: 1, new: 2, info: data});
        return {rows: Object.keys(out).length, ms: Date.now() - t0};
        """,
        INFO,
    )
    assert got["rows"] > 40000
    assert got["ms"] < 1500
