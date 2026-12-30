"""Fetch the Greenhouse email-verification ("security") code from Gmail.

Since 2026 Greenhouse gates submission behind an emailed 8-character code:
clicking "Submit application" emails a code to the applicant address and the
form shows 8 one-character boxes that must be filled before the (now disabled)
submit button re-enables. This module retrieves that code so the bot can
finish the submission unattended.

Two automatic methods, tried in this order (config: GOOGLE_* / GMAIL_* in .env):

1. Gmail API (recommended) — uses the OAuth client in .env
   (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET). One-time setup:
       python -m src.main --gmail-auth
   opens a Google consent page; sign in as the RESUME email (the address
   Greenhouse sends codes to) and approve read-only Gmail access. The refresh
   token is cached in data/gmail_token.json and reused forever after.

2. IMAP — set in .env:
       GMAIL_USER=you@gmail.com
       GMAIL_APP_PASSWORD=xxxxxxxxxxxxxxxx   (Google account -> App passwords)

If neither is configured the applier falls back to MANUAL entry: it waits for
you to type the code into the visible browser window yourself.
"""
from __future__ import annotations

import base64
import imaplib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.header import decode_header, make_header
from email.utils import parseaddr
from pathlib import Path

import httpx

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
TOKEN_URL = "https://oauth2.googleapis.com/token"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
LOOPBACK_PORT = 53682  # fixed so a "Web application" OAuth client can whitelist it

# Words that are 8 alphanumeric chars and show up in these emails — never codes.
_NOT_CODES = {
    "SECURITY", "VERIFIED", "RESPONSE", "QUESTION", "POSITION", "DOWNLOAD",
    "FEEDBACK", "REGARDED", "PERSONAL", "COMPLETE", "CONTINUE", "RESUBMIT",
    "APPLYING", "REQUIRED", "DISTRICT", "BUSINESS",
}


def extract_code(text: str, length: int = 8) -> str | None:
    """Pull the most code-looking standalone token of `length` alnum chars.

    Greenhouse bodies read like "Your security code is: 4XJ9K2LM". URLs and
    email addresses are stripped first — tracking links are full of 8-char
    digit-bearing segments that would otherwise outrank the real code. Then
    every candidate is scored: digits and uppercase make it look like a code,
    sitting right after "code is"/"code:" makes it look like THE code.
    """
    if not text:
        return None
    text = re.sub(r"(?:https?://|www\.)\S+|\S+@\S+", " ", text)  # kill URLs/emails
    best, best_score = None, -1
    for m in re.finditer(rf"\b([A-Za-z0-9]{{{length}}})\b", text):
        tok = m.group(1)
        if tok.upper() in _NOT_CODES:
            continue
        score = 0
        # 20260611 is probably a date, so it needs "code" nearby. Greenhouse's codes
        # are plain digits now, and about 1 in 100 starts with "20" all the same.
        if re.fullmatch(r"20\d\d(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])", tok):
            score -= 1
        if any(c.isdigit() for c in tok):
            score += 2
        if tok.isupper() or tok.isdigit():
            score += 1
        # Greenhouse codes are often mixed-case letters (e.g. "lHqphDRk"):
        # internal capitals after position 0 never happen in dictionary words.
        if any(c.isupper() for c in tok[1:]) and any(c.islower() for c in tok):
            score += 2
        before = text[max(0, m.start() - 60):m.start()].lower()
        if "code" in before:
            score += 3
        if re.search(r"code(?: is)?\s*[:\-]?\s*$", before):
            score += 4  # "your security code is: TOKEN" — this is the one
        elif re.search(r"code[^:]{0,60}:\s*$", before):
            score += 2  # "paste this code into … your application: TOKEN"
        if score > best_score:
            best, best_score = tok, score
    return best if best_score >= 3 else None  # digit+upper, or "code" context


class GmailTokenDead(Exception):
    """The cached refresh token was revoked/expired — rerun --gmail-auth."""


def _name_words(s: str) -> list[str]:
    return re.findall(r"[^\W_]+", re.sub(r"['’.]", "", (s or "").lower()))


def _company_in_subject(company: str, subject: str) -> bool:
    """Whole words only, in a row: a board token ("lyrahealth") matches "Lyra Health",
    but "air" is not in "fairlife"."""
    want = "".join(_name_words(company))
    words = _name_words(re.sub(r"(?i)^.*?\bcode for your application to\b", "", (subject or "")[:500]))
    return len(want) >= 3 and any("".join(words[i:j]) == want
                                  for i in range(len(words)) for j in range(i + 1, len(words) + 1))


# Who Greenhouse writes from (us.greenhouse-mail.io, us.greenhouse-jobs.com, eu. ...).
_SENDERS = ("greenhouse-mail.io", "greenhouse-jobs.com", "greenhouse.io")
# Works for the Gmail API and, as X-GM-RAW, for IMAP. Only a few mails are read, so
# strangers' mail must not take up those places.
CODE_QUERY = f"newer_than:1d from:({' OR '.join(_SENDERS)}) subject:code"


def _really_from_greenhouse(sender: str, auth: str) -> bool:
    """Anyone can write "greenhouse" in the From line, so Gmail's own check of it
    (DMARC) must have passed for that domain. `auth`: the FIRST Authentication-Results
    header. Gmail puts its own on top; a forged one can only be below it."""
    domain = parseaddr(sender or "")[1].rpartition("@")[2].lower()
    if not any(domain == d or domain.endswith("." + d) for d in _SENDERS):
        return False
    if len(auth or "") > 5000:              # real ones are under 1000; a giant one is slow to read
        return False
    auth = re.sub(r'"(?:\\.|[^"\\])*"', "", " ".join((auth or "").lower().split()))   # quoted text is the sender's
    passed = re.search(r";\s*dmarc=pass\b[^;]*?\sheader\.from=([\w.-]+)\s*(?:;|$)", auth)
    return auth.startswith("mx.google.com;") and bool(passed) and passed.group(1) == domain


def _is_code_email(sender: str, subject: str, auth: str, company: str = "") -> bool:
    """Greenhouse code emails are 'Security code for your application to <X>'.
    Require a code-ish subject (the 'Thank You for Applying' mail comes from the
    same sender), and when we know which company we're applying to, require the
    subject to NAME it — otherwise overlapping applications steal each other's
    codes and every entry gets rejected."""
    return ("code" in subject.lower() and _really_from_greenhouse(sender, auth)
            and (not company or _company_in_subject(company, subject)))


class EmailCodeFetcher:
    """Polls Gmail (API or IMAP) for the newest Greenhouse security code."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.token_file: Path = cfg.root / "data" / "gmail_token.json"

    # ------------------------------------------------------------- capability
    def _imap_ready(self) -> bool:
        return bool(self.cfg.gmail_user and self.cfg.gmail_app_password)

    def method(self) -> str | None:
        """'gmail_api' | 'imap' | None — which automatic method is usable."""
        if (self.token_file.exists() and self.cfg.google_client_id
                and self.cfg.google_client_secret):
            return "gmail_api"
        if self._imap_ready():
            return "imap"
        return None

    # ------------------------------------------------------------------ fetch
    def fetch(self, sent_after: datetime, timeout_s: int = 180,
              poll_s: int = 6, company: str = "") -> str | None:
        """Poll until a code email newer than `sent_after` arrives — for THIS
        company when given (subject names it). None on timeout."""
        method = self.method()
        if not method:
            return None
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                code = (self._fetch_gmail_api(sent_after, company)
                        if method == "gmail_api"
                        else self._fetch_imap(sent_after, company))
            except GmailTokenDead:
                # Don't grind on a dead token for 3 minutes per application:
                # park it (so method() stops choosing gmail_api) and fall back.
                dead = self.token_file.with_suffix(".json.dead")
                self.token_file.rename(dead)
                print("  ! Gmail token revoked/expired — moved to "
                      f"{dead.name}. Rerun: python -m src.main --gmail-auth")
                if not self._imap_ready():
                    return None
                method, code = "imap", None
            except Exception as exc:  # noqa: BLE001 — keep polling through blips
                print(f"  ! code fetch ({method}) error: {exc}")
                code = None
            if code:
                return code
            time.sleep(poll_s)
        return None

    def fetch_candidates(self, sent_after: datetime, company: str = "", limit: int = 6,
                         timeout_s: int = 180, poll_s: int = 6, fresh_only: bool = False) -> list[str]:
        """Return up to `limit` recent security codes, MOST-LIKELY FIRST, to try
        in turn. Handles many code emails (overlapping/repeat submissions) and
        minor timing/company-label mismatches — the right code is usually among
        the latest few. Polls until this company's own new code arrives; the other
        codes are only offered if it never does (they are nearly always for other
        companies, and typing those in just gets every one refused).

        fresh_only: only this company's codes that arrived after `sent_after`, for
        sites that lock you out after a few wrong codes (MyGreenhouse does)."""
        method = self.method()
        if not method:
            return []
        deadline = time.time() + timeout_s
        while True:
            last = time.time() >= deadline
            if last and fresh_only:
                return []
            try:
                get = self._candidates_gmail if method == "gmail_api" else self._candidates_imap
                cands = get(sent_after, company, limit, fresh_only=not last)
            except GmailTokenDead:
                dead = self.token_file.with_suffix(".json.dead")
                self.token_file.rename(dead)
                print("  ! Gmail token revoked/expired — moved to "
                      f"{dead.name}. Rerun: python -m src.main --gmail-auth")
                if not self._imap_ready():
                    return []
                method, cands = "imap", []
            except Exception as exc:  # noqa: BLE001
                print(f"  ! code fetch ({method}) error: {exc}")
                cands = []
            if cands or last:
                return cands
            time.sleep(poll_s)

    @staticmethod
    def _rank(rows: list[tuple], limit: int, fresh_only: bool = False) -> list[str]:
        """rows = (epoch_ms, code, company_matched, after_click). Rank:
        company-matched & after-click → company-matched → after-click → rest,
        each newest first. Dedupe codes, preserve order.

        Company match dominates freshness, not the other way around: a code
        for the WRONG company can never work no matter how fresh it is, while
        a same-company code is still worth trying even if its timestamp missed
        the after-click freshness cutoff. The previous ordering (freshness
        before company match) meant that with several applications to
        different companies in flight at once — a normal state under
        apply_concurrency > 1 — each one's candidate list got polluted with
        OTHER companies' fresher codes ranked ahead of its own correct one,
        wasting a full _click_when_enabled timeout (~12s) per wrong guess
        before ever reaching the right code (confirmed live: two concurrent
        applications, to IonQ and Langan Engineering, were handed the exact
        same 6-code candidate list, just reordered — neither's own code was
        tried first)."""
        def key(r):
            ts, _code, comp_ok, after = r
            tier = 0 if (comp_ok and after) else 1 if comp_ok else 2 if after else 3
            return (tier, -ts)
        if fresh_only:
            rows = [r for r in rows if r[2] and r[3]]
        out, seen = [], set()
        for _ts, code, _c, _a in sorted(rows, key=key):
            if code not in seen:
                seen.add(code)
                out.append(code)
        return out[:limit]

    def _candidates_gmail(self, sent_after: datetime, company: str, limit: int,
                          fresh_only: bool = False) -> list[str]:
        access = self._access_token()
        headers = {"Authorization": f"Bearer {access}"}
        r = httpx.get("https://gmail.googleapis.com/gmail/v1/users/me/messages",
                      params={"q": CODE_QUERY, "maxResults": 15}, headers=headers, timeout=20)
        r.raise_for_status()
        after_ms = (sent_after - timedelta(seconds=20)).timestamp() * 1000  # only ~click-time codes count as fresh
        rows = []
        for meta in r.json().get("messages", []) or []:
            msg = httpx.get(
                f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{meta['id']}",
                params={"format": "full"}, headers=headers, timeout=20).json()
            hdrs = {h.get("name", "").lower(): h.get("value", "")
                    for h in reversed(msg.get("payload", {}).get("headers", []))}   # the first one counts
            subj = hdrs.get("subject", "")
            if not _is_code_email(hdrs.get("from", ""), subj, hdrs.get("authentication-results", "")):   # rank by company, don't exclude
                continue
            code = extract_code(_gmail_payload_text(msg.get("payload", {})) + " " + msg.get("snippet", ""))
            if not code:
                continue
            ts = float(msg.get("internalDate", 0))
            comp_ok = _company_in_subject(company, subj) if company else True
            rows.append((ts, code, comp_ok, ts >= after_ms))
        return self._rank(rows, limit, fresh_only)

    def _candidates_imap(self, sent_after: datetime, company: str, limit: int,
                         fresh_only: bool = False) -> list[str]:
        rows = []
        with imaplib.IMAP4_SSL("imap.gmail.com") as imap:
            imap.login(self.cfg.gmail_user, self.cfg.gmail_app_password)
            imap.select("INBOX", readonly=True)
            _, data = imap.search(None, "X-GM-RAW", f'"{CODE_QUERY}"')
            ids = (data[0] or b"").split()
            for mid in reversed(ids[-30:]):
                _, fetched = imap.fetch(mid, "(RFC822)")
                if not fetched or not fetched[0]:
                    continue
                msg = message_from_bytes(fetched[0][1])
                subj = str(make_header(decode_header(msg.get("Subject", ""))))
                if not _is_code_email(str(msg.get("From", "")), subj, str(msg.get("Authentication-Results", ""))):
                    continue
                code = extract_code(subj.upper() + " " + _email_body_text(msg))
                if not code:
                    continue
                dt = _parse_email_date(msg.get("Date", ""))
                ts = dt.timestamp() * 1000 if dt else 0
                comp_ok = _company_in_subject(company, subj) if company else True
                after = bool(dt and dt >= sent_after - timedelta(seconds=20))
                rows.append((ts, code, comp_ok, after))
        return self._rank(rows, limit, fresh_only)

    # ---------------------------------------------------------------- gmail api
    def _access_token(self) -> str:
        tok = json.loads(self.token_file.read_text())
        resp = httpx.post(TOKEN_URL, data={
            "client_id": self.cfg.google_client_id,
            "client_secret": self.cfg.google_client_secret,
            "refresh_token": tok["refresh_token"],
            "grant_type": "refresh_token",
        }, timeout=20)
        if resp.status_code == 400 and "invalid_grant" in resp.text:
            raise GmailTokenDead
        resp.raise_for_status()
        return resp.json()["access_token"]

    def _fetch_gmail_api(self, sent_after: datetime, company: str = "") -> str | None:
        access = self._access_token()
        headers = {"Authorization": f"Bearer {access}"}
        r = httpx.get(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages",
            params={"q": CODE_QUERY, "maxResults": 10}, headers=headers, timeout=20,
        )
        r.raise_for_status()
        after_ms = (sent_after - timedelta(seconds=20)).timestamp() * 1000  # only ~click-time codes count as fresh  # clock-skew slack
        for meta in r.json().get("messages", []) or []:
            msg = httpx.get(
                f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{meta['id']}",
                params={"format": "full"}, headers=headers, timeout=20,
            ).json()
            if float(msg.get("internalDate", 0)) < after_ms:
                continue  # older than our submit click — a stale code
            hdrs = {h.get("name", "").lower(): h.get("value", "")
                    for h in reversed(msg.get("payload", {}).get("headers", []))}   # the first one counts
            if not _is_code_email(hdrs.get("from", ""), hdrs.get("subject", ""),
                                  hdrs.get("authentication-results", ""), company):
                continue
            text = _gmail_payload_text(msg.get("payload", {})) + " " + msg.get("snippet", "")
            code = extract_code(text)
            if code:
                return code
        return None

    # --------------------------------------------------------------------- imap
    def _fetch_imap(self, sent_after: datetime, company: str = "") -> str | None:
        with imaplib.IMAP4_SSL("imap.gmail.com") as imap:
            imap.login(self.cfg.gmail_user, self.cfg.gmail_app_password)
            imap.select("INBOX", readonly=True)
            _, data = imap.search(None, "X-GM-RAW", f'"{CODE_QUERY}"')
            ids = (data[0] or b"").split()
            for mid in reversed(ids[-25:]):  # newest first
                _, fetched = imap.fetch(mid, "(RFC822)")
                if not fetched or not fetched[0]:
                    continue
                msg = message_from_bytes(fetched[0][1])
                subj = str(make_header(decode_header(msg.get("Subject", ""))))
                sender = str(msg.get("From", ""))
                if not _is_code_email(sender, subj, str(msg.get("Authentication-Results", "")), company):
                    continue
                # No parseable Date header -> can't prove freshness -> skip.
                # 2-min slack tolerates sender clock skew.
                msg_dt = _parse_email_date(msg.get("Date", ""))
                if not msg_dt or msg_dt < sent_after - timedelta(minutes=2):
                    continue
                code = extract_code(subj.upper() + " " + _email_body_text(msg))
                if code:
                    return code
        return None

    # ------------------------------------------------------------- oauth setup
    def run_oauth_consent(self) -> bool:
        """One-time interactive consent (python -m src.main --gmail-auth).
        Opens the browser; catches the redirect on a loopback HTTP server."""
        import http.server
        import threading
        import urllib.parse
        import webbrowser

        cid, secret = self.cfg.google_client_id, self.cfg.google_client_secret
        if not cid or not secret:
            print("ERROR: GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET missing from .env")
            return False
        redirect = f"http://localhost:{LOOPBACK_PORT}/"
        url = AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": cid, "redirect_uri": redirect, "response_type": "code",
            "scope": GMAIL_SCOPE, "access_type": "offline", "prompt": "consent",
        })
        got: dict = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                got["code"] = (qs.get("code") or [None])[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<h2>Done \xe2\x9c\x85 You can close this tab and return to the terminal.</h2>")

            def log_message(self, *a):  # silence request logging
                pass

        server = http.server.HTTPServer(("localhost", LOOPBACK_PORT), Handler)
        threading.Thread(target=server.handle_request, daemon=True).start()
        print("Opening Google consent page…  Sign in as the RESUME email "
              f"({self.cfg.profile.get('email')}) and click Allow.")
        print(f"If the browser doesn't open, visit:\n  {url}\n")
        print("If Google shows 'Error 400: redirect_uri_mismatch': your OAuth client is a")
        print(f"'Web application' — add  {redirect}  to its Authorized redirect URIs in")
        print("Google Cloud Console → Credentials (or create a 'Desktop app' client instead).")
        print("Also ensure the Gmail API is enabled, and if the consent screen is in Testing")
        print("mode, add this Gmail address as a test user.\n")
        webbrowser.open(url)
        for _ in range(300):  # wait up to 5 min for the redirect
            if got.get("code"):
                break
            time.sleep(1)
        server.server_close()
        if not got.get("code"):
            print("Timed out waiting for consent.")
            return False
        resp = httpx.post(TOKEN_URL, data={
            "client_id": cid, "client_secret": secret, "code": got["code"],
            "redirect_uri": redirect, "grant_type": "authorization_code",
        }, timeout=20)
        if resp.status_code != 200:
            print(f"Token exchange failed: {resp.status_code} {resp.text[:300]}")
            if "redirect_uri_mismatch" in resp.text:
                print(f"→ In Google Cloud Console, add {redirect} to this OAuth "
                      "client's Authorized redirect URIs (or make it a 'Desktop app' client).")
            return False
        tok = resp.json()
        if "refresh_token" not in tok:
            print("No refresh_token in response — remove the app at "
                  "myaccount.google.com/permissions and run --gmail-auth again.")
            return False
        self.token_file.parent.mkdir(exist_ok=True)
        self.token_file.write_text(json.dumps(tok, indent=2))
        print(f"✅ Gmail connected. Token saved to {self.token_file}")
        return True


# ------------------------------------------------------------------ mime helpers
def _gmail_payload_text(payload: dict) -> str:
    """Flatten a Gmail API payload (nested multipart) to plain text."""
    out = []
    stack = [payload]
    while stack:
        p = stack.pop()
        body = p.get("body", {}).get("data")
        if body:
            try:
                raw = base64.urlsafe_b64decode(body + "===").decode("utf-8", "ignore")
                out.append(_html_to_text(raw))
            except Exception:  # noqa: BLE001
                pass
        stack.extend(p.get("parts", []) or [])
    return " ".join(out)


def _html_to_text(raw: str) -> str:
    """Strip style/script blocks (full of 8-char hex junk), then tags."""
    raw = re.sub(r"(?is)<(style|script)[^>]*>.*?</\1>", " ", raw)
    return re.sub(r"<[^>]+>", " ", raw)


def _email_body_text(msg) -> str:
    parts = msg.walk() if msg.is_multipart() else [msg]
    out = []
    for part in parts:
        if part.get_content_type() in ("text/plain", "text/html"):
            try:
                raw = part.get_payload(decode=True).decode(
                    part.get_content_charset() or "utf-8", "ignore")
                out.append(_html_to_text(raw))
            except Exception:  # noqa: BLE001
                pass
    return " ".join(out)


def _parse_email_date(raw: str) -> datetime | None:
    from email.utils import parsedate_to_datetime
    try:
        dt = parsedate_to_datetime(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        return None
