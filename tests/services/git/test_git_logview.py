"""The pure parts of the Git Log view (``services/git/logview.py``) and the history calls it
uses: dates, badges, the ref selection, the loaded list and the portion loader."""

from __future__ import annotations

import time
from pathlib import Path

from git_helpers import commit_all, init_repo, make_history, run, sh, write

from untitled3000.services.git import (
    GitRepo,
    GitRunner,
    GraphLayout,
    LogFilters,
    LogRow,
    RefInfo,
    RefLabel,
    RefNode,
    RowGraph,
)
from untitled3000.services.git.logview import (
    LANE_COLOURS_DARK,
    LANE_COLOURS_LIGHT,
    LogModel,
    absolute_date,
    badge_text,
    lane_palette,
    ref_badges,
    relative_date,
    row_name,
    selected_refs,
    stream_history,
)

NOW = 1_800_000_000.0


def open_repo(path: Path) -> GitRepo:
    return GitRepo(GitRunner(), path, path / ".git", path / ".git")


def row(oid: str, parents: tuple[str, ...] = (), subject: str = "s", ts: int = 0) -> LogRow:
    return LogRow(oid, parents, "An Author", "a@example.com", ts, "C", "c@e", ts, subject)


# ---------------------------------------------------------------- dates


def test_relative_date_steps() -> None:
    assert relative_date(int(NOW) - 10, NOW) == "just now"
    assert relative_date(int(NOW) - 5 * 60, NOW) == "5 min ago"
    assert relative_date(int(NOW) - 3 * 3600 - 5, NOW) == "3 h ago"
    assert relative_date(int(NOW) - 4 * 86400, NOW) == "4 d ago"


def test_relative_date_old_and_future_are_dates() -> None:
    old = int(NOW) - 30 * 86400
    assert relative_date(old, NOW) == absolute_date(old, with_time=False)
    assert len(relative_date(old, NOW)) == len("2026-01-01")
    future = int(NOW) + 86400
    assert relative_date(future, NOW) == absolute_date(future, with_time=False)
    assert relative_date(int(NOW) + 60, NOW) == "just now"  # a little clock skew


def test_absolute_date_has_the_time_and_survives_nonsense() -> None:
    ts = int(time.mktime((2026, 11, 30, 14, 5, 9, 0, 0, -1)))
    assert absolute_date(ts) == "2026-11-30 14:05:09"
    assert absolute_date(10**30) == "?"


# ---------------------------------------------------------------- badges


def test_badges_order_and_cut() -> None:
    refs = (
        RefLabel("tag", "v1"),
        RefLabel("remote", "origin/main"),
        RefLabel("branch", "main", True),
        RefLabel("branch", "dev"),
        RefLabel("other", "refs/stash"),
    )
    shown, more = ref_badges(refs)
    assert [badge_text(r) for r in shown] == ["main", "dev", "origin/main"]
    assert more == 1  # the tag; the stash is no badge at all
    assert ref_badges(refs, limit=9) == (
        [refs[2], refs[3], refs[1], refs[0]],
        0,
    )
    assert ref_badges((RefLabel("head", "HEAD", True), RefLabel("tag", "v1"))) == (
        [RefLabel("head", "HEAD", True), RefLabel("tag", "v1")],
        0,
    )
    assert badge_text(RefLabel("head", "HEAD", True)) == "HEAD"
    assert ref_badges(()) == ([], 0)


def test_row_name_reads_subject_author_date() -> None:
    r = row("a" * 40, subject="Fix it", ts=int(NOW) - 120)
    assert row_name(r, NOW) == "Fix it, An Author, 2 min ago"


def test_palettes_are_the_same_size() -> None:
    assert len(LANE_COLOURS_DARK) == len(LANE_COLOURS_LIGHT) >= 6
    assert lane_palette(True) is LANE_COLOURS_DARK
    assert lane_palette(False) is LANE_COLOURS_LIGHT


# ---------------------------------------------------------------- ref selection


def ri(full: str) -> RefInfo:
    kind = "branch" if "/heads/" in full else "remote" if "/remotes/" in full else "tag"
    return RefInfo(full, full.split("/", 2)[2], kind, "0" * 40)


def test_selected_refs_leaf_folder_head_and_duplicates() -> None:
    leaf = RefNode("x", "local/feature/x", ri("refs/heads/feature/x"))
    other = RefNode("y", "local/feature/y", ri("refs/heads/feature/y"))
    folder = RefNode("feature", "local/feature", None, [leaf, other])
    assert selected_refs([leaf]) == ("refs/heads/feature/x",)
    assert selected_refs([folder, leaf]) == ("refs/heads/feature/x", "refs/heads/feature/y")
    assert selected_refs([leaf], head=True) == ("HEAD", "refs/heads/feature/x")
    assert selected_refs([], head=True) == ("HEAD",)
    assert selected_refs([]) == ()


# ---------------------------------------------------------------- the list


def test_model_indexes_rows() -> None:
    layout = GraphLayout()
    rows = [row("c", ("b",)), row("b", ("a",)), row("a")]
    model = LogModel()
    model.extend(rows[:2], layout.feed(rows[:2]))
    model.extend(rows[2:], layout.feed(rows[2:]))
    assert len(model) == 3 and len(model.graphs) == 3
    assert [model.index_of(o) for o in "cba"] == [0, 1, 2]
    assert model.index_of("zz") is None
    assert model.row_for("b") is rows[1]
    assert model.row_for("zz") is None
    assert isinstance(model.graphs[0], RowGraph)


# ---------------------------------------------------------------- real repositories


def test_commit_message_and_skip(tmp_path: Path) -> None:
    root = init_repo(tmp_path / "r")
    write(root / "a.txt", "1\n")
    sh(root, "add", "-A")
    sh(root, "commit", "-q", "-m", "Subject line", "-m", "Body line one.\n\nBody two.")
    first = sh(root, "rev-parse", "HEAD").decode().strip()
    write(root / "a.txt", "2\n")
    commit_all(root, "second")
    repo = open_repo(root)
    assert run(repo.commit_message(first)) == "Subject line\n\nBody line one.\n\nBody two."

    async def subjects(**kw: object) -> list[str]:
        out: list[str] = []
        async for p in repo.log_stream(**kw):  # type: ignore[arg-type]
            out += [r.subject for r in p]
        return out

    assert run(subjects()) == ["second", "Subject line"]
    assert run(subjects(skip=1)) == ["Subject line"]
    assert run(subjects(skip=1, limit=1)) == ["Subject line"]
    assert run(subjects(skip=5)) == []


def test_stream_history_can_continue_a_cut_list(tmp_path: Path) -> None:
    root = init_repo(tmp_path / "r")
    make_history(
        root,
        [
            ("root", [], []),
            ("a", ["root"], []),
            ("side", ["root"], ["side"]),
            ("merge", ["a", "side"], []),
            ("top", ["merge"], ["main"]),
        ],
    )
    repo = open_repo(root)

    async def load(*cuts: int | None) -> LogModel:
        layout, model = GraphLayout(), LogModel()
        done = 0
        for limit in cuts:
            done += await stream_history(
                repo, LogFilters(), layout, model.extend, limit=limit, skip=done
            )
        return model

    whole = run(load(None))
    cut = run(load(2, 2, None))
    assert len(whole) == 5 and whole.rows[0].subject == "top"
    assert [r.oid for r in cut.rows] == [r.oid for r in whole.rows]
    assert cut.graphs == whole.graphs  # the lanes continue where the cut was made


def _row(oid: str, *parents: str) -> LogRow:
    return LogRow(oid, parents, "A", "a@e", 1, "A", "a@e", 1, oid, ())


def test_model_tracks_the_widest_column_and_stubs() -> None:
    from untitled3000.services.git.logview import graph_columns, is_evicted_stub

    rows = [_row(f"t{i}", f"p{i}") for i in range(6)] + [_row(f"p{i}") for i in range(6)]
    wide = LogModel()
    wide.extend(rows, GraphLayout(24).feed(rows))
    assert wide.max_col == 5 and not wide.has_stubs
    assert graph_columns(wide, 24) == 6
    cut = LogModel()
    cut.extend(rows, GraphLayout(3).feed(rows))
    assert cut.has_stubs and cut.max_col == 2
    assert graph_columns(cut, 3) == 4  # three lanes + the overflow column
    # a lane collapsed in a row arrives from above there: that stub is "evicted"; the first
    # tip that finds no column evicts the least recently touched lane
    evicted = [
        (n, s)
        for n, g in enumerate(cut.graphs)
        for s in g.own
        if s.kind == 3 and is_evicted_stub(cut.graphs, n, s)
    ]
    assert evicted and all(n > 0 for n, _ in evicted)
    assert not is_evicted_stub(cut.graphs, 0, cut.graphs[0].own[0])


def _themes() -> list:  # type: ignore[type-arg]
    from pathlib import Path

    import untitled3000
    from untitled3000.core.theme import load_theme

    d = Path(untitled3000.__file__).parent / "data" / "themes"
    return [load_theme(p) for p in sorted(d.glob("*.jsonc"))]


def test_lane_colours_of_every_builtin_theme_contrast_with_its_background() -> None:
    from untitled3000.services.git.logview import (
        LANE_COUNT,
        LANE_MIN_CONTRAST,
        contrast_ratio,
        theme_lane_palette,
    )

    themes = _themes()
    assert {t.dark for t in themes} == {True, False}
    for t in themes:
        pal = theme_lane_palette(t)
        assert len(pal) == LANE_COUNT and len(set(pal)) == LANE_COUNT
        for c in pal:
            assert contrast_ratio(c, t.ui["background"]) >= LANE_MIN_CONTRAST, (t.name, c)
    dark, light = (theme_lane_palette(t) for t in sorted(themes, key=lambda t: t.dark))
    assert dark != light


def test_a_theme_can_give_its_own_lane_colours_and_a_poor_one_is_fixed() -> None:
    from untitled3000.core.theme import Theme
    from untitled3000.services.git.logview import (
        contrast_ratio,
        theme_lane_palette,
        with_contrast,
    )

    ui = {"background": "#ffffff", "git_lane_0": "#ffff00", "git_lane_1": "#123456"}
    pal = theme_lane_palette(Theme("t", False, ui))
    assert pal[1] == "#123456"  # good enough: kept
    assert pal[0] != "#ffff00" and contrast_ratio(pal[0], "#ffffff") >= 3.0  # yellow on white
    # a mid grey background: whichever of black / white contrasts more is used
    fixed = with_contrast("#808080", "#808080")
    assert contrast_ratio(fixed, "#808080") >= 3.0
    assert with_contrast("#1f6fd0", "#ffffff") == "#1f6fd0"  # already fine: untouched
