"""Interactive web control center for the application bot.

One page to drive everything:
  • FILTERS — time window (1h … 30d / All), ATS source (Greenhouse / Lever /
    Ashby), keyword (title+company), location, and sort. All applied live.
  • FIND & APPLY — see matching positions you haven't applied to, tick them,
    choose a submit mode (Dry-run / Auto-submit / use settings default), and
    Apply. A single background worker opens Chrome and applies one at a time
    (so security-code emails never collide), driving the same fill+submit+verify
    pipeline as the CLI, with the right filler per ATS.
  • QUEUE — live status of in-flight/queued applications.
  • HISTORY — every application so far, filterable by status + text.

    python -m src.main --dashboard            # http://localhost:8000
    python -m src.main --dashboard 8080       # custom port

No external web framework — stdlib http.server + one worker thread.
"""
from __future__ import annotations

import errno
import html
import http.server
import json
import math
import queue
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .discover import age_hours, discover_all
from .learned import LearnedAnswers
from .match import score_match
from .tracker import Tracker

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
    "error": ("Error", "err"),
}
SUCCESS = ("submitted", "submitted_unconfirmed")
PENDING = ("verify_needed", "verify_timeout", "captcha_blocked")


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


def _submit_flag(mode: str):
    """UI submit-mode string -> applier override (None = use settings.yaml)."""
    return {"dry": False, "submit": True}.get(mode, None)


# ----------------------------------------------------------------- apply engine
class Engine:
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
        self.q: "queue.Queue" = queue.Queue()
        self.learned = LearnedAnswers(cfg.root / "config" / "learned_answers.json")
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
        threading.Thread(target=self._worker, daemon=True).start()
        threading.Thread(target=self._refresher, daemon=True).start()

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

    # --- MyGreenhouse source (sign in → search → queue jobs) -------------------
    def start_mygreenhouse(self, query: str = "financial", submit_mode: str = "default") -> bool:
        if self.mygh_state == "running":
            return False
        self.mygh_state = "running"
        self.mygh_msg = f"Signing in to MyGreenhouse and searching '{query}'…"
        threading.Thread(target=self._mygh_worker, args=(query, submit_mode), daemon=True).start()
        return True

    def _mygh_worker(self, query: str, submit_mode: str) -> None:
        from playwright.sync_api import sync_playwright
        from .mygreenhouse import MyGreenhouse
        from .email_verify import EmailCodeFetcher
        from .apply import GreenhouseApplier
        try:
            mg = MyGreenhouse(self.cfg, EmailCodeFetcher(self.cfg))
            urls: list[str] = []
            with sync_playwright() as pw:
                browser = GreenhouseApplier(self.cfg, self.llm)._launch_browser(pw)
                page = browser.new_page()
                try:
                    if mg.login(page):
                        urls = mg.harvest(page, query=query)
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
            if not urls:
                self.mygh_msg = f"Signed in, but found 0 jobs for '{query}'."
                self.mygh_state = "done"
                return
            n = self.enqueue_urls(urls, submit_mode)
            self.mygh_msg = f"✓ Queued {n} MyGreenhouse job(s) for '{query}' — applying below."
            self.mygh_state = "done"
        except Exception as exc:  # noqa: BLE001
            self.mygh_msg = f"MyGreenhouse failed: {type(exc).__name__}: {exc}"
            self.mygh_state = "error"

    # --- ask the user (web) ----------------------------------------------------
    def web_ask(self, question, options, company, role):
        """Called by the worker for an unknown question: surface it to the UI and
        block (up to ask_timeout) until the user answers via POST /api/answer.
        Returns the answer (None on timeout → bot falls back to a safe default)."""
        self._pending_answer = None
        self._pending_event.clear()
        self.pending = {"question": question, "options": list(options or []),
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
                  only_dry: bool = False) -> dict:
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
        ats_set = {a for a in (ats or []) if a} or None
        ql, locl = q.lower().strip(), loc.lower().strip()
        out, older, dry_count = [], 0, 0
        by_ats = {"greenhouse": 0, "lever": 0, "ashby": 0}
        DONE = ("submitted", "submitted_unconfirmed")
        SKIP = ("skipped_no_form", "skipped_unavailable", "skipped_irrelevant", "skipped_captcha")
        for j in cache:
            st = self.status.get(j.key, {}).get("state")   # this session's queue state
            prev = prev_status.get(j.key)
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
            if ats_set and j.ats not in ats_set:
                continue
            comp = j.company_name or j.company
            if ql and ql not in f"{j.title} {comp}".lower():
                continue
            if locl and locl not in (j.location or "").lower():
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
                "score": score_match(j, self.cfg.profile),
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
        return {"jobs": out, "count": len(out), "older": older, "by_ats": by_ats,
                "dry_count": dry_count,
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
                self.status[k] = {"state": "queued", "detail": f"waiting… ({submit_mode})",
                                  "company": job.company_name or job.company,
                                  "title": job.title, "ats": job.ats, "ts": time.time()}
                self.q.put(job)
                n += 1
        return n

    def enqueue_urls(self, urls: list[str], submit_mode: str = "default") -> int:
        """Re-apply past applications by URL (the Retry button in History). Rebuilds
        the Job from its URL since it's usually not in the current scan cache. The
        worker re-applies anything that wasn't truly submitted."""
        from .main import single_job_from_url
        n = 0
        with self._lock:
            for url in urls:
                if not url:
                    continue
                try:
                    job = single_job_from_url(url)
                except Exception:  # noqa: BLE001
                    continue
                k = job.key
                if self.status.get(k, {}).get("state") in ("queued", "applying"):
                    continue
                self._cache_by_key[k] = job
                self.submit_mode[k] = submit_mode
                self.status[k] = {"state": "queued", "detail": f"retry queued… ({submit_mode})",
                                  "company": job.company_name or job.company,
                                  "title": job.title, "ats": getattr(job, "ats", ""),
                                  "ts": time.time()}
                self.q.put(job)
                n += 1
        return n

    def _set(self, key, state, detail, job):
        self.status[key] = {"state": state, "detail": detail,
                            "company": job.company_name or job.company,
                            "title": job.title, "ats": getattr(job, "ats", ""),
                            "ts": time.time()}

    def _worker(self):
        from .apply import applier_for
        from .excel_log import log_application
        tracker = Tracker(self.db, retry_dry_run=self.cfg.auto_submit)
        excel = self.cfg.root / "applications.xlsx"
        while True:
            job = self.q.get()
            try:
                mode = self.submit_mode.get(job.key, "default")
                override = _submit_flag(mode)
                # The user explicitly enqueued this, so always (re)apply — EXCEPT
                # never re-submit one that already truly went through (avoid dups).
                if self._prev_statuses().get(job.key) in ("submitted", "submitted_unconfirmed"):
                    self._set(job.key, "skipped_irrelevant",
                              "already submitted — skipped to avoid a duplicate", job)
                    continue
                self._set(job.key, "applying", f"opening Chrome… ({mode})", job)
                try:
                    status, detail = applier_for(
                        job, self.cfg, self.llm, submit_override=override,
                        ask_fn=self.web_ask).apply(job)
                except Exception as exc:  # noqa: BLE001
                    status, detail = "error", f"{type(exc).__name__}: {exc}"
                tracker.record(job, status, detail)
                log_application(excel, job, status, datetime.now(), detail)
                self._set(job.key, status, detail, job)
            finally:
                self.q.task_done()

    def queue_view(self) -> list[dict]:
        items = [{"key": k, **v} for k, v in self.status.items()]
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
            "SELECT company, title, url, status, detail, COALESCE(attempts,1) att, ts "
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
    for r in rows:
        try:
            if (datetime.fromisoformat(str(r["ts"]).replace(" ", "T")).date() == today
                    and r["status"] in SUCCESS):
                todn += 1
        except Exception:  # noqa: BLE001
            pass
    return {
        "submitted": sum(counts.get(s, 0) for s in SUCCESS), "today": todn,
        "pending": sum(counts.get(s, 0) for s in PENDING),
        "errors": counts.get("error", 0),
        "skipped": sum(v for k, v in counts.items() if k.startswith("skipped")),
        "total": len(rows),
    }


def _history_rows_html(rows: list[dict]) -> str:
    out = ""
    for r in rows:
        lbl, cls = STATUS_META.get(r["status"], (r["status"], "info"))
        att = f'<span class="att">×{r["att"]}</span>' if r["att"] > 1 else ""
        url = r["url"] or ""
        link = f'<a href="{html.escape(url)}" target="_blank">↗</a>' if url else ""
        # Anything not truly submitted can be re-applied.
        retry = ""
        if url and r["status"] not in SUCCESS:
            retry = (f'<button class="chip rbtn" data-url="{html.escape(url)}" '
                     f'onclick="retryOne(this)" title="Re-apply to this job">↻ retry</button>')
        out += (f"<tr class='search' data-status='{html.escape(r['status'])}'>"
                f"<td>{_ts_ago(r['ts'])}</td>"
                f"<td>{html.escape(r['company'] or '')}</td>"
                f"<td>{html.escape(r['title'] or '')}</td>"
                f"<td><span class='badge {cls}'>{html.escape(lbl)}</span>{att}</td>"
                f"<td class='detail'>{html.escape((r['detail'] or '')[:120])}</td>"
                f"<td style='white-space:nowrap'>{link} {retry}</td></tr>")
    return out or "<tr><td colspan=6 class=empty>No applications yet.</td></tr>"


# ----------------------------------------------------------------------- server
def serve(cfg, llm, port: int = 8000) -> None:
    engine = Engine(cfg, llm)
    db = cfg.root / "applied.sqlite3"
    default_submit = bool(cfg.auto_submit)
    mode = "AUTO-SUBMIT" if default_submit else "DRY-RUN"
    relevance = bool(cfg.llm("relevance_filter", True))

    class Handler(http.server.BaseHTTPRequestHandler):
        def _send(self, body: bytes, ctype="text/html; charset=utf-8", code=200):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(json.dumps(obj).encode(), "application/json", code)

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/api/discover"):
                qs = parse_qs(urlparse(self.path).query)
                try:
                    hours = float(qs.get("hours", ["24"])[0])
                    ats = [a for a in qs.get("ats", [""])[0].split(",") if a]
                    self._json(engine.list_jobs(
                        hours, ats=ats, q=qs.get("q", [""])[0], loc=qs.get("loc", [""])[0],
                        sort=qs.get("sort", ["match"])[0],
                        refresh=qs.get("refresh", ["0"])[0] == "1",
                        only_dry=qs.get("dry", ["0"])[0] == "1"))
                except Exception as exc:  # noqa: BLE001
                    self._json({"error": str(exc)}, 500)
                return
            if self.path.startswith("/api/status"):
                rows = _history(db)
                self._json({"summary": _summary(rows), "queue": engine.queue_view(),
                            "history_html": _history_rows_html(rows),
                            "pending": engine.pending, "learned": len(engine.learned),
                            "boards": engine.nboards,
                            "expand": {"state": engine.expand_state,
                                       "msg": engine.expand_msg},
                            "mygh": {"state": engine.mygh_state,
                                     "msg": engine.mygh_msg}})
                return
            if self.path.startswith("/api/learned"):
                self._json({"items": engine.learned.all()})
                return
            if self.path in ("/", "/index.html"):
                self._send(_PAGE.format(
                    mode=html.escape(mode), boards=engine.nboards,
                    gh=engine.board_counts["greenhouse"], lever=engine.board_counts["lever"],
                    ashby=engine.board_counts["ashby"],
                    relevance="on" if relevance else "off",
                    default_submit="true" if default_submit else "false",
                    windows=_window_buttons(), ats_toggles=_ats_toggles(),
                    sort_opts=_sort_options()).encode())
                return
            self.send_error(404)

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length", 0))
            try:
                data = json.loads(self.rfile.read(n) or b"{}") if n else {}
            except Exception:  # noqa: BLE001
                data = {}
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
            if self.path == "/api/expand-boards":
                started = engine.start_expand()
                self._json({"started": started, "state": engine.expand_state,
                            "msg": engine.expand_msg})
                return
            if self.path == "/api/retry":
                try:
                    n = engine.enqueue_urls(data.get("urls", []), data.get("submit", "default"))
                    self._json({"queued": n})
                except Exception as exc:  # noqa: BLE001
                    self._json({"error": str(exc)}, 500)
                return
            if self.path == "/api/mygreenhouse":
                started = engine.start_mygreenhouse(
                    str(data.get("query") or "financial").strip() or "financial",
                    data.get("submit", "default"))
                self._json({"started": started, "state": engine.mygh_state,
                            "msg": engine.mygh_msg})
                return
            if self.path == "/api/learned":
                act = data.get("action")
                if act == "edit":
                    ok = engine.learned.update(data.get("match", ""), data.get("answer", ""))
                elif act == "delete":
                    ok = engine.learned.delete(data.get("match", ""))
                else:
                    ok = False
                self._json({"ok": ok, "count": len(engine.learned)})
                return
            self.send_error(404)

        def log_message(self, *a):
            pass

    srv = None
    for p in range(port, port + 10):   # auto-fall-back if the port is taken
        try:
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", p), Handler)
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
    print(f"\n📊 Control center:  http://localhost:{port}")
    print(f"    Default mode: {mode}  ·  {engine.nboards} boards "
          f"(GH {engine.board_counts['greenhouse']} / Lever {engine.board_counts['lever']} "
          f"/ Ashby {engine.board_counts['ashby']})  ·  Ctrl+C to stop\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 Dashboard stopped.")
    finally:
        srv.server_close()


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


_PAGE = r"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Autojob — Control Center</title><style>
:root{{--bg:#0f1115;--panel:#181b22;--line:#262b35;--txt:#e6e9ef;--mut:#8a93a6;--acc:#58a6ff}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--txt);
font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}}
header{{padding:16px 26px;border-bottom:1px solid var(--line);display:flex;
justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px}}
h1{{margin:0;font-size:19px}}h1 span{{color:var(--mut);font-weight:400;font-size:13px}}
.pill{{font-size:12px;color:var(--mut);border:1px solid var(--line);padding:4px 10px;border-radius:20px}}
.wrap{{padding:20px 26px;max-width:1280px;margin:0 auto}}
h2{{font-size:13px;text-transform:uppercase;letter-spacing:.05em;color:var(--mut);margin:24px 0 10px}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(108px,1fr));gap:11px}}
.card{{background:var(--panel);border:1px solid var(--line);border-radius:11px;padding:13px;text-align:center}}
.card .num{{font-size:25px;font-weight:700}}.card .lbl{{color:var(--mut);font-size:11px;text-transform:uppercase;margin-top:4px}}
.card.ok .num{{color:#3fb950}}.card.warn .num{{color:#d29922}}.card.err .num{{color:#f85149}}
.card.info .num{{color:var(--acc)}}.card.muted .num{{color:var(--mut)}}
.panel{{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:14px}}
.frow{{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:7px 0}}
.flabel{{font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--mut);width:74px;flex:none}}
.chip{{background:#11141a;border:1px solid var(--line);color:var(--txt);padding:7px 13px;
border-radius:8px;cursor:pointer;font-size:13.5px;font-weight:600}}
.chip:hover{{border-color:var(--acc)}}.chip.on{{background:var(--acc);color:#04101f;border-color:var(--acc)}}
input.in,select.in{{padding:8px 11px;background:#11141a;border:1px solid var(--line);
border-radius:8px;color:var(--txt);font-size:13.5px}}input.in{{min-width:200px;flex:1}}
.btn{{background:var(--acc);color:#04101f;border:0;padding:10px 18px;border-radius:9px;cursor:pointer;font-weight:700;font-size:14px}}
.btn:disabled{{opacity:.45;cursor:default}}.btn.ghost{{background:transparent;color:var(--txt);border:1px solid var(--line)}}
.seg{{display:inline-flex;border:1px solid var(--line);border-radius:8px;overflow:hidden}}
.seg button{{background:#11141a;border:0;color:var(--txt);padding:7px 13px;cursor:pointer;font-size:13px;font-weight:600}}
.seg button.on{{background:var(--acc);color:#04101f}}
table{{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:11px;overflow:hidden;margin-top:10px}}
th,td{{padding:10px 12px;text-align:left;border-bottom:1px solid var(--line);font-size:13.5px;vertical-align:top}}
th{{color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.05em}}
tr:last-child td{{border-bottom:none}}td.detail{{color:var(--mut);max-width:300px}}
.empty{{text-align:center;color:var(--mut);padding:32px}}
.badge{{padding:3px 9px;border-radius:20px;font-size:12px;font-weight:600;white-space:nowrap}}
.badge.ok{{background:#15301c;color:#3fb950}}.badge.warn{{background:#332806;color:#d29922}}
.badge.err{{background:#3a1414;color:#f85149}}.badge.info{{background:#0d2741;color:var(--acc)}}
.badge.muted{{background:#23272f;color:var(--mut)}}
.atsb{{font-size:10.5px;padding:2px 7px;border-radius:5px;background:#23272f;color:var(--mut);text-transform:uppercase;letter-spacing:.03em}}
.att{{color:var(--mut);font-size:11px;margin-left:5px}}a{{color:var(--acc);text-decoration:none}}
.muted{{color:var(--mut)}}.note{{color:var(--mut);font-size:13px;margin:8px 0}}
.spin{{display:inline-block;width:11px;height:11px;border:2px solid var(--mut);border-top-color:var(--acc);border-radius:50%;animation:s .7s linear infinite;vertical-align:-1px}}
@keyframes s{{to{{transform:rotate(360deg)}}}}
</style></head><body>
<header><h1>Autojob — Control Center <span>· Greenhouse · Lever · Ashby</span></h1>
<div class=frow><span class=pill id=modepill>default: {mode}</span>
<span class=pill id=boardpill>{boards} boards</span><span class=pill>relevance gate: {relevance}</span></div></header>
<div class=wrap>

<div class=cards id=cards></div>

<div id=askbox style="display:none;background:#332806;border:1px solid #d29922;border-radius:12px;padding:16px;margin-top:14px">
  <div style="font-weight:700;color:#f0c552">❓ The bot needs your answer to keep going</div>
  <div class=note id=askq style="color:#f6e7c0;margin:8px 0"></div>
  <div class=note id=askopts style="color:#d29922"></div>
  <div class=frow><input class=in id=askinput placeholder="Type the answer…" style="min-width:340px"
    onkeydown="if(event.key=='Enter')sendAnswer()">
    <button class=btn onclick=sendAnswer()>Save &amp; continue</button>
    <span class=muted id=asknote></span></div>
  <div class=note style="color:#bfa46a">Saved answers go to config/learned_answers.json and are reused automatically next time.</div>
</div>

<h2>Job sources</h2>
<div class=panel>
  <div class=frow><span class=flabel>Boards scan</span>
    <span class=muted>Default — scan your company boards (use Filters + Find &amp; apply below).</span></div>
  <div class=frow><span class=flabel>MyGreenhouse</span>
    <input class=in id=myghq value="financial" style="max-width:200px">
    <button class="btn" id=myghbtn onclick=runMygh()>🔐 Apply from MyGreenhouse</button>
    <span class=muted id=myghnote>Signs in to my.greenhouse.io (code via Gmail), searches past-day jobs, queues them. Respects the Submit mode below.</span></div>
</div>

<h2>Filters</h2>
<div class=panel>
  <div class=frow><span class=flabel>Posted in</span>{windows}</div>
  <div class=frow><span class=flabel>Source</span>{ats_toggles}
    <span class=flabel style="width:auto;margin-left:14px">Sort</span>
    <select class=in id=sort onchange=reload()>{sort_opts}</select></div>
  <div class=frow><span class=flabel>Keyword</span>
    <input class=in id=q placeholder="title or company contains…" oninput=debounce()>
    <input class=in id=loc placeholder="location contains… (e.g. Remote, Dallas)" oninput=debounce()>
    <button class="btn ghost" onclick=rescan()>↻ Rescan</button>
    <button class="btn ghost" id=expandbtn onclick=expandBoards()>➕ Find new companies</button>
    <span class=muted id=expandnote style="margin-left:6px"></span></div>
</div>

<h2>Find &amp; apply</h2>
<div class=note id=findnote>Pick a “Posted in” window to load positions you haven't applied to yet.</div>
<div class=panel>
  <div class=frow>
    <span class=flabel>Submit</span>
    <span class=seg id=submitseg>
      <button data-m=dry class=on onclick="pickSubmit(this)">Dry-run</button>
      <button data-m=submit onclick="pickSubmit(this)">Auto-submit</button>
      <button data-m=default onclick="pickSubmit(this)">Use default</button>
    </span>
    <button class=btn id=applybtn onclick=applySel() disabled>Apply to selected</button>
    <label class=muted><input type=checkbox id=all onclick=toggleAll(this)> select all</label>
    <button class="chip" id=drybtn onclick=toggleDry() style="margin-left:auto">⟳ Dry-runs to submit</button>
  </div>
</div>
<table id=found><thead><tr><th style=width:28px></th><th>Match</th><th>Posted</th><th>Source</th><th>Company</th>
<th>Position</th><th>Location</th><th></th></tr></thead>
<tbody id=foundb><tr><td colspan=8 class=empty>No window selected.</td></tr></tbody></table>

<h2>Apply queue &amp; live status</h2>
<table><thead><tr><th>Source</th><th>Company</th><th>Position</th><th>Status</th><th>Detail</th></tr></thead>
<tbody id=queueb><tr><td colspan=5 class=empty>Nothing queued yet.</td></tr></tbody></table>

<h2>History <span class=muted style="font-weight:400;font-size:13px">— ↻ retry any application that wasn't submitted</span></h2>
<div class=frow id=histtabs>
  <button class="chip ht on" data-cat="" onclick="pickHistTab(this)">All</button>
  <button class="chip ht" data-cat="submitted" onclick="pickHistTab(this)">Submitted</button>
  <button class="chip ht" data-cat="error" onclick="pickHistTab(this)">Errors</button>
  <button class="chip ht" data-cat="skipped" onclick="pickHistTab(this)">Skipped</button>
  <button class="chip ht" data-cat="attention" onclick="pickHistTab(this)">Needs code</button>
  <button class="chip ht" data-cat="dry_run" onclick="pickHistTab(this)">Dry run</button>
  <input class=in id=histq placeholder="filter text…" oninput=filterHist() style="margin-left:auto;max-width:220px">
</div>
<table><thead><tr><th>When</th><th>Company</th><th>Position</th><th>Status</th><th>Detail</th><th></th></tr></thead>
<tbody id=histb></tbody></table>

<h2>Saved answers <span class=muted id=learnedcount></span></h2>
<div class=note>Every question the bot has answered — edit the wording or delete a bad one. Reused automatically on similar future questions (the company name fills in per application).</div>
<div class=frow>
  <input class=in id=learnedq placeholder="search saved questions / answers…" oninput=renderLearned()>
  <button class="btn ghost" onclick=loadLearned()>↻ Load saved answers</button>
</div>
<table><thead><tr><th style=width:34%>Question</th><th>Answer (editable)</th><th></th></tr></thead>
<tbody id=learnedb><tr><td colspan=3 class=empty>Click "Load saved answers" to view and edit them.</td></tr></tbody></table>
</div>

<script>
const DEFAULT_SUBMIT={default_submit};
let curH=null, curAts="", submitMode="dry", deb=null, onlyDry=false;
function esc(s){{return (s||'').replace(/[&<>"]/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c]));}}
function pickWin(btn,h){{document.querySelectorAll('.win').forEach(b=>b.classList.remove('on'));btn.classList.add('on');curH=h;reload();}}
function selectWin(label){{const b=[...document.querySelectorAll('.win')].find(x=>x.textContent.trim()===label);if(b)pickWin(b,parseFloat(b.dataset.h));}}
function pickAts(btn){{document.querySelectorAll('.ats').forEach(b=>b.classList.remove('on'));btn.classList.add('on');curAts=btn.dataset.ats;reload();}}
function pickSubmit(btn){{document.querySelectorAll('#submitseg button').forEach(b=>b.classList.remove('on'));btn.classList.add('on');submitMode=btn.dataset.m;}}
function debounce(){{clearTimeout(deb);deb=setTimeout(reload,400);}}
function rescan(){{reload(true);}}
function params(refresh){{
  const p=new URLSearchParams();p.set('hours',onlyDry?1e9:curH);p.set('ats',curAts);
  p.set('q',document.getElementById('q').value);p.set('loc',document.getElementById('loc').value);
  p.set('sort',document.getElementById('sort').value);if(refresh)p.set('refresh','1');
  if(onlyDry)p.set('dry','1');return p.toString();}}
function toggleDry(){{onlyDry=!onlyDry;const b=document.getElementById('drybtn');b.classList.toggle('on',onlyDry);
  if(onlyDry&&curH==null)curH=1e9; reload();}}
async function reload(refresh){{
  if(curH==null){{selectWin('All');return;}}  // no window yet -> default to All
  const note=document.getElementById('findnote');note.innerHTML='<span class=spin></span> scanning…';
  let d;try{{d=await (await fetch('/api/discover?'+params(refresh))).json();}}catch(e){{note.textContent='Error';return;}}
  if(d.error){{note.textContent='Error: '+d.error;return;}}
  if(d.warming){{
    note.innerHTML='<span class=spin></span> Warming up — scanning '+d.boards+' boards (first load, ~30s)…';
    document.getElementById('foundb').innerHTML='<tr><td colspan=8 class=empty>Scanning '+d.boards+' boards…</td></tr>';
    clearTimeout(window._warm);window._warm=setTimeout(()=>reload(),4000);return;}}
  document.getElementById('drybtn').textContent='⟳ Dry-runs to submit ('+(d.dry_count||0)+')';
  let msg=onlyDry
    ? (d.count+" dry-run(s) ready to submit — select them, choose Auto-submit, then Apply")
    : (d.count+" position(s) you haven't applied to · GH "+d.by_ats.greenhouse+" · Lever "+d.by_ats.lever+" · Ashby "+d.by_ats.ashby+" · scanned "+d.scanned_at);
  if(d.older&&!onlyDry)msg+=" · "+d.older+" outside this window";
  note.textContent=msg;
  const b=document.getElementById('foundb');
  if(!d.jobs.length){{b.innerHTML='<tr><td colspan=8 class=empty>No matching positions in this window.'
    +(d.older?' '+d.older+' exist outside it — widen the window or choose “All”.':'')+'</td></tr>';}}
  else b.innerHTML=d.jobs.map(j=>{{
    const inflight=(j.state=='queued'||j.state=='applying');
    const dis=inflight?'disabled':'';
    let tag='';
    if(j.state) tag=' <span class=muted>('+esc(j.state)+')</span>';
    else if(j.prev) tag=' <span class="badge warn" style="font-size:10px">'+esc(j.prev=='dry_run'?'dry-run':j.prev)+'</span>';
    const sc=j.score||0, scc=sc>=50?'ok':(sc>=30?'warn':'muted');
    return '<tr><td><input type=checkbox class=jc value="'+esc(j.key)+'" '+dis+'></td>'
      +'<td><span class="badge '+scc+'">'+sc+'</span></td>'
      +'<td>'+esc(j.age)+'</td><td><span class=atsb>'+esc(j.ats)+'</span></td>'
      +'<td>'+esc(j.company)+'</td><td>'+esc(j.title)+tag+'</td><td>'+esc(j.location)+'</td>'
      +'<td><a href="'+esc(j.url)+'" target=_blank>↗</a></td></tr>';}}).join('');
  document.getElementById('all').checked=false;syncBtn();}}
function toggleAll(c){{document.querySelectorAll('.jc:not([disabled])').forEach(x=>x.checked=c.checked);syncBtn();}}
document.addEventListener('change',e=>{{if(e.target.classList.contains('jc'))syncBtn();}});
function syncBtn(){{const n=document.querySelectorAll('.jc:checked').length;const b=document.getElementById('applybtn');
  b.disabled=!n;b.textContent=n?('Apply to '+n+' selected'):'Apply to selected';}}
async function applySel(){{
  const keys=[...document.querySelectorAll('.jc:checked')].map(x=>x.value);if(!keys.length)return;
  let m=submitMode;
  if(m=='submit'||(m=='default'&&DEFAULT_SUBMIT)){{
    if(!confirm('This will SUBMIT '+keys.length+' real application(s). Continue?'))return;}}
  document.getElementById('applybtn').disabled=true;
  await fetch('/api/apply',{{method:'POST',headers:{{'Content-Type':'application/json'}},
    body:JSON.stringify({{keys,submit:m}})}});
  setTimeout(()=>reload(),900);poll();}}
let histCat="";
const HCAT={{submitted:s=>s=='submitted'||s=='submitted_unconfirmed',error:s=>s=='error',
  skipped:s=>s.indexOf('skip')==0,attention:s=>['verify_needed','verify_timeout','captcha_blocked'].includes(s),
  dry_run:s=>s=='dry_run'}};
function pickHistTab(btn){{document.querySelectorAll('.ht').forEach(b=>b.classList.remove('on'));btn.classList.add('on');histCat=btn.dataset.cat;filterHist();}}
function filterHist(){{const q=document.getElementById('histq').value.toLowerCase();
  document.querySelectorAll('#histb tr.search').forEach(r=>{{
    const s=r.dataset.status;
    const okC=!histCat||(HCAT[histCat]&&HCAT[histCat](s));
    const okQ=!q||r.innerText.toLowerCase().includes(q);
    r.style.display=(okC&&okQ)?'':'none';}});}}
async function retryOne(btn){{
  const url=btn.dataset.url; if(!url)return;
  const real=(submitMode=='submit'||(submitMode=='default'&&DEFAULT_SUBMIT));
  if(!confirm('Re-apply to this job?'+(real?' This SUBMITS a real application.':' (dry-run — fills only)')))return;
  btn.disabled=true;btn.textContent='…';
  try{{await fetch('/api/retry',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{urls:[url],submit:submitMode}})}});}}catch(e){{}}
  setTimeout(poll,600);}}
const BCLS={{queued:'info',applying:'info',submitted:'ok',submitted_unconfirmed:'warn',dry_run:'info',
  verify_needed:'warn',verify_timeout:'warn',captcha_blocked:'warn',error:'err'}};
function badge(s){{let c=BCLS[s]||(s&&s.indexOf('skip')==0?'muted':'info');return '<span class="badge '+c+'">'+esc(s||'')+'</span>';}}
function card(c,n,l){{return '<div class="card '+c+'"><div class=num>'+n+'</div><div class=lbl>'+l+'</div></div>';}}
let askCur=null;
function renderAsk(p){{
  const box=document.getElementById('askbox');
  if(!p){{box.style.display='none';askCur=null;return;}}
  box.style.display='block';
  document.getElementById('askq').textContent='“'+p.question+'”   ('+(p.company||'')+')';
  document.getElementById('askopts').textContent=(p.options&&p.options.length)?('Options: '+p.options.join('  |  ')):'';
  if(askCur!==p.question){{document.getElementById('askinput').value='';document.getElementById('asknote').textContent='';askCur=p.question;
    document.getElementById('askinput').focus();}}
}}
async function sendAnswer(){{
  if(!askCur)return;const v=document.getElementById('askinput').value.trim();
  document.getElementById('asknote').textContent='saving…';
  await fetch('/api/answer',{{method:'POST',headers:{{'Content-Type':'application/json'}},
    body:JSON.stringify({{question:askCur,answer:v}})}});
  document.getElementById('asknote').textContent='✓ saved';renderAsk(null);poll();}}
async function expandBoards(){{
  const btn=document.getElementById('expandbtn');
  btn.disabled=true;btn.innerHTML='<span class=spin></span> finding…';
  try{{await fetch('/api/expand-boards',{{method:'POST'}});}}catch(e){{}}
  poll();
}}
function updateExpand(d){{
  if(d.boards!=null){{const bp=document.getElementById('boardpill');if(bp)bp.textContent=d.boards+' boards';}}
  if(!d.expand)return;
  const btn=document.getElementById('expandbtn'),note=document.getElementById('expandnote');
  if(d.expand.state=='running'){{btn.disabled=true;btn.innerHTML='<span class=spin></span> finding…';}}
  else{{btn.disabled=false;btn.innerHTML='➕ Find new companies';}}
  if(note)note.textContent=d.expand.msg||'';
}}
async function runMygh(){{
  const q=document.getElementById('myghq').value||'financial';
  const real=(submitMode=='submit'||(submitMode=='default'&&DEFAULT_SUBMIT));
  if(!confirm('Sign in to MyGreenhouse and queue "'+q+'" jobs?'+(real?' These will SUBMIT real applications.':' (dry-run — fills only)')))return;
  const b=document.getElementById('myghbtn');b.disabled=true;b.innerHTML='<span class=spin></span> signing in…';
  try{{await fetch('/api/mygreenhouse',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{query:q,submit:submitMode}})}});}}catch(e){{}}
  poll();
}}
function updateMygh(d){{
  if(!d.mygh)return;
  const b=document.getElementById('myghbtn'),note=document.getElementById('myghnote');
  if(d.mygh.state=='running'){{b.disabled=true;b.innerHTML='<span class=spin></span> working…';}}
  else{{b.disabled=false;b.innerHTML='🔐 Apply from MyGreenhouse';}}
  if(note&&d.mygh.msg)note.textContent=d.mygh.msg;
}}
async function poll(){{
  let d;try{{d=await (await fetch('/api/status')).json();}}catch(e){{return;}}
  renderAsk(d.pending);
  updateExpand(d);
  updateMygh(d);
  const s=d.summary;
  document.getElementById('cards').innerHTML=card('ok',s.submitted,'Submitted')+card('ok',s.today,'Today')
   +card('warn',s.pending,'Needs attention')+card('err',s.errors,'Errors')+card('muted',s.skipped,'Skipped')+card('info',s.total,'Total');
  const q=document.getElementById('queueb');
  q.innerHTML=d.queue.length?d.queue.map(i=>'<tr><td><span class=atsb>'+esc(i.ats||'')+'</span></td><td>'+esc(i.company)+'</td><td>'+esc(i.title)
    +'</td><td>'+badge(i.state)+'</td><td class=detail>'+esc(i.detail||'')+'</td></tr>').join(''):'<tr><td colspan=5 class=empty>Nothing queued yet.</td></tr>';
  document.getElementById('histb').innerHTML=d.history_html;filterHist();}}
let learnedItems=[];
async function loadLearned(){{
  const b=document.getElementById('learnedb');
  b.innerHTML='<tr><td colspan=3 class=empty><span class=spin></span> loading…</td></tr>';
  let d;try{{d=await(await fetch('/api/learned')).json();}}catch(e){{b.innerHTML='<tr><td colspan=3 class=empty>Error loading.</td></tr>';return;}}
  learnedItems=d.items||[];renderLearned();}}
function renderLearned(){{
  const q=(document.getElementById('learnedq').value||'').toLowerCase();
  const rows=learnedItems.filter(it=>!q||(((it.question||'')+' '+(it.answer||'')).toLowerCase().includes(q)));
  document.getElementById('learnedcount').textContent='('+learnedItems.length+(q?' · '+rows.length+' shown':'')+')';
  const b=document.getElementById('learnedb');
  if(!learnedItems.length){{b.innerHTML='<tr><td colspan=3 class=empty>No saved answers yet.</td></tr>';return;}}
  if(!rows.length){{b.innerHTML='<tr><td colspan=3 class=empty>No match.</td></tr>';return;}}
  b.innerHTML=rows.slice(0,400).map(it=>{{
    const m=esc(it.match||'');
    return '<tr><td class=detail>'+esc(it.question||it.match||'')+'</td>'
      +'<td><textarea class=in data-m="'+m+'" style="width:100%;min-height:46px;resize:vertical">'+esc(it.answer||'')+'</textarea></td>'
      +'<td style="white-space:nowrap;vertical-align:top"><button class=chip onclick="saveLearned(this)">Save</button> '
      +'<button class=chip onclick="delLearned(this)">🗑</button></td></tr>';}}).join('');}}
async function saveLearned(btn){{
  const ta=btn.closest('tr').querySelector('textarea');
  btn.textContent='…';btn.disabled=true;
  try{{await fetch('/api/learned',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{action:'edit',match:ta.dataset.m,answer:ta.value}})}});}}catch(e){{}}
  btn.textContent='✓ saved';setTimeout(()=>{{btn.textContent='Save';btn.disabled=false;}},1200);}}
async function delLearned(btn){{
  const tr=btn.closest('tr'),m=tr.querySelector('textarea').dataset.m;
  if(!confirm('Delete this saved answer? It will no longer be reused.'))return;
  try{{await fetch('/api/learned',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{action:'delete',match:m}})}});}}catch(e){{}}
  tr.remove();learnedItems=learnedItems.filter(it=>(it.match||'')!==m);
  document.getElementById('learnedcount').textContent='('+learnedItems.length+')';}}
poll();setInterval(poll,3000);
selectWin('All');   // start with a window active so Source/keyword filters work right away
</script></body></html>"""
