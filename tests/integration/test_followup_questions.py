"""Follow-up questions on whole forms: real headless Chromium, local fake pages."""
import re

import pytest

from src.apply import GreenhouseApplier
from src.ashby import AshbyApplier
from src.discover import Job
from src.lever import LeverApplier

pytestmark = pytest.mark.usefixtures("fast")
WORKED = "Do you own any zebras?"
NAMES = "If YES to the above question, please list the zebra names below."

SEND = """<button type=submit>Submit application</button><div id=msg></div>
<script>document.querySelector('form').onsubmit = async e => { e.preventDefault();
 const q = t => [...document.querySelectorAll('.q')].find(d => d.innerText.includes(t));
 await fetch('/submit', {method:'POST', body: JSON.stringify([...document.querySelectorAll('.follow')].map(x => x.value))});
 msg.innerText = 'Application submitted. Thank you!'; }</script>"""


def select(q, opts="Yes,No", cls=""):
    n = re.sub(r"\W", "", q)[:12]
    return (f"<div class=q><label for={n}>{q}</label><select id={n} class='{cls}'><option value=''>Select...</option>"
            + "".join(f"<option>{o}</option>" for o in opts.split(",")) + "</select></div>")


def radios(q, opts="Yes,No"):
    n = re.sub(r"\W", "", q)[:12]
    return f"<fieldset class=q><legend>{q}</legend>" + "".join(
        f"<label><input type=radio name={n} value={o}> {o}</label>" for o in opts.split(",")) + "</fieldset>"


def area(q, req="", tag="textarea"):
    n = "t" + str(abs(hash(q)) % 10**8)
    end = "</textarea>" if tag == "textarea" else ""
    return f"<div class=q><label for={n}>{q}</label><{tag} id={n} class=follow {req}>{end}</div>"


def page(*parts):
    return ("<form novalidate><div><label for=first_name>First Name</label><input id=first_name name=name></div>"
            "<div><input type=file id=resume name=resume onchange='this.nextSibling.innerText=this.files[0].name'><p></p></div>" + "".join(parts) + SEND + "</form>")


@pytest.fixture
def run(cfg, llm, site):
    def _run(html, answers=(), cls=GreenhouseApplier, ats="greenhouse", reply=None):
        site.pages["/apply"] = html
        ap = cls(cfg, llm)
        for q, a in dict(answers).items():
            ap._qa.learned.save(q, a, "")
        asked = []

        def ask(q, options, company, role):
            asked.append(q)
            return reply
        ap.ask_fn = ask
        status, _ = ap.apply(Job(company="acme", job_id="1", title="Engineer", location="", url=site.url + "/apply",
                                 apply_url=site.url + "/apply", ats=ats, company_name="Acme"))
        return status, asked, (eval(site.submits[-1]) if site.submits else None)
    return _run


BOARDS = [(GreenhouseApplier, "greenhouse"), (LeverApplier, "lever"), (AshbyApplier, "ashby")]


@pytest.mark.parametrize("cls,ats", BOARDS)
@pytest.mark.parametrize("above", [select, radios])
def test_answer_no_leaves_an_optional_follow_up_blank(run, cls, ats, above):
    html = page(above(WORKED), area(NAMES)).replace("id=first_name", "id=_systemfield_name" if ats == "ashby" else "id=first_name")
    assert run(html, {WORKED: "No"}, cls, ats) == ("submitted", [], [""])


def test_answer_no_puts_na_in_a_required_follow_up(run):
    assert run(page(radios(WORKED), area(NAMES, "required")), {WORKED: "No"}) == ("submitted", [], ["N/A"])


def test_answer_yes_asks_with_both_questions_and_fills_it(run):
    status, asked, sent = run(page(radios(WORKED), area(NAMES)), {WORKED: "Yes"}, reply="Ziggy")
    assert (status, sent) == ("submitted", ["Ziggy"])
    assert len(asked) == 1 and WORKED in asked[0] and NAMES in asked[0]


def test_an_optional_one_line_follow_up_is_asked_when_it_applies(run):
    status, asked, sent = run(page(radios(WORKED), area(NAMES, tag="input type=text")), {WORKED: "Yes"}, reply="Ziggy")
    assert (status, len(asked), sent) == ("submitted", 1, ["Ziggy"])


def test_two_pairs_with_the_same_follow_up_wording(run):
    """As on the real Tax Relief Advocates form."""
    html = page(radios(WORKED), area("If yes, please explain."), radios("Do you own any lions?"),
                area("If yes, please explain. "))
    status, asked, sent = run(html, {WORKED: "No", "Do you own any lions?": "Yes"}, reply="Leo")
    assert (status, sent) == ("submitted", ["", "Leo"])
    assert len(asked) == 1 and "lions" in asked[0] and "zebras" not in asked[0]


def test_dropdown_follow_up(run):
    html = page(select(WORKED), select("If yes, how many?", "One,Two,N/A", "follow"))
    assert run(html, {WORKED: "No"})[2] == [""]
    assert run(html.replace("class='follow'", "class='follow' required"), {WORKED: "No"})[2] == ["N/A"]


def test_an_old_bare_answer_is_not_sent(run):
    assert run(page(radios(WORKED), area("If yes, please explain.")),
               {WORKED: "No", "If yes, please explain.": "F-1 STEM"})[2] == [""]


def test_unanswered_follow_up_is_held_not_submitted(run):
    status, asked, sent = run(page(radios(WORKED), area(NAMES)), {WORKED: "Yes"})
    assert (status, sent) == ("dry_run", None) and len(asked) >= 1


def test_ordinary_questions_on_the_same_form_still_work(run):
    html = page(radios(WORKED), area(NAMES), area("Favourite zebra colour?", "required"))
    assert run(html, {WORKED: "No", "Favourite zebra colour?": "Striped"})[2] == ["", "Striped"]
