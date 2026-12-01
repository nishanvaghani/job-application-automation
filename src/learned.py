"""A learned-answers store the bot grows by ASKING you.

When a question isn't covered by your profile, custom_answers, the LLM, or this
store, the bot asks you for the answer (in the terminal for CLI runs, or in the
Control Center for dashboard runs), then SAVES it here. Every future occurrence
of the same (or a very similar) question is answered automatically from this
file — no AI, no re-asking.

Stored as human-readable JSON at config/learned_answers.json so you can also
read or hand-edit it. The employer name is templated out as {company} so one
saved answer adapts to every company that asks the same thing.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path


def _normkey(question: str, company: str = "") -> str:
    q = (question or "").lower()
    if company:
        q = q.replace(company.lower(), " ")
    q = re.sub(r"[^a-z0-9 ]", " ", q)
    return re.sub(r"\s+", " ", q).strip()


class LearnedAnswers:
    def __init__(self, path: Path, threshold: float = 0.9):
        self.path = Path(path)
        self.threshold = threshold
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
        # Atomic write: with several apply workers running in parallel (each its
        # own LearnedAnswers instance on the same file), a plain write_text could
        # leave a half-written/corrupt file if two save concurrently. Write a
        # UNIQUE temp (mkstemp — two writers must not share one temp name, or the
        # second os.replace races the first) then os.replace (atomic) so a reader
        # always sees a complete file; concurrent writers just last-writer-win.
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

    # ------------------------------------------------------------------ lookup
    def get(self, question: str, company: str = "") -> str | None:
        """Return a saved answer for this/similar question, else None."""
        key = _normkey(question, company)
        if not key:
            return None
        with self._lock:
            self._load()
            ans = None
            for it in self._items:                       # exact normalized key
                if it.get("match") == key:
                    ans = it.get("answer")
                    break
            if ans is None:                              # fuzzy
                best, score = None, 0.0
                for it in self._items:
                    r = SequenceMatcher(None, key, it.get("match", "")).ratio()
                    if r > score:
                        best, score = it.get("answer"), r
                if best is not None and score >= self.threshold:
                    ans = best
        if not ans:
            return None
        return ans.replace("{company}", company) if company else ans.replace("{company}", "").strip()

    def candidates(self, question: str, company: str = "", floor: float = 0.4,
                   limit: int = 5) -> list[dict]:
        """Near-miss matches — textually related enough to be worth a semantic
        second look, but below get()'s strict fuzzy threshold (so get() already
        returned None for this exact call). Used for the LLM-backed paraphrase
        fallback: different companies often ask the identical screening question
        in genuinely different words ("Are you a U.S. Citizen?" vs "Do you hold
        United States citizenship?"), which score low on character-level
        similarity despite meaning the same thing — this is the pre-filter that
        keeps the LLM check cheap (a handful of plausible candidates, not all
        thousand-plus saved answers) rather than a semantic search over
        everything."""
        key = _normkey(question, company)
        if not key:
            return []
        with self._lock:
            self._load()
            scored = []
            for it in self._items:
                r = SequenceMatcher(None, key, it.get("match", "")).ratio()
                if floor <= r < self.threshold:
                    scored.append((r, it))
            scored.sort(key=lambda t: -t[0])
            out = []
            for r, it in scored[:limit]:
                ans = it.get("answer", "")
                ans = ans.replace("{company}", company) if company else ans.replace("{company}", "").strip()
                out.append({"question": it.get("question", ""), "answer": ans, "score": round(r, 3)})
            return out

    def save(self, question: str, answer: str, company: str = "") -> None:
        key = _normkey(question, company)
        if not key or not (answer or "").strip():
            return
        templated = (re.sub(re.escape(company), "{company}", answer, flags=re.IGNORECASE)
                     if company else answer)
        with self._lock:
            self._load()
            for it in self._items:                       # update in place if exists
                if it.get("match") == key:
                    it["answer"] = templated
                    it["question"] = question
                    it["ts"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    self._write()
                    return
            self._items.append({
                "match": key, "question": question, "answer": templated,
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })
            self._write()

    # ------------------------------------------------------------------ manage
    def all(self) -> list[dict]:
        """Every saved Q&A (newest first) — for the dashboard's review screen."""
        with self._lock:
            self._load()
            return [dict(it) for it in reversed(self._items)]

    def update(self, match: str, answer: str) -> bool:
        """Edit the saved answer for an entry (by its normalized key)."""
        with self._lock:
            self._load()
            for it in self._items:
                if it.get("match") == match:
                    it["answer"] = (answer or "").strip()
                    it["ts"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    self._write()
                    return True
            return False

    def delete(self, match: str) -> bool:
        """Remove a saved Q&A (by its normalized key)."""
        with self._lock:
            self._load()
            before = len(self._items)
            self._items = [it for it in self._items if it.get("match") != match]
            if len(self._items) != before:
                self._write()
                return True
            return False

    def __len__(self) -> int:
        self._load()
        return len(self._items)
