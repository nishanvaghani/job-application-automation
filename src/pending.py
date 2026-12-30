"""A persistent queue of UNKNOWN questions captured during unattended runs.

When the bot hits a form question it can't answer (not in your profile, the
answer cache, the learned store, or from the LLM) AND nobody is watching to be
asked live — a headless/cron run, or a dashboard run that timed out waiting —
it would otherwise just guess and forget. Instead it records the question here.

Answer them later with:

    python -m src.main --answer-pending

Each answer you give is saved into learned_answers.json (via LearnedAnswers,
company-templated as {company}) and reused automatically for every future
occurrence — so the same question is only ever asked once.

Stored as human-readable JSON at config/pending_questions.json. Deduped by the
same normalized question key LearnedAnswers uses, so one question asked by 50
companies is a single entry (with the companies and a seen-count recorded).
"""
from __future__ import annotations

from datetime import datetime, timezone

# The same key LearnedAnswers uses, so a pending key maps 1:1 onto a learned key.
from .choices import MultiOptions
from .json_store import JsonStore
from .question_match import normkey as _normkey


class PendingQuestions(JsonStore):
    """File-backed, thread-safe queue of unanswered questions (idempotent by key)."""
    shape = {**dict.fromkeys(("match", "question", "field_type", "role", "first_seen", "last_seen"), str),
             "options": [str], "companies": [str], "seen": int}

    # ------------------------------------------------------------------ mutate
    def add(self, question: str, options=None, company: str = "",
            role: str = "", field_type: str = "") -> bool:
        """Queue an unknown question. Idempotent: re-asking the same question (by
        normalized key) just bumps its seen-count and records the new company."""
        key = _normkey(question, company)
        if not key:
            return False
        opts = [str(o) for o in (options or []) if str(o).strip()]
        multi = isinstance(options, MultiOptions)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._writing():
            if not self._ready():
                return False
            for it in self._data:
                if it.get("match") == key:
                    it["seen"] = int(it.get("seen", 1)) + 1
                    it["last_seen"] = now
                    if opts and len(opts) > len(it.get("options", [])):
                        it["options"] = opts   # keep the richest option set seen
                    if opts:
                        it["multi"] = multi
                    cos = it.setdefault("companies", [])
                    if company and company not in cos:
                        cos.append(company)
                    return self._write()
            self._data.append({
                "match": key,
                "question": question,
                "options": opts,
                "multi": multi,
                "field_type": field_type,
                "role": role,
                "companies": [company] if company else [],
                "seen": 1,
                "first_seen": now,
                "last_seen": now,
            })
            return self._write()

    def remove(self, key: str) -> bool:
        with self._writing():
            if not self._ready():
                return False
            before = len(self._data)
            self._data = [it for it in self._data if it.get("match") != key]
            if len(self._data) != before:
                return self._write()
            return False

    def remove_for(self, question: str, company: str = "") -> bool:
        """Clear any queued entry for this question — same normalized key
        LearnedAnswers uses — so a question answered live (or otherwise resolved)
        doesn't keep sitting on the Needs You page asking to be answered again."""
        key = _normkey(question, company)
        return bool(key) and self.remove(key)

    # ------------------------------------------------------------------ read
    def list(self) -> list[dict]:
        with self._lock:
            self._load()
            return list(self._data)
