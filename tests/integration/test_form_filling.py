"""Findings 4, 5, 8 and 16 in a real browser against local fake forms."""
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from src.apply import GreenhouseApplier
from src.ashby import AshbyApplier
from src.discover import Job

pytestmark = pytest.mark.usefixtures("fast")
JOB = Job(company="acme", job_id="1", title="Engineer", location="", url="", company_name="Acme")
CONTENT_JS = (Path(__file__).parents[2] / "extension" / "content.js").read_text()


@pytest.fixture
def page():
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b.new_page()
        b.close()


def test_greenhouse_text_boxes_use_skill_years(page, cfg, llm):
    page.set_content("""<div><label for=a>Years of experience with Python *</label><input id=a type=text required></div>
      <div><label for=b>Years of experience with Go *</label><input id=b type=text required></div>""")
    GreenhouseApplier(cfg, llm)._fill_fields(page, JOB)
    assert (page.input_value("#a"), page.input_value("#b")) == ("2", "0")


def test_radio_male_is_not_female(page, cfg, llm):
    page.set_content("""<fieldset><legend>Gender</legend>
      <label><input type=radio name=g value=f>Female</label>
      <label><input type=radio name=g value=m>Male</label></fieldset>""")
    ap = GreenhouseApplier(cfg, llm)
    ap._resolve = lambda *a: "male"
    ap._fill_choice_groups(page, JOB)
    assert page.is_checked("[value=m]") and not page.is_checked("[value=f]")


def test_ashby_text_questions_that_mention_location_are_really_answered(page, cfg, llm):
    q = "What is your salary expectation based on your location?"
    essay = "Tell us how you work from home"
    llm.replies = {q: ("Open", "model"), essay: ("I use async docs", "model")}
    page.set_content(f"""<div><label for=a>{q}</label><input id=a type=text required></div>
      <div><label for=b>{essay}</label><textarea id=b></textarea></div>
      <div><label for=c>Where are you based?</label><input id=c type=text required></div>""")
    AshbyApplier(cfg, llm)._fill_ashby(page, JOB)
    assert page.input_value("#b") == "I use async docs"
    assert page.input_value("#a") not in ("", "Dallas, TX", "Dallas")
    assert page.input_value("#c") == "Dallas, TX"


COMBO = """<div><label for=l>Location</label><input id=l role=combobox placeholder="Start typing..."
  oninput="document.getElementById('o').hidden = !(%s)"></div>
  <div id=o role=option hidden onclick="document.getElementById('l').value='Dallas, Texas, USA';this.hidden=true">Dallas</div>"""


def test_ashby_location_combobox_still_picks_a_suggestion(page, cfg, llm):
    page.set_content(COMBO % "this.value")
    ap = AshbyApplier(cfg, llm)
    ap._fill_ashby(page, JOB)
    assert page.input_value("#l") == "Dallas, Texas, USA" and ap._uncertain == []


def test_ashby_combobox_that_offers_nothing_is_flagged(page, cfg, llm):
    page.set_content(COMBO % "false")
    ap = AshbyApplier(cfg, llm)
    ap._fill_ashby(page, JOB)
    assert page.input_value("#l") == "Dallas, TX"
    assert [u["question"] for u in ap._uncertain] == ["Location"]


def test_ashby_other_combobox_is_not_given_the_city(page, cfg, llm):
    page.set_content("""<div><label for=l>Preferred programming language</label>
      <input id=l role=combobox required></div>""")
    llm.default = ("Java", "model")
    AshbyApplier(cfg, llm)._fill_ashby(page, JOB)
    assert page.input_value("#l") == "Java"


# ------------------------------------------------------------ Chrome extension
def run_extension(page, body, answers):
    page.set_content(body)
    page.evaluate("""answers => { window.sent = [];
      window.chrome = {runtime: {onMessage: {addListener: f => window.listener = f},
        sendMessage: async m => { window.sent.push(m);
          return {results: (m.fields || []).map(f => ({answer: answers[f.question] || '', confidence: 'confident'}))}; }}} }""",
                  answers)
    page.evaluate(CONTENT_JS)
    page.evaluate("() => new Promise(r => window.listener({type: 'FILL', company: 'Acme'}, null, r))")
    return [f["question"] for m in page.evaluate("window.sent") if m["type"] == "ANSWER_BATCH" for f in m["fields"]]


RADIOS = """<label><input type=radio name=s value=y>Yes</label><label><input type=radio name=s value=n>No</label>"""
RADIOS_FOR = """<div><input type=radio name=s id=y value=y><label for=y>Yes</label></div>
  <div><input type=radio name=s id=n value=n><label for=n>No</label></div>"""
Q = "Do you need sponsorship?"


@pytest.mark.parametrize("html", [
    f"<div role=radiogroup aria-label='{Q}'>{RADIOS}</div>",
    f"<p id=q>{Q}</p><div role=radiogroup aria-labelledby=q>{RADIOS}</div>",
    f"<div><div>{Q}</div><div>{RADIOS}</div></div>",
    f"<div><div>{Q}</div><div>{RADIOS_FOR}</div></div>",
    f"<div><p>{Q}</p>{RADIOS}</div>",
    f"<div>{Q} {RADIOS}</div>",
    f"<fieldset><legend>{Q}</legend>{RADIOS}</fieldset>",
    f"<fieldset><div>{Q}</div>{RADIOS_FOR}</fieldset>",
    f"<div><label>{Q}</label><div>{RADIOS_FOR}</div></div>",
])
def test_extension_reads_the_question_not_the_first_option(page, html):
    before = "<div>Unrelated earlier text</div>"
    assert run_extension(page, before + html, {Q: "No"}) == [Q]
    assert page.is_checked("[value=n]")
