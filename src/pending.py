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

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path


def _normkey(question: str, company: str = "") -> str:
    """Identical to learned._normkey so a pending key maps 1:1 onto a learned key."""
    q = (question or "").lower()
    if company:
        q = q.replace(company.lower(), " ")
    q = re.sub(r"[^a-z0-9 ]", " ", q)
    return re.sub(r"\s+", " ", q).strip()


class PendingQuestions:
    """File-backed, thread-safe queue of unanswered questions (idempotent by key)."""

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
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._items, indent=2, ensure_ascii=False),
                             encoding="utf-8")
        try:
            self._mtime = self.path.stat().st_mtime
        except OSError:
            pass

    # ------------------------------------------------------------------ mutate
    def add(self, question: str, options=None, company: str = "",
            role: str = "", field_type: str = "") -> None:
        """Queue an unknown question. Idempotent: re-asking the same question (by
        normalized key) just bumps its seen-count and records the new company."""
        key = _normkey(question, company)
        if not key:
            return
        opts = [str(o) for o in (options or []) if str(o).strip()]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            self._load()
            for it in self._items:
                if it.get("match") == key:
                    it["seen"] = int(it.get("seen", 1)) + 1
                    it["last_seen"] = now
                    if opts and len(opts) > len(it.get("options", [])):
                        it["options"] = opts   # keep the richest option set seen
                    cos = it.setdefault("companies", [])
                    if company and company not in cos:
                        cos.append(company)
                    self._write()
                    return
            self._items.append({
                "match": key,
                "question": question,
                "options": opts,
                "field_type": field_type,
                "role": role,
                "companies": [company] if company else [],
                "seen": 1,
                "first_seen": now,
                "last_seen": now,
            })
            self._write()

    def remove(self, key: str) -> None:
        with self._lock:
            self._load()
            before = len(self._items)
            self._items = [it for it in self._items if it.get("match") != key]
            if len(self._items) != before:
                self._write()

    def remove_for(self, question: str, company: str = "") -> None:
        """Clear any queued entry for this question — same normalized key
        LearnedAnswers uses — so a question answered live (or otherwise resolved)
        doesn't keep sitting in the Blockers queue asking to be answered again."""
        key = _normkey(question, company)
        if key:
            self.remove(key)

    # ------------------------------------------------------------------ read
    def list(self) -> list[dict]:
        with self._lock:
            self._load()
            return list(self._items)

    def __len__(self) -> int:
        self._load()
        return len(self._items)
