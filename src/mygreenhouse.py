"""Apply to jobs from the candidate's MyGreenhouse account (my.greenhouse.io).

MyGreenhouse aggregates jobs across participating Greenhouse employers behind a
PASSWORDLESS login (email + a one-time code emailed to you). This module:
  1. logs in — enters your email, fetches the login code from Gmail (the same
     EmailCodeFetcher the applier uses), and submits it;
  2. runs a job search (e.g. query=software engineer, date_posted=past_day);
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

from .discover import _location_ok, clearly_foreign, names_us

BASE = "https://my.greenhouse.io"

# Public Greenhouse job-board posting URLs the applier can apply to directly.
_BOARD_RE = re.compile(r"(?:job-)?boards\.greenhouse\.io/[a-z0-9_.-]+/jobs/\d+", re.I)
# Internal MyGreenhouse job pages (resolved one level to find the board URL).
_INTERNAL_RE = re.compile(r"my\.greenhouse\.io/(?:jobs|postings)/[\w-]+", re.I)


def outside_us(tags: list[str], allow: list[str]) -> bool:
    """A search result's tags (places, and words like "Hybrid") show no US place.
    ANY US place keeps the job. A bare city or country counts too: "Bengaluru" has
    no comma and used to slip through. Tags naming no place never drop a job."""
    if any(names_us(t) for t in tags):
        return False
    places = [t for t in tags if "," in t]
    return any(clearly_foreign(t) for t in tags) or (
        bool(places) and not any(_location_ok(t, allow) for t in places))


class MyGreenhouse:
    def __init__(self, cfg, code_fetcher):
        self.cfg = cfg
        self.codes = code_fetcher
        self.email = cfg.profile.get("email", "")

    @staticmethod
    def _p(progress, msg: str) -> None:
        """Report a step to both the terminal (always) and the dashboard's live
        MyGreenhouse status message (if a progress callback was given) — see
        the 2026-08-05 incident where the dashboard showed one static
        "Signing in…" message for the ENTIRE multi-step, multi-minute login +
        search flow (up to ~225s alone can be a normal wait for the security
        code email to arrive), making a perfectly normal run look stuck."""
        print(f"  {msg}")
        if progress is not None:
            try:
                progress(msg)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ login
    def login(self, page, progress=None) -> bool:
        if not self.email:
            print("  ! MyGreenhouse: no profile email set"); return False
        self._p(progress, "opening the MyGreenhouse sign-in page…")
        try:
            page.goto(BASE + "/users/sign_in", wait_until="domcontentloaded", timeout=45000)
        except Exception:  # noqa: BLE001
            print("  ! MyGreenhouse: couldn't open sign-in page"); return False
        page.wait_for_timeout(2200)
        if self._logged_in(page):
            self._p(progress, "✅ already signed in"); return True

        email_inp = page.locator("#email-address, input[type='email']").first
        if not email_inp.count():
            print("  ! MyGreenhouse: email field not found"); return False
        clicked_at = datetime.now(timezone.utc)
        try:
            email_inp.fill(self.email)
        except Exception:  # noqa: BLE001
            print("  ! MyGreenhouse: couldn't type email"); return False
        self._p(progress, "email entered — requesting a security code…")
        if not self._click_any(page, ["Send security code", "Send code", "Continue", "Sign in"]):
            try:
                page.locator("button[type='submit']").first.click(timeout=3000)
            except Exception:  # noqa: BLE001
                pass
        page.wait_for_timeout(2500)
        # It may sign in WITHOUT a code (an active session / trusted device) — the
        # code gate never appears. Detect that and skip straight to the search.
        if self._logged_in(page):
            self._p(progress, "✅ signed in without a security code"); return True
        # Wait briefly for the code boxes to appear; if none do, it likely logged in.
        if not self._wait_for_code_gate(page, timeout_s=12):
            if self._logged_in(page):
                self._p(progress, "✅ signed in without a security code"); return True
            print("  ! MyGreenhouse: no security-code prompt and not signed in — aborting")
            return False
        # A code IS required — wait for the fresh one to arrive, then fetch + enter it.
        initial = int(self.cfg.verify("code_initial_wait_seconds", 45))
        self._p(progress, f"waiting {initial}s for the fresh security code to land in Gmail "
                          "(subject \"Here's your MyGreenhouse security code\")…")
        page.wait_for_timeout(max(initial, 1) * 1000)
        if self._logged_in(page):   # signed in while we waited
            self._p(progress, "✅ signed in without a security code"); return True
        self._p(progress, "fetching the security code from Gmail (up to 180s)…")
        codes = self.codes.fetch_candidates(clicked_at, company="mygreenhouse",
                                            limit=4, timeout_s=180)
        if not codes:
            if self._logged_in(page):
                self._p(progress, "✅ signed in without a security code"); return True
            print("  ! MyGreenhouse: no security code arrived (check Gmail access)"); return False
        self._p(progress, "entering the security code…")
        for code in codes:
            # A PREVIOUS candidate code in this same loop may have actually
            # succeeded even though its own _logged_in() check raced the
            # page's SPA transition and returned False — re-check before
            # burning time trying to enter another code into a page that's
            # already moved past the code screen (see the 2026-08-05
            # "stuck for 5+ minutes" incident: without this, it kept
            # attempting every remaining candidate code against stale/gone
            # input boxes).
            if self._logged_in(page):
                self._p(progress, "✅ signed in"); return True
            if self._enter_code(page, code):
                # Poll instead of one fixed 3s wait — the post-code-verify
                # transition can occasionally take longer than 3s (real
                # network round-trip), and a single too-early check meant
                # falling through to the NEXT candidate code and paying its
                # full stale-element timeout cost for no reason. Exits the
                # instant login is detected instead of always waiting the
                # full window.
                for _ in range(10):
                    if self._logged_in(page):
                        self._p(progress, f"✅ signed in (code {code})"); return True
                    page.wait_for_timeout(1000)
        if self._logged_in(page):
            self._p(progress, "✅ signed in"); return True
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

    def _code_boxes(self, page) -> int:
        """Count of security-code input boxes currently on the page (0 = no gate)."""
        for sel in ("[data-test-id^='security-input-']", "input[autocomplete='one-time-code']",
                    "input[name*='code' i]", "input[inputmode='numeric']"):
            try:
                c = page.locator(sel).count()
                if c:
                    return c
            except Exception:  # noqa: BLE001
                pass
        return 0

    def _wait_for_code_gate(self, page, timeout_s: int = 12) -> bool:
        """Poll for the security-code boxes. True if they appear (a code is needed),
        False if none show up (sign-in likely went through with no code)."""
        for _ in range(max(timeout_s, 1)):
            if self._code_boxes(page):
                return True
            if self._logged_in(page):
                return False
            page.wait_for_timeout(1000)
        return bool(self._code_boxes(page))

    def _dismiss_cookie(self, page) -> None:
        """Close the cookie / consent banner so it can't overlay or block clicks."""
        for nm in ("Ok", "OK", "Accept all", "Accept All Cookies", "Accept", "Got it",
                   "I agree", "Allow all"):
            try:
                b = page.get_by_role("button", name=re.compile(rf"^\s*{nm}\s*$", re.I)).first
                if b.count() and b.is_visible():
                    b.click(timeout=2000); page.wait_for_timeout(400); return
            except Exception:  # noqa: BLE001
                continue

    def _go_to_jobs(self, page) -> bool:
        """Reach the jobs search view by clicking the 'Jobs' nav link (SPA nav — after
        login MyGreenhouse lands on /dashboard, and a direct /jobs URL redirects back).
        Returns True if a search box / results are present afterward."""
        for role in ("link", "button"):
            try:
                el = page.get_by_role(role, name=re.compile(r"^\s*jobs\s*$", re.I)).first
                if el.count():
                    el.click(timeout=5000)
                    page.wait_for_timeout(2500)
                    break
            except Exception:  # noqa: BLE001
                continue
        try:
            return bool(page.locator(
                "input[type='search'], input[placeholder*='job' i], "
                "input[placeholder*='Search' i], [data-provides='search-result']").count())
        except Exception:  # noqa: BLE001
            return False

    def _enter_code(self, page, code: str) -> bool:
        # Login may have already succeeded via an earlier candidate code in
        # the same retry loop (the caller's own check can race the page's
        # SPA transition) — bail out immediately rather than clicking/typing
        # into boxes that are about to go stale mid-action.
        if self._logged_in(page):
            return True
        # MyGreenhouse uses 8 single-char boxes: data-test-id="security-input-0..7".
        boxes = page.locator("[data-test-id^='security-input-']")
        try:
            cnt = boxes.count()
        except Exception:  # noqa: BLE001
            cnt = 0
        if not cnt:
            boxes = page.locator("input[autocomplete='one-time-code'], "
                                 "input[name*='code' i], input[inputmode='numeric']")
            try:
                cnt = boxes.count()
            except Exception:  # noqa: BLE001
                cnt = 0
        if not cnt:
            print("  ! MyGreenhouse: security-code input boxes not found on the page")
            return False
        want = code[:cnt] if cnt > 1 else code

        def typed() -> str:
            out = ""
            for i in range(cnt):
                try:
                    out += (boxes.nth(i).input_value() or "")
                except Exception:  # noqa: BLE001
                    pass
            return out.replace(" ", "")

        # Every action below gets an explicit SHORT timeout. Without one,
        # Playwright's default action timeout is 30s per call — if the page
        # has already moved on (login succeeded via a previous code attempt
        # but _logged_in() raced it and returned False) these boxes can go
        # stale/hidden between the count() above and the click/fill below,
        # and each of the ~8 per-character fallback actions would then
        # silently eat up to 30s waiting for an element that's never coming
        # back — 4+ minutes swallowed by the try/except below with nothing
        # to show for it (see the 2026-08-05 "stuck for 5+ minutes" incident
        # — an earlier pass at this fix capped it at 2s/action, which still
        # added up to ~4-5 minutes worst case across 8 chars x up to 4
        # leftover candidate codes; 800ms keeps that same worst case under
        # a minute while still being generous for a genuinely-live element).
        ACT = 800
        # Clear any leftover value (a retry keeps the rejected code in the boxes).
        try:
            for i in range(cnt):
                boxes.nth(i).fill("", timeout=ACT)
        except Exception:  # noqa: BLE001
            pass
        # PRIMARY: real keystrokes. React OTP boxes ignore .fill()'s silent value set
        # (no input/keydown events fire), which is why the code wasn't landing. Click
        # the first box, then type — the boxes auto-advance one character at a time.
        try:
            boxes.first.click(timeout=ACT)
            page.keyboard.type(want, delay=90)
            page.wait_for_timeout(500)
        except Exception:  # noqa: BLE001
            pass
        # FALLBACK: per-box fill if the keystrokes didn't register.
        if typed()[:len(want)].lower() != want.lower():
            try:
                for i, ch in enumerate(want):
                    boxes.nth(i).click(timeout=ACT)
                    boxes.nth(i).fill(ch, timeout=ACT)
                    page.wait_for_timeout(40)
            except Exception:  # noqa: BLE001
                pass
        entered = typed()[:len(want)].lower() == want.lower()
        print(f"  🔐 MyGreenhouse: code entry {'✓ verified' if entered else '(could not verify boxes)'}")
        page.wait_for_timeout(500)
        # The 8-box input often auto-submits; otherwise click verify/continue.
        self._click_any(page, ["Verify", "Continue", "Sign in", "Confirm", "Submit"])
        return bool(cnt)   # boxes existed & we attempted; login() re-checks _logged_in()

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
    # "Date posted" radio labels exactly as they appear in the MyGreenhouse dropdown.
    _DATE_LABEL = {"1": "Within 1 day", "5": "Within 5 days",
                   "10": "Within 10 days", "30": "Within 30 days"}

    def harvest(self, page, query: str = "software engineer", date_posted: str = "1",
                location: str = "", max_jobs: int = 30, progress=None) -> list[str]:
        """Return public Greenhouse board URLs for the search results."""
        self._p(progress, f"signed in — opening the jobs search page for '{query}'…")
        try:
            page.goto(f"{BASE}/jobs?query={quote_plus(query)}",
                      wait_until="domcontentloaded", timeout=45000)
        except Exception:  # noqa: BLE001
            try:
                page.goto(f"{BASE}/jobs", wait_until="domcontentloaded", timeout=45000)
            except Exception:  # noqa: BLE001
                print("  ! MyGreenhouse: couldn't open /jobs"); return []
        # /jobs is a single-page app — WAIT for the search box (or a result card) to
        # render before touching anything, or we act on a blank page and find nothing.
        try:
            page.wait_for_selector(
                "input[placeholder='Search for a job title'], "
                "input[aria-label='Search for a job title'], [data-provides='search-result']",
                timeout=25000)
            print("  · MyGreenhouse: jobs page loaded")
        except Exception:  # noqa: BLE001
            print("  · MyGreenhouse: jobs search UI slow to appear — continuing anyway")
        page.wait_for_timeout(2000)
        self._p(progress, "applying filters (location, date posted)…")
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
        # Location filter — default to the United States so it searches US jobs. Only
        # apply it if the combobox offers a matching option; otherwise leave it blank
        # and rely on the per-card US check below (so we never accidentally zero out
        # the results with an unmatched location string).
        loc_query = (location or "").strip() or "United States"
        try:
            lb = page.locator("#react-select-3-input, "
                              "input[role='combobox'][aria-autocomplete='list'], "
                              "input[placeholder*='ocation' i]").first
            if lb.count():
                lb.click(); lb.fill(loc_query); page.wait_for_timeout(1500)
                opt = page.locator("[role='option'], .select__option").filter(
                    has_text=re.compile(re.escape(loc_query), re.I)).first
                if opt.count():
                    opt.click(timeout=3000); page.wait_for_timeout(800)
                    print(f"  · MyGreenhouse: location filter set to '{loc_query}'")
                else:
                    try:
                        lb.fill("")
                    except Exception:  # noqa: BLE001
                        pass
                    print(f"  · MyGreenhouse: no '{loc_query}' location option — using the card US-filter")
        except Exception:  # noqa: BLE001
            print(f"  · MyGreenhouse: couldn't set location '{loc_query}' — card US-filter still applies")
        # Set the "Date posted" window by opening its dropdown and clicking the radio
        # whose label matches (Within 1/5/10/30 days). Default page state is 1 day.
        want = self._DATE_LABEL.get(str(date_posted).strip())
        if want and want != "Within 1 day":
            try:
                self._click_any(page, ["Date posted", "Date Posted", "Date"])
                page.wait_for_timeout(700)
                opt = page.get_by_text(want, exact=True).first
                if opt.count():
                    opt.click(timeout=3000)
                    page.wait_for_timeout(600)
                    self._click_any(page, ["Apply", "Done"])   # if the dropdown needs confirm
                    page.wait_for_timeout(800)
                else:
                    print(f"  · MyGreenhouse: date option '{want}' not found — left at default")
            except Exception:  # noqa: BLE001
                print(f"  · MyGreenhouse: couldn't set date filter to '{want}'")
        self._click_any(page, ["Search"])
        self._p(progress, "searching…")
        page.wait_for_timeout(4000)

        def _read_cards():
            # Parse each currently-rendered result card: href (/<company>/jobs/<id>),
            # title, location tags.
            return page.evaluate("""() => {
                const out=[];
                for (const card of document.querySelectorAll('[data-provides=\"search-result\"]')) {
                    const a = card.querySelector('a[href]');
                    if (!a) continue;
                    const t = card.querySelector('.section-title, h4');
                    const tags = [...card.querySelectorAll('.tag-text')]
                        .map(x => (x.innerText||'').trim()).filter(Boolean);
                    out.push({href: a.getAttribute('href')||'', title: t ? (t.innerText||'').trim() : '', tags});
                }
                return out;
            }""")

        title_kw = [str(k).lower() for k in (self.cfg.discovery("title_keywords", []) or [])]
        title_excl = [str(x).lower() for x in (self.cfg.discovery("title_excludes", []) or [])]
        allow = [str(a).lower() for a in (self.cfg.discovery("locations", []) or [])]
        urls, seen, skip_loc, skip_fin = [], set(), 0, 0
        seen_hrefs: set[str] = set()
        n_cards = 0

        def _absorb(cards) -> None:
            nonlocal skip_loc, skip_fin, n_cards
            for c in cards:
                href = c.get("href") or ""
                if not href or href in seen_hrefs:
                    continue
                seen_hrefs.add(href)
                n_cards += 1
                # MyGreenhouse's card links are "/jobs/<company>/<id>" (verified
                # live 2026-07-15, e.g. "/jobs/blackduck/5286615008") — NOT
                # "/<company>/jobs/<id>". A site-side URL-scheme change silently
                # broke every match here: every card was counted (n_cards) but
                # none matched, so harvest() always returned 0 with 0 skipped,
                # regardless of query/filters (nothing to skip — nothing ever
                # got PAST this line).
                m = re.match(r"^/jobs/([\w.-]+)/(\d+)", href)
                if not m:
                    continue
                title = (c.get("title") or "").lower()
                # title_excludes was never applied here at all (unlike the regular
                # board-scan discover() path's _passes_basic) — "VP, Engineering"/
                # "VP of Engineering" kept getting through even with "Vice
                # President" excluded, since nothing here ever checked excludes.
                if title_excl and any(x in title for x in title_excl):
                    skip_fin += 1; continue
                # The bare "engineer"/"developer" fallback below used to accept
                # ANY discipline of engineer — "Mechanical Engineer", "Electrical
                # Engineer", "Civil Engineer" all contain the word "engineer" and
                # slipped straight past title_keywords, which is specifically
                # software roles (see the 2026-08-20 incident: dozens of
                # mechanical/electrical engineering roles and "VP of Engineering"
                # got applied to). "software" alone is kept as a narrow net for
                # odd software-title phrasing that doesn't exactly match one of
                # the configured title_keywords phrases.
                if title_kw and not (any(k in title for k in title_kw) or "software" in title):
                    skip_fin += 1; continue
                tags = c.get("tags") or []
                if outside_us(tags, allow):
                    skip_loc += 1; continue
                url = f"https://job-boards.greenhouse.io/{m.group(1)}/jobs/{m.group(2)}"
                if url not in seen:
                    seen.add(url); urls.append(url)

        # Scroll to the bottom, absorbing newly-rendered cards after EVERY step (not
        # just once at the end). MyGreenhouse's result list is windowed/virtualized —
        # cards scrolled past get unmounted from the DOM, so a single read after the
        # scroll loop only ever sees the last ~100 or so still-rendered cards and
        # silently drops everything before that. Accumulating as we go survives that.
        # We also stop as soon as we have enough matches, so small max_jobs requests
        # don't pay for scrolling through the entire list.
        _absorb(_read_cards())     # cards already on the page before any scrolling
        prev, stable = len(seen_hrefs), 0
        for _ in range(240):
            if len(urls) >= max_jobs:
                break
            page.mouse.wheel(0, 20000)
            page.wait_for_timeout(1000)
            _absorb(_read_cards())
            if len(seen_hrefs) == prev:
                stable += 1
                if stable >= 4:      # 4 consecutive no-growth → reached the bottom
                    break
            else:
                stable, prev = 0, len(seen_hrefs)
        print(f"  MyGreenhouse: {n_cards} position card(s) loaded")
        print(f"  MyGreenhouse: '{query}' → {len(urls)} US Softare job(s) "
              f"(of {n_cards} cards; skipped {skip_loc} non-US, {skip_fin} non-software)")
        return urls[:max_jobs]
