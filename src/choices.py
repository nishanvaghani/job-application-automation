"""Your picks from a form's own list of choices, e.g. "MS/MA" where your general
answer is "Master's Degree". A pick is reused only when the same question offers the
same choices, so it never replaces the general answer in learned_answers.json.

Stored as human-readable JSON at config/choice_answers.json."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path

from .json_store import JsonStore
from .question_match import normkey, same_question, similarity, without_company


def _tidy(text: str) -> str:
    return " ".join((text or "").replace("’", "'").replace("‘", "'").lower().split())


class MultiOptions(list):
    """The options of a question that takes several answers (tick boxes, a
    multi-select dropdown). Read from the form itself: the wording often doesn't say."""


def split_choices(raw: str, options: list[str]) -> list[str]:
    """The options named in an answer like "Kafka, SQL at scale", in form order. An
    option may hold commas itself. [] unless the WHOLE answer is options: a sentence
    that only mentions one is not a pick."""
    left, picked = _tidy(raw), set()
    if len(left) > 100 + 2 * sum(len(o) + 5 for o in options):     # more than all of them: skip the slow part
        return []
    for o in sorted(options, key=lambda o: -len(_tidy(o))):
        n = _tidy(o)
        if n:
            left, hits = re.subn(rf"(?<!\w){re.escape(n)}(?!\w)", "\0", left)
            if hits:
                picked.add(o)
    if re.sub(r"\band\b|[\s,;/&|\0]", "", left):
        return []
    return [o for o in options if o in picked]


def choice_key(option: str, company: str = "") -> str:
    """Unlike normkey(), keeps symbols: "<5" and ">5" are different choices."""
    return _tidy(without_company(str(option), company))


def choices_key(options, company: str = "") -> list[str]:
    return sorted({choice_key(o, company) for o in options or []} - {""})


class ChoiceAnswers(JsonStore):
    shape = {**dict.fromkeys(("match", "key", "question", "answer", "company", "ts"), str),
             **dict.fromkeys(("options", "choices", "picks"), [str])}

    def __init__(self, path: Path, threshold: float = 0.9):
        super().__init__(path)
        self.threshold = threshold

    # ------------------------------------------------------------------ lookup
    def find(self, question: str, options, company: str = "") -> dict | None:
        """{answer, ts} for this question with exactly these choices, else None.
        The answer is in the form's own words; several picks are joined by ", "."""
        key, offered = normkey(question, company), choices_key(options, company)
        if not key or not offered:
            return None
        with self._lock:
            self._load()
            same = [it for it in self._data if it.get("choices") == offered]
        best, score = None, 0.0
        for it in same:
            k = it.get("key", "")
            r = 1.1 if k == key else similarity(key, k, self.threshold)
            if r > score and (k == key or same_question(key, k, question, it.get("question", ""))):
                best, score = it, r
        picked = [o for o in options if best and choice_key(o, company) in best.get("picks", [])]
        return {"answer": ", ".join(picked), "ts": best.get("ts", "")} if picked else None

    def get(self, question: str, options, company: str = "") -> str | None:
        found = self.find(question, options, company)
        return found["answer"] if found else None

    def all(self) -> list[dict]:
        with self._lock:
            self._load()
            return [dict(it) for it in reversed(self._data)]

    # ------------------------------------------------------------------ change
    def save(self, question: str, options, answer: str, company: str = "") -> bool:
        """False if it was not saved, which includes an answer that isn't a choice."""
        key, offered = normkey(question, company), choices_key(options, company)
        picks = split_choices(answer, list(options or []))
        if not key or not picks:
            return False
        ident = hashlib.sha256("\n".join([key, *offered]).encode()).hexdigest()[:20]
        entry = {"match": f"choice:{ident}", "key": key, "question": question, "options": list(options),
                 "choices": offered, "company": company}
        with self._writing():
            if not self._ready():
                return False
            self._data = [it for it in self._data if it.get("match") != entry["match"]]
            self._data.append({**entry, **self._picked(picks, company)})
            return self._write()

    @staticmethod
    def _picked(picks: list[str], company: str) -> dict:
        return {"answer": ", ".join(picks), "picks": [choice_key(p, company) for p in picks],
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds")}

    def update(self, match: str, answer: str) -> bool:
        with self._writing():
            if not self._ready():
                return False
            for it in self._data:
                if it.get("match") == match:
                    picks = split_choices(answer, it.get("options", []))
                    if not picks:
                        return False
                    it.update(self._picked(picks, it.get("company", "")))
                    return self._write()
            return False

    def delete(self, match: str) -> bool:
        with self._writing():
            if not self._ready():
                return False
            left = [it for it in self._data if it.get("match") != match]
            if len(left) == len(self._data):
                return False
            self._data = left
            return self._write()
