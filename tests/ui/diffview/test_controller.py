"""The diff tab's protocol without a window: :class:`DiffController` with a fake page and a
fake host, real temporary git repositories (isolated git config), the real AsyncRuntime
and a manual Dispatcher. The page's JSON messages go in; what the host sends back and what
git ends up with are checked."""

from __future__ import annotations

import shutil
import time
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.services.git.git_helpers import commit_all, init_repo, isolated_env, sh, write
from untitled3000.core.async_bridge import AsyncRuntime, ManualDispatcher, run_async
from untitled3000.services.git import GitRepo, GitRunner
from untitled3000.ui.diffview import sources
from untitled3000.ui.diffview.controller import DiffController, StyleResult

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not found on PATH")

TEXT = "".join(f"line {i}\n" for i in range(1, 21))


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("U3K_HOME", str(tmp_path / "u3k-home"))
    cfg = tmp_path / "gitcfg"
    cfg.mkdir()
    for k, v in isolated_env(cfg).items():
        monkeypatch.setenv(k, v)
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(k, raising=False)
    yield


@pytest.fixture(scope="module")
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime("diff-tests").start()
    yield rt
    rt.shutdown()


class FakeHost:
    """The window side: records what the controller asks for."""

    def __init__(self, runtime: AsyncRuntime) -> None:
        self.runtime = runtime
        self.dispatcher = ManualDispatcher()
        self.settings: dict[str, Any] = {}
        self.statuses: list[str] = []
        self.copied: list[str] = []
        self.opened: list[tuple[Path, int, int]] = []
        self.texts: list[tuple[str, str, str, int]] = []
        self.menus: list[tuple[list[Any], int, int]] = []
        self.questions: list[str] = []
        self.answer = True
        self.writes = 0
        self.style_mode = "none"  # "none": no runs; "now": runs at once; "late": kept
        self.style_calls: list[Callable[[StyleResult | None], None]] = []
        self.titles = 0

    def run(
        self,
        coro: Coroutine[Any, Any, Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[BaseException], None],
        *,
        write: bool = False,
    ) -> None:
        if write:
            self.writes += 1
        run_async(self.runtime, self.dispatcher, coro, on_done=on_done, on_error=on_error)

    def later(self, delay: float, fn: Callable[[], None]) -> Any:
        return self.dispatcher.call_later(delay, fn)

    def setting(self, key: str, default: Any = None, *, syntax: str | None = None) -> Any:
        return self.settings.get(key, default)

    def syntax_of(self, path: str) -> str:
        return "python" if path.endswith(".py") else "plain"

    def encoding_of(self, path: Path | None) -> str | None:
        return None

    def confirm(self, message: str, action: str) -> bool:
        self.questions.append(message)
        return self.answer

    def status(self, text: str) -> None:
        self.statuses.append(text)

    def copy(self, text: str) -> None:
        self.copied.append(text)

    def open_file(self, path: Path, line: int, column: int) -> None:
        self.opened.append((path, line, column))

    def open_text(self, title: str, text: str, syntax: str, line: int) -> None:
        self.texts.append((title, text, syntax, line))

    def popup_menu(self, items: list[Any], x: int, y: int) -> None:
        self.menus.append((items, x, y))

    def style(
        self,
        syntax: str,
        old: str | None,
        new: str | None,
        done: Callable[[StyleResult | None], None],
    ) -> Any:
        if self.style_mode == "now":
            lines = (new or "").count("\n")
            done(StyleResult([{"fg": "#ff0000"}], None, [[(0, 4, 0)] for _ in range(lines)]))
        elif self.style_mode == "none":
            done(None)
        else:
            self.style_calls.append(done)
        return None

    def apply_buffer(
        self, edit: Any, on_done: Callable[[], None], on_error: Callable[[BaseException], None]
    ) -> None:
        on_error(RuntimeError("no buffer in this test"))  # see test_row_ops.py

    def title_changed(self) -> None:
        self.titles += 1


class Harness:
    def __init__(self, runtime: AsyncRuntime, source: Any, **settings: Any) -> None:
        self.host = FakeHost(runtime)
        self.host.settings.update(settings)
        self.sent: list[dict[str, Any]] = []
        self.ctl = DiffController(source, self._send, self.host)
        self.ctl.page_ready()

    def _send(self, msg: dict[str, Any]) -> bool:
        self.sent.append(msg)
        return True

    def pump(self, pred: Callable[[], bool], timeout: float = 15) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.host.dispatcher.run_pending()
            if pred():
                return
            time.sleep(0.01)
        raise AssertionError("timed out")

    def ops(self, op: str) -> list[dict[str, Any]]:
        return [m for m in self.sent if m.get("op") == op]

    def init(self, n: int = 1) -> dict[str, Any]:
        self.pump(lambda: len(self.ops("init")) >= n)
        return self.ops("init")[n - 1]

    def page(self, msg: dict[str, Any]) -> None:
        self.ctl.on_message(msg)

    def result(self, req: int) -> dict[str, Any]:
        self.pump(lambda: any(m.get("req") == req for m in self.ops("result")))
        return next(m for m in self.ops("result") if m.get("req") == req)

    def row(self, init: dict[str, Any], kind: str, text: str) -> int:
        rows = init["doc"]["rows"]
        return next(i for i, r in enumerate(rows) if r[0] == kind and r[5] == text)


def make_repo(tmp_path: Path) -> tuple[Path, GitRepo]:
    root = init_repo(tmp_path / "repo")
    write(root / "a.txt", TEXT)
    commit_all(root, "first")
    return root, GitRepo(GitRunner(), root, root / ".git", root / ".git")


def staged_text(root: Path, rel: str) -> str:
    return sh(root, "show", f":{rel}").decode()


# ------------------------------------------------------------------------------- tests


def test_working_changes_init_and_stage_lines(tmp_path: Path, runtime: AsyncRuntime) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "a.txt", TEXT.replace("line 3\n", "line three\n").replace("line 15\n", "x\n"))
    h = Harness(runtime, sources.WorkingChanges(repo, "a.txt"))
    h.ctl.refresh(keep=False)
    init = h.init()
    assert init["title"] == "DIFF: a.txt"
    assert init["file"]["path"] == "a.txt" and init["file"]["status"] == "modified"
    assert init["caps"]["stage"] and init["caps"]["discard"] and init["caps"]["lines"]
    assert not init["caps"]["unstage"] and not init["caps"]["comment"]
    assert init["doc"]["complete"] and len(init["doc"]["rows"]) == 22  # 20 + 2 removed
    assert init["keepPosition"] is False
    # stage only the first change (the "line 3" pair) by rows
    rows = [h.row(init, "-", "line 3"), h.row(init, "+", "line three")]
    h.page({"op": "stage", "req": 1, "rows": rows})
    assert h.result(1)["ok"] is True
    assert "line three" in staged_text(root, "a.txt")
    assert "line 15\n" in staged_text(root, "a.txt")
    assert h.host.writes == 1
    assert [m["text"] for m in h.ops("busy")] == ["Staging…", None]
    again = h.init(2)  # refreshed after the operation
    assert again["keepPosition"] is True
    assert all(r[5] != "line three" or r[0] == " " for r in again["doc"]["rows"])


def test_stage_hunk_and_unstage_from_staged_source(tmp_path: Path, runtime: AsyncRuntime) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "a.txt", TEXT.replace("line 3\n", "line three\n"))
    h = Harness(runtime, sources.WorkingChanges(repo, "a.txt"))
    h.ctl.refresh(keep=False)
    h.init()
    h.page({"op": "stage", "req": 7, "hunk": 0})
    assert h.result(7)["ok"]
    assert "line three" in staged_text(root, "a.txt")
    s = Harness(runtime, sources.StagedChanges(repo, "a.txt"))
    s.ctl.refresh(keep=False)
    init = s.init()
    assert init["title"] == "DIFF: a.txt (staged)"
    assert init["caps"]["unstage"] and not init["caps"]["stage"]
    # stage is not offered here: the request is refused with a reason
    s.page({"op": "stage", "req": 1, "hunk": 0})
    assert s.result(1) == {"op": "result", "req": 1, "ok": False, "error": "Cannot stage here"}
    s.page({"op": "unstage", "req": 2, "rows": [s.row(init, "+", "line three")]})
    assert s.result(2)["ok"]
    assert staged_text(root, "a.txt").count("line three") == 0
    s.init(2)
    assert s.ops("init")[-1]["doc"]["rows"][3][0] in (" ", "-")


def test_discard_asks_first(tmp_path: Path, runtime: AsyncRuntime) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "a.txt", TEXT.replace("line 3\n", "line three\n"))
    h = Harness(runtime, sources.WorkingChanges(repo, "a.txt"))
    h.ctl.refresh(keep=False)
    h.init()
    h.host.answer = False
    h.page({"op": "discard", "req": 1, "hunk": 0})
    assert h.result(1) == {"op": "result", "req": 1, "ok": False, "cancelled": True}
    assert "line three" in (root / "a.txt").read_text()
    h.host.answer = True
    h.page({"op": "discard", "req": 2, "file": True})
    assert h.result(2)["ok"]
    assert (root / "a.txt").read_text() == TEXT
    assert len(h.host.questions) == 2 and "changes in a.txt" in h.host.questions[1]
    last = h.init(2)
    assert last["doc"]["rows"] == []  # no changes left: the page shows "No changes"


def test_untracked_file_stage_and_delete(tmp_path: Path, runtime: AsyncRuntime) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "new.py", "print(1)\nprint(2)\n")
    h = Harness(runtime, sources.Untracked(repo, "new.py"))
    h.ctl.refresh(keep=False)
    init = h.init()
    assert init["file"]["status"] == "?"
    assert [r[0] for r in init["doc"]["rows"]] == ["+", "+"]
    assert init["caps"]["stage"] and not init["caps"]["lines"]
    assert init["doc"]["hunks"][0]["stage"] is False
    h.page({"op": "stage", "req": 1, "rows": [0]})
    assert h.result(1)["ok"] is False  # lines of an untracked file: no
    h.page({"op": "stage", "req": 2, "file": True})
    assert h.result(2)["ok"]
    assert staged_text(root, "new.py") == "print(1)\nprint(2)\n"
    after = h.init(2)
    assert after["doc"]["rows"] == []  # tracked now: no unstaged changes
    other = root / "other.txt"
    write(other, "x\n")
    d = Harness(runtime, sources.Untracked(repo, "other.txt"))
    d.ctl.refresh(keep=False)
    d.init()
    d.page({"op": "discard", "req": 3, "file": True})
    assert d.result(3)["ok"]
    assert "DELETE" in d.host.questions[0]
    assert not other.exists()


def test_commit_file_and_compare(tmp_path: Path, runtime: AsyncRuntime) -> None:
    root, repo = make_repo(tmp_path)
    first = sh(root, "rev-parse", "HEAD").decode().strip()
    sh(root, "checkout", "-q", "-b", "feature")
    write(root / "a.txt", TEXT.replace("line 10\n", "line ten\n"))
    second = commit_all(root, "change line 10")
    c = Harness(runtime, sources.CommitFile(repo, second[:10], "a.txt"))
    c.ctl.refresh(keep=False)
    init = c.init()
    assert init["title"] == f"DIFF: a.txt ({second[:7]})"
    assert "change line 10" in init["source"]["detail"]
    assert not any(init["caps"][k] for k in ("stage", "unstage", "discard", "lines"))
    assert init["doc"]["hunks"][0]["stage"] is False
    assert c.row(init, "+", "line ten") >= 0
    c.page({"op": "stage", "req": 1, "hunk": 0})
    assert c.result(1)["ok"] is False
    # the root commit: everything added
    r = Harness(runtime, sources.CommitFile(repo, first, "a.txt"))
    r.ctl.refresh(keep=False)
    assert {row[0] for row in r.init()["doc"]["rows"]} == {"+"}
    cmp = Harness(runtime, sources.Compare(repo, "main", "HEAD", "a.txt", head_label="feature"))
    cmp.ctl.refresh(keep=False)
    ci = cmp.init()
    assert ci["title"] == "DIFF: a.txt (main…feature)"
    assert cmp.row(ci, "-", "line 10") >= 0 and cmp.row(ci, "+", "line ten") >= 0


def test_open_cursor_selection_menu_copy(tmp_path: Path, runtime: AsyncRuntime) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "a.txt", TEXT.replace("line 3\n", "żółw 3\n").replace("line 6\n", ""))
    h = Harness(runtime, sources.WorkingChanges(repo, "a.txt"))
    h.ctl.refresh(keep=False)
    init = h.init()
    h.page({"op": "open", "side": "new", "line": 3, "column": 2})
    assert h.host.opened[-1] == (root / "a.txt", 3, 4)  # 2 UTF-16 units = 4 UTF-8 bytes
    h.page({"op": "open", "side": "old", "line": 6, "column": 0})
    assert h.host.opened[-1][1] == 6  # the removed line → the next new line ("line 7")
    h.page({"op": "open", "side": "bogus", "line": 1})
    assert len(h.host.opened) == 2
    r3 = h.row(init, "-", "line 3")
    h.page({"op": "cursor", "row": r3})
    assert h.ctl.cursor == r3
    h.page({"op": "selection", "rows": [r3, r3 + 1]})
    assert h.ctl.selection == [r3, r3 + 1]
    h.page({"op": "menu", "row": r3, "x": 10, "y": 20})
    items, x, y = h.host.menus[-1]
    labels = [label for label, _fn in items]
    assert labels[:2] == ["Stage Selected Lines", "Discard Selected Lines…"]
    assert "Open in Editor" in labels and "Copy" in labels
    dict(items)["Copy"]()
    assert h.host.copied[-1] == "line 3\nżółw 3"
    h.page({"op": "copy", "text": "abc"})
    assert h.host.copied[-1] == "abc"
    h.page({"op": "status", "text": "Change 1 of 2"})
    assert h.host.statuses[-1] == "Change 1 of 2"
    # the menu's Stage acts on the selection
    dict(items)["Stage Selected Lines"]()
    h.pump(lambda: "żółw" in staged_text(root, "a.txt"))
    assert (x, y) == (10, 20)


def test_ignore_whitespace_refuses_hunk_and_line_staging(
    tmp_path: Path, runtime: AsyncRuntime
) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "a.txt", TEXT.replace("line 3\n", "line three\n"))
    h = Harness(runtime, sources.WorkingChanges(repo, "a.txt"), **{"diff.ignore_whitespace": True})
    h.ctl.refresh(keep=False)
    init = h.init()
    assert init["ignoreWhitespace"] is True
    h.page({"op": "stage", "req": 1, "hunk": 0})
    assert h.result(1)["ok"] is False
    h.page({"op": "stage", "req": 2, "rows": [h.row(init, "+", "line three")]})
    assert h.result(2)["ok"] is False
    h.page({"op": "discard", "req": 3, "hunk": 0})
    assert h.result(3)["ok"] is False
    assert staged_text(root, "a.txt") == TEXT
    assert (root / "a.txt").read_text() == TEXT.replace("line 3\n", "line three\n")
    assert h.host.questions == []


def test_init_carries_the_minimap_setting(tmp_path: Path, runtime: AsyncRuntime) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "a.txt", TEXT.replace("line 3\n", "line three\n"))
    on = Harness(runtime, sources.WorkingChanges(repo, "a.txt"))
    on.ctl.refresh(keep=False)
    assert on.init()["minimap"] is True
    off = Harness(runtime, sources.WorkingChanges(repo, "a.txt"), **{"diff.minimap": False})
    off.ctl.refresh(keep=False)
    assert off.init()["minimap"] is False


def test_minimap_setting_change_survives_a_page_reload(
    tmp_path: Path, runtime: AsyncRuntime
) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "a.txt", TEXT.replace("line 3\n", "line three\n"))
    h = Harness(runtime, sources.WorkingChanges(repo, "a.txt"))
    h.ctl.refresh(keep=False)
    assert h.init()["minimap"] is True
    h.ctl.set_minimap(False)
    assert h.ops("minimap")[-1]["value"] is False
    h.ctl.page_ready()  # the page loaded again: the cached init is sent once more
    assert h.ops("init")[-1]["minimap"] is False
    h.ctl.set_minimap(True)
    h.ctl.page_ready()
    assert h.ops("init")[-1]["minimap"] is True


def test_layout_ignore_whitespace_nav_and_unknown_ops(
    tmp_path: Path, runtime: AsyncRuntime
) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "a.txt", TEXT.replace("line 3\n", "line   3\n").replace("line 9\n", "nine\n"))
    h = Harness(runtime, sources.WorkingChanges(repo, "a.txt"), **{"diff.layout": "split"})
    h.ctl.refresh(keep=False)
    init = h.init()
    assert init["layout"] == "split" and init["ignoreWhitespace"] is False
    h.page({"op": "layout", "layout": "unified"})
    assert h.ctl.layout == "unified"
    h.ctl.set_layout()
    assert h.ops("layout")[-1] == {"op": "layout", "layout": "split"}
    h.page({"op": "ignoreWhitespace", "value": True})
    ws = h.init(2)
    assert ws["ignoreWhitespace"] is True and ws["keepPosition"] is True
    assert ws["caps"]["lines"] is False
    assert all(not hk["stage"] for hk in ws["doc"]["hunks"])
    texts = [r[5] for r in ws["doc"]["rows"] if r[0] in "+-"]
    assert texts == ["line 9", "nine"]  # the whitespace-only change is gone
    h.ctl.nav("change", -1)
    assert h.ops("nav")[-1] == {"op": "nav", "what": "change", "dir": -1}
    h.ctl.find("show")
    h.ctl.find("prev")
    h.ctl.find("bogus")
    assert h.ops("find") == [
        {"op": "find", "action": "show"},
        {"op": "find", "action": "prev"},
    ]
    h.page({"op": "frobnicate", "req": 9})
    assert h.result(9)["ok"] is False
    h.page({"op": "frobnicate"})  # without req: ignored
    seen: list[dict[str, Any]] = []
    h.ctl.ops["frobnicate"] = seen.append  # W4's hook
    h.page({"op": "frobnicate", "x": 1})
    assert seen == [{"op": "frobnicate", "x": 1}]


def test_styles_inline_or_late(tmp_path: Path, runtime: AsyncRuntime) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "a.txt", TEXT.replace("line 3\n", "line three\n"))
    h = Harness(runtime, sources.WorkingChanges(repo, "a.txt"))
    h.host.style_mode = "now"
    h.ctl.refresh(keep=False)
    init = h.init()
    assert init["styles"] == [{"fg": "#ff0000"}]
    assert init["doc"]["rows"][0][6] == [[0, 4, 0]]
    late = Harness(runtime, sources.WorkingChanges(repo, "a.txt"))
    late.host.style_mode = "late"
    late.ctl.refresh(keep=False)
    late.pump(lambda: bool(late.host.style_calls))
    assert not late.ops("init")
    late.host.dispatcher.advance(0.2)  # styling takes too long: init without runs
    first = late.init()
    assert first["styles"] == [] and first["doc"]["rows"][0][6] == []
    late.host.style_calls[0](StyleResult([{"fg": "#00ff00"}], None, [[(0, 2, 0)]] * 20))
    (styles,) = late.ops("styles")
    assert styles["styles"] == [{"fg": "#00ff00"}]
    assert styles["runs"][0] == [0, [[0, 2, 0]]]


def test_refresh_reveal_and_as_text(tmp_path: Path, runtime: AsyncRuntime) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "a.txt", TEXT.replace("line 12\n", "twelve\n"))
    h = Harness(runtime, sources.WorkingChanges(repo, "a.txt"))
    h.ctl.reveal("new", 12)
    h.ctl.refresh(keep=False)
    h.init()
    h.pump(lambda: bool(h.ops("reveal")))
    assert h.ops("reveal") == [{"op": "reveal", "side": "new", "line": 12}]
    h.ctl.reveal("new", 999)  # not in the diff: nothing sent
    assert len(h.ops("reveal")) == 1
    write(root / "a.txt", TEXT)
    h.ctl.schedule_refresh()
    h.ctl.schedule_refresh()  # debounced: one load
    h.host.dispatcher.advance(0.31)
    second = h.init(2)
    assert second["doc"]["rows"] == [] and h.ctl.loads == 2
    write(root / "a.txt", TEXT.replace("line 1\n", "one\n"))
    h.ctl.as_text()
    h.pump(lambda: bool(h.host.texts))
    title, text, syntax, _line = h.host.texts[-1]
    assert title == "a.txt (diff)" and syntax == "diff" and "+one" in text
    # the page reloaded: it gets the document again, without keeping a position
    h.ctl.page_ready()
    assert h.sent[-1]["op"] == "init" and h.sent[-1]["keepPosition"] is False


def test_deleted_file_opens_old_text(tmp_path: Path, runtime: AsyncRuntime) -> None:
    root, repo = make_repo(tmp_path)
    (root / "a.txt").unlink()
    h = Harness(runtime, sources.WorkingChanges(repo, "a.txt"))
    h.ctl.refresh(keep=False)
    init = h.init()
    assert init["file"]["status"] == "deleted"
    assert {r[0] for r in init["doc"]["rows"]} == {"-"}
    assert init["caps"]["openInEditor"] is False
    h.page({"op": "open", "side": "old", "line": 4, "column": 0})
    assert h.host.texts[-1][:1] == ("a.txt (old)",)
    assert h.host.texts[-1][3] == 4


def test_binary_and_encoding(tmp_path: Path, runtime: AsyncRuntime) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "b.bin", bytes(range(256)))
    write(root / "latin.txt", "zażółć\nb\n".encode("cp1250"))
    commit_all(root, "more")
    write(root / "b.bin", bytes(range(255, -1, -1)))
    write(root / "latin.txt", "zażółć\nbe\n".encode("cp1250"))
    b = Harness(runtime, sources.WorkingChanges(repo, "b.bin"))
    b.ctl.refresh(keep=False)
    bi = b.init()
    assert bi["file"]["binary"] is True and bi["doc"]["rows"] == []
    assert bi["file"]["oldSize"] == 256 and bi["file"]["newSize"] == 256
    assert bi["caps"]["stage"] and not bi["caps"]["lines"]
    t = Harness(runtime, sources.WorkingChanges(repo, "latin.txt"))
    t.host.settings["files.fallback_encoding"] = "cp1250"
    t.ctl.refresh(keep=False)
    ti = t.init()
    assert ti["doc"]["complete"]  # hunks decoded with the texts' encoding: whole file
    assert ti["doc"]["rows"][0][5] == "zażółć"
    assert t.ctl.loaded is not None and t.ctl.loaded.encoding == "cp1250"


def test_stage_while_a_newer_diff_waits_uses_the_shown_one(
    tmp_path: Path, runtime: AsyncRuntime
) -> None:
    """The page shows hunks [h1, h2, h3]; h1 is staged and the new diff [h2, h3] is loaded
    but not shown yet (styling): Discard on the shown h2 (hunk 1) must discard h2 — not
    hunk 1 of the newer diff (h3). Once the new init is out, the old rows are refused."""
    root, repo = make_repo(tmp_path)
    changed = TEXT.replace("line 2\n", "two\n").replace("line 10\n", "ten\n")
    write(root / "a.txt", changed.replace("line 18\n", "eighteen\n"))
    h = Harness(runtime, sources.WorkingChanges(repo, "a.txt"))
    h.ctl.refresh(keep=False)
    first = h.init()
    assert first["version"] == 1 and len(first["doc"]["hunks"]) == 3
    h.host.style_mode = "late"  # the next init waits for its syntax runs
    h.page({"op": "stage", "req": 1, "hunk": 0, "version": 1})
    assert h.result(1)["ok"] is True
    h.pump(lambda: h.ctl.loads == 2 and bool(h.host.style_calls))  # loaded, not shown
    assert h.ctl.version == 1 and len(h.ops("init")) == 1
    assert h.ctl.latest is not None and h.ctl.latest is not h.ctl.loaded
    h.page({"op": "discard", "req": 2, "hunk": 1, "version": 1})
    assert h.result(2)["ok"] is True
    text = (root / "a.txt").read_text()
    assert "line 10\n" in text and "eighteen\n" in text  # h2 discarded, h3 kept
    assert "two\n" in staged_text(root, "a.txt")
    # the newer document goes out: messages about the old rows are refused
    h.host.dispatcher.advance(0.2)
    h.pump(lambda: h.ctl.version >= 2)
    assert h.ops("init")[-1]["version"] == h.ctl.version
    shown = h.ctl.version
    writes = h.host.writes
    h.page({"op": "stage", "req": 3, "hunk": 0, "version": shown - 1})
    assert h.result(3) == {
        "op": "result",
        "req": 3,
        "ok": False,
        "error": "The diff changed — try again",
    }
    assert h.host.writes == writes
    h.page({"op": "cursor", "row": 1, "version": shown - 1})
    assert h.ctl.cursor is None  # ignored: the page sends it again for the new version
    h.page({"op": "cursor", "row": 1, "version": shown})
    assert h.ctl.cursor == 1


def test_init_forgets_the_cursor_and_selection_of_the_old_document(
    tmp_path: Path, runtime: AsyncRuntime
) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "a.txt", TEXT.replace("line 3\n", "three\n"))
    h = Harness(runtime, sources.WorkingChanges(repo, "a.txt"))
    h.ctl.refresh(keep=False)
    h.init()
    h.page({"op": "cursor", "row": 2, "version": 1})
    h.page({"op": "selection", "rows": [1, 3], "version": 1})
    assert h.ctl.cursor == 2 and h.ctl.selection == [1, 2, 3]
    h.ctl.refresh(keep=True)
    h.init(2)
    assert h.ctl.cursor is None and h.ctl.selection is None


def test_untracked_discard_refused_once_the_file_is_tracked(
    tmp_path: Path, runtime: AsyncRuntime
) -> None:
    root, repo = make_repo(tmp_path)
    write(root / "new.txt", "hello\n")
    h = Harness(runtime, sources.Untracked(repo, "new.txt"))
    h.ctl.refresh(keep=False)
    init = h.init()
    assert init["file"]["status"] == "?"
    sh(root, "add", "new.txt")  # staged outside the editor, no refresh yet
    h.page({"op": "discard", "req": 1, "file": True})
    res = h.result(1)
    assert res["ok"] is False and "tracked now" in res["error"]
    assert (root / "new.txt").read_text() == "hello\n"
