r"""Agent review threads: the model, anchoring, the reply tool's arguments, the prompt, the
Markdown export and the file form (pure, no wx, no I/O).

A **thread** is an anchor (a file, a side and lines of a diff, remembered by the lines'
content) plus an ordered list of **messages** by the user and by the agent. It generalises the
"ask the agent about a hunk" question of C6.6 (``origin == "ask"``). The design, the file format
(version 1, a contract) and the tool's schema are in ``docs/dev/review-assist.md``.

Everything that comes from the agent or from a file is **untrusted** text: it is cleaned
(:func:`~untitled3000.core.review.annotations.clean_text`) and cut, and a path must resolve
inside the project.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from untitled3000.core.review import guide as G
from untitled3000.core.review.annotations import clean_text, cut

VERSION = 1
#: the tool an agent calls to reply (``services/review/thread_tool.py``)
TOOL_NAME = "reply_review_thread"

#: longest message text taken (UTF-16 code units), the note cap minus a prefix
MAX_TEXT = G.MAX_NOTE_TEXT
MAX_MESSAGES = 100
#: agent replies accepted per user prompt
MAX_REPLIES = 3
#: lines kept as the display excerpt, and the longest line of it
MAX_EXCERPT_LINES = 40
MAX_EXCERPT_CHARS = 400
#: most lines a thread can be anchored to
MAX_ANCHOR_LINES = 500
#: how far (lines) from its place a moved block is searched
SEARCH_WINDOW = 2000
#: size of the thread so far in a prompt, and of one message in it
MAX_PROMPT_CONTEXT = 6000
MAX_PROMPT_MESSAGE = 1200
#: lines of the anchor in the Markdown export
MAX_EXPORT_LINES = 12
MAX_ERRORS = 8
#: the text of a first message nobody typed (a question whose text is unknown)
ASKED_IN_TERMINAL = "(asked in the terminal)"

type Side = Literal["new", "old"]
type Origin = Literal["comment", "ask"]

_ID = re.compile(r"[A-Za-z0-9_.:-]{1,32}")
_CP = re.compile(r"[A-Za-z0-9_.:-]{1,80}")


def valid_id(value: object) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


# -- the model -----------------------------------------------------------------------------------
@dataclass(slots=True)
class Message:
    """``author`` ``user`` or ``agent``; ``t``: unix seconds; ``about``: the lines an agent
    reply says it is about ``(path, start, end)``."""

    id: str
    author: str
    t: int
    text: str
    about: tuple[str, int, int] | None = None


@dataclass(slots=True)
class Scope:
    """``kind`` ``agent``: the diff of ``checkpoint`` (to ``until``: the next turn's start);
    ``file``: any diff of the file (``was``: the checkpoint it was made at, since pruned)."""

    kind: str = "file"
    checkpoint: str | None = None
    until: str | None = None
    was: str | None = None


@dataclass(slots=True)
class Thread:
    id: str
    origin: str
    path: str
    scope: Scope
    side: str
    start: int
    end: int
    digest: str
    lines: list[str]
    messages: list[Message] = field(default_factory=lambda: [])
    resolved: bool = False
    resolved_t: int | None = None
    created: int = 0
    updated: int = 0
    rev: int = 1

    @property
    def span(self) -> str:
        return str(self.start) if self.start == self.end else f"{self.start}-{self.end}"


def new_thread_id(taken: Callable[[str], bool], token: Callable[[int], str]) -> str:
    """``t`` + 8 hex digits no thread has (``token(n)``: ``secrets.token_hex``)."""
    while True:
        tid = "t" + token(4)
        if not taken(tid):
            return tid


def lines_digest(lines: Sequence[str]) -> str:
    """The contract of the anchor: ``sha256("u3k-review-thread-v1\0" + n + "\0" +
    part(line)...)``, 32 hex digits, ``part(s)`` = ``len(utf8(s)) ":" utf8(s)``."""
    h = hashlib.sha256()
    h.update(f"u3k-review-thread-v{VERSION}\0{len(lines)}\0".encode())
    for ln in lines:
        b = ln.encode("utf-8", "surrogatepass")
        h.update(str(len(b)).encode() + b":" + b)
    return h.hexdigest()[:32]


def side_lines(text: str | None) -> list[str] | None:
    """``text`` as lines (no line ends; None: that side does not exist)."""
    return [x.removesuffix("\r") for x in text.split("\n")] if text is not None else None


def clean_message(text: str) -> str:
    """A message typed by the user, made safe and cut to :data:`MAX_TEXT`."""
    return cut(clean_text(text, 10_000_000, multiline=True).strip(), MAX_TEXT)


def excerpt(lines: Sequence[str]) -> list[str]:
    return [clean_text(ln, MAX_EXCERPT_CHARS) for ln in lines[:MAX_EXCERPT_LINES]]


def make_thread(
    tid: str,
    origin: str,
    path: str,
    scope: Scope,
    side: str,
    start: int,
    lines: Sequence[str],
    first: Message,
    now: int | None = None,
) -> Thread:
    """A thread over ``lines`` (the text of lines ``start``..). ``ValueError``: nothing to
    anchor to or too many lines."""
    if not lines:
        raise ValueError("no lines")
    if len(lines) > MAX_ANCHOR_LINES:
        raise ValueError(f"at most {MAX_ANCHOR_LINES} lines can be commented on")
    t = int(time.time()) if now is None else now
    return Thread(
        tid,
        origin,
        path,
        scope,
        side,
        start,
        start + len(lines) - 1,
        lines_digest(lines),
        excerpt(lines),
        [first],
        created=t,
        updated=t,
    )


# -- placement -----------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Placement:
    """``kind``: ``placed`` (the lines are where they were), ``moved`` (found elsewhere),
    ``outdated`` (the code changed: ``start`` / ``end`` are the stored lines clamped into
    the file, ``current`` the text there now), ``gone`` (nothing to show it at)."""

    kind: str
    start: int
    end: int
    current: tuple[str, ...] = ()


def _prefix_matches(first: str, line: str) -> bool:
    """``line`` can be the line whose excerpt is ``first`` (excerpts are cut)."""
    if line == first:
        return True
    return clean_text(line, MAX_EXCERPT_CHARS) == first


def place(thread: Thread, side_lines: Sequence[str] | None) -> Placement:
    """Where ``thread`` belongs in a file whose lines on the thread's side are
    ``side_lines`` (None: that side does not exist). The search for a moved block compares the
    first line's text before it digests a candidate, so it costs a scan, not a hash per
    offset."""
    if side_lines is None or not side_lines:
        return Placement("gone", thread.start, thread.end)
    n = thread.end - thread.start + 1
    total = len(side_lines)
    lo = thread.start - 1
    if lo >= 0 and lo + n <= total and lines_digest(side_lines[lo : lo + n]) == thread.digest:
        return Placement("placed", thread.start, thread.end)
    found: list[int] = []
    a = max(0, lo - SEARCH_WINDOW)
    b = min(total - n, lo + SEARCH_WINDOW)
    first = thread.lines[0] if thread.lines else None
    for i in range(a, b + 1):
        if first is not None and not _prefix_matches(first, side_lines[i]):
            continue
        if lines_digest(side_lines[i : i + n]) == thread.digest:
            found.append(i)
            if len(found) > 1:
                break
    if len(found) == 1:
        return Placement("moved", found[0] + 1, found[0] + n)
    s = min(max(1, thread.start), total)
    e = min(max(s, thread.end), total)
    return Placement("outdated", s, e, tuple(side_lines[s - 1 : e]))


class PlaceCache:
    """Placements remembered per ``(thread anchor, text of the side)``: a diff tab refreshes
    often, the file text rarely changes, so a thread is searched once per version of the text
    (bounded, any thread may call)."""

    def __init__(self, size: int = 4096) -> None:
        self._size = size
        self._items: dict[tuple[object, ...], Placement] = {}
        self._lock = threading.Lock()

    def place(self, thread: Thread, text: str | None) -> Placement:
        """:func:`place` over ``text`` (the side's whole text, None: it does not exist); the
        text is split only on a miss."""
        key = (thread.digest, thread.start, thread.end, len(text or ""), hash(text))
        with self._lock:
            got = self._items.get(key)
        if got is not None:
            return got
        got = place(thread, side_lines(text))
        with self._lock:
            if len(self._items) >= self._size:
                self._items.pop(next(iter(self._items)))
            self._items[key] = got
        return got


#: the cache the diff tabs and the ask provider share
PLACEMENTS = PlaceCache()


# -- the reply tool ------------------------------------------------------------------------------
class ReplyError(ValueError):
    """A call that cannot be taken. ``errors``: short factual lines for the model."""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("; ".join(self.errors))


@dataclass(frozen=True, slots=True)
class Reply:
    thread_id: str
    text: str
    about: tuple[str, int, int] | None = None  # (rel path, start, end)
    path: str | None = None  # the editor's path of ``about``
    truncated: bool = False


def _quote(value: object) -> str:
    s = clean_text(value if isinstance(value, str) else repr(value), 40)
    return f" ({s!r})" if s else ""


def _line(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1 <= value <= G.MAX_LINE else None


def parse_reply(
    arguments: object,
    root: Path,
    to_host: Callable[..., Path],
    cwd: str | None = None,
    *,
    id_key: str = "thread_id",
    text_key: str = "text",
) -> Reply:
    """The :class:`Reply` of the tool's ``arguments``. Raises :class:`ReplyError` with every
    problem found (up to :data:`MAX_ERRORS`). ``id_key`` / ``text_key``: the argument names
    (``question_id`` / ``answer`` for the older tool)."""
    errors: list[str] = []
    if not isinstance(arguments, Mapping):
        raise ReplyError(["arguments must be an object"])
    args: Mapping[str, Any] = arguments

    tid = args.get(id_key)
    if not isinstance(tid, str) or not tid.strip():
        errors.append(f"{id_key} is required: the id the prompt carried")
        tid = ""
    else:
        tid = tid.strip()
        if not valid_id(tid):
            errors.append(f"{id_key} is not an id (letters, digits, _ . : -)")

    text = ""
    truncated = False
    if not isinstance(args.get(text_key), str):
        errors.append(f"{text_key} is required and must be a string")
    else:
        full = clean_text(args[text_key], 10_000_000, multiline=True).strip()
        text = cut(full, MAX_TEXT)
        truncated = text != full
        if not full:
            errors.append(f"{text_key} must not be empty")

    about: tuple[str, int, int] | None = None
    host_path: str | None = None
    raw_path = args.get("path")
    if raw_path is not None:
        start = _line(args.get("start"))
        end: int | None = None
        rel = ""
        try:
            path, rel = G.resolve_path(raw_path, root, to_host, cwd)
            host_path = str(path)
        except ValueError as e:
            errors.append(f"path{_quote(raw_path)}: {e}")
        if start is None:
            errors.append("start is required with a path: an integer line number >= 1")
        elif args.get("end") is None:
            end = start
        else:
            end = _line(args.get("end"))
            if end is None:
                errors.append("end must be an integer line number >= 1")
            elif end < start:
                errors.append("end is before start")
        if start is not None and end is not None and rel:
            about = (rel, start, end)
    elif args.get("start") is not None or args.get("end") is not None:
        errors.append("start and end need a path")

    if errors:
        more = len(errors) - MAX_ERRORS
        shown = errors[:MAX_ERRORS] + ([f"... and {more} more"] if more > 0 else [])
        raise ReplyError(shown)
    return Reply(tid, text, about, host_path, truncated)


# -- the prompt ----------------------------------------------------------------------------------
def _format_time(t: int, fmt: str) -> str:
    """``t`` (unix seconds, maybe hostile) as ``fmt`` in local time; ``?`` when it has none."""
    try:
        return time.strftime(fmt, time.localtime(t))
    except OverflowError, OSError, ValueError:
        return "?"


def _clock(t: int) -> str:
    return _format_time(t, "%H:%M")


def _label(m: Message) -> str:
    return f"[{'claude' if m.author == 'agent' else 'you'}, {_clock(m.t)}]"


def _quoted(text: str) -> str:
    return "\n".join("> " + ln for ln in text.split("\n"))


def thread_context(messages: Sequence[Message], limit: int = MAX_PROMPT_CONTEXT) -> str:
    """The thread so far for a prompt: newest first until ``limit`` characters, each message
    cut at :data:`MAX_PROMPT_MESSAGE`, the first always kept, the omitted ones counted.
    Every message is quoted (``> `` on each line), so no text - the agent's, or one read from
    a thread file - can forge a label: only the editor's own lines start a message."""
    if not messages:
        return ""

    def block(m: Message) -> str:
        text = cut(clean_text(m.text, 10_000_000, multiline=True), MAX_PROMPT_MESSAGE)
        return f"{_label(m)}\n{_quoted(text)}"

    blocks = [block(m) for m in messages]
    keep = {0}
    used = len(blocks[0])
    for i in range(len(blocks) - 1, 0, -1):
        if used + len(blocks[i]) + 1 > limit:
            break
        keep.add(i)
        used += len(blocks[i]) + 1
    out: list[str] = []
    skipped = 0
    for i, b in enumerate(blocks):
        if i in keep:
            if skipped:
                out.append(f"[... {skipped} earlier messages omitted]")
                skipped = 0
            out.append(b)
        else:
            skipped += 1
    return "\n".join(out)


def prompt_text(
    thread_id: str, rel: str, side: str, span: str, messages: Sequence[Message], where: str = ""
) -> str:
    """What the prompt box starts with; the reviewer types the message after ``My message:``.
    ``where``: a short description of the diff (``checkpoint at 14:02``)."""
    place_ = (
        f"{rel} lines {span}"
        if side == "new"
        else f"{rel}, where lines {span} of the old version were removed"
    )
    lead = f" ({where})" if where else ""
    head = (
        f"Review thread {thread_id} about a change in {place_}{lead}. Reply with the "
        f"`{TOOL_NAME}` tool (thread_id: {thread_id}) so the reply shows in the editor's diff "
        "view, and say it here briefly as well."
    )
    ctx = thread_context(messages)
    mid = f"\nThread so far:\n{ctx}" if ctx else ""
    return f"{head}{mid}\nMy message: "


@dataclass(frozen=True, slots=True)
class ThreadPrompt:
    """What the prompt box of a thread is about (``new``: the thread does not exist yet; it is
    created when the prompt went out)."""

    thread_id: str
    rel: str
    side: str
    start: int
    end: int
    messages: tuple[Message, ...] = ()
    where: str = ""
    new: bool = True

    @property
    def span(self) -> str:
        return str(self.start) if self.start == self.end else f"{self.start}-{self.end}"

    def text(self) -> str:
        return prompt_text(
            self.thread_id, self.rel, self.side, self.span, self.messages, self.where
        )


def typed_part(prompt: str) -> str:
    """What the reviewer typed after the prefill's last ``My message:``."""
    i = prompt.rfind("My message:")
    return prompt[i + len("My message:") :].strip() if i >= 0 else ""


# -- the Markdown export -------------------------------------------------------------------------
def _fence(lines: Sequence[str]) -> str:
    """A code fence longer than any run of backticks in ``lines``."""
    longest = max((len(m) for ln in lines for m in re.findall(r"`+", ln)), default=0)
    return "`" * max(3, longest + 1)


def _block(lines: Sequence[str]) -> str:
    fence = _fence(lines)
    return "\n".join("> " + ln for ln in [fence, *lines, fence])


def _escape(text: str) -> str:
    """Agent / user text for a Markdown comment: a line that would start a heading, a fence or
    a quote is shown as written (backslash-escaped), so it cannot restructure the export."""
    return re.sub(r"(?m)^(\s*)([#>`~])", r"\1\\\2", text)


def to_markdown(thread: Thread, *, where: str = "", outdated: Sequence[str] | None = None) -> str:
    """The thread as Markdown (for a merge request comment or a commit message). Nothing is
    posted. ``outdated``: the current lines when the code changed."""
    state = ", ".join(x for x in (where, "resolved" if thread.resolved else "") if x)
    head = f"**{thread.path}:{thread.span}**" + (f" ({state})" if state else "")
    shown = thread.lines[:MAX_EXPORT_LINES]
    more = len(thread.lines) - len(shown)
    code = [*shown, f"... {more} more lines"] if more > 0 else shown
    parts = [head, _block(code)]
    if outdated is not None:
        parts.append("(outdated: the code changed; now)")
        parts.append(_block(list(outdated[:MAX_EXPORT_LINES])))
    for m in thread.messages:
        who = "Claude" if m.author == "agent" else "You"
        when = _format_time(m.t, "%Y-%m-%d %H:%M")
        parts.append(f"**{who}** ({when}): {_escape(m.text)}")
    return "\n\n".join(parts) + "\n"


# -- the file form -------------------------------------------------------------------------------
def to_file(t: Thread) -> dict[str, Any]:
    s = t.scope
    return {
        "version": VERSION,
        "id": t.id,
        "origin": t.origin,
        "path": t.path,
        "scope": {"kind": s.kind, "checkpoint": s.checkpoint, "until": s.until, "was": s.was},
        "side": t.side,
        "start": t.start,
        "end": t.end,
        "digest": t.digest,
        "lines": t.lines,
        "resolved": t.resolved,
        "resolved_t": t.resolved_t,
        "created": t.created,
        "updated": t.updated,
        "rev": t.rev,
        "messages": [
            {
                "id": m.id,
                "author": m.author,
                "t": m.t,
                "text": m.text,
                **(
                    {"about": {"path": m.about[0], "start": m.about[1], "end": m.about[2]}}
                    if m.about
                    else {}
                ),
            }
            for m in t.messages
        ],
    }


def _int(v: object, lo: int = 0, hi: int = 1 << 62) -> int | None:
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v if lo <= v <= hi else None


def _resolved_t(v: object, top: int) -> int | None:
    """``resolved_t`` clamped to now (a time in the future must not keep the thread from
    ageing out); None when absent or negative."""
    t = _int(v, 0)
    return None if t is None else min(t, top - 86400)


def _opt_cp(v: object) -> str | None:
    return v if isinstance(v, str) and _CP.fullmatch(v) else None


def from_file(data: object, now: int | None = None) -> Thread | None:
    """A thread from a parsed file, every field validated and cleaned; None: not a version-1
    thread (the caller sets it aside). Times are unix seconds in ``0 .. now + 1 day`` (a file
    cannot carry a date that breaks the clock formatting or outlives every age limit)."""
    top = (int(time.time()) if now is None else now) + 86400
    if not isinstance(data, Mapping):
        return None
    d: Mapping[str, Any] = data
    if d.get("version") != VERSION or not valid_id(d.get("id")):
        return None
    path = clean_text(d.get("path"), G.MAX_PATH)
    side = d.get("side")
    start, end = _int(d.get("start"), 1, G.MAX_LINE), _int(d.get("end"), 1, G.MAX_LINE)
    digest = d.get("digest")
    if (
        not path
        or side not in ("new", "old")
        or start is None
        or end is None
        or end < start
        or end - start + 1 > MAX_ANCHOR_LINES
        or not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{32}", digest)
    ):
        return None
    raw_scope = d.get("scope")
    sc = raw_scope if isinstance(raw_scope, Mapping) else {}
    kind = "agent" if sc.get("kind") == "agent" and _opt_cp(sc.get("checkpoint")) else "file"
    scope = Scope(
        kind,
        _opt_cp(sc.get("checkpoint")) if kind == "agent" else None,
        _opt_cp(sc.get("until")) if kind == "agent" else None,
        _opt_cp(sc.get("was")),
    )
    raw_lines = d.get("lines")
    lines = (
        [clean_text(x, MAX_EXCERPT_CHARS) for x in raw_lines[:MAX_EXCERPT_LINES]]
        if isinstance(raw_lines, list)
        else []
    )
    messages: list[Message] = []
    raw_msgs = d.get("messages")
    for m in raw_msgs[:MAX_MESSAGES] if isinstance(raw_msgs, list) else []:
        if not isinstance(m, Mapping):
            continue
        mm: Mapping[str, Any] = m
        author = mm.get("author")
        text = clean_text(mm.get("text"), MAX_TEXT, multiline=True)
        mid = mm.get("id")
        t = _int(mm.get("t"), 0, top)
        if author not in ("user", "agent") or not text or not valid_id(mid) or t is None:
            continue
        about = None
        ab = mm.get("about")
        if isinstance(ab, Mapping):
            p = clean_text(ab.get("path"), G.MAX_PATH)
            s, e = _int(ab.get("start"), 1, G.MAX_LINE), _int(ab.get("end"), 1, G.MAX_LINE)
            if p and s is not None and e is not None and e >= s:
                about = (p, s, e)
        messages.append(Message(str(mid), str(author), t, text, about))
    if not messages:
        return None
    origin = "ask" if d.get("origin") == "ask" else "comment"
    return Thread(
        str(d["id"]),
        origin,
        path,
        scope,
        str(side),
        start,
        end,
        digest,
        lines,
        messages,
        d.get("resolved") is True,
        _resolved_t(d.get("resolved_t"), top),
        _int(d.get("created"), 0, top) or 0,
        _int(d.get("updated"), 0, top) or 0,
        _int(d.get("rev"), 1) or 1,
    )
