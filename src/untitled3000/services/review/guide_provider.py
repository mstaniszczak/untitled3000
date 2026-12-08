"""The annotation provider of the agent's review guide (order 30; no wx).

For a diff of a file some guide names (``GuideStore.for_file``) it puts the guide's notes
on the hunks their lines fall in — as notes of the author kind ``agent`` ("Agent · local
only" on the page), ``outdated`` when the lines or the hunk changed since the guide arrived
(``core.review.guide.annotate_file``). Newer guides win: a note that a newer guide repeats
(same lines and text) is shown once, from the newest. The setting ``review.agent_guide`` off
(``enabled()``) → no notes.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from untitled3000.core.paths import path_key
from untitled3000.core.review.annotations import DiffFacts, HunkAnnotation
from untitled3000.core.review.guide import GuideNote, annotate_file
from untitled3000.services.review.guides import GuideStore

PROVIDER_ID = "guide"
#: where it sits in the merge (``ui/review_assist.py``)
ORDER = 30


class GuideProvider:
    def __init__(self, store: GuideStore, enabled: Callable[[], bool] = lambda: True) -> None:
        self.store = store
        self.enabled = enabled

    @property
    def id(self) -> str:
        return PROVIDER_ID

    async def annotate(self, facts: DiffFacts) -> Sequence[HunkAnnotation]:
        if facts.worktree is None or not self.enabled():
            return []
        key = path_key(facts.worktree)
        origin: list[tuple[int, int]] = []  # position -> (guide id, note index)
        pairs: list[tuple[int, GuideNote]] = []
        anchors: dict[int, str] = {}
        seen: set[tuple[int, int, str]] = set()
        for sg in self.store.for_file(key):
            known = self.store.anchors(sg.id)
            for i, n in enumerate(sg.guide.notes):
                same = (n.start, n.end, n.text)
                if path_key(n.path) != key or same in seen:
                    continue
                seen.add(same)
                j = len(pairs)
                origin.append((sg.id, i))
                pairs.append((j, n))
                if i in known:
                    anchors[j] = known[i]
        if not pairs:
            return []
        annotations, remember = annotate_file(pairs, anchors, facts)
        for j, digest in remember.items():
            self.store.remember(*origin[j], digest)
        return annotations
