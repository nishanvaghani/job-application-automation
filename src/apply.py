"""Fill and (optionally) submit a Greenhouse application with Playwright.

Greenhouse forms vary a lot between companies, so this is deliberately
LABEL-DRIVEN and defensive: for every field we read its visible label, decide
whether it's a standard field, a known boilerplate question (answered from
profile.yaml), or a novel question (answered by the LLM), then fill by type.

The field-detection helpers near the top are the bits you'll most likely tune
against real forms — they're kept small and isolated on purpose.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

from .config import Config
from .discover import Job
from .email_verify import EmailCodeFetcher
from .answer_bank import AnswerBank
from .learned import LearnedAnswers
from .pending import PendingQuestions
from .llm import LLM, QuestionContext

# Map a label to a profile.common_answers key by keyword patterns.
COMMON_PATTERNS: list[tuple[str, list[str]]] = [
    # The BROAD sponsorship wording counts any work-permit/EAD renewal as
    # sponsorship — different honest answer than the plain question, so it
    # must match FIRST (its label also contains "sponsorship"/"immigration").
    ("require_sponsorship_broad", ["work permit", "permit/ead", "ead application",
                                   "university or otherwise", "immigration or work permit",
                                   "file a petition", "petition or application",
                                   "employment-based immigration", "employment - based immigration",
                                   "immigration status on your behalf", "nonimmigrant status",
                                   "begin or continue employment", "f-1 or h-1",
                                   # comprehensive "sponsorship OR SUPPORT" wording that
                                   # lists F-1 OPT/CPT/STEM/job-portability etc. → Kevin = Yes
                                   "sponsorship or support", "any type of immigration",
                                   "immigration/visa", "stem opt", "f-1 cpt", "f-1 opt",
                                   "f-1 stem", "job portability", "i-485",
                                   "employment authorization application", "immigration support"]),
    ("work_authorization", ["authorized to work", "work authorization", "legally authorized",
                            "eligible to work", "work legally", "legally work", "work authorized",
                            "authorized to work in the country", "eligible to be employed",
                            "legally eligible", "authorized to be employed", "right to work"]),
    ("require_sponsorship", ["sponsorship", "require sponsor", "visa sponsor", "immigration"]),
    ("willing_to_relocate", ["relocat"]),  # stem: relocate / relocating / relocation
    ("remote_ok", ["work remotely", "remote work", "comfortable working remote"]),
    ("willing_onsite", ["willing to work from", "work from the office", "work from office",
                        "hybrid role", "report to the office", "required to be in office",
                        "work onsite", "in-office", "based in", "onsite", "on-site",
                        "in person", "in the office", "days a week", "based out of",
                        "able to accommodate", "commute", "hybrid", "into the office",
                        "come to the office", "office during", "days in office",
                        "days in the office", "come into the", "anchor day",
                        "work from our office", "from our offices", "from one of our offices",
                        "commit to working", "one of our offices", "able to commit"]),
    ("earliest_start_date", ["start date", "available to start", "earliest", "notice period"]),
    ("desired_salary", ["salary", "compensation expectation", "desired comp", "pay expectation"]),
    ("years_of_experience", ["years of experience", "years experience"]),
    ("current_company", ["current company", "current employer", "present employer"]),
    ("current_title", ["current position", "current title", "current role", "current job title",
                       "present position", "present title", "position/title", "job title"]),
    ("how_did_you_hear", ["how did you hear", "how did you first learn", "how did you learn",
                          "where did you hear", "learn about"]),
    ("sms_consent", ["text message", "sms", "receive texts", "receive text",
                     "text updates", "message updates"]),
    # referral BEFORE previously_employed: "referred by a current employee" must
    # route to referral, not previously_employed (both mention 'current employee').
    ("referral", ["referred by", "were you referred", "employee referral", "referral from",
                  "anyone refer you", "who referred"]),
    ("previously_employed", ["previously been employed", "previously employed", "been employed at",
                             "worked here before", "ever worked for", "ever been employed",
                             "previously worked", "history with", "current or former",
                             "former employee", "current employee", "employee, intern",
                             "vendor, contractor", "ever worked at", "ever been employed by",
                             "applied before", "previously applied", "applied to this",
                             "prior application", "applied in the past"]),
    # --- additional boilerplate screening (added per request) ---------------
    ("legal_age", ["18 years", "at least 18", "18 years of age", "legal working age",
                   "old enough to work", "of legal age", "over 18", "age of 18"]),
    ("background_check", ["background check", "background screen", "background investigation",
                          "consent to a background", "criminal background"]),
    ("drug_test", ["drug test", "drug screen", "drug screening", "pre-employment drug",
                   "drug and alcohol"]),
    ("security_clearance", ["security clearance", "active clearance", "hold a clearance",
                            "secret clearance", "ts/sci", "top secret", "active security"]),
    ("us_citizen", ["u.s. citizen", "us citizen", "united states citizen",
                    "citizen of the united states", "are you a citizen", "citizenship status"]),
    ("willing_travel", ["willing to travel", "able to travel", "comfortable traveling",
                        "comfortable with travel", "travel requirement", "% travel",
                        "percent travel", "travel up to", "open to travel"]),
    ("accommodation", ["require an accommodation", "need an accommodation", "reasonable accommodation",
                       "request an accommodation", "accommodation to participate",
                       "accommodation during"]),
    ("driver_license", ["driver's license", "drivers license", "valid driver", "driver license",
                        "valid license to drive"]),
    ("currently_employed", ["currently employed", "presently employed"]),
    ("export_controls", ["export control", "u.s. person", "us person status"]),
    ("agreement_noncompete", ["agreement with a former", "former employer/third party", "non-compete",
                              "noncompete", "restrictive covenant", "subject to any agreement"]),
    ("conflict_relationship", ["personal/familial", "familial relationship", "personal or familial",
                               "relationships (current", "any personal/familial",
                               "conflict of interest"]),
    # Background / eligibility screening — all answered "No" (Kevin has no
    # record). Distinctive phrases so they don't collide with other questions.
    ("criminal_history", ["unlawful user", "addicted to", "controlled substance", "narcotic",
                          "depressant, stimulant", "fugitive from justice", "fugitive",
                          "convicted of a felony", "ever been convicted", "criminal conviction",
                          "convicted of a crime", "pleaded guilty", "under indictment",
                          "indicted for", "dishonorably discharged", "renounced your citizenship",
                          "adjudicated mentally", "committed to a mental institution",
                          "subject to a restraining order", "domestic violence"]),
    ("state", ["state or canadian province", "u.s. state", "us state", "which state",
               "state of residence", "state/province", "state you reside"]),
    ("pronouns", ["pronoun"]),
    ("country", ["country"]),
    ("sexual_orientation", ["sexual orientation"]),
    # "transgender" contains the substring "gender" — must match before it.
    ("transgender", ["transgender", "lgbt"]),
    ("gender", ["gender"]),
    ("hispanic_latino", ["hispanic", "latino"]),  # must precede race_ethnicity
    ("race_ethnicity", ["race", "racial", "ethnic"]),  # "ethnic" also covers "ethnicity"
    ("veteran_status", ["veteran", "military"]),
    ("disability_status", ["disability"]),
    # Education — kept LAST: "university"/"degree" are common words; every more
    # specific pattern above (e.g. "…sponsored by an employer, university or
    # otherwise") must get first claim on its label.
    ("school", ["school", "university"]),
    ("degree", ["degree", "highest level of education", "level of education", "education level",
                "highest education"]),
    ("discipline", ["discipline", "field of study", "major", "area of study"]),
]

# Map a label to a standard profile field.
STANDARD_PATTERNS: list[tuple[str, list[str]]] = [
    ("full_name", ["full name", "legal name", "full legal name", "your name"]),
    ("first_name", ["first name", "preferred name", "preferred first name", "legal first name"]),
    ("last_name", ["last name"]),
    ("email", ["email"]),
    ("phone", ["phone"]),
    ("linkedin", ["linkedin"]),
    ("github", ["github"]),
    ("portfolio", ["website", "portfolio", "personal site"]),
    ("location_city", ["current location", "current city", "city, state", "city/state",
                       "city and state", "location (city", "what city", "which city",
                       "where are you located", "city you reside"]),  # NOT bare "city" (matches "ethniCITY")
]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


class GreenhouseApplier:
    def __init__(self, cfg: Config, llm: LLM):
        self.cfg = cfg
        self.llm = llm
        self.profile = cfg.profile
        self.common = cfg.profile.get("common_answers", {})
        self.codes = EmailCodeFetcher(cfg)
        self.shots = cfg.root / "screenshots"
        self.shots.mkdir(exist_ok=True)
        self._uncertain: list[str] = []  # questions whose answers were guesses
        # Per-instance override for auto-submit (the dashboard sets this so a
        # single run can be dry-run or live regardless of settings.yaml). None
        # = fall back to cfg.auto_submit.
        self.submit_override: bool | None = None
        # Learned answers you've taught the bot, + an optional "ask the user"
        # callback (set by the CLI / dashboard). When a question has no known
        # answer and ask_fn is set, the bot asks you and saves your reply here.
        self.learned = LearnedAnswers(cfg.root / "config" / "learned_answers.json")
        # Unknown questions hit during UNATTENDED runs (no live prompt) are queued
        # here instead of being silently guessed-and-forgotten; answer them later
        # with `python -m src.main --answer-pending`.
        self.pending = PendingQuestions(cfg.root / "config" / "pending_questions.json")
        # Keyword best-match answers for open-ended questions, used when the AI is
        # off/out-of-credit (config/answer_bank.yaml).
        self.answer_bank = AnswerBank(cfg.root / "config" / "answer_bank.yaml")
        self.ask_fn = None  # callable(question, options, company, role) -> str | None

    def _auto_submit(self) -> bool:
        return self.cfg.auto_submit if self.submit_override is None else self.submit_override

    # ------------------------------------------------------------------ public
    def apply(self, job: Job) -> tuple[str, str]:
        """Returns (status, detail). status in {submitted, dry_run, skipped_captcha, error}.
        Relaunches and retries ONCE if the browser/page is closed mid-apply (a
        common cause of half-filled forms when driving a visible Chrome)."""
        for attempt in range(2):
            with sync_playwright() as pw:
                browser = self._launch_browser(pw)
                page = browser.new_page()
                try:
                    return self._run(page, job)
                except PWTimeout as exc:
                    return "error", f"timeout: {str(exc).splitlines()[0][:120]}"
                except Exception as exc:  # noqa: BLE001
                    msg = f"{type(exc).__name__}: {exc}"
                    # The Chrome window was closed mid-apply (user closed it, or it
                    # crashed/navigated away) — recoverable: relaunch and retry once.
                    closed = ("TargetClosed" in msg or "has been closed" in msg
                              or "crash" in msg.lower())
                    if closed and attempt == 0:
                        print("  ⚠ browser/page closed mid-apply — relaunching and retrying once…")
                        continue
                    if closed:
                        return "error", "browser/page closed during apply — will retry"
                    return "error", msg.splitlines()[0][:160]
                finally:
                    try:
                        browser.close()
                    except Exception:  # noqa: BLE001 — already gone
                        pass
        return "error", "browser/page closed during apply — will retry"

    def _launch_browser(self, pw):
        """Prefer the user's real Google Chrome; fall back to bundled Chromium."""
        channel = self.cfg.browser_channel
        if channel:
            try:
                return pw.chromium.launch(channel=channel, headless=self.cfg.headless)
            except Exception as exc:  # noqa: BLE001
                print(f"  ! Chrome ('{channel}') unavailable ({exc}); using bundled Chromium")
        return pw.chromium.launch(headless=self.cfg.headless)

    # ------------------------------------------------------------------ flow
    def _run(self, page: Page, job: Job) -> tuple[str, str]:
        self._uncertain = []
        resp = page.goto(job.form_url, wait_until="domcontentloaded", timeout=45000)
        if resp and resp.status >= 400:
            return "skipped_unavailable", f"form returned HTTP {resp.status}"
        # Off-site boards (Toast, Instacart…) client-side-redirect then render
        # the form a few seconds later, often behind a cookie modal + an "Apply"
        # button. Poll: dismiss overlays → reveal → check, for up to ~18s.
        self._dismiss_overlays(page)
        self._enter_embed_iframe(page)   # company sites embed the GH form in an iframe
        if not self._await_form(page):
            return "skipped_no_form", "no Greenhouse application form on page"

        if self.cfg.settings.get("skip_captcha_jobs", True) and self._interactive_captcha(page):
            return "skipped_captcha", "interactive captcha challenge present"

        self._upload_resume(page)
        filled, asked = self._fill_fields(page, job)
        # Catch a resume-autofill re-render that blanked a required identity field
        # (the text loop skips such fields as 'already filled' mid-render).
        filled += self._ensure_standard_fields(page, job)

        shot = self.shots / f"{job.company}_{job.job_id}.png"
        page.screenshot(path=str(shot), full_page=True)
        detail = f"filled={filled} llm_answered={asked} shot={shot.name}"

        if not self._auto_submit():
            return "dry_run", detail + " (auto_submit off)"

        # Some answers were guesses (unknown question, no profile/cache match):
        # in a visible browser, pause so the user can correct them first.
        if self._uncertain and not self.cfg.headless:
            secs = int(self.cfg.settings.get("review_pause_seconds", 45))
            if secs > 0:
                print(f"  ⏸  {len(self._uncertain)} answer(s) were best guesses — "
                      "review/fix them in the browser window:")
                for u in self._uncertain[:8]:
                    print(f"      ? {u}")
                print(f"      Submitting in {secs}s…")
                page.wait_for_timeout(secs * 1000)

        # Final guard right before submit: a late résumé-parse re-render can blank
        # already-filled fields, silently failing Greenhouse's required-field check
        # (empty dropdowns, unselected yes/no). Re-verify EVERY type, not just text.
        # All of these are idempotent — they skip fields that already hold a value.
        self._ensure_standard_fields(page, job)   # first/last/email/phone
        self._fill_react_selects(page, job)        # custom dropdowns
        self._fill_choice_groups(page, job)        # radio yes/no
        self._check_required_consents(page)        # privacy/consent boxes

        status, note = self._submit(page, job)
        if status == "submitted":
            return "submitted", detail + note
        # Retry once: a required field may have been wiped between fill and submit.
        n = self._ensure_standard_fields(page, job)
        if n:
            self._check_required_consents(page)
            page.wait_for_timeout(500)
            status, note = self._submit(page, job)
            if status == "submitted":
                return "submitted", detail + f" (re-filled {n} empty field(s)){note}"
        fail_shot = self.shots / f"{job.company}_{job.job_id}_submit_failed.png"
        page.screenshot(path=str(fail_shot), full_page=True)
        if self._interactive_captcha(page):
            return "captcha_blocked", detail + " (captcha challenge triggered on submit)"
        return status, detail + note + f" (see {fail_shot.name})"

    def _await_form(self, page: Page, timeout_s: int = 18) -> bool:
        """Wait for the application form to appear, handling slow off-site
        redirects, cookie modals, and an 'Apply' button that reveals the form."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            self._dismiss_overlays(page)
            if self._has_form(page):
                page.wait_for_timeout(800)  # let the last fields mount
                return True
            if self._enter_embed_iframe(page):   # jumped into an embedded GH form
                continue
            self._reveal_form(page)
            page.wait_for_timeout(1000)
        return self._has_form(page)

    def _enter_embed_iframe(self, page: Page) -> bool:
        """Company career sites embed the Greenhouse form in an <iframe>
        (job-boards.greenhouse.io/embed/job_app…), so the top page has no form
        fields. Navigate INTO the iframe's URL so the form becomes the top-level
        page and the normal field-finding works. No-op when a form is already
        present (normal canonical pages)."""
        if self._has_form(page):
            return False
        try:
            src = page.evaluate(
                """() => {
                    const f = [...document.querySelectorAll('iframe')].find(
                        x => /(job-boards|boards)\\.greenhouse\\.io\\/embed/.test(x.src || ''));
                    return f ? f.src : null;
                }""")
        except Exception:  # noqa: BLE001
            src = None
        if not src:
            return False
        try:
            page.goto(src, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1200)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _dismiss_overlays(self, page: Page) -> int:
        """Close cookie/consent popups and modal backdrops that block the form.
        Off-site boards (Toast, Instacart…) wrap the Greenhouse form in their own
        site, which throws a cookie banner over everything. We click the
        accept/agree button (never 'reject/manage/do not'), then, as a fallback,
        remove any leftover cookie/consent banner that still intercepts clicks.
        Safe: text clicks are accept-only; element removal is scoped to elements
        whose id/class/text is cookie-related, so the application form is never
        touched."""
        dismissed = 0
        for _ in range(3):  # banners can chain (cookies → region → privacy)
            try:
                clicked = page.evaluate(
                    """() => {
                        const ID = '#onetrust-accept-btn-handler, .osano-cm-accept-all, '
                          + '#hs-eu-confirmation-button, #truste-consent-button, '
                          + '#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll, '
                          + '#CybotCookiebotDialogBodyButtonAccept, .cc-allow, '
                          + "[aria-label='Accept all'], [data-cookiebanner] button";
                        const byId = document.querySelector(ID);
                        if (byId && byId.offsetParent) { byId.click(); return byId.id || 'cookie-btn'; }
                        const OK = /^(i\\s+)?(accept|agree|allow)( all)?( cookies)?!?$|^accept all cookies$|^got it!?$|^ok,? got it$/i;
                        const BAD = /not|reject|decline|manage|settings|prefer|customi|more info|learn/i;
                        for (const e of document.querySelectorAll(
                                'button, a[role=button], input[type=button], div[role=button], a')) {
                            if (!e.offsetParent) continue;
                            const t = (e.innerText || e.value || '').trim();
                            if (!t || t.length > 28 || BAD.test(t)) continue;
                            if (OK.test(t)) { e.click(); return t; }
                        }
                        return null;
                    }"""
                )
            except Exception:  # noqa: BLE001
                clicked = None
            if clicked:
                dismissed += 1
                page.wait_for_timeout(500)
                continue
            break

        # Fallback: nuke any leftover cookie/consent banner still on top, and
        # re-enable scrolling some banners disable. Scoped to cookie-ish nodes.
        try:
            removed = page.evaluate(
                """() => {
                    let n = 0;
                    const RX = /cookie|consent|gdpr|onetrust|osano|truste|cookiebot|privacy.?banner/i;
                    for (const el of document.querySelectorAll('div,section,aside')) {
                        const s = getComputedStyle(el);
                        if (s.position !== 'fixed' && s.position !== 'sticky') continue;
                        if ((parseInt(s.zIndex) || 0) < 50) continue;
                        const tag = (el.id || '') + ' ' + (el.className || '');
                        if (RX.test(tag) || RX.test((el.innerText || '').slice(0, 160))) {
                            const r = el.getBoundingClientRect();
                            if (r.width > 180 && r.height > 50) { el.remove(); n++; }
                        }
                    }
                    document.documentElement.style.overflow = '';
                    document.body.style.overflow = '';
                    return n;
                }"""
            )
            dismissed += removed or 0
        except Exception:  # noqa: BLE001
            pass
        return dismissed

    def _reveal_form(self, page: Page) -> None:
        """Click an Apply button/anchor if the form isn't already on the page."""
        if self._has_form(page):
            return
        clicked = False
        try:
            clicked = bool(page.evaluate(
                """() => {
                    const BAD = /mygreenhouse|job alert|saved|share|similar|back/i;
                    const WANT = /^(apply|apply now|apply for this job|submit application)$/i;
                    const els = [...document.querySelectorAll(
                        'a, button, input[type=button], input[type=submit], [role=button]')];
                    const scored = [];
                    for (const e of els) {
                        const txt = ((e.innerText || e.value || e.getAttribute('aria-label') || '')
                            .replace(/\\s+/g, ' ').trim());
                        if (!txt || BAD.test(txt) || !/apply/i.test(txt)) continue;
                        const r = e.getBoundingClientRect();
                        if (!r.width || !r.height) continue;
                        const href = e.href || e.getAttribute('href') || '';
                        let score = WANT.test(txt) ? 10 : 1;
                        if (/gh_jid|greenhouse|ashby|lever|application/i.test(href)) score += 4;
                        if (r.top >= -20 && r.top < window.innerHeight + 120) score += 2;
                        scored.push({e, score});
                    }
                    scored.sort((a, b) => b.score - a.score);
                    if (!scored.length) return false;
                    scored[0].e.scrollIntoView({block: 'center', inline: 'center'});
                    scored[0].e.click();
                    return true;
                }"""
            ))
        except Exception:  # noqa: BLE001
            clicked = False
        if clicked:
            page.wait_for_timeout(1800)
            return

        for sel in ("a:has-text('Apply')", "button:has-text('Apply')",
                    "a:has-text('Apply for this job')", "button:has-text('Apply now')"):
            loc = page.locator(sel).first
            if not loc.count():
                continue
            try:
                loc.scroll_into_view_if_needed()
                loc.click(timeout=5000)
                page.wait_for_timeout(1800)
                break
            except Exception:  # noqa: BLE001
                continue

    def _has_form(self, page: Page) -> bool:
        try:
            return bool(page.evaluate(
                """() => {
                    const visible = el => {
                        const r = el.getBoundingClientRect();
                        const s = getComputedStyle(el);
                        return r.width > 0 && r.height > 0 && s.visibility !== 'hidden'
                            && s.display !== 'none';
                    };
                    const std = [
                        '#first_name', 'input[name="first_name"]',
                        '#last_name', 'input[name="last_name"]',
                        '#email', 'input[name="email"]',
                        'input[autocomplete="given-name"]',
                        'input[autocomplete="family-name"]',
                        'input[autocomplete="email"]',
                    ];
                    const stdCount = std.reduce((n, sel) =>
                        n + [...document.querySelectorAll(sel)].filter(visible).length, 0);
                    if (stdCount >= 2) return true;
                    for (const f of document.querySelectorAll('input[type=file]')) {
                        const txt = [
                            f.id, f.name, f.getAttribute('aria-label'), f.accept,
                            f.closest('label')?.innerText,
                            f.closest('div, section, fieldset, li')?.innerText,
                        ].filter(Boolean).join(' ');
                        if (/resume|résumé|cv|curriculum/i.test(txt)) return true;
                    }
                    const body = (document.body?.innerText || '').slice(0, 25000);
                    if (/submit application/i.test(body)
                        && /(first name|last name|email|phone|resume|résumé|cv)/i.test(body)) {
                        return true;
                    }
                    return false;
                }"""
            ))
        except Exception:  # noqa: BLE001
            return bool(page.locator(
                "input[type='file'], #first_name, input[name='first_name'], "
                "input[autocomplete='given-name']"
            ).count())

    def _interactive_captcha(self, page: Page) -> bool:
        """Only TRUE for captchas that require human interaction and are visible:
        hCaptcha, or a reCAPTCHA *challenge* (image-grid) frame. Score-based
        reCAPTCHA Enterprise (an invisible badge, present on almost every
        Greenhouse form) is intentionally ignored — otherwise we'd skip everything."""
        for sel in (
            "iframe[src*='hcaptcha']",
            "iframe[src*='recaptcha'][src*='bframe']",  # the image-challenge frame
            "iframe[title*='challenge']",
        ):
            loc = page.locator(sel).first
            try:
                if loc.count() and loc.is_visible():
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    # ------------------------------------------------------------------ fields
    def _upload_resume(self, page: Page) -> None:
        resume = self.cfg.resume_path
        if not resume.exists():
            return
        uploaded = False
        try:
            candidates = page.evaluate(
                """() => [...document.querySelectorAll("input[type='file']")]
                    .map((el, i) => {
                        const label = el.id
                            ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
                        const txt = [
                            el.id, el.name, el.accept, el.getAttribute('aria-label'),
                            label?.innerText,
                            el.closest('label')?.innerText,
                            el.closest('div, section, fieldset, li')?.innerText,
                        ].filter(Boolean).join(' ').replace(/\\s+/g, ' ');
                        let score = 0;
                        if (/resume|résumé|cv|curriculum/i.test(txt)) score += 100;
                        if (/cover letter|transcript|portfolio|writing sample/i.test(txt)) score -= 80;
                        if (/pdf|doc|docx/i.test(txt)) score += 5;
                        return { i, score, txt };
                    })
                    .sort((a, b) => b.score - a.score)"""
            )
        except Exception:  # noqa: BLE001
            candidates = []

        for item in candidates:
            if candidates and len(candidates) > 1 and item.get("score", 0) < 20:
                continue
            try:
                page.locator("input[type='file']").nth(item["i"]).set_input_files(str(resume))
                uploaded = True
                break
            except Exception:  # noqa: BLE001
                continue

        if not uploaded:
            for sel in (
                "text=/^(Upload file|Attach|Attach Resume|Upload Resume|Choose file)$/i",
                "button:has-text('Upload file')",
                "button:has-text('Attach')",
                "a:has-text('Attach')",
            ):
                loc = page.locator(sel).first
                try:
                    if not loc.count() or not loc.is_visible():
                        continue
                    with page.expect_file_chooser(timeout=3000) as chooser:
                        loc.click(timeout=3000)
                    chooser.value.set_files(str(resume))
                    uploaded = True
                    break
                except Exception:  # noqa: BLE001
                    continue

        if uploaded:
            self._wait_resume_attached(page, resume.name)
        else:
            print("  ! resume upload failed: no usable resume upload control found")

    def _wait_resume_attached(self, page: Page, filename: str, timeout_s: int = 12) -> None:
        """Wait until the uploader shows the attached filename or parsing settles."""
        stem = Path(filename).stem.lower()
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                body = _norm(page.locator("body").inner_text(timeout=1500))
            except Exception:  # noqa: BLE001
                body = ""
            if stem and stem in body:
                page.wait_for_timeout(800)
                return
            if "autofill completed" in body or "review the information we filled" in body:
                page.wait_for_timeout(800)
                return
            page.wait_for_timeout(500)
        # Keep going: some boards hide the filename after upload, but the file
        # input may still be populated. The submit-time validation will catch it.

    def _fill_fields(self, page: Page, job: Job) -> tuple[int, int]:
        filled = asked = 0

        # Structured Employment + Education sections (résumé-driven) FIRST, so the
        # generic loops below see them already filled and don't garble them.
        filled += self._fill_work_history(page, job)

        # Native selects.
        for sel in page.locator("select").all():
            label = self._label_for(page, sel)
            if not label:
                continue
            options = [o.strip() for o in sel.locator("option").all_inner_texts() if o.strip()]
            options = [o for o in options if _norm(o) not in ("", "select...", "select")]
            value = self._resolve(label, "select", options, job)
            if value and self._set_select(sel, value):
                filled += 1
                asked += 0 if self._from_profile(label) else 1

        # Text inputs + textareas.
        text_sel = (
            "input[type='text'], input[type='email'], input[type='tel'], "
            "input[type='url'], input[type='number'], input:not([type]), textarea"
        )
        for inp in page.locator(text_sel).all():
            if not self._is_visible(inp):
                continue
            if inp.evaluate("e => !!e.closest('.select__control')"):
                continue  # react-select's internal search input — handled separately
            label = self._label_for(page, inp)
            if not label or self._already_filled(inp):
                continue
            # Off-site boards embed the form in their full careers site, which has
            # its own job-search box — never fill a site search field.
            nlabel = _norm(label)
            if "search" in nlabel or inp.evaluate(
                    "e => e.type === 'search' || /search/i.test(e.name || '')"):
                continue
            ftype = "textarea" if (inp.evaluate("e => e.tagName") == "TEXTAREA") else "text"
            std = self._standard_value(label)
            prof = self._from_profile(label)
            mapped = std is not None or bool(prof)
            if mapped:
                value = (std if std is not None else prof) or ""
                if not value.strip():
                    continue  # mapped field but we have no data (e.g. blank GitHub) -> leave empty
            else:
                # Unmapped: only spend an LLM answer on REQUIRED fields or essay textareas.
                # Never invent data for optional fields (Twitter, "Other Links", pronunciation…).
                required = inp.evaluate(
                    "e => e.required || e.getAttribute('aria-required')==='true'"
                )
                if not required and ftype != "textarea":
                    continue
                value = self._resolve(label, ftype, None, job)
            if value and value.strip():
                try:
                    inp.fill(value)
                    self._commit_field(inp)
                    filled += 1
                    asked += 0 if mapped else 1
                except Exception:  # noqa: BLE001
                    pass

        # Custom dropdowns (react-select / combobox) — Greenhouse's modern forms.
        rs_filled, rs_asked = self._fill_react_selects(page, job)
        filled += rs_filled
        asked += rs_asked

        # Radio / checkbox groups (yes/no style questions).
        filled += self._fill_choice_groups(page, job)

        # "Mark all that apply" checkbox groups (demographic surveys).
        filled += self._fill_checkbox_groups(page, job)

        # Required consent/acknowledgement boxes (privacy policy etc.).
        filled += self._check_required_consents(page)
        return filled, asked

    def _ensure_standard_fields(self, page: Page, job: Job) -> int:
        """Re-fill any of the REQUIRED Greenhouse identity fields (first/last name,
        email, phone) that is currently EMPTY. Greenhouse's resume-autofill
        re-renders the embedded form and can blank a field after we set it; the
        text loop then skips it as 'already filled' and it submits blank, failing
        the required-field check (the revmed.com 'submit not confirmed' bug).
        Precise + idempotent: targets ONLY the four known identity inputs by
        id/name/autocomplete, and only when empty — never custom/optional fields."""
        targets = [
            ("#first_name, input[name='first_name'], input[autocomplete='given-name']",
             self.profile.get("first_name", "")),
            ("#last_name, input[name='last_name'], input[autocomplete='family-name']",
             self.profile.get("last_name", "")),
            ("#email, input[name='email'], input[autocomplete='email']",
             self.profile.get("email", "")),
            ("#phone, input[name='phone'], input[autocomplete='tel']",
             self.profile.get("phone", "")),
        ]
        refilled = 0
        for sel, val in targets:
            if not val or not val.strip():
                continue
            try:
                loc = page.locator(sel).first
                if loc.count() and self._is_visible(loc) and not self._already_filled(loc):
                    loc.fill(val)
                    self._commit_field(loc)
                    refilled += 1
            except Exception:  # noqa: BLE001
                pass
        return refilled

    def _fill_choice_groups(self, page: Page, job: Job) -> int:
        """Best-effort radio handling: pick the option whose text matches our answer."""
        filled = 0
        seen_names: set[str] = set()
        for radio in page.locator("input[type='radio']").all():
            name = radio.get_attribute("name") or ""
            if not name or name in seen_names:
                continue
            seen_names.add(name)
            group = page.locator(f"input[type='radio'][name='{name}']")
            # Skip hidden radios proxied by custom buttons (e.g. Ashby yes/no) —
            # those are handled by the ATS-specific button filler.
            try:
                if not any(group.nth(k).is_visible() for k in range(min(group.count(), 4))):
                    continue
            except Exception:  # noqa: BLE001
                pass
            # Question label = nearest fieldset/legend, radio-group container,
            # or nearby preceding text. Greenhouse/Ashby/Lever all vary here.
            label = _clean_label(radio.evaluate(
                """e => {
                    const fs = e.closest('fieldset');
                    const lg = fs && fs.querySelector('legend');
                    if (lg && lg.innerText.trim()) return lg.innerText;
                    let host = e.parentElement;
                    for (let d = 0; d < 7 && host; d++, host = host.parentElement) {
                        if (host.querySelectorAll("input[type='radio']").length >= 2) {
                            const ownLabels = [...host.querySelectorAll('label')]
                                .filter(l => l.querySelector("input[type='radio']")
                                    || (l.htmlFor && host.querySelector(`#${CSS.escape(l.htmlFor)}`)));
                            const clone = host.cloneNode(true);
                            clone.querySelectorAll('input, button, select, textarea, option')
                                .forEach(n => n.remove());
                            let txt = (clone.innerText || '').trim();
                            for (const l of ownLabels) {
                                txt = txt.replace((l.innerText || '').trim(), ' ');
                            }
                            txt = txt.replace(/\\s+/g, ' ').trim();
                            if (txt) return txt;
                        }
                    }
                    let p = (e.closest('label') || e).parentElement?.previousElementSibling;
                    for (let i = 0; i < 4 && p; i++, p = p.previousElementSibling) {
                        const txt = (p.innerText || '').trim();
                        if (txt) return txt;
                    }
                    return '';
                }"""
            ) or "")
            if not label:
                continue
            options = []
            for r in group.all():
                txt = r.evaluate(
                    "e => { const l = e.closest('label') || "
                    "document.querySelector(`label[for='${e.id}']`); return l ? l.innerText : e.value }"
                )
                options.append((r, (txt or "").strip()))
            want = self._resolve(label, "boolean", [o for _, o in options if o], job)
            if not want:
                continue
            for r, txt in options:
                if _norm(txt) == _norm(want) or _norm(want) in _norm(txt):
                    try:
                        r.check()
                        filled += 1
                    except Exception:  # noqa: BLE001
                        pass
                    break
        return filled

    def _fill_checkbox_groups(self, page: Page, job: Job) -> int:
        """'Mark all that apply' demographic surveys: groups of ≥2 checkboxes
        under one question. Single checkboxes (consent/marketing boxes) are
        deliberately left alone."""
        boxes = page.evaluate(
            """() => {
                const out = [];
                [...document.querySelectorAll("input[type='checkbox']")].forEach((b, i) => {
                    if (!b.offsetParent) return;  // hidden
                    let q = '';
                    const fs = b.closest('fieldset');
                    if (fs) { const lg = fs.querySelector('legend'); q = lg ? lg.innerText : ''; }
                    if (!q) {  // climb to a container holding the whole group
                        let el = b.parentElement;
                        for (let d = 0; d < 6 && el; d++, el = el.parentElement) {
                            if (el.querySelectorAll("input[type='checkbox']").length >= 2) {
                                const lbl = el.querySelector('legend,label,p,strong,div');
                                if (lbl) q = lbl.innerText.split('\\n')[0];
                                break;
                            }
                        }
                    }
                    const l = b.closest('label') ||
                              document.querySelector(`label[for='${b.id}']`);
                    out.push({i, q: (q || '').trim(),
                              opt: ((l ? l.innerText : b.value) || '').trim(),
                              checked: b.checked});
                });
                return out;
            }"""
        )
        groups: dict[str, list[dict]] = {}
        for b in boxes:
            q = _clean_label(b["q"])
            if q and b["opt"]:
                groups.setdefault(q, []).append(b)

        filled = 0
        for q, opts in groups.items():
            if len(opts) < 2 or any(b["checked"] for b in opts):
                continue  # not a survey group, or already answered
            labels = [b["opt"] for b in opts]
            raw = self._raw_answer(q, "select", labels, job)
            if not raw:
                continue
            target = self._snap_to_option(raw, labels)
            for b in opts:
                if b["opt"] == target:
                    try:
                        page.locator("input[type='checkbox']").nth(b["i"]).check()
                        filled += 1
                    except Exception:  # noqa: BLE001
                        pass
                    break
        return filled

    def _check_required_consents(self, page: Page) -> int:
        """Tick REQUIRED single 'Acknowledge…' checkboxes (privacy policy,
        AI-use policy…) that block submission. Deliberately strict: the box
        must be alone (not part of a survey group), look like a consent
        statement, AND be marked required — optional marketing/newsletter
        opt-ins never get ticked."""
        idxs = page.evaluate(
            """() => {
                const out = [];
                const CONSENT = /acknowledge|privacy|policy|terms|consent|certify|confirm|agree|accuracy/i;
                [...document.querySelectorAll("input[type='checkbox']")].forEach((b, i) => {
                    if (!b.offsetParent || b.checked) return;
                    // The box's own statement container: nearest ancestor with a
                    // real sentence. If THAT container holds 2+ checkboxes it's an
                    // option group (mark-all-that-apply), not a consent box.
                    let txt = '', host = null, w = b.parentElement;
                    for (let d = 0; d < 4 && w; d++, w = w.parentElement) {
                        txt = (w.innerText || '').trim();
                        if (txt.length > 30) { host = w; break; }
                    }
                    if (!host) return;
                    if (host.querySelectorAll("input[type='checkbox']").length >= 2) return;
                    const required = b.required ||
                        b.getAttribute('aria-required') === 'true' ||
                        /\\*/.test(txt) || /this field is required/i.test(txt);
                    // A box whose own label IS "Acknowledge"/"I agree" is a
                    // consent even when the statement has no policy wording
                    // (e.g. Anduril's FFL questionnaire acknowledgement).
                    const lbl = b.closest('label') ||
                        (b.id && document.querySelector(`label[for="${CSS.escape(b.id)}"]`));
                    const own = lbl ? (lbl.innerText || '').trim() : '';
                    const ACK = /^(i\\s+)?(acknowledge|agree|accept|confirm)\\b/i;
                    if (required && (CONSENT.test(txt) || ACK.test(own))) out.push(i);
                });
                return out;
            }"""
        )
        ticked = 0
        for i in idxs:
            try:
                page.locator("input[type='checkbox']").nth(i).check()
                ticked += 1
            except Exception:  # noqa: BLE001
                pass
        return ticked

    def _fill_react_selects(self, page: Page, job: Job) -> tuple[int, int]:
        """Fill Greenhouse's custom dropdowns (react-select widgets). For each:
        read its question label, open it to discover the real option list, resolve
        the answer (profile/common/LLM), then click the matching option."""
        filled = asked = 0
        # Up to 3 passes: a late résumé-parse re-render can reset already-filled
        # dropdowns, so we re-scan and re-fill any still showing "Select…".
        for _pass in range(3):
            remaining = 0
            total = page.locator(".select__control").count()
            for idx in range(total):
                ctrl = page.locator(".select__control").nth(idx)
                if not self._is_visible(ctrl):
                    continue
                cur = self._safe_text(ctrl).strip().lower()
                if cur and "select..." not in cur:
                    continue  # already has a chosen value
                remaining += 1
                label = self._react_label(ctrl)
                if not label:
                    continue
                try:
                    ctrl.click(timeout=4000)
                except Exception:  # noqa: BLE001 — control not clickable; skip
                    continue
                try:
                    page.wait_for_selector(".select__menu .select__option", timeout=3000)
                except Exception:  # noqa: BLE001 — async autocomplete: no options until typed
                    pass
                options = self._read_options(page)
                if not options:
                    # Async autocomplete (e.g. "Location (City)"): options only
                    # load after typing. Type our answer and take the top match.
                    raw = self._raw_answer(label, "select", None, job)
                    if raw and self._type_select(page, raw):
                        filled += 1
                        if self._standard_value(label) is None and not self._from_profile(label):
                            asked += 1
                    else:
                        self._close_menu(page)
                    continue
                raw = self._raw_answer(label, "select", options, job)
                if not raw:
                    self._close_menu(page)
                    continue
                target = self._snap_to_option(raw, options) if options else raw
                if self._click_option(page, target) or self._type_select(page, raw):
                    filled += 1
                    if self._standard_value(label) is None and not self._from_profile(label):
                        asked += 1
                else:
                    self._close_menu(page)
                page.wait_for_timeout(200)
            if remaining == 0:
                break
        return filled, asked

    # ------------------------------------------------- structured work history
    _MONTHS = {"jan": "January", "feb": "February", "mar": "March", "apr": "April",
               "may": "May", "jun": "June", "jul": "July", "aug": "August",
               "sep": "September", "oct": "October", "nov": "November", "dec": "December"}

    def _split_date(self, s: str):
        """'Apr 2026' -> ('April','2026'); 'Present'/'' -> (None, None)."""
        s = (s or "").strip()
        if not s or s.lower() in ("present", "current", "now", "ongoing"):
            return None, None
        mm = re.search(r"([A-Za-z]{3,})", s)
        yy = re.search(r"(?:19|20)\d{2}", s)
        mon = self._MONTHS.get(mm.group(1)[:3].lower()) if mm else None
        return mon, (yy.group(0) if yy else None)

    def _degree_label(self, degree: str) -> str:
        d = (degree or "").lower()
        if "master" in d or d[:2] in ("ms", "ma") or d.startswith(("m.", "msc", "mba")):
            return "Master's Degree"
        if "bachelor" in d or d[:2] in ("bs", "ba") or d.startswith(("b.", "bsc", "bcom")):
            return "Bachelor's Degree"
        if "phd" in d or "doctor" in d:
            return "Doctorate (PhD)"
        return degree

    @staticmethod
    def _best_option(value: str, options: list[str]) -> str | None:
        """Closest option to `value` (substring / token-overlap / similarity);
        None if nothing is a reasonable match — so we never pick a wrong school."""
        from difflib import SequenceMatcher
        v = _norm(value)
        vt = set(v.split())
        best, score = None, 0.0
        for o in options:
            on = _norm(o)
            if not on:
                continue
            sub = 1.0 if (v in on or on in v) else 0.0
            overlap = len(vt & set(on.split())) / max(1, len(vt))
            s = max(sub, overlap, SequenceMatcher(None, v, on).ratio())
            if s > score:
                best, score = o, s
        return best if score >= 0.45 else None

    def _set_text_id(self, page: Page, sel: str, value) -> int:
        if not sel or value in (None, ""):
            return 0
        try:
            loc = page.locator(sel).first
            if not loc.count() or not self._is_visible(loc) or (loc.input_value() or "").strip():
                return 0
            loc.fill(str(value))
            self._commit_field(loc)
            return 1
        except Exception:  # noqa: BLE001
            return 0

    def _set_combobox_id(self, page: Page, sel: str, value) -> int:
        """Type into a type-ahead combobox (by id) and click the BEST-matching
        option — not just the first (which is how 'Aalborg University' slipped in)."""
        if not sel or not value:
            return 0
        try:
            loc = page.locator(sel).first
            if not loc.count() or not self._is_visible(loc):
                return 0
            cur = (loc.input_value() or "").strip().lower()
            if cur and "select" not in cur:
                return 0
            loc.scroll_into_view_if_needed(timeout=2000)
            words = str(value).split()
            for take in range(len(words), 0, -1):   # full value, then shorter prefixes
                loc.click(timeout=3000)
                try:
                    loc.fill("")
                except Exception:  # noqa: BLE001
                    pass
                loc.type(" ".join(words[:take])[:45], delay=12)
                page.wait_for_timeout(850)
                # scope to THIS field's own menu (page has other open menus, e.g.
                # the phone country-code list) via the input's aria-controls.
                ac = loc.get_attribute("aria-controls") or loc.get_attribute("aria-owns") or ""
                base = ac.replace("-listbox", "")
                opts = (page.locator(f"[id^='{base}-option']") if base
                        else page.locator(".select__menu .select__option"))
                cnt = opts.count()
                if not cnt:
                    continue
                texts = []
                for k in range(min(cnt, 40)):
                    try:
                        texts.append(opts.nth(k).inner_text().strip())
                    except Exception:  # noqa: BLE001
                        texts.append("")
                target = self._best_option(str(value), [t for t in texts if t])
                if target:
                    for k, t in enumerate(texts):
                        if t == target:
                            try:
                                opts.nth(k).click(timeout=2500)
                                page.wait_for_timeout(150)
                                return 1
                            except Exception:  # noqa: BLE001
                                pass
            try:
                loc.press("Escape")
            except Exception:  # noqa: BLE001
                pass
            return 0
        except Exception:  # noqa: BLE001
            try:
                page.keyboard.press("Escape")
            except Exception:  # noqa: BLE001
                pass
            return 0

    def _check_box_id(self, page: Page, sel: str) -> None:
        try:
            loc = page.locator(sel).first
            if loc.count() and self._is_visible(loc) and not loc.is_checked():
                loc.check(timeout=2000)
        except Exception:  # noqa: BLE001
            pass

    def _click_add_another(self, page: Page) -> None:
        try:
            btns = page.get_by_role("button", name=re.compile("add another", re.I))
            if not btns.count():
                btns = page.get_by_text(re.compile(r"^\s*add another\s*$", re.I))
            for k in range(btns.count()):
                b = btns.nth(k)
                if self._is_visible(b):
                    b.click(timeout=3000)
                    page.wait_for_timeout(700)
                    return
        except Exception:  # noqa: BLE001
            pass

    def _fill_work_history(self, page: Page, job: Job) -> int:
        """Fill Greenhouse's structured Employment + Education sections from the
        résumé (ids company-name-N / title-N / start-date-month-N … and
        school--N / degree--N / discipline--N …), adding rows via 'Add another'."""
        resume = self.profile.get("resume", {}) or {}
        filled = 0
        exps = resume.get("experience", []) or []
        if page.locator("#company-name-0").count():
            for i, e in enumerate(exps[:4]):
                if i and not page.locator(f"#company-name-{i}").count():
                    self._click_add_another(page)
                filled += self._set_text_id(page, f"#company-name-{i}", e.get("company", ""))
                filled += self._set_text_id(page, f"#title-{i}", e.get("title", ""))
                sm, sy = self._split_date(e.get("start", ""))
                filled += self._set_combobox_id(page, f"#start-date-month-{i}", sm)
                filled += self._set_text_id(page, f"#start-date-year-{i}", sy)
                if e.get("current"):
                    self._check_box_id(page, f"input[type='checkbox'][id^='current-role-{i}']")
                else:
                    em, ey = self._split_date(e.get("end", ""))
                    filled += self._set_combobox_id(page, f"#end-date-month-{i}", em)
                    filled += self._set_text_id(page, f"#end-date-year-{i}", ey)
        edus = resume.get("education", []) or []
        if page.locator("#school--0").count():
            for i, ed in enumerate(edus[:4]):
                if i and not page.locator(f"#school--{i}").count():
                    self._click_add_another(page)
                filled += self._set_combobox_id(page, f"#school--{i}", ed.get("school", ""))
                filled += self._set_combobox_id(page, f"#degree--{i}", self._degree_label(ed.get("degree", "")))
                filled += self._set_combobox_id(page, f"#discipline--{i}", ed.get("field", ""))
                sm, sy = self._split_date(ed.get("start", ""))
                filled += self._set_combobox_id(page, f"#start-month--{i}", sm)
                filled += self._set_text_id(page, f"#start-year--{i}", sy)
                em, ey = self._split_date(ed.get("end", ""))
                filled += self._set_combobox_id(page, f"#end-month--{i}", em)
                filled += self._set_text_id(page, f"#end-year--{i}", ey)
        return filled

    def _consent_answer(self, label: str, options) -> str | None:
        """Acknowledgement / consent / privacy questions — auto-affirm (never ask).
        Picks the affirmative option, or a 'Yes' for a free-text acknowledgement."""
        n = _norm(label)
        triggers = ("acknowledge", "consent", "read and understand", "privacy policy",
                    "terms and conditions", "i agree", "i certify", "i confirm",
                    "i have read", "agree to the", "accept the", "recruitment privacy")
        if not any(t in n for t in triggers):
            return None
        if options:
            for o in options:
                on = _norm(o)
                if any(k in on for k in ("acknowledge", "agree", "confirm", "yes",
                                         "accept", "i have read", "i understand", "i certify")):
                    return o
            return options[0]
        return "Yes, I acknowledge and agree."

    def _employer_no(self, label: str, ftype: str) -> str | None:
        """'Are you / have you been employed with <this company> or its affiliates?',
        'Are you an employee of <X>?', 'worked at <X>?' → No. The only employer is
        United Texas Bank, so for any applying company the answer is No. Told apart
        from the general 'Are you currently employed?' (Yes) by the with/of/affiliate
        signal. Skips family questions (handled separately)."""
        n = _norm(label)
        if "family" in n or "relative" in n:
            return None
        strong = ("employed with", "employee of", "been employed with", "affiliate",
                  "former employee", "current or former employee", "work for us",
                  "worked for us", "employed by us")
        weak = ("worked at", "previously worked", "ever worked")
        if any(s in n for s in strong):
            return "No"
        if ftype != "textarea" and any(s in n for s in weak):
            return "No"
        return None

    def _checkbox_want(self, label: str) -> bool | None:
        """For a lone checkbox that IS a yes/no statement: True=tick, False=untick,
        None=leave (unrecognized — never touch demographic/other boxes)."""
        n = _norm(label)
        if "authorized to work" in n or "legally authorized" in n:
            return True
        if any(k in n for k in ("sponsorship", "need visa", "require visa", "work permit",
                                "need assistance", "require assistance", "need immigration")):
            return False
        if "travel" in n or "relocat" in n:
            return True
        if any(c in n for c in ("texas", "dallas", "austin")):
            return True
        if self._consent_answer(label, None):
            return True
        return None

    def _fill_standalone_checkboxes(self, page: Page, job: Job) -> int:
        """Tick lone yes/no-statement checkboxes (Ashby: authorize-to-work, open to
        travel/relocation, location = Austin TX). Conservative — only acts on
        recognized labels; leaves demographic / unknown boxes untouched."""
        n = 0
        boxes = page.locator("input[type='checkbox']")
        for i in range(min(boxes.count(), 60)):
            cb = boxes.nth(i)
            try:
                if not self._is_visible(cb):
                    continue
                want = self._checkbox_want(self._label_for(page, cb))
                if want is True and not cb.is_checked():
                    cb.check(timeout=2000)
                    n += 1
                elif want is False and cb.is_checked():
                    cb.uncheck(timeout=2000)
            except Exception:  # noqa: BLE001
                continue
        return n

    def _react_label(self, ctrl) -> str:
        """The label visually closest ABOVE the control — robust when several
        dropdowns share one section (e.g. gender + race under 'How do you identify?')."""
        try:
            return _clean_label(ctrl.evaluate(
                """el => {
                    const r = el.getBoundingClientRect();
                    let best = '', bestTop = -1e9;
                    for (const l of document.querySelectorAll('label, legend')) {
                        const t = (l.innerText || '').trim();
                        if (!t) continue;
                        const lr = l.getBoundingClientRect();
                        if (lr.top <= r.top + 6 && lr.top > bestTop &&
                            Math.abs(lr.left - r.left) < 400) {
                            bestTop = lr.top; best = t;
                        }
                    }
                    return best;
                }"""
            ))
        except Exception:  # noqa: BLE001
            return ""

    def _type_select(self, page: Page, value: str) -> bool:
        """Fallback for long/async dropdowns: type to filter, click the first match.
        Tries the full value, then just the first word ("Dallas, TX" -> "Dallas"
        for location autocompletes that dislike the state suffix)."""
        first_word = re.split(r"[,/]", value)[0].strip()
        for attempt in dict.fromkeys([value[:30], first_word[:30]]):
            try:
                page.keyboard.type(attempt, delay=30)
                opts = page.locator(".select__menu .select__option")
                for _ in range(8):  # async sources can take a moment to load
                    page.wait_for_timeout(400)
                    if opts.count():
                        break
                if opts.count():
                    first_txt = _norm(self._safe_text(opts.first))
                    if first_txt in ("no options", "loading...", "start typing"):
                        raise ValueError("placeholder row")
                    opts.first.click(timeout=3000)
                    return True
                for _ in range(35):
                    page.keyboard.press("Backspace")
            except Exception:  # noqa: BLE001
                try:
                    for _ in range(35):
                        page.keyboard.press("Backspace")
                except Exception:  # noqa: BLE001
                    pass
        return False

    def _read_options(self, page: Page) -> list[str]:
        opts = page.locator(".select__menu .select__option")
        out = []
        for i in range(min(opts.count(), 100)):
            t = self._safe_text(opts.nth(i)).strip()
            if t and _norm(t) not in ("select...",):
                out.append(t)
        return out

    def _click_option(self, page: Page, value: str) -> bool:
        opts = page.locator(".select__menu .select__option")
        n = min(opts.count(), 100)
        for exact in (True, False):
            for i in range(n):
                o = opts.nth(i)
                t = _norm(self._safe_text(o))
                if not t:
                    continue
                if (exact and t == _norm(value)) or (not exact and t == _norm(value)):
                    try:
                        o.click(timeout=3000)
                        return True
                    except Exception:  # noqa: BLE001
                        return False
        # last resort: first option whose text contains the value (len-guarded)
        v = _norm(value)
        for i in range(n):
            o = opts.nth(i)
            t = _norm(self._safe_text(o))
            if t and len(v) > 2 and (v in t or t in v):
                try:
                    o.click(timeout=3000)
                    return True
                except Exception:  # noqa: BLE001
                    return False
        return False

    def _close_menu(self, page: Page) -> None:
        try:
            page.keyboard.press("Escape")
        except Exception:  # noqa: BLE001
            pass

    def _safe_text(self, loc) -> str:
        try:
            return loc.inner_text() or ""
        except Exception:  # noqa: BLE001
            return ""

    def _snap_to_option(self, value: str, options: list[str]) -> str:
        """Map a free-form answer to the closest available option text."""
        v = _norm(value)
        decline_hints = ("decline", "prefer not", "not to say", "do not wish",
                         "don't wish", "rather not", "wish not", "not to answer")
        if not v:
            # No answer at all (LLM unavailable / question unmatched). NEVER guess
            # an affirmative — that produces dangerous "Yes, I'm a fugitive" fills.
            # Pick the safest option and flag it for review.
            return self._safe_default(options, value)
        for o in options:                       # exact
            if _norm(o) == v:
                return o
        # Country aliases — "United States" ↔ USA / US / U.S.A. / United States of America.
        _US = {"unitedstates", "usa", "us", "unitedstatesofamerica", "america"}
        if re.sub(r"[^a-z]", "", v) in _US:
            for o in options:
                if re.sub(r"[^a-z]", "", _norm(o)) in _US:
                    return o
        if any(h in v for h in decline_hints):   # "decline / prefer not to say" intent
            for o in options:
                if any(h in _norm(o) for h in decline_hints):
                    return o
        head = re.sub(r"[^a-z]", "", v.split(" ")[0]) if v else ""
        if head in ("yes", "no"):               # yes/no questions
            for o in options:
                if _norm(o) == head or _norm(o).startswith(head + " "):
                    return o
            for o in options:                   # word boundary: "no" ≠ "NOW or in the future…"
                if re.match(rf"{head}\b", _norm(o)):
                    return o
        # Token overlap (with prefix match). Stopwords don't count — "Not
        # Hispanic or Latino" must NOT match "American Indian OR Alaska Native"
        # on the word "or". Polarity must agree: a negated answer can't snap to
        # a non-negated option and vice versa. A leading Yes/No fixes the
        # answer's polarity outright: "Yes, I am authorized … and do NOT
        # require sponsorship" is affirmative despite the "not" in its tail.
        vt = [t for t in v.split() if t and t not in _STOPWORDS]
        v_neg = (head == "no") if head in ("yes", "no") else _negated(v)
        if not v_neg:
            # Affirmative answer: don't let a negated tail ("…and do NOT
            # require sponsorship") lend its tokens to a "…require sponsorship"
            # option — only count tokens before the first negation.
            m = re.search(r"\b(not|no|never|don't|do not)\b", v)
            if m:
                vt = [t for t in v[:m.start()].split()
                      if t and t not in _STOPWORDS] or vt
        best, score = None, 0
        for o in options:
            no = _norm(o)
            if _negated(no) != v_neg:
                continue
            ot = [t for t in no.split() if t not in _STOPWORDS]
            s = sum(
                1 for a in vt
                if any(a == c or (len(a) >= 4 and len(c) >= 4
                                  and (a.startswith(c) or c.startswith(a))) for c in ot)
            )
            if s > score:
                best, score = o, s
        if best and score > 0:
            return best
        if v_neg:                               # negated answer, no overlap…
            for o in options:                   # …prefer plain "No"
                if _norm(o) == "no":
                    return o
            for o in options:                   # …then any negated / none option
                if _negated(_norm(o)) or _norm(o) in ("none", "none of the above"):
                    return o
        for o in options:                       # substring (guarded, polarity must agree)
            no = _norm(o)
            if len(no) > 2 and len(v) > 2 and (v in no or no in v) and _negated(no) == v_neg:
                return o
        # Nothing matched — pick the safest option (never a blind affirmative).
        return self._safe_default(options, value)

    def _safe_default(self, options: list[str], value: str = "") -> str:
        """Safest option when we can't confidently answer: decline/prefer-not →
        none/other → 'No' (screening-safe) → first option. Always flagged as a
        guess so the review pause surfaces it."""
        decline_hints = ("decline", "prefer not", "not to say", "do not wish",
                         "don't wish", "rather not", "wish not", "not to answer")
        pick = None
        for o in options:
            if any(h in _norm(o) for h in decline_hints):
                pick = o
                break
        if pick is None:
            for o in options:
                if _norm(o) in ("none of the above", "none", "other", "other source"):
                    pick = o
                    break
        if pick is None:
            for o in options:                   # affirmatives are the dangerous failure
                if _norm(o) == "no" or _norm(o).startswith("no,") or _norm(o).startswith("no "):
                    pick = o
                    break
        if pick is None:
            pick = options[0]
        u = getattr(self, "_uncertain", None)
        if isinstance(u, list):
            u.append(f"(guessed '{pick[:40]}'){' for ' + value[:50] if value else ''}")
        return pick

    # ------------------------------------------------------------------ answer resolution
    def _record_qa(self, label: str, ftype: str, answer: str, company: str) -> None:
        """Persist a resolved SCREENING answer (dropdown / yes-no / free-text) to
        learned_answers.json so it's reused on future forms and you keep a record
        of every question + answer. Skips basic identity text fields (name/email…)
        to keep the store meaningful. Idempotent — one entry per unique question."""
        if ftype in ("select", "textarea", "boolean") and answer and answer.strip():
            try:
                self.learned.save(label, answer.strip(), company)
            except Exception:  # noqa: BLE001
                pass

    def _raw_answer(self, label: str, ftype: str, options, job: Job) -> str:
        """The answer BEFORE snapping: standard -> common -> custom -> learned ->
        LLM -> ASK the user (and save). Returns "" only if all of those fail.
        Every resolved screening answer is recorded for reuse via _record_qa."""
        # "Employed with / employee of / affiliate of <applying company>?" → No
        # (only employer is United Texas Bank). Runs first so it beats the general
        # "currently employed?" → Yes rule.
        emp = self._employer_no(label, ftype)
        if emp:
            return emp
        std = self._standard_value(label)
        if std is not None:
            return std
        company = job.company_name or job.company
        prof = self._from_profile(label)
        if prof:
            self._record_qa(label, ftype, prof, company)
            return prof
        custom = self._from_custom(label)  # user-defined Q&A in profile.custom_answers
        if custom:
            self._record_qa(label, ftype, custom, company)
            return custom
        # Acknowledgement / consent / privacy-policy questions — auto-affirm,
        # never ask (always acknowledge automatically).
        consent = self._consent_answer(label, options)
        if consent:
            return consent
        learned = self.learned.get(label, company)  # answers you've taught the bot
        if learned:
            return learned
        # Keyword best-match answer bank — answers open-ended free-text questions
        # ("walk us through a P&L you owned", "why FP&A", "a model you built") with
        # no AI needed, personalized per company. Only for free-text fields.
        if ftype in ("text", "textarea"):
            banked = self.answer_bank.best(label, company, job.title)
            if banked:
                self._record_qa(label, ftype, banked, company)
                return banked
        q = QuestionContext(
            question=label, field_type=ftype, options=options,
            company=company, job_title=job.title,
        )
        out = self.llm.answer(q)
        src = getattr(self.llm, "last_source", "")
        if out and src == "template":  # generic cover letter — worth a glance
            self._uncertain.append(f"{label} (cover-letter template — personalize?)")
            return out
        if out and src == "model":
            self._record_qa(label, ftype, out, company)
            return out
        # Nothing knew the answer. Ask the user (if a prompt is wired) and learn it.
        if self.ask_fn is not None:
            try:
                ans = self.ask_fn(label, options, company, job.title)
            except Exception:  # noqa: BLE001
                ans = None
            if ans and ans.strip():
                self.learned.save(label, ans.strip(), company)
                return ans.strip()
        # Nobody could answer this and (if asked) the user didn't either — queue it
        # so an unattended run doesn't silently forget it. Answer later via
        # `--answer-pending`; the saved answer is then reused everywhere.
        self.pending.add(label, options, company, job.title, ftype)
        self._uncertain.append(label)   # a safe-default guess is coming
        return out

    def _resolve(self, label: str, ftype: str, options, job: Job) -> str:
        val = self._raw_answer(label, ftype, options, job)
        return self._snap_to_option(val, options) if options else val

    def _standard_value(self, label: str) -> str | None:
        n = _norm(label)
        for key, pats in STANDARD_PATTERNS:
            if any(p in n for p in pats):
                return str(self.profile.get(key, "") or "")
        # Bare location labels the table omits to avoid collisions — handled here
        # with guards: "location" but NOT "reLOCATion"; bare "city" but NOT
        # "ethniCITY" (exact match only); plus "where are you based".
        loc = str(self.profile.get("location_city", "") or "")
        if loc and "relocat" not in n:
            if "location" in n or "where are you based" in n or "based in" in n:
                return loc
            if n in ("city", "city/town", "town/city", "city name"):
                return loc.split(",")[0].strip()   # just the city, e.g. "Dallas"
        return None

    def _from_custom(self, label: str) -> str:
        """User-defined answers (profile.custom_answers): a question matches when
        its label contains ANY of an item's `match` keywords. First match wins,
        so list more specific items first."""
        n = _norm(label)
        for item in self.profile.get("custom_answers", []) or []:
            pats = [str(p).lower() for p in (item.get("match") or []) if p]
            if any(p in n for p in pats):
                return str(item.get("answer", "") or "").strip()
        return ""

    def _from_profile(self, label: str) -> str:
        n = _norm(label)
        for key, pats in COMMON_PATTERNS:
            # "If you do not consider yourself Hispanic or Latino, please select
            # the race/ethnicity…" mentions Hispanic but ASKS for race. (The OMB
            # definition "…regardless of race" inside a true Hispanic/Latino
            # question must NOT trigger this.)
            if (key == "hispanic_latino" and "race" in n
                    and "regardless of race" not in n):
                continue
            # "Will you require sponsorship to legally work in the US?" contains
            # "legally work" but ASKS about sponsorship (answer: No, not Yes).
            # "...authorized to work WITHOUT sponsorship?" stays work_authorization.
            if key == "work_authorization" and "sponsor" in n and "without" not in n:
                continue
            if any(p in n for p in pats):
                return str(self.common.get(key, "") or "")
        return ""

    # ------------------------------------------------------------------ DOM helpers
    def _label_for(self, page: Page, handle) -> str:
        try:
            return _clean_label(
                handle.evaluate(
                    """el => {
                        if (el.id) {
                            const l = document.querySelector(`label[for='${el.id}']`);
                            if (l && l.innerText.trim()) return l.innerText;
                        }
                        const wrap = el.closest('label');
                        if (wrap && wrap.innerText.trim()) return wrap.innerText;
                        const aria = el.getAttribute('aria-label');
                        if (aria) return aria;
                        const field = el.closest('div,fieldset,li');
                        const lbl = field && field.querySelector('label,legend');
                        return lbl ? lbl.innerText : (el.placeholder || '');
                    }"""
                )
            )
        except Exception:  # noqa: BLE001
            return ""

    def _set_select(self, sel, value: str) -> bool:
        try:
            sel.select_option(label=value)
            return True
        except Exception:  # noqa: BLE001
            try:
                sel.select_option(value=value)
                return True
            except Exception:  # noqa: BLE001
                return False

    def _commit_field(self, handle) -> None:
        """Nudge React/Vue forms to persist Playwright-filled values."""
        try:
            handle.evaluate(
                """el => {
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                    el.dispatchEvent(new Event('blur', { bubbles: true }));
                }"""
            )
        except Exception:  # noqa: BLE001
            pass

    def _is_visible(self, handle) -> bool:
        try:
            return handle.is_visible()
        except Exception:  # noqa: BLE001
            return False

    def _already_filled(self, handle) -> bool:
        try:
            return bool((handle.input_value() or "").strip())
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ submit
    # Greenhouse gates submission behind an emailed "security code": clicking
    # Submit emails an 8-char code to the applicant, reveals 8 one-char boxes,
    # and disables the button until the code is entered. _submit drives that
    # whole dance: click -> fetch code from Gmail (or let the user type it in a
    # visible browser) -> enter -> click again -> confirm.
    CONFIRM_PHRASES = ("thank you for applying", "application submitted",
                       "application has been submitted", "received your application",
                       "your application has been received", "application has been received",
                       "application received", "successfully submitted",
                       "thank you for your interest", "thanks for applying")

    def _submit(self, page: Page, job: Job) -> tuple[str, str]:
        """Returns (status, note). status: submitted | verify_timeout | verify_needed | error."""
        self._dismiss_overlays(page)  # a banner may have re-appeared while filling
        if self._confirmed_now(page):
            return "submitted", ""
        btn = self._submit_button(page)
        if not btn:
            if self._confirmed_now(page):
                return "submitted", ""
            return "error", " (no submit button found)"
        clicked_at = datetime.now(timezone.utc)
        try:
            btn.click(timeout=10000)
        except Exception:  # noqa: BLE001
            if self._confirmed_now(page):
                return "submitted", ""
            return "error", " (submit click failed)"
        # Greenhouse takes anywhere from 1s to over a minute (reCAPTCHA scoring,
        # slow networks) to either confirm or reveal the security-code gate —
        # poll for whichever shows up first.
        deadline = time.time() + 75
        while time.time() < deadline:
            page.wait_for_timeout(700)
            if self._code_inputs(page):
                return self._pass_verification(page, clicked_at, job)
            if self._confirmed_now(page):
                return "submitted", ""
        return "error", " (submit not confirmed)"

    def _pass_verification(self, page: Page, clicked_at: datetime,
                           job: Job) -> tuple[str, str]:
        method = self.codes.method()
        company = (job.company_name or job.company or "").strip()
        code_seen = False
        if method:
            wait_s = int(self.cfg.verify("code_wait_seconds", 180))
            # The code email takes several seconds to arrive — pause first so we
            # fetch THIS application's fresh code, not a stale one from a prior
            # submission still sitting in the inbox.
            initial = int(self.cfg.verify("code_initial_wait_seconds", 15))
            if initial > 0:
                print(f"  🔐 code gate — waiting {initial}s for the fresh {company} code to arrive…")
                page.wait_for_timeout(initial * 1000)
            print(f"  🔐 fetching the {company} code "
                  f"({method}, ≤{wait_s}s)…")
            tried: set[str] = set()
            for outer in (1, 2):   # 1st pass: emailed codes; 2nd: after a resend
                # The inbox may hold several codes (overlapping submissions) — try
                # the most-recent few until one is accepted (per Kevin's hint).
                candidates = self.codes.fetch_candidates(
                    clicked_at, company=company, limit=6, timeout_s=wait_s)
                fresh = [c for c in candidates if c not in tried]
                if not fresh:
                    break
                print(f"  🔐 trying {len(fresh)} candidate code(s): {', '.join(fresh)}")
                for code in fresh:
                    tried.add(code)
                    code_seen = True
                    if not self._enter_code(page, code) or not self._click_when_enabled(page):
                        continue
                    res = self._verify_result(page, timeout_s=16)  # accept OR reject, fast
                    if res == "ok":
                        return "submitted", f" (email code verified: {code})"
                    if res == "rejected":
                        print(f"  🔐 code {code} rejected — trying next…")
                        continue
                    if not self._code_inputs(page):   # gate gone, no clear signal
                        break
                if self._confirmed_now(page) or not self._code_inputs(page):
                    break
                # All tried codes rejected → ask Greenhouse for a brand-new one.
                if outer == 1 and self._code_inputs(page) and self._resend_code(page):
                    clicked_at = datetime.now(timezone.utc)
                    print("  🔐 all codes rejected — requested a fresh one…")
                else:
                    break
            if self._confirmed_now(page):
                return "submitted", " (email code verified)"

        # Code went in and the gate is gone but no thank-you text matched:
        # almost certainly submitted. Do NOT mark retryable — a retry would
        # send the employer a duplicate application. Check the inbox instead.
        if code_seen and not self._code_inputs(page):
            return "submitted_unconfirmed", (
                " (code entered, gate cleared, but no confirmation text detected — "
                "check email for the application-received message)"
            )

        if not self.cfg.headless:
            return self._manual_verification(page)
        if method:
            note = " (code entry failed)" if code_seen else " (verification code never arrived)"
            return "verify_timeout", note
        return "verify_needed", (
            " (Greenhouse emailed a security code but no Gmail access is set up — "
            "run `python -m src.main --gmail-auth` once, or set GMAIL_APP_PASSWORD in .env, "
            "or run with headless: false and type the code yourself)"
        )

    def _manual_verification(self, page: Page) -> tuple[str, str]:
        """Visible browser: let the user type the emailed code themselves."""
        wait_s = int(self.cfg.verify("manual_wait_seconds", 240))
        email = self.profile.get("email", "your inbox")
        # If the automatic path left a rejected code in the boxes, clear it so
        # the user starts clean (and so we don't re-submit a known-bad code).
        inputs = self._code_inputs(page)
        if inputs and self._code_complete(inputs):
            self._clear_code(inputs)
        print(f"  ⌨️  ACTION NEEDED: Greenhouse emailed a security code to {email}.")
        print(f"      Type it into the browser window within {wait_s}s — I'll submit as soon "
              "as it's in (or click Submit yourself).")
        deadline = time.time() + wait_s
        last_tried = ""
        while time.time() < deadline:
            if self._confirmed_now(page):
                return "submitted", " (code entered manually)"
            page.wait_for_timeout(900)
            inputs = self._code_inputs(page)
            if not inputs:
                continue  # gate gone — wait for the confirmation text to land
            typed = self._typed_code(inputs)
            # Submit each distinct full code ONCE — never hammer a rejected
            # code (Greenhouse may invalidate it after repeated failures).
            if len(typed) == inputs.count() and typed != last_tried:
                btn = self._submit_button(page)
                if btn and self._enabled(btn):
                    last_tried = typed
                    try:
                        btn.click(timeout=5000)
                    except Exception:  # noqa: BLE001
                        pass
                    if self._confirmed(page, rounds=12):
                        return "submitted", " (code entered manually)"
        if self._confirmed_now(page):
            return "submitted", " (code entered manually)"
        return "verify_timeout", " (waited for manual code entry; none came)"

    # ----------------------------------------------------- verification helpers
    def _code_inputs(self, page: Page):
        """The 8 one-character security-code boxes (None when no gate is shown)."""
        loc = page.locator("input[id*='security' i], input[autocomplete='one-time-code']")
        try:
            n = loc.count()
        except Exception:  # noqa: BLE001
            return None
        return loc if 4 <= n <= 12 else None

    def _code_complete(self, inputs) -> bool:
        try:
            return all((inputs.nth(i).input_value() or "").strip()
                       for i in range(inputs.count()))
        except Exception:  # noqa: BLE001
            return False

    def _typed_code(self, inputs) -> str:
        try:
            return "".join((inputs.nth(i).input_value() or "").strip()
                           for i in range(inputs.count()))
        except Exception:  # noqa: BLE001
            return ""

    def _clear_code(self, inputs) -> None:
        try:
            for i in range(inputs.count()):
                inputs.nth(i).fill("")
        except Exception:  # noqa: BLE001
            pass

    def _enter_code(self, page: Page, code: str) -> bool:
        inputs = self._code_inputs(page)
        if not inputs:
            return False
        n = inputs.count()
        want = code[:n]
        # Clear first: on a retry the boxes still hold the rejected code, and
        # full maxlength=1 inputs swallow keystrokes.
        self._clear_code(inputs)
        try:
            inputs.first.click()
            page.keyboard.type(want, delay=90)  # boxes auto-advance per char
            page.wait_for_timeout(600)
        except Exception:  # noqa: BLE001
            return False
        if self._typed_code(inputs).lower() != want.lower():
            self._clear_code(inputs)
            try:
                for i, ch in enumerate(want):
                    inputs.nth(i).fill(ch)
            except Exception:  # noqa: BLE001
                return False
        return self._typed_code(inputs).lower() == want.lower()

    def _resend_code(self, page: Page) -> bool:
        loc = page.locator("button:has-text('Resend'), a:has-text('Resend'), "
                           "button:has-text('resend'), a:has-text('resend')").first
        try:
            if loc.count() and loc.is_visible():
                loc.click(timeout=4000)
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _submit_button(self, page: Page):
        btn = page.locator("button:has-text('Submit'), input[type='submit']").first
        return btn if btn.count() else None

    def _enabled(self, btn) -> bool:
        try:
            return btn.is_enabled() and btn.get_attribute("aria-disabled") != "true"
        except Exception:  # noqa: BLE001
            return False

    def _click_when_enabled(self, page: Page, timeout_s: int = 12) -> bool:
        """The button re-enables once Greenhouse accepts the typed code."""
        btn = self._submit_button(page)
        if not btn:
            return False
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if self._enabled(btn):
                try:
                    btn.click(timeout=5000)
                    return True
                except Exception:  # noqa: BLE001
                    return False
            page.wait_for_timeout(400)
        return False

    def _confirmed_now(self, page: Page) -> bool:
        """Single check: thank-you text or a confirmation URL."""
        if "confirmation" in (page.url or ""):
            return True
        try:
            body = _norm(page.locator("body").inner_text())
        except Exception:  # noqa: BLE001
            return False
        return any(s in body for s in self.CONFIRM_PHRASES)

    _REJECT_PHRASES = ("incorrect security code", "invalid security code", "incorrect code",
                       "invalid code", "code is incorrect", "wrong code", "code has expired",
                       "expired code", "code you entered")

    def _code_rejected(self, page: Page) -> bool:
        try:
            body = _norm(page.locator("body").inner_text())
        except Exception:  # noqa: BLE001
            return False
        return any(p in body for p in self._REJECT_PHRASES)

    def _verify_result(self, page: Page, timeout_s: int = 16) -> str:
        """Poll after submitting a code: 'ok' (confirmed), 'rejected' (incorrect
        code message), or 'unknown' (timed out). Fast — returns on first signal."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            page.wait_for_timeout(600)
            if self._confirmed_now(page):
                return "ok"
            if self._code_rejected(page):
                return "rejected"
            if not self._code_inputs(page) and "confirmation" in (page.url or ""):
                return "ok"
        return "unknown"

    def _confirmed(self, page: Page, rounds: int = 18) -> bool:
        for _ in range(rounds):
            page.wait_for_timeout(750)
            if self._confirmed_now(page):
                return True
        return False


def applier_for(job: Job, cfg: Config, llm: LLM,
                submit_override: bool | None = None, ask_fn=None) -> "GreenhouseApplier":
    """Pick the right ATS filler for a job (greenhouse | lever | ashby).
    submit_override forces dry-run (False) or live submit (True) for this run,
    overriding settings.yaml; None defers to cfg.auto_submit. ask_fn (optional)
    is called for unknown questions to ask the user and learn the answer."""
    if job.ats == "lever":
        from .lever import LeverApplier
        ap = LeverApplier(cfg, llm)
    elif job.ats == "ashby":
        from .ashby import AshbyApplier
        ap = AshbyApplier(cfg, llm)
    else:
        ap = GreenhouseApplier(cfg, llm)
    ap.submit_override = submit_override
    ap.ask_fn = ask_fn
    return ap


def _clean_label(raw: str) -> str:
    txt = re.sub(r"\s+", " ", raw or "").strip()
    return txt.replace(" *", "").replace("*", "").strip()


# Glue words that must never drive an option match ("company" matches "at the
# company", "the company's"… — never the distinguishing word of an option).
_STOPWORDS = {"or", "and", "the", "a", "an", "of", "to", "in", "for", "you",
              "your", "yourself", "i", "am", "my", "me", "do", "please",
              "with", "most", "identify", "consider", "be", "as", "company",
              "at", "someone"}


def _negated(s: str) -> bool:
    return bool(re.search(r"\b(not|non|never|don't|do not)\b", s))
