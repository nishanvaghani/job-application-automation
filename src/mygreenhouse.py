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
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote_plus, urlparse

from .discover import Job, _location_ok, clearly_foreign, names_us, title_excluded
from .job_filter import JobFilter
from .question_answerer import _US_STATE_ABBR

BASE = "https://my.greenhouse.io"

# Public Greenhouse job-board posting URLs the applier can apply to directly.
_BOARD_RE = re.compile(r"(?:job-)?boards\.greenhouse\.io/[a-z0-9_.-]+/jobs/\d+", re.I)
# Internal MyGreenhouse job pages (resolved one level to find the board URL).
_INTERNAL_RE = re.compile(r"my\.greenhouse\.io/(?:jobs|postings)/[\w-]+", re.I)


# What the search page says when it has been scrolled too fast.
SLOW_DOWN = re.compile(r"too many requests|\bwait (?:for )?(?:a|one|\d+) (?:more )?(?:min|sec)", re.I)
SLOW_DOWN_WAITS = 3             # waits in a row that bring nothing new, then give up
SLOW_DOWN_TOTAL = 12            # and waits in one search, so it always ends


def slow_down_seconds(retry_after: str, text: str) -> int:
    """How long to stand still: what the server asked for, else what the page says,
    else a minute. Never under 10 seconds nor over 5 minutes."""
    said = re.search(r"\b(\d{1,9}) (?:more )?(min|sec)", text or "", re.I)
    if re.fullmatch(r"\d{1,9}", (retry_after or "").strip()):
        seconds = int(retry_after)
    elif said:
        seconds = int(said[1]) * (60 if said[2].lower() == "min" else 1)
    else:
        seconds = 60
    return max(10, min(seconds, 300))


def outside_us(tags: list[str], allow: list[str]) -> bool:
    """A search result's tags (places, and words like "Hybrid") show no US place.
    ANY US place keeps the job. A bare city or country counts too: "Bengaluru" has
    no comma and used to slip through. Tags naming no place never drop a job."""
    if any(names_us(t) for t in tags):
        return False
    places = [t for t in tags if "," in t]
    return any(clearly_foreign(t) for t in tags) or (
        bool(places) and not any(_location_ok(t, allow) for t in places))


class SearchFilterError(RuntimeError):
    """The search could not be limited to the wanted place or date, so its results
    would be the wrong jobs."""


_STATES = {abbr.upper(): name.title().replace(" Of ", " of ") for name, abbr in _US_STATE_ABBR.items()}
_US_WORDS = {"", "us", "usa", "united states", "united states of america", "the united states"}


def place_to_type(text: str) -> str | None:
    """What to type in Greenhouse's place box, which knows "Dallas, Texas" but not
    "Dallas, TX" or "USA". Blank means the United States. None: not a place."""
    parts = [" ".join(p.split()) for p in (text or "")[:200].split(",")]
    parts = [p for p in parts if p]
    if ", ".join(parts).lower().replace(".", "") in _US_WORDS:
        return "United States"
    if re.match(r"(?i)(remote|anywhere|hybrid|work from home)\b", parts[0]):
        return None
    if len(parts) == 1 and re.search(r"\S [A-Z]{2}$", parts[0]):        # "Dallas TX"
        parts = [parts[0][:-3], parts[0][-2:]] if parts[0][-2:] in _STATES else parts
    if len(parts) > 1 and parts[-1].lower().replace(".", "") in _US_WORDS:
        parts[-1] = "United States"
    return ", ".join(_STATES.get(p.upper(), p) if i or p.isupper() else p for i, p in enumerate(parts))


def best_place(want: str, options: list[str]) -> int | None:
    """Which offered place is the wanted one: "<want>, United States" (Georgia the
    state, not the country), then exactly it, then the first "<want>, ...". Never a
    place that merely contains the words."""
    w, opts = want.lower(), [" ".join(o.split()).lower() for o in options]
    for fits in (lambda o: o == w + ", united states", lambda o: o == w, lambda o: o.startswith(w + ",")):
        for i, o in enumerate(opts):
            if fits(o):
                return i
    return None


class MyGreenhouse:
    def __init__(self, cfg, code_fetcher):
        self.cfg = cfg
        self.codes = code_fetcher
        self.email = cfg.profile.get("email", "")
        self.filtered = []      # (job, why) the last harvest() left out
        self.note = ""          # what the last harvest() could not read, for the dashboard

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
        # A code IS required. Only the one just requested can work, and a few wrong ones
        # lock the sign-in, so keep checking until it arrives; never try older codes.
        self._p(progress, "fetching the security code from Gmail (up to 180s)…")
        codes = self.codes.fetch_candidates(clicked_at, company="mygreenhouse",
                                            limit=4, timeout_s=180, fresh_only=True)
        if not codes:
            if self._logged_in(page):
                self._p(progress, "✅ signed in without a security code"); return True
            print("  ! MyGreenhouse: no new security code arrived within 3 minutes (check Gmail access, "
                  "or wait a while: Greenhouse limits how often it sends one)"); return False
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
                # Boxes gone = the code was accepted: give the next page longer,
                # rather than go through the other codes with nowhere to type them.
                for i in range(40):
                    if self._logged_in(page):
                        self._p(progress, "✅ signed in"); return True
                    if i >= 10 and self._code_boxes(page):
                        break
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
                    out += (boxes.nth(i).input_value(timeout=ACT) or "")
                except Exception:  # noqa: BLE001 — gone, and so are the rest
                    break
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
        # A complete code is sent by itself. Notice that, so it is never sent twice:
        # Greenhouse counts both and soon says "too many attempts".
        sent: list[str] = []

        def on_request(r) -> None:
            if r.method == "POST" and urlparse(r.url).path.endswith("/submit_code"):
                sent.append(r.url)
        page.on("request", on_request)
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
            self._until(page, lambda: sent or not boxes.count(), 1.5)
        except Exception:  # noqa: BLE001
            pass
        finally:
            page.remove_listener("request", on_request)
        # Sent, and the boxes disappear: nothing left to read back or fill in (waiting
        # for each missing box used to take minutes).
        if sent or not boxes.count():
            print("  🔐 MyGreenhouse: code sent")
            return True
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

    @staticmethod
    def _in_address(page, name: str) -> str:
        return (parse_qs(urlparse(page.url).query).get(name) or [""])[0]

    def _set_filters(self, page, want: str, date_posted: str) -> str:
        """Select the place and the "Date posted" window. Returns the place as
        Greenhouse names it. Raises SearchFilterError if either did not take."""
        place = self._choose_place(page, want)
        label = self._DATE_LABEL.get(str(date_posted).strip())
        if label:
            try:
                page.get_by_role("button", name=re.compile(r"^\s*Date posted", re.I)).first.click(timeout=4000)
                page.get_by_text(label, exact=True).first.click(timeout=4000)
            except Exception as exc:  # noqa: BLE001
                raise SearchFilterError(f"Couldn't choose the date “{label}” on Greenhouse.") from exc
        try:                       # the address takes the choices over at the latest now
            page.get_by_role("button", name="Search", exact=True).first.click(timeout=4000)
        except Exception as exc:  # noqa: BLE001
            raise SearchFilterError("Couldn't press Search on Greenhouse.") from exc
        if not self._until(page, lambda: self._in_address(page, "location") == place):
            raise SearchFilterError(f"Greenhouse did not accept the location “{place}”.")
        if label and not self._until(page, lambda: self._in_address(page, "date_posted")):
            raise SearchFilterError(f"Greenhouse did not accept the date “{label}”.")
        return place

    @staticmethod
    def _until(page, true, seconds: float = 4) -> bool:
        end = time.monotonic() + seconds
        while not true():
            if time.monotonic() > end:
                return False
            page.wait_for_timeout(200)
        return True

    def _choose_place(self, page, want: str) -> str:
        # Only the search bar's own box and its own list. The open job's application
        # form is on this page too, with more boxes and a hidden phone-country list
        # that also says "United States" (clicking that is what used to fail).
        box = page.locator(".select__control").filter(
            has=page.locator(".select__placeholder, .select__single-value")).filter(
            has_text=re.compile(r"^\s*Location\s*$")).locator("input[role='combobox']").first
        try:
            box.wait_for(timeout=8000)
            box_id = (box.get_attribute("id") or "").removesuffix("-input")
            box.click(timeout=4000)
            box.press_sequentially(want, delay=30, timeout=15000)
        except Exception as exc:  # noqa: BLE001
            raise SearchFilterError(f"Couldn't use Greenhouse's location box to choose “{want}”.") from exc
        # The list arrives late and shows the previous answer until then, so wait for
        # the wanted place itself, in a list that has stopped changing.
        options = page.locator(f"[id^='{box_id}-option-']")
        shown = page.locator(".select__single-value").first
        seen, since = [], time.monotonic()
        end = since + 10
        while time.monotonic() < end:
            now = options.all_inner_texts()
            if now != seen:
                seen, since = now, time.monotonic()
            i = best_place(want, now)
            if i is not None and time.monotonic() - since >= 0.6:
                name = " ".join(now[i].split())
                try:
                    options.nth(i).click(timeout=3000)
                except Exception:  # noqa: BLE001 — the list changed under us: look again
                    continue
                if not self._until(page, lambda: shown.count() and " ".join(shown.inner_text().split()) == name):
                    raise SearchFilterError(f"Greenhouse did not accept the location “{name}”.")
                print(f"  · MyGreenhouse: location set to '{name}'")
                return name
            page.wait_for_timeout(200)
        raise SearchFilterError(f"Greenhouse has no place called “{want}”.")

    def harvest(self, page, query: str = "software engineer", date_posted: str = "1",
                location: str = "", max_jobs: int = 30, progress=None) -> list[str]:
        """Return public Greenhouse board URLs for the search results.
        Raises SearchFilterError rather than return jobs from the wrong place."""
        want = place_to_type(location)
        if want is None:
            raise SearchFilterError(f"“{location.strip()[:60]}” is not a place Greenhouse can search. Type a city, "
                                    "state or country, or leave the location empty for the United States.")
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
        # job title, then choose the place and the date.
        sb = page.locator("input[placeholder='Search for a job title'], "
                          "input[aria-label='Search for a job title']").first
        if sb.count():
            try:
                sb.fill(query)
                page.wait_for_timeout(300)
            except Exception:  # noqa: BLE001
                pass
        # Without the right place and date the results are the wrong jobs, so these
        # must really be selected: a second try on a fresh page, then give up.
        try:
            place = self._set_filters(page, want, date_posted)
        except SearchFilterError as first:
            print(f"  · MyGreenhouse: {first} Trying once more…")
            page.reload(wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2000)
            place = self._set_filters(page, want, date_posted)
        self._p(progress, f"searching in {place}…")
        refused: list[str] = []         # one Retry-After header per "too many requests" answer
        page.on("response", lambda resp: resp.status == 429 and resp.url.startswith(BASE + "/")
                and refused.append(resp.headers.get("retry-after", "")))
        # Both choices are now in the address. Opening it afresh shows only the
        # matching jobs; pressing Search leaves the old list up until the answer comes.
        page.goto(page.url, wait_until="domcontentloaded", timeout=45000)
        try:
            page.wait_for_selector("[data-provides='search-result']", timeout=10000)
        except Exception:  # noqa: BLE001 — no job matches
            pass
        page.wait_for_timeout(1500)
        if self._in_address(page, "location") != place:
            raise SearchFilterError(f"Greenhouse did not keep the location “{place}”.")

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
        disc = self.cfg.settings.get("discovery") or {}
        allow = [str(a).lower() for a in (self.cfg.discovery("locations", []) or [])]
        urls, seen, skip_loc, skip_fin = [], set(), 0, 0
        seen_hrefs: set[str] = set()
        n_cards = 0

        skip = JobFilter(self.cfg).quick_reason
        self.filtered = []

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
                if title_excluded(title, disc):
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
                why = skip(m.group(1), c.get("title") or "")
                if why:                     # takes no place among the max_jobs
                    self.filtered.append((Job(m.group(1), m.group(2), (c.get("title") or "").strip(), ", ".join(tags), url, ""), why))
                    continue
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
        pause_ms, waits, all_waits = 1000, 0, 0
        self.note = ""

        def _slow_down_text() -> str:
            """The page's own "too many requests" message, looked for outside the job cards."""
            said = page.evaluate("""() => [...document.querySelectorAll('body *')]
                .filter(e => e.children.length < 4 && e.getClientRects().length
                    && !e.closest('[data-provides="search-result"]') && !e.querySelector('[data-provides="search-result"]'))
                .map(e => (e.innerText || '').trim()).filter(t => t && t.length < 200)""")
            return next((t for t in said if SLOW_DOWN.search(t)), "")
        for _ in range(240):
            if len(urls) >= max_jobs:
                break
            # The list scrolls inside its own panel, so turning the mouse wheel over the
            # page did nothing and only the first 12 jobs were ever read.
            page.evaluate("""() => {
                const cards = document.querySelectorAll('[data-provides="search-result"]');
                let e = cards[cards.length - 1];
                if (e) e.scrollIntoView({block: 'end'});
                for (; e; e = e.parentElement)
                    if (e.scrollHeight > e.clientHeight && /auto|scroll/.test(getComputedStyle(e).overflowY))
                        e.scrollTop = e.scrollHeight;
                window.scrollTo(0, document.documentElement.scrollHeight);
            }""")
            page.wait_for_timeout(pause_ms)
            _absorb(_read_cards())
            if len(seen_hrefs) > prev:
                stable, waits, prev = 0, 0, len(seen_hrefs)
                continue
            # Nothing new: the end of the list, or Greenhouse refusing to load more for
            # now. Taking the second for the first used to drop the rest of the jobs.
            text = _slow_down_text()
            if refused or text:
                if waits >= SLOW_DOWN_WAITS or all_waits >= SLOW_DOWN_TOTAL:
                    self.note = (f"Greenhouse stopped loading the list, so only the first {n_cards} listings "
                                 "were read. Search again later for the rest.")
                    print(f"  ! MyGreenhouse: {self.note}")
                    break
                waits, all_waits = waits + 1, all_waits + 1
                left = slow_down_seconds(refused[-1] if refused else "", text) + 3
                while left > 0:
                    self._p(progress, f"Greenhouse asked to slow down — {n_cards} listings read so far, "
                                      f"going on after a {left} s wait…")
                    for _ in range(min(left, 10)):
                        page.wait_for_timeout(1000)
                    left -= 10
                refused.clear()
                pause_ms = min(pause_ms * 2, 4000)      # and scroll more gently from here on
                if not seen_hrefs:                      # not even the first page came
                    page.reload(wait_until="domcontentloaded", timeout=45000)
                    try:
                        page.wait_for_selector("[data-provides='search-result']", timeout=10000)
                    except Exception:  # noqa: BLE001 — refused again, or no job matches
                        pass
                    _absorb(_read_cards())
                else:                                   # the page only asks for more when the list moves
                    page.evaluate("""() => {
                        let e = document.querySelector('[data-provides="search-result"]');
                        for (; e; e = e.parentElement) e.scrollTop -= 400;
                        window.scrollBy(0, -400);
                    }""")
                    page.wait_for_timeout(300)
                stable = 0
            else:
                stable += 1
                if stable >= 4:      # 4 consecutive no-growth → reached the bottom
                    break
        print(f"  MyGreenhouse: {n_cards} position card(s) loaded")
        print(f"  MyGreenhouse: '{query}' → {len(urls)} US Softare job(s) "
              f"(of {n_cards} cards; skipped {skip_loc} non-US, {skip_fin} non-software, {len(self.filtered)} by the job filter)")
        return urls[:max_jobs]
