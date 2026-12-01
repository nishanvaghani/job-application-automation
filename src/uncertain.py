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

import json
import os
import re
import tempfile
import threading
import time
import uuid
from difflib import SequenceMatcher
from pathlib import Path


def _normkey(question: str) -> str:
    q = (question or "").lower()
    q = re.sub(r"[^a-z0-9 ]", " ", q)
    return re.sub(r"\s+", " ", q).strip()


class ReviewQueue:
    """File-backed, thread-safe queue of applications with guessed answers."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._items: list[dict] = []
        self._mtime = 0.0
        self._load()

    # ------------------------------------------------------------------ file io
    def _load(self) -> None:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            self._items = []
            self._mtime = 0.0
            return
        if mtime == self._mtime and self._items:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._items = data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001 — corrupt/empty file -> start fresh
            self._items = []
        self._mtime = mtime

    def _write(self) -> None:
        # Atomic write (mkstemp + os.replace): several apply workers can each
        # flag a guess around the same time, same file — a plain write_text
        # could leave a half-written/corrupt file if two race.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent),
                                   prefix=self.path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(self._items, indent=2, ensure_ascii=False))
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        try:
            self._mtime = self.path.stat().st_mtime
        except OSError:
            pass

    # ------------------------------------------------------------------ mutate
    def add(self, *, company: str, role: str, url: str, ats: str, shot: str,
            guesses: list[dict]) -> None:
        """One entry per application. `guesses` is a list of
        {"question": str, "note": str, "learnable": bool}."""
        if not guesses:
            return
        now = time.time()
        with self._lock:
            self._load()
            # A uuid suffix, not just a millisecond timestamp: several parallel
            # apply workers can flag a guess for the SAME company in the same
            # millisecond, and a collided id silently breaks resolve/retry/
            # dismiss for whichever item isn't first in the list.
            self._items.append({
                "id": f"{ats}:{company}:{uuid.uuid4().hex[:10]}",
                "company": company, "role": role, "url": url, "ats": ats,
                "shot": shot, "ts": now, "guesses": guesses,
            })
            self._write()

    def resolve_guess(self, item_id: str, question: str) -> bool:
        """Drop ONE guessed question off an item (it's been corrected and
        learned elsewhere). Drops the whole item once every guess on it is
        resolved. Returns whether the item was found."""
        with self._lock:
            self._load()
            for it in self._items:
                if it.get("id") == item_id:
                    it["guesses"] = [g for g in it.get("guesses", [])
                                     if g.get("question") != question]
                    if not it["guesses"]:
                        self._items.remove(it)
                    self._write()
                    return True
            return False

    def remove(self, item_id: str) -> bool:
        with self._lock:
            self._load()
            before = len(self._items)
            self._items = [it for it in self._items if it.get("id") != item_id]
            if len(self._items) != before:
                self._write()
                return True
            return False

    # ------------------------------------------------------------------ read
    def list(self) -> list[dict]:
        with self._lock:
            self._load()
            return list(self._items)

    def __len__(self) -> int:
        self._load()
        return len(self._items)


class SkippedQuestions:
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

    def __init__(self, path: Path, threshold: float = 0.9):
        self.path = Path(path)
        self.threshold = threshold
        self._lock = threading.Lock()
        self._keys: list[str] = []
        self._mtime = 0.0
        self._load()

    def _load(self) -> None:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            self._keys = []
            self._mtime = 0.0
            return
        if mtime == self._mtime and self._keys:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self._keys = data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001 — corrupt/empty file -> start fresh
            self._keys = []
        self._mtime = mtime

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent),
                                   prefix=self.path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(self._keys, indent=2, ensure_ascii=False))
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        try:
            self._mtime = self.path.stat().st_mtime
        except OSError:
            pass

    def add(self, question: str) -> None:
        key = _normkey(question)
        if not key:
            return
        with self._lock:
            self._load()
            if key not in self._keys:
                self._keys.append(key)
                self._write()

    def is_skipped(self, question: str) -> bool:
        key = _normkey(question)
        if not key:
            return False
        with self._lock:
            self._load()
            if key in self._keys:
                return True
            return any(SequenceMatcher(None, key, k).ratio() >= self.threshold
                       for k in self._keys)

    def remove(self, key: str) -> bool:
        with self._lock:
            self._load()
            if key in self._keys:
                self._keys.remove(key)
                self._write()
                return True
            return False

    def list(self) -> list[str]:
        with self._lock:
            self._load()
            return list(self._keys)

    def __len__(self) -> int:
        self._load()
        return len(self._keys)
