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

from .apply import GreenhouseApplier, _clean_label, _norm
from .discover import Job


class AshbyApplier(GreenhouseApplier):
    CONFIRM = ("thank you", "application submitted", "received your application",
               "successfully", "thanks for applying", "we received")

    def _run(self, page: Page, job: Job) -> tuple[str, str]:
        self._uncertain = []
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

        self._upload_resume(page)
        self._await_autofill(page)   # autofill re-renders the form — wait, or it wipes our clicks
        filled, asked = self._fill_ashby(page, job)

        shot = self.shots / f"{job.company}_{job.job_id}.png"
        page.screenshot(path=str(shot), full_page=True)
        detail = f"filled={filled} llm_answered={asked} shot={shot.name} [ashby]"

        if not self._auto_submit():
            return "dry_run", detail + " (auto_submit off)"
        self._review_pause(page)
        # Safety re-verify: a late re-render can reset toggle/consent selections.
        # _fill_button_groups is idempotent (skips already-correct answers).
        self._fill_button_groups(page, job)
        self._check_required_consents(page)
        for attempt in range(2):
            if self._submit_ashby(page):
                return "submitted", detail
            if attempt == 0:
                # React validation can report a required field as missing even
                # when resume autofill visibly populated it. Re-commit then retry.
                self._fill_ashby(page, job)
                self._check_required_consents(page)
                page.wait_for_timeout(700)
        fail = self.shots / f"{job.company}_{job.job_id}_submit_failed.png"
        page.screenshot(path=str(fail), full_page=True)
        return "error", detail + f" (submit not confirmed; see {fail.name})"

    # ------------------------------------------------------------------ fields
    def _fill_ashby(self, page: Page, job: Job) -> tuple[int, int]:
        filled = asked = 0
        # Structured Employment/Education sections (résumé-driven), if the form
        # exposes Greenhouse-style ids — harmless no-op otherwise.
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
        sel = "input[type='text'], input[type='tel'], input[type='email'], input[type='url'], textarea"
        for inp in page.locator(sel).all():
            if not self._is_visible(inp) or self._already_filled(inp):
                continue
            iid = inp.get_attribute("id") or ""
            if iid in ("_systemfield_name", "_systemfield_email"):
                continue
            label = self._label_for(page, inp)
            if not label or "search" in _norm(label):
                continue
            # Ashby's location field is a type-ahead combobox.
            if self._is_combobox(inp) or any(w in _norm(label) for w in
                                             ("where do you", "location", "work from", "based")):
                if self._fill_combobox(page, inp, self.profile.get("location_city", "")):
                    filled += 1
                continue
            ftype = "textarea" if inp.evaluate("e=>e.tagName") == "TEXTAREA" else "text"
            known = self._known(label)
            required = inp.evaluate("e=>e.required||e.getAttribute('aria-required')==='true'")
            if not known and not required and ftype != "textarea":
                continue
            val = self._resolve(label, ftype, None, job)
            if val and val.strip():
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
            if not label:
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
            if not label or len(opts) < 2:
                continue
            ftype = "boolean" if {_norm(o) for o in opts} <= {"yes", "no"} else "select"
            want = self._resolve(label, ftype, opts, job)
            if not want:
                continue
            # Already answered correctly? Don't re-click (that would toggle it off).
            current = next((b["t"] for b in data["btns"] if b["on"]), None)
            if current and _norm(current) == _norm(want):
                continue
            btn = g.get_by_role("button", name=want, exact=True).first
            if not btn.count():
                btn = g.locator("button", has_text=want).first
            if btn.count():
                try:
                    btn.scroll_into_view_if_needed()
                    btn.click(timeout=3000)
                    filled += 1
                    asked += 0 if self._known(label) else 1
                except Exception:  # noqa: BLE001
                    pass
        return filled, asked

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
                opt = page.locator("[role='option'], [class*='_option_'], li[class*='option']").first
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

    def _review_pause(self, page: Page) -> None:
        if self._uncertain and not self.cfg.headless:
            secs = int(self.cfg.settings.get("review_pause_seconds", 45))
            if secs > 0:
                print(f"  ⏸  {len(self._uncertain)} guessed answer(s) — review in browser:")
                for u in self._uncertain[:8]:
                    print(f"      ? {u}")
                print(f"      Submitting in {secs}s…")
                page.wait_for_timeout(secs * 1000)

    def _submit_ashby(self, page: Page) -> bool:
        btn = page.locator("button:has-text('Submit Application'), "
                           "button:has-text('Submit application'), button[type='submit']").first
        if not btn.count():
            return False
        try:
            btn.click(timeout=10000)
        except Exception:  # noqa: BLE001
            return False
        for _ in range(20):
            page.wait_for_timeout(750)
            if "success" in (page.url or "").lower() or "confirmation" in (page.url or "").lower():
                return True
            try:
                body = _norm(page.locator("body").inner_text())
            except Exception:  # noqa: BLE001
                continue
            if any(s in body for s in self.CONFIRM):
                return True
        return False
