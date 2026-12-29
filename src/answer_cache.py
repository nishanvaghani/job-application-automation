"""A learned answer cache so Puter is only used for genuinely NEW questions.

Flow: before asking the LLM a free-text question, look here. If the same (or a
very similar) question was answered before, reuse that answer — swapping the
company name in so "...excited about {company}..." re-targets the new employer.
Only truly unique, unseen questions hit Puter; every new answer is saved back.

Stored in answers.sqlite3, with the company name templated out as {company} so
one saved answer serves every company that asks the same thing.
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from .question_match import normkey as _normkey, same_question, similarity, template_company

SCHEMA = """
CREATE TABLE IF NOT EXISTS answers (
    qkey       TEXT PRIMARY KEY,   -- normalized question (company-stripped)
    question   TEXT,               -- original question text (for reference)
    answer     TEXT,               -- answer with the employer templated as {company}
    field_type TEXT,
    uses       INTEGER DEFAULT 1,
    ts         TEXT DEFAULT CURRENT_TIMESTAMP
);
"""


class AnswerCache:
    def __init__(self, path: Path, threshold: float = 0.86):
        # check_same_thread=False: the dashboard's apply worker runs on a
        # separate thread from where the LLM (and this cache) was created. A
        # lock serializes access since SQLite connections aren't thread-safe.
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.Lock()
        self.conn.execute(SCHEMA)
        self.conn.commit()
        self.threshold = threshold

    def lookup(self, question: str, field_type: str, company: str = "") -> str | None:
        """Return a reusable answer for this question, or None if it's new/unique."""
        key = _normkey(question, company)
        if not key:
            return None
        with self._lock:
            row = self.conn.execute("SELECT answer FROM answers WHERE qkey = ?", (key,)).fetchone()
            ans = row[0] if row else None
            if ans is None:  # fuzzy: find the closest prior question
                score = 0.0
                for qkey, saved_q, answer in self.conn.execute(
                        "SELECT qkey, question, answer FROM answers"):
                    r = similarity(key, qkey, self.threshold)
                    if r > score and same_question(key, qkey, question, saved_q or ""):
                        ans, score = answer, r
            if ans is None:
                return None
            self.conn.execute("UPDATE answers SET uses = uses + 1 WHERE qkey = ?", (key,))
            self.conn.commit()
        return ans.replace("{company}", company) if company else ans.replace("{company}", "").strip()

    def save(self, question: str, answer: str, field_type: str, company: str = "") -> None:
        key = _normkey(question, company)
        if not key or not (answer or "").strip():
            return
        templated = template_company(answer, company)
        with self._lock:
            self.conn.execute(
                """INSERT INTO answers (qkey, question, answer, field_type) VALUES (?, ?, ?, ?)
                   ON CONFLICT(qkey) DO UPDATE SET answer = excluded.answer, ts = CURRENT_TIMESTAMP""",
                (key, question, templated, field_type),
            )
            self.conn.commit()

    def stats(self) -> tuple[int, int]:
        with self._lock:
            row = self.conn.execute("SELECT COUNT(*), COALESCE(SUM(uses), 0) FROM answers").fetchone()
        return int(row[0]), int(row[1])

    def close(self) -> None:
        self.conn.close()
