"""The real risk triage provider through the review assist's channel, without a window: a
:class:`DiffController` with a fake page and host, the real ``AsyncRuntime``, a real project
folder with ``.untitled/project.json`` rules."""

from __future__ import annotations

import time
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.ui.diffview.test_annotations_channel import TextSource
from tests.ui.diffview.test_controller import FakeHost
from untitled3000.core.async_bridge import AsyncRuntime, run_async
from untitled3000.services.review import ProviderRegistry
from untitled3000.services.review import risk as risk_mod
from untitled3000.services.review.risk import RiskProvider
from untitled3000.services.review.semantic import SemanticProvider
from untitled3000.services.review.state_store import ReviewService, ReviewStore
from untitled3000.ui.diffview.annotations import AnnotationChannel
from untitled3000.ui.diffview.controller import DiffController

PAD = "".join(f"    step{i} = {i}\n" for i in range(12))
GAP = "".join(f"# note {i}\n" for i in range(12))
OLD = (
    "import os\n\n\ndef run(cmd):\n"
    + PAD
    + "    return cmd\n\n\n"
    + GAP
    + "def tidy(a):\n    return a+1\n"
)
# hunk 0: a subprocess call; hunk 1: formatting only
NEW = OLD.replace("    return cmd\n", "    subprocess.run(cmd)\n    return cmd\n").replace(
    "a+1", "a + 1"
)


class FileSource(TextSource):
    """A working-tree style source whose file lives in a real folder."""

    def __init__(self, file: Path, old: str, new: str) -> None:
        super().__init__(old, new)
        self.file = file

    def worktree_path(self) -> Path | None:
        return self.file


@pytest.fixture(scope="module")
def runtime() -> Iterator[AsyncRuntime]:
    rt = AsyncRuntime("risk-channel-tests").start()
    yield rt
    rt.shutdown()


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("U3K_HOME", str(tmp_path / "u3k-home"))


def project(tmp_path: Path, rules: str | None = None) -> Path:
    root = tmp_path / "shop"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text(NEW, encoding="utf-8")
    if rules is not None:
        (root / ".untitled").mkdir()
        (root / ".untitled" / "project.json").write_text(rules, encoding="utf-8")
    return root


def open_tab(
    runtime: AsyncRuntime, tmp_path: Path, root: Path, *, semantic: bool = True
) -> tuple[list[dict[str, Any]], FakeHost, RiskProvider]:
    host = FakeHost(runtime)
    sent: list[dict[str, Any]] = []
    source = FileSource(root / "src" / "app.py", OLD, NEW)
    ctl = DiffController(source, lambda m: sent.append(m) or True, host)
    service = ReviewService(ReviewStore(tmp_path / "review"), lambda: [root])
    sem = SemanticProvider() if semantic else None
    provider = RiskProvider(service, sem)
    registry = ProviderRegistry()
    if sem is not None:
        registry.register(sem, order=20)
    registry.register(provider, order=risk_mod.ORDER)

    def submit(
        coro: Coroutine[Any, Any, Any],
        ok: Callable[[Any], None],
        err: Callable[[BaseException], None],
    ) -> Any:
        return run_async(runtime, host.dispatcher, coro, on_done=ok, on_error=err)

    AnnotationChannel(ctl, registry, submit, enabled=lambda: True)
    ctl.page_ready()
    ctl.refresh(keep=False)
    return sent, host, provider


def annotated(sent: list[dict[str, Any]], host: FakeHost, want: int) -> list[dict[str, Any]]:
    """The merged annotations once ``want`` hunks have one (init field or late message)."""
    deadline = time.monotonic() + 20
    got: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        host.dispatcher.run_pending()
        late = [m for m in sent if m.get("op") == "annotations"]
        init = next((m for m in sent if m.get("op") == "init"), None)
        got = late[-1]["hunks"] if late else (init.get("annotations", []) if init else [])
        if len(got) >= want:
            return got
        time.sleep(0.01)
    raise AssertionError(f"annotations: {got}")


def badge_of(h: dict[str, Any], prefix: str) -> dict[str, Any]:
    return next(b for b in h["badges"] if b["kind"].startswith(prefix))


def test_badge_with_reasons_and_cosmetic_stays_the_semantic_one(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    root = project(tmp_path)
    sent, host, _p = open_tab(runtime, tmp_path, root)
    hunks = annotated(sent, host, 2)
    first, second = sorted(hunks, key=lambda h: h["hunk"])
    b = badge_of(first, "risk-")
    assert b["kind"] == "risk-sensitive"
    assert b["text"] == "risk: sensitive"
    assert "calls `subprocess.run`" in b["tooltip"]
    assert first["collapsed"] is None  # a risk badge never folds a hunk
    # the formatting hunk: the semantic diff's cosmetic badge (folded), no risk badge
    assert [x["kind"] for x in second["badges"]] == ["cosmetic"]
    assert second["collapsed"] is not None


def test_project_rules_raise_and_reach_the_badge(runtime: AsyncRuntime, tmp_path: Path) -> None:
    rules = '{"review": {"critical_paths": ["src/**"]}}'
    root = project(tmp_path, rules)
    sent, host, provider = open_tab(runtime, tmp_path, root)
    hunks = annotated(sent, host, 2)
    assert provider.context.loads == 1
    tips = [badge_of(h, "risk-")["tooltip"] for h in hunks if h["hunk"] == 0]
    assert "in critical path `src/**` (project rule)" in tips[0]
    # the cosmetic hunk is lifted by the critical path: the rule only raises
    second = next(h for h in hunks if h["hunk"] == 1)
    assert badge_of(second, "risk-")["kind"] == "risk-sensitive"


def test_untrusted_folder_rules_still_apply_and_never_lower(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    # a folder's rules run nothing, so there is no trust gate; a "test_paths" entry that
    # would push the file down is ignored
    root = project(tmp_path, '{"review": {"test_paths": ["src/**"], "critical_paths": 3}}')
    sent, host, _p = open_tab(runtime, tmp_path, root)
    first = next(h for h in annotated(sent, host, 2) if h["hunk"] == 0)
    assert badge_of(first, "risk-")["kind"] == "risk-sensitive"


def test_works_without_the_semantic_provider(runtime: AsyncRuntime, tmp_path: Path) -> None:
    root = project(tmp_path)
    sent, host, _p = open_tab(runtime, tmp_path, root, semantic=False)
    hunks = annotated(sent, host, 2)
    assert {h["hunk"] for h in hunks} == {0, 1}
    assert all(badge_of(h, "risk-") for h in hunks)


def test_a_refresh_of_the_same_diff_parses_nothing_again(
    runtime: AsyncRuntime, tmp_path: Path
) -> None:
    root = project(tmp_path)
    sent, host, provider = open_tab(runtime, tmp_path, root)
    annotated(sent, host, 2)
    scans = provider.sides.scans
    assert scans == 2  # one parse per side
    again = [
        r
        for r in (provider.risks(_facts(root)) for _ in range(3))
        if r  # cached sides
    ]
    assert again
    assert provider.sides.scans == scans


def _facts(root: Path) -> Any:
    from tests.core.semantic_diff.helpers import facts

    f = facts(OLD, NEW, path="src/app.py")
    return type(f)(
        f.path, f.kind, root / "src" / "app.py", f.old_text, f.new_text, f.hunks, f.complete
    )
