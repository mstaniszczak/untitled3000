"""The protocol module: JSON-RPC parsing, tool schemas / argument checks, result and
notification shapes, ``file://`` URIs of target paths."""

from __future__ import annotations

import json

import pytest

from untitled3000.services.claude_bridge import protocol as P


def test_parse_requests_notifications_and_errors() -> None:
    m = P.parse_message('{"jsonrpc":"2.0","id":7,"method":"tools/list"}')
    assert m == P.Request(7, "tools/list", {})
    n = P.parse_message('{"jsonrpc":"2.0","method":"ide_connected","params":{"pid":3}}')
    assert n == P.Notification("ide_connected", {"pid": 3})
    r = P.parse_message('{"jsonrpc":"2.0","id":1,"result":{}}')
    assert isinstance(r, P.Response)
    with pytest.raises(P.ProtocolError) as e:
        P.parse_message("{not json")
    assert e.value.code == P.PARSE_ERROR
    with pytest.raises(P.ProtocolError) as e:
        P.parse_message('{"id": 3, "method": "x"}')
    assert (e.value.code, e.value.msg_id) == (P.INVALID_REQUEST, 3)
    with pytest.raises(P.ProtocolError) as e:
        P.parse_message('{"jsonrpc":"2.0","id":4,"method":"x","params":[1]}')
    assert e.value.code == P.INVALID_PARAMS


def test_responses_are_json_rpc() -> None:
    assert json.loads(P.response(1, {"a": 1})) == {"jsonrpc": "2.0", "id": 1, "result": {"a": 1}}
    err = json.loads(P.error_response("x", P.METHOD_NOT_FOUND, "nope", "d"))
    assert err["error"] == {"code": -32601, "message": "nope", "data": "d"}
    assert json.loads(P.notification("m", {"k": 1})) == {
        "jsonrpc": "2.0",
        "method": "m",
        "params": {"k": 1},
    }


def test_initialize_echoes_a_known_protocol_version() -> None:
    r = P.initialize_result({"protocolVersion": "2024-11-05"}, "0.1.0")
    assert r["protocolVersion"] == "2024-11-05"
    assert r["serverInfo"] == {"name": "untitled3000", "version": "0.1.0"}
    assert r["capabilities"]["tools"] == {"listChanged": True}
    assert (
        P.initialize_result({"protocolVersion": "1999"}, "x")["protocolVersion"]
        == (P.MCP_VERSIONS[0])
    )


def test_tool_list_follows_claudecode_nvim() -> None:
    names = [t["name"] for t in P.tools_list()["tools"]]
    assert names == [
        "openFile",
        "openDiff",
        "getCurrentSelection",
        "getLatestSelection",
        "getOpenEditors",
        "getWorkspaceFolders",
        "getDiagnostics",
        "checkDocumentDirty",
        "saveDocument",
        "closeAllDiffTabs",
    ]
    assert "close_tab" in P.TOOLS_BY_NAME  # callable, not listed
    diff = P.TOOLS_BY_NAME["openDiff"]
    assert diff.blocking
    assert diff.input_schema["required"] == [
        "old_file_path",
        "new_file_path",
        "new_file_contents",
        "tab_name",
    ]
    for t in P.tools_list()["tools"]:
        assert t["inputSchema"]["type"] == "object"


def test_argument_validation() -> None:
    spec = P.TOOLS_BY_NAME["openFile"]
    args = P.validate_arguments(spec, {"filePath": "/a", "startLine": 3, "extra": 1})
    assert args == {
        "filePath": "/a",
        "preview": False,
        "startLine": 3,
        "selectToEndOfLine": False,
        "makeFrontmost": True,
    }
    for bad in (
        {},
        {"filePath": 3},
        {"filePath": "/a", "startLine": 0},
        {"filePath": "/a", "startLine": True},
    ):
        with pytest.raises(P.ToolError) as e:
            P.validate_arguments(spec, bad)
        assert e.value.code == P.INVALID_PARAMS
    with pytest.raises(P.ToolError):
        P.validate_arguments(spec, [1])
    assert P.validate_arguments(P.TOOLS_BY_NAME["getOpenEditors"], None) == {}


def test_result_shapes() -> None:
    assert P.diff_saved("x\n") == {
        "content": [{"type": "text", "text": "FILE_SAVED"}, {"type": "text", "text": "x\n"}]
    }
    assert P.diff_rejected("t")["content"][0]["text"] == "DIFF_REJECTED"
    assert P.tab_closed()["content"][0]["text"] == "TAB_CLOSED"
    assert P.closed_all_diffs(2)["content"][0]["text"] == "CLOSED_2_DIFF_TABS"
    assert json.loads(P.failure("no")["content"][0]["text"]) == {"success": False, "message": "no"}
    details = json.loads(P.opened_file_details("/p/a.py", "python", 3)["content"][0]["text"])
    assert details == {
        "success": True,
        "filePath": "/p/a.py",
        "languageId": "python",
        "lineCount": 3,
    }


def test_selection_and_at_mention_notifications() -> None:
    p = P.selection_payload(text="abc", file_path="/home/me/a.py", start=(1, 0), end=(1, 3))
    assert p == {
        "text": "abc",
        "filePath": "/home/me/a.py",
        "fileUrl": "file:///home/me/a.py",
        "selection": {
            "start": {"line": 1, "character": 0},
            "end": {"line": 1, "character": 3},
            "isEmpty": False,
        },
    }
    caret = P.selection_payload(text="x", file_path="/a", start=(2, 1), end=(2, 1))
    assert caret["text"] == "" and caret["selection"]["isEmpty"]
    msg = json.loads(P.selection_changed(p))
    assert msg["method"] == "selection_changed" and "id" not in msg
    m = json.loads(P.at_mentioned("/home/me/a.py", 4, 9))
    assert m == {
        "jsonrpc": "2.0",
        "method": "at_mentioned",
        "params": {"filePath": "/home/me/a.py", "lineStart": 4, "lineEnd": 9},
    }
    assert json.loads(P.at_mentioned("/a", 4, None))["params"]["lineEnd"] == 4
    assert json.loads(P.at_mentioned("/a", None, None))["params"] == {"filePath": "/a"}


@pytest.mark.parametrize(
    ("path", "uri"),
    [
        ("/home/me/a b.py", "file:///home/me/a%20b.py"),
        ("C:\\Work\\zażółć.py", "file:///C:/Work/za%C5%BC%C3%B3%C5%82%C4%87.py"),
        ("\\\\server\\share\\x.py", "file://server/share/x.py"),
    ],
)
def test_file_uris(path: str, uri: str) -> None:
    assert P.file_uri(path) == uri
    back = P.uri_path(uri)
    assert back.replace("/", "\\") == path.replace("/", "\\") or back == path


def test_uri_path_accepts_vscode_spellings() -> None:
    assert P.uri_path("file:///c%3A/Work/x.py") == "C:/Work/x.py"
    assert P.uri_path("file://localhost/home/x") == "/home/x"
    assert P.uri_path("/plain/path") == "/plain/path"


@pytest.mark.parametrize("text", ["9" * 5000, "[" * 200_000])
def test_parse_message_hostile_json_is_a_parse_error(text: str) -> None:
    with pytest.raises(P.ProtocolError) as e:
        P.parse_message(text)
    assert e.value.code == P.PARSE_ERROR
