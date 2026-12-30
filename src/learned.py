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

from datetime import datetime, timezone
from pathlib import Path

from .json_store import JsonStore
from .question_match import normkey as _normkey, same_question, similarity, template_company, upgrade_key


class LearnedAnswers(JsonStore):
    shape = dict.fromkeys(("match", "question", "answer", "ts"), str)

    def __init__(self, path: Path, threshold: float = 0.9):
        super().__init__(path)
        self.threshold = threshold

    def _load(self) -> None:
        before = self._data
        super()._load()
        if self._data is not before:
            for it in self._data:
                q = it.get("question") or ""
                if "+" in q or "#" in q:
                    it["match"] = upgrade_key(it.get("match") or "", q)

    # ------------------------------------------------------------------ lookup
    def get(self, question: str, company: str = "", exact: bool = False) -> str | None:
        """Return a saved answer for this/similar question, else None.
        exact: only for this very question (the employer's name aside)."""
        found = self.find(question, company, exact)
        return found["answer"] if found else None

    def find(self, question: str, company: str = "", exact: bool = False) -> dict | None:
        """Like get(), with when it was saved: {answer, ts}."""
        key = _normkey(question, company)
        if not key:
            return None
        with self._lock:
            self._load()
            hit = None
            for it in self._data:                       # exact normalized key
                if it.get("match") == key:
                    hit = it
                    break
            if hit is None and not exact:                # fuzzy
                score = 0.0
                for it in self._data:
                    match = it.get("match", "")
                    r = similarity(key, match, self.threshold)
                    if r > score and same_question(key, match, question, it.get("question", "")):
                        hit, score = it, r
        ans = hit.get("answer") if hit else None
        if not ans:
            return None
        ans = ans.replace("{company}", company) if company else ans.replace("{company}", "").strip()
        return {"answer": ans, "ts": hit.get("ts", "")}

    def candidates(self, question: str, company: str = "", floor: float = 0.4,
                   limit: int = 5) -> list[dict]:
        """Near-miss matches — textually related enough to be worth a semantic
        second look, though get() already returned None for this exact call:
        either below its strict fuzzy threshold, or close in spelling but
        refused by same_question(). Used for the LLM-backed paraphrase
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
            for it in self._data:
                r = similarity(key, it.get("match", ""), floor)
                if r:
                    scored.append((r, it))
            scored.sort(key=lambda t: -t[0])
            out = []
            for r, it in scored[:limit]:
                ans = it.get("answer", "")
                ans = ans.replace("{company}", company) if company else ans.replace("{company}", "").strip()
                out.append({"question": it.get("question", ""), "answer": ans, "score": round(r, 3)})
            return out

    def save(self, question: str, answer: str, company: str = "") -> bool:
        """Save an answer; False if it was not saved (blank, or the file is damaged)."""
        key = _normkey(question, company)
        if not key or not (answer or "").strip():
            return False
        templated = template_company(answer, company)
        with self._writing():
            if not self._ready():
                return False
            for it in self._data:                       # update in place if exists
                if it.get("match") == key:
                    it["answer"] = templated
                    it["question"] = question
                    it["ts"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    return self._write()
            self._data.append({
                "match": key, "question": question, "answer": templated,
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })
            return self._write()

    # ------------------------------------------------------------------ manage
    def all(self) -> list[dict]:
        """Every saved Q&A (newest first) — for the dashboard's review screen."""
        with self._lock:
            self._load()
            return [dict(it) for it in reversed(self._data)]

    def update(self, match: str, answer: str) -> bool:
        """Edit the saved answer for an entry (by its normalized key)."""
        with self._writing():
            if not self._ready():
                return False
            for it in self._data:
                if it.get("match") == match:
                    it["answer"] = (answer or "").strip()
                    it["ts"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    return self._write()
            return False

    def delete(self, match: str) -> bool:
        """Remove a saved Q&A (by its normalized key)."""
        with self._writing():
            if not self._ready():
                return False
            before = len(self._data)
            self._data = [it for it in self._data if it.get("match") != match]
            if len(self._data) != before:
                return self._write()
            return False
