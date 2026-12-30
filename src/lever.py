"""Fill and submit a Lever application (jobs.lever.co/<company>/<id>/apply).

Lever forms are plain HTML keyed by `name` attributes: name/email/phone/location/
org, urls[LinkedIn|GitHub|Portfolio], plus custom questions under cards[<uuid>].
We subclass GreenhouseApplier purely to reuse its answer-resolution engine
(_raw_answer / _from_profile / _standard_value / _from_custom / _snap_to_option,
overlay dismissal, resume upload, uncertain-answer tracking) — only the form
mechanics here are Lever-specific. Lever has NO emailed security-code gate.
"""
from __future__ import annotations

import time

from playwright.sync_api import Page

from .apply import GreenhouseApplier, _norm
from .discover import Job


class LeverApplier(GreenhouseApplier):
    CONFIRM = ("thank you", "application submitted", "received your application",
               "successfully", "we'll be in touch", "thanks for applying")

    def _run(self, page: Page, job: Job) -> tuple[str, str]:
        self._uncertain = []
        self._tick("loading application form…")
        resp = page.goto(job.form_url, wait_until="domcontentloaded", timeout=45000)
        if resp and resp.status >= 400:
            return "skipped_unavailable", f"form returned HTTP {resp.status}"
        self._dismiss_overlays(page)
        try:
            page.wait_for_selector("input[name='name'], input[type='file']", timeout=12000)
        except Exception:  # noqa: BLE001
            return "skipped_no_form", "no Lever application form on page"
        page.wait_for_timeout(600)

        self._tick("uploading resume/cover letter…")
        self._upload_resume(page)
        self._upload_cover_letter(page)
        page.wait_for_timeout(1500)  # Lever parses the résumé and may autofill
        self._tick("filling out the form…")
        filled, asked = self._fill_lever(page, job)
        self._tick(f"filled {filled} field(s), {asked} via AI — reviewing before submit…")

        shot = self.shots / f"{job.company}_{job.job_id}.png"
        page.screenshot(path=str(shot), full_page=True)
        detail = f"filled={filled} llm_answered={asked} shot={shot.name} [lever]"
        self._flag_if_uncertain(shot, job)

        # Never auto-submit on a guessed answer — see apply.py's _run for why.
        if self._uncertain:
            self._pause_for_guess_review(page)
            return "dry_run", detail + (f" ({len(self._uncertain)} guessed answer(s) "
                                        "— held for review, not auto-submitted)")

        if not self._auto_submit():
            return "dry_run", detail + " (auto_submit off)"
        if self._resume_missing(page):
            return "error", detail + self.NO_RESUME
        self._tick("submitting…")
        result = self._submit_lever(page)
        if result == "submitted":
            return "submitted", detail
        fail = self.shots / f"{job.company}_{job.job_id}_submit_failed.png"
        page.screenshot(path=str(fail), full_page=True)
        if self._interactive_captcha(page):
            return "captcha_blocked", detail + " (captcha challenge triggered on submit)"
        if result == "unconfirmed":
            return "submitted_unconfirmed", detail + (
                " (submit clicked; no confirmation seen — likely submitted, not retried "
                f"to avoid a duplicate; see {fail.name})")
        return "error", detail + f" (form not accepted; see {fail.name})"

    # ------------------------------------------------------------------ fields
    def _fill_lever(self, page: Page, job: Job) -> tuple[int, int]:
        return self._in_two_passes(lambda: self._fill_lever_once(page, job))

    def _fill_lever_once(self, page: Page, job: Job) -> tuple[int, int]:
        filled = asked = 0

        # Standard fields by Lever's stable `name` attributes.
        name = self.profile.get("full_name") or \
            f"{self.profile.get('first_name','')} {self.profile.get('last_name','')}".strip()
        std = {
            "input[name='name']": name,
            "input[name='email']": self.profile.get("email", ""),
            "input[name='phone']": self.profile.get("phone", ""),
            "input[name='org']": self.common.get("current_company", ""),
            "input[name='urls[LinkedIn]']": self.profile.get("linkedin", ""),
            "input[name='urls[GitHub]']": self.profile.get("github", ""),
            "input[name='urls[Portfolio]']": self.profile.get("portfolio", ""),
        }
        for sel, val in std.items():
            if val and self._set_text(page, sel, val):
                filled += 1
        # Location is a type-ahead; type then accept the first suggestion.
        if not self._followups_only and self._fill_location(page, self.profile.get("location_city", "")):
            filled += 1

        # Native <select> custom questions.
        for sel in page.locator("select").all():
            if not self._is_visible(sel):
                continue
            label = self._label_for(page, sel)
            if not label or self._leave_for_now(sel, label):
                continue
            opts = [o.strip() for o in sel.locator("option").all_inner_texts() if o.strip()]
            opts = [o for o in opts if _norm(o) not in ("", "select...", "select an option")]
            val = self._resolve(label, "select", opts, job)
            if val and self._set_select(sel, val):
                filled += 1
                asked += 0 if self._known(label) else 1

        # Free-text custom questions (cards[...]). Skip the standard ones above.
        for inp in page.locator("textarea, input[type='text']").all():
            if not self._is_visible(inp) or self._already_filled(inp):
                continue
            nm = inp.get_attribute("name") or ""
            if nm and ("urls[" in nm or nm in ("name", "phone", "org", "location")):
                continue
            label = self._label_for(page, inp)
            if not label or "search" in _norm(label) or self._leave_for_now(inp, label):
                continue
            ftype = "textarea" if inp.evaluate("e=>e.tagName") == "TEXTAREA" else "text"
            known = not self._above and self._known(label)
            required = self._above_wanted or inp.evaluate("e=>e.required||e.getAttribute('aria-required')==='true'")
            if not known and not required and ftype != "textarea":
                continue
            val = self._resolve(label, ftype, None, job)
            if val and val.strip() and self._safe_fill(inp, val):
                filled += 1
                asked += 0 if known else 1

        # Radio / checkbox custom questions (reuse Greenhouse group fillers).
        filled += self._fill_choice_groups(page, job)
        filled += self._fill_checkbox_groups(page, job)
        filled += self._check_required_consents(page)
        return filled, asked

    def _fill_location(self, page: Page, value: str) -> bool:
        if not value:
            return False
        loc = page.locator("input[name='location'], #location-input").first
        if not loc.count():
            return False
        try:
            loc.click()
            loc.fill(value)
            page.wait_for_timeout(1200)  # let suggestions load
            sugg = page.locator(".dropdown-location .dropdown-item, "
                                "[class*='location'] li, [role='option']").first
            if sugg.count() and sugg.is_visible():
                sugg.click(timeout=2500)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _known(self, label: str) -> bool:
        return self._standard_value(label) is not None or bool(self._from_profile(label)) \
            or bool(self._from_custom(label))

    def _set_text(self, page: Page, selector: str, value: str) -> bool:
        loc = page.locator(selector).first
        if not loc.count() or not self._is_visible(loc) or self._already_filled(loc):
            return False
        return self._safe_fill(loc, value)

    def _safe_fill(self, loc, value: str) -> bool:
        try:
            loc.fill(value)
            self._commit_field(loc)
            return True
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ submit
    def _submit_lever(self, page: Page) -> str:
        """submitted | rejected | unconfirmed — see _submit_and_wait."""
        btn = page.locator(
            "button:has-text('Submit application'), button:has-text('Submit Application'), "
            "button[type='submit'], input[type='submit']").first
        if not btn.count():
            return "rejected"

        def confirmed() -> bool:
            url = (page.url or "").lower()
            if "thanks" in url or "/applied" in url:
                return True
            try:
                body = _norm(page.locator("body").inner_text())
            except Exception:  # noqa: BLE001
                return False
            return any(s in body for s in self.CONFIRM)
        return self._submit_and_wait(page, btn, confirmed)
