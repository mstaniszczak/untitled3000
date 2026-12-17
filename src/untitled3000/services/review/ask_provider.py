"""The annotation provider of "ask the agent" (order 50; no wx).

On every hunk that changes a line it offers the action *Ask the agent* (``on_action`` hands
the hunk to ``on_ask``, which the UI turns into the prompt box), and on a diff that is not an
agent diff it puts a note on the hunk of each question asked about the file (a review thread
with ``origin == "ask"``): "Asked - the answer will appear here" until the agent answers, then
the answer (``core.review.ask.annotate_threads``). The setting ``review.agent_guide`` off
(``enabled()``) -> nothing: the tool needs the same endpoint.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from untitled3000.core.review.annotations import DiffFacts, HunkAnnotation, HunkFacts
from untitled3000.core.review.ask import (
    ACTION_ID,
    ORDER,
    PROVIDER_ID,
    RESOLVE_ID,
    annotate_threads,
    answered_at,
    hunk_span,
)
from untitled3000.services.review.thread_store import ThreadStore

__all__ = ["ORDER", "PROVIDER_ID", "AskProvider"]

#: ``on_ask(facts, hunk)``: called on the runtime's loop; the UI posts it to the GUI thread
type AskFn = Callable[[DiffFacts, HunkFacts], None]


class AskProvider:
    def __init__(
        self,
        store: ThreadStore,
        enabled: Callable[[], bool] = lambda: True,
        on_ask: AskFn | None = None,
        on_resolved: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self.enabled = enabled
        self.on_ask = on_ask
        self.on_resolved = on_resolved

    @property
    def id(self) -> str:
        return PROVIDER_ID

    async def annotate(self, facts: DiffFacts) -> Sequence[HunkAnnotation]:
        if facts.worktree is None or not self.enabled():
            return []
        rel, threads = self.store.for_file(facts.worktree)
        return annotate_threads(threads, facts, rel)

    async def on_action(
        self, action: str, hunk: HunkFacts, key: str | None, facts: DiffFacts
    ) -> str | None:
        if action == RESOLVE_ID and self.enabled():
            if facts.worktree is None:
                raise ValueError("This diff has no project folder to keep questions in")
            rel, found = self.store.for_file(facts.worktree)
            done = answered_at(found, facts, rel, hunk.index)
            if not done:
                raise ValueError("No answered question on this hunk")
            for th in done:
                self.store.set_resolved(th.id, True)
            if self.on_resolved is not None:
                self.on_resolved()
            return f"Resolved {len(done)} question" + ("s" if len(done) > 1 else "")
        if action != ACTION_ID or self.on_ask is None or not self.enabled():
            raise ValueError("Asking the agent is not available")
        if hunk_span(hunk) is None:
            raise ValueError("This hunk changes no line")
        self.on_ask(facts, hunk)
        return None
