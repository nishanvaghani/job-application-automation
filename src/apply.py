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
from datetime import datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

from . import shots
from .browser import launch
from .config import Config
from .discover import Job
from .email_verify import EmailCodeFetcher
from .answer_bank import AnswerBank
from .followups import Above, QUESTIONS_ABOVE_JS, is_followup, pick_above, question_with_above, split_above, wants_na
from .question_match import visible
from .learned import LearnedAnswers
from .needs_you import LEFT_BLANK
from .pending import PendingQuestions
from .uncertain import ReviewQueue, SkippedQuestions
from .llm import LLM

from .question_answerer import MultiOptions, QuestionAnswerer, split_choices, _norm, _is_history_date_subfield
from .tracker import Tracker, has_title


def pick_option(want: str, options: list[str]) -> int | None:
    """Index of the option that says `want`: an exact match anywhere in the list
    first, then the first option that opens with it as whole words, then the only
    one that contains it. Never part of a word: "male" is not "Female"."""
    w = _norm(want)
    if not w:
        return None
    texts = [_norm(o) for o in options]
    if w in texts:
        return texts.index(w)
    whole = re.compile(rf"(?<!\w){re.escape(w)}(?![\w+#])")     # "C" is not "C++"
    opens = [i for i, t in enumerate(texts) if whole.match(t)]
    if opens:
        return opens[0]
    inside = [i for i, t in enumerate(texts) if whole.search(t)]
    return inside[0] if len(inside) == 1 else None


# Required questions with no answer, only in the form that holds the applicant's name
# (career sites have newsletter and search forms too).
BLANK_REQUIRED_JS = """() => {
  const id = document.querySelector("#first_name, input[name='first_name'], #email, input[name='email']");
  const root = (id && id.closest('form')) || document;
  const text = e => ((e && e.innerText) || '').trim();
  const labelOf = e => text(e.id && document.querySelector(`label[for="${CSS.escape(e.id)}"]`))
      || e.getAttribute('aria-label') || text(e.closest('label'));
  const out = [], groups = new Set();
  for (const e of root.querySelectorAll('input, select, textarea')) {
    // react-select adds a hidden required twin next to each empty dropdown.
    if (e.disabled || e.getAttribute('aria-hidden') === 'true' || ['file', 'hidden', 'submit', 'button'].includes(e.type)) continue;
    const box = e.closest('.select__control');
    if (!(box || e).getClientRects().length) continue;
    const need = e.required || e.getAttribute('aria-required') === 'true';
    if (e.type === 'radio' || e.type === 'checkbox') {
      const fs = e.closest('fieldset');
      const key = e.name || fs || e;
      if (groups.has(key) || !(need || (fs && fs.getAttribute('aria-required') === 'true'))) continue;
      groups.add(key);
      const all = e.name ? [...root.querySelectorAll(`input[name="${CSS.escape(e.name)}"]`)]
                         : fs ? [...fs.querySelectorAll(`input[type=${e.type}]`)] : [e];
      if (all.some(x => x.checked)) continue;
      const own = all.map(labelOf).filter(Boolean);
      out.push({question: text(fs && fs.querySelector('legend')) || own[0] || 'A required choice',
                options: own});
    } else if (need) {
      if (box ? !box.querySelector('.select__placeholder') : (e.value || '').trim()) continue;
      out.push({question: labelOf(e) || 'A required field', options: []});
    }
  }
  return out;
}"""


class GreenhouseApplier:
    def __init__(self, cfg: Config, llm: LLM):
        self.cfg = cfg
        self.llm = llm
        self.profile = cfg.profile
        self.common = cfg.profile.get("common_answers", {})
        self.codes = EmailCodeFetcher(cfg)
        self.shots = cfg.root / "screenshots"
        self.shots.mkdir(exist_ok=True)
        # Copy of any screenshot where an answer was a guess (see _uncertain below) —
        # a small, high-signal folder to review instead of every screenshot, dry-run
        # or not. Reviewing these is what actually improves the bot: spot a wrong
        # guess here, then fix the matching logic in apply.py/profile.yaml.
        self.uncertain_dir = self.shots / "uncertain"
        self.uncertain_dir.mkdir(exist_ok=True)
        # {"question": str, "note": str, "learnable": bool} per guessed answer —
        # learnable ones get a "correct it" input on the dashboard's Needs
        # Review panel (the fix is saved to `learned` so it's never guessed
        # again); non-learnable ones (e.g. an education-widget fallback that
        # doesn't route through `learned` at all) are shown read-only.
        self._uncertain: list[dict] = []
        self._followup_names: dict[str, str] = {}      # "If yes, when?" -> with the question above it
        # Same guesses, mirrored to the dashboard so they can be reviewed and
        # corrected live instead of only in screenshots/uncertain/*.txt.
        self.review_queue = ReviewQueue(cfg.root / "config" / "review_queue.json")
        # Questions you've told Needs You to stop holding for review
        # ("Always guess this") — checked in _flag_guess() below.
        self.skip_review = SkippedQuestions(cfg.root / "config" / "skipped_review.json")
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
        # The shared answer-resolution "brain" (src/question_answerer.py) — also
        # used directly by the extension bridge (dashboard.py's /api/ext/*
        # routes), so answer_bank/learned-answers/guess-review stay unified
        # across the CLI bot, LeverApplier/AshbyApplier (which subclass this
        # class purely to reuse it), and the Chrome extension.
        self._qa = QuestionAnswerer(
            cfg, llm, self.learned, self.pending, self.answer_bank, self.skip_review,
            flag_guess_cb=self._flag_guess,
        )
        # True from the moment Submit may have been clicked. After that nothing in
        # this run may start the application over: see _click_submit / apply().
        self._job: Job | None = None      # set by apply(); see _click_submit
        self._submit_clicked = False
        # Live step-by-step status, set by the dashboard so the "Applying…" row
        # in Live Activity actually updates (filling fields, waiting on a
        # security code, submitting…) instead of freezing on "opening Chrome"
        # for however long the whole application takes. No-op for CLI runs.
        self.progress = lambda msg: None

    @property
    def ask_fn(self):
        """callable(question, options, company, role) -> str | None — forwarded
        to the shared QuestionAnswerer, which is the one that actually calls it."""
        return self._qa.ask_fn

    @ask_fn.setter
    def ask_fn(self, fn) -> None:
        self._qa.ask_fn = fn

    def _tick(self, msg: str) -> None:
        """Report one step of progress — printed AND surfaced live (dashboard)."""
        print(f"  … {msg}")
        try:
            self.progress(msg)
        except Exception:  # noqa: BLE001 — progress reporting must never break an apply
            pass

    def _auto_submit(self) -> bool:
        if self.cfg.never_submit:
            return False
        return self.cfg.auto_submit if self.submit_override is None else self.submit_override

    def _pause_for_guess_review(self, page: Page) -> None:
        """A run that intended to submit for real got held as dry_run because
        of a guess — in a VISIBLE browser, keep the filled form open for a
        bit instead of closing it immediately, so there's actually a chance
        to look at it before it's gone. Headless runs have no window to show,
        so there's nothing to wait for."""
        self._tick(f"{len(self._uncertain)} answer(s) were guesses — held as "
                   "dry-run, NOT submitted")
        for u in self._uncertain[:8]:
            print(f"      ? {u['note']}")
        if not self.cfg.headless:
            secs = int(self.cfg.settings.get("review_pause_seconds", 45))
            if secs > 0:
                self._tick(f"leaving the browser open {secs}s for review…")
                page.wait_for_timeout(secs * 1000)

    # ------------------------------------------------------------------ public
    def apply(self, job: Job) -> tuple[str, str]:
        """Returns (status, detail). status in {submitted, dry_run, skipped_captcha, error}.
        Relaunches and retries ONCE if the browser/page is closed mid-apply (a
        common cause of half-filled forms when driving a visible Chrome) — but
        never once Submit was clicked, when a second run would file a duplicate."""
        self._submit_clicked = False
        self._job = job
        for attempt in range(2):
            with sync_playwright() as pw:
                browser = self._launch_browser(pw)
                page = browser.new_page()
                try:
                    return self._run(page, job)
                except PWTimeout as exc:
                    if self._submit_clicked:
                        return self._lost_after_submit(exc)
                    return "error", f"timeout: {str(exc).splitlines()[0][:120]}"
                except Exception as exc:  # noqa: BLE001
                    if self._submit_clicked:
                        return self._lost_after_submit(exc)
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

    @staticmethod
    def _lost_after_submit(exc: Exception) -> tuple[str, str]:
        return "submitted_unconfirmed", (
            f"submit was clicked, then the page was lost ({type(exc).__name__}) — "
            "likely submitted, not retried to avoid a duplicate")

    def _click_submit(self, page: Page, btn, timeout: int = 10000) -> bool:
        """The ONLY way to click a form's Submit. Records the click before making
        it, so a crash mid-click still counts as "may have been submitted".
        Returns False only when the click certainly never happened."""
        # On disk first, so even a killed process can't lead to a second
        # application. If it can't be written, don't click.
        if self._job is not None:
            tracker = Tracker(self.cfg.root / "applied.sqlite3")
            try:
                tracker.mark_clicked(self._job)
            finally:
                tracker.close()
        self._submit_clicked = True
        try:
            btn.click(timeout=timeout)
            return True
        except PWTimeout as exc:
            # Timed out waiting for the button (covered / disabled), unless the
            # log says the click itself had already been dispatched.
            log = str(exc)
            if log.rfind("performing click action") > log.rfind("intercepts pointer events"):
                return True
            self._submit_clicked = False
            return False

    # Wording that only appears once an ATS has refused the form.
    _INVALID_PHRASES = ("missing entry for required field", "your form needs corrections",
                        "please correct the errors", "please fix the errors")

    def _error_marks(self, page: Page) -> int:
        """How many fields are marked invalid. Compared before/after Submit, since
        some forms render a mark or two from the start."""
        try:
            return page.locator("[aria-invalid='true']:visible").count()
        except Exception:  # noqa: BLE001
            return 0

    def _browser_blocks_submit(self, btn) -> bool:
        """True if the browser itself will refuse to send this form because a
        required field is empty (native validation)."""
        try:
            return bool(btn.evaluate(
                "b => !!b.form && b.type === 'submit' && !b.form.noValidate "
                "&& !b.formNoValidate && !!b.form.querySelector(':invalid')"))
        except Exception:  # noqa: BLE001
            return False

    def _submit_and_wait(self, page: Page, btn, confirmed) -> str:
        """Click Submit and wait ~15s for `confirmed()` (Lever / Ashby).
        "submitted"   — confirmation seen
        "rejected"    — certainly NOT sent (no click, or the form showed errors)
        "unconfirmed" — clicked with no answer either way: treat as sent"""
        blocked, marks = self._browser_blocks_submit(btn), self._error_marks(page)
        if not self._click_submit(page, btn):
            return "rejected"
        for _ in range(20):
            page.wait_for_timeout(750)
            if confirmed():
                return "submitted"
        try:
            body = _norm(page.locator("body").inner_text())
        except Exception:  # noqa: BLE001
            return "unconfirmed"
        if (blocked or any(p in body for p in self._INVALID_PHRASES)
                or self._error_marks(page) > marks):
            self._submit_clicked = False
            return "rejected"
        return "unconfirmed"

    def _hold_if_guessed(self, page: Page, shot: Path, job: Job,
                         detail: str) -> tuple[str, str] | None:
        """Call right before EVERY Submit click. The last-second refills can add a
        guess after the first check, and a guess must never be auto-submitted."""
        if not self._uncertain:
            return None
        shots.save(page, shot)
        self._flag_if_uncertain(shot, job)
        self._pause_for_guess_review(page)
        return "dry_run", detail + (f" ({len(self._uncertain)} guessed answer(s) "
                                    "— held for review, not auto-submitted)")

    def _launch_browser(self, pw):
        return launch(pw, self.cfg.browser_channel, self.cfg.headless)

    def _flag_guess(self, question: str, note: str, learnable: bool = True,
                     options: list[str] | None = None, must: bool = False) -> None:
        """Record one guessed answer for review — UNLESS this question is on
        the skip-review list ("Always guess this" from the dashboard), in
        which case it's silently used with no hold and no Needs You entry.
        The guess itself already happened by the time this is called; this
        only controls whether it's flagged. `options`, when this was a
        select/radio-style field, lets the dashboard offer the real choices
        as clickable chips instead of a free-text guess at the exact
        wording the form expects. `must`: hold it whatever the skip list says."""
        full = self._full_question(question)
        note, question = note.replace(question, full, 1) if question else note, full
        if question and not must and self.skip_review.is_skipped(question):
            return
        self._uncertain.append({
            "question": question, "note": note, "learnable": learnable,
            "options": [str(o) for o in options] if options else [],
            "multi": isinstance(options, MultiOptions),
        })

    def _full_question(self, question: str) -> str:
        """A follow-up ("If yes, when?") with the question above it, as the card on the
        Needs You page and the saved answer both need it. Others stay as they are."""
        if self._above and is_followup(question) and not split_above(question):    # the field being filled
            return question_with_above(question, self._above)
        return question

    def _flag_if_uncertain(self, shot: Path, job: Job) -> None:
        """Copy this application's screenshot into screenshots/uncertain/ when any
        answer was a guess — a small, high-signal folder to review instead of
        every screenshot regardless of outcome. A sidecar .txt lists exactly which
        question(s) were guessed, so a review doesn't start from a blank screenshot.
        Also mirrors the same guesses to the dashboard's live Needs You queue."""
        if not self._uncertain:
            return
        try:
            unc_shot = self.uncertain_dir / shot.name
            shots.copy(shot, unc_shot)
            unc_shot.with_suffix(".txt").write_text(
                "\n".join(u["note"] for u in self._uncertain), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        try:
            self.review_queue.add(
                company=job.company_name or job.company, role=job.title,
                url=job.url, ats=job.ats, shot=shot.name,
                guesses=[dict(u) for u in self._uncertain])
        except Exception:  # noqa: BLE001 — review-queue bookkeeping must never break an apply
            pass

    def _blank_required(self, page: Page) -> list[dict]:
        """Required questions on the application form that still have no answer, as
        [{question, options}]. Files are left out: the resume has its own check."""
        try:
            found = [{**b, "question": _clean_label(b["question"])[:300]} for b in page.evaluate(BLANK_REQUIRED_JS)]
            return [{**b, "question": self._followup_names.get(b["question"]) or b["question"]} for b in found]
        except Exception:  # noqa: BLE001 — a page we can't read is not a reason to hold
            return []

    def _hold_if_blank(self, page: Page, shot: Path, job: Job,
                       detail: str) -> tuple[str, str] | None:
        """The ATS refuses a form with a required question left blank, so don't click
        Submit on one: fill what the page wiped, and hold it if any is still blank."""
        if not self._blank_required(page):
            return None
        self._fill_fields(page, job)
        blanks = self._blank_required(page)
        if not blanks:
            return None
        flagged = {u["question"] for u in self._uncertain}
        for b in blanks:
            if b["question"] not in flagged:
                # Straight onto the list: "Always guess this" can't approve a blank.
                self._uncertain.append({"question": b["question"], "learnable": True,
                                        "note": f"{b['question']} {LEFT_BLANK}",
                                        "options": b["options"]})
        shots.save(page, shot)
        self._flag_if_uncertain(shot, job)
        self._pause_for_guess_review(page)
        names = "; ".join(b["question"][:80] for b in blanks[:4])
        return "dry_run", detail + (f" ({len(blanks)} required question(s) left blank — "
                                    f"held for review, not submitted: {names})")

    # ------------------------------------------------------------------ flow
    def _run(self, page: Page, job: Job) -> tuple[str, str]:
        self._uncertain, self._followup_names = [], {}
        self._tick("loading application form…")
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

        self._tick("uploading resume/cover letter…")
        self._upload_resume(page)
        self._upload_cover_letter(page)
        self._tick("filling out the form…")
        filled, asked = self._fill_fields(page, job)
        # Catch a resume-autofill re-render that blanked a required identity field
        # (the text loop skips such fields as 'already filled' mid-render).
        filled += self._ensure_standard_fields(page, job)
        self._tick(f"filled {filled} field(s), {asked} via AI — reviewing before submit…")

        shot = self.shots / f"{job.company}_{job.job_id}.png"
        shots.save(page, shot)
        detail = f"filled={filled} llm_answered={asked} shot={shot.name}"
        self._flag_if_uncertain(shot, job)

        # At least one answer was a guess (no confident profile/cache/LLM match)
        # — never auto-submit on a guess. A guessed answer submitted unattended
        # is exactly how a coincidental token match once filed "Bolivia" as the
        # country and a negated multi-select once falsely claimed current
        # employment at a company that was never worked for. Hold it as
        # dry_run instead so a human reviews and submits it deliberately via
        # the dashboard's dry-run queue.
        if self._uncertain:
            self._pause_for_guess_review(page)
            return "dry_run", detail + (f" ({len(self._uncertain)} guessed answer(s) "
                                        "— held for review, not auto-submitted)")

        if not self._auto_submit():
            return "dry_run", detail + " (auto_submit off)"

        # Final guard right before submit: a late résumé-parse re-render can blank
        # already-filled fields, silently failing Greenhouse's required-field check
        # (empty dropdowns, unselected yes/no). Re-verify EVERY type, not just text.
        # All of these are idempotent — they skip fields that already hold a value.
        self._ensure_standard_fields(page, job)   # first/last/email/phone
        self._fill_react_selects(page, job)        # custom dropdowns
        self._fill_choice_groups(page, job)        # radio yes/no
        self._check_required_consents(page)        # privacy/consent boxes

        held = (self._hold_if_blank(page, shot, job, detail)
                or self._hold_if_guessed(page, shot, job, detail))
        if held:
            return held
        if self._resume_missing(page):
            return "error", detail + self.NO_RESUME
        self._tick("submitting…")
        status, note = self._submit(page, job)
        if status == "submitted":
            return "submitted", detail + note
        # Re-fill + re-submit ONCE, but ONLY for a true pre-submit error (still on the
        # form because a required field was wiped). Never re-click for verify_* /
        # submitted_unconfirmed: the form already reached the ATS, so a second click
        # would duplicate the application.
        if status == "error":
            lost_resume = self._box_empty(page, "resume", self.cfg.resume_path.name)
            if self._resume_missing(page):
                return "error", detail + self.NO_RESUME
            n = self._ensure_standard_fields(page, job)
            if n or lost_resume:
                self._check_required_consents(page)
                page.wait_for_timeout(500)
                held = self._hold_if_guessed(page, shot, job, detail)
                if held:
                    return held
                status, note = self._submit(page, job)
                if status == "submitted":
                    return "submitted", detail + f" (re-filled {n} empty field(s)){note}"
        fail_shot = self.shots / f"{job.company}_{job.job_id}_submit_failed.png"
        shots.save(page, fail_shot)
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
    # Every file box on the page with a score for "is this the resume / the cover
    # letter box?", and what state it is in. Greenhouse's boxes are only named by
    # their id ("cover_letter"), hence the [\\s_-] in the pattern.
    _FILE_BOXES_JS = """(kind) => {
        const COVER = /cover[\\s_-]*letter|covering letter|motivation(al)? letter/i;
        const RESUME = /resume|résumé|\\bcv\\b|curriculum/i;
        return [...document.querySelectorAll("input[type='file']")].map((el, i) => {
            const label = el.id
                ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
            const txt = [
                el.id, el.name, el.accept, el.getAttribute('aria-label'),
                label?.innerText,
                el.closest('label')?.innerText,
                el.closest('div, section, fieldset, li')?.innerText,
            ].filter(Boolean).join(' ').replace(/\\s+/g, ' ');
            let score = 0;
            if (kind === 'resume') {
                if (RESUME.test(txt) || /cv/i.test(txt)) score += 100;
                if (COVER.test(txt) || /transcript|portfolio|writing sample/i.test(txt)) score -= 80;
                if (/pdf|doc|docx/i.test(txt)) score += 5;
            } else {
                if (COVER.test(txt)) score += 100;
                else if (/\\bcover\\b/i.test(txt)) score += 40;
                if (RESUME.test(txt) || /transcript|portfolio/i.test(txt)) score -= 80;
            }
            const uploader = el.closest('.file-upload');
            return { i, score, id: el.id, files: el.files.length, required: el.required,
                     scripted: Object.keys(el).some(k => k.startsWith('__react')),
                     // Greenhouse's own box swaps the input for the file's name
                     uploader: !!uploader, shown: (uploader?.innerText || '').toLowerCase() };
        }).sort((a, b) => b.score - a.score);
    }"""

    def _file_box(self, page: Page, kind: str) -> dict | None:
        """The page's empty-or-filled box for `kind` ("resume" / "cover"), if any."""
        try:
            boxes = page.evaluate(self._FILE_BOXES_JS, kind)
        except Exception:  # noqa: BLE001
            return None
        if not boxes:
            return None
        top = boxes[0]
        if kind == "cover":      # STRICT: only a box that is clearly the cover letter's
            return top if top["score"] >= 60 else None
        return top if len(boxes) == 1 and top["score"] > -50 or top["score"] >= 20 else None

    def _await_upload_ready(self, page: Page, timeout_s: float = 10) -> None:
        """A server-rendered form shows its file boxes before its scripts listen to
        them, and Greenhouse's ignores files until it has fetched its upload
        permission ("presigned_fields"). A file chosen in that gap is silently lost."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                if page.evaluate("""() => {
                    if (!(window.__remixContext || window.__reactRouterContext
                          || window.__NEXT_DATA__)) return true;
                    const el = document.querySelector("input[type='file']");
                    if (!el) return true;
                    if (!Object.keys(el).some(k => k.startsWith('__react'))) return false;
                    if (!el.closest('.file-upload')) return true;
                    return performance.getEntriesByType('resource').some(r =>
                        r.name.includes('presigned_fields') && r.responseEnd > 0
                        && performance.now() - r.responseEnd > 300);
                }"""):
                    return
            except Exception:  # noqa: BLE001 — page still navigating
                pass
            page.wait_for_timeout(100)

    def _attach_file(self, page: Page, kind: str, path: Path) -> bool:
        """Put `path` in the `kind` box and check that the form took it, trying up to
        3 times. False when there is no such box or it certainly stayed empty."""
        self._await_upload_ready(page)
        for attempt in range(3):
            box = self._file_box(page, kind)
            if box is None:
                return attempt > 0      # the form swapped the box for the file
            try:
                target = page.locator("input[type='file']").nth(box["i"]).element_handle(
                    timeout=3000)
                if target.get_attribute("id") != (box["id"] or None):
                    continue        # the form was redrawn meanwhile: look again
                # A lost file is still in the box, and choosing it again is no change
                # to the form's scripts. Make them look at it. Never clear the box:
                # that jams Greenhouse's uploader.
                if not (box["files"] and target.evaluate("""el => {
                    if (!el._valueTracker) return false;
                    el._valueTracker.setValue('');
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                    return true;
                }""")):
                    target.set_input_files(str(path))
            except Exception:  # noqa: BLE001
                if attempt == 2:
                    return False
                page.wait_for_timeout(500)
                continue
            if self._wait_attached(page, kind, path.name):
                return True
        return not self._box_empty(page, kind, path.name)

    def _wait_attached(self, page: Page, kind: str, filename: str) -> bool:
        """True once the form shows the file, or has taken the box away and had time
        to upload it. False if the box is still there and shows no sign of it."""
        start = time.time()
        while time.time() - start < 12:
            body, box = self._body(page), self._file_box(page, kind)
            if box and box["uploader"]:
                took = self._shows(box["shown"], filename)
            else:
                took = self._shows(body, filename) or (kind == "resume" and (
                    "autofill completed" in body or "review the information we filled" in body))
            if took:
                page.wait_for_timeout(800)
                return True
            # Still offering to attach a file after 4s: the file was lost.
            if box and time.time() - start > 4 and (box["uploader"] or box["scripted"]
                                                    or not box["files"]):
                return False
            page.wait_for_timeout(500)
        # Some boards never show the filename; the input itself may hold the file.
        return True

    def _box_empty(self, page: Page, kind: str, filename: str) -> bool:
        """True only when the form certainly has no file in its `kind` box."""
        box = self._file_box(page, kind)
        if box is None:
            return False
        if box["uploader"]:
            return not self._shows(box["shown"], filename)
        # Some forms empty the input once they have the file, and show its name.
        return box["required"] and not box["files"] and not self._shows(
            self._body(page), filename)

    @staticmethod
    def _shows(text: str, filename: str) -> bool:
        """Does the form's text name this file? A file called just "resume" can't be
        told from the box's own label without its ending."""
        name, text = filename.lower(), text.lower()
        stem = Path(name).stem
        plain = re.fullmatch(r"(my)?[\s_-]*(resume|cv|cover[\s_-]*letter)", stem)
        return name in text or (not plain and stem in text)

    def _body(self, page: Page) -> str:
        try:
            return _norm(page.locator("body").inner_text(timeout=1500))
        except Exception:  # noqa: BLE001
            return ""

    def _upload_resume(self, page: Page) -> bool:
        """Attach the resume. False when it could not be attached."""
        resume = self.cfg.resume_path
        if not resume.exists():
            return False
        if self._attach_file(page, "resume", resume):
            return True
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
            except Exception:  # noqa: BLE001
                continue
            if self._wait_attached(page, "resume", resume.name):
                return True
            break
        print("  ! resume upload failed: the form did not take the file")
        return False

    def _resume_missing(self, page: Page) -> bool:
        """Call right before EVERY Submit click: True when the form still has no
        resume, even after attaching it again. Such a form must not be sent."""
        name = self.cfg.resume_path.name
        if not self._box_empty(page, "resume", name):
            return False
        self._tick("the form has no resume — attaching it again…")
        self._upload_resume(page)
        return self._box_empty(page, "resume", name)

    NO_RESUME = " (the resume could not be attached — NOT submitted)"

    def _upload_cover_letter(self, page: Page) -> None:
        """Upload the cover letter ONLY to a file field that clearly belongs to a
        cover letter — never the resume field. No-op when the form has no such field
        or no cover_letter_path is configured."""
        cover = self.cfg.cover_letter_path
        if not cover or not cover.exists() or self._file_box(page, "cover") is None:
            return
        if self._attach_file(page, "cover", cover):
            print(f"  ✓ cover letter uploaded ({cover.name})")
        else:
            print("  ! cover-letter upload failed on the matched field")

    # Which questions a filling pass handles: False = all but follow-ups ("If yes,
    # please explain"), True = only those, None = both (the re-checks before Submit).
    _followups_only: bool | None = None
    _saw_followup = False
    _above: Above | None = None       # what the current follow-up refers to
    _above_wanted = False             # …and it has to be filled in

    def _in_two_passes(self, fill) -> tuple[int, int]:
        """Run `fill` for the ordinary questions, then for the follow-ups: a form is
        filled by kind of field, so the answer above may not be in yet the first time."""
        self._saw_followup = False
        try:
            self._followups_only = False
            filled, asked = fill()
            if self._saw_followup:
                self._followups_only = True
                more, more_asked = fill()
                filled, asked = filled + more, asked + more_asked
        finally:
            self._followups_only = None
        return filled, asked

    def _leave_for_now(self, handle, label: str) -> bool:
        """Call for every field once its label is known. True = don't touch it: it
        belongs to the other pass, or it's an optional follow-up that doesn't apply.
        For a follow-up it also looks up the question above, for _resolve."""
        self._above, self._above_wanted = None, False
        followup = is_followup(label)
        self._saw_followup = self._saw_followup or followup
        if self._followups_only is not None and followup != self._followups_only:
            return True
        if not followup:
            return False
        try:
            found = handle.evaluate(QUESTIONS_ABOVE_JS)
        except Exception:  # noqa: BLE001
            found = {"previous": [], "required": False}
        previous = [{**q, "question": _clean_label(q["question"])} for q in found["previous"]]
        self._above = pick_above(label, previous)
        full, name = question_with_above(label, self._above), label[:300]
        seen = self._followup_names.get(name)
        if seen is None or seen.split(" (answered: ")[0] == full.split(" (answered: ")[0]:
            self._followup_names[name] = full
        else:                                   # the same words under two questions
            self._followup_names[name] = ""
        if self._above.applies is False:
            if not (found["required"] or wants_na(label)):
                return True
            self._above_wanted = True
        elif self._above.applies:
            self._above_wanted = True
        return False

    @staticmethod
    def _is_site_search(inp, label: str) -> bool:
        """The careers site's own job-search box. A required or long question may just
        mention search ("Describe an AI search feature you shipped"), so by its label
        only a short, optional, one-line field counts."""
        if inp.evaluate("e => e.type === 'search' || /search/i.test(e.name || '')"):
            return True
        n = _norm(label)
        return "search" in n and len(n.split()) <= 5 and not inp.evaluate(
            "e => e.tagName === 'TEXTAREA' || e.required || e.getAttribute('aria-required') === 'true'")

    def _fill_fields(self, page: Page, job: Job) -> tuple[int, int]:
        return self._in_two_passes(lambda: self._fill_fields_once(page, job))

    def _fill_fields_once(self, page: Page, job: Job) -> tuple[int, int]:
        filled = asked = 0

        # Structured Employment + Education sections (résumé-driven) FIRST, so the
        # generic loops below see them already filled and don't garble them.
        if not self._followups_only:
            filled += self._fill_work_history(page, job)

        # Native selects.
        for sel in page.locator("select").all():
            label = self._label_for(page, sel)
            if not label or self._leave_for_now(sel, label):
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
            if not label or self._already_filled(inp) or self._leave_for_now(inp, label):
                continue
            # "Start/End date year" (Employment/Education history) is owned
            # entirely by _fill_work_history, which already ran — it fills
            # these from résumé data and, on failure, flags a guess WITH the
            # entry's company/role or school/degree attached. Asking about
            # the SAME still-empty field again here would only produce a
            # bare, contextless "End date year" with no way to tell which
            # entry it's for (a real Needs You duplicate).
            if _is_history_date_subfield(label):
                continue
            # Off-site boards embed the form in their full careers site, which has
            # its own job-search box — never fill a site search field.
            if self._is_site_search(inp, label):
                continue
            ftype = "textarea" if (inp.evaluate("e => e.tagName") == "TEXTAREA") else "text"
            # A follow-up's own words ("…your previous employer?") are not the question.
            std = None if self._above else self._standard_value(label)
            prof = "" if self._above else self._from_profile(label)
            mapped = std is not None or bool(prof)
            if mapped:
                value = (std if std is not None else prof) or ""
                if not value.strip():
                    continue  # mapped field but we have no data (e.g. blank GitHub) -> leave empty
            else:
                # Unmapped: only spend an LLM answer on REQUIRED fields or essay textareas.
                # Never invent data for optional fields (Twitter, "Other Links", pronunciation…).
                required = self._above_wanted or inp.evaluate(
                    "e => e.required || e.getAttribute('aria-required')==='true'"
                )
                if not required and ftype != "textarea":
                    continue
                value = self._resolve(label, ftype, None, job)
            if value and value.strip():
                try:
                    is_combobox = inp.get_attribute("role") == "combobox"
                    if not (is_combobox and self._fill_autocomplete_combobox(page, inp, value)):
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
        # LinkedIn/GitHub/portfolio are the same class of vulnerable field, but
        # Greenhouse exposes them as a per-company custom "Prompt" question, not
        # a fixed id/name/autocomplete like the four above — so they're found by
        # label instead, reusing _standard_value exactly as the main fill loop does.
        text_sel = ("input[type='text'], input[type='email'], input[type='tel'], "
                    "input[type='url'], input[type='number'], input:not([type])")
        for inp in page.locator(text_sel).all():
            try:
                if not self._is_visible(inp) or self._already_filled(inp):
                    continue
                if inp.evaluate("e => !!e.closest('.select__control')"):
                    continue  # react-select's internal search input
                label = self._label_for(page, inp)
                if not label:
                    continue
                std = self._standard_value(label)
                if std and std.strip():
                    inp.fill(std)
                    self._commit_field(inp)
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
            if not label or self._leave_for_now(radio, label):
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
            chosen = pick_option(want, [txt for _, txt in options])
            if chosen is not None:
                try:
                    options[chosen][0].check()
                    filled += 1
                except Exception:  # noqa: BLE001
                    pass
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
                                // <legend> is the one tag structurally guaranteed (via
                                // <fieldset>) to describe THIS group — trust it outright.
                                const lg = el.querySelector('legend');
                                if (lg && lg.innerText.trim()) { q = lg.innerText.split('\\n')[0]; break; }
                                // No legend: a generic label/p/strong/div found by
                                // climbing a shared ancestor (up to 6 levels) isn't
                                // reliably scoped to THIS group — it can belong to any
                                // other field co-located in that ancestor. Only trust
                                // it if it reads like a real question/statement (long
                                // enough to not be an unrelated field's short label
                                // bleeding in — e.g. this used to grab a nearby "First
                                // Name" field's label instead of the group's own
                                // consent text; see the 2026-07-31 incident).
                                const generic = [...el.querySelectorAll('label,p,strong,div')]
                                    .map(c => (c.innerText || '').split('\\n')[0].trim())
                                    .find(t => t.length > 15);
                                if (generic) q = generic;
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
            if self._leave_for_now(page.locator("input[type='checkbox']").nth(opts[0]["i"]), q):
                continue
            labels = MultiOptions(b["opt"] for b in opts)
            raw = self._raw_answer(q, "select", labels, job)
            if not raw:
                continue
            targets = split_choices(raw, labels) or [self._snap_to_option(raw, labels, q)]
            for b in opts:
                if b["opt"] in targets:
                    try:
                        page.locator("input[type='checkbox']").nth(b["i"]).check()
                        filled += 1
                    except Exception:  # noqa: BLE001
                        pass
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

    def _fill_autocomplete_combobox(self, page: Page, inp, value: str) -> bool:
        """Ashby's native location-search widget (input[role='combobox'], e.g.
        "Location - City, State") needs an actual suggestion CLICKED to
        register — a plain .fill() sets the visible text but the underlying
        selection state stays empty, so the form still reports it missing on
        submit (and the caller, believing it already resolved the value, never
        falls through to ask about it). Types the value, waits for the
        suggestion list, and clicks the closest match. True only if a
        suggestion was actually selected."""
        try:
            inp.click()
            inp.fill("")
            inp.type(value, delay=25)
            page.wait_for_timeout(600)
            opts = page.locator("[role='option']")
            try:
                opts.first.wait_for(state="visible", timeout=2500)
            except Exception:  # noqa: BLE001
                pass
            n = opts.count()
            if not n:
                return False
            texts = [self._safe_text(opts.nth(i)) for i in range(min(n, 10))]
            best = self._best_option(value, texts)
            idx = texts.index(best) if best in texts else 0
            opts.nth(idx).click()
            return True
        except Exception:  # noqa: BLE001
            return False

    def _pick_several(self, page: Page, ctrl, values: list[str]) -> bool:
        """Choose each of `values` in an open multi-select. False if any didn't take."""
        for v in values:
            if not page.locator(".select__menu .select__option").count():
                try:
                    ctrl.click(timeout=3000)      # some close after every pick
                    page.wait_for_selector(".select__menu .select__option", timeout=3000)
                except Exception:  # noqa: BLE001
                    return False
            if not self._click_option(page, v):
                return False
            page.wait_for_timeout(150)
        return True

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
                # "Start/End date month" (Employment/Education history) is owned
                # entirely by _fill_work_history, which already ran — it fills
                # these from résumé data and, on failure, flags a guess WITH
                # the entry's company/role or school/degree attached (this
                # generic scan has no such context, so re-asking about the
                # same still-empty dropdown here would only produce a bare
                # "Start date month" with no way to tell which entry it's
                # for). A spare blank "Add another" slot is likewise already
                # correctly left untouched by _fill_work_history.
                if _is_history_date_subfield(label):
                    continue
                if self._leave_for_now(ctrl, label):
                    remaining -= 1
                    continue
                try:
                    ctrl.click(timeout=4000)
                except Exception:  # noqa: BLE001 — control not clickable; skip
                    continue
                try:
                    page.wait_for_selector(".select__menu .select__option", timeout=3000)
                    # wait_for_selector resolves the instant the FIRST option
                    # exists — a long static list (a country/nationality picker
                    # can run ~250 rows) can still be mid-render at that exact
                    # moment, so reading immediately captured only however many
                    # had appeared so far (confirmed live: reading right after
                    # this wait got a partial, alphabetically-early slice that
                    # never reached "United States"). Settle-poll: keep checking
                    # the count until two consecutive reads agree, so we read
                    # the finished list instead of a mid-render snapshot.
                    opts = page.locator(".select__menu .select__option")
                    prev = -1
                    for _ in range(10):  # ~1s max extra wait, exits early once stable
                        cur = opts.count()
                        if cur == prev:
                            break
                        prev = cur
                        page.wait_for_timeout(100)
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
                if ctrl.locator("[class*='value-container--is-multi']").count():
                    options = MultiOptions(options)
                raw = self._raw_answer(label, "select", options, job)
                if not raw:
                    self._close_menu(page)
                    continue
                several = split_choices(raw, options) if isinstance(options, MultiOptions) else []
                if len(several) > 1:
                    if self._pick_several(page, ctrl, several):
                        filled += 1
                        asked += 1
                    else:
                        self._flag_guess(label, f"{label} (couldn't select all of: {', '.join(several)[:80]})",
                                         options=options)
                    self._close_menu(page)
                    continue
                target = self._snap_to_option(raw, options, label) if options else raw
                if self._click_option(page, target) or self._type_select(page, raw):
                    filled += 1
                    if self._standard_value(label) is None and not self._from_profile(label):
                        asked += 1
                else:
                    # Computed the right answer but couldn't get it to register
                    # in the widget (stale option list, click race, etc.) — left
                    # blank rather than risk a wrong click; flag it so a
                    # required field going unanswered doesn't pass silently.
                    self._flag_guess(
                        label, f"{label} (couldn't select '{target[:40]}' in the widget)",
                        options=options)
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

    def _id_field_still_empty(self, page: Page, sel: str) -> bool:
        """True if `sel` exists but has no value — used after a failed
        _set_text_id to tell a REAL failure (field exists, stayed blank)
        apart from a harmless no-op (field was already filled, e.g. by the
        portal's own résumé autoparse) — only the former is worth flagging."""
        try:
            loc = page.locator(sel).first
            return bool(loc.count()) and not (loc.input_value() or "").strip()
        except Exception:  # noqa: BLE001
            return False

    def _combobox_search_and_click(self, page: Page, loc, value: str, search_term: str) -> bool:
        """One search attempt: type `search_term` into an already-focused
        combobox, poll briefly for its option list to render (some portals'
        searches settle in ~150ms, others take longer — a single fixed sleep
        was either slow or unreliable across sites), then click the option
        that best matches `value` (the full, real target — not necessarily
        `search_term`, which may just be a prefix or alias probe)."""
        loc.click(timeout=3000)
        try:
            loc.fill("")
        except Exception:  # noqa: BLE001
            pass
        loc.type(search_term[:45], delay=12)
        # scope to THIS field's own menu (page has other open menus, e.g.
        # the phone country-code list) via the input's aria-controls.
        ac = loc.get_attribute("aria-controls") or loc.get_attribute("aria-owns") or ""
        base = ac.replace("-listbox", "")
        opts = (page.locator(f"[id^='{base}-option']") if base
                else page.locator(".select__menu .select__option"))
        for _ in range(8):   # ~1.2s total, checked every 150ms
            if opts.count():
                break
            page.wait_for_timeout(150)
        cnt = opts.count()
        if not cnt:
            return False
        texts = []
        for k in range(min(cnt, 40)):
            try:
                texts.append(opts.nth(k).inner_text().strip())
            except Exception:  # noqa: BLE001
                texts.append("")
        target = self._best_option(value, [t for t in texts if t])
        if not target:
            return False
        for k, t in enumerate(texts):
            if t == target:
                try:
                    opts.nth(k).click(timeout=2500)
                    page.wait_for_timeout(150)
                    return True
                except Exception:  # noqa: BLE001
                    pass
        return False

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
            value = str(value)
            words = value.split()
            for take in range(len(words), 0, -1):   # full value, then shorter prefixes
                if self._combobox_search_and_click(page, loc, value, " ".join(words[:take])):
                    return 1
            # US university-system directories commonly list a campus as
            # "<System> - <Campus>" (e.g. "University of Texas - Dallas"), while
            # a résumé more naturally says "<System> at <Campus>" — neither the
            # prefix-shrinking above nor a bare generic word (e.g. "University"
            # alone, buried among thousands of alphabetically-sorted results)
            # ever surfaces it. Try the swapped form once before giving up
            # (confirmed live against a real Greenhouse portal: "University of
            # Texas at Dallas" -> 0 matches, "University of Texas - Dallas" ->
            # the correct single match).
            alias = (value.replace(" at ", " - ") if " at " in value
                     else value.replace(" - ", " at ") if " - " in value else None)
            if alias and self._combobox_search_and_click(page, loc, value, alias):
                return 1
            # No confident match at any prefix length or alias — e.g. your school isn't in
            # this portal's curated list, a common gap. Leaving a required field
            # blank fails submission outright and never surfaces for review, so
            # fall back to an explicit "Other" option if this widget offers one
            # (flagged as a guess so the review pause/uncertain list catches it —
            # EXCEPT for #school, where a non-US school not being in a portal's
            # curated list is a permanent, expected gap with no better answer
            # available; flagging it every time is just noise.
            # "Other" is the correct, accepted answer there. Degree/discipline
            # mismatches stay flagged — those should almost always have a real
            # match, so a miss is still worth a look.)
            try:
                loc.click(timeout=3000)
                loc.fill("")
                loc.type("Other", delay=12)
                page.wait_for_timeout(850)
                ac = loc.get_attribute("aria-controls") or loc.get_attribute("aria-owns") or ""
                base = ac.replace("-listbox", "")
                opts = (page.locator(f"[id^='{base}-option']") if base
                        else page.locator(".select__menu .select__option"))
                for k in range(min(opts.count(), 10)):
                    t = opts.nth(k).inner_text().strip()
                    if _norm(t) in ("other", "other (please specify)",
                                     "other, please specify", "none of the above"):
                        opts.nth(k).click(timeout=2500)
                        page.wait_for_timeout(150)
                        if "school" not in sel:
                            # `sel` is a CSS id (e.g. "#discipline--0"), not a natural-
                            # language question, and this path never consults `learned`
                            # — there's nothing a dashboard correction could feed back
                            # into, so it's shown read-only rather than as "learnable".
                            friendly = sel.lstrip("#").replace("--", " #").replace("-", " ").strip().capitalize()
                            note = f"{sel}: '{value}' wasn't in this portal's list — selected 'Other'"
                            self._flag_guess(friendly, note, learnable=False)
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

    def _remove_extra_jobs(self, page: Page, keep: int) -> None:
        """Remove Employment rows past the résumé's last job. The form's own résumé
        reading can add one, and its empty required dates then block Submit."""
        for _ in range(6):
            btns = page.locator("button[aria-label='Remove employment']:visible")
            try:
                n = page.locator("input[id^='company-name-']").count()
                if n <= keep or btns.count() != n:
                    return
                btns.last.click(timeout=3000)
                page.wait_for_timeout(300)
            except Exception:  # noqa: BLE001
                return

    def _fill_work_history(self, page: Page, job: Job) -> int:
        """Fill Greenhouse's structured Employment + Education sections from the
        résumé (ids company-name-N / title-N / start-date-month-N … and
        school--N / degree--N / discipline--N …), adding rows via 'Add another'.

        A date-picker combobox that can't find a matching option for a REAL
        résumé entry is flagged here WITH that entry's role/company (or
        school/degree) attached — e.g. "Start date month — Software Engineer
        @ Natera" — instead of being left for the later generic field scan to
        ask about under the portal's bare, contextless "Start date month"
        label, which gives you nothing to decide from."""
        resume = self.profile.get("resume", {}) or {}
        filled = 0
        exps = resume.get("experience", []) or []
        if page.locator("#company-name-0").count():
            for i, e in enumerate(exps[:4]):
                if i and not page.locator(f"#company-name-{i}").count():
                    self._click_add_another(page)
                who = f"{e.get('title') or 'this role'} @ {e.get('company') or 'this employer'}"
                cn_sel, t_sel = f"#company-name-{i}", f"#title-{i}"
                ok = self._set_text_id(page, cn_sel, e.get("company", ""))
                filled += ok
                if not ok and e.get("company") and self._id_field_still_empty(page, cn_sel):
                    self._flag_guess(f"Company name — {who}",
                                     f"Couldn't type '{e.get('company')}' into the company-name field "
                                     f"for {who} — the field wasn't found/fillable.")
                ok = self._set_text_id(page, t_sel, e.get("title", ""))
                filled += ok
                if not ok and e.get("title") and self._id_field_still_empty(page, t_sel):
                    self._flag_guess(f"Title — {who}",
                                     f"Couldn't type '{e.get('title')}' into the title field "
                                     f"for {who} — the field wasn't found/fillable.")
                sm, sy = self._split_date(e.get("start", ""))
                if sm:
                    sm_sel = f"#start-date-month-{i}"
                    ok = self._set_combobox_id(page, sm_sel, sm)
                    filled += ok
                    # Only flag a REAL failure — this company's form may simply
                    # not have month-level granularity (year-only), which isn't
                    # a "couldn't find a match" case at all and shouldn't hold
                    # the application for review (confirmed live: some Greenhouse
                    # portals never render a #start-date-month-N field regardless
                    # of school/degree/discipline being filled correctly first).
                    if not ok and page.locator(sm_sel).count():
                        self._flag_guess(f"Start date month — {who}",
                                         f"Couldn't select '{sm}' as the start month for {who} "
                                         "— the portal's date picker had no matching option.")
                sy_sel = f"#start-date-year-{i}"
                ok = self._set_text_id(page, sy_sel, sy)
                filled += ok
                if not ok and sy and self._id_field_still_empty(page, sy_sel):
                    self._flag_guess(f"Start date year — {who}",
                                     f"Couldn't type '{sy}' into the start-year field for {who} "
                                     "— the field wasn't found/fillable.")
                if e.get("current"):
                    self._check_box_id(page, f"input[type='checkbox'][id^='current-role-{i}']")
                else:
                    em, ey = self._split_date(e.get("end", ""))
                    if em:
                        em_sel = f"#end-date-month-{i}"
                        ok = self._set_combobox_id(page, em_sel, em)
                        filled += ok
                        if not ok and page.locator(em_sel).count():
                            self._flag_guess(f"End date month — {who}",
                                             f"Couldn't select '{em}' as the end month for {who} "
                                             "— the portal's date picker had no matching option.")
                    ey_sel = f"#end-date-year-{i}"
                    ok = self._set_text_id(page, ey_sel, ey)
                    filled += ok
                    if not ok and ey and self._id_field_still_empty(page, ey_sel):
                        self._flag_guess(f"End date year — {who}",
                                         f"Couldn't type '{ey}' into the end-year field for {who} "
                                         "— the field wasn't found/fillable.")
            if exps:
                self._remove_extra_jobs(page, len(exps[:4]))
        edus = resume.get("education", []) or []
        if page.locator("#school--0").count():
            for i, ed in enumerate(edus[:4]):
                if i and not page.locator(f"#school--{i}").count():
                    self._click_add_another(page)
                filled += self._set_combobox_id(page, f"#school--{i}", ed.get("school", ""))
                filled += self._set_combobox_id(page, f"#degree--{i}", self._degree_label(ed.get("degree", "")))
                filled += self._set_combobox_id(page, f"#discipline--{i}", ed.get("field", ""))
                who = (f"{self._degree_label(ed.get('degree', '')) or 'this degree'} "
                      f"@ {ed.get('school') or 'this school'}")
                sm, sy = self._split_date(ed.get("start", ""))
                if sm:
                    sm_sel = f"#start-month--{i}"
                    ok = self._set_combobox_id(page, sm_sel, sm)
                    filled += ok
                    if not ok and page.locator(sm_sel).count():
                        self._flag_guess(f"Start date month — {who}",
                                         f"Couldn't select '{sm}' as the start month for {who} "
                                         "— the portal's date picker had no matching option.")
                sy_sel = f"#start-year--{i}"
                ok = self._set_text_id(page, sy_sel, sy)
                filled += ok
                if not ok and sy and self._id_field_still_empty(page, sy_sel):
                    self._flag_guess(f"Start date year — {who}",
                                     f"Couldn't type '{sy}' into the start-year field for {who} "
                                     "— the field wasn't found/fillable.")
                em, ey = self._split_date(ed.get("end", ""))
                if em:
                    em_sel = f"#end-month--{i}"
                    ok = self._set_combobox_id(page, em_sel, em)
                    filled += ok
                    if not ok and page.locator(em_sel).count():
                        self._flag_guess(f"End date month — {who}",
                                         f"Couldn't select '{em}' as the end month for {who} "
                                         "— the portal's date picker had no matching option.")
                ey_sel = f"#end-year--{i}"
                ok = self._set_text_id(page, ey_sel, ey)
                filled += ok
                if not ok and ey and self._id_field_still_empty(page, ey_sel):
                    self._flag_guess(f"End date year — {who}",
                                     f"Couldn't type '{ey}' into the end-year field for {who} "
                                     "— the field wasn't found/fillable.")
        return filled

    def _consent_answer(self, label: str, options) -> str | None:
        return self._qa.consent_answer(label, options)

    def _employer_no(self, label: str, ftype: str) -> str | None:
        return self._qa.employer_no(label, ftype)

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
        """Fallback for long/async dropdowns: type to filter, click the best
        match among whatever's now showing. Tries the full value, then just
        the first word ("Dallas, TX" -> "Dallas" for location autocompletes
        that dislike the state suffix).

        NEVER blindly clicks the first row: some react-selects don't actually
        filter on keystrokes (typing does nothing), so "first row" is just
        whatever was first in the STATIC, unfiltered list — e.g. "No
        experience" or "Some college or university, no degree", the bottom of
        an ascending scale, regardless of what was typed. Worse, this path
        never goes through _safe_default, so a wrong click here was never
        flagged for review either (see the Scout Motors "5 years experience"
        -> "No experience" / "Master's Degree" -> "Some college..." incident).
        Verifies the candidate options actually resemble the value first."""
        first_word = re.split(r"[,/]", value)[0].strip()
        for attempt in dict.fromkeys([value[:30], first_word[:30]]):
            try:
                page.keyboard.type(attempt, delay=30)
                opts = page.locator(".select__menu .select__option")
                for _ in range(8):  # async sources can take a moment to load
                    page.wait_for_timeout(400)
                    if opts.count():
                        break
                n = opts.count()
                if n:
                    texts = [self._safe_text(opts.nth(i)) for i in range(min(n, 10))]
                    if _norm(texts[0]) in ("no options", "loading...", "start typing"):
                        raise ValueError("placeholder row")
                    # Async autocompletes (location/school search) DO filter on
                    # keystrokes, so a single remaining result is trustworthy
                    # even if the similarity score is low (abbreviations,
                    # alternate spellings). A STATIC list that didn't filter at
                    # all (many rows still showing) needs an actual resemblance
                    # match — that's the "No experience" failure mode.
                    best = self._best_option(value, texts) if n > 1 else texts[0]
                    if best is None:
                        raise ValueError("no option resembles the value")
                    opts.nth(texts.index(best)).click(timeout=3000)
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

    # A real country/nationality dropdown runs ~250 entries deep (confirmed live
    # on Wikimedia's "country of residence" field: 250 options, "United States
    # of America" sitting at index 236) — the old 100-item cap silently
    # truncated well before reaching anything starting with a late-alphabet
    # letter (S/T/U/...), so "United States" was never even a candidate to
    # match against and fell through to the safe-default guess (options[0],
    # i.e. "Afghanistan"). 300 comfortably covers any real-world country/
    # nationality/language list with headroom.
    _MAX_SELECT_OPTIONS = 300

    def _read_options(self, page: Page) -> list[str]:
        opts = page.locator(".select__menu .select__option")
        out = []
        for i in range(min(opts.count(), self._MAX_SELECT_OPTIONS)):
            t = self._safe_text(opts.nth(i)).strip()
            if t and _norm(t) not in ("select...",):
                out.append(t)
        return out

    def _click_option(self, page: Page, value: str) -> bool:
        opts = page.locator(".select__menu .select__option")
        n = min(opts.count(), self._MAX_SELECT_OPTIONS)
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

    def _snap_race_option(self, value: str, options: list[str]) -> str | None:
        return self._qa.snap_race_option(value, options)

    def _snap_to_option(self, value: str, options: list[str], question: str = "") -> str:
        return self._qa.snap_to_option(value, options, question)

    def _snap_to_option_confident(self, value: str, options: list[str]) -> str | None:
        return self._qa.snap_to_option_confident(value, options)

    def _safe_default(self, options: list[str], value: str = "", question: str = "") -> str:
        return self._qa.safe_default(options, value, question)

    # ------------------------------------------------------------------ answer resolution
    def _record_qa(self, label: str, ftype: str, answer: str, company: str,
                    cache: bool = True) -> None:
        self._qa.record_qa(label, ftype, answer, company, cache=cache)

    def _dynamic_start_date(self, label: str) -> str | None:
        return self._qa.dynamic_start_date(label)

    def _bot_check_answer(self, label: str) -> str | None:
        return self._qa.bot_check_answer(label)

    def _is_why_company_question(self, label: str, company: str) -> bool:
        return self._qa.is_why_company_question(label, company)

    def _degree_gate_answer(self, label: str, options) -> str | None:
        return self._qa.degree_gate_answer(label, options)

    def _experience_threshold_answer(self, label: str, options) -> str | None:
        return self._qa.experience_threshold_answer(label, options)

    def _perm_work_auth_answer(self, label: str, options) -> str | None:
        return self._qa.perm_work_auth_answer(label, options)

    def _named_visa_status_answer(self, label: str, options) -> str | None:
        return self._qa.named_visa_status_answer(label, options)

    def _raw_answer(self, label: str, ftype: str, options, job: Job) -> str:
        """Delegates to the shared QuestionAnswerer (src/question_answerer.py) —
        kept as a same-named method (rather than inlining self._qa.raw_answer
        everywhere) so LeverApplier/AshbyApplier keep working unchanged; they
        subclass GreenhouseApplier purely to reuse this answer-resolution chain."""
        company = job.company_name or job.company
        return self._qa.raw_answer(label, ftype, options, company, self._role(job), self._above)

    @staticmethod
    def _role(job: Job) -> str:
        """The job title for use in answer text, "" when we only have a placeholder."""
        return job.title if has_title(job.title) else ""

    def _resolve(self, label: str, ftype: str, options, job: Job) -> str:
        company = job.company_name or job.company
        return self._qa.resolve(label, ftype, options, company, self._role(job), self._above)

    def _standard_value(self, label: str) -> str | None:
        return self._qa.standard_value(label)

    def _from_custom(self, label: str) -> str:
        return self._qa.from_custom(label)

    def _from_profile(self, label: str) -> str:
        return self._qa.from_profile(label)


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
    SUBMIT_WAIT_S = 75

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
        # A job ad may use those words too: only an error that is NEW counts.
        said_before = self._says_resume_required(page)
        marks_before = self._error_marks(page)
        if not self._click_submit(page, btn):
            if self._confirmed_now(page):
                return "submitted", ""
            return "error", " (submit click failed)"
        # Greenhouse takes anywhere from 1s to over a minute (reCAPTCHA scoring,
        # slow networks) to either confirm or reveal the security-code gate —
        # poll for whichever shows up first.
        deadline = time.time() + self.SUBMIT_WAIT_S
        refused = 0
        while time.time() < deadline:
            page.wait_for_timeout(700)
            if self._code_inputs(page):
                return self._pass_verification(page, clicked_at, job)
            if self._confirmed_now(page):
                return "submitted", ""
            if not said_before and self._says_resume_required(page):
                self._submit_clicked = False
                return "error", " (the form refused: it had no resume)"
            # The form marked a field as wrong, and still does a moment later: it was
            # never sent. (Before this, it was recorded as "likely submitted".)
            refused = refused + 1 if self._error_marks(page) > marks_before else 0
            if refused >= 3:
                self._submit_clicked = False
                return "error", f" (the form refused, NOT sent. Check: {self._marked_fields(page)})"
        # Submit WAS clicked but neither a confirmation nor the code gate appeared in
        # 75s — it may well have gone through. Terminal (not retryable) so the next run
        # won't re-click Submit and file a duplicate.
        return "submitted_unconfirmed", (f" (submit clicked; no confirmation seen in {self.SUBMIT_WAIT_S}s "
                                         "— likely submitted, not retried to avoid a duplicate)")

    def _marked_fields(self, page: Page) -> str:
        """Names of the fields the form marked as wrong."""
        try:
            names = [_clean_label(n)[:80] for n in page.locator("[aria-invalid='true']:visible")
                     .evaluate_all("""els => els.map(e => {
                        const lg = e.closest('fieldset')?.querySelector('legend');
                        const l = e.id && document.querySelector(`label[for="${CSS.escape(e.id)}"]`);
                        return (lg || l)?.innerText || e.getAttribute('aria-label') || ''; })""")]
        except Exception:  # noqa: BLE001
            names = []
        return "; ".join(list(dict.fromkeys(n for n in names if n))[:4]) or "see the screenshot"

    def _says_resume_required(self, page: Page) -> bool:
        """The form shows its "Resume/CV is required" error, and no resume."""
        body = self._body(page)
        return (not self._shows(body, self.cfg.resume_path.name)
                and bool(re.search(r"(resume|résumé|cv)\W{0,3}is required", body)))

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
            initial = int(self.cfg.verify("code_initial_wait_seconds", 45))
            if initial > 0:
                self._tick(f"waiting {initial}s for the fresh {company} security code to arrive…")
                page.wait_for_timeout(initial * 1000)
            self._tick(f"fetching the {company} security code ({method}, ≤{wait_s}s)…")
            tried: set[str] = set()
            for outer in (1, 2):   # 1st pass: emailed codes; 2nd: after a resend
                # The inbox may hold several codes (overlapping submissions) — try
                # the most-recent few until one is accepted.
                candidates = self.codes.fetch_candidates(
                    clicked_at, company=company, limit=6, timeout_s=wait_s)
                fresh = [c for c in candidates if c not in tried]
                if not fresh:
                    break
                self._tick(f"trying {len(fresh)} candidate code(s): {', '.join(fresh)}")
                for code in fresh:
                    tried.add(code)
                    code_seen = True
                    if not self._enter_code(page, code) or not self._click_when_enabled(page):
                        continue
                    res = self._verify_result(page, timeout_s=16)  # accept OR reject, fast
                    if res == "ok":
                        return "submitted", f" (email code verified: {code})"
                    if res == "rejected":
                        self._tick(f"code {code} rejected — trying next…")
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
                submit_override: bool | None = None, ask_fn=None,
                progress=None) -> "GreenhouseApplier":
    """Pick the right ATS filler for a job (greenhouse | lever | ashby).
    submit_override forces dry-run (False) or live submit (True) for this run,
    overriding settings.yaml; None defers to cfg.auto_submit. ask_fn (optional)
    is called for unknown questions to ask the user and learn the answer.
    progress (optional) is called with a short string at each step of the
    apply (loading, uploading, filling, waiting on a code, submitting…) — the
    dashboard uses this to keep its "Applying…" row actually live instead of
    frozen from "opening Chrome" until the whole thing finishes."""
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
    if progress is not None:
        ap.progress = progress
    return ap


def _clean_label(raw: str) -> str:
    txt = re.sub(r"\s+", " ", visible(raw)).strip()
    return txt.replace(" *", "").replace("*", "").strip()


