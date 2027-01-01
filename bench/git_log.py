"""Benchmark the Git Log services on an existing repository (read-only).

Run by hand: uv run python bench/git_log.py <repo path> [--limit N] [--order topo|date]
[--max-lanes N] [--refs a b]. Never run by pytest. The path may be a bare clone; nothing is
written to it. Prints:

* first-portion latency and total time of ``GitRepo.log_stream`` (git + parse),
* parse time alone is included in the stream (git and parse overlap),
* lane layout time in portions (``GraphLayout.feed``) and the lane statistics (rows with a
  stub, most stubs in one row, collapsed lanes, widest),
* bytes per row of the rows and of the layout (``tracemalloc``, measured in a second pass).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import gc
import time
import tracemalloc
from pathlib import Path

from untitled3000.services.git import GitRepo, GitRunner, GraphLayout, LogRow, RowGraph
from untitled3000.services.git.graph import STUB


async def stream(
    repo: GitRepo, refs: list[str], order: str, limit: int | None
) -> tuple[list[LogRow], float, float]:
    rows: list[LogRow] = []
    t0 = time.perf_counter()
    first = -1.0
    async with contextlib.aclosing(repo.log_stream(refs, order=order, limit=limit)) as it:  # type: ignore[arg-type]
        async for portion in it:
            if first < 0:
                first = time.perf_counter() - t0
            rows += portion
    return rows, first, time.perf_counter() - t0


def lay_out(
    rows: list[LogRow], cap: int, portion: int = 2000
) -> tuple[GraphLayout, list[RowGraph]]:
    gl = GraphLayout(cap)
    graphs: list[RowGraph] = []
    for i in range(0, len(rows), portion):
        graphs += gl.feed(rows[i : i + portion])
    return gl, graphs


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("path", type=Path)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--order", choices=("topo", "date"), default="topo")
    ap.add_argument("--max-lanes", type=int, default=24)
    ap.add_argument("--refs", nargs="*", default=[])
    a = ap.parse_args()
    root = a.path.resolve()
    git_dir = root / ".git" if (root / ".git").exists() else root
    repo = GitRepo(GitRunner(), root, git_dir, git_dir)
    for label in ("cold", "warm"):
        rows, first, total = await stream(repo, a.refs, a.order, a.limit)
        print(f"{label}: {len(rows)} rows, first portion {first:.3f} s, whole stream {total:.2f} s")
    t = time.perf_counter()
    gl, graphs = lay_out(rows, a.max_lanes)
    lay = time.perf_counter() - t
    stubs = [sum(s.kind == STUB for s in g.segments) + g.stub_in for g in graphs]
    print(
        f"layout (portions of 2000, max_lanes {a.max_lanes}): {lay:.3f} s; "
        f"rows with a stub {sum(1 for n in stubs if n)}, "
        f"most stubs in a row {max(stubs, default=0)}, "
        f"lanes collapsed {gl.collapses}, widest {gl.widest}"
    )
    del rows, graphs, gl
    gc.collect()
    tracemalloc.start()
    rows, _, _ = await stream(repo, a.refs, a.order, a.limit)
    gc.collect()
    row_bytes = tracemalloc.get_traced_memory()[0]
    _, graphs = lay_out(rows, a.max_lanes)
    gc.collect()
    total_bytes = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    n = max(1, len(rows))
    print(
        f"bytes per row: rows {row_bytes / n:.0f}, layout {(total_bytes - row_bytes) / n:.0f}"
        f" ({len(graphs)} rows)"
    )


if __name__ == "__main__":
    asyncio.run(main())
