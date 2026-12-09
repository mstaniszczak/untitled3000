"""The annotation provider of "ask the agent" (order 50; no wx).

On every hunk that changes a line it offers the action *Ask the agent* (``on_action`` hands
the hunk to ``on_ask``, which the UI turns into the prompt box), and it puts a note on the
hunk of each question asked about the file: "Asked — the answer will appear here" until the
agent answers, then the answer (``core.review.ask.annotate_file``). The setting
``review.agent_guide`` off (``enabled()``) → nothing: the tool needs the same endpoint.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from untitled3000.core.paths import path_key
from untitled3000.core.review.annotations import DiffFacts, HunkAnnotation, HunkFacts
from untitled3000.core.review.ask import ACTION_ID, ORDER, PROVIDER_ID, annotate_file, hunk_span
from untitled3000.services.review.questions import QuestionStore

__all__ = ["ORDER", "PROVIDER_ID", "AskProvider"]

#: ``on_ask(facts, hunk)``: called on the runtime's loop; the UI posts it to the GUI thread
type AskFn = Callable[[DiffFacts, HunkFacts], None]


class AskProvider:
    def __init__(
        self,
        store: QuestionStore,
        enabled: Callable[[], bool] = lambda: True,
        on_ask: AskFn | None = None,
    ) -> None:
        self.store = store
        self.enabled = enabled
        self.on_ask = on_ask

    @property
    def id(self) -> str:
        return PROVIDER_ID

    async def annotate(self, facts: DiffFacts) -> Sequence[HunkAnnotation]:
        if facts.worktree is None or not self.enabled():
            return []
        annotations, remember = annotate_file(self.store.for_file(path_key(facts.worktree)), facts)
        for (qid, alt), digest in remember.items():
            self.store.remember(qid, digest, alt=alt)
        return annotations

    async def on_action(
        self, action: str, hunk: HunkFacts, key: str | None, facts: DiffFacts
    ) -> str | None:
        if action != ACTION_ID or self.on_ask is None or not self.enabled():
            raise ValueError("Asking the agent is not available")
        if hunk_span(hunk) is None:
            raise ValueError("This hunk changes no line")
        self.on_ask(facts, hunk)
        return None
