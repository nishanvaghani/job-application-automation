"""Tiny SQLite tracker so we never apply to the same job twice and keep a log."""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path


def role_key(company: str, title: str) -> str:
    """Normalized company+title identity. Two postings with this same key are the
    SAME role even under different job_ids (a repost / new requisition), so we skip
    re-applying. Lowercased, punctuation stripped, whitespace collapsed."""
    def n(s: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", (s or "").lower())).strip()
    return n(company) + "|" + n(title)


# Statuses that mean the form actually reached the ATS — used for the role-level
# duplicate check (don't apply to the same company+title twice).
REACHED_ATS = ("submitted", "submitted_unconfirmed", "verify_timeout", "verify_needed")

SCHEMA = """
CREATE TABLE IF NOT EXISTS applications (
    job_key   TEXT PRIMARY KEY,   -- "<company>:<job_id>"
    company   TEXT,
    title     TEXT,
    url       TEXT,
    status    TEXT,               -- submitted | dry_run | skipped_* | verify_* | error
    detail    TEXT,
    attempts  INTEGER DEFAULT 1,
    ts        TEXT DEFAULT CURRENT_TIMESTAMP,
    location  TEXT,
    source    TEXT DEFAULT 'boards',  -- boards | mygreenhouse — where the job was found
    company_name TEXT             -- display name ("Stripe") — `company` is the board
                                   -- token ("stripe") used for job_key/dedup, never fit for display
);
"""

# Only a TRUE pre-submit failure is safe to auto-retry (form never reached the ATS:
# a page hiccup, a missing submit button). verify_needed / verify_timeout are NOT
# here on purpose: by the time those occur the Submit button was already clicked and
# the ATS showed its email-code gate, so the application was filed — auto-retrying
# would re-click Submit and file a DUPLICATE. The dashboard's Retry button can still
# re-run those manually if you choose. Bounded by MAX_ATTEMPTS regardless.
RETRYABLE = ("error",)
MAX_ATTEMPTS = 3


class Tracker:
    def __init__(self, db_path: Path, retry_dry_run: bool = False,
                 same_thread: bool = True):
        # retry_dry_run: a dry run FILLED the form but never submitted it, so
        # when auto-submit is on those jobs deserve a real pass.
        # same_thread=False: this connection is shared by several apply-worker
        # threads (the dashboard runs N in parallel). The caller must still
        # serialize writes with a lock — but WAL lets the dashboard's read-only
        # queries run without blocking, and busy_timeout rides out any brief lock.
        self.retry_dry_run = retry_dry_run
        self.conn = sqlite3.connect(str(db_path), check_same_thread=same_thread)
        if not same_thread:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute(SCHEMA)
        try:  # migrate pre-`attempts` databases
            self.conn.execute("ALTER TABLE applications ADD COLUMN attempts INTEGER DEFAULT 1")
        except sqlite3.OperationalError:
            pass
        for col, ddl in (("location", "TEXT"), ("source", "TEXT DEFAULT 'boards'"),
                         ("company_name", "TEXT")):
            try:  # migrate pre-location/source databases
                self.conn.execute(f"ALTER TABLE applications ADD COLUMN {col} {ddl}")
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

    def applied_roles(self, within_days: int | None = None) -> set[str]:
        """company+title (role_key) that already REACHED the ATS — so a repost of the
        same role under a new job_id is skipped without opening it. With within_days
        set, only applications from the last N days count (the role can be applied
        again once it ages past the window)."""
        if within_days and within_days > 0:
            cur = self.conn.execute(
                "SELECT company, title, status FROM applications "
                "WHERE ts >= datetime('now', ?)", (f"-{int(within_days)} days",))
        else:
            cur = self.conn.execute("SELECT company, title, status FROM applications")
        out: set[str] = set()
        for company, title, status in cur:
            if status in REACHED_ATS:
                out.add(role_key(company or "", title or ""))
        return out

    def role_done(self, company: str, title: str, within_days: int | None = None) -> bool:
        return role_key(company, title) in self.applied_roles(within_days)

    def record(self, job, status: str, detail: str = "") -> None:
        location = getattr(job, "location", "") or ""
        source = getattr(job, "source", "") or "boards"
        company_name = getattr(job, "company_name", "") or ""
        self.conn.execute(
            """INSERT INTO applications (job_key, company, title, url, status, detail, location, source, company_name)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(job_key) DO UPDATE SET
                 status=excluded.status, detail=excluded.detail, location=excluded.location,
                 source=excluded.source, company_name=excluded.company_name,
                 attempts=COALESCE(applications.attempts, 1) + 1, ts=CURRENT_TIMESTAMP""",
            (job.key, job.company, job.title, job.url, status, detail, location, source, company_name),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
