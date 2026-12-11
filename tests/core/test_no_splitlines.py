r"""Guard: document text is split by ``core.lines``, never by ``str.splitlines()``.

``splitlines()`` also breaks on ``\x0b``, ``\x0c``, ``\x1c``-``\x1e``, ``\x85``, U+2028 and
U+2029, so line numbers drift from the editor's (Scintilla / LSP). The modules below work on
document text whose line numbers matter and must not call it. To add a module, list it here;
``splitlines()`` on process output, config text or logs elsewhere is fine and not checked.
"""

from __future__ import annotations

from pathlib import Path

import untitled3000

ROOT = Path(untitled3000.__file__).parent

GUARDED = [
    "core/positions.py",
    "core/textpos.py",
    "core/line_changes.py",
    "core/minimal_edit.py",
    "core/conflicts.py",
    "core/hunk_restore.py",
    "core/review_lines.py",
    "core/markdown/outline.py",
    "core/review/annotations.py",
    "core/review/ask.py",
    "core/review/guide.py",
    "core/review/state.py",
    "core/review/triage.py",
    "core/semantic_diff/model.py",
    "core/semantic_diff/python.py",
    "core/semantic_diff/registry.py",
    "core/semantic_diff/whitespace.py",
    "services/forge/provider.py",
    "services/lsp/documents.py",
    "services/lsp/mapping.py",
]


def test_guarded_modules_do_not_use_splitlines() -> None:
    offenders = []
    for rel in GUARDED:
        path = ROOT / rel
        assert path.is_file(), rel
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            if "splitlines(" in code and "str.splitlines" not in line:
                offenders.append(f"{rel}:{n}")
    assert not offenders, "use core.lines instead of splitlines(): " + ", ".join(offenders)
