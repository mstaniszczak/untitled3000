"""The LSP status bar text through a server's start (ui/lsp/status.py; pure)."""

from __future__ import annotations

from untitled3000.services.lsp.events import ProgressEvent, ServerDetails, ServerStateEvent
from untitled3000.ui.lsp import status as S


def st(**states: str) -> dict[str, ServerStateEvent]:
    return {name: ServerStateEvent(name, state) for name, state in states.items()}  # type: ignore[arg-type]


def test_start_phases_animate_and_name_the_servers() -> None:
    a = S.status(st(basedpyright="starting"), [], ready_at=None, now=0, tick=0)
    assert a.text == "LSP: starting basedpyright.  "
    assert a.refresh_in == S.TICK_SECONDS
    b = S.status(st(basedpyright="starting"), [], ready_at=None, now=0, tick=2)
    assert b.text == "LSP: starting basedpyright..."
    c = S.status(st(basedpyright="initializing", ruff="running"), [], ready_at=None, now=0)
    assert c.text.startswith("LSP: initializing basedpyright")
    # the earliest phase wins when servers are at different stages
    d = S.status(st(basedpyright="initializing", ruff="starting"), [], ready_at=None, now=0)
    assert d.text.startswith("LSP: starting ruff")


def test_progress_with_and_without_percentage() -> None:
    running = st(basedpyright="running")
    p = ProgressEvent("basedpyright", 1, "report", "Indexing", "120/800 files", 15)
    a = S.status(running, [p], ready_at=None, now=0)
    assert a.text == "basedpyright: Indexing — 120/800 files 15%"
    assert a.refresh_in is None  # a real number: nothing to animate
    q = ProgressEvent("basedpyright", 1, "begin", "Analyzing", None, None)
    b = S.status(running, [q], ready_at=None, now=0, tick=1)
    assert b.text == "basedpyright: Analyzing .. "  # indeterminate: dots, never a fake %
    assert "%" not in b.text and b.refresh_in == S.TICK_SECONDS
    r = ProgressEvent("ruff", "t", "report", None, "Checking", None)
    assert S.status(running, [r], ready_at=None, now=0).text.startswith("ruff: Checking")


def test_ready_then_the_usual_text() -> None:
    running = st(basedpyright="running", ruff="running")
    a = S.status(running, [], ready_at=10.0, now=11.0)
    assert a.text == "LSP: ready"
    assert a.refresh_in is not None and 2.0 < a.refresh_in <= S.READY_SECONDS
    b = S.status(running, [], ready_at=10.0, now=10.0 + S.READY_SECONDS + 0.1)
    assert b.text == "LSP: basedpyright, ruff" and b.refresh_in is None
    # a warm project shown again: servers already up long ago → the usual text at once
    assert S.status(running, [], ready_at=None, now=99).text == "LSP: basedpyright, ruff"


def test_crash_and_nothing() -> None:
    assert S.status(st(ruff="crashed", basedpyright="running"), [], ready_at=None, now=0).text == (
        "LSP: ruff crashed"
    )
    assert S.status({}, [], ready_at=None, now=0).text == ""
    assert S.status(st(ruff="stopped"), [], ready_at=None, now=0).text == ""


def test_starting_servers() -> None:
    assert S.starting_servers(st(a="starting", b="initializing", c="running")) == ["a", "b"]


def test_details_text_lists_everything_needed_to_debug_a_server() -> None:
    d = ServerDetails(
        name="basedpyright",
        state="running",
        languages=("python",),
        command=("C:/venv/Scripts/basedpyright-langserver.exe", "--stdio"),
        pid=4242,
        server_info={"name": "basedpyright", "version": "1.40.2"},
        encoding="utf-16",
        stderr=("warning: something",),
    )
    gone = ServerDetails(
        name="ruff",
        state="crashed",
        languages=("python",),
        command=("ruff", "server"),
        gave_up=True,
    )
    p = ProgressEvent("basedpyright", 1, "report", "Indexing", None, 40)
    text = S.details_text(
        "D:/proj",
        [d, gone],
        progress=[p],
        logs={"basedpyright": ["[running] basedpyright 1.40.2", "No configuration file found."]},
        messages={"ruff": "command not found: ruff"},
    )
    for needle in (
        "Language servers of D:/proj",
        "basedpyright — running",
        "pid:       4242",
        "basedpyright 1.40.2",
        "positions: utf-16",
        "--stdio",
        "progress:  Indexing 40%",
        "No configuration file found.",
        "warning: something",
        "ruff — crashed (gave up)",
        "last error: command not found: ruff",
    ):
        assert needle in text, needle
    assert "No language server is configured" in S.details_text("x", [])


def test_missing_server_is_not_a_crash() -> None:
    from types import SimpleNamespace as NS

    from untitled3000.ui.lsp import status as st

    running = NS(state="running", will_restart=False)
    missing = NS(state="missing", will_restart=False)
    text = st.status({"basedpyright": running, "ruff": missing}, [], ready_at=None, now=100.0)
    assert text.text == "LSP: basedpyright · ruff not installed"
    assert "crashed" not in text.text
    only = st.status({"ruff": missing}, [], ready_at=None, now=100.0)
    assert only.text == "LSP: ruff not installed"


def test_missing_typescript_server_says_how_to_install_it_with_npm() -> None:
    from untitled3000.services.lsp.manager import missing_message

    ts = ServerDetails(
        name="typescript",
        state="missing",
        languages=("javascript",),
        command=("tsc", "--lsp", "--stdio"),
        gave_up=True,
    )
    text = S.details_text(
        "D:/proj", [ts], messages={"typescript": missing_message("typescript", "tsc")}
    )
    assert "typescript — missing (gave up)" in text
    assert "not installed: tsc not found" in text and "npm install --save-dev typescript" in text
    assert S.status(st(typescript="missing"), [], ready_at=None, now=0).text == (
        "LSP: typescript not installed"
    )


def test_old_tsc_is_named_in_the_status_not_called_not_installed() -> None:
    from untitled3000.services.lsp.manager import tsc_old_message

    old = ServerStateEvent("typescript", "missing", tsc_old_message("typescript", "tsc", "6.0.3"))
    absent = ServerStateEvent("ruff", "missing", "ruff not found")
    running = ServerStateEvent("basedpyright", "running")
    assert S.status({"typescript": old}, [], ready_at=None, now=0).text == (
        "LSP: typescript: tsc older than 7"
    )
    both = S.status(
        {"basedpyright": running, "typescript": old, "ruff": absent}, [], ready_at=None, now=100.0
    )
    assert both.text == "LSP: basedpyright · ruff not installed, typescript: tsc older than 7"


def test_hub_matches_a_file_by_its_wire_id_when_the_file_is_known() -> None:
    from pathlib import Path
    from types import SimpleNamespace

    from untitled3000.services.lsp.servers import ServerSpec
    from untitled3000.ui.lsp.hub import LspHub

    hub = SimpleNamespace(_specs=[ServerSpec("ts", ("tsc",), ("typescript",))])
    assert LspHub.handles(hub, "javascript", Path("/p/a.ts"))  # type: ignore[arg-type]
    assert not LspHub.handles(hub, "javascript", Path("/p/a.js"))  # type: ignore[arg-type]
    assert LspHub.handles(hub, "javascript")  # no file: some file of the syntax may match  # type: ignore[arg-type]
