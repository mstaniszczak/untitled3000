r"""End to end: the agent changes review against a real project inside a WSL distribution.

Opt-in (``U3K_TEST_WSL_DISTRO=<distro>``, e.g. ``Ubuntu-22.04``; skipped otherwise, so CI and
other machines are not affected). Builds the services the way ``ui/app.py`` does —
``LocalState``, ``LocalHistory.from_settings``, ``AgentChanges.from_settings`` with a real
``GitRunner`` — over a temporary ``U3K_HOME``, and drives them like the editor: a prompt
checkpoint, an "agent" that edits files *inside* the distribution (LF line endings), the scan
of the unwatched folder, the turn-end checkpoint, the pane's listing (``work.list_rows``) and
the revert (``work.plan_reverts`` / ``work.apply_all``) — with fresh service objects ("a
restart") between the steps.

The project is the shape of a real one: a folder that is no repository, holding four
repositories with commits, a ``.gitignore``, ``.gitattributes`` (``* text=auto``), a pile of
untracked / ignored ``__pycache__`` files and a tracked file already modified before the
prompt. It is created under ``/tmp/u3k-e2e-<random>`` in the distribution (never ``/home``),
reached from Windows as ``\\wsl.localhost\<distro>\tmp\…`` and removed afterwards, also when a
test fails. git inside the distribution runs with ``GIT_CONFIG_GLOBAL=/dev/null`` for the
setup; Git for Windows with an isolated configuration (the ``git_env`` fixture).

A plain local temp folder (watched: ``note_changed`` like the tree watcher) is the control; it
runs everywhere.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextlib
import os
import secrets
import shutil
import subprocess
import time
import warnings
from collections.abc import Coroutine, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.services.git.git_helpers import commit_all, init_repo, sh, write

from untitled3000.core import agent_changes as ac
from untitled3000.core import agent_review as ar
from untitled3000.core.ignore import IgnoreRules
from untitled3000.core.paths import package_data_dir, path_key
from untitled3000.core.project_state import LocalState
from untitled3000.core.settings import Settings, SettingsLoader
from untitled3000.services.agent_changes import AgentChanges
from untitled3000.services.agent_changes.scan import modified_since
from untitled3000.services.git import GitRunner
from untitled3000.services.local_history import LocalHistory
from untitled3000.ui.agent_changes import work

DISTRO = os.environ.get("U3K_TEST_WSL_DISTRO", "").strip()
WSL_EXE = shutil.which("wsl.exe") if os.name == "nt" else None
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
STEP_S = 180.0  # bound of one step of a scenario (git through wsl.exe is slow)

pytestmark = pytest.mark.wsl_e2e
needs_wsl = pytest.mark.skipif(
    not DISTRO or WSL_EXE is None,
    reason="set U3K_TEST_WSL_DISTRO to a WSL distribution (Windows with wsl.exe only)",
)


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    async def bounded() -> T:
        return await asyncio.wait_for(coro, STEP_S)

    return asyncio.run(bounded())


# ------------------------------------------------------------------ the distribution


def wsl_sh(script: str, *args: str, timeout: float = 120) -> bytes:
    """Run ``sh -s -- args`` inside the distribution with ``script`` on stdin (no quoting:
    the script never passes a command line; the arguments are paths / base64)."""
    assert WSL_EXE is not None
    r = subprocess.run(
        [WSL_EXE, "-d", DISTRO, "--cd", "/", "--exec", "sh", "-s", "--", *args],
        input=script.encode(),
        capture_output=True,
        timeout=timeout,
        check=False,
        creationflags=NO_WINDOW,
    )
    if r.returncode != 0:
        raise AssertionError(
            f"wsl script failed ({r.returncode}): {r.stderr.decode(errors='replace')}"
        )
    return r.stdout


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


#: writes / deletes files inside the distribution: "$1" = the project, then op path [b64]
EDIT_SCRIPT = r"""
set -e
cd "$1"; shift
while [ $# -gt 0 ]; do
  op="$1"; p="$2"; shift 2
  case "$op" in
    put) mkdir -p "$(dirname "$p")"; printf %s "$1" | base64 -d > "$p"; shift ;;
    rm) rm -f "$p" ;;
    touch) mkdir -p "$(dirname "$p")"; touch "$p" ;;
  esac
done
"""

SETUP_SCRIPT = r"""
set -e
R="$1"
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=e2e GIT_AUTHOR_EMAIL=e2e@example.invalid
export GIT_COMMITTER_NAME=e2e GIT_COMMITTER_EMAIL=e2e@example.invalid
cd "$R"
for r in parcels exports util warehouse; do
  (cd "$r" && git init -q -b main && git -c commit.gpgsign=false add -A \
     && git -c commit.gpgsign=false commit -q -m init)
done
"""


@dataclass
class Wsl:
    linux: str  # /tmp/u3k-e2e-…/crates
    root: Path  # \\wsl.localhost\<distro>\tmp\u3k-e2e-…\crates

    def edit(self, *ops: tuple[str, str] | tuple[str, str, bytes]) -> None:
        """The agent: edits made inside the distribution."""
        args: list[str] = []
        for op in ops:
            args += [op[0], op[1]]
            if len(op) == 3:
                args.append(b64(op[2]))
        wsl_sh(EDIT_SCRIPT, self.linux, *args)

    def read(self, rel: str) -> bytes | None:
        """A file's bytes as the distribution sees them (None: missing)."""
        out = wsl_sh(
            'cd "$1"; if [ -f "$2" ]; then printf Y; base64 -w0 "$2"; else printf N; fi',
            self.linux,
            rel,
        )
        return base64.b64decode(out[1:]) if out[:1] == b"Y" else None


@pytest.fixture(scope="module")
def wsl_ready() -> None:
    if not DISTRO or WSL_EXE is None:
        pytest.skip("set U3K_TEST_WSL_DISTRO to a WSL distribution")
    try:
        out = wsl_sh("command -v git >/dev/null && command -v find >/dev/null && echo ok")
    except (AssertionError, OSError, subprocess.TimeoutExpired) as e:
        pytest.skip(f"WSL distribution {DISTRO!r} not usable: {e}")
    if out.strip() != b"ok":
        pytest.skip(f"git or find missing in {DISTRO!r}")


@pytest.fixture
def wsl_proj(wsl_ready: None) -> Iterator[Wsl]:
    base = f"/tmp/u3k-e2e-{secrets.token_hex(6)}"
    assert base.startswith("/tmp/u3k-e2e-")
    wsl_sh('mkdir -p "$1/crates"', base)
    try:
        yield Wsl(
            f"{base}/crates", Path(rf"\\wsl.localhost\{DISTRO}{base}\crates".replace("/", "\\"))
        )
    finally:
        try:
            wsl_sh('case "$1" in /tmp/u3k-e2e-*) rm -rf "$1" ;; esac', base)
        except Exception as e:  # reported, never in place of the test's own result
            warnings.warn(f"{base} was not removed: {e}", stacklevel=1)


# ------------------------------------------------------------------ the project


def lines(name: str, n: int) -> bytes:
    return "".join(f"{name} line {i}\n" for i in range(n)).encode()


ORIG: dict[str, bytes] = {
    "README.md": b"crates\n",
    "parcels/.gitignore": b"*.log\n.planning/\n",
    "parcels/.gitattributes": b"* text=auto\n*.bat eol=crlf\n",
    "parcels/run.bat": b"@echo off\r\necho run\r\n",  # eol=crlf: as a checkout writes it
    "parcels/gone.bat": b"@echo off\r\necho gone\r\n",
    "parcels/src/app.py": lines("app", 30),
    "parcels/src/config.py": lines("config", 10),
    "parcels/src/old.py": lines("old", 5),
    "parcels/src/keep.py": lines("keep", 5),
    "exports/.gitignore": b"__pycache__/\n*.pyc\n*.log\n",
    "exports/export.py": lines("export", 12),
    "util/.gitignore": b"__pycache__/\n*.log\n",
    "util/models.py": lines("models", 8),
    "warehouse/.gitignore": b"__pycache__/\n",
    "warehouse/server.py": lines("server", 6),
}
#: config.py modified before the prompt (dirty in git): its content at the checkpoint
DIRTY = lines("config", 10) + b"local tweak\n"
PYC = b"\x00\x01pyc"


def pile(prefix: str, n: int) -> list[tuple[str, str, bytes]]:
    return [("put", f"{prefix}/__pycache__/m{i}.cpython-310.pyc", PYC) for i in range(n)]


def make_wsl_project(w: Wsl) -> None:
    w.edit(*[("put", rel, data) for rel, data in ORIG.items()])
    wsl_sh(SETUP_SCRIPT, w.linux, timeout=180)
    # after the commits: untracked (parcels) and ignored (exports, util) .pyc piles, and a
    # tracked file already modified before the prompt
    w.edit(
        *pile("parcels", 150),
        *pile("exports", 150),
        *pile("util", 20),
        ("put", "parcels/src/config.py", DIRTY),
    )


# ------------------------------------------------------------------ the services


class App:
    """The services as ``ui/app.py`` builds them, over the test's ``U3K_HOME``."""

    def __init__(self, root: Path, *, wsl_mode: str, trusted: bool) -> None:
        self.root = root
        self.settings = Settings()
        home = Path(os.environ["U3K_HOME"])
        SettingsLoader(
            self.settings,
            default_file=package_data_dir() / "default_settings.jsonc",
            user_file=home / "settings.jsonc",
            user_syntax_dir=home / "syntax",
        ).load_all()
        self.trusted = trusted
        self.state = LocalState(home / "data", is_trusted=lambda _r: trusted)
        self.history = LocalHistory.from_settings(
            self.settings, roots=lambda: [root], local_state=self.state
        )
        self.runner = GitRunner(None, wsl_mode=wsl_mode, trust=self._trusted_root)  # type: ignore[arg-type]
        self.store = AgentChanges.from_settings(
            self.settings, self.history, local_state=self.state, git_runner=self.runner
        )
        self.rules = IgnoreRules.for_root(root, [])

    def _trusted_root(self, path: str) -> str | None:
        k, r = path_key(path), path_key(self.root)
        return str(self.root) if self.trusted and (k == r or k.startswith(r + "\\")) else None

    def ignored(self, path: Path, is_dir: bool) -> bool:
        try:
            rel = Path(path).relative_to(self.root).as_posix()
        except ValueError:
            return False
        return self.rules.is_ignored(rel, is_dir)

    async def scan(self, since_ms: int) -> Any:
        patterns = (*self.rules.excludes, *self.store.history_exclude)
        return await modified_since(
            self.root,
            since_ms,
            ignored=self.ignored,
            patterns=patterns,
            max_files=self.store.max_files,
        )

    def close(self) -> None:
        run(self.store.flush())
        self.store.shutdown()
        self.history.shutdown()


@pytest.fixture
def apps() -> Iterator[list[App]]:
    made: list[App] = []
    yield made
    for a in made:
        with contextlib.suppress(Exception):
            a.close()


# ------------------------------------------------------------------ checks


def rel_of(root: Path, path: str) -> str:
    return Path(path).relative_to(root).as_posix()


@dataclass
class Want:
    kind: str
    before: bytes | None  # the true bytes at the checkpoint (None: did not exist)
    revert: str  # write | delete | none


def check_changes(app: App, cp: ac.Checkpoint, want: dict[str, Want]) -> ac.ChangeSet:
    """The pane's listing since ``cp`` lists exactly ``want``, every pre-image is the true
    old bytes byte for byte and every revert plan is right."""
    _cps, cs, rows = run(work.list_rows(app.store, app.root, cp.id, "utf-8"))
    assert cs is not None and cs.checkpoint is not None and cs.checkpoint.id == cp.id
    got = {rel_of(app.root, c.path): c for c in cs}
    assert sorted(got) == sorted(want), {k: (c.kind, c.pre_image) for k, c in got.items()}
    assert {rel_of(app.root, r.path) for r in rows} == set(want)
    for rel, w in want.items():
        c = got[rel]
        assert c.kind == w.kind, (rel, c.kind, c.pre_image)
        data = run(app.store.pre_image_bytes(c))
        if w.before is None:
            if w.revert == "none":
                assert data is None, rel
            else:
                assert c.pre_image.exists is False, (rel, c.pre_image)
        else:
            assert data == w.before, (rel, c.pre_image, data[:80] if data else data)
        now = None if c.kind == "deleted" else (app.root / rel).read_bytes()
        plan = run(app.store.revert_plan(c, now))
        assert plan.action == w.revert, (rel, plan, c.pre_image)
        if w.revert == "write":
            assert plan.data == w.before, rel
    return cs


def revert_all(app: App, cs: ac.ChangeSet) -> None:
    todo = run(work.plan_reverts(app.store, [work.Target(c) for c in cs]))
    todo = [p for p in todo if p.plan.action in ("write", "delete")]
    done = run(work.apply_all(todo, app.history))
    again = [p for p, why in done if why == work.NO_BACKUP]  # the pane asks, the user agrees
    done = [d for d in done if d[1] != work.NO_BACKUP]
    done += run(work.apply_all(again, app.history, without_backup=True))
    assert all(why is None for _p, why in done), [(p.target.change.path, w) for p, w in done]


# ------------------------------------------------------------------ the scenario

APP_V1 = lines("app", 30).replace(b"app line 3\n", b"app line 3 changed by the agent\n")
APP_V2 = APP_V1 + b"added in turn 2\n"
CONFIG_V1 = DIRTY.replace(b"config line 0\n", b"config line 0 (agent)\n")
NEW_V1 = b"def feature():\n    return 1\n"
EXPORT_V2 = lines("export", 12)[:-1] + b"!\n"


def turn(app: App, label: str) -> ac.Checkpoint:
    """The end of an agent's turn in an unwatched project: scan, note, checkpoint."""
    cp, outcome = run(work.checkpoint_after_scan(app.store, app.root, app.scan, label=label))
    assert cp is not None and outcome.complete, outcome
    return cp


def scenario(w: Wsl, apps: list[App], *, wsl_mode: str, trusted: bool, prompt_first: bool) -> None:
    make_wsl_project(w)

    def start() -> App:
        apps.append(App(w.root, wsl_mode=wsl_mode, trusted=trusted))
        return apps[-1]

    def restart(old: App) -> App:
        old.close()
        apps.remove(old)
        return start()

    a = start()
    cp1 = run(a.store.new_checkpoint(w.root, label="first prompt", origin="prompt"))
    # the agent, turn 1
    w.edit(
        ("put", "parcels/src/app.py", APP_V1),  # clean tracked file
        ("put", "parcels/src/config.py", CONFIG_V1),  # already dirty before the prompt
        ("put", "util/new_feature.py", NEW_V1),  # created
        ("rm", "parcels/src/old.py"),  # deleted
        ("put", "parcels/run.bat", b"@echo off\r\necho agent\r\n"),  # eol=crlf, modified
        ("rm", "parcels/gone.bat"),  # eol=crlf, deleted
        ("put", "util/debug.log", b"ignored\n"),  # ignored by util/.gitignore
        ("touch", "exports/__pycache__/m1.cpython-310.pyc"),  # ignored + history.exclude
        ("put", "README.md", b"crates!\n"),  # in no repository: unknown before
    )
    cp2 = turn(a, "turn 1")
    want1 = {
        "parcels/src/app.py": Want("modified", ORIG["parcels/src/app.py"], "write"),
        "parcels/src/config.py": Want("modified", DIRTY, "write"),
        "parcels/src/old.py": Want("deleted", ORIG["parcels/src/old.py"], "write"),
        "parcels/run.bat": Want("modified", ORIG["parcels/run.bat"], "write"),
        "parcels/gone.bat": Want("deleted", ORIG["parcels/gone.bat"], "write"),
        "util/new_feature.py": Want("added", None, "delete"),
        "README.md": Want("modified", None, "none"),
    }
    a = restart(a)
    if prompt_first:
        cp3 = run(a.store.new_checkpoint(w.root, label="second prompt", origin="prompt"))
        check_changes(a, cp1, want1)
    else:
        check_changes(a, cp1, want1)
        cp3 = run(a.store.new_checkpoint(w.root, label="second prompt", origin="prompt"))
    assert not run(a.store.changes(cp2)).changes  # nothing since the turn's end
    # the agent, turn 2: the same file again, and a clean one of another repository
    w.edit(("put", "parcels/src/app.py", APP_V2), ("put", "exports/export.py", EXPORT_V2))
    cp4 = turn(a, "turn 2")
    a = restart(a)
    want2 = {
        "parcels/src/app.py": Want("modified", APP_V1, "write"),
        "exports/export.py": Want("modified", ORIG["exports/export.py"], "write"),
    }
    check_changes(a, cp3, want2)
    check_changes(a, cp2, want2)
    assert not run(a.store.changes(cp4)).changes
    # since the first prompt: both turns, the oldest content
    want_all = {**want1, "exports/export.py": want2["exports/export.py"]}
    cs = check_changes(a, cp1, want_all)
    revert_all(a, cs)
    for rel, data in ORIG.items():
        expect = DIRTY if rel == "parcels/src/config.py" else data
        if rel == "README.md":
            expect = b"crates!\n"  # unknown before: not reverted
        assert w.read(rel) == expect, rel
    assert w.read("util/new_feature.py") is None
    # listed again after the revert: only the file nothing could restore
    cps = run(a.store.checkpoints(w.root))
    assert [c.id for c in cps][-1] == cp1.id
    left = run(a.store.changes(cp1))
    assert [rel_of(w.root, c.path) for c in left] == ["README.md"]


@pytest.mark.parametrize("prompt_first", [False, True], ids=["list-first", "prompt-first"])
def test_wsl_git_inside(wsl_proj: Wsl, apps: list[App], git_env: None, prompt_first: bool) -> None:
    scenario(wsl_proj, apps, wsl_mode="inside", trusted=True, prompt_first=prompt_first)


def test_wsl_git_for_windows_over_unc(wsl_proj: Wsl, apps: list[App], git_env: None) -> None:
    scenario(wsl_proj, apps, wsl_mode="windows", trusted=True, prompt_first=False)


def test_wsl_git_for_windows_autocrlf(
    wsl_proj: Wsl, apps: list[App], git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git for Windows installed with its default "checkout Windows-style" (core.autocrlf
    true): the pre-images of the LF files must still be the LF bytes."""
    cfg = Path(os.environ["GIT_CONFIG_GLOBAL"])
    cfg.write_text("[core]\n\tautocrlf = true\n")
    scenario(wsl_proj, apps, wsl_mode="windows", trusted=True, prompt_first=True)


def test_wsl_untrusted_project(wsl_proj: Wsl, apps: list[App], git_env: None) -> None:
    """A WSL project that is not a trusted folder (checkpoints in the data folder; Git for
    Windows refuses the repositories there: "dubious ownership")."""
    scenario(wsl_proj, apps, wsl_mode="inside", trusted=False, prompt_first=False)


def test_wsl_a_long_list_takes_few_git_processes(
    wsl_proj: Wsl, apps: list[App], git_env: None
) -> None:
    """60 changed files of one repository: listing, counting, showing and reverting them
    starts git a few times, not per file (2026-12-10: a list of 50 files took 143 s)."""
    w, n = wsl_proj, 60
    old = {f"parcels/src/m{i:02}.py": lines(f"m{i}", 8) for i in range(n)}
    w.edit(*[("put", rel, data) for rel, data in {**ORIG, **old}.items()])
    wsl_sh(SETUP_SCRIPT, w.linux, timeout=180)
    a = App(w.root, wsl_mode="inside", trusted=True)
    apps.append(a)
    cache = work.CountCache()
    took: list[str] = []

    def step[T](what: str, coro: Coroutine[Any, Any, T], at_most: int) -> T:
        a.runner.log.clear()
        t0 = time.perf_counter()
        got = run(coro)
        ran = len(a.runner.log.entries())
        took.append(f"{what}: {time.perf_counter() - t0:.1f} s, {ran} git processes")
        assert ran <= at_most, took
        return got

    cp = step("checkpoint", a.store.new_checkpoint(w.root, origin="prompt"), 20)
    w.edit(*[("put", rel, data + b"agent\n") for rel, data in old.items()])
    step("turn end", work.checkpoint_after_scan(a.store, w.root, a.scan), 20)
    _, cs, rows = step("rows", work.list_changes(a.store, w.root, cp.id, cache=cache), 4)
    assert cs is not None and len(rows) == n and all(r.pending for r in rows)
    counts = step("counts", work.count_changes(a.store, cs.changes, "utf-8", cache), 0)
    assert counts == [((1, 0), "")] * n
    rows = step("again", work.list_rows(a.store, w.root, cp.id, "utf-8", None, cache), 0)[2]
    assert [(r.added, r.removed) for r in rows] == [(1, 0)] * n
    file = Path(cs.changes[7].path)
    one = step("one file", a.store.changes(cp, paths=[file]), 0)
    assert [c.path for c in one.changes] == [cs.changes[7].path]
    a.store._bytes.clear()  # as after a restart
    plans = step("reverts", work.plan_reverts(a.store, [work.Target(c) for c in cs]), 2)
    assert [p.plan.data for p in plans] == list(old.values())
    print("\n" + "\n".join(took))


@pytest.mark.parametrize("via", ["gate", "hook"])
def test_wsl_prompt_sent_right_after_stop(
    wsl_proj: Wsl, apps: list[App], git_env: None, via: str
) -> None:
    """``Stop``, and milliseconds later the prompt the user typed while the agent worked —
    through the editor's gate (no scan) or Claude Code's prompt hook — while the turn end's
    ``find`` runs in the distribution: prompt 1 → turn end 1 → prompt 2, each turn lists only
    its own files (2026-12-09: the turn end was skipped, two turns merged)."""
    from untitled3000.core.agent_turns import pair_turns

    w = wsl_proj
    make_wsl_project(w)
    a = App(w.root, wsl_mode="inside", trusted=True)
    apps.append(a)
    sid = "t1-00000000"
    p1 = run(a.store.new_checkpoint(w.root, label="first", origin="prompt", session=sid))
    w.edit(("put", "parcels/src/app.py", APP_V1), ("put", "README.md", b"crates!\n"))

    async def stop_then_prompt() -> tuple[Any, ...]:
        loop = asyncio.get_running_loop()
        end = asyncio.ensure_future(
            work.checkpoint_after_scan(a.store, w.root, a.scan, origin="turn_end", session=sid)
        )
        await asyncio.sleep(0)  # Stop came first
        asked = loop.time()
        if via == "gate":
            nxt = asyncio.ensure_future(
                a.store.new_checkpoint(w.root, label="second", origin="prompt", session=sid)
            )
        else:
            nxt = asyncio.ensure_future(
                work.checkpoint_after_scan(
                    a.store, w.root, a.scan, label="second", origin="prompt", session=sid
                )
            )
        got = await nxt
        waited = loop.time() - asked
        t1, outcome = await end
        return t1, outcome, got[0] if isinstance(got, tuple) else got, waited

    t1, outcome, p2, waited = run(stop_then_prompt())
    assert t1 is not None and outcome.complete and outcome.checkpoint_id == p1.id
    w.edit(("put", "exports/export.py", EXPORT_V2))
    t2, _ = run(work.checkpoint_after_scan(a.store, w.root, a.scan, session=sid))
    cps = run(a.store.checkpoints(w.root))
    assert [c.id for c in reversed(cps)] == [p1.id, t1.id, p2.id, t2.id], cps
    turns = pair_turns(cps)
    assert [(t.start.id, t.end.id) for t in turns] == [(p2.id, t2.id), (p1.id, t1.id)]
    turn2, turn1 = (run(a.store.changes(t.start, until=t.end)) for t in turns)
    assert sorted(rel_of(w.root, c.path) for c in turn1) == ["README.md", "parcels/src/app.py"]
    assert [rel_of(w.root, c.path) for c in turn2] == ["exports/export.py"]
    assert waited < STEP_S, waited  # how long the prompt waited (-s / a failure shows it)
    print(f"the prompt ({via}) waited {waited:.2f} s for the turn end")


# ------------------------------------------------------------------ the control: a watched folder


def test_local_watched_control(tmp_path: Path, apps: list[App], git_env: None) -> None:
    """The same shape on a local folder, fed by ``note_changed`` like the tree watcher (no
    scan). parcels's files are checked out by git (``* text=auto``: CRLF on Windows).
    (A file an editor saved with LF that ``autocrlf`` still calls clean gets git's
    conversion as its pre-image: a known limit, docs/dev/agent-changes.md.)"""
    root = tmp_path / "crates"
    for rel, data in ORIG.items():
        write(root / rel, data)
    for r in ("parcels", "exports", "util", "warehouse"):
        init_repo(root / r)
        commit_all(root / r, "init")
    for rel in ("src/app.py", "src/config.py", "src/old.py", "src/keep.py"):
        (root / "parcels" / rel).unlink()
    sh(root / "parcels", "checkout", "--", ".")
    old_py = (root / "parcels/src/old.py").read_bytes()  # the checkout's line endings
    app_py = (root / "parcels/src/app.py").read_bytes()
    write(root / "parcels/src/config.py", DIRTY)
    assert not sh(root / "parcels", "status", "--porcelain", "--", "src/app.py")
    a = App(root, wsl_mode="inside", trusted=True)
    apps.append(a)
    cp1 = run(a.store.new_checkpoint(root, origin="prompt"))
    write(root / "parcels/src/app.py", APP_V1)
    write(root / "parcels/src/config.py", CONFIG_V1)
    write(root / "util/new_feature.py", NEW_V1)
    (root / "parcels/src/old.py").unlink()
    a.store.note_changed(
        root,
        *(
            root / p
            for p in (
                "parcels/src/app.py",
                "parcels/src/config.py",
                "util/new_feature.py",
                "parcels/src/old.py",
            )
        ),
    )
    run(a.store.new_checkpoint(root, origin="turn_end"))
    a.close()
    apps.remove(a)
    a = App(root, wsl_mode="inside", trusted=True)
    apps.append(a)
    want = {
        "parcels/src/app.py": Want("modified", app_py, "write"),
        "parcels/src/config.py": Want("modified", DIRTY, "write"),
        "parcels/src/old.py": Want("deleted", old_py, "write"),
        "util/new_feature.py": Want("added", None, "delete"),
    }
    cs = check_changes(a, cp1, want)
    revert_all(a, cs)
    assert (root / "parcels/src/app.py").read_bytes() == app_py
    assert (root / "parcels/src/config.py").read_bytes() == DIRTY
    assert (root / "parcels/src/old.py").read_bytes() == old_py
    assert not (root / "util/new_feature.py").exists()


# ------------------------------------------------------------------ a session: the hooks
#
# The scenarios above drive the store. These drive what sits on top of it in the editor —
# ``AgentHooks`` (the prompt gate, Claude Code's hook events, the scan of an unwatched
# project) and the pane's default listing — in the order a real Claude Code session sent its
# events, against the real store, git and scan. Only the window is faked.


class _Timer:
    def __init__(self, fn: Any) -> None:
        self.fn, self.cancelled = fn, False

    def cancel(self) -> None:
        self.cancelled = True


class _Dispatcher:
    def post(self, fn: Any) -> None:
        fn()

    def call_later(self, _delay: float, fn: Any) -> _Timer:
        return _Timer(fn)


class _Runtime:
    def submit(self, coro: Coroutine[Any, Any, Any]) -> concurrent.futures.Future[Any]:
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        try:
            fut.set_result(run(coro))
        except Exception as e:
            fut.set_exception(e)
        return fut


class _Index:
    """The project index as the hooks see it: a tree that sends no events (WSL, a share,
    ``files.watch.force_polling``), with the project's ignore rules."""

    watch_started = True
    tree_watched = False

    def __init__(self, app: App) -> None:
        self.rules = app.rules
        self.is_ignored = app.ignored
        self.listeners: list[Any] = []


class _BridgeService:
    def __init__(self) -> None:
        self.open_diff_listeners: list[Any] = []
        self.client_listeners: list[Any] = []
        self.on_hook: Any = None
        self.bridge = type("B", (), {"connected": True})()

    def bridge_of(self, _root: Any) -> Any:
        return self.bridge


class _Terminals:
    def __init__(self) -> None:
        self.before_prompt: Any = None

    def on_turn_end(self, _fn: Any) -> Any:
        return type("D", (), {"dispose": lambda _s: None})()


class _Ext:
    def __init__(self, services: dict[str, Any]) -> None:
        self.services = services

    def has(self, name: str) -> bool:
        return name in self.services

    def get(self, name: str) -> Any:
        return self.services[name]


class Session:
    """One Claude Code terminal of the project, as the window's hooks see it."""

    TID = "t1"

    def __init__(self, app: App) -> None:
        from untitled3000.ui.agent_changes.hooks import AgentHooks

        self.app = app
        index = _Index(app)
        ed: Any = SimpleNamespace(
            runtime=_Runtime(),
            dispatcher=_Dispatcher(),
            agent_changes=app.store,
            settings=app.settings,
            index_listeners=[],
            index_of=lambda _root: index,
        )
        services = {"terminal": _Terminals(), "claude_bridge": _BridgeService()}
        frame: Any = SimpleNamespace(app=ed, ext=_Ext(services))
        self.hooks = AgentHooks(frame, lambda _root, _new: None)
        self.hooks.hook()
        assert self.hooks.attached

    def _event(self, event: Any) -> None:
        answered: list[bool] = []
        self.hooks.hook_event(self.TID, self.app.root, event, lambda: answered.append(True))
        assert answered, "the hook request was never answered"

    def ask(self, text: str) -> None:
        """*Claude: Ask Claude…*: the editor's gate, then Claude Code's own prompt hook."""
        typed: list[bool] = []
        self.hooks.before_prompt(self.TID, self.app.root, text, lambda: typed.append(True))
        assert typed, "the prompt was never typed"
        self.typed(text)

    def typed(self, text: str) -> None:
        """A prompt Claude Code got (typed into it, or one it started itself)."""
        from untitled3000.core.claude_hooks import HookEvent

        self._event(HookEvent("prompt", prompt=text))

    def stop(self) -> None:
        from untitled3000.core.claude_hooks import HookEvent

        self._event(HookEvent("stop"))

    def tool(self, edit: Any, rel: str, data: bytes, *, agent_id: str = "") -> None:
        """Claude Code's Write / Edit tool (``agent_id``: a subagent's): the hook before
        the write, the write, the hook after it. The bridge has mapped the path already."""
        from untitled3000.core.claude_hooks import HookEvent

        path = str(self.app.root / rel)
        self._event(HookEvent("pre_tool", tool="Write", path=path, agent_id=agent_id))
        edit(("put", rel, data))
        self._event(HookEvent("post_tool", tool="Write", path=path, agent_id=agent_id))

    def start(self) -> ac.Checkpoint:
        """The checkpoint the pane lists since without a choice in its "since" box."""
        cp = ar.default_checkpoint(run(self.app.store.checkpoints(self.app.root)))
        assert cp is not None
        return cp

    def listed(self) -> list[str]:
        """What the pane lists without a choice in its "since" box (a refresh: in a
        project without tree events the scan runs first, as in ``AgentReview.refresh_now``)."""
        scan = self.hooks.unwatched_scan(self.app.root)
        assert scan is not None
        run(work.scan_and_note(self.app.store, self.app.root, scan))
        _cps, cs, rows = run(work.list_rows(self.app.store, self.app.root, None, "utf-8"))
        assert cs is not None and cs.checkpoint is not None
        assert cs.checkpoint.id == self.start().id
        return sorted(rel_of(self.app.root, r.path) for r in rows)


HAND_BACK = (
    '<agent-message from="ae9b9d1c3c7d972a7">\n[Subagent hand-back] The text below is the '
    "final report of a subagent this session delegated to.\n</agent-message>"
)


def session_scenario(app: App, edit: Any) -> None:
    """The session of 2026-12-07 that listed nothing: a question (the agent writes a note
    into an ignored folder), "yes, go" typed into Claude Code (it edits a clean tracked
    file, starts a background subagent and stops), the subagent's hand-back (Claude Code
    reports it as a submitted prompt; the agent writes another ignored note and stops)."""
    s = Session(app)
    s.ask("@parcels/src/app.py#L3-9 About the function: plan a rename")
    edit(("put", "parcels/.planning/task/findings.md", b"findings\n"))
    s.stop()
    assert s.listed() == []  # nothing the review tracks changed (an ignored folder)
    s.typed("tak, działaj")
    edit(("put", "parcels/src/app.py", APP_V1))
    s.stop()
    assert s.listed() == ["parcels/src/app.py"]
    s.typed(HAND_BACK)
    edit(("put", "parcels/.planning/task/task_plan.md", b"plan\n"))
    s.stop()
    # the turn the user asked for changed one tracked file: it must still be listed
    assert s.listed() == ["parcels/src/app.py"]
    s.typed("dzięki")  # a prompt that changes nothing does not empty the list either
    s.stop()
    assert s.listed() == ["parcels/src/app.py"]


KEEP_V1 = lines("keep", 5) + b"by the subagent\n"
MODELS_V1 = lines("models", 8) + b"by a shell command\n"
FINDINGS, PLAN = b"findings\n", b"plan\n"


def tool_session_scenario(app: App, edit: Any, restart: Any) -> None:
    """The same session with Claude Code's tool hooks (what a current Claude Code sends):
    every file its Write / Edit tools touched is listed with its exact content before —
    also files git ignores, a file a background subagent wrote after the turn stopped, and
    a file changed twice — next to a file changed by a shell command (found by the scan).
    A new ``claude`` (a restart) starts a new list; the old one is still there to choose."""
    s = Session(app)
    s.ask("@parcels/src/app.py#L3-9 About the function: plan a rename")
    first = s.start()
    s.tool(edit, "parcels/.planning/task/findings.md", FINDINGS)
    s.stop()
    assert s.listed() == ["parcels/.planning/task/findings.md"]
    s.typed("tak, działaj")
    s.tool(edit, "parcels/src/app.py", b"half way\n")
    s.tool(edit, "parcels/src/app.py", APP_V1)  # again: the content before stays the first
    edit(("put", "util/models.py", MODELS_V1))  # sed in a shell: no tool hook
    s.stop()  # ... while a background subagent still works
    s.tool(edit, "parcels/src/keep.py", KEEP_V1, agent_id="sub1")
    s.typed(HAND_BACK)
    s.tool(edit, "parcels/.planning/task/task_plan.md", PLAN)
    s.stop()
    want = {
        "parcels/.planning/task/findings.md": Want("added", None, "delete"),
        "parcels/.planning/task/task_plan.md": Want("added", None, "delete"),
        "parcels/src/app.py": Want("modified", ORIG["parcels/src/app.py"], "write"),
        "parcels/src/keep.py": Want("modified", ORIG["parcels/src/keep.py"], "write"),
        "util/models.py": Want("modified", ORIG["util/models.py"], "write"),
    }
    assert s.listed() == sorted(want)
    assert s.start().id == first.id
    check_changes(app, first, want)
    # the editor restarts and a new claude starts: until its first prompt the old list
    app = restart(app)
    s = Session(app)
    assert s.start().id == first.id
    assert s.listed() == sorted(want)
    s.typed("and the export")
    assert s.listed() == []
    s.tool(edit, "exports/export.py", EXPORT_V2)
    s.stop()
    assert s.listed() == ["exports/export.py"]
    check_changes(
        app,
        first,
        {**want, "exports/export.py": Want("modified", ORIG["exports/export.py"], "write")},
    )


def _restarter(apps: list[App], root: Path) -> Any:
    def restart(old: App) -> App:
        old.close()
        apps.remove(old)
        apps.append(App(root, wsl_mode="inside", trusted=True))
        return apps[-1]

    return restart


def test_wsl_session_with_a_hand_back(wsl_proj: Wsl, apps: list[App], git_env: None) -> None:
    make_wsl_project(wsl_proj)
    apps.append(App(wsl_proj.root, wsl_mode="inside", trusted=True))
    session_scenario(apps[-1], lambda *ops: wsl_proj.edit(*ops))


def test_wsl_session_with_tool_hooks(wsl_proj: Wsl, apps: list[App], git_env: None) -> None:
    make_wsl_project(wsl_proj)
    apps.append(App(wsl_proj.root, wsl_mode="inside", trusted=True))
    tool_session_scenario(
        apps[-1], lambda *ops: wsl_proj.edit(*ops), _restarter(apps, wsl_proj.root)
    )


def test_local_session_with_a_hand_back(tmp_path: Path, apps: list[App], git_env: None) -> None:
    """The same session on a local folder whose tree sends no events (the walk scan)."""
    root = _local_project(tmp_path)
    apps.append(App(root, wsl_mode="inside", trusted=True))
    session_scenario(apps[-1], _local_edit(root))


def _local_project(tmp_path: Path) -> Path:
    """The test project on a local folder, its files dated a minute back: the walk scan
    counts a file changed when it is newer than the checkpoint (with a little slack), and a
    fast machine finishes this setup within that slack — the files would look changed by
    the agent in the first turn."""
    root = tmp_path / "crates"
    for rel, data in ORIG.items():
        write(root / rel, data)
    for r in ("parcels", "exports", "util", "warehouse"):
        init_repo(root / r)
        commit_all(root / r, "init")
    past = os.path.getmtime(root) - 60
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            os.utime(os.path.join(dirpath, name), (past, past))
    return root


def _local_edit(root: Path) -> Any:
    def edit(*ops: tuple[str, str, bytes]) -> None:
        for _op, rel, data in ops:
            write(root / rel, data)

    return edit


def test_local_session_with_tool_hooks(tmp_path: Path, apps: list[App], git_env: None) -> None:
    root = _local_project(tmp_path)
    apps.append(App(root, wsl_mode="inside", trusted=True))
    tool_session_scenario(apps[-1], _local_edit(root), _restarter(apps, root))
