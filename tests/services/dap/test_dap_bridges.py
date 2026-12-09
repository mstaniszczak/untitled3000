"""The PHP / Node.js debug bridges without PHP or Node: DBGp, the inspector helpers, the
adapters' launch arguments, the built-in configurations."""

from __future__ import annotations

import base64
import os
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from untitled3000.core.launch import (
    LaunchConfig,
    LaunchError,
    default_configs,
    parse_launch,
    starter_text,
)
from untitled3000.core.settings_scope import is_machine_key
from untitled3000.services.dap import web
from untitled3000.services.dap.adapters import ProjectContext, get_adapter, known_types
from untitled3000.services.dap.bridges import dbgp, node
from untitled3000.services.dap.bridges.php import _HIT, _VARIABLE
from untitled3000.services.dap.config import DebugSettings


def _packet(xml: str) -> bytes:
    body = xml.encode()
    return str(len(body)).encode() + b"\0" + body + b"\0"


# == DBGp ======================================================================================
def test_packets_are_split_whatever_the_chunks() -> None:
    init = '<init xmlns="urn:debugger_protocol_v1" fileuri="file:///srv/a.php"/>'
    resp = '<response xmlns:xdebug="https://xdebug.org/dbgp/xdebug" status="break"/>'
    data = _packet(init) + _packet(resp)
    parser = dbgp.PacketParser()
    out: list[ET.Element] = []
    for i in range(len(data)):
        out += parser.feed(data[i : i + 1])
    assert [el.tag for el in out] == ["init", "response"]  # namespaces are gone
    assert out[0].get("fileuri") == "file:///srv/a.php"
    assert [el.tag for el in dbgp.PacketParser().feed(b"junk\0" + _packet(resp))] == ["response"]


def test_a_peer_cannot_grow_the_buffer_without_bound() -> None:
    """Anything that reaches the port can send data: an absurd length, or no length at
    all, ends the connection instead of being buffered."""
    with pytest.raises(dbgp.PacketTooLarge, match="bytes"):
        dbgp.PacketParser().feed(str(dbgp.MAX_PACKET_BYTES + 1).encode() + b"\0<x")
    assert dbgp.PacketParser().feed(b"9" * 40 + b"\0") == []  # not a length: skipped
    parser = dbgp.PacketParser()
    with pytest.raises(dbgp.PacketTooLarge, match="no packet length"):
        for _ in range(100):
            parser.feed(b"A" * 1000)  # never a NUL
    assert parser.feed(_packet("<response/>"))[0].tag == "response"  # emptied, usable
    big = "<response>" + "x" * 100_000 + "</response>"  # a large packet is still fine
    assert dbgp.PacketParser().feed(_packet(big))[0].tag == "response"


def test_command_lines() -> None:
    assert dbgp.command("run", 7) == b"run -i 7\0"
    line = dbgp.command(
        "breakpoint_set", 3, {"t": "line", "f": "file:///a b.php", "n": 4, "h": None}, "$a > 1"
    )
    data = base64.b64encode(b"$a > 1").decode()
    assert line == f'breakpoint_set -i 3 -t line -f "file:///a b.php" -n 4 -- {data}\0'.encode()
    assert (
        dbgp.command("property_get", 1, {"n": '$a["k"]'})
        == rb'property_get -i 1 -n "$a[\"k\"]"' + b"\0"
    )


def test_error_responses_raise() -> None:
    ok = ET.fromstring('<response status="break"/>')
    assert dbgp.check(ok) is ok
    bad = ET.fromstring(
        '<response><error code="206"><message>parse error</message></error></response>'
    )
    with pytest.raises(dbgp.DbgpError, match="parse error") as e:
        dbgp.check(bad)
    assert e.value.code == 206


def test_properties() -> None:
    text = base64.b64encode("zażółć".encode()).decode()
    el = ET.fromstring(
        '<property name="$o" fullname="$o" type="object" classname="App\\Entity\\User" '
        'children="1" numchildren="3" pagesize="100">'
        '<property name="name" fullname="$o-&gt;name" type="string" encoding="base64">'
        f"{text}</property>"
        '<property name="active" fullname="$o-&gt;active" type="bool">1</property>'
        '<property name="tags" fullname="$o-&gt;tags" type="array" children="1" numchildren="2"/>'
        "</property>"
    )
    prop = dbgp.parse_property(el)
    assert (prop.value, prop.type, prop.children) == ("App\\Entity\\User", "App\\Entity\\User", 3)
    name, active, tags = prop.inline
    assert (name.value, name.type, name.fullname) == ('"zażółć"', "string", "$o->name")
    assert (active.value, tags.value, tags.children) == ("true", "array(2)", 2)
    null = dbgp.parse_property(ET.fromstring('<property name="$n" type="null"/>'))
    assert (null.value, null.children) == ("null", 0)


def test_file_uris() -> None:
    assert dbgp.path_to_uri("/srv/my app/a.php") == "file:///srv/my%20app/a.php"
    assert dbgp.path_to_uri("C:\\www\\a.php") == "file:///C:/www/a.php"
    assert dbgp.uri_to_path("file:///srv/my%20app/a.php") == "/srv/my app/a.php"
    assert dbgp.uri_to_path("file:///C:/www/a.php") == "C:/www/a.php"
    assert dbgp.uri_to_path("dbgp://1") == "dbgp://1"


def test_path_mappings() -> None:
    m = dbgp.PathMap.from_launch({"/var/www/html": "/home/me/app", "/var/www/html/vendor": "/v"})

    def local(path: str) -> str:  # a mapped path is a path of this machine: its separators
        return path.replace("/", os.sep)

    assert m.to_local("/var/www/html/src/A.php") == local("/home/me/app/src/A.php")
    assert m.to_local("/var/www/html/vendor/x.php") == local("/v/x.php")  # the longest root wins
    assert m.to_local("/var/www/htmlx/a.php") == "/var/www/htmlx/a.php"
    assert m.to_remote("/home/me/app/src/A.php") == "/var/www/html/src/A.php"
    assert m.to_remote("/elsewhere/a.php") == "/elsewhere/a.php"
    as_list = dbgp.PathMap.from_launch([{"localRoot": "/home/me/app", "remoteRoot": "/app/"}])
    assert as_list.to_remote("/home/me/app/a.php") == "/app/a.php"
    assert dbgp.PathMap.from_launch(None).to_local("/a.php") == "/a.php"


def test_frames_open_only_files_of_the_project_or_the_mapped_folders() -> None:
    m = dbgp.PathMap.from_launch({"/var/www/html": "/home/me/app"})
    assert m.is_local(m.to_local("/var/www/html/src/A.php"))
    assert not m.is_local(m.to_local("/etc/passwd"))
    assert not m.is_local("/home/me/app/../.ssh/id_rsa")
    assert not m.is_local("/home/me/application/a.php")  # a sibling, not inside
    assert m.is_local("/srv/tools/x.php", ("/srv/tools", ""))  # the project / the cwd
    assert dbgp.PathMap().is_local("/anything.php")  # nothing to compare with
    assert not dbgp.PathMap().is_local("/etc/passwd", ("/home/me/app",))
    win = dbgp.PathMap.from_launch({"/app": "C:\\Work\\App"})
    assert win.is_local("c:\\work\\app\\src\\a.php")
    assert not win.is_local("C:\\Windows\\win.ini")


def test_php_expressions() -> None:
    for text in ("$a", '$a["k"][0]', "$this->items", "A\\B::$c", "$a->b['x']"):
        assert _VARIABLE.match(text), text
    for text in ("$a + 1", "count($a)", "$a[$i]", "foo"):
        assert not _VARIABLE.match(text), text
    assert _HIT.match(" >= 3").groups() == (">=", "3")  # type: ignore[union-attr]
    assert _HIT.match("5").groups() == (None, "5")  # type: ignore[union-attr]
    assert _HIT.match("often") is None


# == the V8 inspector ==========================================================================
def test_node_urls() -> None:
    assert node.file_url("C:\\app\\my file.js") == "file:///C:/app/my%20file.js"
    assert node.url_to_path("file:///C:/app/my%20file.js") == "C:\\app\\my file.js"
    assert node.url_to_path("node:internal/modules/cjs/loader") is None
    import re

    pattern = re.compile(node.url_pattern("C:\\App\\a.js"))
    assert pattern.match("file:///c:/app/A.js") and not pattern.match("file:///c:/app/a.jsx")
    if sys.platform != "win32":
        assert node.file_url("/srv/app/a.js") == "file:///srv/app/a.js"
        assert node.url_to_path("file:///srv/my%20app/a.js") == "/srv/my app/a.js"
        exact = re.compile(node.url_pattern("/srv/app/a.js"))
        assert exact.match("file:///srv/app/a.js") and not exact.match("file:///srv/app/A.js")


def test_node_values() -> None:
    assert node.describe({"type": "string", "value": 'a"b'}) == '"a\\"b"'
    assert node.describe({"type": "number", "value": 1.5}) == "1.5"
    assert node.describe({"type": "number", "unserializableValue": "NaN"}) == "NaN"
    assert node.describe({"type": "undefined"}) == "undefined"
    assert node.describe({"type": "object", "subtype": "null", "value": None}) == "null"
    arr = {
        "type": "object",
        "subtype": "array",
        "className": "Array",
        "description": "Array(2)",
        "preview": {"subtype": "array", "properties": [{"value": "1"}, {"value": "2"}]},
    }
    assert node.describe(arr) == "Array(2) [1, 2]" and node.type_of(arr) == "Array"
    obj = {
        "type": "object",
        "description": "Object",
        "preview": {"overflow": True, "properties": [{"name": "x", "value": "1"}]},
    }
    assert node.describe(obj) == "{x: 1, …}"
    fn = {"type": "function", "description": "function add(a, b) {\n  return a + b;\n}"}
    assert node.describe(fn) == "function add(a, b) {"


def test_node_logpoints_never_stop() -> None:
    assert node._log_expression("total {total}!") == (
        '(console.log("total " + String(total) + "!"), false)'
    )


# == adapters ==================================================================================
def _tool(folder: Path, name: str) -> str:
    """An executable ``name`` in ``folder``: its path as ``shutil.which`` reports it (on
    Windows the extension comes from ``PATHEXT``: ``php.EXE`` for a file ``php.exe``)."""
    folder.mkdir(parents=True, exist_ok=True)
    exe = folder / (name + (".exe" if sys.platform == "win32" else ""))
    exe.write_text("")
    exe.chmod(0o755)
    found = shutil.which(name, path=str(folder))
    assert found is not None and os.path.normcase(found) == os.path.normcase(str(exe))
    return found


def test_registry_and_settings() -> None:
    assert {"php", "node"} <= set(known_types())
    assert isinstance(get_adapter("php"), web.PhpAdapter)
    assert isinstance(get_adapter("node"), web.NodeAdapter)
    assert is_machine_key("debug.php_path") and is_machine_key("debug.node_path")
    from untitled3000.__main__ import FROZEN_PYTHON_MODULES

    assert web.bridge_modules() <= FROZEN_PYTHON_MODULES  # an installed build can run them


def test_php_launch_arguments(tmp_path: Path) -> None:
    php = _tool(tmp_path / "bin", "php")
    script = tmp_path / "a.php"
    script.write_text("<?php")
    cfg = LaunchConfig(
        "Run",
        type="php",
        program=str(script),
        args=("x",),
        env={"APP_ENV": "dev", "GONE": None},
        extra={"runtimeArgs": ["-dmemory_limit=-1"], "xdebugSettings": {"max_depth": 3}},
    )
    project = ProjectContext(tmp_path, search_path=str(tmp_path / "bin"))
    p = web.PhpAdapter().prepare(cfg, DebugSettings(), project)
    assert p.command.argv == (sys.executable, "-m", "untitled3000.services.dap.bridges.php")  # type: ignore[union-attr]
    assert p.request == "launch" and p.notes == (f"php: {php}",)
    a = p.arguments
    assert (a["program"], a["args"], a["cwd"]) == (str(script), ["x"], str(tmp_path))
    assert a["runtimeExecutable"] == php and a["runtimeArgs"] == ["-dmemory_limit=-1"]
    assert a["env"] == {"APP_ENV": "dev", "GONE": None} and a["stopOnEntry"] is False
    assert a["xdebugSettings"] == {"max_depth": 3} and "port" not in a

    other = _tool(tmp_path / "php84", "php")
    by_setting = web.PhpAdapter().prepare(cfg, DebugSettings(php_path=other), project)
    assert os.path.normcase(by_setting.arguments["runtimeExecutable"]) == os.path.normcase(other)
    with pytest.raises(LaunchError, match="php not found: install PHP"):
        web.PhpAdapter().prepare(cfg, DebugSettings(), ProjectContext(tmp_path, search_path=""))
    with pytest.raises(LaunchError, match=r"debug\.php_path"):
        web.PhpAdapter().prepare(cfg, DebugSettings(php_path=str(tmp_path / "no")), project)
    missing = LaunchConfig("Run", type="php", program=str(tmp_path / "no.php"))
    with pytest.raises(LaunchError, match="program not found"):
        web.PhpAdapter().prepare(missing, DebugSettings(), project)


def test_php_listens_without_a_program_and_needs_no_php(tmp_path: Path) -> None:
    cfg = LaunchConfig(
        "Listen",
        type="php",
        port=9003,
        extra={"hostname": "0.0.0.0", "pathMappings": {"/var/www/html": str(tmp_path) + "/"}},
    )
    p = web.PhpAdapter().prepare(cfg, DebugSettings(), ProjectContext(tmp_path, search_path=""))
    a = p.arguments
    assert p.request == "launch" and "program" not in a and "runtimeExecutable" not in a
    assert (a["port"], a["hostname"]) == (9003, "0.0.0.0")
    assert a["pathMappings"] == {"/var/www/html": str(tmp_path)}
    bad = LaunchConfig("Listen", type="php", extra={"pathMappings": "x"})
    with pytest.raises(LaunchError, match="pathMappings"):
        web.PhpAdapter().prepare(bad, DebugSettings(), ProjectContext(tmp_path))


def test_node_arguments(tmp_path: Path) -> None:
    exe = _tool(tmp_path / "bin", "node")
    script = tmp_path / "a.js"
    script.write_text("")
    project = ProjectContext(tmp_path, search_path=str(tmp_path / "bin"))
    cfg = LaunchConfig("Run", type="node", program=str(script), cwd=str(tmp_path / "sub"))
    p = web.NodeAdapter().prepare(cfg, DebugSettings(stop_on_entry=True), project)
    assert p.command.argv[-1] == "untitled3000.services.dap.bridges.node"  # type: ignore[union-attr]
    a = p.arguments
    assert (a["program"], a["runtimeExecutable"], a["cwd"]) == (str(script), exe, cfg.cwd)
    assert a["stopOnEntry"] is True and p.request == "launch"

    attach = LaunchConfig("A", type="node", request="attach", host="127.0.0.1", port=9230)
    p = web.NodeAdapter().prepare(attach, DebugSettings(), ProjectContext(None, search_path=""))
    assert p.request == "attach"
    assert (p.arguments["address"], p.arguments["port"]) == ("127.0.0.1", 9230)
    with pytest.raises(LaunchError, match="program"):
        web.NodeAdapter().prepare(LaunchConfig("R", type="node"), DebugSettings(), project)
    bad = LaunchConfig("R", type="node", program=str(script), extra={"runtimeArgs": "--x"})
    with pytest.raises(LaunchError, match="runtimeArgs"):
        web.NodeAdapter().prepare(bad, DebugSettings(), project)


# == launch.json ===============================================================================
def test_launch_json_rules_for_php_and_node() -> None:
    text = """{"configurations": [
        {"name": "Listen", "type": "php", "request": "launch", "port": 9000},
        {"name": "Attach", "type": "node", "request": "attach"},
        {"name": "Py", "type": "python", "request": "launch"},
        {"name": "Bad", "type": "php", "request": "launch", "port": "x"},
    ]}"""
    lf = parse_launch(text, known_types=("python", "php", "node"))
    listen, attach = lf.configs
    assert (listen.program, listen.port) == (None, 9000)
    assert (attach.request, attach.port) == ("attach", None)
    assert sorted(e.config or "" for e in lf.errors) == ["Bad", "Py"]


def test_built_in_configurations_follow_the_project(tmp_path: Path) -> None:
    assert not [c for c in default_configs(tmp_path) if c.type in ("php", "node")]
    (tmp_path / "composer.json").write_text("{}")
    names = [c.name for c in default_configs(tmp_path)]
    assert names[:3] == ["PHP: Current File", "PHP: Listen for Xdebug", "Python: Current File"]
    (tmp_path / "package.json").write_text("{}")
    configs = default_configs(tmp_path)
    assert [c.name for c in configs][2:4] == ["Node: Current File", "Node: Attach (localhost:9229)"]
    assert all(c.builtin for c in configs)
    lf = parse_launch(starter_text(tmp_path), known_types=known_types())
    assert lf.errors == ()
    assert [(c.name, c.type, c.request, c.port) for c in lf.configs] == [
        (c.name, c.type, c.request, c.port) for c in configs
    ]
