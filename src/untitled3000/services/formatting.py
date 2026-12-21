"""Running an external formatter (``format.formatters``, language packs, API 1.8.0) on a
file's text: on the editor's asyncio loop, never on the GUI thread.

``"mode": "stdin"``: the text on stdin, the new text on stdout. ``"temp_file"``: the text in
a copy with the same file name in a fresh temporary folder, ``${file}`` is that copy, the
tool changes it in place and the copy is read back (and deleted). An exit code outside
``exit_codes``, a result that is not UTF-8, an empty result for a non-empty text or a
timeout (the process tree is killed) raise :class:`FormatFailed`; a program that is not
found raises :class:`FormatterMissing`.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from untitled3000.core.language_packs import FormatterContribution, fill_run_variables
from untitled3000.services import process
from untitled3000.services.lsp.servers import resolve_command


class FormatFailed(Exception):
    """The formatter ran and failed: ``args[0]`` is short and user-facing."""


class FormatterMissing(FormatFailed):
    """The formatter's program was not found."""

    def __init__(self, message: str, program: str) -> None:
        super().__init__(message)
        self.program = program


def run_values(path: Path, project_root: Path | None) -> dict[str, str]:
    """The file variables of a formatter's command (``${file}`` …)."""
    return {
        "file": str(path),
        "fileDirname": str(path.parent),
        "fileBasename": path.name,
        "workspaceFolder": str(project_root or path.parent),
    }


def _first_line(data: bytes) -> str:
    text = data.decode("utf-8", "replace").strip()
    return text.splitlines()[0][:200] if text else ""


async def run_formatter(
    fmt: FormatterContribution,
    argv: Sequence[str],
    text: str,
    *,
    path: Path,
    project_root: Path | None,
    trusted: bool,
    timeout_s: float,
    tools: Mapping[str, str] | None = None,
    project_dirs: Sequence[str] = (),
    install_hint: str = "",
    search_path: str | None = None,
) -> str:
    """The formatted text (module doc). ``argv``: the formatter's command for this OS;
    ``tools``: values of ``${node}`` / ``${python}`` … left in it (a user's formatter)."""
    title = fmt.title or fmt.name
    root = project_root or path.parent
    tmp: Path | None = None
    target = path
    try:
        if fmt.mode == "temp_file":
            tmp = Path(tempfile.mkdtemp(prefix="u3k-fmt-"))
            target = tmp / path.name
            target.write_bytes(text.encode("utf-8"))
        values = {**(tools or {}), **run_values(target, project_root)}
        if fmt.mode == "temp_file":
            values["workspaceFolder"] = str(root)  # the project, not the copy's folder
        try:
            filled = fill_run_variables(tuple(argv), values)
        except ValueError as e:
            raise FormatFailed(f"{title}: {e}") from None
        resolved = resolve_command(
            list(filled),
            root,
            search_path=search_path,
            trusted=trusted,
            project_dirs=project_dirs,
        )
        if resolved is None:
            hint = install_hint or f"install it or set format.formatters.{fmt.name}.command"
            raise FormatterMissing(f"{title}: {filled[0]} not found — {hint}", filled[0])
        cwd = root if fmt.cwd == "project" else path.parent
        env = {**os.environ, **fmt.env}
        stdin = text.encode("utf-8") if fmt.mode == "stdin" else b""
        try:
            res = await process.run(resolved, cwd=cwd, env=env, input=stdin, timeout=timeout_s)
        except TimeoutError:
            raise FormatFailed(f"{title}: timed out after {timeout_s:.1f} s") from None
        except (OSError, ValueError) as e:
            raise FormatFailed(f"{title}: could not start: {e}") from None
        if res.returncode not in fmt.exit_codes:
            why = _first_line(res.stderr) or _first_line(res.stdout)
            raise FormatFailed(f"{title}: exit code {res.returncode}" + (f": {why}" if why else ""))
        out = res.stdout if fmt.mode == "stdin" else target.read_bytes()
        try:
            new = out.decode("utf-8")
        except UnicodeDecodeError:
            raise FormatFailed(f"{title}: the result is not UTF-8 text") from None
        if not new and text:
            raise FormatFailed(f"{title}: returned no text")
        return new
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
