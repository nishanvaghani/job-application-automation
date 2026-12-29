"""A dashboard-visible queue of GUESSED answers — applications held back as
dry_run because one or more answers weren't confident (a generic cover-letter
filler, an "Other" dropdown fallback, a widget click that didn't register).

Historically these only lived in screenshots/uncertain/*.txt for manual
review. This queue surfaces the same events on the dashboard's "Needs Review"
panel so a guess can be corrected in place — the correction is saved to
LearnedAnswers (so the same question is never guessed again) and the held
application can be resubmitted right there.

One entry per APPLICATION (unlike PendingQuestions, which dedupes globally by
question) because each entry carries the specific retry `url` for that dry
run. Stored as human-readable JSON at config/review_queue.json.
"""
from __future__ import annotations

import time
import uuid
from pathlib import Path

from .json_store import JsonStore
from .question_match import normkey as _normkey, same_question, similarity


class ReviewQueue(JsonStore):
    """File-backed, thread-safe queue of applications with guessed answers."""

    # ------------------------------------------------------------------ mutate
    def add(self, *, company: str, role: str, url: str, ats: str, shot: str,
            guesses: list[dict]) -> bool:
        """One entry per application. `guesses` is a list of
        {"question": str, "note": str, "learnable": bool}."""
        if not guesses:
            return False
        now = time.time()
        with self._writing():
            if not self._ready():
                return False
            # A uuid suffix, not just a millisecond timestamp: several parallel
            # apply workers can flag a guess for the SAME company in the same
            # millisecond, and a collided id silently breaks resolve/retry/
            # dismiss for whichever item isn't first in the list.
            self._data.append({
                "id": f"{ats}:{company}:{uuid.uuid4().hex[:10]}",
                "company": company, "role": role, "url": url, "ats": ats,
                "shot": shot, "ts": now, "guesses": guesses,
            })
            return self._write()

    def resolve_guess(self, item_id: str, question: str) -> bool:
        """Drop ONE guessed question off an item (it's been corrected and
        learned elsewhere). Drops the whole item once every guess on it is
        resolved. Returns whether the item was found."""
        with self._writing():
            if not self._ready():
                return False
            for it in self._data:
                if it.get("id") == item_id:
                    it["guesses"] = [g for g in it.get("guesses", [])
                                     if g.get("question") != question]
                    if not it["guesses"]:
                        self._data.remove(it)
                    return self._write()
            return False

    def remove(self, item_id: str) -> bool:
        with self._writing():
            if not self._ready():
                return False
            before = len(self._data)
            self._data = [it for it in self._data if it.get("id") != item_id]
            if len(self._data) != before:
                return self._write()
            return False

    # ------------------------------------------------------------------ read
    def list(self) -> list[dict]:
        with self._lock:
            self._load()
            return list(self._data)


class SkippedQuestions(JsonStore):
    """Questions you've told the "Needs Review" panel to stop holding for
    review — the "Always guess this" button. This does NOT save an answer
    anywhere (that's what LearnedAnswers is for, and saving free text there
    means it gets typed verbatim into every future occurrence — not what
    "just guess" means). It only suppresses the dry-run hold / review-queue
    entry; the bot still guesses fresh (LLM/snap-to-option) every time, you
    just aren't stopped to confirm the result first.

    Matched fuzzily (like LearnedAnswers) so a close rewording of the same
    question is covered too, not just an exact string match. Stored as
    human-readable JSON at config/skipped_review.json.
    """

    item = str

    def __init__(self, path: Path, threshold: float = 0.9):
        super().__init__(path)
        self.threshold = threshold

    def add(self, question: str) -> bool:
        key = _normkey(question)
        if not key:
            return False
        with self._writing():
            if not self._ready():
                return False
            if key not in self._data:
                self._data.append(key)
                return self._write()
            return True

    def is_skipped(self, question: str) -> bool:
        key = _normkey(question)
        if not key:
            return False
        with self._lock:
            self._load()
            if key in self._data:
                return True
            return any(similarity(key, k, self.threshold) and same_question(key, k, question)
                       for k in self._data)

    def remove(self, key: str) -> bool:
        with self._writing():
            if not self._ready():
                return False
            if key in self._data:
                self._data.remove(key)
                return self._write()
            return False

    def list(self) -> list[str]:
        with self._lock:
            self._load()
            return list(self._data)
