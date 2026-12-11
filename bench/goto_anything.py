"""Benchmark: Goto Anything per-keystroke latency on 50k paths (budget < 50 ms), plus index
build time (rg vs scandir walk) on a real tree.

Run: uv run python bench/goto_anything.py [--paths N] [--tree DIR] [--rg PATH]

* Matching: 50k realistic synthetic project paths; each query is typed char by char on a
  fresh matcher state (first keystroke = full scan, then incremental narrowing). Also a
  "pasted" query (full scan with the whole query at once).
* Index: ``rg --files`` vs ``os.scandir`` walk over ``--tree`` (default: this repo's
  ``.venv``), ignore files disabled so both list the same set.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import statistics
import time
from pathlib import Path

from _results import record

from untitled3000.core.file_index import list_files, resolve_rg
from untitled3000.core.goto import GotoMatcher
from untitled3000.core.ignore import IgnoreRules

BUDGET_MS = 50.0

WORDS = [
    "core",
    "ui",
    "services",
    "lsp",
    "dap",
    "git",
    "github",
    "micropython",
    "plugins",
    "settings",
    "commands",
    "events",
    "editor",
    "minimap",
    "sidebar",
    "palette",
    "quick",
    "open",
    "status",
    "bar",
    "view",
    "model",
    "utils",
    "widget",
    "handler",
    "manager",
    "client",
    "server",
    "protocol",
    "session",
    "project",
    "index",
    "fuzzy",
    "search",
    "result",
    "panel",
    "theme",
    "syntax",
    "lexer",
    "token",
    "parser",
    "config",
    "loader",
    "writer",
    "reader",
    "cache",
    "store",
    "buffer",
    "selection",
    "keymap",
    "router",
    "auth",
    "user",
    "account",
    "billing",
    "invoice",
    "pricing",
    "order",
    "cart",
    "product",
    "catalog",
    "image",
    "upload",
    "download",
    "export",
    "import",
    "report",
    "chart",
    "table",
    "form",
    "button",
    "input",
    "dialog",
    "modal",
    "menu",
    "layout",
    "grid",
    "list",
    "tree",
    "node",
    "graph",
    "query",
    "schema",
    "migration",
    "fixture",
    "factory",
    "helper",
    "common",
]
EXTS = [".py"] * 6 + [".ts", ".tsx", ".js", ".json", ".md", ".css", ".html", ".yml", ".txt"]
SPECIAL = ["__init__.py", "index.ts", "README.md", "conftest.py", "package.json", "setup.py"]


def make_paths(n: int, seed: int = 1) -> list[str]:
    rnd = random.Random(seed)
    tops = ["src", "tests", "docs", "tools", "scripts", "bench", "examples"]
    tops += [f"packages/{w}" for w in rnd.sample(WORDS, 24)]
    tops += [f"third_party/{w}lib" for w in rnd.sample(WORDS, 10)]
    out: set[str] = set()
    while len(out) < n:
        top = rnd.choice(tops)
        depth = rnd.choices([0, 1, 2, 3, 4, 5, 6], weights=[1, 3, 4, 4, 3, 2, 1])[0]
        parts = [top, *(rnd.choice(WORDS) for _ in range(depth))]
        r = rnd.random()
        if r < 0.08:
            name = rnd.choice(SPECIAL)
        elif r < 0.25:
            name = f"test_{rnd.choice(WORDS)}_{rnd.choice(WORDS)}.py"
        elif r < 0.45:
            a, b = rnd.choice(WORDS), rnd.choice(WORDS)
            name = f"{a.capitalize()}{b.capitalize()}{rnd.choice(EXTS)}"
        else:
            k = rnd.randint(1, 3)
            name = "_".join(rnd.choice(WORDS) for _ in range(k)) + rnd.choice(EXTS)
        out.add("/".join(parts) + "/" + name)
    paths = sorted(out)
    rnd.shuffle(paths)
    return paths


QUERIES = [
    "mainframe",
    "edview",
    "testfuzzy",
    "readme",
    "init",
    "pkgcoreutils",
    "palettepy",
    "src/editor/view",
    "qopen",
    "SessionManager",
    "xyzq",  # (almost) no matches
]


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(p / 100 * (len(xs) - 1)))]


def bench_matching(n: int) -> bool:
    t0 = time.perf_counter()
    paths = make_paths(n)
    t1 = time.perf_counter()
    m = GotoMatcher(paths, mru=paths[:20:2])
    t2 = time.perf_counter()
    print(
        f"generated {len(paths)} paths in {(t1 - t0) * 1000:.0f} ms; "
        f"matcher setup {(t2 - t1) * 1000:.1f} ms"
    )
    first: list[float] = []
    later: list[float] = []
    pasted: list[float] = []
    print(f"{'query':18} {'1st':>7} {'max':>7}  survivors->top  per-keystroke ms")
    for q in QUERIES:
        m.match("")  # reset narrowing state
        times = []
        res = []
        for k in range(1, len(q) + 1):
            s = time.perf_counter()
            res = m.match(q[:k])
            times.append((time.perf_counter() - s) * 1000)
        first.append(times[0])
        later.extend(times[1:])
        m.match("")
        s = time.perf_counter()
        m.match(q)
        pasted.append((time.perf_counter() - s) * 1000)
        top = res[0].path if res else "-"
        surv = len(m._last_survivors or [])  # pyright: ignore[reportPrivateUsage]
        print(
            f"{q:18} {times[0]:7.1f} {max(times):7.1f}  {surv:>6} -> {top[:46]:46} "
            + " ".join(f"{t:.0f}" for t in times)
        )
    allk = first + later
    print()
    for label, xs in (
        ("first keystroke", first),
        ("narrowing", later),
        ("pasted query", pasted),
        ("all keystrokes", allk),
    ):
        print(
            f"{label:16} median {statistics.median(xs):6.1f}  p95 {pct(xs, 95):6.1f}  "
            f"max {max(xs):6.1f} ms"
        )
    ok = max(allk) < BUDGET_MS
    record("keystroke_max_ms", max(allk), budget=BUDGET_MS)
    record("keystroke_p95_ms", pct(allk, 95))
    print(
        f"budget {BUDGET_MS:.0f} ms per keystroke: {'OK' if ok else 'EXCEEDED'} "
        f"(max {max(allk):.1f} ms)"
    )
    return ok


def bench_index(tree: Path, rg: str | None) -> None:
    if not tree.is_dir():
        print(f"\n(index bench skipped: {tree} not found)")
        return
    rules = IgnoreRules.for_root(tree, use_ignore_files=False)
    print(f"\nindex build over {tree} (ignore files off, built-in excludes on)")

    async def one(rg_path: str | None) -> tuple[int, float, str]:
        t = time.perf_counter()
        paths, backend = await list_files(str(tree), rules, rg_path=rg_path)
        return len(paths), (time.perf_counter() - t) * 1000, backend

    for label, rg_path in (("rg", rg), ("walk", None)):
        if label == "rg" and not rg_path:
            print("  rg: not found, skipped")
            continue
        runs = [asyncio.run(one(rg_path)) for _ in range(3)]
        n, _, backend = runs[0]
        best = min(r[1] for r in runs)
        print(
            f"  {label:5} ({backend}): {n} files, best of 3 {best:.0f} ms "
            f"({', '.join(f'{r[1]:.0f}' for r in runs)})"
        )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--paths", type=int, default=50_000)
    ap.add_argument("--tree", type=Path, default=Path(__file__).resolve().parent.parent / ".venv")
    ap.add_argument("--rg", default=os.environ.get("U3K_RG", ""))
    args = ap.parse_args()
    ok = bench_matching(args.paths)
    bench_index(args.tree, resolve_rg(args.rg))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
