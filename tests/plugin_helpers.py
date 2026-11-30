"""Helpers for plugin tests: fixture plugins and local git repositories as plugin sources.

Plugin sources are **bare repositories with version tags** in a temp dir, reached through
``file://`` URLs — never the network. ``PluginRepo.publish`` copies a fixture plugin into a
work tree, sets its manifest version, commits, tags and pushes.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

from untitled3000.core import jsonc

FIXTURES = Path(__file__).resolve().parent / "plugin_fixtures"
GIT = shutil.which("git")


def isolated_git_env(tmp: Path) -> dict[str, str]:
    """Keep the user's git config (signing, hooks, credential helpers) out of the tests."""
    tmp.mkdir(parents=True, exist_ok=True)
    empty = tmp / "empty-gitconfig"
    empty.write_text("")
    return {
        "GIT_CONFIG_GLOBAL": str(empty),
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }


def sh(cwd: Path, *args: str) -> str:
    assert GIT is not None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    r = subprocess.run([GIT, *args], cwd=cwd, capture_output=True, check=False, creationflags=flags)
    if r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {r.stderr.decode(errors='replace')}")
    return r.stdout.decode()


def copy_fixture(name: str, dest: Path, *, version: str | None = None, **manifest: object) -> Path:
    """Copy ``plugin_fixtures/<name>`` to ``dest``; optionally change manifest fields."""
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(FIXTURES / name, dest, ignore=shutil.ignore_patterns("__pycache__"))
    if version is not None or manifest:
        path = dest / "plugin.json"
        data = jsonc.loads(path.read_text(encoding="utf-8"))
        if version is not None:
            data["version"] = version
        data.update(manifest)
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return dest


class PluginRepo:
    """A bare repository (the "remote") plus a work tree that publishes to it."""

    def __init__(self, root: Path, fixture: str) -> None:
        self.fixture = fixture
        self.bare = root / f"{fixture}.git"
        self.work = root / f"{fixture}-work"
        self.bare.mkdir(parents=True)
        sh(self.bare, "init", "-q", "--bare", "-b", "main")
        self.work.mkdir(parents=True)
        sh(self.work, "init", "-q", "-b", "main")
        sh(self.work, "config", "core.autocrlf", "false")
        sh(self.work, "config", "commit.gpgsign", "false")
        sh(self.work, "config", "tag.gpgsign", "false")
        sh(self.work, "remote", "add", "origin", str(self.bare))

    @property
    def url(self) -> str:
        return self.bare.as_uri()

    def publish(
        self,
        version: str,
        *,
        tag: str | None = "v{version}",
        branch: str = "main",
        edit: dict[str, str] | None = None,
        **manifest: object,
    ) -> str:
        """Commit the fixture at ``version`` (+ files in ``edit``), tag it, push it."""
        for p in self.work.iterdir():
            if p.name != ".git":
                shutil.rmtree(p) if p.is_dir() else p.unlink()
        tmp = self.work.parent / f".{self.fixture}-copy"
        copy_fixture(self.fixture, tmp, version=version, **manifest)
        for p in tmp.iterdir():
            shutil.move(str(p), self.work / p.name)
        tmp.rmdir()
        for rel, text in (edit or {}).items():
            (self.work / rel).write_text(text, encoding="utf-8")
        sh(self.work, "checkout", "-q", "-B", branch)
        sh(self.work, "add", "-A")
        sh(self.work, "commit", "-q", "--allow-empty", "-m", f"version {version}")
        refs = [branch]
        if tag:
            name = tag.format(version=version)
            sh(self.work, "tag", name)
            refs.append(f"refs/tags/{name}")
        sh(self.work, "push", "-q", "-f", "origin", *refs)
        return sh(self.work, "rev-parse", "HEAD").strip()


class MonoRepo:
    """A bare **monorepo** of several plugins (one folder each, ``README.md`` at the root)
    plus a work tree that publishes to it with per-plugin tags ``<plugin>/v<version>``."""

    def __init__(self, root: Path, name: str = "plugins") -> None:
        self.bare = root / f"{name}.git"
        self.work = root / f"{name}-work"
        self.bare.mkdir(parents=True)
        sh(self.bare, "init", "-q", "--bare", "-b", "main")
        self.work.mkdir(parents=True)
        sh(self.work, "init", "-q", "-b", "main")
        for key, value in (
            ("core.autocrlf", "false"),
            ("commit.gpgsign", "false"),
            ("tag.gpgsign", "false"),
        ):
            sh(self.work, "config", key, value)
        sh(self.work, "remote", "add", "origin", str(self.bare))
        (self.work / "README.md").write_text("# plugins\n", encoding="utf-8")

    @property
    def url(self) -> str:
        return self.bare.as_uri()

    def publish(
        self,
        fixture: str,
        version: str,
        *,
        folder: str | None = None,
        tag: str | None = "{name}/v{version}",
        edit: dict[str, str] | None = None,
        **manifest: object,
    ) -> str:
        """Put fixture ``fixture`` at ``version`` into ``folder`` (default: its name), commit
        on main, tag it (``{name}`` = the folder's last component), push."""
        folder = folder or fixture
        dest = self.work / folder
        copy_fixture(fixture, dest, version=version, **manifest)
        for rel, text in (edit or {}).items():
            (dest / rel).write_text(text, encoding="utf-8")
        sh(self.work, "add", "-A")
        sh(self.work, "commit", "-q", "--allow-empty", "-m", f"{folder} {version}")
        refs = ["main"]
        if tag:
            name = tag.format(name=Path(folder).name, version=version)
            sh(self.work, "tag", "-a", "-m", name, name)  # annotated, like real releases
            refs.append(f"refs/tags/{name}")
        sh(self.work, "push", "-q", "-f", "origin", *refs)
        return sh(self.work, "rev-parse", "HEAD").strip()


def zip_of(folder: Path, top: str | None = "repo-1.0.0") -> bytes:
    """A zip of ``folder`` like GitHub's archives (one top folder) or flat (``top=None``)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for p in sorted(folder.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                rel = p.relative_to(folder).as_posix()
                zf.write(p, f"{top}/{rel}" if top else rel)
    return buf.getvalue()
