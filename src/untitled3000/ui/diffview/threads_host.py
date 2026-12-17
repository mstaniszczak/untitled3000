"""The window side of an agent diff tab's review threads: :class:`TabThreadsHost` implements
:class:`~.threads.ThreadsHost` with the frame (the Claude Code prompt box) and the app's thread
store. The thread logic itself is wx-free (``threads.py``)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from untitled3000.core.review import threads as T
from untitled3000.ui.diffview.threads import NO_TERMINAL

if TYPE_CHECKING:
    from untitled3000.services.review.thread_store import ThreadStore
    from untitled3000.ui.diffview.tab import DiffTab

ACTIONS_SERVICE = "claude_actions"


class TabThreadsHost:
    def __init__(self, tab: DiffTab) -> None:
        self.tab = tab
        self.frame = tab.frame
        self.app = tab.app

    @property
    def store(self) -> ThreadStore:
        return self.app.review_threads

    @property
    def root(self) -> Path | None:
        return self.frame.project_root

    def _actions(self) -> Any:
        ext = self.frame.ext
        return ext.get(ACTIONS_SERVICE) if ext.has(ACTIONS_SERVICE) else None

    def unavailable(self) -> str:
        from untitled3000.ui.bridge.presence import claude_shown
        from untitled3000.ui.review_assist import agent_guide_wanted

        if not agent_guide_wanted(self.app.settings):
            return "Review threads are off (settings review.enabled, review.agent_guide)"
        actions = self._actions()
        if actions is None or not claude_shown(self.frame) or not actions.available():
            return NO_TERMINAL
        return ""

    def ask(
        self,
        path: Path,
        draft: T.ThreadPrompt,
        body: str,
        delivered: Callable[[str, str, str], None],
    ) -> None:
        actions = self._actions()
        if actions is None:
            self.frame.set_status_message(NO_TERMINAL)
            return
        actions.review_thread(path, draft, body, self.tab, delivered)

    def load(self, root: Path, done: Callable[[], None]) -> None:
        self.app.load_review_threads(root, done)

    def changed(self) -> None:
        from untitled3000.ui.review_assist import threads_changed

        threads_changed(self.app)
