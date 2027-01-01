"""Interactive web control center for the application bot.

One page to drive everything:
  • FILTERS — time window (1h … 30d / All), ATS source (Greenhouse / Lever /
    Ashby), keyword (title+company), location, and sort. All applied live.
  • FIND & APPLY — see matching positions you haven't applied to, tick them,
    choose a submit mode (Dry-run / Auto-submit / use settings default), and
    Apply. Up to `apply_concurrency` background workers (settings.yaml, default
    3) each open their OWN Chrome window and fill+submit SIMULTANEOUSLY, driving
    the same pipeline as the CLI with the right filler per ATS. The shared writes
    they all touch (dedupe DB, Excel log, the "ask me" prompt) are serialized
    with locks. Emailed security codes are matched per-company + timestamp
    (email_verify.py), so overlapping applies don't steal each other's codes —
    the one residual race is two applies to the SAME company at the same instant.
  • QUEUE — live status of in-flight/queued applications.
  • HISTORY — every application so far, filterable by status + text.

    python -m src.main --dashboard            # http://127.0.0.1:8000
    python -m src.main --dashboard 8080       # custom port

No external web framework — stdlib http.server + a small pool of apply workers.
"""
from __future__ import annotations

import errno
import hmac
import html
import http.server
import json
import math
import os
import queue
import re
import secrets
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .discover import age_hours, clearly_foreign, discover_all
from . import discover as discovery
from .job_filter import JobFilter, company_id
from .learned import LearnedAnswers
from .needs_you import answer_card, build as build_needs
from .answer_bank import AnswerBank
from .auto_send import AutoSend
from .documents import DocumentRegistry
from .match import score_match
from .profile_edit import custom_id, update_answer
from .pending import PendingQuestions
from .question_answerer import MultiOptions, QuestionAnswerer
from .reality_check import RealityChecker
from .records import RecordStore, cannot_save
from .tracker import Tracker, role_key, REACHED_ATS, has_title
from .uncertain import ReviewQueue, SkippedQuestions

WINDOWS = [
    ("1m", 1 / 60), ("2m", 2 / 60), ("3m", 3 / 60), ("5m", 5 / 60), ("10m", 10 / 60),
    ("15m", 15 / 60), ("30m", 30 / 60), ("45m", 45 / 60),
    ("1h", 1), ("2h", 2), ("3h", 3), ("4h", 4), ("6h", 6), ("12h", 12),
    ("24h", 24), ("3d", 72), ("7d", 168), ("14d", 336), ("30d", 720),
    ("All", 10 ** 9),
]
ATS_SOURCES = [("Greenhouse", "greenhouse"), ("Lever", "lever"), ("Ashby", "ashby")]
SORTS = [("Best match", "match"), ("Newest", "newest"), ("Oldest", "oldest"),
         ("Company", "company"), ("Title", "title")]
SCAN_HOURS = 720
CACHE_TTL = 300

STATUS_META = {
    "queued": ("Queued", "info"), "applying": ("Applying…", "info"),
    "submitted": ("Submitted", "ok"), "submitted_unconfirmed": ("Submitted?", "warn"),
    "dry_run": ("Dry run", "info"),
    "verify_needed": ("Needs code", "warn"), "verify_timeout": ("Code timeout", "warn"),
    "captcha_blocked": ("Captcha", "warn"),
    "skipped_captcha": ("Skipped: captcha", "muted"), "skipped_no_form": ("Skipped: no form", "muted"),
    "skipped_unavailable": ("Skipped: gone", "muted"), "skipped_irrelevant": ("Skipped: off-target", "muted"),
    "skipped_location": ("Skipped: outside US", "muted"),
    "skipped_defense": ("Skipped: defense", "muted"),
    "skipped_duplicate": ("Duplicate", "muted"),
    "skipped_cooldown": ("Cooldown", "muted"),
    "error": ("Error", "err"),
}
SUCCESS = ("submitted", "submitted_unconfirmed")
# Only a CONFIRMED success blocks the manual retry button. "submitted_unconfirmed"
# literally means "submit was clicked but no confirmation was seen" — the most
# uncertain outcome there is, and exactly what Reality check / "Reclaim hidden
# wins" surfaces for you to act on — so it must stay retryable, unlike SUCCESS
# (used for stats/reality-check-candidates, where both belong together).
CONFIRMED_SUCCESS = ("submitted",)
PENDING = ("verify_needed", "verify_timeout", "captcha_blocked")


def _get_or_create_ext_token(cfg) -> str:
    """Shared secret the Chrome extension sends as X-Ext-Token so a random local
    process/page can't call the /api/ext/* routes (they touch personal profile
    data and can trigger paid LLM calls). Generated once into .env if missing —
    no manual setup needed, just paste the printed token into the extension
    popup the first time."""
    token = os.environ.get("EXT_TOKEN", "").strip()
    if token:
        return token
    token = secrets.token_urlsafe(32)
    env_path = cfg.root / ".env"
    try:
        existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        if "EXT_TOKEN=" in existing:
            # A blank EXT_TOKEN= line from .env.example — replace it in place.
            lines = [ln if not ln.startswith("EXT_TOKEN=") else f"EXT_TOKEN={token}"
                     for ln in existing.splitlines()]
            env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        else:
            with env_path.open("a", encoding="utf-8") as fh:
                fh.write(f"\nEXT_TOKEN={token}\n")
        print(f"\n  \U0001f511 Generated an extension token in .env — paste this into the "
              f"Chrome extension's popup (Settings):\n     {token}\n")
    except OSError as exc:
        print(f"  ! couldn't persist EXT_TOKEN to .env ({exc}) — it will regenerate every "
              f"restart until you set it manually.")
    os.environ["EXT_TOKEN"] = token
    return token


def _ats_of(url: str) -> str:
    """Portal derived from the stored URL — there's no `ats` column in the DB."""
    u = (url or "").lower()
    if "greenhouse.io" in u:
        return "greenhouse"
    if "lever.co" in u:
        return "lever"
    if "ashbyhq.com" in u:
        return "ashby"
    return "other"


def _age_h(job) -> float:
    # Freshness by the MORE RECENT of first_published / updated_at, so a
    # refreshed/reposted listing counts as fresh (matches what job sites show).
    return age_hours(job, use_updated=True)


def _age_label(h: float) -> str:
    if h == float("inf"):
        return "undated"
    if h < 1:
        return f"{int(h*60)}m ago"
    if h < 48:
        return f"{h:.1f}h ago"
    return f"{h/24:.1f}d ago"


def _ts_ago(ts: str) -> str:
    try:
        dt = datetime.fromisoformat(str(ts).replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        s = (datetime.now(timezone.utc) - dt).total_seconds()
    except Exception:  # noqa: BLE001
        return str(ts or "—")
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{int(s/60)}m ago"
    if s < 86400:
        return f"{s/3600:.1f}h ago"
    return f"{s/86400:.1f}d ago"


_BOARD_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com")
MAX_BODY = 5_000_000        # bytes; the largest real request (an extension batch) is far smaller
MAX_ANSWER = 20_000         # characters; matching a longer one against a form's choices takes too long


def _is_board_url(url: str) -> bool:
    try:
        u = urlparse(url)
        host = u.hostname or ""
    except ValueError:
        return False
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in _BOARD_HOSTS)


def _web_url(url: str) -> str:
    """`url` if it's an ordinary web link, else "" (never javascript: or data:)."""
    return url if re.match(r"https?://", url or "", re.IGNORECASE) else ""


class BadRequest(ValueError):
    """The request body isn't what this route takes."""


def _checked(data: dict, **types) -> None:
    for name, kind in types.items():
        if data.get(name) is not None and not isinstance(data[name], kind):
            raise BadRequest(f"{name} has the wrong type")


def _submit_flag(mode: str):
    """UI submit-mode string -> applier override (None = use settings.yaml)."""
    return {"dry": False, "submit": True}.get(mode, None)


REQUEST_TIMEOUT = 15     # seconds a client may stall mid-request before it is dropped


def _refuse_request(method: str, path: str, headers, port: int) -> str | None:
    """Why a request must be refused, or None if it's fine.

    The server only listens on 127.0.0.1, but any website open in the user's own
    browser can still send requests here, and one of those could queue real
    applications or rewrite saved answers. So: the Host must be ours (stops DNS
    rebinding, which would also let a site READ the page), and a write must not
    come from another origin, nor may an /api/ read (one can start a rescan).
    Browsers say where such a request comes from; tools like curl send no Origin
    and are allowed. The extension's routes
    are exempt from the origin rule because they carry their own token."""
    ours = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if (headers.get("Host") or "").lower() not in ours:
        return "unexpected Host"
    if path.startswith("/api/ext/") or (method != "POST" and not path.startswith("/api/")):
        return None
    origin = headers.get("Origin")
    if origin is not None and origin.lower() not in {f"http://{h}" for h in ours}:
        return "request from another site"
    if headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
        return "request from another site"
    ctype = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if method == "POST" and (headers.get("Content-Length") or "0") != "0" and ctype != "application/json":
        return "expected application/json"
    return None


# ----------------------------------------------------------------- apply engine
class Engine:
    MAX_LISTED = 500  # cap on rows sent to the Find & apply table — see list_jobs()

    def __init__(self, cfg, llm):
        self.cfg = cfg
        self.llm = llm
        self.board_counts = {
            "greenhouse": len(cfg.boards), "lever": len(cfg.lever_boards),
            "ashby": len(cfg.ashby_boards),
        }
        self.nboards = sum(self.board_counts.values())
        self.db = cfg.root / "applied.sqlite3"
        self._cache_jobs: list = []
        self._cache_by_key: dict = {}
        self._cache_ts = 0.0
        self._lock = threading.Lock()
        self.status: dict[str, dict] = {}
        self.submit_mode: dict[str, str] = {}   # job_key -> "dry"|"submit"|"default"
        self._manual: set[str] = set()          # job_keys you retried by hand
        self.job_filter = JobFilter(cfg)
        self.q: "queue.Queue" = queue.Queue()
        self.learned = LearnedAnswers(cfg.root / "config" / "learned_answers.json")
        self.answer_bank = AnswerBank(cfg.root / "config" / "answer_bank.yaml")
        self.profile_qa = _profile_answers(getattr(cfg, "profile", {}) or {})
        # Every unknown question the bot ever hit (written by apply.py's
        # _raw_answer() whenever nothing could answer it). Not `self.pending` — that's
        # the single live ask below. Shown on the "Needs You" page: see needs_you().
        self.pending_q = PendingQuestions(cfg.root / "config" / "pending_questions.json")
        # Guessed (low-confidence) answers, one entry per application — the
        # "Needs You" page. Written by apply.py/lever.py/ashby.py whenever
        # a guess holds an application as dry_run; same file, so this instance
        # sees entries added by any apply worker.
        self.review_q = ReviewQueue(cfg.root / "config" / "review_queue.json")
        # "Always guess this" list, set from the "Needs You" page — see apply.py's
        # _flag_guess(). Same file, so every apply worker's instance sees it.
        self.skip_review = SkippedQuestions(cfg.root / "config" / "skipped_review.json")
        self.brain = QuestionAnswerer(cfg, llm, self.learned, self.pending_q, self.answer_bank, self.skip_review)
        self._needs: tuple = (None, {})
        self._needs_lock = threading.Lock()
        self._needs_busy = threading.Event()
        self._answer_lock = threading.Lock()    # one answer at a time: see answer_need()
        self._send_lock = threading.Lock()
        self.auto = AutoSend(cfg.root / "config" / "auto_send.json",
                             lambda: {a["id"] for a in self.needs_you()["ready"]}, self.send_held)
        # In-memory only — resets on restart, on purpose. This is a "what did I
        # just answer" feed for THIS run, not a permanent record (learned_answers.json
        # already is that); see log_saved_answer()/session_log.
        self.session_log: list[dict] = []
        self.interviews = RecordStore(cfg.root / "config" / "interviews.json")
        self.visa = RecordStore(cfg.root / "config" / "visa_timeline.json")
        self.docs = DocumentRegistry(cfg)
        # Reality-check: cross-references claimed-submitted applications against
        # Gmail. Slow (a real inbox scan), so it's computed in the background on
        # its own TTL — see _reality_refresher — never inline in a request.
        self.reality = RealityChecker(cfg)
        self.reality_state = "idle"     # idle | running | done | error | unavailable
        self.reality_data: dict = {}
        self.reality_msg = ""
        self._reality_refresh_now = threading.Event()
        self.pending: dict | None = None        # an unknown question awaiting your answer
        self._pending_answer: str | None = None
        self._pending_event = threading.Event()
        self._ask_timeout = int(cfg.settings.get("ask_timeout_seconds", 240))
        self._warming = True            # True until the first board scan completes
        self._scanning = False          # a scan is currently running
        self._refresh_now = threading.Event()
        self.expand_state = "idle"      # idle | running | done | error
        self.expand_msg = ""
        self.mygh_state = "idle"        # MyGreenhouse source: idle|running|done|error
        self.mygh_msg = ""
        # --- parallel apply workers ------------------------------------------
        # `concurrency` jobs fill at once, each in its own Chrome window + browser
        # context (one job per worker thread, pulled off the shared queue). The
        # cross-thread writes they all touch are serialized with these locks:
        self.concurrency = cfg.apply_concurrency
        self._db_lock = threading.Lock()      # serialize SQLite writes (shared conn)
        self._xlsx_lock = threading.Lock()    # openpyxl load→append→save isn't safe to race
        self._ask_lock = threading.Lock()     # only one unknown-question prompt at a time
        # One tracker connection shared by every worker (check_same_thread=False),
        # used only under _db_lock. WAL keeps the dashboard's read queries unblocked.
        self._tracker = Tracker(self.db, retry_dry_run=cfg.auto_submit, same_thread=False)
        for _ in range(self.concurrency):
            threading.Thread(target=self._worker, daemon=True).start()
        threading.Thread(target=self._refresher, daemon=True).start()
        threading.Thread(target=self._reality_refresher, daemon=True).start()

    # --- find new companies (board expansion) ----------------------------------
    def start_expand(self) -> bool:
        """Kick off a board-expansion in the background (Common Crawl harvest +
        live validation, appending new companies). Returns False if one is
        already running. No browser is launched, so it won't clash with applies."""
        if self.expand_state == "running":
            return False
        self.expand_state = "running"
        self.expand_msg = "Finding new companies (Common Crawl + validating)…"
        threading.Thread(target=self._expand_worker, daemon=True).start()
        return True

    def _expand_worker(self) -> None:
        from .find_boards import expand_boards
        from .config import _load_boards
        root = self.cfg.root
        before = sum(self.board_counts.values())
        try:
            roles = self.cfg.discovery("title_keywords", []) or []
            expand_boards(root, use_commoncrawl=True, use_search=False,
                          role_queries=[str(r).lower() for r in roles] or None,
                          max_new_per_ats=300)
            # Reload the lists IN PLACE so discovery scans the new companies now.
            self.cfg.boards[:] = _load_boards(root / "config" / "company_boards.txt")
            self.cfg.lever_boards[:] = _load_boards(root / "config" / "lever_boards.txt")
            self.cfg.ashby_boards[:] = _load_boards(root / "config" / "ashby_boards.txt")
            self.board_counts = {
                "greenhouse": len(self.cfg.boards), "lever": len(self.cfg.lever_boards),
                "ashby": len(self.cfg.ashby_boards)}
            self.nboards = sum(self.board_counts.values())
            self._cache_ts = 0.0   # invalidate the scan cache so new boards get picked up
            added = self.nboards - before
            self.expand_msg = (
                f"✓ Added {added} new compan{'y' if added == 1 else 'ies'} "
                f"(GH {self.board_counts['greenhouse']} · Lever {self.board_counts['lever']} "
                f"· Ashby {self.board_counts['ashby']}). Rescan to include them.")
            self.expand_state = "done"
        except Exception as exc:  # noqa: BLE001
            self.expand_msg = f"Expansion failed: {type(exc).__name__}: {exc}"
            self.expand_state = "error"

    # --- reality check (inbox-confirmation cross-reference) ---------------------
    def _claimed_submitted(self) -> list[dict]:
        """[{company, ts_epoch}] for every application the bot itself believes it
        fully submitted (status in SUCCESS), within the reality-checker's lookback."""
        from .reality_check import LOOKBACK_DAYS
        out = []
        try:
            con = sqlite3.connect(str(self.db))
            cur = con.execute(
                "SELECT company, ts FROM applications WHERE status IN (?, ?) "
                "AND ts >= datetime('now', ?)",
                (*SUCCESS, f"-{LOOKBACK_DAYS} days"))
            for company, ts in cur:
                try:
                    dt = datetime.fromisoformat(str(ts).replace(" ", "T"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                except Exception:  # noqa: BLE001
                    continue
                out.append({"company": company or "", "ts_epoch": dt.timestamp()})
            con.close()
        except sqlite3.OperationalError:
            pass
        return out

    def _reality_refresher(self) -> None:
        """Background loop, mirrors _refresher: never let a ~1-2min Gmail scan
        block a request. Runs once on startup, then every REALITY_TTL, or sooner
        if request_reality_refresh() is called (dashboard 'Refresh' button)."""
        REALITY_TTL = 1200  # 20 min
        while True:
            if not self.reality.available():
                self.reality_state = "unavailable"
                self.reality_msg = ("Gmail not connected — set GOOGLE_CLIENT_ID/SECRET "
                                    "(run --gmail-auth) or GMAIL_USER/GMAIL_APP_PASSWORD in .env.")
            else:
                self.reality_state = "running"
                try:
                    data = self.reality.scan(self._claimed_submitted())
                    if data.get("available"):
                        self.reality_data = data
                        self.reality_state = "done"
                        self.reality_msg = ""
                    else:
                        self.reality_state = "error"
                        self.reality_msg = data.get("error", "Gmail scan failed.")
                except Exception as exc:  # noqa: BLE001
                    self.reality_state = "error"
                    self.reality_msg = f"{type(exc).__name__}: {exc}"
            self._reality_refresh_now.wait(timeout=REALITY_TTL)
            self._reality_refresh_now.clear()

    def request_reality_refresh(self) -> None:
        self._reality_refresh_now.set()

    # --- MyGreenhouse source (sign in → search → queue jobs) -------------------
    def start_mygreenhouse(self, query: str = "software engineer", submit_mode: str = "default",
                           date: str = "1", location: str = "", max_jobs: int = 25) -> bool:
        if self.mygh_state == "running":
            return False
        self.mygh_state = "running"
        self.mygh_msg = f"Signing in to MyGreenhouse and searching '{query}'…"
        threading.Thread(target=self._mygh_worker,
                         args=(query, submit_mode, date, location, max_jobs), daemon=True).start()
        return True

    def _mygh_worker(self, query: str, submit_mode: str, date: str = "1",
                     location: str = "", max_jobs: int = 25) -> None:
        from playwright.sync_api import sync_playwright
        from .mygreenhouse import MyGreenhouse, SearchFilterError
        from .email_verify import EmailCodeFetcher
        from .apply import GreenhouseApplier
        try:
            mg = MyGreenhouse(self.cfg, EmailCodeFetcher(self.cfg))
            urls: list[str] = []
            with sync_playwright() as pw:
                browser = GreenhouseApplier(self.cfg, self.llm)._launch_browser(pw)
                page = browser.new_page()
                progress = lambda msg: setattr(self, "mygh_msg", msg)  # noqa: E731
                try:
                    if mg.login(page, progress=progress):
                        urls = mg.harvest(page, query=query, date_posted=date,
                                          location=location, max_jobs=max_jobs,
                                          progress=progress)
                    else:
                        self.mygh_msg = ("MyGreenhouse sign-in failed — check Gmail access "
                                         "and your profile email. See the terminal log.")
                        self.mygh_state = "error"
                        return
                finally:
                    try:
                        browser.close()
                    except Exception:  # noqa: BLE001
                        pass
            # Drop jobs already applied to — from MyGreenhouse OR the saved boards.
            # A MyGreenhouse URL and a board URL for the same posting share the same
            # company + req-id, so this skips cross-source duplicates before we ever
            # open them (the apply worker also re-checks, incl. company+title).
            import re as _re
            self.record_filtered(mg.filtered, source="mygreenhouse")
            tracker = Tracker(self.db, retry_dry_run=self.cfg.auto_submit)

            def _key(u: str) -> str:
                m = _re.search(r"greenhouse\.io/([\w.-]+)/jobs/(\d+)", u)
                return f"{m.group(1)}:{m.group(2)}" if m else ""

            held = self.held_by_filter()        # skipped earlier because of the job post
            allowed = [u for u in urls if _key(u) not in held]
            n_filtered = len(mg.filtered) + len(urls) - len(allowed)
            filtered = f" {n_filtered} skipped by your job filter." if n_filtered else ""
            if mg.note:
                filtered += " " + mg.note
            harvested = len(allowed)
            urls = [u for u in allowed if not tracker.already_handled(_key(u))]
            dupes = harvested - len(urls)
            if not urls:
                self.mygh_msg = (
                    f"Signed in — {harvested} job(s) for '{query}', but all were already "
                    f"applied. Nothing new to queue." if harvested
                    else f"Signed in, but found 0 jobs for '{query}'.") + filtered
                self.mygh_state = "done"
                return
            n = self.enqueue_urls(urls, submit_mode, source="mygreenhouse")
            extra = f" ({dupes} already-applied skipped)" if dupes else ""
            self.mygh_msg = f"✓ Queued {n} new MyGreenhouse job(s) for '{query}'{extra} — applying below.{filtered}"
            self.mygh_state = "done"
        except SearchFilterError as exc:
            self.mygh_msg = f"{exc} Nothing was queued."
            self.mygh_state = "error"
        except Exception as exc:  # noqa: BLE001
            self.mygh_msg = f"MyGreenhouse failed: {type(exc).__name__}: {exc}"
            self.mygh_state = "error"

    # --- ask the user (web) ----------------------------------------------------
    def web_ask(self, question, options, company, role):
        """Called by the worker for an unknown question: surface it to the UI and
        block (up to ask_timeout) until the user answers via POST /api/answer.
        Returns the answer (None on timeout → bot falls back to a safe default).

        There is one pending slot, so with parallel workers only one may prompt at
        a time — _ask_lock makes a second asker wait its turn (the human can only
        answer one anyway). A blocked worker's form just sits idle until then."""
        with self._ask_lock:
            self._pending_answer = None
            self._pending_event.clear()
            self.pending = {"question": question, "options": list(options or []),
                            "multi": isinstance(options, MultiOptions),
                            "company": company, "role": role, "ts": time.time()}
            print(f"\n  ❓ Need your answer in the dashboard for {company}: \"{question}\"")
            got = self._pending_event.wait(timeout=self._ask_timeout)
            ans = self._pending_answer if got else None
            self.pending = None
            self._pending_answer = None
            return ans

    def answer_pending(self, question: str, answer: str) -> bool:
        """Resolve the current pending question from the UI."""
        p = self.pending
        if not p or p.get("question") != question:
            return False
        self._pending_answer = (answer or "").strip() or None
        self._pending_event.set()
        return True

    def needs_you(self) -> dict:
        """The "Needs You" page (see needs_you.py), worked out again only when one of
        its files or the sent applications changed."""
        stores = (self.pending_q, self.review_q, self.skip_review, self.learned, self.brain.choices, self.brain.confirmed)

        def stamp(store):
            try:
                st = store.path.stat()
                return st.st_mtime_ns, st.st_size, st.st_ino
            except OSError:
                return None
        with self._needs_lock:
            reached = frozenset(r["url"] for r in _history(self.cfg.root / "applied.sqlite3")
                                if r.get("status") in REACHED_ATS)
            key = (*map(stamp, stores), reached)
            if self._needs[0] != key:
                self._needs = (key, build_needs(self.pending_q, self.review_q, self.skip_review, self.brain, reached))
            return self._needs[1]

    def answer_need(self, card_id: str, answer: str) -> dict:
        """Save your answer to a question on the "Needs You" page. The applications it was
        the last open question of are sent after a short wait (see auto_send.py)."""
        with self._answer_lock:
            before = self.needs_you()["questions"]
            card = next((c for c in before if c["id"] == card_id), None)
            if card is None:
                return {"ok": False, "error": "This question is no longer open. Reload the page."}
            out = answer_card(card, answer, self.pending_q, self.brain)
            if not out["ok"]:
                return out
            after = self.needs_you()
            were_open = {a["id"] for c in before for a in c["apps"]}
            done = {a["id"]: a for a in after["ready"] if a["id"] in were_open}
            started = self.auto.schedule(done) if done and self.auto.on else []
        self.log_saved_answer(card["question"], out["answer"], card["company"])
        left: dict[str, set] = {}
        for c in after["questions"]:
            for a in c["apps"]:
                left.setdefault(a["id"], set()).add(c["id"])
        mine = {a["id"]: a for a in card["apps"]}
        return {**out, "sending": [{k: done[i][k] for k in ("id", "company", "role")} for i in started],
                "left": [{"company": a["company"], "n": len(left[i])} for i, a in mine.items() if i in left]}

    def send_held(self, ident: str) -> dict:
        """Queue a held application to be filled in again and submitted for real."""
        with self._send_lock:
            item = next((it for it in self.review_q.list() if it.get("id") == ident), None)
            if item is None:
                return {"ok": False, "error": "That is no longer on this page. Reload it."}
            url = item.get("url", "")
            if self._job_link(url) is None:
                return {"ok": False, "error": "This link isn't a job the bot knows."}
            if not self.enqueue_urls([url], "submit", manual=True) and not any(
                    w.get("url") == url for w in self.waiting()):
                return {"ok": False, "error": "This job couldn't be opened. It stays here."}
            self.review_q.remove(ident)
            self.auto.undo([ident])
            return {"ok": True}

    def needs_page(self) -> dict:
        d = self.needs_you()
        ready = {a["id"] for a in d["ready"]}
        return {**d, "auto_send": self.auto.on, "sending": {k: v for k, v in self.auto.waiting().items() if k in ready},
                "send_notes": {k: v for k, v in dict(self.auto.notes).items() if k in ready}}

    def needs_counts(self) -> dict:
        """How much is waiting, for /api/status. That is asked every 3 seconds and must not
        wait a second for the full page: it gets the last count while a new one is made."""
        if self._needs[0] is None:
            self.needs_you()
        elif not self._needs_busy.is_set():
            self._needs_busy.set()

            def work():
                try:
                    self.needs_you()
                finally:
                    self._needs_busy.clear()
            threading.Thread(target=work, daemon=True).start()
        return {k: len(self._needs[1][k]) for k in ("questions", "ready")}

    def log_saved_answer(self, question: str, answer: str, company: str = "") -> None:
        """Record a save on the "Needs You" page to the in-session feed (see
        session_log) so the user can see, at a glance, what got saved during
        THIS run without hunting through learned_answers.json."""
        self.session_log.append({
            "ts": time.time(), "question": question,
            "answer": answer, "company": company,
        })

    # --- discovery (background, always-warm cache) -----------------------------
    def _refresher(self) -> None:
        """Scan all boards on startup, then refresh every CACHE_TTL — in the
        background. HTTP requests NEVER block on a scan; they read the cache."""
        while True:
            self._scanning = True
            try:
                jobs = discover_all(self.cfg, max_age_hours=SCAN_HOURS)
                with self._lock:
                    self._cache_jobs = jobs
                    self._cache_by_key = {j.key: j for j in jobs}
                    self._cache_ts = time.monotonic()
            except Exception as exc:  # noqa: BLE001
                print(f"  ! board scan failed: {exc}")
            finally:
                self._warming = False
                self._scanning = False
            self._refresh_now.wait(timeout=CACHE_TTL)  # sleep, or wake on Rescan
            self._refresh_now.clear()

    def request_refresh(self) -> None:
        self._refresh_now.set()   # wake the refresher to re-scan now (non-blocking)

    def list_jobs(self, hours: float, ats: list[str] | None = None, q: str = "",
                  loc: str = "", sort: str = "newest", refresh: bool = False,
                  only_dry: bool = False, minscore: float = 0) -> dict:
        if refresh:
            self.request_refresh()
        with self._lock:
            cache = list(self._cache_jobs)
        if not cache and self._warming:
            return {"jobs": [], "count": 0, "older": 0, "warming": True,
                    "by_ats": {"greenhouse": 0, "lever": 0, "ashby": 0},
                    "boards": self.nboards, "board_counts": self.board_counts,
                    "scanned_at": "scanning…"}
        prev_status = self._prev_statuses()       # job_key -> last DB status
        held = self.held_by_filter()
        applied_roles = self._applied_roles()     # company+title already applied
        ats_set = {a for a in (ats or []) if a} or None
        ql, locl = q.lower().strip(), loc.lower().strip()
        out, older, dry_count = [], 0, 0
        by_ats = {"greenhouse": 0, "lever": 0, "ashby": 0}
        # "Reached the ATS" — hide from the re-applyable scan list so it's never auto-
        # re-submitted. verify_* mean the form was already sent (the code gate showed).
        DONE = ("submitted", "submitted_unconfirmed", "verify_timeout", "verify_needed")
        SKIP = ("skipped_no_form", "skipped_unavailable", "skipped_irrelevant",
                "skipped_captcha", "skipped_duplicate", "skipped_location")   # not cooldown: applied_roles hides it while it lasts
        for j in cache:
            st = self.status.get(j.key, {}).get("state")   # this session's queue state
            prev = prev_status.get(j.key)
            # Same company+position already applied (even under a different job_id) →
            # hide it so it's never opened again.
            if st not in ("queued", "applying") and role_key(j.company, j.title) in applied_roles:
                continue
            if prev == "dry_run" or st == "dry_run":
                dry_count += 1
            if only_dry:
                if not (prev == "dry_run" or st == "dry_run"):
                    continue
            else:
                # Hide ones truly finished or skipped-for-a-reason; SHOW dry_run /
                # error / new (those are re-applyable).
                if st in DONE or (st is None and prev in DONE):
                    continue
                if st is None and prev in SKIP:
                    continue
                if j.key in held and st not in ("queued", "applying"):
                    continue
            if ats_set and j.ats not in ats_set:
                continue
            comp = j.company_name or j.company
            if ql and ql not in f"{j.title} {comp}".lower():
                continue
            if locl and locl not in (j.location or "").lower():
                continue
            score = score_match(j, self.cfg.profile)
            if minscore and score < minscore:
                continue
            by_ats[j.ats] = by_ats.get(j.ats, 0) + 1
            age = _age_h(j)
            if age > hours:
                older += 1
                continue
            out.append({
                "key": j.key, "company": comp, "title": j.title,
                "location": j.location, "url": j.url, "ats": j.ats,
                "age": _age_label(age), "age_h": round(age, 2),
                "state": st, "prev": prev if prev in ("dry_run", "error") else None,
                "score": score,
            })
        inf = float("inf")
        if sort == "oldest":
            out.sort(key=lambda d: (d["age_h"] == inf, -d["age_h"] if d["age_h"] != inf else 0))
        elif sort == "company":
            out.sort(key=lambda d: d["company"].lower())
        elif sort == "title":
            out.sort(key=lambda d: d["title"].lower())
        elif sort == "newest":
            out.sort(key=lambda d: d["age_h"])
        else:  # match: best resume-fit first, then recency
            out.sort(key=lambda d: (-d["score"], d["age_h"]))
        total = len(out)
        # A wide window ("All"/30d) can match thousands of jobs — rendering that
        # many rows in one innerHTML freezes the browser tab. Cap what's SENT to
        # the top MAX_LISTED (already sorted best-first), but keep `count` as the
        # true total so the UI can tell you to narrow the window/keyword instead.
        shown = out[:self.MAX_LISTED]
        return {"jobs": shown, "count": total, "shown": len(shown), "older": older,
                "by_ats": by_ats, "dry_count": dry_count,
                "boards": self.nboards, "board_counts": self.board_counts,
                "scanned_at": datetime.now().strftime("%H:%M:%S")}

    def _prev_statuses(self) -> dict:
        """job_key -> last recorded status, so dry-run/error jobs can be re-shown."""
        out: dict[str, str] = {}
        try:
            con = sqlite3.connect(str(self.db))
            for k, s in con.execute("SELECT job_key, status FROM applications"):
                out[k] = s
            con.close()
        except sqlite3.OperationalError:
            pass
        return out

    # --- the job filter ----------------------------------------------------------
    def filter_skips(self) -> list[dict]:
        """Every job the job filter skipped, newest first."""
        try:
            con = sqlite3.connect(str(self.db))
            try:
                rows = con.execute("SELECT job_key, company, title, url, detail, COALESCE(company_name, ''), ts "
                                   "FROM applications WHERE status = 'skipped_defense' ORDER BY ts DESC, rowid DESC").fetchall()
            finally:
                con.close()
        except sqlite3.OperationalError:
            return []
        return [{"key": k, "token": c or "", "company": n or c or "", "title": t or "", "url": u or "", "why": d or "", "ts": ts}
                for k, c, t, u, d, n, ts in rows]

    def held_by_filter(self) -> set:
        """job_keys skipped earlier that today's settings still skip."""
        skips = self.filter_skips()
        still = self.job_filter.still_skipping() if skips else None
        return {r["key"] for r in skips if still(r["token"], r["title"], r["why"], r["company"])}

    def record_filtered(self, skipped, source: str = "boards") -> None:
        """List jobs a search left out. A job with any earlier result keeps it."""
        known = self._prev_statuses()
        for job, why in skipped:
            if job.key not in known:
                job.source = source
                with self._db_lock:
                    self._tracker.record(job, "skipped_defense", why)

    def filter_page(self) -> dict:
        f = self.job_filter
        rows = _history(self.db)
        names = {(r["company_name"] or r["company"] or "").strip() for r in rows}
        skips = self.filter_skips()
        real = {company_id(r["company"]): r["company_name"] for r in reversed(rows)       # newest wins
                if r["company_name"] and r["company_name"] != r["company"]}
        companies = [c if c["yours"] else {**c, "name": real.get(c["id"], c["name"])} for c in f.companies()]
        companies.sort(key=lambda c: (not c["yours"], c["name"].lower()))
        return {"on": f.on, "read": f.read, "damaged": f.damaged, "companies": companies, "total": len(skips),
                "skipped": skips[:100], "known": sorted((n for n in names if n), key=str.lower)[:2000]}

    def change_filter(self, data: dict) -> dict:
        act, f = data.get("action"), self.job_filter
        company = data.get("company") or ""
        if act == "block" and (not any(c.isalnum() for c in company) or len(company) > 80):
            return {"ok": False, "error": "Type a company name (at most 80 characters)."}
        if act in ("block", "unblock"):
            ok = getattr(f, act)(company)
        elif act == "set" and isinstance(data.get("on"), bool):
            ok = f.set(data.get("key"), data["on"])
        else:
            return {"ok": False, "error": "Unknown change."}
        if ok:
            self.request_refresh()
        return {"ok": ok}

    def _applied_roles(self, statuses=REACHED_ATS, except_key: str = "") -> set:
        """company+title (role_key) applied within the dedup window (dedup_window_days,
        default 15) — so the same company+position isn't re-applied under a NEW job_id.
        After the window the role can be applied again. 0 = forever."""
        try:
            days = int(self.cfg.settings.get("dedup_window_days", 15) or 0)
        except (TypeError, ValueError):
            days = 15
        out: set = set()
        try:
            con = sqlite3.connect(str(self.db))
            if days > 0:
                cur = con.execute("SELECT company, title, status, job_key FROM applications "
                                  "WHERE ts >= datetime('now', ?)", (f"-{days} days",))
            else:
                cur = con.execute("SELECT company, title, status, job_key FROM applications")
            for comp, title, st, key in cur:
                if st in statuses and has_title(title) and key != except_key:
                    out.add(role_key(comp or "", title or ""))
            con.close()
        except sqlite3.OperationalError:
            pass
        return out

    # --- apply queue -----------------------------------------------------------
    def enqueue(self, keys: list[str], submit_mode: str = "default") -> int:
        n = 0
        with self._lock:
            for k in keys:
                job = self._cache_by_key.get(k)
                if not job:
                    continue
                if self.status.get(k, {}).get("state") in ("queued", "applying"):
                    continue
                self.submit_mode[k] = submit_mode
                self._manual.discard(k)
                self.status[k] = {"state": "queued", "detail": f"waiting… ({submit_mode})",
                                  "company": job.company_name or job.company,
                                  "title": job.title, "ats": job.ats, "url": job.url,
                                  "submit_mode": submit_mode, "manual": False, "ts": time.time()}
                self.q.put(job)
                n += 1
        return n

    def _prev_sources(self) -> dict:
        """job_key -> previously recorded source (boards|mygreenhouse), so a retry
        preserves the job's true origin instead of defaulting back to 'boards'."""
        out: dict[str, str] = {}
        try:
            con = sqlite3.connect(str(self.db))
            for k, s in con.execute("SELECT job_key, COALESCE(source,'boards') FROM applications"):
                out[k] = s
            con.close()
        except sqlite3.OperationalError:
            pass
        return out

    def _job_link(self, url) -> str | None:
        """The link to apply through, or None if this isn't a job we can know. A
        company's own page (careers.acme.com/…?gh_jid=1) is accepted only when it's
        a job already recorded or scanned, as that job's Greenhouse form, so it is
        recognised as the same job."""
        if not isinstance(url, str) or not url:
            return None
        if _is_board_url(url):
            return url
        key = next((k for k, j in list(self._cache_by_key.items()) if j.url == url), None)
        if key is None:
            try:
                con = sqlite3.connect(str(self.db))
                try:
                    row = con.execute("SELECT job_key FROM applications WHERE url = ?", (url,)).fetchone()
                finally:
                    con.close()
            except sqlite3.OperationalError:
                row = None
            key = row[0] if row else None
        token, _, job_id = (key or "").partition(":")
        if not job_id or ":" in job_id:         # unknown, or not a Greenhouse key
            return None
        return f"https://job-boards.greenhouse.io/{token}/jobs/{job_id}"

    def _prev_names(self) -> dict:
        """job_key -> (title, company name) as last recorded."""
        try:
            con = sqlite3.connect(str(self.db))
            try:
                return {k: (t or "", c or "") for k, t, c in con.execute(
                    "SELECT job_key, title, company_name FROM applications")}
            finally:
                con.close()
        except sqlite3.OperationalError:
            return {}

    def enqueue_urls(self, urls: list[str], submit_mode: str = "default", source: str = "boards",
                     manual: bool = False) -> int:
        """Re-apply past applications by URL (the Retry button in History). Rebuilds
        the Job from its URL since it's usually not in the current scan cache. The
        worker re-applies anything that wasn't truly submitted.

        manual: you asked for this job yourself, so "Submitted?" and code-timeout
        jobs are retried too; only a confirmed submission still blocks it."""
        from .main import job_key_from_url, single_job_from_url
        n = 0
        prev_sources, names = self._prev_sources(), self._prev_names()

        def build(url):
            try:
                return single_job_from_url(url, *names.get(job_key_from_url(url), ("", "")))
            except Exception:  # noqa: BLE001
                return None
        # Outside the lock: an unknown title is looked up over the network.
        urls = [u for u in map(self._job_link, urls) if u]
        with ThreadPoolExecutor(8) as pool:
            jobs = [j for j in pool.map(build, urls) if j]
        with self._lock:
            for job in jobs:
                k = job.key
                if self.status.get(k, {}).get("state") in ("queued", "applying"):
                    continue
                job.source = prev_sources.get(k, source)
                self._cache_by_key[k] = job
                self.submit_mode[k] = submit_mode
                (self._manual.add if manual else self._manual.discard)(k)
                self.status[k] = {"state": "queued", "detail": f"retry queued… ({submit_mode})",
                                  "company": job.company_name or job.company,
                                  "title": job.title, "ats": getattr(job, "ats", ""),
                                  "url": job.url, "submit_mode": submit_mode,
                                  "manual": manual, "ts": time.time()}
                self.q.put(job)
                n += 1
        return n

    def _set(self, key, state, detail, job):
        self.status[key] = {"state": state, "detail": detail,
                            "company": job.company_name or job.company,
                            "title": job.title, "ats": getattr(job, "ats", ""),
                            "url": getattr(job, "url", ""),
                            "submit_mode": self.submit_mode.get(key, "default"),
                            "manual": key in self._manual,
                            "ts": time.time()}

    def _record(self, job, status: str, detail: str) -> None:
        """Serialize the two shared per-application writes (dedupe DB + Excel log)
        across the parallel workers. Both are fast; the lock cost is negligible."""
        from .excel_log import log_application
        with self._db_lock:
            self._tracker.record(job, status, detail)
        with self._xlsx_lock:
            log_application(self.cfg.root / "applications.xlsx", job, status,
                            datetime.now(), detail)

    def _worker(self):
        from .apply import applier_for
        while True:
            job = self.q.get()
            claimed = False
            try:
                # Claim first, check second: a job another worker or a command-line
                # run finishes in between is then seen by the checks below.
                with self._db_lock:
                    claimed = self._tracker.claim(job)
                if not claimed:
                    self._set(job.key, "skipped_duplicate",
                              "being applied to in another window — skipped", job)
                    continue
                mode = self.submit_mode.get(job.key, "default")
                override = _submit_flag(mode)
                # Never (re)apply to something already applied — by THIS posting (any
                # status that reached the ATS) or by the SAME company+position under a
                # different job_id. Skip without even opening it. A retry you
                # clicked yourself is stopped only by a CONFIRMED submission.
                blocking = CONFIRMED_SUCCESS if job.key in self._manual else REACHED_ATS
                prev = self._prev_statuses().get(job.key)
                if prev in blocking:
                    self._set(job.key, "skipped_duplicate",
                              f"already applied to this posting ({prev}) — skipped", job)
                    continue
                # Without a real title there is no role to compare: use the posting.
                rk = role_key(job.company, job.title) if has_title(job.title) else job.key
                if rk in self._applied_roles(blocking, except_key=job.key):
                    # Same company+role under a NEW job_id, but still inside the dedup
                    # window — a "cooldown", not a hard duplicate: it becomes applyable
                    # again once the window (dedup_window_days) elapses.
                    self._set(job.key, "skipped_cooldown",
                              "same company + position applied recently — cooldown", job)
                    with self._db_lock:
                        self._tracker.record(job, "skipped_cooldown",
                                             "cooldown: role applied within the dedup window")
                    continue
                # The search page may not have shown the real location; the job does.
                if (job.key not in self._manual and self.cfg.discovery("locations")
                        and clearly_foreign(job.location)):
                    why = f"outside the US: {job.location}"
                    with self._db_lock:
                        self._tracker.record(job, "skipped_location", why)
                    self._set(job.key, "skipped_location", why, job)
                    continue
                why = None if job.key in self._manual else self.job_filter.reason(
                    job, fetch=(lambda: discovery.fetch_job(job.company, job.job_id)) if job.ats == "greenhouse" else None)
                if why:
                    with self._db_lock:
                        self._tracker.record(job, "skipped_defense", why)
                    self._set(job.key, "skipped_defense", why, job)
                    continue
                self._set(job.key, "applying", f"opening Chrome… ({mode})", job)
                try:
                    status, detail = applier_for(
                        job, self.cfg, self.llm, submit_override=override,
                        ask_fn=self.web_ask,
                        progress=lambda msg: self._set(job.key, "applying", msg, job)
                    ).apply(job)
                except Exception as exc:  # noqa: BLE001
                    status, detail = "error", f"{type(exc).__name__}: {exc}"
                self._record(job, status, detail)   # before the claim is released
                self._set(job.key, status, detail, job)
            except Exception as exc:  # noqa: BLE001 — e.g. database locked: this job fails, not the worker
                self._set(job.key, "error", f"{type(exc).__name__}: {exc}", job)
            finally:
                if claimed:             # only after the result is recorded
                    with self._db_lock:
                        self._tracker.release(job)
                self.q.task_done()

    def waiting(self) -> list[dict]:
        """EVERY queued/applying job (queue_view shows only the latest 50), so a
        restart can put all of them back."""
        return [{"key": k, **v} for k, v in list(self.status.items())
                if v.get("state") in ("queued", "applying")]

    def queue_view(self) -> list[dict]:
        items = [{"key": k, **v} for k, v in list(self.status.items())]
        items.sort(key=lambda d: d.get("ts", 0), reverse=True)
        return items[:50]


# --------------------------------------------------------------------- history
def _history(db: Path) -> list[dict]:
    if not db.exists():
        return []
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        cur = con.execute(
            "SELECT company, title, url, status, detail, COALESCE(attempts,1) att, ts, "
            "COALESCE(location,'') location, COALESCE(source,'boards') source, "
            "COALESCE(company_name,'') company_name "
            "FROM applications ORDER BY ts DESC")
        return [dict(r) for r in cur.fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


def _summary(rows: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    today = datetime.now(timezone.utc).date()
    todn = 0
    reached_today = 0
    for r in rows:
        try:
            d = datetime.fromisoformat(str(r["ts"]).replace(" ", "T")).date()
        except Exception:  # noqa: BLE001
            continue
        if d == today:
            if r["status"] in SUCCESS:
                todn += 1
            if r["status"] in REACHED_ATS:
                reached_today += 1
    return {
        "submitted": sum(counts.get(s, 0) for s in SUCCESS), "today": todn,
        # "Reached the ATS" (SUCCESS + the verify_*/timeout statuses that still
        # got the form to the company) — the funnel's "Submitted" stage and the
        # Executive Summary's headline stat.
        "reached_ats": sum(counts.get(s, 0) for s in REACHED_ATS), "reached_today": reached_today,
        "pending": sum(counts.get(s, 0) for s in PENDING),
        "errors": counts.get("error", 0),
        "skipped": sum(v for k, v in counts.items() if k.startswith("skipped")),
        "dry_run": counts.get("dry_run", 0),
        "total": len(rows),
    }


def _analytics(rows: list[dict]) -> dict:
    """Aggregates for the Analytics view: a 30-day timeline by status bucket
    (same buckets as the Applications filter chips), counts by ATS portal
    (derived from the stored url — there's no `ats` column in the DB), and the
    overall status-bucket split for the donut."""
    def bucket(status: str) -> str:
        if status in SUCCESS:
            return "submitted"
        if status == "error":
            return "error"
        if status.startswith("skip"):
            return "skipped"
        if status in PENDING:
            return "attention"
        if status == "dry_run":
            return "dry_run"
        return "other"

    buckets = ("submitted", "error", "skipped", "attention", "dry_run", "other")
    today = datetime.now(timezone.utc).date()
    days = [(today - timedelta(days=i)).isoformat() for i in range(29, -1, -1)]
    timeline = {d: dict.fromkeys(buckets, 0) for d in days}
    by_ats = {"greenhouse": 0, "lever": 0, "ashby": 0, "other": 0}
    by_status = dict.fromkeys(buckets, 0)
    for r in rows:
        b = bucket(r["status"])
        by_status[b] += 1
        by_ats[_ats_of(r.get("url"))] += 1
        try:
            d = datetime.fromisoformat(str(r["ts"]).replace(" ", "T")).date().isoformat()
        except Exception:  # noqa: BLE001
            continue
        if d in timeline:
            timeline[d][b] += 1
    return {
        "timeline": [{"date": d, **v} for d, v in timeline.items()],
        "by_ats": by_ats,
        "by_status": by_status,
    }


_DETAIL_FILLED = re.compile(r"filled=(\d+)\s*")
_DETAIL_LLM = re.compile(r"llm_answered=(\d+)\s*")
_DETAIL_SHOT = re.compile(r"shot=\S+\.png\s*")
_DETAIL_ATS_TAG = re.compile(r"\[\w+\]\s*")
_DETAIL_FAILSHOT = re.compile(r"\S+_submit_failed\.png")


def _clean_detail(raw: str) -> str:
    """The applier's detail string is dev-facing debug output
    ("filled=14 llm_answered=0 shot=x.png [ashby] (submit not confirmed; see
    x_submit_failed.png)") — fine in a log, unreadable as a table cell. Pull the
    two counts out as plain language and drop the screenshot filenames/ATS tag
    (redundant with the Source column); the full raw string is still one click
    away via the row's detail drawer."""
    if not raw:
        return ""
    filled = _DETAIL_FILLED.search(raw)
    llm = _DETAIL_LLM.search(raw)
    rest = _DETAIL_FAILSHOT.sub("", _DETAIL_SHOT.sub("", _DETAIL_ATS_TAG.sub(
        "", _DETAIL_LLM.sub("", _DETAIL_FILLED.sub("", raw)))))
    rest = re.sub(r";\s*see\s*\)", ")", rest)
    rest = rest.strip()
    if rest.startswith("(") and rest.endswith(")"):
        rest = rest[1:-1].strip()
    parts = []
    if filled:
        n = filled.group(1)
        parts.append(f"{n} field{'' if n == '1' else 's'} filled")
    if llm and llm.group(1) != "0":
        parts.append(f"{llm.group(1)} via AI")
    if rest:
        parts.append(rest)
    return " · ".join(parts) if parts else raw


def _truncate(s: str, n: int) -> str:
    """Plain character-count truncation — NOT CSS line-clamp. Chromium blockifies
    a table-cell (breaks table-layout:fixed's column widths — see the two notes
    above) whenever `overflow` is non-visible anywhere inside it, even nested on
    a child div rather than the <td> itself. So: no overflow, no line-clamp,
    anywhere in a fixed-layout table cell — truncate the text instead."""
    s = s or ""
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _history_rows_html(rows: list[dict], show_location: bool = False) -> str:
    # show_location swaps the ATS-tag column for a Location column — used by the
    # MyGreenhouse table, where every row is Greenhouse by definition (ATS is
    # redundant there) but Location is exactly the "more data" that table needs.
    out = ""
    for r in rows:
        lbl, cls = STATUS_META.get(r["status"], (r["status"], "info"))
        url = _web_url(r["url"] or "")
        ats = _ats_of(url)
        # stopPropagation so clicking the link/retry button doesn't also open the drawer.
        link = (f'<a class="chip" href="{html.escape(url)}" target="_blank" '
                f'rel="noopener" onclick="event.stopPropagation()" '
                f'title="Open this job posting in a new tab">↗</a>' if url else "")
        # Anything not CONFIRMED-submitted can be re-applied (submitted_unconfirmed
        # included — see CONFIRMED_SUCCESS).
        retryable = bool(url and r["status"] not in CONFIRMED_SUCCESS)
        retry = ""
        if retryable:
            retry = (f'<button class="chip rbtn" data-url="{html.escape(url)}" '
                     f'onclick="event.stopPropagation();retryOne(this)" '
                     f'title="Re-apply to this job">↻ retry</button>')
        # The bulk-select checkbox is narrower in scope than "retryable" — only
        # dry_run rows (the actual use case: review several dry-runs, then push
        # a chosen subset live). Errors/skips/etc. still get the per-row ↻ retry
        # button, just no checkbox cluttering every other tab.
        chk = (f'<input type=checkbox class=rowchk value="{html.escape(url)}" '
               f'onclick="event.stopPropagation()">' if url and r["status"] == "dry_run" else "")
        loc_cell = (f"<td>{html.escape(_truncate(r.get('location', '') or '', 40))}</td>"
                    if show_location else "")
        ats_cell = "" if show_location else f"<td><span class=tag>{ats}</span></td>"
        # `company` is the board TOKEN ("skhynixmemorysolutionsamericainc") — needed
        # verbatim in data-company because reality-check/Reclaim-hidden-wins matches
        # against it. `company_name` ("SK hynix memory solutions America Inc.") is
        # what a human should actually see; only the row's rendered text uses it.
        disp_company = r.get("company_name") or r["company"] or ""
        out += (f"<tr class='approw' onclick='openDrawer(this)' "
                f"data-status='{html.escape(r['status'])}' data-status-label='{html.escape(lbl)}' "
                f"data-ts='{html.escape(str(r['ts']))}' data-company='{html.escape(r['company'] or '')}' "
                f"data-company-display='{html.escape(disp_company)}' "
                f"data-title='{html.escape(r['title'] or '')}' data-att='{r['att']}' data-ats='{ats}' "
                f"data-url='{html.escape(url)}' data-detail='{html.escape(r['detail'] or '')}'>"
                f"<td onclick='event.stopPropagation()'>{chk}</td>"
                f"<td>{_ts_ago(r['ts'])}</td>"
                f"<td>{html.escape(disp_company)}</td>"
                f"<td>{html.escape(_truncate(r['title'] or '', 55))}</td>"
                f"{loc_cell}"
                f"<td><span class='badge {cls}'>{html.escape(lbl)}</span></td>"
                f"{ats_cell}"
                f"<td>{r['att']}</td>"
                f"<td class='detail'>{html.escape(_truncate(_clean_detail(r['detail'] or ''), 80))}</td>"
                f"<td style='white-space:nowrap'>{link} {retry}</td></tr>")
    return out or "<tr><td colspan=9 class=emptycell>No applications yet.</td></tr>"


def _is_file(p: Path) -> bool:
    try:
        return p.is_file()
    except OSError:             # e.g. a name too long for the disk
        return False


# ----------------------------------------------------------------------- server
def serve(cfg, llm, port: int = 8000) -> None:
    engine = Engine(cfg, llm)
    db = cfg.root / "applied.sqlite3"
    default_submit = bool(cfg.auto_submit)
    mode = "AUTO-SUBMIT" if default_submit else "DRY-RUN"
    relevance = bool(cfg.llm("relevance_filter", True))
    ext_token = _get_or_create_ext_token(cfg)

    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT           # else a stalled client holds its thread forever
        _answered = False

        def end_headers(self):              # every reply, errors included
            # Else another website could show this page invisibly inside its own and
            # trick a click onto Apply.
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            super().end_headers()

        def _send(self, body: bytes, ctype="text/html; charset=utf-8", code=200):
            self._answered = True
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _ext_authorized(self) -> bool:
            """The /api/ext/* routes touch personal profile data and can trigger
            paid LLM calls — unlike the rest of this dashboard (trusted to only
            be reachable by the user's own browser/CLI), they're also the ones a
            malicious *page* could try to reach via the extension's background
            worker, so they require the shared X-Ext-Token header."""
            got = self.headers.get("X-Ext-Token", "")
            return bool(got) and hmac.compare_digest(got, ext_token)

        def _json(self, obj, code=200):
            self._send(json.dumps(obj).encode(), "application/json", code)

        def _refused(self) -> bool:
            why = _refuse_request(self.command, self.path, self.headers,
                                  self.server.server_address[1])
            if why:
                self.close_connection = True   # the body was never read
                self._json({"error": why}, 403)
            return bool(why)

        def _guarded(self, handle, *args) -> None:
            """A failure (say, a full disk during a save) is reported, not a dropped connection."""
            try:
                handle(*args)
            except (ConnectionError, TimeoutError):
                raise
            except Exception as exc:  # noqa: BLE001
                print(f"  ! {self.command} {self.path[:80]}: {type(exc).__name__}: {exc}")
                if not self._answered:
                    self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)

        def do_GET(self):  # noqa: N802
            if not self._refused():
                self._guarded(self._get)

        def _get(self) -> None:
            if self.path.startswith("/api/shot-note"):
                qs = parse_qs(urlparse(self.path).query)
                fname = Path(qs.get("f", [""])[0]).name
                txt = (cfg.root / "screenshots" / "uncertain" / fname).with_suffix(".txt")
                self._json({"note": txt.read_text(encoding="utf-8") if _is_file(txt) else ""})
                return
            if self.path.startswith("/api/shot"):
                qs = parse_qs(urlparse(self.path).query)
                fname = Path(qs.get("f", [""])[0]).name  # basename only — no path traversal
                if not fname.endswith(".png"):
                    self.send_error(404)
                    return
                for base in (cfg.root / "screenshots", cfg.root / "screenshots" / "uncertain"):
                    p = base / fname
                    if _is_file(p):
                        self._send(p.read_bytes(), "image/png")
                        return
                self.send_error(404)
                return
            if self.path.startswith("/api/discover"):
                qs = parse_qs(urlparse(self.path).query)
                try:
                    hours = float(qs.get("hours", ["24"])[0])
                    ats = [a for a in qs.get("ats", [""])[0].split(",") if a]
                    self._json(engine.list_jobs(
                        hours, ats=ats, q=qs.get("q", [""])[0], loc=qs.get("loc", [""])[0],
                        sort=qs.get("sort", ["match"])[0],
                        refresh=qs.get("refresh", ["0"])[0] == "1",
                        only_dry=qs.get("dry", ["0"])[0] == "1",
                        minscore=float(qs.get("minscore", ["0"])[0] or 0)))
                except Exception as exc:  # noqa: BLE001
                    self._json({"error": str(exc)}, 500)
                return
            if self.path == "/api/queue":
                self._json({"items": engine.waiting()})
                return
            if self.path.startswith("/api/status"):
                rows = _history(db)
                mygh_rows = [r for r in rows if (r.get("source") or "boards") == "mygreenhouse"]
                interviews = engine.interviews.list()
                self._json({"summary": _summary(rows), "queue": engine.queue_view(),
                            "queue_total": len(engine.status),
                            "history_html": _history_rows_html(rows),
                            "mygh_history_html": _history_rows_html(mygh_rows, show_location=True),
                            "pending": engine.pending, "learned": len(engine.learned),
                            "boards": engine.nboards,
                            **engine.needs_counts(),
                            "interviews": len(interviews),
                            "offers": sum(1 for i in interviews if i.get("outcome") == "offer"),
                            "visa": len(engine.visa.list()),
                            "resumes": len(engine.docs.list("resume")),
                            "cover_letters": len(engine.docs.list("cover_letter")),
                            "expand": {"state": engine.expand_state,
                                       "msg": engine.expand_msg},
                            "mygh": {"state": engine.mygh_state,
                                     "msg": engine.mygh_msg}})
                return
            if self.path.startswith("/api/learned"):
                items = []
                for it in engine.learned.all():
                    it.setdefault("source", "learned"); items.append(it)
                try:
                    items += engine.answer_bank.all()
                except Exception:  # noqa: BLE001
                    pass
                items += [{**it, "source": "choice"} for it in engine.brain.choices.all()]
                items += [{**it, "source": "confirmed"} for it in engine.brain.confirmed.all()]
                items += engine.profile_qa
                self._json({"items": items})
                return
            if self.path.startswith("/api/needs-you"):
                self._json(engine.needs_page())
                return
            if self.path.startswith("/api/job-filter"):
                self._json(engine.filter_page())
                return
            if self.path.startswith("/api/session_log"):
                self._json({"items": list(reversed(engine.session_log))})
                return
            if self.path.startswith("/api/reality"):
                self._json({"state": engine.reality_state, "msg": engine.reality_msg,
                            **engine.reality_data})
                return
            if self.path.startswith("/api/records"):
                qs = parse_qs(urlparse(self.path).query)
                kind = qs.get("kind", [""])[0]
                store = {"interview": engine.interviews, "visa": engine.visa}.get(kind)
                self._json({"items": store.list() if store else []})
                return
            if self.path.startswith("/api/documents"):
                qs = parse_qs(urlparse(self.path).query)
                kind = qs.get("kind", [""])[0]
                ok_kind = kind in ("resume", "cover_letter")
                self._json({"items": engine.docs.list(kind) if ok_kind else []})
                return
            if self.path.startswith("/api/analytics"):
                self._json(_analytics(_history(db)))
                return
            if self.path == "/api/ext/ping":
                # Health/auth check the extension's popup calls on load to show
                # "connected" vs. "check your token" before the user tries to fill
                # anything — doesn't touch profile data, so it's fine to answer
                # even on a bad token (just reports which case it is).
                self._json({"ok": self._ext_authorized()})
                return
            if self.path in ("/api/ext/resume", "/api/ext/cover_letter"):
                if not self._ext_authorized():
                    self._json({"error": "unauthorized"}, 401)
                    return
                p = cfg.resume_path if self.path == "/api/ext/resume" else cfg.cover_letter_path
                if not p or not p.is_file():
                    self.send_error(404)
                    return
                body = p.read_bytes()
                ctype = "application/pdf" if p.suffix.lower() == ".pdf" else "application/octet-stream"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("X-Filename", p.name)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path in ("/", "/index.html"):
                self._send(_render_page(
                    mode=html.escape(mode), boards=engine.nboards,
                    gh=engine.board_counts["greenhouse"], lever=engine.board_counts["lever"],
                    ashby=engine.board_counts["ashby"],
                    relevance="on" if relevance else "off",
                    default_submit=default_submit,
                    windows=_window_buttons(), ats_toggles=_ats_toggles(),
                    sort_opts=_sort_options()).encode())
                return
            self.send_error(404)

        def do_POST(self):  # noqa: N802
            if self._refused():
                return
            try:
                n = max(0, int(self.headers.get("Content-Length") or 0))
            except ValueError:
                self._json({"error": "bad Content-Length"}, 400)
                return
            if n > MAX_BODY:
                self.close_connection = True
                self._json({"error": "request too large"}, 413)
                return
            try:
                data = json.loads(self.rfile.read(n)) if n else {}
                # Half an emoji ("\\ud83d") is valid JSON but can't be saved: make it "?".
                data = json.loads(json.dumps(data, ensure_ascii=False).encode("utf-8", "replace"))
                if not isinstance(data, dict):
                    raise BadRequest("the body must be a JSON object")
                _checked(data, keys=list, urls=list, fields=(dict, list), options=list,
                         **dict.fromkeys(("match", "question", "answer", "action", "kind", "id", "key",
                                          "submit", "filename", "query", "company", "job_title"), str))
                if len(data.get("answer") or "") > MAX_ANSWER:
                    raise BadRequest(f"this answer is too long (at most {MAX_ANSWER:,} characters)")
                if not all(isinstance(k, str) for k in data.get("keys") or []):
                    raise BadRequest("keys must be text")
                if self.path in ("/api/records", "/api/documents"):
                    _checked(data, fields=dict)
                    if problem := cannot_save(data.get("kind") or "", data.get("fields") or {}):
                        raise BadRequest(problem)
                    if len(data.get("filename") or "") > 255:       # no file name is longer
                        raise BadRequest("the file name is too long")
                if self.path in ("/api/job-filter", "/api/needs-you"):
                    _checked(data, on=bool)
            except RecursionError:
                self._json({"error": "the body is nested too deeply"}, 400)
                return
            except ValueError as exc:       # BadRequest, bad JSON and bad UTF-8 are all ValueErrors
                self._json({"error": str(exc)}, 400)
                return
            self._guarded(self._post, data)

        def _needs_you(self, data: dict) -> dict:
            """One click on the "Needs You" page. `id` names a question or a held application."""
            act, ident = data.get("action"), data.get("id", "")
            if act == "unguess":
                return {"ok": engine.skip_review.remove(data.get("key", ""))}
            keys = data.get("keys") or []
            if act == "undo":
                return {"ok": engine.auto.undo(keys)}
            if act == "auto" and isinstance(data.get("on"), bool):
                return {"ok": engine.auto.switch(data["on"])}
            if act == "send_all":
                ready = {a["id"] for a in engine.needs_you()["ready"]}
                engine.auto.undo(keys)                      # you clicked: no need to wait
                n = len(engine.auto.schedule([k for k in keys if k in ready], 0, auto=False))
                return {"ok": n > 0, "n": n}
            if act == "answer":
                return engine.answer_need(ident, data.get("answer", ""))
            if act in ("guess", "skip"):
                card = next((c for c in engine.needs_you()["questions"] if c["id"] == ident), None)
                if card is None:
                    return {"ok": False, "error": "This question is no longer open. Reload the page."}
                if act == "guess" and card["confirm"]:
                    return {"ok": False, "error": "This one can't be guessed. Answer it, or dismiss the application."}
                if act == "guess" and not engine.skip_review.add(card["question"]):
                    return {"ok": False}
                return {"ok": all([engine.pending_q.remove(k) for k in card["keys"]])}
            item = next((it for it in engine.review_q.list() if it.get("id") == ident), None)
            if item and act == "dismiss":
                return {"ok": engine.review_q.remove(ident)}
            if item and act == "send":
                return engine.send_held(ident)
            return {"ok": False, "error": "That is no longer on this page. Reload it."}

        def _post(self, data: dict) -> None:
            if self.path == "/api/apply":
                try:
                    queued = engine.enqueue(data.get("keys", []), data.get("submit", "default"))
                    self._json({"queued": queued})
                except Exception as exc:  # noqa: BLE001
                    self._json({"error": str(exc)}, 500)
                return
            if self.path == "/api/answer":
                ok = engine.answer_pending(data.get("question", ""), data.get("answer", ""))
                self._json({"ok": ok})
                return
            if self.path == "/api/job-filter":
                self._json(engine.change_filter(data))
                return
            if self.path == "/api/expand-boards":
                started = engine.start_expand()
                self._json({"started": started, "state": engine.expand_state,
                            "msg": engine.expand_msg})
                return
            if self.path == "/api/retry":
                try:
                    # requeue = the restart script putting jobs back, not you clicking Retry.
                    n = engine.enqueue_urls(data.get("urls", []), data.get("submit", "default"),
                                            manual=bool(data.get("manual", not data.get("requeue"))))
                    self._json({"queued": n})
                except Exception as exc:  # noqa: BLE001
                    self._json({"error": str(exc)}, 500)
                return
            if self.path == "/api/mygreenhouse":
                try:
                    mx = max(1, min(200, int(data.get("max") or 25)))
                except Exception:  # noqa: BLE001
                    mx = 25
                started = engine.start_mygreenhouse(
                    str(data.get("query") or "software engineer").strip() or "software engineer",
                    data.get("submit", "default"),
                    date=str(data.get("date") or "1"),
                    location=str(data.get("location") or "").strip(),
                    max_jobs=mx)
                self._json({"started": started, "state": engine.mygh_state,
                            "msg": engine.mygh_msg})
                return
            if self.path == "/api/learned":
                act = data.get("action")
                match = data.get("match", "")
                if match.startswith("profile:"):
                    store = None                       # edited via /api/profile-answer
                elif match.startswith("choice:"):
                    store = engine.brain.choices
                elif match.startswith("confirm:"):
                    store = engine.brain.confirmed
                elif match.startswith("bank:"):
                    store = engine.answer_bank
                else:
                    store = engine.learned
                if store is None:
                    ok = False
                elif act == "edit":
                    ok = store.update(match, data.get("answer", ""))
                elif act == "delete":
                    ok = store.delete(match)
                else:
                    ok = False
                self._json({"ok": ok, "count": len(engine.learned) + len(engine.answer_bank)})
                return
            if self.path == "/api/profile-answer":
                try:
                    update_answer(cfg.root / "config" / "profile.yaml", cfg.profile,
                                  str(data.get("match") or ""), str(data.get("answer") or ""))
                    engine.profile_qa = _profile_answers(cfg.profile)
                    self._json({"ok": True})
                except (ValueError, OSError) as exc:
                    self._json({"ok": False, "error": str(exc)}, 400)
                return
            if self.path == "/api/needs-you":
                self._json(self._needs_you(data))
                return
            if self.path == "/api/reality/refresh":
                engine.request_reality_refresh()
                self._json({"state": engine.reality_state})
                return
            if self.path == "/api/records":
                kind, act = data.get("kind", ""), data.get("action")
                store = {"interview": engine.interviews, "visa": engine.visa}.get(kind)
                if store is None:
                    self._json({"ok": False}, 400)
                    return
                if act == "add":
                    rec = store.add(data.get("fields") or {})
                    self._json({"ok": rec is not None, "record": rec})
                elif act == "update":
                    self._json({"ok": store.update(data.get("id", ""), data.get("fields") or {})})
                elif act == "delete":
                    self._json({"ok": store.delete(data.get("id", ""))})
                else:
                    self._json({"ok": False}, 400)
                return
            if self.path == "/api/documents":
                kind = data.get("kind", "")
                if kind not in ("resume", "cover_letter"):
                    self._json({"ok": False}, 400)
                    return
                ok = engine.docs.annotate(kind, data.get("filename", ""), data.get("fields") or {})
                self._json({"ok": ok})
                return
            if self.path == "/api/ext/answer_batch":
                if not self._ext_authorized():
                    self._json({"error": "unauthorized"}, 401)
                    return
                company = str(data.get("company") or "").strip()
                job_title = str(data.get("job_title") or "").strip()
                fields = data.get("fields") or []
                # ask_fn=None: an extension request shouldn't block on a live
                # "ask me" prompt (that would hang the whole page's fill behind
                # ONE unanswerable question) — unknowns fall straight through to
                # the guess+pending-queue path instead, same as an unattended
                # CLI run, and show up on the dashboard's "Needs You" page.
                qa = QuestionAnswerer(
                    cfg, engine.llm, engine.learned, engine.pending_q, engine.answer_bank,
                    engine.skip_review, ask_fn=None,
                )
                results = []
                for f in fields[:100]:   # cap: a runaway page can't trigger unbounded LLM calls
                    label = str(f.get("question") or "").strip()
                    if not label:
                        results.append({"answer": "", "confidence": "confident"})
                        continue
                    ftype = str(f.get("field_type") or "text")
                    options = f.get("options") or None
                    guessed = False

                    def _mark_guess(question, note, **_):
                        nonlocal guessed
                        guessed = True
                    qa.flag_guess_cb = _mark_guess
                    try:
                        answer = qa.resolve(label, ftype, options, company, job_title)
                    except Exception as exc:  # noqa: BLE001
                        answer, guessed = "", True
                    results.append({"answer": answer,
                                    "confidence": "guess" if guessed else "confident"})
                self._json({"results": results})
                return
            self.send_error(404)

        def log_message(self, *a):
            pass

    class _Server(http.server.ThreadingHTTPServer):
        # The page auto-polls /api/status; when the browser reloads, closes a
        # tab, or replaces an in-flight fetch, the socket is torn down and the
        # next write raises BrokenPipeError/ConnectionResetError. That's the
        # client hanging up mid-response — nothing actionable, so don't dump a
        # traceback for it. Any other error still goes through the default.
        def handle_error(self, request, client_address):
            if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
                return
            super().handle_error(request, client_address)

    srv = None
    for p in range(port, port + 10):   # auto-fall-back if the port is taken
        try:
            srv = _Server(("127.0.0.1", p), Handler)
            port = p
            break
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            print(f"  ⚠ port {p} is in use — trying {p + 1}…")
    if srv is None:
        print(f"\n❌ Ports {port}–{port + 9} are all busy. Free one with "
              f"`lsof -ti:{port} | xargs kill`, or pass another: `--dashboard 9000`.")
        return
    parallel = (f"{engine.concurrency} at a time" if engine.concurrency > 1
                else "one at a time")
    print(f"\n📊 Control center:  http://127.0.0.1:{port}")
    print(f"    Default mode: {mode}  ·  applies {parallel}  ·  {engine.nboards} boards "
          f"(GH {engine.board_counts['greenhouse']} / Lever {engine.board_counts['lever']} "
          f"/ Ashby {engine.board_counts['ashby']})  ·  Ctrl+C to stop\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 Dashboard stopped.")
    finally:
        srv.server_close()


def _profile_answers(profile: dict) -> list[dict]:
    """Read-only Q&A from profile.yaml (common_answers + custom_answers) — the fixed
    answers you set (sponsorship, country, state, family, etc.). Read-only in the
    Answer Brain table; the Visa Tracker card edits its own via /api/profile-answer."""
    out: list[dict] = []
    common = profile.get("common_answers") or {}
    if isinstance(common, dict):
        for k, v in common.items():
            if str(v).strip():
                out.append({"match": "profile:" + str(k), "source": "profile",
                            "question": str(k).replace("_", " "),
                            "answer": str(v).strip(), "readonly": True})
    custom = profile.get("custom_answers") or []
    if isinstance(custom, list):
        for e in custom:
            if not isinstance(e, dict):
                continue
            ms = e.get("match") or []
            q = "; ".join(str(m) for m in ms) if isinstance(ms, list) else str(ms)
            ans = e.get("answer")
            if isinstance(ans, list):
                ans = " / ".join(str(a) for a in ans)
            ans = str(ans or "").strip()
            if q and ans:
                out.append({"match": custom_id(ms), "source": "profile",
                            "question": q, "answer": ans, "readonly": True})
    return out


def _window_buttons() -> str:
    return "".join(f'<button class="chip win" data-h="{h}" onclick="pickWin(this,{h})">{lbl}</button>'
                   for lbl, h in WINDOWS)


def _ats_toggles() -> str:
    out = '<button class="chip ats on" data-ats="" onclick="pickAts(this)">All</button>'
    return out + "".join(
        f'<button class="chip ats" data-ats="{val}" onclick="pickAts(this)">{lbl}</button>'
        for lbl, val in ATS_SOURCES)


def _sort_options() -> str:
    return "".join(f'<option value="{v}">{lbl}</option>' for lbl, v in SORTS)


def _render_page(*, mode: str, boards: int, gh: int, lever: int, ashby: int, relevance: str,
                  default_submit: bool, windows: str, ats_toggles: str, sort_opts: str) -> str:
    """Fill the __TOKEN__ placeholders in _PAGE_TEMPLATE. Plain string.replace (not
    .format) so the CSS/JS below can use normal single braces without escaping."""
    page = _PAGE_TEMPLATE
    for token, val in (
        ("__MODE__", mode),
        ("__BOARDS__", str(boards)),
        ("__GH__", str(gh)),
        ("__LEVER__", str(lever)),
        ("__ASHBY__", str(ashby)),
        ("__RELEVANCE__", relevance),
        ("__DEFAULT_SUBMIT__", "true" if default_submit else "false"),
        ("__DOT_COLOR__", "var(--warn)" if default_submit else "var(--ok)"),
        ("__WINDOWS__", windows),
        ("__ATS_TOGGLES__", ats_toggles),
        ("__SORT_OPTS__", sort_opts),
    ):
        page = page.replace(token, val)
    return page


_PAGE_TEMPLATE = r"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Autojob — Control Center</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;450;500;600;700;800&display=swap" rel="stylesheet">
<style>
:root{--s1:4px;--s2:8px;--s3:12px;--s4:16px;--s5:20px;--s6:24px;--s8:32px;--s10:40px;--s12:48px;
  --t-xs:12px;--t-sm:13px;--t-base:14px;--t-md:16px;--t-lg:20px;--t-xl:24px;--t-2xl:32px;--t-3xl:40px;
  --r-sm:6px;--r-md:10px;--r-lg:14px;--r-xl:18px;--r-pill:999px;
  --sidebar-w:236px;--sidebar-w-collapsed:64px;--maxw:1560px;
  --font:'Inter',system-ui,-apple-system,sans-serif;--mono:ui-monospace,SFMono-Regular,monospace}
:root[data-theme="light"]{
  --bg:#f6f7f9;--surface:#ffffff;--surface-2:#f9fafb;--sidebar:#ffffff;
  --line:rgba(16,24,40,.09);--line-2:rgba(16,24,40,.16);
  --tx:#0f172a;--tx-2:#334155;--tx-mut:#5c6b7f;--tx-dim:#8593a3;
  --brand:#4f46e5;--brand-2:#6366f1;--brand-bg:rgba(79,70,229,.08);
  --ok:#059669;--ok-bg:rgba(5,150,105,.10);--warn:#d97706;--warn-bg:rgba(217,119,6,.11);
  --bad:#dc2626;--bad-bg:rgba(220,38,38,.09);--info:#2563eb;--info-bg:rgba(37,99,235,.09);
  --prog:#7c3aed;--prog-bg:rgba(124,58,237,.10);--cyan:#0891b2;
  --shadow-sm:0 1px 2px rgba(16,24,40,.05);--shadow:0 1px 3px rgba(16,24,40,.06),0 4px 12px rgba(16,24,40,.05);
  --shadow-lg:0 12px 32px rgba(16,24,40,.12)}
:root[data-theme="dark"]{
  --bg:#0a0c12;--surface:#12151d;--surface-2:#161a24;--sidebar:#0d1017;
  --line:rgba(148,163,184,.11);--line-2:rgba(148,163,184,.20);
  --tx:#eef2f8;--tx-2:#c2ccdb;--tx-mut:#94a3b8;--tx-dim:#6b7688;
  --brand:#818cf8;--brand-2:#a5b4fc;--brand-bg:rgba(129,140,248,.13);
  --ok:#34d399;--ok-bg:rgba(52,211,153,.12);--warn:#fbbf24;--warn-bg:rgba(251,191,36,.12);
  --bad:#f87171;--bad-bg:rgba(248,113,113,.12);--info:#60a5fa;--info-bg:rgba(96,165,250,.12);
  --prog:#a78bfa;--prog-bg:rgba(167,139,250,.13);--cyan:#22d3ee;
  --shadow-sm:0 1px 2px rgba(0,0,0,.4);--shadow:0 2px 8px rgba(0,0,0,.38);--shadow-lg:0 16px 40px rgba(0,0,0,.5)}
*{box-sizing:border-box;margin:0;padding:0}
html,body{background:var(--bg);color:var(--tx);font-family:var(--font);font-size:var(--t-base);
  -webkit-font-smoothing:antialiased;line-height:1.5;min-height:100vh}
.mono,.num{font-variant-numeric:tabular-nums;font-feature-settings:"tnum" 1}
a{color:inherit;text-decoration:none}
button{font-family:inherit;cursor:pointer;border:none;background:none;color:inherit}
:focus-visible{outline:2px solid var(--brand);outline-offset:2px;border-radius:var(--r-sm)}
::-webkit-scrollbar{width:9px;height:9px}::-webkit-scrollbar-thumb{background:var(--line-2);border-radius:9px;border:2px solid transparent;background-clip:padding-box}
@media(prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}

.app{display:grid;grid-template-columns:var(--sidebar-w) 1fr;min-height:100vh;transition:grid-template-columns .2s}
.app.collapsed{grid-template-columns:var(--sidebar-w-collapsed) 1fr}
.sidebar{background:var(--sidebar);border-right:1px solid var(--line);display:flex;flex-direction:column;
  position:sticky;top:0;height:100vh;overflow:hidden}
.brand{display:flex;align-items:center;gap:var(--s3);padding:var(--s5) var(--s5) var(--s4);min-height:64px}
.brand-logo{width:32px;height:32px;border-radius:9px;background:linear-gradient(135deg,var(--brand),var(--prog));
  display:grid;place-items:center;font-weight:800;color:#fff;font-size:13px;flex:none}
.brand-name{font-weight:800;font-size:var(--t-md);letter-spacing:-.02em;white-space:nowrap}
.brand-sub{font-size:11px;color:var(--tx-dim);white-space:nowrap}
.app.collapsed .brand-name,.app.collapsed .brand-sub,.app.collapsed .nav-label,.app.collapsed .nav-group-label,
.app.collapsed .collapse-label{display:none}
.nav{flex:1;overflow-y:auto;padding:var(--s2) var(--s3)}
.nav-group-label{font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.08em;color:var(--tx-dim);
  padding:var(--s4) var(--s3) var(--s2)}
.nav-item{display:flex;align-items:center;gap:var(--s3);padding:9px var(--s3);border-radius:var(--r-md);
  color:var(--tx-mut);font-weight:500;font-size:var(--t-sm);margin-bottom:2px;transition:.12s;white-space:nowrap;width:100%}
.nav-item:hover{background:var(--surface-2);color:var(--tx)}
.nav-item.active{background:var(--brand-bg);color:var(--brand);font-weight:600}
.nav-item .ico{width:18px;text-align:center;flex:none}
.nav-item .badge{margin-left:auto;font-size:10px;font-weight:700;padding:1px 7px;border-radius:var(--r-pill);
  background:var(--surface-2);color:var(--tx-mut)}
.app.collapsed .nav-item{justify-content:center}.app.collapsed .badge{display:none}
.sidebar-foot{padding:var(--s3) var(--s4);border-top:1px solid var(--line)}
.collapse-btn{display:flex;align-items:center;gap:var(--s2);color:var(--tx-dim);font-size:var(--t-xs);width:100%;padding:var(--s2)}
.collapse-btn:hover{color:var(--tx)}

.main{display:flex;flex-direction:column;min-width:0}
.topbar{display:flex;align-items:center;gap:var(--s4);padding:0 var(--s6);height:64px;position:sticky;top:0;z-index:40;
  background:color-mix(in srgb,var(--bg) 82%,transparent);backdrop-filter:blur(14px);border-bottom:1px solid var(--line)}
.page-title{font-size:var(--t-lg);font-weight:800;letter-spacing:-.02em;white-space:nowrap}
.search{display:flex;align-items:center;gap:var(--s2);background:var(--surface);border:1px solid var(--line);
  border-radius:var(--r-md);padding:8px var(--s3);width:min(340px,32vw);color:var(--tx-mut);font-size:var(--t-sm);margin-left:auto;cursor:pointer}
.search:hover{border-color:var(--line-2)}.search .kbd{margin-left:auto;font-size:11px;font-family:var(--mono);
  background:var(--surface-2);border:1px solid var(--line);border-radius:5px;padding:1px 6px}
.tb-btn{width:38px;height:38px;border-radius:var(--r-md);display:grid;place-items:center;color:var(--tx-mut);border:1px solid transparent;flex:none}
.tb-btn:hover{background:var(--surface);border-color:var(--line);color:var(--tx)}
.status-pill{display:inline-flex;align-items:center;gap:7px;font-size:var(--t-xs);font-weight:600;padding:6px 12px;
  border-radius:var(--r-pill);border:1px solid var(--line);white-space:nowrap}
.dot{width:7px;height:7px;border-radius:50%;flex:none}
.dot.pulse{animation:pulse 2s infinite}@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
.misc-note{font-size:var(--t-xs);color:var(--tx-dim);white-space:nowrap}
.content{padding:var(--s6);max-width:var(--maxw);width:100%;margin:0 auto;flex:1}
.view{display:none}.view.active{display:block;animation:fade .25s}
@keyframes fade{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}

.sec-head{display:flex;align-items:baseline;gap:var(--s3);margin:0 0 var(--s4);flex-wrap:wrap}
.sec-title{font-size:var(--t-lg);font-weight:800;letter-spacing:-.02em}
.sec-note{font-size:var(--t-xs);color:var(--tx-dim)}

.bento{display:grid;grid-template-columns:repeat(12,1fr);gap:var(--s4);margin-bottom:var(--s5)}
.card{background:var(--surface);border:1px solid var(--line);border-radius:var(--r-lg);box-shadow:var(--shadow-sm)}
.card-pad{padding:var(--s5)}
.stat{grid-column:span 3;padding:var(--s5);position:relative;overflow:hidden;min-height:112px;display:flex;flex-direction:column}
.stat .label{font-size:var(--t-xs);font-weight:600;color:var(--tx-mut);text-transform:uppercase;letter-spacing:.04em}
.stat .value{font-size:var(--t-3xl);font-weight:800;letter-spacing:-.03em;line-height:1;margin-top:var(--s3)}
.stat .foot{margin-top:auto;padding-top:var(--s3);display:flex;align-items:center;gap:6px;font-size:var(--t-xs);font-weight:600}
.stat .accent{position:absolute;left:0;top:0;bottom:0;width:3px}
.stat .spark{position:absolute;right:var(--s4);bottom:var(--s4);width:70px;height:26px;opacity:.85;pointer-events:none}
@media(max-width:1200px){.stat{grid-column:span 6}}
@media(max-width:680px){.stat{grid-column:span 12}.bento{gap:var(--s3)}}

.badge{display:inline-flex;align-items:center;gap:6px;font-size:11px;font-weight:700;padding:3px 10px;border-radius:var(--r-pill);white-space:nowrap}
.badge.ok{background:var(--ok-bg);color:var(--ok)}.badge.warn{background:var(--warn-bg);color:var(--warn)}
.badge.bad,.badge.err{background:var(--bad-bg);color:var(--bad)}.badge.info{background:var(--info-bg);color:var(--info)}
.badge.prog{background:var(--prog-bg);color:var(--prog)}.badge.muted,.badge.neu{background:var(--surface-2);color:var(--tx-mut)}

.livelist{padding:0}
.live-row{display:flex;align-items:center;gap:var(--s4);padding:14px var(--s5);border-bottom:1px solid var(--line)}
.live-row:last-child{border-bottom:none}
.live-pill{flex:none;min-width:100px;justify-content:center}
.live-pill.applying{animation:pulse 1.8s infinite}
.live-main{flex:1;min-width:0}
.live-heading{font-size:var(--t-sm);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.live-heading b{font-weight:700}
.live-detail{font-size:var(--t-xs);color:var(--tx-mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.live-meta{flex:none;display:flex;flex-direction:column;align-items:flex-end;gap:3px}
.live-src{font-size:11px;font-weight:600;color:var(--tx-dim)}
.live-when{font-size:10.5px;color:var(--tx-dim)}

.review-group{margin-bottom:16px}
.need-group h3{font-size:16px;margin:0 0 10px}.need-group+.need-group{margin-top:26px}
.need-sending{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:14px;border-left:3px solid var(--brand)}
.need-above{border-left:3px solid var(--line-2);padding:2px 0 2px 10px;margin-bottom:10px;overflow-wrap:anywhere}
.review-group summary{cursor:pointer;font-size:var(--t-xs);color:var(--tx-mut);font-weight:600;list-style:revert}
.review-group summary:hover{color:var(--tx)}
.review-apps{display:flex;flex-direction:column;gap:8px;margin-top:10px}
.review-app{display:flex;align-items:center;gap:10px;padding:8px;border:1px solid var(--line);
  border-radius:var(--r-md);background:var(--surface-2)}
.review-app img{width:40px;height:40px;object-fit:cover;object-position:top;border-radius:6px;cursor:pointer;flex:none;
  border:1px solid var(--line)}
.review-app-meta{flex:1;min-width:0;font-size:var(--t-sm);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}

.delta{display:inline-flex;align-items:center;gap:3px;padding:2px 7px;border-radius:var(--r-pill);font-size:11px;font-weight:700}
.delta.up{background:var(--ok-bg);color:var(--ok)}.delta.down{background:var(--bad-bg);color:var(--bad)}.delta.flat{background:var(--surface-2);color:var(--tx-mut)}

.btn{display:inline-flex;align-items:center;gap:var(--s2);font-size:var(--t-sm);font-weight:600;padding:9px 15px;border-radius:var(--r-md);transition:.14s;white-space:nowrap}
.btn-primary{background:var(--brand);color:#fff}.btn-primary:hover{filter:brightness(1.08)}
.btn-soft{background:var(--surface-2);color:var(--tx);border:1px solid var(--line)}.btn-soft:hover{border-color:var(--line-2)}
.btn-sm{padding:6px 11px;font-size:var(--t-xs)}
.btn:disabled{opacity:.45;cursor:default}
.self-start{align-self:flex-start}

.empty{display:flex;flex-direction:column;align-items:center;gap:var(--s3);padding:var(--s10) var(--s6);text-align:center}
.empty-ico{width:48px;height:48px;border-radius:var(--r-xl);background:var(--brand-bg);color:var(--brand);display:grid;place-items:center;font-size:20px}
.empty h3{font-size:var(--t-md);font-weight:700}.empty p{font-size:var(--t-sm);color:var(--tx-mut);max-width:420px}
.emptycell{text-align:center;color:var(--tx-dim);padding:32px}

.cmdk-back{position:fixed;inset:0;background:rgba(0,0,0,.5);backdrop-filter:blur(3px);z-index:100;display:none;align-items:flex-start;justify-content:center;padding-top:14vh}
.cmdk-back.open{display:flex}
.cmdk{width:min(600px,92vw);background:var(--surface);border:1px solid var(--line-2);border-radius:var(--r-lg);box-shadow:var(--shadow-lg);overflow:hidden}
.cmdk input{width:100%;padding:var(--s5);background:none;border:none;color:var(--tx);font-size:var(--t-md);border-bottom:1px solid var(--line);font-family:var(--font)}
.cmdk input:focus{outline:none}
.cmdk-list{max-height:340px;overflow-y:auto;padding:var(--s2)}
.cmdk-item{display:flex;align-items:center;gap:var(--s3);padding:10px var(--s3);border-radius:var(--r-md);font-size:var(--t-sm);color:var(--tx-2)}
.cmdk-item.sel{background:var(--brand-bg);color:var(--brand)}

.toasts{position:fixed;bottom:var(--s6);right:var(--s6);z-index:120;display:flex;flex-direction:column;gap:var(--s2)}
.toast{background:var(--surface);border:1px solid var(--line-2);border-radius:var(--r-md);padding:var(--s3) var(--s4);
  box-shadow:var(--shadow-lg);font-size:var(--t-sm);display:flex;align-items:center;gap:var(--s2);animation:fade .2s}
.grid-2{display:grid;grid-template-columns:1.5fr 1fr;gap:var(--s4)}@media(max-width:900px){.grid-2{grid-template-columns:1fr}}
.reality{display:grid;grid-template-columns:repeat(auto-fit,minmax(100px,1fr));gap:var(--s4)}
.rstat .rlabel{font-size:var(--t-xs);color:var(--tx-mut)}.rstat .rval{font-size:var(--t-xl);font-weight:800;margin-top:2px}
.hide{display:none!important}

.funnel{display:flex;flex-direction:column;gap:10px}
.funnel-row{display:grid;grid-template-columns:110px 1fr 46px;align-items:center;gap:var(--s3)}
.funnel-label{font-size:var(--t-sm);color:var(--tx-2);font-weight:500}
.funnel-track{height:30px;background:var(--surface-2);border-radius:var(--r-sm);overflow:hidden;position:relative}
.funnel-bar{height:100%;border-radius:var(--r-sm);display:flex;align-items:center;padding-left:12px;color:#fff;
  font-weight:700;font-size:var(--t-sm);transition:width .8s cubic-bezier(.2,.7,.2,1);min-width:26px;white-space:nowrap}
.funnel-pct{font-size:var(--t-xs);color:var(--tx-mut);font-weight:600;text-align:right}

.coach-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:var(--s4)}
.coach{padding:var(--s5);display:flex;flex-direction:column;gap:var(--s3);border-left:3px solid var(--brand)}
.coach h4{font-size:var(--t-base);font-weight:700}.coach p{font-size:var(--t-sm);color:var(--tx-mut);flex:1}

.drawer-back{position:fixed;inset:0;background:rgba(0,0,0,.45);backdrop-filter:blur(2px);z-index:90;display:none}
.drawer-back.open{display:block}
.drawer{position:fixed;top:0;right:0;bottom:0;width:min(440px,94vw);background:var(--surface);border-left:1px solid var(--line-2);
  box-shadow:var(--shadow-lg);z-index:91;transform:translateX(100%);transition:transform .25s cubic-bezier(.2,.7,.2,1);overflow-y:auto;padding:var(--s6)}
.drawer.open{transform:none}
.drawer-row{display:flex;justify-content:space-between;gap:var(--s4);padding:12px 0;border-bottom:1px solid var(--line);font-size:var(--t-sm)}
.drawer-row .k{color:var(--tx-mut);flex:none}.drawer-row .v{font-weight:600;text-align:right}

.card table{width:100%;border-collapse:collapse}
table{width:100%;border-collapse:collapse}
table.tbl-fixed{table-layout:fixed;min-width:1080px}   /* narrower: the card scrolls sideways */
/* NOTE: don't set overflow on a <td> — non-visible overflow blockifies a table-cell
   in Chromium (becomes display:block and breaks column widths). Long text wraps
   instead: with nowrap it was drawn over the next column. */
table.tbl-fixed td{overflow-wrap:anywhere}
table.tbl-fixed .badge{white-space:normal}
th,td{padding:11px 13px;text-align:left;border-bottom:1px solid var(--line);font-size:var(--t-sm);vertical-align:top}
th{color:var(--tx-mut);font-size:11px;text-transform:uppercase;letter-spacing:.05em;font-weight:700}
tr:last-child td{border-bottom:none}td.detail{color:var(--tx-mut);max-width:320px}
th.sortable{cursor:pointer;user-select:none}th.sortable:hover{color:var(--tx)}
th .arr{opacity:.6;font-size:10px;margin-left:3px}
tr.approw[onclick]{cursor:pointer}tr.approw[onclick]:hover td{background:var(--surface-2)}
.att{color:var(--tx-dim);font-size:11px;margin-left:5px}
.tag{display:inline-flex;align-items:center;gap:6px;font-size:10.5px;font-weight:700;padding:2px 8px;border-radius:5px;
  background:var(--surface-2);color:var(--tx-mut);text-transform:uppercase;letter-spacing:.03em}

.filterbar{display:flex;flex-wrap:wrap;gap:var(--s2);align-items:center;margin:7px 0}
.flabel{font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--tx-dim);width:74px;flex:none}
.chip{background:var(--surface-2);border:1px solid var(--line);color:var(--tx);padding:7px 13px;
  border-radius:var(--r-pill);cursor:pointer;font-size:var(--t-xs);font-weight:600}
.jf-switch{display:flex;gap:12px;align-items:flex-start;padding:8px 0;cursor:pointer}
.jf-switch input{width:18px;height:18px;margin:2px 0 0;accent-color:var(--brand);flex:none}
.jf-row{display:flex;flex-wrap:wrap;gap:14px;align-items:center;padding:11px 0;border-top:1px solid var(--line);color:var(--tx);font-size:var(--t-sm)}
.jf-row:first-child{border-top:0}.jf-row>div{flex:1 1 220px;min-width:0;overflow-wrap:anywhere}.jf-row .btn{flex:none}
.chip:hover{border-color:var(--line-2)}.chip.on{background:var(--brand);color:#fff;border-color:transparent}
input.in,select.in,.in{padding:8px 12px;background:var(--surface);border:1px solid var(--line);
  border-radius:var(--r-md);color:var(--tx);font-size:var(--t-sm);font-family:var(--font)}
input.in{min-width:180px;flex:1}
select.in{cursor:pointer}
.in:focus{outline:none;border-color:var(--brand)}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:var(--r-md);overflow:hidden}
.seg button{background:var(--surface);border:0;color:var(--tx);padding:8px 13px;cursor:pointer;font-size:var(--t-xs);font-weight:600}
.seg button.on{background:var(--brand);color:#fff}
.spin{display:inline-block;width:11px;height:11px;border:2px solid var(--tx-dim);border-top-color:var(--brand);border-radius:50%;animation:s .7s linear infinite;vertical-align:-1px}
@keyframes s{to{transform:rotate(360deg)}}
.qa-note{color:var(--tx-mut);font-size:var(--t-sm);line-height:1.6}
.chart-legend{display:flex;flex-wrap:wrap;gap:10px;margin-top:10px}
</style></head><body>
<div class=app id=app>
  <aside class=sidebar id=sidebar>
    <div class=brand><div class=brand-logo>AJ</div>
      <div><div class=brand-name>Autojob</div><div class=brand-sub>Control Center</div></div></div>
    <nav class=nav>
      <div class=nav-group-label>Overview</div>
      <button class="nav-item active" data-view=dashboard onclick="showView('dashboard')">
        <span class=ico>&#9673;</span><span class=nav-label>Dashboard</span></button>
      <button class="nav-item" data-view=live onclick="showView('live')">
        <span class=ico>&#9679;</span><span class=nav-label>Live View</span><span class=badge id=nb-live>0</span></button>
      <div class=nav-group-label>Apply</div>
      <button class="nav-item" data-view=find onclick="showView('find')">
        <span class=ico>&#128269;</span><span class=nav-label>Find &amp; Apply</span><span class=badge id=nb-find>0</span></button>
      <button class="nav-item" data-view=mygh onclick="showView('mygh')">
        <span class=ico>&#128274;</span><span class=nav-label>MyGreenhouse</span></button>
      <div class=nav-group-label>Pipeline</div>
      <button class="nav-item" data-view=apps onclick="showView('apps')">
        <span class=ico>&#128203;</span><span class=nav-label>Applications</span><span class=badge id=nb-apps>0</span></button>
      <button class="nav-item" data-view=interviews onclick="showView('interviews')">
        <span class=ico>&#127908;</span><span class=nav-label>Interviews</span><span class=badge id=nb-interviews>0</span></button>
      <button class="nav-item" data-view=needs onclick="showView('needs')">
        <span class=ico>&#128064;</span><span class=nav-label>Needs You</span><span class=badge id=nb-needs>0</span></button>
      <div class=nav-group-label>Assets</div>
      <button class="nav-item" data-view=resumes onclick="showView('resumes')">
        <span class=ico>&#128196;</span><span class=nav-label>Resume Versions</span><span class=badge id=nb-resumes>0</span></button>
      <button class="nav-item" data-view=coverletters onclick="showView('coverletters')">
        <span class=ico>&#128221;</span><span class=nav-label>Cover Letters</span><span class=badge id=nb-coverletters>0</span></button>
      <div class=nav-group-label>Intelligence</div>
      <button class="nav-item" data-view=analytics onclick="showView('analytics')">
        <span class=ico>&#128202;</span><span class=nav-label>Analytics</span></button>
      <button class="nav-item" data-view=answers onclick="showView('answers')">
        <span class=ico>&#128161;</span><span class=nav-label>Answer Brain</span><span class=badge id=nb-answers>0</span></button>
      <button class="nav-item" data-view=visa onclick="showView('visa')">
        <span class=ico>&#9992;</span><span class=nav-label>Visa Tracker</span><span class=badge id=nb-visa>0</span></button>
      <button class="nav-item" data-view=filters onclick="showView('filters')">
        <span class=ico>&#128683;</span><span class=nav-label>Job Filters</span></button>
    </nav>
    <div class=sidebar-foot><button class=collapse-btn onclick=toggleSidebar()>&#8249; <span class=collapse-label>Collapse</span></button></div>
  </aside>

  <div class=main>
    <header class=topbar>
      <div class=page-title id=pagetitle>Dashboard</div>
      <button class=search onclick=openCmdk()><span>Jump to a view…</span><span class=kbd>&#8984;K</span></button>
      <button class=tb-btn id=themebtn onclick=toggleTheme() title="Toggle theme">&#9680;</button>
      <span class=misc-note id=miscpill>__BOARDS__ boards &middot; relevance __RELEVANCE__</span>
      <span class=status-pill><span class="dot pulse" style="background:__DOT_COLOR__"></span><span id=modepill>__MODE__</span></span>
    </header>

    <div id=askbanner class="card card-pad" style="display:none;margin:20px 24px 0;border-left:3px solid var(--warn)">
      <div style="font-weight:700;color:var(--warn)">&#10067; The bot needs your answer to keep going</div>
      <div class=filterbar style="align-items:flex-start;gap:6px;margin-top:8px">
        <div class=qa-note id=askq style="flex:1"></div>
        <button class=chip id=askcopybtn onclick="copyText(this,askCur)" title="Copy question">&#128203; Copy</button>
      </div>
      <div class=filterbar id=askopts style="margin:4px 0 10px;flex-wrap:wrap"></div>
      <div class=filterbar>
        <input class=in id=askinput placeholder="Type the answer…" style="min-width:320px"
          onkeydown="if(event.key=='Enter')sendAnswer()">
        <button class="btn btn-primary" onclick=sendAnswer()>Save &amp; continue</button>
        <span class="sec-note" id=asknote></span>
      </div>
      <div class="sec-note" style="margin-top:8px">Saved answers go to config/learned_answers.json and are reused automatically next time.</div>
    </div>

    <div class=content>

      <div class="view active" id=view-dashboard>
        <div class=sec-head><div class=sec-title>Dashboard</div><div class=sec-note>Executive summary of your application pipeline</div>
          <div class="sec-note" id=poolpill style="margin-left:auto"></div></div>
        <div class=bento id=cards></div>
        <div class=grid-2 style="margin-bottom:20px">
          <div class="card card-pad">
            <div class=sec-title style="font-size:16px;margin-bottom:14px">Application funnel</div>
            <div class=funnel id=funnel></div>
          </div>
          <div class="card card-pad">
            <div class=sec-title style="font-size:16px">Reality check</div>
            <div class="sec-note" style="margin-bottom:12px">inbox-confirmed vs. logged</div>
            <div id=realitybox></div>
          </div>
        </div>
        <div class=sec-head><div class=sec-title style="font-size:16px">Supply engine</div><div class=sec-note>Applyable job pool per source</div></div>
        <div class=bento id=supply style="margin-bottom:20px"></div>
        <div class=sec-head><div class=sec-title style="font-size:16px">AI Coach</div><div class=sec-note>Next best actions from your data</div></div>
        <div class=coach-grid id=coach></div>
      </div>

      <div class=view id=view-live>
        <div class=sec-head><div class=sec-title>Live activity</div><div class=sec-note>The 50 most recent applications queued this session, newest first — see the total badge below for the real count</div>
          <div class="sec-note" style="margin-left:auto;display:flex;align-items:center;gap:6px">
            <span class="dot pulse" style="background:var(--ok)"></span>polling every 3s</div></div>
        <div class=filterbar id=livestats style="margin-bottom:10px"></div>
        <div class=filterbar id=livetabs style="margin-bottom:12px">
          <button class="chip lt on" data-cat="" onclick="pickLiveTab(this)">All</button>
          <button class="chip lt" data-cat="active" onclick="pickLiveTab(this)">In progress</button>
          <button class="chip lt" data-cat="submitted" onclick="pickLiveTab(this)">Submitted</button>
          <button class="chip lt" data-cat="dry_run" onclick="pickLiveTab(this)">Dry run</button>
          <button class="chip lt" data-cat="attention" onclick="pickLiveTab(this)">Needs code</button>
          <button class="chip lt" data-cat="error" onclick="pickLiveTab(this)">Errors</button>
          <button class="chip lt" data-cat="skipped" onclick="pickLiveTab(this)">Skipped</button>
          <input class=in id=liveq placeholder="filter company or role…" oninput=filterLive() style="margin-left:auto;max-width:220px">
        </div>
        <div class="card livelist" id=queueb><div class=emptycell>Nothing queued yet.</div></div>
      </div>

      <div class=view id=view-find>
        <div class=sec-head><div class=sec-title>Find &amp; Apply</div><div class=sec-note id=findnote>Pick a "Posted in" window to load positions you haven't applied to yet.</div></div>
        <div class="card card-pad" style="margin-bottom:16px">
          <div class=filterbar><span class=flabel>Posted in</span>__WINDOWS__</div>
          <div class=filterbar><span class=flabel>Source</span>__ATS_TOGGLES__
            <span class=flabel style="width:auto;margin-left:14px">Sort</span>
            <select class=in id=sort onchange=reload()>__SORT_OPTS__</select></div>
          <div class=filterbar><span class=flabel>Keyword</span>
            <input class=in id=q placeholder="title or company contains…" oninput=debounce()>
            <input class=in id=loc placeholder="location contains… (e.g. Remote, Dallas)" oninput=debounce()>
            <span class=flabel style="width:auto;margin-left:14px">Min score</span>
            <input class=in id=minscore type=number value=0 min=0 max=100 step=5 title="hide matches below this score" style="max-width:64px" oninput=debounce()>
            <button class="btn btn-soft btn-sm" onclick=rescan()>&#8635; Rescan</button></div>
        </div>
        <div class="card card-pad" style="margin-bottom:16px">
          <div class=filterbar>
            <span class=flabel>Submit</span>
            <span class=seg id=submitseg>
              <button data-m=dry onclick="pickSubmit(this)">Dry-run</button>
              <button data-m=submit onclick="pickSubmit(this)">Auto-submit</button>
              <button data-m=default class=on onclick="pickSubmit(this)">Use default</button>
            </span>
            <button class="btn btn-primary" id=applybtn onclick=applySel() disabled>Apply to selected</button>
            <label style="font-size:13px;color:var(--tx-mut)"><input type=checkbox id=all onclick=toggleAll(this)> select all</label>
            <button class=chip id=drybtn onclick=toggleDry() style="margin-left:auto">&#8635; Dry-runs to submit</button>
          </div>
          <div class=filterbar style="margin-top:6px">
            <span class=flabel style="width:auto">Top matches</span>
            <input class=in id=topn type=number value=5 min=1 max=100 title="how many top-scoring matches to apply to" style="max-width:64px">
            <button class="btn btn-primary" id=topbtn onclick=applyTopMatches()>&#9889; Apply to top matches</button>
            <span class="sec-note" style="margin-left:4px">picks the best-scoring, most-recent matches across the current filters &mdash; no manual selection needed</span>
          </div>
        </div>
        <div class=card style="overflow-x:auto">
        <table id=found><thead><tr><th style=width:28px></th><th>Match</th><th>Posted</th><th>Source</th><th>Company</th>
        <th>Position</th><th>Location</th><th></th></tr></thead>
        <tbody id=foundb><tr><td colspan=8 class=emptycell>No window selected.</td></tr></tbody></table>
        </div>
      </div>

      <div class=view id=view-mygh>
        <div class=sec-head><div class=sec-title>MyGreenhouse</div><div class=sec-note>Sign in, search, and queue jobs from your MyGreenhouse account</div></div>
        <div class="card card-pad">
          <div class=filterbar>
            <span class=flabel>Job title</span>
            <input class=in id=myghq value="software engineer" placeholder="job title" style="max-width:200px">
            <span class=flabel style="width:auto;margin-left:14px">Location</span>
            <input class=in id=myghloc placeholder="location (optional)" style="max-width:180px">
            <span class=flabel style="width:auto;margin-left:14px">Max jobs</span>
            <input class=in id=myghmax type=number value=25 min=1 max=200 title="max jobs to queue" style="max-width:70px">
            <button class="btn btn-primary" id=myghbtn onclick=runMygh()>&#128274; Apply from MyGreenhouse</button>
          </div>
          <div class=filterbar style="margin-top:6px">
            <span style="font-size:13px;color:var(--tx-mut)">Date posted</span>
            <span class=seg id=myghdate>
              <button data-d=1 class=on onclick="pickMyghDate(this)">Within 1 day</button>
              <button data-d=5 onclick="pickMyghDate(this)">Within 5 days</button>
              <button data-d=10 onclick="pickMyghDate(this)">Within 10 days</button>
              <button data-d=30 onclick="pickMyghDate(this)">Within 30 days</button>
            </span>
          </div>
          <div class="sec-note" id=myghnote style="margin-top:8px">Signs in to my.greenhouse.io (code via Gmail), searches, and queues US software roles only. Respects the Submit mode on Find &amp; Apply.</div>
        </div>

        <div class=sec-head style="margin-top:16px"><div class=sec-title>MyGreenhouse applications</div>
          <div class=sec-note>Every role fetched &amp; applied from MyGreenhouse &mdash; location, status, source</div>
          <button class="btn btn-soft btn-sm" style="margin-left:auto" id=myghselbtn disabled onclick="submitSelected('myghhistb')">&#9889; Submit selected</button>
          <button class="btn btn-soft btn-sm" onclick="exportCSV('myghhistb','mygreenhouse_applications')">&#8681; Export CSV</button></div>
        <div class=filterbar id=myghhisttabs>
          <button class="chip mht on" data-cat="" onclick="pickMyghHistTab(this)">All</button>
          <button class="chip mht" data-cat="submitted" onclick="pickMyghHistTab(this)">Submitted</button>
          <button class="chip mht" data-cat="attention" onclick="pickMyghHistTab(this)">Needs code</button>
          <button class="chip mht" data-cat="dry_run" onclick="pickMyghHistTab(this)">Dry run</button>
          <button class="chip mht" data-cat="duplicate" onclick="pickMyghHistTab(this)">Duplicate</button>
          <button class="chip mht" data-cat="cooldown" onclick="pickMyghHistTab(this)">Cooldown</button>
          <button class="chip mht" data-cat="skipped" onclick="pickMyghHistTab(this)">Skipped</button>
          <button class="chip mht" data-cat="error" onclick="pickMyghHistTab(this)">Errors</button>
          <input class=in id=myghhistq placeholder="filter text…" oninput=filterMyghHist() style="margin-left:auto;max-width:220px">
        </div>
        <div class=card style="overflow-x:auto">
        <table class=tbl-fixed><thead><tr>
          <th style=width:4%><input type=checkbox onclick="toggleAllRows(this,'myghhistb')" title="Select all"></th>
          <th style=width:7%>When</th><th style=width:11%>Company</th><th style=width:18%>Position</th>
          <th style=width:12%>Location</th><th style=width:12%>Status</th><th style=width:6%>Tries</th>
          <th style=width:17%>Detail</th><th style=width:13%></th></tr></thead>
        <tbody id=myghhistb><tr><td colspan=9 class=emptycell>No MyGreenhouse applications yet.</td></tr></tbody></table>
        </div>
      </div>

      <div class=view id=view-apps>
        <div class=sec-head><div class=sec-title>Applications</div><div class=sec-note>Every application logged so far &mdash; click a row for details, &#8635; retry anything that wasn't submitted</div>
          <button class="btn btn-soft btn-sm" style="margin-left:auto" id=histselbtn disabled onclick="submitSelected('histb')">&#9889; Submit selected</button>
          <button class="btn btn-soft btn-sm" onclick=exportCSV()>&#8681; Export CSV</button></div>
        <div class=filterbar id=histtabs>
          <button class="chip ht on" data-cat="" onclick="pickHistTab(this)">All</button>
          <button class="chip ht" data-cat="submitted" onclick="pickHistTab(this)">Submitted</button>
          <button class="chip ht" data-cat="error" onclick="pickHistTab(this)">Errors</button>
          <button class="chip ht" data-cat="skipped" onclick="pickHistTab(this)">Skipped</button>
          <button class="chip ht" data-cat="duplicate" onclick="pickHistTab(this)">Duplicate</button>
          <button class="chip ht" data-cat="cooldown" onclick="pickHistTab(this)">Cooldown</button>
          <button class="chip ht" data-cat="attention" onclick="pickHistTab(this)">Needs code</button>
          <button class="chip ht" data-cat="dry_run" onclick="pickHistTab(this)">Dry run</button>
          <input class=in id=histq placeholder="filter text…" oninput=filterHist() style="margin-left:auto;max-width:220px">
        </div>
        <div class=card style="overflow-x:auto">
        <table class=tbl-fixed><thead><tr>
          <th style=width:4%><input type=checkbox onclick="toggleAllRows(this,'histb')" title="Select all"></th>
          <th class=sortable onclick="sortApps(1,this)" style=width:7%>When<span class=arr></span></th>
          <th class=sortable onclick="sortApps(2,this)" style=width:11%>Company<span class=arr></span></th>
          <th class=sortable onclick="sortApps(3,this)" style=width:18%>Position<span class=arr></span></th>
          <th class=sortable onclick="sortApps(4,this)" style=width:12%>Status<span class=arr></span></th>
          <th style=width:11%>Source</th><th style=width:6%>Tries</th>
          <th style=width:18%>Detail</th><th style=width:13%></th></tr></thead>
        <tbody id=histb></tbody></table>
        </div>
      </div>

      <div class=view id=view-interviews>
        <div class=sec-head><div class=sec-title>Interviews</div><div class=sec-note>Manual &mdash; not auto-tracked</div>
          <button class="btn btn-primary btn-sm" style="margin-left:auto" onclick="openInterviewForm()">+ Add interview</button></div>
        <div class="card card-pad" id=interviewForm style="display:none;margin-bottom:16px">
          <input type=hidden id=iv-id>
          <div class=filterbar>
            <input class=in id=iv-company placeholder="Company">
            <input class=in id=iv-title placeholder="Position">
            <select class=in id=iv-stage>
              <option value=phone_screen>Phone screen</option><option value=technical>Technical</option>
              <option value=onsite>Onsite</option><option value=final>Final</option></select>
            <input class=in id=iv-date type=date style="max-width:170px">
            <select class=in id=iv-outcome>
              <option value=upcoming>Upcoming</option><option value=passed>Passed</option>
              <option value=rejected>Rejected</option><option value=offer>Offer</option><option value=withdrawn>Withdrawn</option></select>
          </div>
          <div class=filterbar><input class=in id=iv-notes placeholder="Notes" style="flex:1">
            <button class="btn btn-primary btn-sm" onclick=saveInterview()>Save</button>
            <button class="btn btn-soft btn-sm" onclick=closeInterviewForm()>Cancel</button></div>
        </div>
        <div class="sec-note" id=interviewsNote style="display:none;margin-bottom:10px">
          This bot submits applications — it doesn't yet track interview stages. Applications awaiting a
          confirmation code appear below as your closest live signal; log real interviews manually when they come in.
        </div>
        <div class=card style="overflow-x:auto">
        <table class=tbl-fixed><thead><tr><th style=width:16%>Company</th><th style=width:22%>Position</th>
          <th style=width:13%>Stage</th><th style=width:11%>Date</th><th style=width:11%>Outcome</th>
          <th style=width:16%>Notes</th><th style=width:11%></th></tr></thead>
        <tbody id=interviewsb><tr><td colspan=7 class=emptycell>No interviews logged yet.</td></tr></tbody></table>
        </div>
      </div>

      <div class=view id=view-needs>
        <div class=sec-head><div class=sec-title>Needs You</div><div class=sec-note>Questions of one application are together. It is sent only after you answered the last of them.</div></div>
        <div class=filterbar style="margin-bottom:14px">
          <span class=seg id=needstabs><button data-t=questions class=on onclick="needsTab('questions')">Questions</button><button data-t=ready onclick="needsTab('ready')">Ready to send</button></span>
          <input class=in id=needsq placeholder="filter question or company…" oninput=filterNeeds() style="max-width:280px">
          <label class=sec-note style="display:flex;gap:6px;align-items:center;cursor:pointer"><input type=checkbox id=autosend
            onchange="setAutoSend(this)"> Send automatically after my last answer</label>
        </div>
        <div id=sending role=status></div>
        <div id=needsList></div>
        <div id=readyList hidden></div>
        <div id=alwaysList style="margin-top:18px"></div>
        <div class=sec-head style="margin-top:18px"><div class=sec-title>Saved this session</div><div class=sec-note>Answers you just saved, most recent first &mdash; resets when the dashboard restarts</div></div>
        <div id=sessionLog></div>
      </div>

      <div class=view id=view-resumes>
        <div class=sec-head><div class=sec-title>Resume Versions</div><div class=sec-note>Scanned from your repo &mdash; tag, annotate, or mark the one you're using</div></div>
        <div class=coach-grid id=resumesb></div>
      </div>

      <div class=view id=view-coverletters>
        <div class=sec-head><div class=sec-title>Cover Letters</div><div class=sec-note>Scanned from your repo &mdash; tag, annotate, or mark the one you're using</div></div>
        <div class=coach-grid id=coverlettersb></div>
      </div>

      <div class=view id=view-analytics>
        <div class=sec-head><div class=sec-title>Analytics</div><div class=sec-note>Application activity over time</div></div>
        <div class=bento id=analyticsKpi style="margin-bottom:16px"></div>
        <div class="card card-pad" style="margin-bottom:16px">
          <div class=sec-title style="font-size:15px;margin-bottom:10px">Applications per day &mdash; last 30 days</div>
          <div id=chartTimeline></div>
        </div>
        <div class=grid-2>
          <div class="card card-pad"><div class=sec-title style="font-size:15px;margin-bottom:10px">By portal <span class="sec-note" style="font-size:11px">(all-time)</span></div><div id=chartPortal></div></div>
          <div class="card card-pad"><div class=sec-title style="font-size:15px;margin-bottom:10px">Outcome split <span class="sec-note" style="font-size:11px">(all-time)</span></div><div id=chartDonut></div></div>
        </div>
      </div>

      <div class=view id=view-answers>
        <div class=sec-head><div class=sec-title>Answer Brain</div><div class=sec-note id=learnedcount></div></div>
        <div class="bento" id=answerstats style="margin-bottom:16px"></div>
        <div class="card card-pad" id=coverageCard style="margin-bottom:16px;display:none">
          <div class=sec-head style="margin-bottom:10px"><div class=sec-title style="font-size:15px">Coverage</div>
            <div class="sec-note" id=coveragePct style="margin-left:auto"></div></div>
          <div class=funnel-track style="height:14px">
            <div class=funnel-bar id=coverageBar style="width:0%;background:var(--brand)"></div></div>
          <div class="sec-note" id=coverageNote style="margin-top:10px"></div>
        </div>
        <div class="card card-pad" style="margin-bottom:16px">
          <div class=qa-note><b>Every question you've answered</b>, in one place &mdash;
            <span style="color:var(--ok)">Bank</span> (your reviewed answers &middot; answer_bank.yaml),
            <span style="color:var(--info)">Saved</span> (learned while applying),
            <span style="color:var(--info)">Form choice</span> (your pick where a form offers its own list), and
            <span style="color:var(--warn)">Profile</span> (fixed answers like sponsorship/country/state &middot; read-only).
            Edit the wording or delete a bad one; reused automatically on similar future questions.</div>
          <div class=filterbar style="margin-top:10px">
            <input class=in id=learnedq placeholder="search saved questions / answers…" oninput=renderLearned()>
            <button class="btn btn-soft btn-sm" onclick=loadLearned()>&#8635; Load saved answers</button>
          </div>
        </div>
        <div class=card style="overflow-x:auto">
        <table><thead><tr><th style=width:34%>Question</th><th>Answer (editable)</th><th></th></tr></thead>
        <tbody id=learnedb><tr><td colspan=3 class=emptycell>Click "Load saved answers" to view and edit them.</td></tr></tbody></table>
        </div>
      </div>

      <div class=view id=view-filters>
        <div class=sec-head><div class=sec-title>Job Filters</div>
          <div class=sec-note>Skips jobs that need a clearance, US citizenship or &ldquo;U.S. person&rdquo; status</div></div>
        <div class="card card-pad" id=jfdamaged role=alert style="display:none;margin-bottom:16px;border-left:3px solid var(--warn)">
          <b>The settings file is damaged.</b> Your last saved settings are still used, but changes can't be saved until
          config/job_filter.json is repaired or deleted. Deleting it resets this page.</div>
        <div class="card card-pad" style="margin-bottom:16px">
          <label class=jf-switch><input type=checkbox id=jfon onchange="setFilter('on',this)">
            <span><b>Skip these jobs</b><br><span class=sec-note>Off: nothing on this page is used and every job is applied to.</span></span></label>
          <label class=jf-switch><input type=checkbox id=jfread onchange="setFilter('read',this)">
            <span><b>Read each job post before applying</b><br><span class=sec-note>Skips it only when the post clearly requires one of them.
              &ldquo;Clearance is a plus&rdquo; still goes through.</span></span></label>
        </div>
        <div class="card card-pad" style="margin-bottom:16px">
          <div class=sec-title style="font-size:15px;margin-bottom:4px">Blocked companies <span class=badge id=jfcount></span></div>
          <div class=sec-note style="margin-bottom:10px">Never applied to by the bot. A job you start yourself (a pasted link, Retry, Apply anyway) always goes through.</div>
          <div class=filterbar>
            <input class=in id=jfadd list=jfknown maxlength=80 placeholder="Company to block" aria-label="Company to block"
              onkeydown="if(event.key==='Enter')blockCompany()">
            <datalist id=jfknown></datalist>
            <button class="btn btn-primary btn-sm" onclick=blockCompany()>Block</button>
            <input class=in id=jfq placeholder="Find in the list&hellip;" aria-label="Find in the list" style="margin-left:auto" oninput=renderCompanies()>
          </div>
          <div class=filterbar id=jfcompanies></div>
        </div>
        <div class="card card-pad">
          <div class=sec-title style="font-size:15px;margin-bottom:10px">Skipped jobs <span class=badge id=jfskipcount></span></div>
          <div id=jfskipped class=sec-note>Loading&hellip;</div>
        </div>
      </div>

      <div class=view id=view-visa>
        <div class=sec-head><div class=sec-title>Visa Tracker</div><div class=sec-note>Sponsorship &amp; immigration timeline</div>
          <button class="btn btn-primary btn-sm" style="margin-left:auto" onclick="openVisaForm()">+ Add milestone</button></div>
        <div class="card card-pad" style="margin-bottom:16px">
          <div class=filterbar style="margin-bottom:6px">
            <div class=sec-title style="font-size:15px">Your profile answers</div>
            <span class=badge id=sponsorBadge style="margin-left:auto;display:none"></span>
          </div>
          <div id=visaProfile class=qa-note>Loading…</div>
        </div>
        <div class="card card-pad" id=visaForm style="display:none;margin-bottom:16px">
          <input type=hidden id=vz-id>
          <div class=filterbar>
            <input class=in id=vz-label placeholder="Milestone (e.g. permit renewal)">
            <input class=in id=vz-date type=date style="max-width:170px">
            <select class=in id=vz-status><option value=upcoming>Upcoming</option><option value=done>Done</option></select>
          </div>
          <div class=filterbar><input class=in id=vz-notes placeholder="Notes" style="flex:1">
            <button class="btn btn-primary btn-sm" onclick=saveVisa()>Save</button>
            <button class="btn btn-soft btn-sm" onclick=closeVisaForm()>Cancel</button></div>
        </div>
        <div class=card style="overflow-x:auto">
        <table class=tbl-fixed><thead><tr><th style=width:30%>Milestone</th><th style=width:16%>Date</th>
          <th style=width:14%>Status</th><th style=width:29%>Notes</th><th style=width:11%></th></tr></thead>
        <tbody id=visab><tr><td colspan=5 class=emptycell>No timeline entries yet.</td></tr></tbody></table>
        </div>
      </div>

    </div>
  </div>
</div>

<div class=drawer-back id=drawerback onclick=closeDrawer()></div>
<div class=drawer id=drawer>
  <button class=tb-btn style="margin-left:auto;display:flex" onclick=closeDrawer()>&#10005;</button>
  <h3 id=drawerTitle style="font-size:18px;font-weight:800;margin:12px 0 6px"></h3>
  <div id=drawerBody></div>
</div>

<div class=cmdk-back id=cmdkback onclick="if(event.target===this)closeCmdk()">
  <div class=cmdk>
    <input id=cmdkinput placeholder="Jump to a view…" oninput=filterCmdk() onkeydown=cmdkKey(event)>
    <div class=cmdk-list id=cmdklist></div>
  </div>
</div>

<div class=toasts id=toasts></div>

<script>
const DEFAULT_SUBMIT=__DEFAULT_SUBMIT__;
const BOARD_COUNTS={greenhouse:__GH__,lever:__LEVER__,ashby:__ASHBY__};
let curH=null, curAts="", submitMode="default", deb=null, onlyDry=false;
// Text for HTML or a quoted attribute. NOT for a string inside onclick="f('…')":
// put the value in data-id and pass this.dataset.id.
function esc(s){return String(s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function webUrl(u){return /^https?:\/\//i.test(u||'');}
// Plain character truncation, not CSS line-clamp — overflow anywhere inside a
// table.tbl-fixed cell (even nested on a child div) blockifies the whole row in
// Chromium and breaks the fixed column widths. See dashboard.py's _truncate().
function trunc(s,n){s=s||'';return s.length<=n?s:s.slice(0,n-1).trimEnd()+'…';}
async function copyText(btn,text){
  if(!text)return;
  try{await navigator.clipboard.writeText(text);}catch(e){
    const ta=document.createElement('textarea');ta.value=text;ta.style.position='fixed';ta.style.opacity='0';
    document.body.appendChild(ta);ta.select();try{document.execCommand('copy');}catch(e2){}document.body.removeChild(ta);
  }
  const orig=btn.textContent;btn.textContent='✓ Copied';setTimeout(()=>{btn.textContent=orig;},1000);
}
function emptyState(title,body,icon){
  return '<div class=empty><div class=empty-ico>'+(icon||'✓')+'</div><h3>'+esc(title)+'</h3><p>'+esc(body)+'</p></div>';
}

/* ---------------- theme + sidebar ---------------- */
function applyTheme(t){
  document.documentElement.setAttribute('data-theme',t);
  const b=document.getElementById('themebtn');if(b)b.textContent=t==='dark'?'☽':'☀';
  localStorage.setItem('theme',t);
}
function toggleTheme(){applyTheme(document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark');}
function toggleSidebar(){
  const app=document.getElementById('app');
  app.classList.toggle('collapsed');
  localStorage.setItem('sidebarCollapsed', app.classList.contains('collapsed')?'1':'0');
}
(function(){
  applyTheme(localStorage.getItem('theme')||'dark');
  if(localStorage.getItem('sidebarCollapsed')==='1')document.getElementById('app').classList.add('collapsed');
})();

/* ---------------- toasts ---------------- */
// POST a change; false (after saying so) if the server did not save it.
async function saveTo(path,body){
  let d={};
  try{d=await(await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();}catch(e){}
  if(d.ok!==true)toast(d.error||'NOT saved. The file may be damaged: see the dashboard log.');
  return d.ok===true&&d;
}
function toast(msg){
  const c=document.getElementById('toasts');
  const t=document.createElement('div');t.className='toast';t.textContent=msg;
  c.appendChild(t);setTimeout(()=>{t.remove();},3000);
}

/* ---------------- view switching ---------------- */
const VIEWS=[
  {id:'dashboard',label:'Dashboard'},{id:'live',label:'Live View'},
  {id:'find',label:'Find & Apply'},{id:'mygh',label:'MyGreenhouse'},
  {id:'apps',label:'Applications'},{id:'interviews',label:'Interviews'},{id:'needs',label:'Needs You'},
  {id:'resumes',label:'Resume Versions'},{id:'coverletters',label:'Cover Letters'},
  {id:'analytics',label:'Analytics'},{id:'answers',label:'Answer Brain'},{id:'visa',label:'Visa Tracker'},
  {id:'filters',label:'Job Filters'}];
let analyticsCache=null;
function showView(id){
  if(id==='blockers'||id==='review')id='needs';      // pages this one replaced
  document.querySelectorAll('.view').forEach(v=>v.classList.remove('active'));
  const v=document.getElementById('view-'+id);if(v)v.classList.add('active');
  document.querySelectorAll('.nav-item').forEach(n=>n.classList.toggle('active',n.dataset.view===id));
  const meta=VIEWS.find(x=>x.id===id);
  document.getElementById('pagetitle').textContent=meta?meta.label:id;
  localStorage.setItem('view',id);
  if(id==='answers'&&!learnedItems.length)loadLearned();
  if(id==='needs')loadNeeds();
  if(id==='interviews')loadInterviews();
  if(id==='visa'){loadVisa();loadVisaProfile();}
  if(id==='filters')loadFilters();
  if(id==='resumes')loadDocuments('resume');
  if(id==='coverletters')loadDocuments('cover_letter');
  if(id==='analytics'||id==='dashboard')loadAnalytics();
  closeDrawer();
}

/* ---------------- command palette ---------------- */
let cmdkSel=0, cmdkItems=[];
function openCmdk(){
  document.getElementById('cmdkback').classList.add('open');
  const inp=document.getElementById('cmdkinput');inp.value='';renderCmdk(VIEWS);inp.focus();
}
function closeCmdk(){document.getElementById('cmdkback').classList.remove('open');}
function renderCmdk(items){
  cmdkItems=items;cmdkSel=0;
  document.getElementById('cmdklist').innerHTML=items.length?items.map((it,i)=>
    '<div class="cmdk-item'+(i===0?' sel':'')+'" onclick="jumpCmdk('+i+')">'+esc(it.label)+'</div>').join('')
    :'<div class=cmdk-item>No matches</div>';
}
function filterCmdk(){
  const q=document.getElementById('cmdkinput').value.toLowerCase();
  renderCmdk(VIEWS.filter(v=>v.label.toLowerCase().includes(q)));
}
function jumpCmdk(i){const it=cmdkItems[i];if(it){showView(it.id);closeCmdk();}}
function cmdkKey(e){
  if(e.key==='Escape'){closeCmdk();return;}
  if(e.key==='ArrowDown'){cmdkSel=Math.min(cmdkSel+1,cmdkItems.length-1);updateCmdkSel();e.preventDefault();}
  else if(e.key==='ArrowUp'){cmdkSel=Math.max(cmdkSel-1,0);updateCmdkSel();e.preventDefault();}
  else if(e.key==='Enter'){jumpCmdk(cmdkSel);}
}
function updateCmdkSel(){document.querySelectorAll('.cmdk-item').forEach((el,i)=>el.classList.toggle('sel',i===cmdkSel));}
document.addEventListener('keydown',e=>{
  const tag=(e.target.tagName||'').toLowerCase();
  const typing=tag==='input'||tag==='textarea';
  if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='k'){e.preventDefault();openCmdk();return;}
  if(e.key==='Escape'){closeCmdk();closeDrawer();return;}
  if(e.key==='['&&!typing){toggleSidebar();}
});

/* ---------------- drawer ---------------- */
function drow(k,v){return '<div class=drawer-row><span class=k>'+k+'</span><span class=v>'+v+'</span></div>';}
function openDrawer(tr){
  const cls=BCLS[tr.dataset.status]||(tr.dataset.status&&tr.dataset.status.indexOf('skip')==0?'muted':'info');
  document.getElementById('drawerTitle').textContent=(tr.dataset.companyDisplay||tr.dataset.company||'')+' — '+(tr.dataset.title||'');
  let when=tr.dataset.ts||'';
  try{when=new Date(tr.dataset.ts.replace(' ','T')+'Z').toLocaleString();}catch(e){}
  let body='';
  body+=drow('Status','<span class="badge '+cls+'">'+esc(tr.dataset.statusLabel||tr.dataset.status)+'</span>');
  body+=drow('When',esc(when));
  body+=drow('Attempts',esc(tr.dataset.att||'1'));
  body+=drow('Detail','<span style="white-space:pre-wrap;text-align:left">'+esc(tr.dataset.detail||'—')+'</span>');
  const url=tr.dataset.url;
  if(webUrl(url))body+=drow('Posting','<a href="'+esc(url)+'" target=_blank onclick="event.stopPropagation()">Open &#8599;</a>');
  const shotM=(tr.dataset.detail||'').match(/shot=(\S+\.png)/);
  const shot=shotM?shotM[1]:null;
  const noteId='drawernote-'+Math.random().toString(36).slice(2);
  const imgId='drawershot-'+Math.random().toString(36).slice(2);
  if(shot){
    body+='<div id="'+noteId+'"></div>';
    body+='<a href="/api/shot?f='+encodeURIComponent(shot)+'" target=_blank onclick="event.stopPropagation()">'
      +'<img id="'+imgId+'" src="/api/shot?f='+encodeURIComponent(shot)+'" '
      +'style="width:100%;border:1px solid var(--line-2);border-radius:8px;margin-top:12px" '
      +'onerror="this.parentElement.style.display=\'none\'"></a>';
  }
  const retryable=url&&tr.dataset.status!=='submitted';  // "submitted_unconfirmed" stays retryable — see CONFIRMED_SUCCESS
  if(retryable)body+='<button class="btn btn-primary" style="margin-top:16px;width:100%;justify-content:center" '
    +'onclick="retryFromDrawer(this)" data-url="'+esc(url)+'">&#8635; Re-apply</button>';
  document.getElementById('drawerBody').innerHTML=body;
  document.getElementById('drawerback').classList.add('open');
  document.getElementById('drawer').classList.add('open');
  if(shot)fetch('/api/shot-note?f='+encodeURIComponent(shot)).then(r=>r.json()).then(d=>{
    if(!d.note)return;
    const el=document.getElementById(noteId);if(!el)return;
    el.innerHTML='<div class="drawer-row" style="display:block"><span class=k>What was guessed</span>'
      +'<pre style="white-space:pre-wrap;font:inherit;color:var(--warn,#c77);margin:6px 0 0;text-align:left">'
      +esc(d.note)+'</pre></div>';
  }).catch(()=>{});
}
function closeDrawer(){
  document.getElementById('drawerback').classList.remove('open');
  document.getElementById('drawer').classList.remove('open');
}
async function retryFromDrawer(btn){
  const url=btn.dataset.url;if(!url)return;
  const real=(submitMode=='submit'||(submitMode=='default'&&DEFAULT_SUBMIT));
  if(!confirm('Re-apply to this job?'+(real?' This SUBMITS a real application.':' (dry-run — fills only)')))return;
  closeDrawer();
  let n=0;
  try{n=(await(await fetch('/api/retry',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({urls:[url],submit:submitMode})})).json()).queued;}catch(e){}
  toast(n?'Retry queued':'Not queued: already in the queue, or not a job the bot knows');
  setTimeout(poll,600);
}

/* ---------------- find & apply ---------------- */
function pickWin(btn,h){document.querySelectorAll('.win').forEach(b=>b.classList.remove('on'));btn.classList.add('on');curH=h;reload();}
function selectWin(label){const b=[...document.querySelectorAll('.win')].find(x=>x.textContent.trim()===label);if(b)pickWin(b,parseFloat(b.dataset.h));}
function pickAts(btn){document.querySelectorAll('.ats').forEach(b=>b.classList.remove('on'));btn.classList.add('on');curAts=btn.dataset.ats;reload();}
function pickSubmit(btn){document.querySelectorAll('#submitseg button').forEach(b=>b.classList.remove('on'));btn.classList.add('on');submitMode=btn.dataset.m;}
function debounce(){clearTimeout(deb);deb=setTimeout(reload,400);}
function rescan(){toast('Rescanning boards…');reload(true);}
function params(refresh){
  const p=new URLSearchParams();p.set('hours',onlyDry?1e9:curH);p.set('ats',curAts);
  p.set('q',document.getElementById('q').value);p.set('loc',document.getElementById('loc').value);
  p.set('sort',document.getElementById('sort').value);if(refresh)p.set('refresh','1');
  p.set('minscore',document.getElementById('minscore').value||'0');
  if(onlyDry)p.set('dry','1');return p.toString();}
function toggleDry(){onlyDry=!onlyDry;const b=document.getElementById('drybtn');b.classList.toggle('on',onlyDry);
  if(onlyDry&&curH==null)curH=1e9;reload();}
let lastByAts={greenhouse:0,lever:0,ashby:0,other:0}, lastFindCount=0;
async function reload(refresh){
  if(curH==null){selectWin('All');return;}
  const note=document.getElementById('findnote');note.innerHTML='<span class=spin></span> scanning…';
  let d;try{d=await (await fetch('/api/discover?'+params(refresh))).json();}catch(e){note.textContent='Error';return;}
  if(d.error){note.textContent='Error: '+d.error;return;}
  if(d.warming){
    note.innerHTML='<span class=spin></span> Warming up — scanning '+d.boards+' boards (first load, ~30s)…';
    document.getElementById('foundb').innerHTML='<tr><td colspan=8 class=emptycell>Scanning '+d.boards+' boards…</td></tr>';
    clearTimeout(window._warm);window._warm=setTimeout(()=>reload(),4000);return;}
  document.getElementById('drybtn').textContent='⟳ Dry-runs to submit ('+(d.dry_count||0)+')';
  setBadge('nb-find', d.count);
  if(!onlyDry){lastByAts=d.by_ats||lastByAts;lastFindCount=d.count||0;renderDashboard();}
  let msg=onlyDry
    ? (d.count+" dry-run(s) ready to submit — select them, choose Auto-submit, then Apply")
    : (d.count+" position(s) you haven't applied to · GH "+d.by_ats.greenhouse+" · Lever "+d.by_ats.lever+" · Ashby "+d.by_ats.ashby+" · scanned "+d.scanned_at);
  if(d.older&&!onlyDry)msg+=" · "+d.older+" outside this window";
  if(d.shown!=null&&d.shown<d.count)msg+=" · showing top "+d.shown+" best-match — narrow the window or add a keyword to see the rest";
  note.textContent=msg;
  const b=document.getElementById('foundb');
  if(!d.jobs.length){b.innerHTML='<tr><td colspan=8 class=emptycell>No matching positions in this window.'
    +(d.older?' '+d.older+' exist outside it — widen the window or choose "All".':'')+'</td></tr>';}
  else b.innerHTML=d.jobs.map(j=>{
    const inflight=(j.state=='queued'||j.state=='applying');
    const dis=inflight?'disabled':'';
    let tag='';
    if(j.state) tag=' <span class="sec-note">('+esc(j.state)+')</span>';
    else if(j.prev) tag=' <span class="badge warn" style="font-size:10px">'+esc(j.prev=='dry_run'?'dry-run':j.prev)+'</span>';
    const sc=j.score||0, scc=sc>=50?'ok':(sc>=30?'warn':'muted');
    return '<tr><td><input type=checkbox class=jc value="'+esc(j.key)+'" '+dis+'></td>'
      +'<td><span class="badge '+scc+'">'+sc+'</span></td>'
      +'<td>'+esc(j.age)+'</td><td><span class=tag>'+esc(j.ats)+'</span></td>'
      +'<td>'+esc(j.company)+'</td><td>'+esc(trunc(j.title,60))+tag+'</td>'
      +'<td>'+esc(trunc(j.location,40))+'</td>'
      +'<td>'+(webUrl(j.url)?'<a href="'+esc(j.url)+'" target=_blank>&#8599;</a>':'')+'</td></tr>';}).join('');
  document.getElementById('all').checked=false;syncBtn();}
function toggleAll(c){document.querySelectorAll('.jc:not([disabled])').forEach(x=>x.checked=c.checked);syncBtn();}
document.addEventListener('change',e=>{if(e.target.classList.contains('jc'))syncBtn();});
function syncBtn(){const n=document.querySelectorAll('.jc:checked').length;const b=document.getElementById('applybtn');
  b.disabled=!n;b.textContent=n?('Apply to '+n+' selected'):'Apply to selected';}
async function applySel(){
  const keys=[...document.querySelectorAll('.jc:checked')].map(x=>x.value);if(!keys.length)return;
  let m=submitMode;
  if(m=='submit'||(m=='default'&&DEFAULT_SUBMIT)){
    if(!confirm('This will SUBMIT '+keys.length+' real application(s). Continue?'))return;}
  document.getElementById('applybtn').disabled=true;
  const r=await fetch('/api/apply',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({keys,submit:m})});
  try{const j=await r.json();toast('Queued '+(j.queued||0)+' application(s)');}catch(e){}
  setTimeout(()=>reload(),900);poll();}
async function applyTopMatches(){
  const topn=Math.max(1,parseInt(document.getElementById('topn').value)||5);
  const p=new URLSearchParams();p.set('hours',curH==null?1e9:curH);p.set('ats',curAts);
  p.set('q',document.getElementById('q').value);p.set('loc',document.getElementById('loc').value);
  p.set('sort','match');p.set('minscore',document.getElementById('minscore').value||'0');
  const btn=document.getElementById('topbtn');btn.disabled=true;
  let d;try{d=await (await fetch('/api/discover?'+p.toString())).json();}
  catch(e){toast('Error scanning');btn.disabled=false;return;}
  if(d.error){toast('Error: '+d.error);btn.disabled=false;return;}
  const keys=(d.jobs||[]).filter(j=>j.state!=='queued'&&j.state!=='applying').slice(0,topn).map(j=>j.key);
  if(!keys.length){toast('No matches to apply to — widen the window or lower Min score');btn.disabled=false;return;}
  let m=submitMode;
  if(m=='submit'||(m=='default'&&DEFAULT_SUBMIT)){
    if(!confirm('This will SUBMIT '+keys.length+' real application(s) to your top-scoring matches. Continue?')){btn.disabled=false;return;}}
  const r=await fetch('/api/apply',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({keys,submit:m})});
  try{const j=await r.json();toast('Queued '+(j.queued||0)+' top-match application(s)');}catch(e){}
  btn.disabled=false;
  setTimeout(()=>reload(),900);poll();}

/* ---------------- applications / history ---------------- */
let histCat="";
const HCAT={submitted:s=>s=='submitted'||s=='submitted_unconfirmed',error:s=>s=='error',
  skipped:s=>s.indexOf('skip')==0&&s!=='skipped_duplicate'&&s!=='skipped_cooldown',
  duplicate:s=>s=='skipped_duplicate',cooldown:s=>s=='skipped_cooldown',
  attention:s=>['verify_needed','verify_timeout','captcha_blocked'].includes(s),
  dry_run:s=>s=='dry_run'};
function pickHistTab(btn){document.querySelectorAll('.ht').forEach(b=>b.classList.remove('on'));btn.classList.add('on');histCat=btn.dataset.cat;filterHist();}
function filterHist(){const q=document.getElementById('histq').value.toLowerCase();
  document.querySelectorAll('#histb tr.approw').forEach(r=>{
    const s=r.dataset.status;
    let okC;
    if(histCat==='unconfirmed'){
      okC=!!(unconfirmedSet&&unconfirmedSet.has((r.dataset.company||'').toLowerCase())
        &&(s==='submitted'||s==='submitted_unconfirmed'));
    } else okC=!histCat||(HCAT[histCat]&&HCAT[histCat](s));
    const okQ=!q||r.innerText.toLowerCase().includes(q);
    r.style.display=(okC&&okQ)?'':'none';});}
async function retryOne(btn){
  const url=btn.dataset.url;if(!url)return;
  const real=(submitMode=='submit'||(submitMode=='default'&&DEFAULT_SUBMIT));
  if(!confirm((btn.dataset.ask||'Re-apply to this job?')+(real?' This SUBMITS a real application.':' (dry-run — fills only)')))return;
  btn.disabled=true;btn.textContent='…';
  let n=0;
  try{n=(await(await fetch('/api/retry',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({urls:[url],submit:submitMode})})).json()).queued;}catch(e){}
  toast(n?'Retry queued':'Not queued: already in the queue, or not a job the bot knows');
  setTimeout(poll,600);}
let appsSort={col:null,dir:1};
function sortApps(col,th){
  const tbody=document.getElementById('histb');
  const rows=[...tbody.querySelectorAll('tr.approw')];
  if(!rows.length)return;
  const dir=(appsSort.col===col)?-appsSort.dir:1;
  appsSort={col,dir};
  rows.sort((a,b)=>{
    let av,bv;
    if(col===0){av=a.dataset.ts||'';bv=b.dataset.ts||'';}
    else{av=a.children[col].innerText.toLowerCase();bv=b.children[col].innerText.toLowerCase();}
    return av<bv?-dir:av>bv?dir:0;});
  rows.forEach(r=>tbody.appendChild(r));
  th.closest('table').querySelectorAll('th.sortable .arr').forEach(a=>a.textContent='');
  th.querySelector('.arr').textContent=dir===1?'▲':'▼';
}
function exportCSV(tbodyId,prefix){
  tbodyId=tbodyId||'histb';prefix=prefix||'applications';
  const rows=[...document.querySelectorAll('#'+tbodyId+' tr.approw')].filter(r=>r.style.display!=='none');
  if(!rows.length){toast('Nothing to export');return;}
  const lines=['When,Company,Position,Status,Source,Tries,Detail'];
  rows.forEach(r=>{
    const cells=[r.dataset.ts||'',r.dataset.companyDisplay||r.dataset.company||'',r.dataset.title||'',r.dataset.statusLabel||r.dataset.status||'',
      r.dataset.ats||'',r.dataset.att||'1',r.dataset.detail||''];
    // A leading ' keeps text such as =HYPERLINK(...) from running as a formula.
    lines.push(cells.map(c=>'"'+String(c).replace(/^(?=\s*[=+\-@])/,"'").replace(/"/g,'""')+'"').join(','));});
  const blob=new Blob([lines.join('\n')],{type:'text/csv'});
  const a=document.createElement('a');a.href=URL.createObjectURL(blob);
  a.download=prefix+'_'+new Date().toISOString().slice(0,10)+'.csv';a.click();
  URL.revokeObjectURL(a.href);
  toast('Exported '+rows.length+' row(s) to CSV');
}
/* ---------------- MyGreenhouse applications ---------------- */
const MHCAT={submitted:s=>s=='submitted'||s=='submitted_unconfirmed',error:s=>s=='error',
  skipped:s=>s.indexOf('skip')==0&&s!=='skipped_duplicate'&&s!=='skipped_cooldown',
  duplicate:s=>s=='skipped_duplicate',cooldown:s=>s=='skipped_cooldown',
  attention:s=>['verify_needed','verify_timeout','captcha_blocked'].includes(s),
  dry_run:s=>s=='dry_run'};
let myghHistCat="";
function pickMyghHistTab(btn){document.querySelectorAll('.mht').forEach(b=>b.classList.remove('on'));btn.classList.add('on');myghHistCat=btn.dataset.cat;filterMyghHist();}
function filterMyghHist(){const q=document.getElementById('myghhistq').value.toLowerCase();
  document.querySelectorAll('#myghhistb tr.approw').forEach(r=>{
    const s=r.dataset.status;
    const okC=!myghHistCat||(MHCAT[myghHistCat]&&MHCAT[myghHistCat](s));
    const okQ=!q||r.innerText.toLowerCase().includes(q);
    r.style.display=(okC&&okQ)?'':'none';});}
// Bulk row-select, shared by the Applications and MyGreenhouse tables (each
// row's checkbox — see .rowchk in _history_rows_html — is only rendered for
// retryable rows, same condition as the per-row ↻ retry button).
const SELBTN={histb:'histselbtn',myghhistb:'myghselbtn'};
// poll() re-renders these tables from scratch every 3s (fresh statuses/counts),
// which used to silently wipe any checkboxes you'd just ticked — you'd click a
// few dry-runs, the next poll would land, and your selection was just gone.
// Checkbox .value is the job URL (stable across re-renders even though the
// <tr> itself is a brand-new DOM node), so: remember what's checked, replace
// the HTML, then re-check every row whose URL was in that set.
function setTbodyHTML(tbodyId, html){
  const tbody=document.getElementById(tbodyId);
  const checked=new Set([...tbody.querySelectorAll('.rowchk:checked')].map(x=>x.value));
  tbody.innerHTML=html;
  if(checked.size)tbody.querySelectorAll('.rowchk').forEach(x=>{if(checked.has(x.value))x.checked=true;});
  syncSelBtn(tbodyId);
}
function toggleAllRows(cb,tbodyId){
  document.querySelectorAll('#'+tbodyId+' tr.approw:not([style*="display: none"]) .rowchk')
    .forEach(x=>x.checked=cb.checked);
  syncSelBtn(tbodyId);
}
function syncSelBtn(tbodyId){
  const n=document.querySelectorAll('#'+tbodyId+' .rowchk:checked').length;
  const b=document.getElementById(SELBTN[tbodyId]);if(!b)return;
  b.disabled=!n;b.textContent=n?('⚡ Submit '+n+' selected'):'⚡ Submit selected';
}
document.addEventListener('change',e=>{
  if(e.target.classList.contains('rowchk')){
    const tbody=e.target.closest('tbody');if(tbody)syncSelBtn(tbody.id);
  }
});
async function submitSelected(tbodyId){
  const urls=[...document.querySelectorAll('#'+tbodyId+' .rowchk:checked')]
    .map(x=>x.value).filter(Boolean);
  if(!urls.length)return;
  if(!confirm('Submit '+urls.length+' real application(s)? This SUBMITS for real, regardless of the Submit mode on Find & Apply.'))return;
  const b=document.getElementById(SELBTN[tbodyId]);if(b)b.disabled=true;
  try{await fetch('/api/retry',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({urls,submit:'submit'})});}catch(e){}
  toast('Queued '+urls.length+' for real submission');
  setTimeout(poll,600);
}
const BCLS={queued:'info',applying:'info',submitted:'ok',submitted_unconfirmed:'warn',dry_run:'info',
  verify_needed:'warn',verify_timeout:'warn',captcha_blocked:'warn',error:'bad'};
function badge(s){let c=BCLS[s]||(s&&s.indexOf('skip')==0?'muted':'info');return '<span class="badge '+c+'">'+esc(s||'')+'</span>';}
const STATE_LABEL={queued:'Queued',applying:'Applying…',submitted:'Submitted',submitted_unconfirmed:'Submitted?',
  dry_run:'Dry run',verify_needed:'Needs code',verify_timeout:'Code timeout',captcha_blocked:'Captcha',error:'Error',
  skipped_captcha:'Skipped: captcha',skipped_no_form:'Skipped: no form',skipped_unavailable:'Skipped: gone',
  skipped_location:'Skipped: outside US',skipped_defense:'Skipped: defense',
  skipped_irrelevant:'Skipped: off-target',skipped_duplicate:'Duplicate',skipped_cooldown:'Cooldown'};
function fmtAgo(ts){
  if(!ts)return '';
  const s=Date.now()/1000-ts;
  if(s<5)return 'just now';
  if(s<60)return Math.floor(s)+'s ago';
  if(s<3600)return Math.floor(s/60)+'m ago';
  if(s<86400)return Math.floor(s/3600)+'h ago';
  return Math.floor(s/86400)+'d ago';
}
function liveRow(i){
  const cls=BCLS[i.state]||(i.state&&i.state.indexOf('skip')==0?'muted':'info');
  const label=STATE_LABEL[i.state]||esc(i.state||'');
  return '<div class=live-row data-status="'+esc(i.state||'')+'">'
    +'<span class="badge '+cls+' live-pill'+(i.state==='applying'?' applying':'')+'">'+label+'</span>'
    +'<div class=live-main>'
      +'<div class=live-heading><b>'+esc(i.company)+'</b> '+esc(trunc(i.title,90))+'</div>'
      +(i.detail?'<div class=live-detail>'+esc(trunc(i.detail,140))+'</div>':'')
    +'</div>'
    +'<span class=live-meta><span class=live-src>'+esc(i.ats||'')+'</span><span class=live-when>'+fmtAgo(i.ts)+'</span></span>'
  +'</div>';
}
const LCAT={active:s=>s==='queued'||s==='applying',
  submitted:s=>s==='submitted'||s==='submitted_unconfirmed',
  dry_run:s=>s==='dry_run',
  attention:s=>['verify_needed','verify_timeout','captcha_blocked'].includes(s),
  error:s=>s==='error',
  skipped:s=>(s||'').indexOf('skip')===0};
let liveCat='';
function pickLiveTab(btn){
  document.querySelectorAll('.lt').forEach(b=>b.classList.remove('on'));
  btn.classList.add('on');liveCat=btn.dataset.cat;filterLive();
}
function filterLive(){
  const q=(document.getElementById('liveq').value||'').toLowerCase();
  document.querySelectorAll('#queueb .live-row').forEach(r=>{
    const s=r.dataset.status||'';
    const okC=!liveCat||(LCAT[liveCat]&&LCAT[liveCat](s));
    const okQ=!q||r.innerText.toLowerCase().includes(q);
    r.style.display=(okC&&okQ)?'':'none';
  });
}
function renderLiveStats(queue,total){
  const c={active:0,submitted:0,dry_run:0,attention:0,error:0,skipped:0};
  queue.forEach(i=>{
    const s=i.state||'';
    if(LCAT.active(s))c.active++;
    else if(LCAT.submitted(s))c.submitted++;
    else if(LCAT.dry_run(s))c.dry_run++;
    else if(LCAT.attention(s))c.attention++;
    else if(LCAT.error(s))c.error++;
    else if(LCAT.skipped(s))c.skipped++;
  });
  const el=document.getElementById('livestats');if(!el)return;
  // `queue` is capped to the 50 most recent (server-side, see queue_view()) so
  // the per-status breakdown below only covers what's actually shown — `total`
  // is the REAL count across the whole session, shown separately so it's clear
  // the two numbers aren't the same thing once you're past 50.
  const totalBadge=(total!=null&&total>queue.length)
    ?'<span class="badge muted" title="'+total+' total this session — showing the '+queue.length+' most recent">'+total+' total ('+queue.length+' shown)</span>'
    :'<span class="badge muted">'+queue.length+' total</span>';
  el.innerHTML=totalBadge
    +(c.active?'<span class="badge info">'+c.active+' in progress</span>':'')
    +'<span class="badge ok">'+c.submitted+' submitted</span>'
    +(c.dry_run?'<span class="badge info">'+c.dry_run+' dry-run</span>':'')
    +(c.attention?'<span class="badge warn">'+c.attention+' needs code</span>':'')
    +(c.error?'<span class="badge bad">'+c.error+' errors</span>':'')
    +(c.skipped?'<span class="badge muted">'+c.skipped+' skipped</span>':'');
}
function statTile(accent,value,label,foot,sparkValues,tooltip){
  const spark=sparkValues&&sparkValues.length?sparkline(sparkValues,accent):'';
  return '<div class="card stat"'+(tooltip?' title="'+esc(tooltip)+'"':'')+'>'
    +'<div class=accent style="background:'+accent+'"></div>'
    +'<div class=label>'+label+'</div><div class=value>'+value+'</div>'
    +(foot?'<div class=foot><span class="sec-note">'+foot+'</span></div>':'')
    +spark+'</div>';
}
function sparkline(values,color){
  if(!values||!values.length)return'';
  const w=70,h=24,max=Math.max(...values,1),min=Math.min(...values,0),range=(max-min)||1;
  const pts=values.map((v,i)=>{
    const x=(i/((values.length-1)||1))*w, y=h-((v-min)/range)*h;
    return x.toFixed(1)+','+y.toFixed(1);}).join(' ');
  return '<svg class=spark viewBox="0 0 '+w+' '+h+'" preserveAspectRatio=none>'
    +'<polyline points="'+pts+'" style="fill:none;stroke:'+color+'" stroke-width=2 stroke-linecap=round stroke-linejoin=round/></svg>';
}

/* ---------------- executive summary (dashboard) ---------------- */
let lastSummary={reached_ats:0,reached_today:0,total:0,dry_run:0,interviews:0,offers:0,questions:0,ready:0};
let realityState='idle', realityMsg='', realityData={};
function sparkSeries(bucket){
  if(!analyticsCache||!analyticsCache.timeline)return null;
  return analyticsCache.timeline.slice(-14).map(d=>d[bucket]||0);
}
function renderFunnel(stages){
  const top=stages[0]&&stages[0].value||1;
  const colors=['var(--brand)','var(--info)','var(--ok)','var(--prog)','var(--warn)'];
  return stages.map((s,i)=>{
    const pct=top?Math.round(100*s.value/top):0;
    const w=s.value>0?Math.max(pct,4):0;
    return '<div class=funnel-row><div class=funnel-label>'+esc(s.label)+'</div>'
      +'<div class=funnel-track><div class=funnel-bar style="width:'+w+'%;background:'+colors[i%colors.length]+'">'+s.value+'</div></div>'
      +'<div class=funnel-pct>'+pct+'%</div></div>';}).join('');
}
function renderReality(state,msg,data){
  if(state==='unavailable')return emptyState('Gmail not connected',msg||'Connect Gmail to cross-check submissions against inbox confirmations.','✉');
  if(state==='error')return '<span class="badge bad">Error</span> <span class="sec-note">'+esc(msg)+'</span>';
  if(state==='running'&&data.claimed==null)return '<div class="sec-note"><span class=spin></span> Scanning inbox…</div>';
  const claimed=data.claimed||0, confirmed=data.confirmed||0, unconf=data.unconfirmed||0, rate=data.rate||0;
  let html='<div class=reality>'
    +'<div class=rstat><div class=rlabel>Claimed submitted</div><div class=rval>'+claimed+'</div></div>'
    +'<div class=rstat><div class=rlabel>Inbox-confirmed</div><div class=rval style="color:var(--ok)">'+confirmed+'</div></div>'
    +'<div class=rstat><div class=rlabel>Unconfirmed</div><div class=rval style="color:'+(unconf?'var(--warn)':'var(--tx-mut)')+'">'+unconf+'</div></div>'
    +'</div>'
    +'<div style="margin-top:16px"><div class="sec-note">True success rate</div><div style="font-size:28px;font-weight:800">'+rate+'%</div></div>';
  if(unconf)html+='<div class="sec-note" style="margin-top:10px">'+unconf+' application(s) reached the ATS but no confirmation was verified — check Applications → Needs code.</div>';
  html+='<button class="btn btn-soft btn-sm" style="margin-top:14px" onclick="refreshReality()">'
    +(state==='running'?'<span class=spin></span> Scanning…':'↻ Rescan inbox')+'</button>';
  return html;
}
function renderSupply(byAts){
  const src=[['Greenhouse','greenhouse','var(--info)'],['Lever','lever','var(--prog)'],['Ashby','ashby','var(--ok)']];
  let html=src.map(([label,key,color])=>{
    const n=byAts[key]||0, boards=BOARD_COUNTS[key]||0;
    return '<div class="card stat"><div class=accent style="background:'+color+'"></div>'
      +'<div class=label>'+label+'</div><div class=value>'+n+'</div>'
      +'<div class=foot><span class="badge '+(boards>0?'ok':'muted')+'">'+(boards>0?'healthy':'empty')+'</span> '
      +'<span class="sec-note">'+boards+' boards</span></div></div>';}).join('');
  const total=(byAts.greenhouse||0)+(byAts.lever||0)+(byAts.ashby||0);
  const totalBoards=BOARD_COUNTS.greenhouse+BOARD_COUNTS.lever+BOARD_COUNTS.ashby;
  html+='<div class="card stat"><div class=accent style="background:var(--brand)"></div>'
    +'<div class=label>Total pool</div><div class=value>'+total+'</div>'
    +'<div class=foot><span class="badge info">'+totalBoards+' boards</span> '
    +'<button class="chip" style="margin-left:auto;padding:3px 10px;font-size:10px" onclick=expandBoards() id=expandbtn>+ Find new companies</button></div></div>';
  return html;
}
function coachCard(title,body,btnLabel,onclick){
  return '<div class="card coach"><h4>'+esc(title)+'</h4><p>'+esc(body)+'</p>'
    +'<button class="btn btn-primary btn-sm self-start" onclick="'+onclick+'">'+esc(btnLabel)+' →</button></div>';
}
function renderCoach(questionsN,readyN,dryN,unconfN){
  const cards=[];
  if(readyN>0)cards.push(coachCard('Send what is ready',
    readyN+' held application(s) have all their answers and only wait for your click.',
    'Open Ready to send',"goNeeds('ready')"));
  if(questionsN>0)cards.push(coachCard('Answer open questions',
    questionsN+' question(s) are holding applications back. Answer once — reused forever.',
    'Open Questions',"goNeeds('questions')"));
  if(dryN>0)cards.push(coachCard('Submit your dry-runs',
    dryN+' filled-but-not-submitted application(s). Flip to Auto-submit and file them for real.',
    'Review dry-runs',"goSubmitDryRuns()"));
  if(unconfN>0)cards.push(coachCard('Reclaim hidden wins',
    unconfN+' application(s) reached the ATS but were never confirmed. Verify or retry them.',
    'Open Applications',"goReclaimHiddenWins()"));
  return cards.length?cards.join(''):'<div class="sec-note">Nothing needs your attention right now — nice.</div>';
}
function goNeeds(tab){needsTab(tab);showView('needs');}
function goSubmitDryRuns(){
  showView('find');
  const submitBtn=[...document.querySelectorAll('#submitseg button')].find(b=>b.dataset.m==='submit');
  if(submitBtn)pickSubmit(submitBtn);
  if(!onlyDry)toggleDry(); else reload();
  toast('Showing dry-runs — Auto-submit is selected; tick "select all" then Apply when ready');
  setTimeout(()=>{
    const all=document.getElementById('all');
    if(all){all.checked=true;toggleAll(all);}
  },1000);
}
let unconfirmedSet=null;
function goReclaimHiddenWins(){
  showView('apps');
  unconfirmedSet=new Set((realityData.unconfirmed_items||[]).map(x=>(x.company||'').toLowerCase()));
  histCat='unconfirmed';
  document.querySelectorAll('.ht').forEach(b=>b.classList.remove('on'));
  document.getElementById('histq').value='';
  filterHist();
  toast(unconfirmedSet.size+' unconfirmed application(s) highlighted below');
}
function renderDashboard(){
  const s=lastSummary;
  const pp=document.getElementById('poolpill');
  if(pp)pp.textContent=(lastFindCount||0)+' positions in pool · '+(s.total||0)+' logged';
  document.getElementById('cards').innerHTML=
      statTile('var(--ok)',s.reached_ats||0,'Submitted','+'+(s.reached_today||0)+' today · reached the ATS',sparkSeries('submitted'))
     +statTile('var(--info)',realityData.confirmed||0,'Confirmed',(realityData.unconfirmed||0)+' uncont. · inbox-verified',sparkSeries('submitted'))
     +statTile('var(--prog)',s.interviews||0,'Interviews','manual · not auto-tracked',null)
     +statTile('var(--brand)',lastFindCount||0,'Applyable supply',(BOARD_COUNTS.greenhouse+BOARD_COUNTS.lever+BOARD_COUNTS.ashby)+' boards · ready to apply',null);
  document.getElementById('funnel').innerHTML=renderFunnel([
    {label:'Attempted',value:s.total||0},{label:'Submitted',value:s.reached_ats||0},
    {label:'Confirmed',value:realityData.confirmed||0},{label:'Interview',value:s.interviews||0},
    {label:'Offer',value:s.offers||0}]);
  document.getElementById('realitybox').innerHTML=renderReality(realityState,realityMsg,realityData);
  document.getElementById('supply').innerHTML=renderSupply(lastByAts);
  document.getElementById('coach').innerHTML=renderCoach(s.questions||0,s.ready||0,s.dry_run||0,realityData.unconfirmed||0);
}
async function loadReality(){
  let d;try{d=await(await fetch('/api/reality')).json();}catch(e){return;}
  realityState=d.state;realityMsg=d.msg||'';realityData=d;
  renderDashboard();
}
async function refreshReality(){
  try{await fetch('/api/reality/refresh',{method:'POST'});}catch(e){}
  toast('Rescanning inbox — this can take a minute or two…');
  setTimeout(loadReality,2000);
}
async function loadAnalytics(){
  let d;try{d=await(await fetch('/api/analytics')).json();}catch(e){return;}
  analyticsCache=d;
  const kpi=document.getElementById('analyticsKpi');
  const tl=document.getElementById('chartTimeline'), pb=document.getElementById('chartPortal'), db=document.getElementById('chartDonut');
  if(kpi)kpi.innerHTML=renderAnalyticsKpi(d);
  if(tl)tl.innerHTML=renderTimeline(d.timeline||[]);
  if(pb)pb.innerHTML=renderBarChart(atsBars(d.by_ats||{}),ATS_DESC);
  if(db)db.innerHTML=renderBarChart(statusBars(d.by_status||{}),BUCKET_DESC);
  renderDashboard();
}

/* ---------------- charts (vanilla SVG/HTML, no external lib) ---------------- */
const BUCKET_COLOR={submitted:'var(--ok)',error:'var(--bad)',skipped:'var(--tx-dim)',attention:'var(--warn)',dry_run:'var(--info)',other:'var(--prog)'};
const BUCKET_LABEL={submitted:'Submitted',error:'Error',skipped:'Skipped',attention:'Needs code',dry_run:'Dry run',other:'Other'};
function renderAnalyticsKpi(d){
  const s=d.by_status||{};
  const total=Object.values(s).reduce((a,b)=>a+b,0);
  const submitted=s.submitted||0;
  const rate=total?Math.round(100*submitted/total):0;
  const last30=(d.timeline||[]).reduce((sum,day)=>
    sum+Object.keys(BUCKET_COLOR).reduce((s2,b)=>s2+(day[b]||0),0),0);
  return statTile('var(--brand)',total,'Total applications','all-time',null,
      'Every application ever logged, any outcome — submitted, dry-run, error, or skipped.')
    +statTile('var(--ok)',rate+'%','Submitted rate',submitted+' of '+total+' reached the ATS',null,
      submitted+' of '+total+' applications actually reached the company’s ATS (submitted, or awaiting a confirmation code) — the rest were dry-runs, errors, or skipped.')
    +statTile('var(--info)',last30,'Last 30 days','applications logged',null,
      'Sum of every bar in the chart below — all applications logged in the last 30 days, any outcome.')
    +statTile('var(--bad)',s.error||0,'Errors','all-time',null,
      'Applications that failed before reaching the ATS (page issue, missing field, timeout). See the Applications tab’s Errors filter for the detail on each one.');
}
// Stacked bars are the right shape for "composition over time" — but bars alone
// (no axis) forced you to hover every one to read a value, which is what made this
// unreadable at a glance. Adding real y-axis count labels + x-axis date labels (as
// plain HTML, not SVG text, so they never get skewed by the chart's non-uniform
// SVG scaling) fixes that without changing the chart type.
function renderTimeline(days){
  if(!days.length)return '<div class="sec-note">No data yet.</div>';
  const buckets=Object.keys(BUCKET_COLOR);
  const totals=days.map(d=>buckets.reduce((s,b)=>s+(d[b]||0),0));
  const max=Math.max(...totals,1);
  const w=760,h=140,bw=w/days.length;
  let bars='';
  days.forEach((d,i)=>{
    let y=h;const x=i*bw;
    buckets.forEach(b=>{
      const v=d[b]||0;if(!v)return;
      const bh=(v/max)*h;y-=bh;
      bars+='<rect x="'+(x+1).toFixed(1)+'" y="'+y.toFixed(1)+'" width="'+Math.max(1,bw-2).toFixed(1)+'" height="'+bh.toFixed(1)+'" rx=2 '
        +'style="fill:'+BUCKET_COLOR[b]+'"><title>'+d.date+' — '+BUCKET_LABEL[b]+': '+v+'</title></rect>';
    });
  });
  const gridTicks=[1,0.5,0];
  const grid=gridTicks.map(f=>{
    const y=(h*(1-f)).toFixed(1);
    return '<line x1=0 x2='+w+' y1='+y+' y2='+y+' stroke="var(--line)" stroke-width=1 stroke-dasharray="3,3"/>';
  }).join('');
  const legend=buckets.filter(b=>days.some(d=>d[b])).map(b=>
    '<span title="'+esc(BUCKET_DESC[BUCKET_LABEL[b]]||'')+'" style="display:inline-flex;align-items:center;gap:5px;font-size:12px;color:var(--tx-mut)">'
    +'<span style="width:8px;height:8px;border-radius:2px;background:'+BUCKET_COLOR[b]+'"></span>'+BUCKET_LABEL[b]+'</span>').join('');
  const yLabels=gridTicks.map(f=>Math.round(max*f));
  const dateFmt=iso=>new Date(iso+'T00:00:00').toLocaleDateString(undefined,{month:'short',day:'numeric'});
  const nX=Math.min(6,days.length);
  const step=Math.max(1,Math.round((days.length-1)/(nX-1)));
  const xIdx=[];for(let i=0;i<days.length;i+=step)xIdx.push(i);
  if(xIdx[xIdx.length-1]!==days.length-1)xIdx.push(days.length-1);
  const xLabels=xIdx.map(i=>'<span>'+dateFmt(days[i].date)+'</span>').join('');
  return '<div style="display:flex;gap:8px">'
    +'<div title="Applications logged that day (bar height, stacked by outcome)" '
    +'style="display:flex;flex-direction:column;justify-content:space-between;height:'+h+'px;'
    +'font-size:10px;color:var(--tx-mut);text-align:right;flex:0 0 26px">'
    +yLabels.map(v=>'<span>'+v+'</span>').join('')+'</div>'
    +'<div style="flex:1;min-width:0">'
    +'<svg viewBox="0 0 '+w+' '+h+'" style="width:100%;height:'+h+'px;display:block" preserveAspectRatio=none>'+grid+bars+'</svg>'
    +'<div style="display:flex;justify-content:space-between;font-size:10px;color:var(--tx-mut);margin-top:4px">'+xLabels+'</div>'
    +'<div class=chart-legend>'+legend+'</div></div></div>';
}
const ATS_DESC={Greenhouse:'ATS-hosted application forms on job-boards.greenhouse.io / boards.greenhouse.io.',
  Lever:'ATS-hosted application forms on jobs.lever.co.',
  Ashby:'ATS-hosted application forms on jobs.ashbyhq.com.',
  Other:'Applied through a portal this bot doesn’t specifically brand (rare — usually a redirect).'};
const BUCKET_DESC={Submitted:'Confirmed submitted, or submitted and awaiting a confirmation code — reached the company’s ATS.',
  Error:'Failed before reaching the ATS (page issue, missing field, timeout).',
  Skipped:'Not applied — duplicate posting, cooldown window, captcha-blocked, off-target, or the listing was gone.',
  'Needs code':'Submit was clicked; the ATS is waiting on an email verification code.',
  'Dry run':'Form was filled but never submitted (dry-run mode, or auto-submit is off).',
  Other:'Doesn’t fall into any of the tracked buckets.'};
function atsBars(byAts){
  return [['Greenhouse',byAts.greenhouse||0,'var(--info)'],['Lever',byAts.lever||0,'var(--prog)'],
          ['Ashby',byAts.ashby||0,'var(--ok)'],['Other',byAts.other||0,'var(--tx-dim)']];
}
function statusBars(byStatus){
  const order=['submitted','error','skipped','attention','dry_run','other'];
  return order.map(k=>[BUCKET_LABEL[k],byStatus[k]||0,BUCKET_COLOR[k]]);
}
// A donut/pie makes comparing near-equal slices genuinely hard — you have to eyeball
// angles. A horizontal bar list (same component the portal chart already uses) turns
// that into a straight length comparison, readable in one look, and keeps the two
// "by category" charts on this page visually consistent with each other.
function renderBarChart(items,descMap){
  if(!items.some(([,v])=>v))return '<div class="sec-note">No data yet.</div>';
  const total=items.reduce((s,[,v])=>s+v,0)||1;
  const max=Math.max(...items.map(([,v])=>v),1);
  return items.map(([label,v,color])=>{
    const pct=Math.round(100*v/total);
    const desc=descMap&&descMap[label];
    const tip=label+': '+v+' application(s) ('+pct+'%)'+(desc?' — '+desc:'');
    return '<div class=funnel-row title="'+esc(tip)+'"><div class=funnel-label>'+label+'</div>'
    +'<div class=funnel-track><div class=funnel-bar style="width:'+Math.max(v?4:0,Math.round(100*v/max))+'%;background:'+color+'">'+(v||'')+'</div></div>'
    +'<div class=funnel-pct>'+pct+'%</div></div>';}).join('');
}

/* ---------------- pending question banner ---------------- */
let askCur=null;
let askMulti=false;
// The bot reads from the form whether several answers fit; the wording is only a
// fallback for questions stored before it did.
function isMultiSelect(q,multi){return !!multi||/(select|choose|check|mark) all|all that apply/i.test(q||'');}
let askKey=null;
function renderAsk(p){
  const box=document.getElementById('askbanner');
  if(!p){box.style.display='none';askCur=null;askKey=null;askMulti=false;return;}
  // Redrawing the same question on every refresh would clear what you've picked.
  const key=p.ts+p.question;
  if(askKey===key)return;
  askKey=key;askCur=null;
  box.style.display='block';
  askMulti=isMultiSelect(p.question,p.multi);
  document.getElementById('askq').textContent='“'+p.question+'”   ('+(p.company||'')+')'
    +(askMulti?'  — pick as many as apply, then Save':'');
  const optsBox=document.getElementById('askopts');
  optsBox.innerHTML=(p.options&&p.options.length)
    ?p.options.map(o=>'<button type=button class=chip onclick="pickAskOption(this)">'+esc(o)+'</button>').join('')
    :'';
  if(askCur!==p.question){document.getElementById('askinput').value='';document.getElementById('asknote').textContent='';askCur=p.question;
    document.getElementById('askinput').focus();}
}
function pickAskOption(btn){
  if(askMulti){
    btn.classList.toggle('on');
    const vals=[...document.querySelectorAll('#askopts .chip.on')].map(b=>b.textContent);
    document.getElementById('askinput').value=vals.join(', ');
    return;
  }
  document.querySelectorAll('#askopts .chip').forEach(b=>b.classList.remove('on'));
  btn.classList.add('on');
  document.getElementById('askinput').value=btn.textContent;
  sendAnswer();
}
async function sendAnswer(){
  if(!askCur)return;const v=document.getElementById('askinput').value.trim();
  document.getElementById('asknote').textContent='saving…';
  await fetch('/api/answer',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({question:askCur,answer:v})});
  document.getElementById('asknote').textContent='✓ saved';renderAsk(null);toast('Answer saved');poll();}

/* ---------------- board expansion ---------------- */
async function expandBoards(){
  const btn=document.getElementById('expandbtn');
  if(btn){btn.disabled=true;btn.innerHTML='<span class=spin></span> finding…';}
  try{await fetch('/api/expand-boards',{method:'POST'});}catch(e){}
  toast('Looking for new companies…');
  poll();
}
function updateExpand(d){
  if(d.boards!=null){
    const mp=document.getElementById('miscpill');if(mp)mp.textContent=d.boards+' boards · relevance __RELEVANCE__';
  }
  if(!d.expand)return;
  const btn=document.getElementById('expandbtn');
  if(!btn)return;
  if(d.expand.state=='running'){btn.disabled=true;btn.innerHTML='<span class=spin></span> finding…';}
  else{btn.disabled=false;btn.innerHTML='+ Find new companies';}
}
let myghDate='1', myghDateLabel='within 1 day';
function pickMyghDate(b){document.querySelectorAll('#myghdate button').forEach(x=>x.classList.remove('on'));b.classList.add('on');myghDate=b.dataset.d;myghDateLabel=b.textContent.toLowerCase();}
async function runMygh(){
  const q=document.getElementById('myghq').value||'software engineer';
  const loc=document.getElementById('myghloc').value||'';
  const mx=parseInt(document.getElementById('myghmax').value)||25;
  const real=(submitMode=='submit'||(submitMode=='default'&&DEFAULT_SUBMIT));
  if(!confirm('Sign in to MyGreenhouse and queue "'+q+'"'+(loc?(' in '+loc):'')+' jobs ('+myghDateLabel+', max '+mx+')?'+(real?' These will SUBMIT real applications.':' (dry-run — fills only)')))return;
  const b=document.getElementById('myghbtn');b.disabled=true;b.innerHTML='<span class=spin></span> signing in…';
  try{await fetch('/api/mygreenhouse',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query:q,location:loc,date:myghDate,max:mx,submit:submitMode})});}catch(e){}
  poll();
}
function updateMygh(d){
  if(!d.mygh)return;
  const b=document.getElementById('myghbtn');
  if(!b)return;
  if(d.mygh.state=='running'){b.disabled=true;b.innerHTML='<span class=spin></span> working…';}
  else{b.disabled=false;b.innerHTML='🔐 Apply from MyGreenhouse';}
  const note=document.getElementById('myghnote');
  if(note&&d.mygh.msg)note.textContent=d.mygh.msg;
}

/* ---------------- session log (answers saved on Needs You, this run) ---------------- */
async function loadSessionLog(){
  let d;try{d=await(await fetch('/api/session_log')).json();}catch(e){return;}
  const items=d.items||[];
  const html=(!items.length)?'<div class="sec-note" style="padding:4px 0">Nothing saved yet this session.</div>'
    :'<div class="coach-grid">'+items.map(it=>{
      const when=new Date(it.ts*1000).toLocaleTimeString();
      const cos=it.company?(' &middot; '+esc(it.company)):'';
      return '<div class="card card-pad">'
        +'<div class="sec-note" style="margin-bottom:6px">'+when+cos+'</div>'
        +'<div style="font-weight:600;margin-bottom:6px">'+esc(it.question)+'</div>'
        +'<div class="sec-note">'+esc(it.answer)+'</div></div>';
    }).join('')+'</div>';
  document.getElementById('sessionLog').innerHTML=html;
}

/* ---------------- needs you (open questions + applications ready to send) ---------------- */
let needs={questions:[],ready:[],always:[],sending:{},send_notes:{}},sendTimer=0;
async function loadNeeds(){
  let d;
  try{d=await(await fetch('/api/needs-you')).json();}catch(e){return;}
  // What you are typing stays, with the cursor, when the page is drawn again.
  const at=document.activeElement,typed={},key=at&&at.dataset?at.dataset.card:'',pos=key?[at.selectionStart,at.selectionEnd]:0;
  document.querySelectorAll('#needsList input[data-card]').forEach(e=>{if(e.value!==e.defaultValue)typed[e.dataset.card]=e.value;});
  needs=d;
  const manual=needs.ready.filter(a=>!(a.id in needs.sending));
  document.getElementById('autosend').checked=needs.auto_send;
  setBadge('nb-needs',needs.questions.length+needs.ready.length);
  document.querySelector('#needstabs [data-t=questions]').textContent='Questions ('+needs.questions.length+')';
  document.querySelector('#needstabs [data-t=ready]').textContent='Ready to send ('+manual.length+')';
  document.getElementById('needsList').innerHTML=needs.questions.length?needGroups()
    :emptyState('No open questions','Every question the bot has hit so far has an answer.','✓');
  document.getElementById('readyList').innerHTML=manual.length?
    '<div class=filterbar style="margin-bottom:12px"><button class="btn btn-primary btn-sm" onclick="sendAll()">Send all ('+manual.length+')</button></div>'
    +manual.map(readyCard).join('')
    :emptyState('Nothing to send','Applications you stopped with Undo, or that need your click, are listed here.','✓');
  document.querySelectorAll('#needsList input[data-card]').forEach(e=>{
    if(e.dataset.card in typed)e.value=typed[e.dataset.card];
    if(key&&e.dataset.card===key){e.focus();e.setSelectionRange(...pos);}});
  showSending(Date.now());
  document.getElementById('alwaysList').innerHTML=!needs.always.length?'':
    '<div class="sec-note" style="margin-bottom:6px">Always-guess list ('+needs.always.length+') — these don\'t hold an application anymore. Click one to undo:</div>'
    +'<div class=filterbar style="flex-wrap:wrap">'+needs.always.map(k=>
      '<button type=button class=chip data-id="'+esc(k)+'" onclick="needAct({key:this.dataset.id,action:\'unguess\'},\'Removed. It holds an application again next time\')">'+esc(k)+' &times;</button>').join('')+'</div>';
  loadSessionLog();
  filterNeeds();
}
function needGroups(){
  let out='',open='';
  needs.questions.forEach((c,i)=>{
    const g=c.group,id=g?g.id:'-';
    if(id!==open||!i){
      const n=needs.questions.filter(x=>g?x.group&&x.group.id===g.id:!x.group).length;
      out+=(i?'</section>':'')+'<section class=need-group><h3>'+(g?esc(g.company)+' <span class="sec-note">'+esc(g.role)+' &middot; '
        +g.left+' question'+(g.left===1?'':'s')+' left'+(g.left>n?' ('+(g.left-n)+' of them shown above)':'')+(needs.auto_send?', then it is sent':'')+'</span>'
        :'Other questions <span class="sec-note">no application is waiting for these</span>')+'</h3>';
      open=id;
    }
    out+=needCard(c,i);
  });
  return out+'</section>';
}
function showSending(t0){
  clearTimeout(sendTimer);
  const el=document.getElementById('sending'),apps=needs.ready.filter(a=>a.id in needs.sending);
  if(!apps.length){el.innerHTML='';return;}
  const left=Math.max(...apps.map(a=>needs.sending[a.id]))-(Date.now()-t0)/1000;
  const names=[...new Set(apps.map(a=>a.company))],who=names.slice(0,3).join(', ')+(names.length>3?' +'+(names.length-3)+' more':'');
  el.innerHTML='<div class="card card-pad need-sending"><span>'+(apps.length>1?'Sending '+apps.length+' applications (':'Sending to ')+'<b>'+esc(who)+'</b>'
    +(apps.length>1?')':'')+(left>0?' in '+Math.ceil(left)+' seconds':'&hellip;')+'</span><button class="btn btn-soft btn-sm" onclick="undoSend()">Undo</button></div>';
  sendTimer=left>0?setTimeout(()=>showSending(t0),Math.min(1000,left*1000+20)):setTimeout(loadNeeds,700);
}
function undoSend(){needAct({action:'undo',keys:Object.keys(needs.sending)},'Stopped. It waits under Ready to send');}
function sendAll(){
  const ids=needs.ready.filter(a=>!(a.id in needs.sending)).map(a=>a.id);
  if(confirm('Send '+ids.length+' application'+(ids.length===1?'':'s')+' now, for real?'))
    needAct({action:'send_all',keys:ids},'Queued to send').then(()=>setTimeout(loadNeeds,1500));
}
async function setAutoSend(box){
  if(!await needAct({action:'auto',on:box.checked},box.checked?'On: sent after your last answer':'Off: you send each one yourself'))box.checked=!box.checked;
}
function afterAnswer(d){
  if(d.only&&!d.sending.length&&!d.left.length)return 'Saved for '+d.only+' only';
  const l=[...d.left].sort((a,b)=>a.n-b.n)[0];
  return 'Saved'+(d.only?' for '+d.only+' only':'')+(d.sending.length?'. Last answer: sending now':l?'. '+l.n+' more question'+(l.n===1?'':'s')+' for '+l.company:'. Reused automatically from now on');
}
function shotImg(a){return a.shot?'<img src="/api/shot?f='+encodeURIComponent(a.shot)+'" alt="Screenshot of the form" onerror="this.remove()" onclick="window.open(this.src)">':'';}
function needCard(c,i){
  const multi=isMultiSelect(c.question,c.multi),n=c.apps.length;
  const cos=c.companies.slice(0,3).join(', ')+(c.companies.length>3?' +'+(c.companies.length-3)+' more':'');
  let why='';
  if(c.lost)why='<b>Original question not saved.</b> This is an old card. Check the screenshot, or press Retry: the bot then answers it again together with the question above it.';
  else if(c.confirm)why='The bot would answer <b>'+c.bad+'</b>, so it stopped to ask you. A '+c.bad+' counts for <b>'+esc(c.company)+' only</b>. A '+(c.bad==='Yes'?'No':'Yes')+' is used everywhere.';
  else if(c.saved)why='You answered <b>'+esc(c.saved)+'</b>, '+(c.fits?'but the bot couldn\'t fill it in. Confirm it or change it.'
    :c.options.length?'but this form offers these:':'but the form still needs an answer.');
  else if(!c.learnable)why=esc(c.note)+' (can\'t be answered here: see the screenshot)';
  else if(c.blank)why='Required, and left blank.';
  else if(n)why=esc(c.note.startsWith(c.question)?c.note.slice(c.question.length).trim():c.note);
  return '<div class="card card-pad review-group need">'
    +'<div class=filterbar style="margin-bottom:8px"><span class="badge '+(n>1?'warn':'muted')+'">'
    +(n?n+' application'+(n===1?'':'s')+' waiting':'seen '+c.seen+'&times;')+'</span><span class="sec-note">'+esc(cos)+'</span></div>'
    +(c.above?'<div class=need-above><div class="sec-note">Question above</div><div>'+esc(c.above)+'</div>'
      +'<div class="sec-note" style="margin-top:4px">The bot answered: <b>'+esc(c.above_answer)+'</b></div></div>':'')
    +'<div style="font-weight:700;font-size:15px;margin-bottom:6px">'+esc(c.ask)+'</div>'
    +(why?'<div class="sec-note" style="margin-bottom:10px">'+why+'</div>':'')
    +(c.learnable&&c.options.length?'<div class=filterbar style="margin-bottom:8px;flex-wrap:wrap">'+c.options.map(o=>
      '<button type=button class=chip onclick="pickNeed(this,'+i+','+multi+')">'+esc(o)+'</button>').join('')+'</div>':'')
    +'<div class=filterbar style="margin-bottom:4px">'
    +(c.learnable?'<input class=in id="need-'+i+'" data-card="'+c.id+'" aria-label="Your answer" placeholder="'+(multi?'Pick all that apply…':c.options.length?'Pick one above…':'Your answer…')+'" style="flex:1;min-width:160px"'
      +(c.fits?' value="'+esc(c.saved)+'"':'')+'><button class="btn btn-primary btn-sm" onclick="answerNeed('+i+')">Save</button>':'')
    +(c.blank||c.confirm?'':'<button class="btn btn-soft btn-sm" onclick="guessNeed('+i+')" title="Stop holding applications for this question. The bot guesses it from now on">Always guess this</button>')
    +(n?'':'<button class="btn btn-soft btn-sm" onclick="skipNeed('+i+')">Skip</button>')+'</div>'
    +(n?'<details><summary>Show '+n+' waiting application'+(n===1?'':'s')+'</summary><div class=review-apps>'+c.apps.map(a=>
      '<div class=review-app>'+shotImg(a)+'<div class=review-app-meta><b>'+esc(a.company)+'</b> <span class="sec-note">'+esc(a.role)+'</span></div>'
      +'<span class=tag>'+esc(a.ats)+'</span>'
      +'<button class="btn btn-soft btn-sm" data-id="'+esc(a.id)+'" onclick="sendHeld(this,true)">&#8635; Retry</button>'
      +'<button class="btn btn-soft btn-sm" data-id="'+esc(a.id)+'" onclick="dismissHeld(this)">Dismiss</button></div>').join('')+'</div></details>':'')
    +'</div>';
}
function readyCard(a){
  return '<div class="card card-pad review-group need"><div class=review-app style="border:0;padding:0">'+shotImg(a)
    +'<div class=review-app-meta><b>'+esc(a.company)+'</b> <span class="sec-note">'+esc(a.role)+'</span></div><span class=tag>'+esc(a.ats)+'</span>'
    +'<button class="btn btn-primary btn-sm" data-id="'+esc(a.id)+'" onclick="sendHeld(this,false)">Send</button>'
    +'<button class="btn btn-soft btn-sm" data-id="'+esc(a.id)+'" onclick="dismissHeld(this)">Dismiss</button></div>'
    +(needs.send_notes[a.id]?'<div class="sec-note" style="margin-top:8px"><b>'+esc(needs.send_notes[a.id])+'</b></div>':'')
    +'<details open><summary>'+a.answers.length+' answer'+(a.answers.length===1?'':'s')+' it was waiting for</summary>'+a.answers.map(x=>
      '<div style="margin-top:8px"><div class="sec-note">'+esc(x.question)+'</div><div>'+(x.guess?'<i>the bot will guess</i>':esc(x.answer))+'</div></div>').join('')
    +'</details></div>';
}
function needsTab(t){
  document.querySelectorAll('#needstabs button').forEach(b=>b.classList.toggle('on',b.dataset.t===t));
  document.getElementById('needsList').hidden=t!=='questions';
  document.getElementById('readyList').hidden=t!=='ready';
}
function filterNeeds(){
  const q=(document.getElementById('needsq').value||'').toLowerCase();
  document.querySelectorAll('.need').forEach(el=>{el.style.display=(!q||el.textContent.toLowerCase().includes(q))?'':'none';});
  document.querySelectorAll('.need-group').forEach(g=>{g.hidden=![...g.querySelectorAll('.need')].some(e=>e.style.display!=='none');});
}
async function needAct(body,done){
  const d=await saveTo('/api/needs-you',body);
  if(!d)return false;
  toast(typeof done==='function'?done(d):done);await loadNeeds();return true;
}
function pickNeed(btn,i,multi){
  const inp=document.getElementById('need-'+i),chips=[...btn.parentElement.querySelectorAll('.chip')];
  if(multi)btn.classList.toggle('on');
  else chips.forEach(b=>b.classList.toggle('on',b===btn));
  inp.value=chips.filter(b=>b.classList.contains('on')).map(b=>b.textContent).join(', ');
  if(!multi)answerNeed(i);
}
async function answerNeed(i){
  const c=needs.questions[i],ans=(document.getElementById('need-'+i).value||'').trim();
  if(!ans){toast('Type or pick an answer first');return;}
  await needAct({id:c.id,action:'answer',answer:ans},afterAnswer);
}
function guessNeed(i){
  const c=needs.questions[i];
  if(confirm('Stop holding applications for "'+c.question+'"? The bot will guess it from now on (undo anytime at the bottom of this page).'))
    needAct({id:c.id,action:'guess'},'Will guess this from now on');
}
function skipNeed(i){
  if(confirm('Skip this one? It stays unanswered next time it comes up.'))needAct({id:needs.questions[i].id,action:'skip'},'Skipped');
}
async function sendHeld(btn,open){
  if(!confirm(open?'This application still has an open question. Retry it now, submitting for real?':'Send this application now, for real?'))return;
  btn.disabled=true;
  if(!await needAct({id:btn.dataset.id,action:'send'},'Queued to send'))btn.disabled=false;
}
function dismissHeld(btn){
  if(confirm('Dismiss this? It stays a dry run — you can still submit it from Applications later.'))
    needAct({id:btn.dataset.id,action:'dismiss'},'Dismissed');
}

/* ---------------- interviews (RecordStore) ---------------- */
let interviewItems=[];
function openInterviewForm(rec){
  document.getElementById('interviewForm').style.display='block';
  document.getElementById('iv-id').value=rec?rec.id:'';
  document.getElementById('iv-company').value=rec?(rec.company||''):'';
  document.getElementById('iv-title').value=rec?(rec.title||''):'';
  document.getElementById('iv-stage').value=rec?(rec.stage||'phone_screen'):'phone_screen';
  document.getElementById('iv-date').value=rec?(rec.date||''):'';
  document.getElementById('iv-outcome').value=rec?(rec.outcome||'upcoming'):'upcoming';
  document.getElementById('iv-notes').value=rec?(rec.notes||''):'';
}
function closeInterviewForm(){document.getElementById('interviewForm').style.display='none';}
function editInterviewById(id){const rec=interviewItems.find(x=>x.id===id);if(rec)openInterviewForm(rec);}
async function saveInterview(){
  const id=document.getElementById('iv-id').value;
  const fields={
    company:document.getElementById('iv-company').value.trim(),
    title:document.getElementById('iv-title').value.trim(),
    stage:document.getElementById('iv-stage').value,
    date:document.getElementById('iv-date').value,
    outcome:document.getElementById('iv-outcome').value,
    notes:document.getElementById('iv-notes').value.trim(),
  };
  if(!fields.company){toast('Company is required');return;}
  const body=id?{kind:'interview',action:'update',id,fields}:{kind:'interview',action:'add',fields};
  if(!await saveTo('/api/records',body))return;
  closeInterviewForm();
  toast(id?'Interview updated':'Interview added');
  loadInterviews();
}
async function deleteInterview(id){
  if(!confirm('Delete this interview?'))return;
  if(!await saveTo('/api/records',{kind:'interview',action:'delete',id}))return;
  toast('Interview deleted');
  loadInterviews();
}
const OUTCOME_BADGE={upcoming:'info',passed:'ok',rejected:'bad',offer:'ok',withdrawn:'muted'};
const SIGNAL_STATUSES=['submitted_unconfirmed','verify_needed','verify_timeout'];
async function loadInterviews(){
  let d;try{d=await(await fetch('/api/records?kind=interview')).json();}catch(e){return;}
  interviewItems=d.items||[];
  setBadge('nb-interviews',interviewItems.length);
  const b=document.getElementById('interviewsb');
  const note=document.getElementById('interviewsNote');
  if(!interviewItems.length){
    if(note)note.style.display='block';
    const signal=[...document.querySelectorAll('#histb tr.approw')]
      .filter(r=>SIGNAL_STATUSES.includes(r.dataset.status)).slice(0,15);
    b.innerHTML=signal.length?signal.map(r=>
      '<tr><td>'+esc(r.dataset.companyDisplay||r.dataset.company||'')+'</td><td>'+esc(trunc(r.dataset.title||'',55))+'</td>'
      +'<td class="sec-note">closest signal</td><td class="sec-note">&mdash;</td>'
      +'<td>'+badge(r.dataset.status)+'</td><td class="sec-note">&mdash;</td><td></td></tr>').join('')
      :'<tr><td colspan=7 class=emptycell>No interviews logged yet.</td></tr>';
    return;
  }
  if(note)note.style.display='none';
  b.innerHTML=interviewItems.map(it=>
    '<tr><td>'+esc(it.company||'')+'</td><td>'+esc(trunc(it.title||'',55))+'</td><td>'+esc((it.stage||'').replace('_',' '))+'</td>'
    +'<td>'+esc(it.date||'')+'</td><td><span class="badge '+(OUTCOME_BADGE[it.outcome]||'info')+'">'+esc(it.outcome||'')+'</span></td>'
    +'<td class=detail>'+esc(trunc(it.notes||'',70))+'</td>'
    +'<td style="white-space:nowrap"><button class=chip data-id="'+esc(it.id)+'" onclick="editInterviewById(this.dataset.id)">✏</button> '
    +'<button class=chip data-id="'+esc(it.id)+'" onclick="deleteInterview(this.dataset.id)">🗑</button></td></tr>').join('');
}

/* ---------------- visa tracker (RecordStore + profile answers) ---------------- */
let visaItems=[];
function openVisaForm(rec){
  document.getElementById('visaForm').style.display='block';
  document.getElementById('vz-id').value=rec?rec.id:'';
  document.getElementById('vz-label').value=rec?(rec.label||''):'';
  document.getElementById('vz-date').value=rec?(rec.date||''):'';
  document.getElementById('vz-status').value=rec?(rec.status||'upcoming'):'upcoming';
  document.getElementById('vz-notes').value=rec?(rec.notes||''):'';
}
function closeVisaForm(){document.getElementById('visaForm').style.display='none';}
function editVisaById(id){const rec=visaItems.find(x=>x.id===id);if(rec)openVisaForm(rec);}
async function saveVisa(){
  const id=document.getElementById('vz-id').value;
  const fields={
    label:document.getElementById('vz-label').value.trim(),
    date:document.getElementById('vz-date').value,
    status:document.getElementById('vz-status').value,
    notes:document.getElementById('vz-notes').value.trim(),
  };
  if(!fields.label){toast('Milestone name is required');return;}
  const body=id?{kind:'visa',action:'update',id,fields}:{kind:'visa',action:'add',fields};
  if(!await saveTo('/api/records',body))return;
  closeVisaForm();
  toast(id?'Milestone updated':'Milestone added');
  loadVisa();
}
async function deleteVisa(id){
  if(!confirm('Delete this milestone?'))return;
  if(!await saveTo('/api/records',{kind:'visa',action:'delete',id}))return;
  toast('Milestone deleted');
  loadVisa();
}
/* ---------------- job filters ---------------- */
let jf={companies:[],skipped:[],known:[]};
async function loadFilters(){
  try{jf=await(await fetch('/api/job-filter')).json();}
  catch(e){document.getElementById('jfskipped').textContent='The dashboard is not answering. Reload the page.';return;}
  document.getElementById('jfdamaged').style.display=jf.damaged?'':'none';
  document.getElementById('jfon').checked=jf.on;
  const read=document.getElementById('jfread');read.checked=jf.read;read.disabled=!jf.on;
  document.getElementById('jfknown').innerHTML=jf.known.map(n=>'<option value="'+esc(n)+'">').join('');
  document.getElementById('jfcount').textContent=jf.companies.length;
  document.getElementById('jfskipcount').textContent=jf.total;
  renderCompanies();
  document.getElementById('jfskipped').innerHTML=jf.skipped.map(s=>
    '<div class=jf-row><div><b>'+esc(s.company)+'</b> '+esc(s.title)+'<br><span class=sec-note>'+esc(s.why)+'</span></div>'
    +(/^https?:/.test(s.url)?'<a class="btn btn-soft btn-sm" target=_blank rel=noopener href="'+esc(s.url)+'">View job</a>':'')
    +'<button class="btn btn-soft btn-sm" data-url="'+esc(s.url)+'" data-ask="Apply to this job anyway?" onclick=retryOne(this)>Apply anyway</button></div>').join('')
    +(jf.total>jf.skipped.length?'<div class=sec-note style="padding-top:10px">Showing the newest '+jf.skipped.length+' of '+jf.total+'.</div>':'')
    ||'Nothing skipped yet. Jobs the filter leaves out are listed here with the reason.';
}
function renderCompanies(){
  const q=document.getElementById('jfq').value.toLowerCase().replace(/[^\p{L}\p{N}]+/gu,'');
  document.getElementById('jfcompanies').innerHTML=jf.companies.filter(c=>(c.id+' '+c.name.toLowerCase().replace(/[^\p{L}\p{N}]+/gu,'')).includes(q)).map(c=>
    '<button class="chip" title="Unblock" data-id="'+esc(c.id)+'" data-name="'+esc(c.name)+'" onclick=unblockCompany(this)>'+esc(c.name)+' &#10005;</button>').join('')
    ||'<span class=sec-note>'+(q?'No blocked company matches.':'No company is blocked.')+'</span>';
}
async function setFilter(key,box){
  await saveTo('/api/job-filter',{action:'set',key,on:box.checked});
  loadFilters();
}
async function blockCompany(){
  const i=document.getElementById('jfadd'),company=i.value.trim();if(!company)return;
  if(await saveTo('/api/job-filter',{action:'block',company})){i.value='';toast(company+' is blocked');}
  loadFilters();
}
async function unblockCompany(b){
  if(!confirm('Unblock '+b.dataset.name+'? The bot may apply to its jobs again.'))return;
  if(await saveTo('/api/job-filter',{action:'unblock',company:b.dataset.id}))toast(b.dataset.name+' is unblocked');
  loadFilters();
}
async function loadVisa(){
  let d;try{d=await(await fetch('/api/records?kind=visa')).json();}catch(e){return;}
  visaItems=d.items||[];
  setBadge('nb-visa',visaItems.length);
  const b=document.getElementById('visab');
  if(!visaItems.length){b.innerHTML='<tr><td colspan=5 class=emptycell>No timeline entries yet.</td></tr>';return;}
  b.innerHTML=visaItems.map(it=>
    '<tr><td>'+esc(it.label||'')+'</td><td>'+esc(it.date||'')+'</td>'
    +'<td><span class="badge '+(it.status==='done'?'ok':'info')+'">'+esc(it.status||'')+'</span></td>'
    +'<td class=detail>'+esc(it.notes||'')+'</td>'
    +'<td style="white-space:nowrap"><button class=chip data-id="'+esc(it.id)+'" onclick="editVisaById(this.dataset.id)">✏</button> '
    +'<button class=chip data-id="'+esc(it.id)+'" onclick="deleteVisa(this.dataset.id)">🗑</button></td></tr>').join('');
}
const VISA_KEYWORDS=['sponsor','visa','citizen','opt','h1b','h-1b','green card','authorization','work auth'];
const VISA_LABELS={'work authorization':'Authorized to work','require sponsorship':'Requires sponsorship (standard)',
  'require sponsorship broad':'Broad sponsorship phrasing','us citizen':'U.S. citizen'};
function visaLabel(q){
  const key=(q||'').toLowerCase().trim();
  if(VISA_LABELS[key])return VISA_LABELS[key];
  return (q||'').replace(/\b\w/g,c=>c.toUpperCase());
}
function visaRow(it){
  return '<div class=drawer-row data-m="'+esc(it.match)+'"><span class=k>'+esc(visaLabel(it.question))+'</span>'
    +'<span style="display:flex;gap:10px;align-items:flex-start"><span class=v style="white-space:pre-wrap">'+esc(it.answer)+'</span>'
    +'<button class=chip style="padding:2px 9px;font-size:12px" onclick="editVisaAnswer(this)">Edit</button></span></div>';
}
function editVisaAnswer(btn){
  const row=btn.closest('.drawer-row'),cur=row.querySelector('.v').textContent,label=row.querySelector('.k').textContent;
  row.style.display='block';
  row.innerHTML='<span class=k>'+esc(label)+'</span>'
    +'<textarea class=in style="width:100%;min-height:64px;resize:vertical;margin:8px 0"></textarea>'
    +'<div style="display:flex;gap:8px;align-items:center"><button class="btn btn-primary btn-sm" onclick="saveVisaAnswer(this)">Save</button>'
    +'<button class=chip onclick="loadVisaProfile()">Cancel</button><span class=sec-note></span></div>';
  const ta=row.querySelector('textarea');ta.setAttribute('aria-label',label);ta.value=cur;ta.focus();
}
async function saveVisaAnswer(btn){
  const row=btn.closest('.drawer-row'),note=row.querySelector('.sec-note');
  btn.disabled=true;note.textContent='Saving…';
  let d;
  try{d=await(await fetch('/api/profile-answer',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({match:row.dataset.m,answer:row.querySelector('textarea').value})})).json();}
  catch(e){d={ok:false,error:'Could not reach the server.'};}
  if(!d.ok){btn.disabled=false;note.textContent=d.error||'Could not save.';return;}
  toast('Answer saved');loadVisaProfile();
}
async function loadVisaProfile(){
  let d;try{d=await(await fetch('/api/learned')).json();}catch(e){return;}
  const items=(d.items||[]).filter(it=>it.source==='profile'
    &&VISA_KEYWORDS.some(k=>(it.question||'').toLowerCase().includes(k)));
  const el=document.getElementById('visaProfile');
  el.innerHTML=items.length?items.map(visaRow).join('')
    :'<span class="sec-note">No sponsorship/visa answers found in profile.yaml.</span>';
  const sponsor=items.find(it=>(it.question||'').toLowerCase().trim()==='require sponsorship');
  const sb=document.getElementById('sponsorBadge');
  if(sponsor){
    const yes=(sponsor.answer||'').toLowerCase().startsWith('y');
    sb.style.display='inline-flex';
    sb.className='badge '+(yes?'warn':'ok');
    sb.textContent=yes?'Sponsorship required':'No sponsorship needed';
  } else sb.style.display='none';
}

/* ---------------- resume versions / cover letters (DocumentRegistry) ---------------- */
let docItems={resume:[],cover_letter:[]};
async function loadDocuments(kind){
  let d;try{d=await(await fetch('/api/documents?kind='+kind)).json();}catch(e){return;}
  docItems[kind]=d.items||[];
  const tbodyId=kind==='resume'?'resumesb':'coverlettersb';
  const badgeId=kind==='resume'?'nb-resumes':'nb-coverletters';
  setBadge(badgeId,docItems[kind].length);
  const b=document.getElementById(tbodyId);
  if(!docItems[kind].length){b.innerHTML=emptyState('No files found','Nothing matching this in your repo yet.','\u{1F4C4}');return;}
  b.innerHTML=docItems[kind].map((f,i)=>{
    const ext=(f.filename.split('.').pop()||'').toUpperCase();
    return '<div class="card card-pad" style="display:flex;gap:14px;align-items:flex-start">'
      +'<div style="width:40px;height:40px;border-radius:8px;background:var(--brand-bg);color:var(--brand);'
      +'display:grid;place-items:center;font-size:10px;font-weight:800;flex:none">'+esc(ext)+'</div>'
      +'<div style="flex:1;min-width:0">'
      +'<div class=filterbar style="margin:0 0 2px">'
      +'<b style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(f.filename)+'</b>'
      +(f.in_use?'<span class="badge ok">in use by bot</span>':f.active?'<span class="badge info">favorite</span>':'')+'</div>'
      +'<div class="sec-note" style="margin-bottom:8px">'+fmtSize(f.size)+' &middot; '+fmtAge(f.modified)+'</div>'
      +'<input class=in style="width:100%;margin-bottom:6px" placeholder="Tag (e.g. Backend-focused)" value="'+esc(f.tag)+'" '
      +'onchange="annotateDocAt(\''+kind+'\','+i+',{tag:this.value})">'
      +'<input class=in style="width:100%;margin-bottom:8px" placeholder="Notes" value="'+esc(f.notes)+'" '
      +'onchange="annotateDocAt(\''+kind+'\','+i+',{notes:this.value})">'
      +'<label style="font-size:12px;color:var(--tx-mut);display:flex;align-items:center;gap:6px;cursor:pointer">'
      +'<input type=checkbox '+(f.active?'checked':'')+' onchange="setActiveDoc(\''+kind+'\','+i+',this.checked)"> mark as favorite</label>'
      +'</div></div>';}).join('');
}
function fmtSize(bytes){
  if(!bytes)return '0 KB';
  return bytes>=1e6?(bytes/1e6).toFixed(1)+' MB':Math.round(bytes/1024)+' KB';
}
function fmtAge(iso){
  if(!iso)return '';
  const days=(Date.now()-new Date(iso).getTime())/86400000;
  return days<1?'today':days<2?'1d ago':Math.round(days)+'d ago';
}
async function annotateDocAt(kind,idx,fields){
  const f=docItems[kind][idx];if(!f)return;
  if(!await saveTo('/api/documents',{kind,filename:f.filename,fields}))return;
  toast('Saved');
  return true;
}
async function setActiveDoc(kind,idx,active){
  if(!await annotateDocAt(kind,idx,{active}))return;
  toast(active?'Marked active':'Unmarked');
  loadDocuments(kind);
}

/* ---------------- polling / badges ---------------- */
function setBadge(id,n){const el=document.getElementById(id);if(el)el.textContent=n;}
const ATTN_STATUSES=['verify_needed','verify_timeout','captcha_blocked'];
async function poll(){
  let d;try{d=await (await fetch('/api/status')).json();}catch(e){return;}
  renderAsk(d.pending);
  updateExpand(d);
  updateMygh(d);
  lastSummary={...d.summary,interviews:d.interviews,offers:d.offers,questions:d.questions,ready:d.ready};
  renderDashboard();
  const q=document.getElementById('queueb');
  q.innerHTML=d.queue.length?d.queue.map(liveRow).join(''):'<div class=emptycell>Nothing queued yet.</div>';
  renderLiveStats(d.queue,d.queue_total);
  filterLive();
  setTbodyHTML('histb', d.history_html);
  filterHist();
  setTbodyHTML('myghhistb', d.mygh_history_html||'<tr><td colspan=9 class=emptycell>No MyGreenhouse applications yet.</td></tr>');
  filterMyghHist();
  appsSort={col:null,dir:1};
  setBadge('nb-apps',d.summary.total);
  setBadge('nb-live',d.queue_total);
  setBadge('nb-answers',d.learned);
  setBadge('nb-needs',d.questions+d.ready);
  setBadge('nb-interviews',d.interviews);
  setBadge('nb-visa',d.visa);
  setBadge('nb-resumes',d.resumes);
  setBadge('nb-coverletters',d.cover_letters);
  loadReality();
}

/* ---------------- saved answers ---------------- */
let learnedItems=[];
async function loadLearned(){
  const b=document.getElementById('learnedb');
  b.innerHTML='<tr><td colspan=3 class=emptycell><span class=spin></span> loading…</td></tr>';
  let d;try{d=await(await fetch('/api/learned')).json();}catch(e){b.innerHTML='<tr><td colspan=3 class=emptycell>Error loading.</td></tr>';return;}
  learnedItems=d.items||[];
  const bank=learnedItems.filter(it=>(it.source||'')==='bank').length;
  const saved=learnedItems.filter(it=>(it.source||'learned')==='learned').length;
  const profile=learnedItems.filter(it=>(it.source||'')==='profile').length;
  document.getElementById('answerstats').innerHTML=
    statTile('var(--ok)',bank,'Bank rules')+statTile('var(--info)',saved,'Learned while applying')+statTile('var(--warn)',profile,'Profile answers');
  const answered=learnedItems.length, open=lastSummary.questions||0, universe=answered+open;
  const pct=universe?Math.round(100*answered/universe):100;
  document.getElementById('coverageCard').style.display='block';
  document.getElementById('coveragePct').textContent=pct+'% covered';
  document.getElementById('coverageBar').style.width=Math.max(pct,2)+'%';
  document.getElementById('coverageNote').textContent=
    answered+' distinct answer(s) cover '+pct+'% of the '+universe+' unique field(s) the bot has encountered; '+open+' still open.';
  renderLearned();
}
function renderLearned(){
  const q=(document.getElementById('learnedq').value||'').toLowerCase();
  const rows=learnedItems.filter(it=>!q||(((it.question||'')+' '+(it.answer||'')).toLowerCase().includes(q)));
  document.getElementById('learnedcount').textContent='('+learnedItems.length+(q?' · '+rows.length+' shown':'')+')';
  const b=document.getElementById('learnedb');
  if(!learnedItems.length){b.innerHTML='<tr><td colspan=3 class=emptycell>No saved answers yet.</td></tr>';return;}
  if(!rows.length){b.innerHTML='<tr><td colspan=3 class=emptycell>No match.</td></tr>';return;}
  b.innerHTML=rows.slice(0,600).map(it=>{
    const m=esc(it.match||'');
    const src=it.source||'learned';
    const badge=src==='bank'?'<span class="badge ok">Bank</span>':
                src==='profile'?'<span class="badge warn">Profile</span>':
                src==='choice'?'<span class="badge info">Form choice</span>':
                src==='confirmed'?'<span class="badge warn">'+esc(it.company||'One company')+' only</span>':
                '<span class="badge info">Saved</span>';
    const qtext=esc(it.question||it.match||'');
    const qcell='<td class=detail>'+badge+' '+qtext
      +' <button class=chip style="padding:1px 6px;font-size:11px" data-q="'+qtext+'" '
      +'onclick="copyText(this,this.dataset.q)" title="Copy question">📋</button></td>';
    if(it.readonly){
      return '<tr>'+qcell+'<td class=detail style="white-space:pre-wrap">'+esc(it.answer||'')+'</td>'
        +'<td class="sec-note" style="white-space:nowrap;vertical-align:top">profile.yaml</td></tr>';}
    return '<tr>'+qcell
      +'<td><textarea class=in data-m="'+m+'" style="width:100%;min-height:46px;resize:vertical">'+esc(it.answer||'')+'</textarea></td>'
      +'<td style="white-space:nowrap;vertical-align:top"><button class=chip onclick="saveLearned(this)">Save</button> '
      +'<button class=chip onclick="delLearned(this)">🗑</button></td></tr>';}).join('');}
async function saveLearned(btn){
  const ta=btn.closest('tr').querySelector('textarea');
  btn.textContent='…';btn.disabled=true;
  if(!await saveTo('/api/learned',{action:'edit',match:ta.dataset.m,answer:ta.value})){btn.textContent='Save';btn.disabled=false;return;}
  btn.textContent='✓ saved';toast('Answer saved');setTimeout(()=>{btn.textContent='Save';btn.disabled=false;},1200);}
async function delLearned(btn){
  const tr=btn.closest('tr'),m=tr.querySelector('textarea').dataset.m;
  if(!confirm('Delete this saved answer? It will no longer be reused.'))return;
  if(!await saveTo('/api/learned',{action:'delete',match:m}))return;
  tr.remove();learnedItems=learnedItems.filter(it=>(it.match||'')!==m);
  document.getElementById('learnedcount').textContent='('+learnedItems.length+')';
  toast('Answer deleted');}

/* ---------------- init ---------------- */
showView(localStorage.getItem('view')||'dashboard');
poll();setInterval(poll,3000);
selectWin('All');   // always warm the Find & Apply scan in the background
</script></body></html>"""
