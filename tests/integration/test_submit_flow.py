"""Findings 2, 6 and 11: one application must reach an employer at most once,
and never with a guessed answer. Real headless Chromium, local fake forms."""
import pytest

from src.apply import GreenhouseApplier
from src.ashby import AshbyApplier
from src.discover import Job
from src.lever import LeverApplier

pytestmark = pytest.mark.usefixtures("fast")

# mode: what the page does when Submit is clicked
JS = """<script>
let clicks = 0;
async function go(mode) {
  clicks++;
  const say = t => document.getElementById('msg').innerText = t;
  if (mode === 'invalid' || (mode === 'invalid-once' && clicks === 1)) {
    say('Your form needs corrections. Missing entry for required field: Resume'); return; }
  await fetch('/submit', {method: 'POST', body: 'x'});
  if (mode === 'silent') return;
  if (mode === 'crash') { window.close(); return; }
  say('Application submitted. Thank you!');
}
</script><p>resume.pdf</p><div id=msg></div>"""


def lever(mode, extra=""):
    return f"""{JS}<form onsubmit="event.preventDefault(); go('{mode}')">
    <label>Name<input name=name type=text></label><label>Email<input name=email type=text></label>
    <input type=file name=resume>{extra}<button type=submit>Submit application</button></form>"""


def ashby(mode, extra=""):
    return f"""{JS}<div><label for=_systemfield_name>Name</label><input id=_systemfield_name type=text></div>
    <div><label for=_systemfield_email>Email</label><input id=_systemfield_email type=text></div>
    <div><input id=_systemfield_resume type=file></div>{extra}
    <button type=button onclick="go('{mode}')">Submit Application</button>"""


def greenhouse(mode, extra=""):
    return f"""{JS}<div><label for=first_name>First Name</label><input id=first_name type=text></div>
    <div><label for=last_name>Last Name</label><input id=last_name type=text></div>
    <div><label for=email>Email</label><input id=email type=text></div>
    <div><input type=file id=resume></div>{extra}
    <button type=button onclick="go('{mode}')">Submit application</button>"""


ATS = {"lever": (LeverApplier, lever), "ashby": (AshbyApplier, ashby),
       "greenhouse": (GreenhouseApplier, greenhouse)}


@pytest.fixture
def run(cfg, llm, site):
    def _run(ats, mode, extra="", patch=None):
        cls, page = ATS[ats]
        site.pages["/apply"] = page(mode, extra)
        ap = cls(cfg, llm)
        if patch:
            patch(ap)
        job = Job(company="acme", job_id="1", title="Engineer", location="", url=site.url + "/apply",
                  apply_url=site.url + "/apply", ats=ats, company_name="Acme")
        return ap.apply(job)
    return _run


@pytest.mark.parametrize("ats", list(ATS))
def test_confirmed_submit(run, site, ats):
    assert run(ats, "ok")[0] == "submitted"
    assert len(site.submits) == 1


@pytest.mark.parametrize("ats", ["lever", "ashby"])
def test_silent_submit_is_final_not_retryable(run, site, ats):
    status, _ = run(ats, "silent")
    assert status == "submitted_unconfirmed"
    assert len(site.submits) == 1


@pytest.mark.parametrize("ats", ["lever", "ashby"])
def test_a_rejected_form_stays_retryable(run, site, ats):
    assert run(ats, "invalid")[0] == "error"
    assert site.submits == []


def test_ashby_still_refills_once_after_a_validation_error(run, site):
    assert run("ashby", "invalid-once")[0] == "submitted"
    assert len(site.submits) == 1


def test_lever_browser_blocked_required_field_stays_retryable(run, site):
    status, _ = run("lever", "ok", "<input type=checkbox required name=zzz>")
    assert status == "error"
    assert site.submits == []


@pytest.mark.parametrize("ats", list(ATS))
def test_browser_dying_after_submit_never_reapplies(run, site, ats):
    def patch(ap):
        real = ap._click_submit

        def click_then_die(page, btn, timeout=10000):
            real(page, btn, timeout)
            page.wait_for_timeout(25)
            page.close()
            return True
        ap._click_submit = click_then_die
    assert run(ats, "silent", patch=patch)[0] == "submitted_unconfirmed"
    assert len(site.submits) == 1


def test_browser_dying_before_submit_is_retried(run, site):
    calls = []

    def patch(ap):
        real = ap._upload_resume

        def die_once(page):
            calls.append(1)
            if len(calls) == 1:
                page.close()
            return real(page)
        ap._upload_resume = die_once
        real_fill = ap._fill_lever
        ap._fill_lever = lambda page, job: (page.title(), real_fill(page, job))[1]
    assert run("lever", "ok", patch=patch)[0] == "submitted"
    assert len(site.submits) == 1


@pytest.mark.parametrize("ats,late", [("greenhouse", "_check_required_consents"),
                                      ("ashby", "_check_required_consents")])
def test_a_guess_made_in_the_last_refill_holds_the_application(run, site, cfg, ats, late):
    def patch(ap):
        real, n = getattr(ap, late), []

        def guess_on_second_pass(page):
            n.append(1)
            if len(n) == 2:
                ap._flag_guess("Late question?", "Late question? (guess)")
            return real(page)
        setattr(ap, late, guess_on_second_pass)
        patch.ap = ap
    assert run(ats, "ok", patch=patch)[0] == "dry_run"
    assert site.submits == []
    assert [g["question"] for i in patch.ap.review_queue.list() for g in i["guesses"]] == ["Late question?"]


def test_a_guess_made_while_refilling_after_an_error_holds_too(run, site):
    def patch(ap):
        real, n = ap._fill_ashby, []

        def fill(page, job):
            n.append(1)
            if len(n) == 2:
                ap._flag_guess("Late question?", "Late question? (guess)")
            return real(page, job)
        ap._fill_ashby = fill
    assert run("ashby", "invalid-once", patch=patch)[0] == "dry_run"
    assert site.submits == []


def test_dry_run_never_clicks_submit(run, site):
    for ats in ATS:
        assert run(ats, "ok", patch=lambda ap: setattr(ap, "submit_override", False))[0] == "dry_run"
    assert site.submits == []
