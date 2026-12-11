"""The questions asked about hunks, in memory and bounded (no wx).

One :class:`QuestionStore` per application. A question is added on the GUI thread when the
reviewer sends the prompt; the agent's answer arrives on the ``AsyncRuntime``'s loop
(``ask_tool.handle``) and the annotation provider reads the store from the loop as well, so
every method takes the lock.

Questions belong to the **terminal** that was asked, its project and its window (terminal ids
are per window; ``Question.scope``): an answer from another
terminal, for an unknown id or for one that expired is refused. At most
:data:`MAX_PER_TERMINAL` questions per terminal and :data:`MAX_TERMINALS` terminals are kept
(the oldest go first); a question expires :data:`MAX_AGE_S` seconds after it was asked.
Nothing is written to disk.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace

from untitled3000.core.paths import path_key
from untitled3000.core.review.ask import Answer, Question

MAX_PER_TERMINAL = 30
MAX_TERMINALS = 16
#: seconds a question stays answerable (12 hours)
MAX_AGE_S = 12 * 3600


class QuestionRefused(ValueError):
    """The answer cannot be kept; the text is for the model."""


class QuestionStore:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        #: (window scope, root key, terminal) -> its questions by id, oldest first; the
        #: most recently used terminal last
        self._by_terminal: OrderedDict[tuple[str, str, str], OrderedDict[str, Question]] = (
            OrderedDict()
        )

    def now(self) -> float:
        return self._clock()

    def new_id(self) -> str:
        """An id no kept question has (``q`` and six hex digits)."""
        with self._lock:
            taken = {q for qs in self._by_terminal.values() for q in qs}
        while True:
            qid = "q" + secrets.token_hex(3)
            if qid not in taken:
                return qid

    def add(self, question: Question) -> None:
        """Keep ``question`` (its ``root`` must be a :func:`path_key`)."""
        key = (question.scope, question.root, question.terminal)
        with self._lock:
            self._purge()
            qs = self._by_terminal.pop(key, OrderedDict())
            self._by_terminal[key] = qs  # the most recently asked terminal last
            qs[question.id] = question
            while len(qs) > MAX_PER_TERMINAL:
                qs.popitem(last=False)
            while len(self._by_terminal) > MAX_TERMINALS:
                self._by_terminal.popitem(last=False)

    def _purge(self) -> None:
        limit = self._clock() - MAX_AGE_S
        for key in list(self._by_terminal):
            qs = self._by_terminal[key]
            for qid in [i for i, q in qs.items() if q.asked < limit]:
                del qs[qid]
            if not qs:
                del self._by_terminal[key]

    def remove(self, question_id: str, *, scope: str = "") -> bool:
        """Forget question ``question_id`` of window ``scope`` (its prompt never went out).
        True when it was kept."""
        with self._lock:
            for key, qs in list(self._by_terminal.items()):
                if key[0] == scope and qs.pop(question_id, None) is not None:
                    if not qs:
                        del self._by_terminal[key]
                    return True
        return False

    def answer(self, root: object, terminal: str, answer: Answer, *, scope: str = "") -> Question:
        """Keep ``answer`` for its question of ``terminal`` in project ``root``; returns the
        question as it is now. Raises :class:`QuestionRefused` (unknown, expired, asked in
        another terminal, or already answered)."""
        key = (scope, path_key(str(root)), terminal)
        with self._lock:
            self._purge()
            q = self._by_terminal.get(key, {}).get(answer.question_id)
            if q is None:
                raise QuestionRefused(
                    f"Unknown or expired question id {answer.question_id!r} (a question can "
                    "only be answered by the terminal it was asked in, within 12 hours). "
                    "Nothing was kept: answer in the terminal instead."
                )
            if q.answer is not None:
                raise QuestionRefused(f"Question {q.id} was already answered. Nothing was changed.")
            q.answer = answer.text
            q.answered = self._clock()
            if answer.path is not None and answer.start is not None and answer.end is not None:
                # the answer names its own lines: they show there when a hunk is touched;
                # the question's own hunk stays its anchor (the note never shows nowhere)
                q.alt_path = path_key(answer.path)
                q.alt_rel = answer.rel
                q.alt_start, q.alt_end, q.alt_digest = answer.start, answer.end, None
            self._by_terminal.move_to_end(key)  # in use: the last to go
            return replace(q)

    def for_file(self, file_key: str) -> list[Question]:
        """Copies of the questions about the file ``file_key`` (:func:`path_key`), the oldest
        first."""
        with self._lock:
            self._purge()
            found = [
                replace(q)
                for qs in self._by_terminal.values()
                for q in qs.values()
                if q.path == file_key or q.alt_path == file_key
            ]
        return sorted(found, key=lambda q: q.asked)

    def remember(self, question_id: str, digest: str, *, alt: bool = False) -> None:
        """Remember the hunk digest the question's note (``alt``: the answer's note at the
        lines it named) was first shown on."""
        with self._lock:
            for qs in self._by_terminal.values():
                q = qs.get(question_id)
                if q is not None:
                    if alt and q.alt_digest is None:
                        q.alt_digest = digest
                    elif not alt and q.digest is None:
                        q.digest = digest
                    return

    def drop_terminal(
        self, terminal: str, root: object | None = None, *, scope: str | None = None
    ) -> bool:
        """Forget the questions of ``terminal`` (its terminal closed; ``root``: only in that
        project; ``scope``: only in that window — terminal ids are per window). True when
        any was kept."""
        rk = None if root is None else path_key(str(root))
        with self._lock:
            keys = [
                k
                for k in self._by_terminal
                if k[2] == terminal
                and (rk is None or k[1] == rk)
                and (scope is None or k[0] == scope)
            ]
            for k in keys:
                del self._by_terminal[k]
            return bool(keys)

    def questions(self) -> list[Question]:
        """Copies of every question kept (tests, diagnostics), the oldest first."""
        with self._lock:
            self._purge()
            found = [replace(q) for qs in self._by_terminal.values() for q in qs.values()]
        return sorted(found, key=lambda q: q.asked)

    def clear(self) -> None:
        with self._lock:
            self._by_terminal.clear()
