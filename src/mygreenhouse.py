"""Apply to jobs from the candidate's MyGreenhouse account (my.greenhouse.io).

MyGreenhouse aggregates jobs across participating Greenhouse employers behind a
PASSWORDLESS login (email + a one-time code emailed to you). This module:
  1. logs in — enters your email, fetches the login code from Gmail (the same
     EmailCodeFetcher the applier uses), and submits it;
  2. runs a job search (e.g. query=financial, date_posted=past_day);
  3. harvests the public Greenhouse board URLs for the results.

The normal applier then applies to each board URL (those are public — no login
needed to apply), so the MyGreenhouse session is only used to GET the curated list.

NOTE: the login flow + the logged-in /jobs DOM can only be exercised with the real
account (the code goes to your inbox). Selectors here are best-effort and heavily
logged — tune them from the first real run's terminal output.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from urllib.parse import quote_plus

BASE = "https://my.greenhouse.io"

# Public Greenhouse job-board posting URLs the applier can apply to directly.
_BOARD_RE = re.compile(r"(?:job-)?boards\.greenhouse\.io/[a-z0-9_.-]+/jobs/\d+", re.I)
# Internal MyGreenhouse job pages (resolved one level to find the board URL).
_INTERNAL_RE = re.compile(r"my\.greenhouse\.io/(?:jobs|postings)/[\w-]+", re.I)


class MyGreenhouse:
    def __init__(self, cfg, code_fetcher):
        self.cfg = cfg
        self.codes = code_fetcher
        self.email = cfg.profile.get("email", "")

    # ------------------------------------------------------------------ login
    def login(self, page) -> bool:
        if not self.email:
            print("  ! MyGreenhouse: no profile email set"); return False
        try:
            page.goto(BASE + "/users/sign_in", wait_until="domcontentloaded", timeout=45000)
        except Exception:  # noqa: BLE001
            print("  ! MyGreenhouse: couldn't open sign-in page"); return False
        page.wait_for_timeout(2200)
        if self._logged_in(page):
            print("  ✅ MyGreenhouse: already signed in"); return True

        email_inp = page.locator("#email-address, input[type='email']").first
        if not email_inp.count():
            print("  ! MyGreenhouse: email field not found"); return False
        clicked_at = datetime.now(timezone.utc)
        try:
            email_inp.fill(self.email)
        except Exception:  # noqa: BLE001
            print("  ! MyGreenhouse: couldn't type email"); return False
        if not self._click_any(page, ["Send security code", "Send code", "Continue", "Sign in"]):
            try:
                page.locator("button[type='submit']").first.click(timeout=3000)
            except Exception:  # noqa: BLE001
                pass
        page.wait_for_timeout(2500)

        print("  🔐 MyGreenhouse: waiting for the security code in Gmail "
              "(subject \"Here's your MyGreenhouse security code\")…")
        codes = self.codes.fetch_candidates(clicked_at, company="mygreenhouse",
                                            limit=4, timeout_s=180)
        if not codes:
            print("  ! MyGreenhouse: no security code arrived (check Gmail access)"); return False
        for code in codes:
            if self._enter_code(page, code):
                page.wait_for_timeout(3000)
                if self._logged_in(page):
                    print(f"  ✅ MyGreenhouse: signed in (code {code})"); return True
        print("  ! MyGreenhouse: codes didn't complete sign-in"); return False

    def _logged_in(self, page) -> bool:
        try:
            u = page.url or ""
            if "/sign_in" in u or "/login" in u:
                return False
            if "/jobs" in u or "/home" in u or "/postings" in u:
                return True
            return bool(page.locator("a[href*='sign_out' i], a[href*='logout' i], "
                                     "a[href*='/jobs'], [data-test-id*='profile' i]").count())
        except Exception:  # noqa: BLE001
            return False

    def _enter_code(self, page, code: str) -> bool:
        # MyGreenhouse uses 8 single-char boxes: data-test-id="security-input-0..7".
        boxes = page.locator("[data-test-id^='security-input-']")
        try:
            cnt = boxes.count()
        except Exception:  # noqa: BLE001
            cnt = 0
        if not cnt:
            boxes = page.locator("input[autocomplete='one-time-code'], input[name*='code' i]")
            try:
                cnt = boxes.count()
            except Exception:  # noqa: BLE001
                cnt = 0
        if not cnt:
            return False
        try:
            if cnt == 1:
                boxes.first.fill(code)
            else:
                for i, ch in enumerate(code[:cnt]):
                    boxes.nth(i).fill(ch)
                    page.wait_for_timeout(50)
        except Exception:  # noqa: BLE001
            return False
        page.wait_for_timeout(800)
        # The 8-box input often auto-submits; otherwise click verify/continue.
        self._click_any(page, ["Verify", "Continue", "Sign in", "Confirm", "Submit"])
        return True

    def _click_any(self, page, names) -> bool:
        for nm in names:
            try:
                b = page.get_by_role("button", name=re.compile(nm, re.I))
                if b.count():
                    b.first.click(timeout=3000)
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    # ----------------------------------------------------------------- harvest
    def harvest(self, page, query: str = "financial",
                date_posted: str = "past_day", max_jobs: int = 30) -> list[str]:
        """Return public Greenhouse board URLs for the search results."""
        try:
            page.goto(f"{BASE}/jobs?query={quote_plus(query)}&date_posted={date_posted}",
                      wait_until="domcontentloaded", timeout=45000)
        except Exception:  # noqa: BLE001
            try:
                page.goto(f"{BASE}/jobs", wait_until="domcontentloaded", timeout=45000)
            except Exception:  # noqa: BLE001
                print("  ! MyGreenhouse: couldn't open /jobs"); return []
        page.wait_for_timeout(3000)
        # Drive the search UI explicitly (the URL params may not stick): type the
        # job title and click Search. Date filter defaults to "Within 1 day".
        sb = page.locator("input[placeholder='Search for a job title'], "
                          "input[aria-label='Search for a job title']").first
        if sb.count():
            try:
                sb.fill(query)
                page.wait_for_timeout(300)
            except Exception:  # noqa: BLE001
                pass
        self._click_any(page, ["Search"])
        page.wait_for_timeout(4000)
        for _ in range(5):                       # lazy-loaded results
            page.mouse.wheel(0, 5000); page.wait_for_timeout(700)

        hrefs = page.eval_on_selector_all("a[href]", "els=>els.map(e=>e.href||'')")
        boards, internal, seen = [], [], set()
        for h in hrefs:
            mb = _BOARD_RE.search(h)
            if mb:
                u = "https://" + mb.group(0)
                if u not in seen:
                    seen.add(u); boards.append(u)
            elif _INTERNAL_RE.search(h) and h not in internal:
                internal.append(h)

        # Resolve internal job pages one level to their board URL (capped).
        for link in internal[:max_jobs]:
            if len(boards) >= max_jobs:
                break
            try:
                page.goto(link, wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1500)
                inner = page.eval_on_selector_all("a[href]", "els=>els.map(e=>e.href||'')")
                for h in inner:
                    mb = _BOARD_RE.search(h)
                    if mb:
                        u = "https://" + mb.group(0)
                        if u not in seen:
                            seen.add(u); boards.append(u)
                        break
            except Exception:  # noqa: BLE001
                continue

        print(f"  MyGreenhouse: '{query}' → {len(boards)} board URL(s) "
              f"({len(internal)} internal job page(s) seen)")
        return boards[:max_jobs]
