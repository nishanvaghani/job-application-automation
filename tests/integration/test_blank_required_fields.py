"""A form with a required question left blank was clicked, refused by Greenhouse, and
recorded as "likely submitted" (Phamily, NetDocuments, Samsung). Local fake forms."""
import pytest
from playwright.sync_api import sync_playwright

from src.apply import GreenhouseApplier
from src.ashby import AshbyApplier
from src.discover import Job
from src.lever import LeverApplier

pytestmark = pytest.mark.usefixtures("fast")

FORM = """<p>resume.pdf</p><form id=f onsubmit="event.preventDefault()">
<div><label for=first_name>First Name</label><input id=first_name type=text></div>
<div><label for=last_name>Last Name</label><input id=last_name type=text></div>
<div><label for=email>Email</label><input id=email type=text></div>
<div><input type=file id=resume></div>%s
<button type=button onclick="go()">Submit application</button></form><div id=msg></div>
<script>async function go(){ %s
  await fetch('/submit',{method:'POST',body:document.getElementById('q')?.value||'x'});
  document.getElementById('msg').innerText='Application submitted. Thank you!'; }</script>"""
ESSAY = "Describe an AI search feature you shipped."
TEXT = f"<div><label for=q>{ESSAY} *</label><textarea id=q aria-required=true></textarea></div>"
# Never keeps what is typed, like a field the page keeps wiping.
STUCK = "<div><label for=q>Favourite tool? *</label><input id=q type=text required oninput=\"this.value=''\"></div>"
ONE_BOX = """<fieldset aria-required=true><legend>Which have you built? *</legend>
<input type=checkbox required id=c1 name=c><label for=c1>Search, RAG, None of these</label></fieldset>"""
# Refuses like Greenhouse does: marks the field, sends nothing.
REFUSE = "document.getElementById('email').setAttribute('aria-invalid','true'); return;"


@pytest.fixture
def run(cfg, llm, site):
    def _run(extra="", js="", patch=None):
        site.pages["/apply"] = FORM % (extra, js)
        llm.replies.setdefault("Favourite tool?", ("Vim", "model"))
        ap = GreenhouseApplier(cfg, llm)
        ap.SUBMIT_WAIT_S = 4
        if patch:
            patch(ap)
        _run.ap = ap
        return ap.apply(Job(company="acme", job_id="1", title="Engineer", location="",
                            url=site.url + "/apply", apply_url=site.url + "/apply", ats="greenhouse",
                            company_name="Acme"))
    return _run


@pytest.mark.parametrize("extra,name", [(STUCK, "Favourite tool?"), (ONE_BOX, "Which have you built?")])
def test_a_blank_required_question_is_held_and_named(run, site, extra, name):
    status, detail = run(extra)
    assert status == "dry_run" and name[:30] in detail
    assert site.submits == []
    assert name in [g["question"] for i in run.ap.review_queue.list() for g in i["guesses"]]


def test_always_guess_does_not_let_a_blank_through(run, site):
    status, _ = run(STUCK, patch=lambda ap: setattr(ap.skip_review, "is_skipped", lambda q: True))
    assert status == "dry_run" and site.submits == []


def test_an_answer_wiped_by_the_page_is_put_back(run, site, llm):
    llm.replies = {ESSAY: ("I shipped it", "model")}

    def patch(ap):
        real_choice = ap._fill_choice_groups

        def wipe(page, job):      # the page blanks the answer after the main fill
            if ap._followups_only is None:
                page.fill("#q", "")
            return real_choice(page, job)
        ap._fill_choice_groups = wipe
    status, detail = run(TEXT, patch=patch)
    assert status == "submitted", detail
    assert site.submits == ["I shipped it"]


def test_a_refused_form_is_an_error_not_a_submission(run, site):
    status, detail = run(js=REFUSE)
    assert status == "error" and "Email" in detail
    assert run.ap._submit_clicked is False
    assert site.submits == []


def test_a_silent_submit_is_still_never_retried(run, site):
    assert run(js="await fetch('/submit',{method:'POST',body:'x'}); return;")[0] == "submitted_unconfirmed"
    assert len(site.submits) == 1


def test_a_mark_that_was_there_before_the_click_is_not_a_refusal(run, site):
    extra = "<div><label for=z>Nickname</label><input id=z aria-invalid=true></div>"
    assert run(extra, "await fetch('/submit',{method:'POST',body:'x'}); return;")[0] == "submitted_unconfirmed"


@pytest.fixture
def page():
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b.new_page()
        b.close()


def test_what_counts_as_blank(page, cfg, llm):
    page.set_content("""<form><input id=first_name required value=A aria-label="First Name">
      <div class=select__control><div class=select__placeholder>Select...</div><input aria-required=true aria-label="Empty list"></div><input required tabindex=-1 aria-hidden=true>
      <div class=select__control><div class=select__single-value>Yes</div><input aria-required=true aria-label="Full list"></div>
      <fieldset aria-required=true><legend>Radio *</legend><input type=radio name=r required><input type=radio name=r required checked></fieldset>
      <input required disabled aria-label="Greyed out"><input required style="display:none" aria-label="Hidden">
      <input type=file required></form>
      <form><input required aria-label="Newsletter email"></form>""")
    assert [b["question"] for b in GreenhouseApplier(cfg, llm)._blank_required(page)] == ["Empty list"]


JOB = Job(company="acme", job_id="1", title="Engineer", location="", url="", company_name="Acme")
ROW = """<div class=employment-form><button type=button aria-label="Remove employment" onclick="this.parentNode.remove()">x</button>
<label for=company-name-%d>Company name</label><input id=company-name-%d type=text required value="%s"></div>"""


@pytest.mark.parametrize("rows,left", [(3, 2), (4, 2), (2, 2)])
def test_extra_employment_rows_are_removed(page, cfg, llm, rows, left):
    cfg.profile["resume"] = {"experience": [{"company": "One"}, {"company": "Two"}]}
    page.set_content("".join(ROW % (i, i, "") for i in range(rows)))
    GreenhouseApplier(cfg, llm)._fill_work_history(page, JOB)
    assert page.locator("[id^=company-name-]").evaluate_all("e => e.map(x => x.value)") == ["One", "Two"][:left]


def test_no_resume_jobs_means_no_rows_are_removed(page, cfg, llm):
    cfg.profile["resume"] = {}
    page.set_content(ROW % (0, 0, ""))
    GreenhouseApplier(cfg, llm)._fill_work_history(page, JOB)
    assert page.locator("#company-name-0").count() == 1


@pytest.mark.parametrize("cls,fill", [(GreenhouseApplier, "_fill_fields"), (LeverApplier, "_fill_lever"),
                                      (AshbyApplier, "_fill_ashby")])
def test_questions_that_mention_search_are_answered_but_search_boxes_are_not(page, cfg, llm, cls, fill):
    asked = "Have you run Elasticsearch or search systems at scale?"
    llm.replies = {ESSAY: ("I shipped it", "model"), asked: ("Yes", "model")}
    page.set_content(f"""<div><label for=a>{ESSAY}</label><textarea id=a required></textarea></div>
      <div><label for=b>{asked}</label><input id=b type=text required></div>
      <div><label for=c>Search jobs</label><input id=c type=text></div>
      <div><label for=d>Find a role</label><input id=d type=text name=job_search></div>""")
    getattr(cls(cfg, llm), fill)(page, JOB)
    assert [page.input_value("#" + i) for i in "abcd"] == ["I shipped it", "Yes", "", ""]


def test_the_phamily_onsite_question_is_answered(page, cfg, llm):
    q = "Can you work on-site 5 days per week in Chicago?"
    page.set_content(f"<div><label for=a>{q}*</label><input id=a aria-required=true type=text maxlength=255></div>")
    GreenhouseApplier(cfg, llm)._fill_fields(page, JOB)
    assert page.input_value("#a") == "Yes"


SKIPPED = ["Please share examples of relevant code, research, or systems you have built.",
           "Describe your personal contribution, the search methods involved, and how you validated the results."]


def test_questions_with_the_letters_search_reach_the_dashboard_when_unknown(page, cfg, llm):
    """"re-search" and "search methods" made these look like a job-search box: they were
    left blank and never asked."""
    page.set_content("".join(f"<div><label for=q{i}>{q} *</label><textarea id=q{i} required></textarea></div>"
                             for i, q in enumerate(SKIPPED)))
    ap, asked = GreenhouseApplier(cfg, llm), []
    ap.ask_fn = lambda question, *a, **k: asked.append(question) or f"answer {len(asked)}"
    ap._fill_fields(page, JOB)
    assert asked == SKIPPED
    assert [page.input_value(f"#q{i}") for i in (0, 1)] == ["answer 1", "answer 2"]
