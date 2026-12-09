"""Sans-IO DBGp, the protocol of Xdebug (https://xdebug.org/docs/dbgp): framing, command
lines and the value of a ``<property>``.

Xdebug connects to the IDE and sends ``<length> NUL <xml> NUL`` packets; the IDE answers
with command lines ``name -i <transaction> -a value … [-- base64(data)] NUL``. Every command
gets one ``<response>`` with the same ``transaction_id`` — for ``run`` and the step commands
only when the script stops again.
"""

from __future__ import annotations

import base64
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

_NS = re.compile(r"^\{[^}]*\}")


class DbgpError(Exception):
    """An ``<error>`` response."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message or f"DBGp error {code}")
        self.code = code


def _strip_namespaces(el: ET.Element) -> ET.Element:
    for node in el.iter():
        node.tag = _NS.sub("", node.tag)
        for key in [k for k in node.attrib if k.startswith("{")]:
            node.attrib[_NS.sub("", key)] = node.attrib.pop(key)
    return el


#: the largest packet taken from a peer (a property page with ``max_data`` is far smaller)
MAX_PACKET_BYTES = 16 * 1024 * 1024
MAX_LENGTH_DIGITS = 12  # a length prefix is a short decimal number


class PacketTooLarge(Exception):
    """The peer announced (or sent) more than :data:`MAX_PACKET_BYTES`: not Xdebug, or
    hostile — the connection is dropped."""


class PacketParser:
    """Splits the stream from Xdebug into XML documents (namespaces removed). Raises
    :class:`PacketTooLarge` instead of buffering without bound: anything that reaches the
    port can send data (the whole LAN when ``hostname`` is ``0.0.0.0``)."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[ET.Element]:
        self._buf += data
        out: list[ET.Element] = []
        while True:
            first = self._buf.find(b"\0")
            if first < 0:
                if len(self._buf) > MAX_LENGTH_DIGITS:  # no length prefix is this long
                    self._buf.clear()
                    raise PacketTooLarge("no packet length in the stream")
                return out
            try:
                length = int(self._buf[:first]) if first <= MAX_LENGTH_DIGITS else -1
            except ValueError:
                length = -1
            if length < 0:
                del self._buf[: first + 1]  # not a length: resynchronise at the next NUL
                continue
            if length > MAX_PACKET_BYTES:
                self._buf.clear()
                raise PacketTooLarge(f"a packet of {length} bytes")
            end = first + 1 + length
            if len(self._buf) < end + 1:
                return out
            body = bytes(self._buf[first + 1 : end])
            del self._buf[: end + 1]
            try:
                out.append(_strip_namespaces(ET.fromstring(body)))
            except ET.ParseError:
                continue


def _arg(value: object) -> str:
    text = str(value)
    if text and not re.search(r'[\s"\\\0]', text):
        return text
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\0", "\\0") + '"'


def command(
    name: str, transaction: int, args: dict[str, object] | None = None, data: str = ""
) -> bytes:
    """One command line: ``args`` maps a flag letter to its value (``None`` values are left
    out), ``data`` goes base64 encoded after ``--``."""
    parts = [name, "-i", str(transaction)]
    for flag, value in (args or {}).items():
        if value is not None:
            parts += [f"-{flag}", _arg(value)]
    line = " ".join(parts)
    if data:
        line += " -- " + base64.b64encode(data.encode("utf-8")).decode("ascii")
    return line.encode("utf-8") + b"\0"


def check(response: ET.Element) -> ET.Element:
    """``response``, or :class:`DbgpError` when it carries an ``<error>``."""
    err = response.find("error")
    if err is not None:
        raise DbgpError(int(err.get("code", "0") or 0), (err.findtext("message") or "").strip())
    return response


def text_of(el: ET.Element) -> str:
    """The text of an element, decoded when ``encoding="base64"``."""
    raw = el.text or ""
    if el.get("encoding") == "base64":
        try:
            return base64.b64decode(raw).decode("utf-8", "replace")
        except ValueError:
            return raw
    return raw


@dataclass(frozen=True, slots=True)
class Property:
    """A PHP value as the debugger shows it."""

    name: str
    fullname: str
    type: str  # the DAP "type": int, string, array, the class name …
    value: str
    children: int  # how many child properties it has (0: a scalar)
    inline: tuple[Property, ...] = ()  # the children Xdebug already sent
    page_size: int = 0


def _child_text(el: ET.Element, tag: str) -> str | None:
    child = el.find(tag)
    return text_of(child) if child is not None else None


def parse_property(el: ET.Element) -> Property:
    """A ``<property>`` (also in Xdebug's extended form, with name / value as child tags)."""
    name = el.get("name") or _child_text(el, "name") or ""
    fullname = el.get("fullname") or _child_text(el, "fullname") or name
    kind = el.get("type", "")
    classname = el.get("classname") or _child_text(el, "classname") or ""
    count = int(el.get("numchildren", "0") or 0) if el.get("children") == "1" else 0
    value_el = el.find("value")
    raw = text_of(value_el) if value_el is not None else text_of(el)
    if kind == "string":
        value = '"' + raw.replace("\\", "\\\\").replace('"', '\\"') + '"'
    elif kind == "bool":
        value = "true" if raw == "1" else "false"
    elif kind == "null":
        value = "null"
    elif kind == "uninitialized":
        value = "uninitialized"
    elif kind == "array":
        value = f"array({el.get('numchildren', '0')})"
    elif kind == "object":
        value = classname or "object"
    elif kind == "resource":
        value = raw or "resource"
    else:
        value = raw
    inline = tuple(parse_property(c) for c in el.findall("property"))
    return Property(
        name=name,
        fullname=fullname,
        type=classname if kind == "object" and classname else kind,
        value=value,
        children=count,
        inline=inline,
        page_size=int(el.get("pagesize", "0") or 0),
    )


# -- file URIs ---------------------------------------------------------------------------------
def path_to_uri(path: str) -> str:
    """``/srv/app/a.php`` → ``file:///srv/app/a.php``; ``C:\\app\\a.php`` → ``file:///C:/app/a.php``."""
    p = path.replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", p):
        return "file:///" + p[:2] + quote(p[2:])
    if p.startswith("//"):  # UNC
        return "file:" + quote(p)
    return "file://" + quote(p)


def uri_to_path(uri: str) -> str:
    """The path of a ``file://`` URI as the debuggee wrote it (forward slashes; a Windows
    drive without the leading slash); other URIs (``dbgp://``, ``xdebug://``) unchanged."""
    parts = urlsplit(uri)
    if parts.scheme != "file":
        return uri
    path = unquote(parts.path)
    if parts.netloc and parts.netloc != "localhost":
        return f"//{parts.netloc}{path}"
    if re.match(r"^/[A-Za-z]:", path):
        return path[1:]
    return path


def _norm(path: str) -> str:
    return path.replace("\\", "/").rstrip("/")


def _is_windows_path(path: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:[\\/]", path)) or path.startswith("\\\\")


@dataclass(frozen=True, slots=True)
class PathMap:
    """Where the debuggee's folders are on this machine (a container, a remote host):
    ``pairs`` are ``(remote root, local root)``, the longest matching root wins."""

    pairs: tuple[tuple[str, str], ...] = ()

    @staticmethod
    def from_launch(value: object) -> PathMap:
        """``[{"localRoot": …, "remoteRoot": …}]`` (as for Python) or ``{remote: local}``
        (as in VS Code's PHP Debug)."""
        pairs: list[tuple[str, str]] = []
        if isinstance(value, dict):
            pairs = [(str(r), str(lo)) for r, lo in value.items()]
        elif isinstance(value, list):
            for m in value:
                if isinstance(m, dict) and m.get("localRoot") and m.get("remoteRoot"):
                    pairs.append((str(m["remoteRoot"]), str(m["localRoot"])))
        pairs = [(_norm(r), _norm(lo)) for r, lo in pairs]
        return PathMap(tuple(sorted(pairs, key=lambda p: -len(p[0]))))

    def to_local(self, remote: str) -> str:
        r = _norm(remote)
        for remote_root, local_root in self.pairs:
            fold = _is_windows_path(remote_root)
            a, b = (r.lower(), remote_root.lower()) if fold else (r, remote_root)
            if a == b or a.startswith(b + "/"):
                local = local_root + r[len(remote_root) :]
                return (
                    local.replace("/", os.sep)
                    if _is_windows_path(local) or os.sep == "\\"
                    else local
                )
        return remote.replace("/", "\\") if _is_windows_path(remote) and os.sep == "\\" else remote

    def is_local(self, path: str, roots: tuple[str, ...] = ()) -> bool:
        """Is ``path`` (a local path, as :meth:`to_local` gives it) inside a mapped local
        root or one of ``roots`` (the project, the script's folder)? What the debuggee
        names is opened as a tab only then. With nothing to compare with (no mapping, no
        project) every path counts."""
        allowed = [lo for _, lo in self.pairs] + [_norm(r) for r in roots if r]
        if not allowed:
            return True
        p = _norm(os.path.normpath(path))
        for root in allowed:
            r = _norm(os.path.normpath(root))
            fold = _is_windows_path(r) or os.sep == "\\"
            a, b = (p.lower(), r.lower()) if fold else (p, r)
            if a == b or a.startswith(b + "/"):
                return True
        return False

    def to_remote(self, local: str) -> str:
        lo = _norm(local)
        for remote_root, local_root in sorted(self.pairs, key=lambda p: -len(p[1])):
            fold = _is_windows_path(local_root) or os.sep == "\\"
            a, b = (lo.lower(), local_root.lower()) if fold else (lo, local_root)
            if a == b or a.startswith(b + "/"):
                return remote_root + lo[len(local_root) :]
        return lo
