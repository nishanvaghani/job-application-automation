"""Cross-references applications the bot believes it fully submitted (status
"submitted"/"submitted_unconfirmed") against your Gmail inbox for an actual
employer confirmation — catches the gap between "the form said submitted" and
"the company actually has it" (e.g. a submit that silently failed but got
logged as success anyway).

Reuses the Gmail access already set up for security-code fetching
(email_verify.py) — same OAuth token / IMAP credentials, no new Google
permission, and only ever reads message HEADERS (From/Subject/Date), never
bodies.
"""
from __future__ import annotations

import imaplib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.header import decode_header, make_header

import httpx

from .email_verify import EmailCodeFetcher, GmailTokenDead, _company_in_subject, _parse_email_date

LOOKBACK_DAYS = 45
# Measured on the real inbox this runs against (2026-08-13): the server-side
# query below matches ~2,400-4,000 messages over a 45-day window on an
# actively job-searching account — MAX_MESSAGES used to be 600, silently
# capping the scan to only the most-recent ~15-25% of that window (Gmail
# returns newest-first) and never even LOOKING AT older claimed applications'
# confirmation emails. That's why the reported confirm rate looked far worse
# than reality — most "unconfirmed" applications were never actually checked,
# not genuinely unconfirmed. 4000 gives real headroom above the observed
# volume; METADATA_WORKERS parallelizes the per-message fetch (see below) so
# raising this cap doesn't turn a several-minute scan into much longer.
MAX_MESSAGES = 4000
METADATA_WORKERS = 20
MATCH_BEFORE = timedelta(minutes=30)   # a confirmation can't predate the submit by much
MATCH_AFTER = timedelta(days=5)        # but can lag a few days

# A plain "after:<date>" query over 45 days on an active job-search inbox
# returns THOUSANDS of messages (job-alert newsletters, retail, etc.) — fetching
# metadata for all of them isn't tractable. Narrow it server-side with Gmail's
# own search index instead: confirmation-shaped subjects, or mail from the
# ATS providers this bot actually applies through.
_SUBJECT_KEYWORDS = ("application", "applying", "confirmation",
                     "we received", "thank you for", "received your")
_ATS_SENDER_DOMAINS = ("greenhouse.io", "lever.co", "ashbyhq.com",
                       "myworkday.com", "icims.com", "smartrecruiters.com", "workable.com")
# The broad "from:(ATS domain)" clause above also pulls in every security/
# verification-code email those same domains send (one or more per
# application) — pure noise for a CONFIRMATION check, and it was roughly
# DOUBLING the candidate pool that MAX_MESSAGES has to cover. Excluded here
# server-side rather than filtered client-side, so it doesn't cost any of
# the message budget at all.
_EXCLUDE_SUBJECT_KEYWORDS = ("security code", "verification code")


def _query(since: datetime) -> str:
    subj = " OR ".join(f'"{k}"' if " " in k else k for k in _SUBJECT_KEYWORDS)
    frm = " OR ".join(_ATS_SENDER_DOMAINS)
    excl = " ".join(f'-subject:"{k}"' for k in _EXCLUDE_SUBJECT_KEYWORDS)
    return f"after:{since.strftime('%Y/%m/%d')} (subject:({subj}) OR from:({frm})) {excl}"


class RealityChecker:
    """Scans Gmail (on demand — caller controls caching/TTL) and reports how
    many of the bot's claimed-submitted applications have a matching inbox
    confirmation."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.fetcher = EmailCodeFetcher(cfg)

    def available(self) -> bool:
        return self.fetcher.method() is not None

    # ---------------------------------------------------------------- fetch
    def _messages_since(self, since: datetime) -> list[tuple[float, str]]:
        """[(epoch_seconds, subject)] for messages since `since`, capped at
        MAX_MESSAGES. Headers only — cheap."""
        method = self.fetcher.method()
        if method == "gmail_api":
            return self._messages_gmail(since)
        if method == "imap":
            return self._messages_imap(since)
        return []

    def _fetch_one_meta(self, mid: str, headers: dict) -> tuple[float, str] | None:
        # A single transient timeout/network blip on any ONE message used to
        # raise and abort the ENTIRE scan (see the 2026-07-29 "reality check
        # isn't working" incident). Skip just that message instead; a scan
        # missing a couple of headers out of thousands is still useful, an
        # aborted scan is not.
        try:
            meta = httpx.get(
                f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{mid}",
                params={"format": "metadata", "metadataHeaders": ["Subject"]},
                headers=headers, timeout=20).json()
        except httpx.HTTPError:
            return None
        hdrs = {h.get("name", "").lower(): h.get("value", "")
                for h in meta.get("payload", {}).get("headers", [])}
        ts = float(meta.get("internalDate", 0)) / 1000.0
        return ts, hdrs.get("subject", "")

    def _messages_gmail(self, since: datetime) -> list[tuple[float, str]]:
        access = self.fetcher._access_token()
        headers = {"Authorization": f"Bearer {access}"}
        q = _query(since)
        ids: list[str] = []
        page_token = None
        while len(ids) < MAX_MESSAGES:
            params = {"q": q, "maxResults": min(100, MAX_MESSAGES - len(ids))}
            if page_token:
                params["pageToken"] = page_token
            try:
                r = httpx.get("https://gmail.googleapis.com/gmail/v1/users/me/messages",
                              params=params, headers=headers, timeout=20)
                r.raise_for_status()
            except httpx.HTTPError:
                break  # keep whatever pages already fetched rather than aborting entirely
            data = r.json()
            page_ids = [m["id"] for m in data.get("messages", []) or []]
            if not page_ids:
                break
            ids.extend(page_ids)
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        # Fetching metadata one at a time made MAX_MESSAGES a direct trade
        # against scan time (4000 sequential round-trips would take many
        # minutes). Fetching METADATA_WORKERS in parallel instead — a plain
        # header lookup, cheap on both ends — turns that into roughly
        # MAX_MESSAGES/METADATA_WORKERS round-trips' worth of wall-clock time.
        out: list[tuple[float, str]] = []
        with ThreadPoolExecutor(max_workers=METADATA_WORKERS) as pool:
            for result in pool.map(lambda mid: self._fetch_one_meta(mid, headers), ids):
                if result is not None:
                    out.append(result)
        return out

    def _messages_imap(self, since: datetime) -> list[tuple[float, str]]:
        out: list[tuple[float, str]] = []
        with imaplib.IMAP4_SSL("imap.gmail.com") as imap:
            imap.login(self.cfg.gmail_user, self.cfg.gmail_app_password)
            imap.select("INBOX", readonly=True)
            # Gmail's IMAP extension: X-GM-RAW accepts the same query syntax as
            # Gmail search/the API, so the same narrowing applies here.
            _, data = imap.search(None, "X-GM-RAW", f'"{_query(since)}"')
            ids = (data[0] or b"").split()
            ids = ids[-MAX_MESSAGES:]
            if not ids:
                return out
            _, fetched = imap.fetch(b",".join(ids), "(BODY.PEEK[HEADER.FIELDS (SUBJECT DATE)])")
            for part in fetched or []:
                if not isinstance(part, tuple):
                    continue
                msg = message_from_bytes(part[1])
                subj = str(make_header(decode_header(msg.get("Subject", ""))))
                dt = _parse_email_date(msg.get("Date", ""))
                out.append((dt.timestamp() if dt else 0.0, subj))
        return out

    # -------------------------------------------------------------- compute
    def scan(self, claimed: list[dict], lookback_days: int = LOOKBACK_DAYS) -> dict:
        """`claimed` = [{company, ts_epoch}] for applications with status in
        SUCCESS within the lookback window. Returns
        {available, claimed, confirmed, unconfirmed, rate, unconfirmed_items}."""
        if not self.available():
            return {"available": False}
        since = datetime.now(timezone.utc) - timedelta(days=lookback_days)
        try:
            messages = self._messages_since(since)
        except GmailTokenDead:
            return {"available": False, "error": "Gmail token expired — rerun --gmail-auth"}
        except Exception as exc:  # noqa: BLE001
            return {"available": False, "error": f"{type(exc).__name__}: {exc}"}
        confirmed_items, unconfirmed_items = [], []
        for app in claimed:
            company = app.get("company", "")
            app_ts = app.get("ts_epoch")
            if not company or app_ts is None:
                continue
            lo = app_ts - MATCH_BEFORE.total_seconds()
            hi = app_ts + MATCH_AFTER.total_seconds()
            hit = any(lo <= ts <= hi and _company_in_subject(company, subj)
                      for ts, subj in messages if ts)
            (confirmed_items if hit else unconfirmed_items).append(app)
        claimed_n = len(confirmed_items) + len(unconfirmed_items)
        confirmed_n = len(confirmed_items)
        return {
            "available": True,
            "claimed": claimed_n,
            "confirmed": confirmed_n,
            "unconfirmed": claimed_n - confirmed_n,
            "rate": round(100 * confirmed_n / claimed_n) if claimed_n else 0,
            "unconfirmed_items": unconfirmed_items[:50],
            "scanned_messages": len(messages),
        }
