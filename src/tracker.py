"""Tiny SQLite tracker so we never apply to the same job twice and keep a log."""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS applications (
    job_key   TEXT PRIMARY KEY,   -- "<company>:<job_id>"
    company   TEXT,
    title     TEXT,
    url       TEXT,
    status    TEXT,               -- submitted | dry_run | skipped_* | verify_* | error
    detail    TEXT,
    attempts  INTEGER DEFAULT 1,
    ts        TEXT DEFAULT CURRENT_TIMESTAMP
);
"""

# Statuses worth another try (transient: Gmail not connected yet, code email
# late, page hiccup). Bounded by MAX_ATTEMPTS so a deterministic failure can't
# re-submit (and re-email security codes) every watch cycle forever.
RETRYABLE = ("error", "verify_needed", "verify_timeout")
MAX_ATTEMPTS = 3


class Tracker:
    def __init__(self, db_path: Path, retry_dry_run: bool = False):
        # retry_dry_run: a dry run FILLED the form but never submitted it, so
        # when auto-submit is on those jobs deserve a real pass.
        self.retry_dry_run = retry_dry_run
        self.conn = sqlite3.connect(str(db_path))
        self.conn.execute(SCHEMA)
        try:  # migrate pre-`attempts` databases
            self.conn.execute("ALTER TABLE applications ADD COLUMN attempts INTEGER DEFAULT 1")
        except sqlite3.OperationalError:
            pass
        self.conn.commit()

    def already_handled(self, job_key: str) -> bool:
        cur = self.conn.execute(
            "SELECT status, COALESCE(attempts, 1) FROM applications WHERE job_key = ?",
            (job_key,),
        )
        row = cur.fetchone()
        if not row:
            return False
        status, attempts = row
        if status == "dry_run" and self.retry_dry_run:
            return False
        return not (status in RETRYABLE and attempts < MAX_ATTEMPTS)

    def record(self, job, status: str, detail: str = "") -> None:
        self.conn.execute(
            """INSERT INTO applications (job_key, company, title, url, status, detail)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(job_key) DO UPDATE SET
                 status=excluded.status, detail=excluded.detail,
                 attempts=COALESCE(applications.attempts, 1) + 1, ts=CURRENT_TIMESTAMP""",
            (job.key, job.company, job.title, job.url, status, detail),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
