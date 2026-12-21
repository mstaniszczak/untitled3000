"""LspManager against the fake server (real subprocesses, real AsyncRuntime thread)."""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from lsp_helpers import Recorder, read_log, wait_until

from untitled3000.core.async_bridge import AsyncRuntime
from untitled3000.core.jsonrpc import ResponseError
from untitled3000.services.lsp import manager as manager_mod
from untitled3000.services.lsp import types as T
from untitled3000.services.lsp.events import (
    ApplyEditRequest,
    DiagnosticsEvent,
    LogMessageEvent,
    ProgressEvent,
    ResyncNeededEvent,
    ServerStateEvent,
    ShowMessageEvent,
    ShowMessageRequest,
)
from untitled3000.services.lsp.manager import LspManager
from untitled3000.services.lsp.servers import ServerSpec
from untitled3000.services.lsp.uris import path_to_uri

TIMEOUT = 15

# Line 1 has Polish letters and an emoji before "error": its UTF-8 byte columns differ from
# the utf-16 / utf-32 columns the fake server computes.
TEXT = "x = 1\nżółć 😀 = error\nerror\n"
ERR1_UTF8 = (1, len("żółć 😀 = ".encode()))  # (1, 16)


@pytest.fixture
def make_manager(
    runtime: AsyncRuntime, recorder: Recorder, tmp_path: Path
) -> Iterator[Callable[..., LspManager]]:
    managers: list[LspManager] = []

    def make(*specs: ServerSpec, **kw: Any) -> LspManager:
        kw.setdefault("change_debounce", 0.05)
        kw.setdefault("trusted", True)  # tests of settings, not of trust
        m = LspManager(runtime, kw.pop("root", tmp_path), specs, recorder, **kw)
        managers.append(m)
        return m

    yield make
    for m in managers:
        m.stop().result(TIMEOUT)


def r(sl: int, sc: int, el: int, ec: int) -> T.Range:
    return {"start": {"line": sl, "character": sc}, "end": {"line": el, "character": ec}}


def p(line: int, ch: int) -> T.Position:
    return {"line": line, "character": ch}


def doc_uri(tmp_path: Path, name: str = "a.py") -> str:
    return path_to_uri(tmp_path / name)


def server_state(m: LspManager, uri: str, server_cmd: str = "fake.state") -> dict[str, Any]:
    states = m.execute_command(server_cmd).result(TIMEOUT)
    return states[uri]


def wait_diags(
    rec: Recorder, uri: str, server: str = "fake", n: int | None = None
) -> DiagnosticsEvent:
    return rec.wait(
        DiagnosticsEvent,
        lambda e: e.uri == uri and e.server == server and (n is None or len(e.diagnostics) == n),
        TIMEOUT,
    )


# -- lifecycle ------------------------------------------------------------------------------
def test_lazy_start_diagnostics_and_stop(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(), fake_spec("other", languages=("rust",)))
    assert recorder.events == []  # nothing starts before a document opens
    uri = doc_uri(tmp_path)
    m.open(uri, "python", TEXT)
    recorder.wait(ServerStateEvent, lambda e: e.state == "running", TIMEOUT)
    ev = wait_diags(recorder, uri, n=2)
    assert ev.version == 1
    starts = [d["range"]["start"] for d in ev.diagnostics]
    assert starts == [p(*ERR1_UTF8), p(2, 0)]
    assert ev.diagnostics[0]["range"]["end"] == p(1, ERR1_UTF8[1] + 5)
    assert m.server_states() == {"fake": "running", "other": "stopped"}
    assert m.trigger_characters("python") == (frozenset("."), frozenset("(,"))
    phases = [e.state for e in recorder.of(ServerStateEvent)]
    assert phases[:3] == ["starting", "initializing", "running"]
    details = {d.name: d for d in m.describe().result(TIMEOUT)}
    assert details["fake"].state == "running" and details["fake"].pid
    assert details["fake"].encoding is not None and details["fake"].languages == ("python",)
    assert details["other"].state == "stopped" and details["other"].pid is None
    m.stop().result(TIMEOUT)
    recorder.wait(ServerStateEvent, lambda e: e.state == "stopped", TIMEOUT)
    methods = [msg.get("method") for msg in read_log(tmp_path / "fake.jsonl")]
    assert methods[:3] == ["initialize", "initialized", "textDocument/didOpen"]
    assert methods[-2:] == ["shutdown", "exit"]
    init = read_log(tmp_path / "fake.jsonl")[0]["params"]
    assert init["rootUri"] == path_to_uri(tmp_path)
    assert init["capabilities"]["general"]["positionEncodings"] == ["utf-8", "utf-16", "utf-32"]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-32", "none"])
def test_positions_are_utf8_for_every_encoding(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
    encoding: str,
) -> None:
    m = make_manager(fake_spec(encoding=encoding))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", TEXT)
    ev = wait_diags(recorder, uri, n=2)
    assert ev.diagnostics[0]["range"] == r(1, 16, 1, 21)
    # Hover on "error" at a UTF-8 column: the server sees its own units, we get UTF-8 back.
    h = m.hover(uri, p(1, 18)).result(TIMEOUT)
    assert h is not None
    server_col = {"utf-8": 18, "utf-16": 12, "utf-32": 11, "none": 12}[encoding]
    assert h["contents"] == {"kind": "plaintext", "value": f"error@1:{server_col}"}
    assert h.get("range") == r(1, 16, 1, 21)


# -- document sync --------------------------------------------------------------------------
EDITS: list[tuple[int, int, str, str]] = [
    (0, 0, "", "# żółw 😀\n"),  # insert a line with non-ASCII text
    (1, 4, "1", "42"),  # replace on what is now line 1
    (0, 2, "żółw", "turtle"),  # replace non-ASCII by ASCII
    (2, 0, "żółć 😀 = error\n", ""),  # delete a whole line
    (1, 6, "\n", "\r\n"),  # CRLF line break
    (1, 6, "\r", ""),  # break the CRLF apart again
    (0, 9, "😀", "😀😀"),  # after the emoji: utf-16 columns differ
]
EXPECTED = "# turtle 😀😀\nx = 42\nerror\n"


@pytest.mark.parametrize(
    ("encoding", "sync"), [("utf-16", 2), ("utf-8", 2), ("utf-32", 2), ("utf-16", 1)]
)
def test_sync_full_and_incremental(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
    encoding: str,
    sync: int,
) -> None:
    m = make_manager(fake_spec(encoding=encoding, sync=sync), change_debounce=10)
    uri = doc_uri(tmp_path)
    m.open(uri, "python", TEXT)
    wait_diags(recorder, uri)
    for edit in EDITS[:3]:
        m.change(uri, *edit)
    m.change_many(uri, EDITS[3:])
    # The request flushes the pending (debounced) changes first.
    state = server_state(m, uri)
    assert state == {"text": EXPECTED, "version": 2}
    changes = [
        msg
        for msg in read_log(tmp_path / "fake.jsonl")
        if msg.get("method") == "textDocument/didChange"
    ]
    assert len(changes) == 1  # one batched notification
    content = changes[0]["params"]["contentChanges"]
    assert len(content) == (len(EDITS) if sync == 2 else 1)


def test_debounced_changes_are_sent_without_requests(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(), change_debounce=0.05)
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "")
    wait_diags(recorder, uri, n=0)
    for i, ch in enumerate("error"):
        m.change(uri, 0, i, "", ch)
    ev = wait_diags(recorder, uri, n=1)
    assert ev.version == 2


def test_mismatched_edit_asks_for_resync(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec())
    uri = doc_uri(tmp_path)
    m.open(uri, "python", TEXT)
    wait_diags(recorder, uri)
    m.change(uri, 0, 0, "y", "z")  # the text there is "x"
    ev = recorder.wait(ResyncNeededEvent, timeout=TIMEOUT)
    assert ev.uri == uri
    m.change(uri, 0, 0, "x", "ignored until resync")
    m.resync(uri, "fresh error\n")
    assert server_state(m, uri)["text"] == "fresh error\n"
    m.change(uri, 0, 0, "fresh", "new")
    assert server_state(m, uri)["text"] == "new error\n"


def test_save_close_and_reopen(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(save={"includeText": True}))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "a\n")
    wait_diags(recorder, uri)
    m.change(uri, 0, 1, "", "b")
    m.save(uri)
    m.close(uri)
    wait_diags(recorder, uri, n=0)
    states = m.execute_command("fake.state").result(TIMEOUT)
    assert uri not in states
    log = read_log(tmp_path / "fake.jsonl")
    saves = [x["params"] for x in log if x.get("method") == "textDocument/didSave"]
    assert saves == [{"textDocument": {"uri": uri}, "text": "ab\n"}]
    m.open(uri, "python", "error")
    wait_diags(recorder, uri, n=1)


# -- requests -------------------------------------------------------------------------------
def test_completion_defaults_and_resolve(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec())
    uri = doc_uri(tmp_path)
    m.open(uri, "python", TEXT)
    lst = m.completion(uri, p(1, 18), {"triggerKind": 1}).result(TIMEOUT)
    assert lst is not None and lst["isIncomplete"] is False
    first, second = lst["items"]
    assert "itemDefaults" not in lst
    assert first.get("textEdit") == {"range": r(1, 16, 1, 21), "newText": "żółw"}
    assert first.get("data") == {"d": 1}
    assert second.get("data") == {"own": True}
    resolved = m.completion_resolve(first).result(TIMEOUT)
    assert resolved.get("detail") == "resolved żółw"
    assert resolved.get("textEdit") == {"range": r(1, 16, 1, 21), "newText": "żółw"}
    # An unknown (copied) item is returned unchanged.
    assert m.completion_resolve(dict(first)).result(TIMEOUT) == first  # type: ignore[arg-type]


def test_signature_help_label_offsets_become_utf8(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec())
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "f(")
    sh = m.signature_help(uri, p(0, 2)).result(TIMEOUT)
    assert sh is not None
    params = sh["signatures"][0].get("parameters") or []
    assert params[0]["label"] == [2, 9]  # "żółw" is 4 utf-16 units, 7 UTF-8 bytes
    assert params[1]["label"] == "b"


def test_definition_into_a_file_that_is_not_open(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    tmp_path: Path,
) -> None:
    other = tmp_path / "other.py"
    other.write_text("# zażółć\nżółw = 1\n", encoding="utf-8")
    target = {"uri": path_to_uri(other), "range": r(1, 0, 1, 4)}  # utf-16 units
    m = make_manager(fake_spec(definition_target=target))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", TEXT)
    locs = m.definition(uri, p(0, 0)).result(TIMEOUT)
    assert locs == [{"uri": path_to_uri(other), "range": r(1, 0, 1, 7)}]


def test_result_uris_use_the_ui_spelling(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    tmp_path: Path,
) -> None:
    uri = doc_uri(tmp_path)
    other_spelling = uri[: -len("a.py")] + "%61.py"  # like basedpyright's file:///c%3A/…
    target = {"uri": other_spelling, "range": r(0, 0, 0, 1)}
    m = make_manager(fake_spec(definition_target=target))
    m.open(uri, "python", TEXT)
    assert m.definition(uri, p(0, 0)).result(TIMEOUT) == [{"uri": uri, "range": r(0, 0, 0, 1)}]


def test_references_formatting_symbols_rename(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec())
    uri = doc_uri(tmp_path)
    m.open(uri, "python", TEXT)
    refs = m.references(uri, p(2, 0)).result(TIMEOUT)
    assert [x["range"] for x in refs] == [r(1, 16, 1, 21), r(2, 0, 2, 5)]
    edits = m.formatting(uri, {"tabSize": 4, "insertSpaces": True}).result(TIMEOUT)
    assert edits == [{"range": r(4, 0, 4, 0), "newText": "# formatted\n"}]
    syms = m.document_symbols(uri).result(TIMEOUT)
    assert [s["range"] for s in syms] == [r(1, 16, 1, 21), r(2, 0, 2, 5)]  # type: ignore[index]
    ws = m.workspace_symbols("q").result(TIMEOUT)
    assert ws == [{"name": "q", "kind": 12, "location": {"uri": "file:///x"}}]
    prep = m.prepare_rename(uri, p(1, 17)).result(TIMEOUT)
    assert prep == {"range": r(1, 16, 1, 21), "placeholder": "error"}
    edit = m.rename(uri, p(1, 17), "oops").result(TIMEOUT)
    assert edit is not None
    (tde,) = edit.get("documentChanges") or []
    assert [e["range"] for e in tde["edits"]] == [r(1, 16, 1, 21), r(2, 0, 2, 5)]  # type: ignore[typeddict-item]


def test_code_actions_route_diagnostics_and_resolve(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec())
    uri = doc_uri(tmp_path)
    m.open(uri, "python", TEXT)
    ev = wait_diags(recorder, uri, n=2)
    actions = m.code_actions(uri, r(1, 17, 1, 17)).result(TIMEOUT)
    assert [a["title"] for a in actions] == ["fix 1", "cmd"]
    fix = actions[0]
    assert fix.get("diagnostics") == [ev.diagnostics[0]]
    resolved = m.code_action_resolve(fix).result(TIMEOUT)  # type: ignore[arg-type]
    changes = (resolved.get("edit") or {}).get("changes") or {}
    assert changes[uri] == [{"range": r(1, 16, 1, 21), "newText": "fixed"}]
    # Explicit diagnostics from the event go back to the server as its originals.
    actions = m.code_actions(uri, r(0, 0, 3, 0), diagnostics=ev.diagnostics).result(TIMEOUT)
    assert actions[0]["title"] == "fix 2"
    sent = [
        x["params"]["context"]["diagnostics"]
        for x in read_log(tmp_path / "fake.jsonl")
        if x.get("method") == "textDocument/codeAction"
    ]
    assert sent[-1][0]["range"] == r(1, 10, 1, 15)  # utf-16 units, as published
    assert sent[-1][0]["data"] == {"n": 0}


def test_cancel_and_timeout(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(), request_timeout=0.5)
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "slow\n")
    fut = m.hover(uri, p(0, 1))
    with pytest.raises(TimeoutError):
        fut.result(TIMEOUT)
    m.configure(request_timeout=10)
    fut = m.hover(uri, p(0, 1))
    wait_until(
        lambda: (
            sum(x.get("method") == "textDocument/hover" for x in read_log(tmp_path / "fake.jsonl"))
            == 2
        )
    )
    assert fut.cancel()
    wait_until(
        lambda: (
            sum(x.get("method") == "$/cancelRequest" for x in read_log(tmp_path / "fake.jsonl"))
            == 2
        )
    )
    with pytest.raises(concurrent.futures.CancelledError):
        fut.result(TIMEOUT)
    assert m.hover(uri, p(5, 0)).result(TIMEOUT) is None


def test_slow_starting_server_delays_requests_by_the_timeout_only(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(init_delay=3), request_timeout=0.3)
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error")
    t0 = time.monotonic()
    assert m.hover(uri, p(0, 1)).result(TIMEOUT) is None
    assert time.monotonic() - t0 < 2


def test_execute_unknown_command(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec())
    m.open(doc_uri(tmp_path), "python", "")
    with pytest.raises(ResponseError):
        m.execute_command("nobody.has.this").result(TIMEOUT)


# -- server → client ------------------------------------------------------------------------
def test_apply_edit_round_trip_through_the_ui(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec())
    uri = doc_uri(tmp_path)
    m.open(uri, "python", TEXT)
    recorder.on_event = lambda e: e.reply(True) if isinstance(e, ApplyEditRequest) else None
    edit = {"changes": {uri: [{"range": r(1, 10, 1, 15), "newText": "fine"}]}}
    res = m.execute_command("fake.applyEdit", [edit]).result(TIMEOUT)
    assert res == {"applied": True}
    ev = recorder.wait(ApplyEditRequest, timeout=TIMEOUT)
    assert ev.label == "fake"
    assert ev.edit == {"changes": {uri: [{"range": r(1, 16, 1, 21), "newText": "fine"}]}}

    recorder.on_event = lambda e: (
        e.reply(False, "read-only") if isinstance(e, ApplyEditRequest) else None
    )
    res = m.execute_command("fake.applyEdit", [edit]).result(TIMEOUT)
    assert res == {"applied": False, "failureReason": "read-only"}


def test_apply_edit_for_an_old_version_is_refused_and_stamps_tell_the_text(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec())
    uri = doc_uri(tmp_path)
    m.open(uri, "python", TEXT, stamp=10)
    m.change(uri, 0, 0, "", "# ", stamp=11)  # version 2 once sent
    recorder.on_event = lambda e: e.reply(True) if isinstance(e, ApplyEditRequest) else None

    def versioned(version: int) -> dict[str, Any]:
        doc = {"uri": uri, "version": version}
        return {
            "documentChanges": [
                {"textDocument": doc, "edits": [{"range": r(0, 0, 0, 0), "newText": "x"}]}
            ]
        }

    res = m.execute_command("fake.applyEdit", [versioned(1)]).result(TIMEOUT)
    assert res == {"applied": False, "failureReason": "a.py: the file changed — run it again"}
    assert recorder.of(ApplyEditRequest) == []  # never offered to the UI
    res = m.execute_command("fake.applyEdit", [versioned(2)]).result(TIMEOUT)
    assert res == {"applied": True}
    ev = recorder.wait(ApplyEditRequest, timeout=TIMEOUT)
    assert ev.stamps == {uri: 11}  # the UI applies it only while its text is still that one


def test_stale_document_versions(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    runtime: AsyncRuntime,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec())
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "abc\n", stamp=1)

    def stale(version: int | None, u: str = uri) -> str | None:
        edit = {"documentChanges": [{"textDocument": {"uri": u, "version": version}, "edits": []}]}

        async def check() -> str | None:
            return m._stale(edit)  # pyright: ignore[reportPrivateUsage]

        return runtime.submit(check()).result(TIMEOUT)

    assert stale(1) is None
    assert stale(None) is None  # no version: nothing to compare
    assert stale(0) == "a.py: the file changed — run it again"
    assert stale(7, doc_uri(tmp_path, "b.py")) is None  # not open: the file on disk is meant


def test_show_message_request_configuration_and_unknown_requests(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    settings = {"python": {"analysis": {"mode": "x"}}, "other": 1}
    m = make_manager(fake_spec(settings=settings))
    m.open(doc_uri(tmp_path), "python", "")
    recorder.on_event = lambda e: (
        e.reply(e.actions[1]) if isinstance(e, ShowMessageRequest) else None
    )
    assert m.execute_command("fake.showMessageRequest").result(TIMEOUT) == {"title": "B"}
    cfg = m.execute_command(
        "fake.configuration", ["python.analysis", "other", "missing", None]
    ).result(TIMEOUT)
    assert cfg == [{"mode": "x"}, 1, None, settings]
    err = m.execute_command("fake.unknownRequest").result(TIMEOUT)
    assert err["error"]["code"] == -32601


def test_progress_log_and_show_message_events(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec())
    m.open(doc_uri(tmp_path), "python", "")
    assert m.execute_command("fake.progress").result(TIMEOUT) == "progressed"
    recorder.wait(ProgressEvent, lambda e: e.kind == "end", TIMEOUT)
    kinds = [(e.kind, e.title, e.percentage) for e in recorder.of(ProgressEvent)]
    assert kinds == [("begin", "Indexing", 0), ("report", None, 50), ("end", None, None)]
    assert m.execute_command("fake.log").result(TIMEOUT) == "logged"
    assert recorder.wait(LogMessageEvent, timeout=TIMEOUT).message == "a log line"
    assert recorder.wait(ShowMessageEvent, timeout=TIMEOUT).type == T.MessageType.Warning


def test_watched_files_are_filtered_by_registered_globs(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec())
    m.open(doc_uri(tmp_path), "python", "")
    watchers = [
        {"globPattern": "**/*.[z-a]"},  # cannot be compiled: matches nothing, breaks nothing
        {"globPattern": {"pattern": "*.py"}},  # malformed (no baseUri): the same
        {"globPattern": "**/*.toml"},
        {"globPattern": {"baseUri": path_to_uri(tmp_path / "sub"), "pattern": "*.py"}, "kind": 4},
    ]
    assert m.execute_command("fake.register", watchers).result(TIMEOUT) == "registered"
    m.files_changed(
        [
            (path_to_uri(tmp_path / "pyproject.toml"), T.FileChangeType.Changed),
            (path_to_uri(tmp_path / "a.txt"), T.FileChangeType.Changed),
            (path_to_uri(tmp_path / "sub" / "x.py"), T.FileChangeType.Changed),  # kind: delete only
            (path_to_uri(tmp_path / "sub" / "y.py"), T.FileChangeType.Deleted),
            (path_to_uri(tmp_path / "z.py"), T.FileChangeType.Deleted),
        ]
    )
    m.execute_command("fake.state").result(TIMEOUT)  # a round trip: the notification arrived
    sent = [
        x["params"]["changes"]
        for x in read_log(tmp_path / "fake.jsonl")
        if x.get("method") == "workspace/didChangeWatchedFiles"
    ]
    assert sent == [
        [
            {"uri": path_to_uri(tmp_path / "pyproject.toml"), "type": 2},
            {"uri": path_to_uri(tmp_path / "sub" / "y.py"), "type": 3},
        ]
    ]


# -- crashes, restarts ----------------------------------------------------------------------
def test_crash_restart_reopens_documents_then_gives_up(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_mod, "RESTART_BACKOFF", 0.05)
    m = make_manager(fake_spec())
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error")
    wait_diags(recorder, uri, n=1)
    for attempt in (1, 2):
        with pytest.raises((ConnectionError, ResponseError)):
            m.execute_command("fake.crash").result(TIMEOUT)
        crashed = recorder.wait(
            ServerStateEvent,
            lambda e, n=attempt: (
                e.state == "crashed"
                and len([x for x in recorder.of(ServerStateEvent) if x.state == "crashed"]) == n
            ),
            TIMEOUT,
        )
        assert crashed.will_restart
        assert "exited with code 3" in crashed.message
        wait_until(lambda: m.server_states()["fake"] == "running", TIMEOUT)
        assert server_state(m, uri)["text"] == "error"  # re-opened after the restart
    cleared = [e for e in recorder.of(DiagnosticsEvent) if not e.diagnostics]
    assert len(cleared) >= 2  # diagnostics of the dead server are withdrawn
    with pytest.raises((ConnectionError, ResponseError)):
        m.execute_command("fake.crash").result(TIMEOUT)
    final = recorder.wait(
        ServerStateEvent, lambda e: e.state == "crashed" and not e.will_restart, TIMEOUT
    )
    assert "gave up" in final.message
    assert m.server_states()["fake"] == "crashed"


def test_crash_on_start_is_retried(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_mod, "RESTART_BACKOFF", 0.05)
    counter = tmp_path / "count.txt"
    counter.write_text("2")
    m = make_manager(fake_spec(crash_on_start=str(counter)))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error")
    wait_diags(recorder, uri, n=1)
    states = [e.state for e in recorder.of(ServerStateEvent)]
    # each attempt: spawned ("initializing", the process runs) before it crashed / got ready
    assert states == [
        *("starting", "initializing", "crashed") * 2,
        *("starting", "initializing", "running"),
    ]


def test_missing_command(
    make_manager: Callable[..., LspManager],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    spec = ServerSpec("ghost", ("no-such-language-server-xyz",), ("python",))
    m = make_manager(spec, search_path=str(tmp_path))
    m.open(doc_uri(tmp_path), "python", "")
    ev = recorder.wait(ServerStateEvent, timeout=TIMEOUT)
    # not installed is its own state, not a crash
    assert (ev.state, ev.will_restart) == ("missing", False)
    assert "not found" in ev.message and "uv tool install" in ev.message
    assert "lsp.servers.ghost.command" in ev.message
    assert m.hover(doc_uri(tmp_path), p(0, 0)).result(TIMEOUT) is None


def test_stderr_flood_does_not_block(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(stderr_noise=3000))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error")
    wait_diags(recorder, uri, n=1)


# -- several servers ------------------------------------------------------------------------
def test_routing_with_two_servers(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    first = fake_spec("one", disabled_features=frozenset({"hover"}), encoding="utf-8")
    second = fake_spec("two", encoding="utf-32", capabilities={"documentFormattingProvider": False})
    m = make_manager(first, second)
    uri = doc_uri(tmp_path)
    m.open(uri, "python", TEXT)
    d1 = wait_diags(recorder, uri, server="one", n=2)
    d2 = wait_diags(recorder, uri, server="two", n=2)
    assert d1.diagnostics[0]["range"] == d2.diagnostics[0]["range"] == r(1, 16, 1, 21)
    h = m.hover(uri, p(1, 18)).result(TIMEOUT)  # "one" has hover disabled → "two" answers
    assert h is not None and h["contents"] == {"kind": "plaintext", "value": "error@1:11"}
    actions = m.code_actions(uri, r(1, 17, 1, 17)).result(TIMEOUT)
    assert [a["title"] for a in actions] == ["fix 1", "cmd", "fix 1", "cmd"]  # merged
    edits = m.formatting(uri, {"tabSize": 4, "insertSpaces": True}).result(TIMEOUT)
    assert len(edits) == 1  # only "one" formats
    log = read_log(tmp_path / "one.jsonl")
    assert [x for x in log if x.get("method") == "textDocument/hover"] == []


def test_update_specs_settings_and_restart(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    spec = fake_spec(settings={"a": 1})
    m = make_manager(spec)
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error")
    wait_diags(recorder, uri, n=1)
    m.update_specs([ServerSpec(**{**spec.__dict__, "settings": {"a": 2}})])
    assert m.execute_command("fake.configuration", ["a"]).result(TIMEOUT) == [2]
    log = read_log(tmp_path / "fake.jsonl")
    assert {"settings": {"a": 2}} in [
        x["params"] for x in log if x.get("method") == "workspace/didChangeConfiguration"
    ]
    pid_runs = len([e for e in recorder.of(ServerStateEvent) if e.state == "running"])
    new_cmd = (*spec.command, "--restarted")
    restarted_at = len(recorder.events)
    m.update_specs([ServerSpec(**{**spec.__dict__, "command": new_cmd})])
    wait_until(
        lambda: (
            len([e for e in recorder.of(ServerStateEvent) if e.state == "running"]) == pid_runs + 1
        ),
        TIMEOUT,
    )
    assert server_state(m, uri)["text"] == "error"
    wait_until(  # the restarted server published its problem again
        lambda: any(
            isinstance(e, DiagnosticsEvent) and len(e.diagnostics) == 1
            for e in recorder.events[restarted_at:]
        ),
        TIMEOUT,
    )
    seen = len(recorder.events)
    m.update_specs([])
    recorder.wait(ServerStateEvent, lambda e: e.state == "stopped" and e.message == "", TIMEOUT)
    assert m.server_states() == {}
    # the removed server's problems go with it (before: they stayed in the editor for good)
    later = [e for e in recorder.events[seen:] if isinstance(e, DiagnosticsEvent)]
    assert any(e.uri == uri and e.server == "fake" and e.diagnostics == [] for e in later)


def test_settings_overlay_without_restart(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    spec = fake_spec(settings={"basedpyright": {"analysis": {"extraPaths": ["typings"]}}})
    other = fake_spec("other", languages=("cpp",))
    m = make_manager(spec, other)
    m.set_overlay("docker", {"basedpyright": {"analysis": {"extraPaths": ["/cache/0"]}}})
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error")  # started after the overlay: it is there from the start
    wait_diags(recorder, uri, n=1)
    got = m.execute_command("fake.configuration", ["basedpyright.analysis"]).result(TIMEOUT)
    assert got == [{"extraPaths": ["typings", "/cache/0"]}]
    runs = len([e for e in recorder.of(ServerStateEvent) if e.state == "running"])
    m.set_overlay("docker", {"basedpyright": {"analysis": {"extraPaths": ["/cache/1"]}}})
    got = m.execute_command("fake.configuration", ["basedpyright.analysis"]).result(TIMEOUT)
    assert got == [{"extraPaths": ["typings", "/cache/1"]}]
    m.set_overlay("docker", None)
    got = m.execute_command("fake.configuration", ["basedpyright.analysis"]).result(TIMEOUT)
    assert got == [{"extraPaths": ["typings"]}]
    changes = [
        x["params"]["settings"]["basedpyright"]["analysis"]["extraPaths"]
        for x in read_log(tmp_path / "fake.jsonl")
        if x.get("method") == "workspace/didChangeConfiguration"
    ]
    assert changes == [["typings", "/cache/1"], ["typings"]]
    assert len([e for e in recorder.of(ServerStateEvent) if e.state == "running"]) == runs
    assert not (tmp_path / "other.jsonl").exists()  # a C++ server: never started, untouched


def test_a_files_own_language_id_is_announced(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    tmp_path: Path,
) -> None:
    spec = fake_spec("js", languages=("javascript",))
    m = make_manager(spec)
    js, ts = doc_uri(tmp_path, "x.js"), doc_uri(tmp_path, "y.ts")
    m.open(js, "javascript", "let x;\n")
    m.open(ts, "javascript", "let y: number;\n")

    def opens() -> list[dict[str, Any]]:
        log = read_log(tmp_path / "js.jsonl") if (tmp_path / "js.jsonl").exists() else []
        return [x for x in log if x.get("method") == "textDocument/didOpen"]

    wait_until(lambda: len(opens()) == 2, TIMEOUT)
    opened = {
        x["params"]["textDocument"]["uri"]: x["params"]["textDocument"]["languageId"]
        for x in opens()
    }
    assert opened == {js: "javascript", ts: "typescript"}  # one syntax, TS announced as TS


# -- pull diagnostics (LSP 3.17 textDocument/diagnostic) ----------------------------------------
def pulls(tmp_path: Path, name: str = "fake") -> list[dict[str, Any]]:
    return [
        x
        for x in read_log(tmp_path / f"{name}.jsonl")
        if x.get("method") == "textDocument/diagnostic"
    ]


def settle(m: LspManager) -> None:
    """A round trip to the server, then a moment for answers still on their way."""
    m.execute_command("fake.state").result(TIMEOUT)
    time.sleep(0.3)


def test_pull_full_report_is_emitted_like_a_push(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(pull=True))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", TEXT)
    ev = wait_diags(recorder, uri, n=2)
    assert ev.version == 1
    assert [d["range"]["start"] for d in ev.diagnostics] == [p(*ERR1_UTF8), p(2, 0)]
    log = read_log(tmp_path / "fake.jsonl")
    init = next(x for x in log if x.get("method") == "initialize")
    caps = init["params"]["capabilities"]
    assert caps["textDocument"]["diagnostic"] == {
        "dynamicRegistration": False,
        "relatedDocumentSupport": False,
    }
    assert caps["workspace"]["diagnostics"] == {"refreshSupport": True}
    (req,) = pulls(tmp_path)
    assert req["params"] == {"textDocument": {"uri": uri}}  # no previousResultId yet
    # typing: debounced didChange, then one pull with the previous result id
    m.change(uri, 2, 5, "", "!")
    m.change(uri, 2, 6, "", "!")
    wait_until(lambda: len(pulls(tmp_path)) == 2)
    settle(m)
    assert len(pulls(tmp_path)) == 2  # two edits, one debounced change, one pull
    assert pulls(tmp_path)[1]["params"]["previousResultId"] == "v1"
    m.change(uri, 0, 0, "x", "error")
    ev = wait_diags(recorder, uri, n=3)
    assert ev.version == 3


def test_pull_unchanged_report_keeps_the_old_items(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(pull=True))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error\n")
    wait_diags(recorder, uri, n=1)
    m.save(uri)  # the text did not change: the server answers "unchanged"
    wait_until(lambda: len(pulls(tmp_path)) == 2)
    settle(m)
    assert pulls(tmp_path)[1]["params"]["previousResultId"] == "v1"
    assert len(recorder.of(DiagnosticsEvent)) == 1  # nothing replaced, nothing cleared
    assert len(m.checked_by(uri)) == 1


def test_checked_by_names_the_servers_that_answered_for_the_current_text(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    spec = fake_spec(pull=True)
    m = make_manager(spec)
    uri = doc_uri(tmp_path)
    assert m.checked_by(uri) == frozenset()  # not open
    m.open(uri, "python", "error\n")
    wait_diags(recorder, uri, n=1)
    wait_until(lambda: m.checked_by(uri) == {spec.name})
    # an edit that changes no diagnostic: the same list again is an answer too
    m.change(uri, 1, 0, "", "x = 1\n")
    wait_until(lambda: len(pulls(tmp_path)) == 2)
    settle(m)
    assert len(recorder.of(DiagnosticsEvent)) == 1
    assert m.checked_by(uri) == {spec.name}
    m.close(uri)
    settle(m)
    assert m.checked_by(uri) == frozenset()


def test_pull_is_cancelled_by_a_newer_change(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(pull=True))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "hang error\n")  # the fake never answers a pull for "hang"
    wait_until(lambda: len(pulls(tmp_path)) == 1)
    first = pulls(tmp_path)[0]["id"]
    m.change(uri, 0, 0, "hang", "fine")
    ev = wait_diags(recorder, uri, n=1)
    assert ev.version == 2
    cancels = [
        x["params"]["id"]
        for x in read_log(tmp_path / "fake.jsonl")
        if x.get("method") == "$/cancelRequest"
    ]
    assert cancels == [first]
    assert len(recorder.of(DiagnosticsEvent)) == 1  # the outdated pull published nothing


def test_pull_again_on_workspace_diagnostic_refresh(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(pull=True))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error\n")
    wait_diags(recorder, uri, n=1)
    assert m.execute_command("fake.refresh").result(TIMEOUT) == "ok"  # the client answered it
    wait_until(lambda: len(pulls(tmp_path)) == 2)
    assert pulls(tmp_path)[1]["params"]["previousResultId"] == "v1"


def test_pull_error_is_not_fatal(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(pull=True, pull_error=True))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error\n")
    wait_until(lambda: len(pulls(tmp_path)) == 1)
    settle(m)
    assert recorder.of(DiagnosticsEvent) == []
    assert m.server_states() == {"fake": "running"}
    m.change(uri, 0, 0, "", "x")  # the next change pulls again
    wait_until(lambda: len(pulls(tmp_path)) == 2)


def test_server_that_pulls_and_pushes_emits_once(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(pull=True, push_too=True))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error\n")
    wait_diags(recorder, uri, n=1)
    wait_until(lambda: len(pulls(tmp_path)) == 1)
    settle(m)
    assert len(recorder.of(DiagnosticsEvent)) == 1  # the pull repeated the push: no duplicate


def test_push_only_server_is_never_pulled(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec())
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error\n")
    wait_diags(recorder, uri, n=1)
    m.change(uri, 0, 0, "", "x")
    m.save(uri)
    wait_diags(recorder, uri, n=0)  # "xerror" is no longer the word
    assert pulls(tmp_path) == []


# -- TypeScript: tsc --lsp needs TypeScript 7 -------------------------------------------------
def make_fake_tsc(
    tmp_path: Path, version: str, config: Path | None = None, dest: Path | None = None
) -> Path:
    """A ``tsc`` (``tsc.cmd`` on Windows) in its own folder: ``--version`` prints
    ``Version <version>``, anything else runs the fake server; every call is appended to
    ``calls.txt`` next to it. Returns the folder (the search path)."""
    from lsp_helpers import FAKE_SERVER

    bin_dir = dest if dest is not None else tmp_path / "tscbin"
    bin_dir.mkdir(parents=True)
    server = f'"{sys.executable}" "{FAKE_SERVER}" "{config}"' if config else "exit 1"
    if sys.platform == "win32":
        (bin_dir / "tsc.cmd").write_text(
            "@echo off\r\n"
            'echo %*>>"%~dp0calls.txt"\r\n'
            f'if "%1"=="--version" (echo Version {version}& exit /b 0)\r\n'
            f"{server}\r\n",
            encoding="utf-8",
        )
    else:
        script = bin_dir / "tsc"
        script.write_text(
            "#!/bin/sh\n"
            'echo "$@" >> "$(dirname "$0")/calls.txt"\n'
            f'if [ "$1" = "--version" ]; then echo "Version {version}"; exit 0; fi\n'
            f"exec {server}\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
    return bin_dir


def tsc_calls(bin_dir: Path) -> list[str]:
    f = bin_dir / "calls.txt"
    return [x.strip() for x in f.read_text().splitlines()] if f.exists() else []


def tsc_spec() -> ServerSpec:
    return ServerSpec("typescript", ("tsc", "--lsp", "--stdio"), ("python",))


def test_tsc_before_7_is_reported_not_started(
    make_manager: Callable[..., LspManager], recorder: Recorder, tmp_path: Path
) -> None:
    bin_dir = make_fake_tsc(tmp_path, "6.0.3")
    m = make_manager(tsc_spec(), search_path=str(bin_dir))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "x\n")
    ev = recorder.wait(ServerStateEvent, lambda e: e.state == "missing", TIMEOUT)
    assert "TypeScript 6.0.3" in ev.message and "TypeScript 7" in ev.message
    assert "npm install --save-dev typescript@latest" in ev.message
    assert "lsp.servers.typescript.command" in ev.message
    assert ev.will_restart is False
    m.open(doc_uri(tmp_path, "b.py"), "python", "y\n")  # no second check, no start
    time.sleep(0.5)
    assert tsc_calls(bin_dir) == ["--version"]
    assert [e.state for e in recorder.of(ServerStateEvent)].count("missing") == 1


def test_tsc_7_starts_and_is_checked_once(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"pull": True}), encoding="utf-8")
    bin_dir = make_fake_tsc(tmp_path, "7.0.2", cfg)
    m = make_manager(tsc_spec(), search_path=str(bin_dir))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error\n")  # the .cmd / script starts the fake server, which pulls
    recorder.wait(ServerStateEvent, lambda e: e.state == "running", TIMEOUT)
    wait_diags(recorder, uri, server="typescript", n=1)
    assert tsc_calls(bin_dir) == ["--version", "--lsp --stdio"]
    m.stop().result(TIMEOUT)
    m.open(uri, "python", "error\n")  # a restart of the same manager reuses the answer
    recorder.wait(ServerStateEvent, lambda e: e.state == "running", TIMEOUT)
    assert tsc_calls(bin_dir).count("--version") == 1


def test_tsc_with_an_unreadable_version_is_tried_anyway(
    make_manager: Callable[..., LspManager], recorder: Recorder, tmp_path: Path
) -> None:
    cfg = tmp_path / "cfg.json"
    cfg.write_text("{}", encoding="utf-8")
    bin_dir = make_fake_tsc(tmp_path, "unknown", cfg)
    m = make_manager(tsc_spec(), search_path=str(bin_dir))
    m.open(doc_uri(tmp_path), "python", "x\n")
    recorder.wait(ServerStateEvent, lambda e: e.state == "running", TIMEOUT)


def test_a_server_for_the_typescript_wire_id_serves_only_those_files(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(languages=("typescript",)))
    js, ts = doc_uri(tmp_path, "a.js"), doc_uri(tmp_path, "a.ts")
    m.open(js, "javascript", "error\n")  # one syntax, announced as "javascript": not its file
    time.sleep(0.3)
    assert m.server_states() == {"fake": "stopped"} and recorder.events == []
    m.open(ts, "javascript", "error\n")
    wait_diags(recorder, ts, n=1)
    assert [x for x in recorder.of(DiagnosticsEvent) if x.uri == js] == []
    log = read_log(tmp_path / "fake.jsonl")
    opened = [x["params"]["textDocument"] for x in log if x.get("method") == "textDocument/didOpen"]
    assert [(d["uri"], d["languageId"]) for d in opened] == [(ts, "typescript")]


# -- pull diagnostics: hardening ---------------------------------------------------------------
def pull_prev(tmp_path: Path) -> list[str | None]:
    return [x["params"].get("previousResultId") for x in pulls(tmp_path)]


def test_pull_after_close_and_reopen_starts_without_a_previous_result(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(pull=True))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error\n")
    wait_diags(recorder, uri, n=1)
    m.close(uri)
    wait_diags(recorder, uri, n=0)  # closing clears the problems
    m.open(uri, "python", "error\n")
    wait_until(lambda: len(pulls(tmp_path)) == 2)
    assert pull_prev(tmp_path) == [None, None]
    wait_until(lambda: len(recorder.of(DiagnosticsEvent)) >= 3)  # shown again, not "unchanged"


def test_pull_result_ids_are_forgotten_when_the_server_restarts(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(pull=True))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error\n")
    wait_diags(recorder, uri, n=1)
    with contextlib.suppress(Exception):  # the server dies before it answers
        m.execute_command("fake.crash").result(TIMEOUT)
    wait_until(lambda: len(pulls(tmp_path)) == 2, 30)  # restarted, document reopened, pulled
    assert pull_prev(tmp_path) == [None, None]


def test_an_answer_for_older_text_is_dropped(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(pull=True))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "late error\n")  # the fake answers this pull after 0.5 s
    wait_until(lambda: len(pulls(tmp_path)) == 1)
    m.change(uri, 0, 0, "late", "soon")  # newer text: answered at once
    ev = wait_diags(recorder, uri, n=1)
    time.sleep(0.8)  # the late answer for version 1 would be here by now
    assert ev.version == 2
    assert [e.version for e in recorder.of(DiagnosticsEvent)] == [2]


@pytest.mark.parametrize(
    "result",
    [None, {}, {"kind": "full"}, {"kind": "full", "items": "x"}, {"kind": "other"}, [], 7],
)
def test_a_malformed_pull_report_is_ignored(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
    result: Any,
) -> None:
    m = make_manager(fake_spec(pull=True, pull_result=result))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error\n")
    wait_until(lambda: len(pulls(tmp_path)) == 1)
    settle(m)
    assert recorder.of(DiagnosticsEvent) == []
    assert m.server_states() == {"fake": "running"}
    m.change(uri, 0, 0, "", "x")  # and the next pull still happens
    wait_until(lambda: len(pulls(tmp_path)) == 2)


@pytest.mark.parametrize(
    "error",
    [
        {"code": -32801, "message": "content modified"},
        {"code": -32802, "message": "cancelled", "data": {"retriggerRequest": True}},
    ],
)
def test_a_pull_is_repeated_once_after_content_modified_or_server_cancelled(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
    error: dict[str, Any],
) -> None:
    m = make_manager(fake_spec(pull=True, pull_errors=[error]))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error\n")
    wait_diags(recorder, uri, n=1)
    assert len(pulls(tmp_path)) == 2


@pytest.mark.parametrize(
    "errors",
    [
        [{"code": -32603, "message": "boom"}],
        [{"code": -32802, "message": "cancelled", "data": {"retriggerRequest": False}}],
        [{"code": -32801, "message": "a"}, {"code": -32801, "message": "b"}],  # only once
    ],
)
def test_other_pull_errors_are_not_repeated(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
    errors: list[dict[str, Any]],
) -> None:
    m = make_manager(fake_spec(pull=True, pull_errors=errors))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error\n")
    wait_until(lambda: len(pulls(tmp_path)) >= 1)
    settle(m)
    assert len(pulls(tmp_path)) == min(len(errors), 2)  # the retry happened only where allowed
    assert recorder.of(DiagnosticsEvent) == []


def test_a_burst_of_diagnostic_refreshes_pulls_once(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(pull=True))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "error\n")
    wait_diags(recorder, uri, n=1)
    assert m.execute_command("fake.refresh_burst").result(TIMEOUT) == "ok"
    wait_until(lambda: len(pulls(tmp_path)) == 2)
    settle(m)
    assert len(pulls(tmp_path)) == 2  # five refreshes, one pull


def test_untrusted_folder_never_runs_its_own_node_modules_tsc(
    make_manager: Callable[..., LspManager], recorder: Recorder, tmp_path: Path
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    bin_dir = make_fake_tsc(tmp_path, "6.0.3", dest=project / "node_modules" / ".bin")
    elsewhere = tmp_path / "empty"
    elsewhere.mkdir()
    m = make_manager(tsc_spec(), search_path=str(elsewhere), trusted=False, root=project)
    m.open(doc_uri(project), "python", "x\n")
    ev = recorder.wait(ServerStateEvent, lambda e: e.state == "missing", TIMEOUT)
    assert "npm install" in ev.message
    time.sleep(0.5)
    assert tsc_calls(bin_dir) == []  # not even `tsc --version`
    m.set_trusted(True)  # now it is the project's own choice
    recorder.wait(ServerStateEvent, lambda e: "TypeScript 6.0.3" in e.message, TIMEOUT)
    assert tsc_calls(bin_dir) == ["--version"]


def test_retry_missing_forgets_the_tsc_version_and_the_give_up(
    make_manager: Callable[..., LspManager], recorder: Recorder, tmp_path: Path
) -> None:
    bin_dir = make_fake_tsc(tmp_path, "6.0.3")
    m = make_manager(tsc_spec(), search_path=str(bin_dir))
    uri = doc_uri(tmp_path)
    m.open(uri, "python", "x\n")
    recorder.wait(ServerStateEvent, lambda e: e.state == "missing", TIMEOUT)
    assert "LSP: Restart Language Servers" in recorder.of(ServerStateEvent)[-1].message
    m.close(uri)
    m.open(uri, "python", "x\n")  # without a restart: still given up, no second check
    time.sleep(0.5)
    assert tsc_calls(bin_dir) == ["--version"]
    m.retry_missing()
    m.close(uri)
    m.open(uri, "python", "x\n")
    wait_until(lambda: tsc_calls(bin_dir) == ["--version", "--version"])


def test_completion_triggers_are_those_of_the_servers_for_that_file(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(languages=("typescript",)))
    ts = doc_uri(tmp_path, "a.ts")
    m.open(ts, "javascript", "x\n")
    recorder.wait(ServerStateEvent, lambda e: e.state == "running", TIMEOUT)
    assert m.trigger_characters("javascript", ts)[0] == frozenset(".")
    assert m.trigger_characters("javascript", doc_uri(tmp_path, "a.js")) == (
        frozenset(),
        frozenset(),
    )
    assert m.trigger_characters("javascript")[0] == frozenset(".")  # no file: the syntax


def test_wait_stopped_after_a_server_was_removed(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    recorder: Recorder,
    tmp_path: Path,
) -> None:
    """A language pack being uninstalled waits for its servers."""
    m = make_manager(fake_spec())
    m.open(doc_uri(tmp_path), "python", "x = 1\n")
    recorder.wait(ServerStateEvent, lambda e: e.state == "running", TIMEOUT)
    assert m.wait_stopped({"other"}, 5).result(TIMEOUT) is True  # nothing of it was running
    m.update_specs([])
    assert m.wait_stopped({"fake"}, 5).result(TIMEOUT) is True
    assert m.server_states() == {}


def _config_notifications(tmp_path: Path) -> list[dict[str, Any]]:
    return [
        x
        for x in read_log(tmp_path / "fake.jsonl")
        if x.get("method") == "workspace/didChangeConfiguration"
    ]


def test_dynamic_registration_of_configuration_sends_the_settings_once(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec(settings={"a": 1}))
    m.open(doc_uri(tmp_path), "python", "")
    m.execute_command("fake.state").result(TIMEOUT)
    before = len(_config_notifications(tmp_path))
    # another registration: nothing is sent
    assert m.execute_command("fake.register_method", ["textDocument/hover"]).result(TIMEOUT)
    m.execute_command("fake.state").result(TIMEOUT)
    assert len(_config_notifications(tmp_path)) == before
    # didChangeConfiguration: the answer first, then the settings, once
    assert m.execute_command("fake.register_method", ["workspace/didChangeConfiguration"]).result(
        TIMEOUT
    )
    m.execute_command("fake.state").result(TIMEOUT)
    log = read_log(tmp_path / "fake.jsonl")
    sent = [i for i, x in enumerate(log) if x.get("method") == "workspace/didChangeConfiguration"]
    assert len(sent) == before + 1 and log[sent[-1]]["params"] == {"settings": {"a": 1}}
    answered = [i for i, x in enumerate(log) if "method" not in x and x.get("result") is None]
    assert answered and max(i for i in answered if i < sent[-1]) < sent[-1]
    assert any(
        "method" not in x and "id" in x and "result" in x for x in log[sent[-1] - 3 : sent[-1]]
    )


def test_dynamic_registration_of_configuration_without_settings_sends_nothing(
    make_manager: Callable[..., LspManager],
    fake_spec: Callable[..., ServerSpec],
    tmp_path: Path,
) -> None:
    m = make_manager(fake_spec())
    m.open(doc_uri(tmp_path), "python", "")
    before = len(_config_notifications(tmp_path))
    assert m.execute_command("fake.register_method", ["workspace/didChangeConfiguration"]).result(
        TIMEOUT
    )
    m.execute_command("fake.state").result(TIMEOUT)
    assert len(_config_notifications(tmp_path)) == before
