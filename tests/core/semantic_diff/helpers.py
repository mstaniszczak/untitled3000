"""Helpers of the semantic diff vectors: a real diff document's facts, the verdicts."""

from __future__ import annotations

from untitled3000.core.diffdoc import from_texts
from untitled3000.core.review.annotations import DiffFacts, FileTexts, facts_of
from untitled3000.core.semantic_diff import Options, Verdict, analyze


def facts(
    old: str | None,
    new: str | None,
    *,
    path: str = "pkg/app.py",
    context: int = 3,
    ignore_whitespace: bool = False,
    others: tuple[FileTexts, ...] = (),
) -> DiffFacts:
    doc = from_texts(old, new, context=context, ignore_whitespace=ignore_whitespace)
    return facts_of(
        doc,
        path=path,
        kind="working",
        worktree=None,
        old_text=old,
        new_text=new,
        ignore_whitespace=ignore_whitespace,
        others=others,
    )


def verdicts(
    old: str | None, new: str | None, options: Options | None = None, **kw: object
) -> tuple[DiffFacts, dict[int, Verdict]]:
    f = facts(old, new, **kw)  # pyright: ignore[reportArgumentType]
    return f, {v.hunk: v for v in analyze(f, options or Options())}


def kinds(
    old: str | None, new: str | None, options: Options | None = None, **kw: object
) -> list[str | None]:
    """The verdict kind of every hunk, in order (None: no verdict)."""
    f, vs = verdicts(old, new, options, **kw)
    assert f.hunks, "the vector has no hunk"
    return [vs[h.index].kind if h.index in vs else None for h in f.hunks]
