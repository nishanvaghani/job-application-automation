"""Fill and submit an Ashby application (jobs.ashbyhq.com/<company>/<id>/application).

Ashby is a React form: standard fields use stable ids (#_systemfield_name,
#_systemfield_email, #_systemfield_resume); everything else (phone, location,
links, custom questions) is a uuid-keyed field identified by its <label>. We
reuse GreenhouseApplier's answer-resolution engine and fill label-driven. Ashby
has NO emailed security-code gate.
"""
from __future__ import annotations

import time

from playwright.sync_api import Page

from .apply import GreenhouseApplier, _clean_label, _norm, pick_option
from .discover import Job


class AshbyApplier(GreenhouseApplier):
    CONFIRM = ("thank you", "application submitted", "received your application",
               "successfully", "thanks for applying", "we received")
    # Ashby's reCAPTCHA Enterprise score-based rejection — a distinct page, not a
    # form-validation error. The risk score doesn't improve on a second click, so
    # this short-circuits the re-fill-and-retry loop instead of wasting an attempt.
    _SPAM_BLOCK = ("flagged as possible spam", "couldn't submit your application")

    def _run(self, page: Page, job: Job) -> tuple[str, str]:
        self._uncertain = []
        self._tick("loading application form…")
        resp = page.goto(job.form_url, wait_until="domcontentloaded", timeout=45000)
        if resp and resp.status >= 400:
            return "skipped_unavailable", f"form returned HTTP {resp.status}"
        self._dismiss_overlays(page)
        # The form may sit behind an "Apply" button; click it if present.
        try:
            page.wait_for_selector(
                "#_systemfield_name, input[type='file'], button:has-text('Apply')",
                timeout=12000)
        except Exception:  # noqa: BLE001
            return "skipped_no_form", "no Ashby application form on page"
        if not page.locator("#_systemfield_name").count():
            self._reveal_form(page)
            page.wait_for_timeout(1500)
        if not page.locator("#_systemfield_name, input[type='file']").count():
            return "skipped_no_form", "no Ashby application form on page"
        page.wait_for_timeout(600)

        self._tick("uploading resume/cover letter…")
        self._upload_resume(page)
        self._upload_cover_letter(page)
        self._await_autofill(page)   # autofill re-renders the form — wait, or it wipes our clicks
        self._tick("filling out the form…")
        filled, asked = self._fill_ashby(page, job)
        self._tick(f"filled {filled} field(s), {asked} via AI — reviewing before submit…")

        shot = self.shots / f"{job.company}_{job.job_id}.png"
        page.screenshot(path=str(shot), full_page=True)
        detail = f"filled={filled} llm_answered={asked} shot={shot.name} [ashby]"
        self._flag_if_uncertain(shot, job)

        # Never auto-submit on a guessed answer — see apply.py's _run for why.
        if self._uncertain:
            self._pause_for_guess_review(page)
            return "dry_run", detail + (f" ({len(self._uncertain)} guessed answer(s) "
                                        "— held for review, not auto-submitted)")

        if not self._auto_submit():
            return "dry_run", detail + " (auto_submit off)"
        # Safety re-verify: a late re-render can reset toggle/consent selections.
        # _fill_button_groups is idempotent (skips already-correct answers).
        self._fill_button_groups(page, job)
        self._check_required_consents(page)
        self._tick("submitting…")
        result = "rejected"
        for attempt in range(2):
            held = self._hold_if_guessed(page, shot, job, detail)
            if held:
                return held
            if self._resume_missing(page):
                return "error", detail + self.NO_RESUME
            result = self._submit_ashby(page)
            if result == "submitted":
                return "submitted", detail
            if self._spam_blocked(page):
                block_shot = self.shots / f"{job.company}_{job.job_id}_captcha_blocked.png"
                page.screenshot(path=str(block_shot), full_page=True)
                return ("captcha_blocked",
                        detail + f" (reCAPTCHA flagged the submission as spam — "
                        f"finish this one manually in your own browser; see {block_shot.name})")
            if self._interactive_captcha(page):
                return "captcha_blocked", detail + " (captcha challenge triggered on submit)"
            if result == "unconfirmed":
                break   # it may have gone through — a second click could file a duplicate
            if attempt == 0:
                # React validation can report a required field as missing even
                # when resume autofill visibly populated it. Re-commit then
                # retry — including re-uploading the RESUME itself: a failed
                # submit attempt can silently clear that attachment (the form
                # then reports "Missing entry for required field: Resume" on
                # the retry even though it was visibly attached before the
                # first attempt), and _fill_ashby alone never re-touches the
                # resume upload.
                try:
                    if self.cfg.resume_path.name not in page.locator("body").inner_text():
                        self._upload_resume(page)
                        self._await_autofill(page)
                except Exception:  # noqa: BLE001
                    pass
                self._fill_ashby(page, job)
                self._check_required_consents(page)
                page.wait_for_timeout(700)
        fail = self.shots / f"{job.company}_{job.job_id}_submit_failed.png"
        page.screenshot(path=str(fail), full_page=True)
        if result == "unconfirmed":
            return "submitted_unconfirmed", detail + (
                " (submit clicked; no confirmation seen — likely submitted, not retried "
                f"to avoid a duplicate; see {fail.name})")
        return "error", detail + f" (form not accepted; see {fail.name})"

    # ------------------------------------------------------------------ fields
    def _fill_ashby(self, page: Page, job: Job) -> tuple[int, int]:
        return self._in_two_passes(lambda: self._fill_ashby_once(page, job))

    def _fill_ashby_once(self, page: Page, job: Job) -> tuple[int, int]:
        filled = asked = 0
        # Structured Employment/Education sections (résumé-driven), if the form
        # exposes Greenhouse-style ids — harmless no-op otherwise.
        if not self._followups_only:
            filled += self._fill_work_history(page, job)
        # Lone yes/no-statement checkboxes (authorize-to-work, travel, relocation,
        # location = Austin TX) — Ashby uses these where Greenhouse used radios.
        filled += self._fill_standalone_checkboxes(page, job)
        # Standard system fields by id.
        name = self.profile.get("full_name") or \
            f"{self.profile.get('first_name','')} {self.profile.get('last_name','')}".strip()
        for sel, val in (("#_systemfield_name", name),
                         ("#_systemfield_email", self.profile.get("email", ""))):
            loc = page.locator(sel).first
            if val and loc.count() and not self._already_filled(loc):
                try:
                    loc.fill(val)
                    self._commit_field(loc)
                    filled += 1
                except Exception:  # noqa: BLE001
                    pass

        # Every other visible text/tel/textarea field: resolve by its label.
        # input[type='number'] (e.g. zip code) and input:not([type]) (Ashby's
        # location combobox renders with NO type attribute at all — its .type
        # PROPERTY defaults to "text" in the DOM, but that default does not
        # satisfy the input[type='text'] ATTRIBUTE selector, so without this
        # the loop never sees it) must be included or those fields are silently
        # invisible to this whole loop, never filled AND never asked about.
        sel = ("input[type='text'], input[type='tel'], input[type='email'], "
               "input[type='url'], input[type='number'], input:not([type]), textarea")
        for inp in page.locator(sel).all():
            if not self._is_visible(inp) or self._already_filled(inp):
                continue
            iid = inp.get_attribute("id") or ""
            if iid in ("_systemfield_name", "_systemfield_email"):
                continue
            label = self._label_for(page, inp)
            if not label or "search" in _norm(label) or self._leave_for_now(inp, label):
                continue
            # Only a REAL type-ahead goes through the suggestion list. A label that
            # merely mentions a place ("salary based on your location?") is an
            # ordinary question and must get an ordinary answer.
            combobox = self._is_combobox(inp)
            n_label = _norm(label)
            if (combobox and not self._above and any(w in n_label for w in self._LOCATION_WORDS)
                    and not any(w in n_label for w in ("zip", "postal code", "postcode"))):
                if self._fill_combobox(page, inp, self.profile.get("location_city", "")):
                    filled += 1
                    continue
                self._clear(inp)
            ftype = "textarea" if inp.evaluate("e=>e.tagName") == "TEXTAREA" else "text"
            known = not self._above and self._known(label)
            required = self._above_wanted or inp.evaluate("e=>e.required||e.getAttribute('aria-required')==='true'")
            if not known and not required and ftype != "textarea":
                continue
            val = self._resolve(label, ftype, None, job)
            if val and val.strip():
                if combobox:
                    if self._fill_combobox(page, inp, val):
                        filled += 1
                        asked += 0 if known else 1
                        continue
                    # Typed text that matches no suggestion may be dropped by the
                    # form, so have it looked at before anything is submitted.
                    self._clear(inp)
                    self._flag_guess(label, f"{label} (no matching suggestion for '{val[:40]}')")
                try:
                    inp.fill(val)
                    self._commit_field(inp)
                    filled += 1
                    asked += 0 if known else 1
                except Exception:  # noqa: BLE001
                    pass

        # Native selects + Greenhouse-style react-selects + choice groups.
        for s in page.locator("select").all():
            if not self._is_visible(s):
                continue
            label = self._label_for(page, s)
            if not label or self._leave_for_now(s, label):
                continue
            opts = [o.strip() for o in s.locator("option").all_inner_texts() if o.strip()]
            opts = [o for o in opts if _norm(o) not in ("", "select...", "select an option")]
            val = self._resolve(label, "select", opts, job)
            if val and self._set_select(s, val):
                filled += 1
                asked += 0 if self._known(label) else 1
        rf, ra = self._fill_react_selects(page, job)
        filled += rf
        asked += ra
        # Ashby renders Yes/No (and multi-choice) questions as button toggles,
        # not native radios — handle those explicitly.
        bf, ba = self._fill_button_groups(page, job)
        filled += bf
        asked += ba
        filled += self._fill_choice_groups(page, job)
        filled += self._fill_checkbox_groups(page, job)
        filled += self._check_required_consents(page)
        return filled, asked

    def _await_autofill(self, page: Page) -> None:
        """Ashby's 'Autofill from resume' re-renders the form a few seconds after
        upload — if we fill before it finishes, the re-render wipes our toggle/
        checkbox selections. Wait for the 'Autofill completed' state to appear."""
        deadline = time.time() + 14
        while time.time() < deadline:
            try:
                txt = _norm(page.locator("body").inner_text())
            except Exception:  # noqa: BLE001
                txt = ""
            if "autofill completed" in txt or "review the information we filled" in txt:
                break
            if "autofill" not in txt:   # this form has no resume-autofill feature
                break
            page.wait_for_timeout(500)
        page.wait_for_timeout(1500)  # settle after the re-render

    def _fill_button_groups(self, page: Page, job: Job) -> tuple[int, int]:
        """Ashby Yes/No (and option) questions are <button class='_option_'>
        inside a <div class='_yesno_'> with a hidden checkbox holding the value.
        STATE-AWARE: only click when the desired option isn't already selected —
        clicking an already-selected toggle would turn it back OFF (each click
        toggles). Safe to call twice (used as a pre-submit re-verify)."""
        filled = asked = 0
        groups = page.locator("div[class*='_yesno_']")
        try:
            n = groups.count()
        except Exception:  # noqa: BLE001
            return 0, 0
        for i in range(n):
            g = groups.nth(i)
            if not self._is_visible(g):
                continue
            data = g.evaluate(
                """el => {
                    let label = '';
                    for (let e = el, d = 0; d < 7 && e; d++, e = e.parentElement) {
                        const lab = e.querySelector('label, legend');
                        if (lab && lab.innerText.trim()) { label = lab.innerText.trim(); break; }
                    }
                    if (!label) {
                        let p = el.previousElementSibling;
                        while (p && !(p.innerText || '').trim()) p = p.previousElementSibling;
                        if (p) label = p.innerText.trim();
                    }
                    const btns = [...el.querySelectorAll('button')].map(b => ({
                        t: b.innerText.trim(),
                        on: /_active_|_selected_/.test(b.className)
                            || b.getAttribute('aria-pressed') === 'true'
                            || b.getAttribute('aria-checked') === 'true',
                    }));
                    return { label, btns };
                }""")
            label = _clean_label(data.get("label") or "")
            opts = [b["t"] for b in data.get("btns", []) if b["t"]]
            if not label or len(opts) < 2 or self._leave_for_now(g, label):
                continue
            ftype = "boolean" if {_norm(o) for o in opts} <= {"yes", "no"} else "select"
            want = self._resolve(label, ftype, opts, job)
            if not want:
                continue
            # Already answered correctly? Don't re-click (that would toggle it off).
            choice = pick_option(want, [b["t"] for b in data["btns"]])
            if choice is not None and data["btns"][choice]["on"]:
                continue
            if choice is None:
                if not any(u["question"] == label for u in self._uncertain):   # runs twice per form
                    self._flag_guess(label, f"{label} (no option matches '{want[:40]}')", options=opts)
            else:
                btn = g.locator("button").nth(choice)
                try:
                    btn.scroll_into_view_if_needed()
                    btn.click(timeout=3000)
                    filled += 1
                    asked += 0 if self._known(label) else 1
                except Exception:  # noqa: BLE001
                    pass
        return filled, asked

    _LOCATION_WORDS = ("location", "where do you", "where are you", "based", "city", "reside",
                       "live", "work from")

    @staticmethod
    def _clear(inp) -> None:
        try:
            inp.fill("")
        except Exception:  # noqa: BLE001
            pass

    def _is_combobox(self, inp) -> bool:
        try:
            return (inp.get_attribute("role") == "combobox"
                    or (inp.get_attribute("placeholder") or "").lower().startswith("start typing")
                    or inp.evaluate("e=>!!e.closest('[class*=_select_],[class*=combobox]')"))
        except Exception:  # noqa: BLE001
            return False

    def _fill_combobox(self, page: Page, inp, value: str) -> bool:
        if not value:
            return False
        first_word = value.split(",")[0].strip()
        for attempt in dict.fromkeys([value, first_word]):
            try:
                inp.click()
                inp.fill("")
                page.keyboard.type(attempt, delay=40)
                # [role='option'] ONLY — Ashby reuses a generic "_option_<hash>"
                # CSS class across unrelated widgets (e.g. the Yes/No consent
                # toggle buttons), so the broader class-based selectors this
                # used to include could match and click a completely unrelated
                # button elsewhere on the page, falsely reporting success while
                # leaving this field blank.
                opt = page.locator("[role='option']").first
                for _ in range(8):
                    page.wait_for_timeout(400)
                    if opt.count() and opt.is_visible():
                        break
                if opt.count() and opt.is_visible():
                    opt.click(timeout=2500)
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _known(self, label: str) -> bool:
        return self._standard_value(label) is not None or bool(self._from_profile(label)) \
            or bool(self._from_custom(label))

    def _spam_blocked(self, page: Page) -> bool:
        try:
            body = _norm(page.locator("body").inner_text())
        except Exception:  # noqa: BLE001
            return False
        return any(s in body for s in self._SPAM_BLOCK)

    def _submit_ashby(self, page: Page) -> str:
        """submitted | rejected | unconfirmed — see _submit_and_wait."""
        btn = page.locator("button:has-text('Submit Application'), "
                           "button:has-text('Submit application'), button[type='submit']").first
        if not btn.count():
            return "rejected"

        def confirmed() -> bool:
            url = (page.url or "").lower()
            if "success" in url or "confirmation" in url:
                return True
            try:
                body = _norm(page.locator("body").inner_text())
            except Exception:  # noqa: BLE001
                return False
            return any(s in body for s in self.CONFIRM)
        return self._submit_and_wait(page, btn, confirmed)
