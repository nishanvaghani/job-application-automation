"""Serious "Yes" answers and follow-up cards, from a real form to the Needs You page."""
import json

import pytest
from playwright.sync_api import sync_playwright

from src.apply import GreenhouseApplier
from src.ashby import AshbyApplier
from src.discover import Job
from src.lever import LeverApplier
from tests.integration.test_followup_questions import NAMES, WORKED, area, page, radios, select

pytestmark = pytest.mark.usefixtures("fast")
REL = "Are you related to any person currently employed at Acme?"
CRIME = "Have you ever been convicted of a felony?"
BOARDS = [(GreenhouseApplier, "greenhouse"), (LeverApplier, "lever"), (AshbyApplier, "ashby")]


@pytest.fixture
def apply(cfg, llm, site):
    def _run(html, company="Acme", cls=GreenhouseApplier, ats="greenhouse"):
        site.pages["/apply"] = html
        ap = cls(cfg, llm)
        n = len(site.submits)
        url = f"{site.url}/apply?{company}"
        status, _ = ap.apply(Job(company=company.lower(), job_id=company, title="Engineer", location="", url=url,
                                 apply_url=url, ats=ats, company_name=company))
        return status, len(site.submits) - n
    return _run


@pytest.mark.parametrize("cls,ats", BOARDS)
@pytest.mark.parametrize("field", [radios, select])
def test_a_serious_yes_is_held_until_confirmed_for_that_company(cfg, dash, apply, cls, ats, field):
    e = dash.engine
    e.learned.save(CRIME, "Yes")
    e.skip_review.add(CRIME)                        # "Always guess this" can't release it
    html = page(field(CRIME))
    assert apply(html, cls=cls, ats=ats) == ("dry_run", 0)
    card, = dash.call("/api/needs-you")[1]["questions"]
    assert card["confirm"] and card["question"] == CRIME and card["company"] == "Acme"
    assert dash.call("/api/needs-you", {"id": card["id"], "action": "guess"})[1]["ok"] is False
    assert dash.call("/api/needs-you", {"id": card["id"], "action": "answer", "answer": "Yes"})[1]["only"] == "Acme"
    assert apply(html, cls=cls, ats=ats) == ("submitted", 1)
    assert apply(html, "Newco", cls, ats) == ("dry_run", 0)
    e.learned.save(CRIME, "No")
    assert apply(html, "Newco", cls, ats) == ("submitted", 1)


def test_family_goes_out_as_no_despite_a_saved_yes(cfg, dash, apply, site):
    cfg.profile["common_answers"]["conflict_relationship"] = "No"
    dash.engine.learned.save(REL, "Yes", "Acme")
    html = page(select(REL, cls="follow"))
    assert apply(html) == ("submitted", 1) and json.loads(site.submits[-1]) == ["No"]


@pytest.mark.parametrize("label", ["I certify that I have never been convicted of a felony.",
                                   "I certify that I have ne\u200bver been con\u200bvicted of a fel\u200bony."])
def test_a_reversed_statement_goes_out_as_yes(cfg, apply, site, label):
    cfg.profile["common_answers"]["criminal_history"] = "No"
    assert apply(page(select(label, cls="follow"))) == ("submitted", 1) and json.loads(site.submits[-1]) == ["Yes"]


@pytest.mark.parametrize("cls,ats", BOARDS)
def test_the_card_shows_the_question_above_and_its_answer(dash, apply, cls, ats):
    dash.engine.learned.save(WORKED, "Yes")
    assert apply(page(radios(WORKED), area(NAMES)), cls=cls, ats=ats)[0] == "dry_run"
    c, = dash.call("/api/needs-you")[1]["questions"]
    assert (c["above"], c["above_answer"], c["ask"], c["lost"]) == (WORKED, "Yes", NAMES, False)
    assert dash.call("/api/needs-you", {"id": c["id"], "action": "answer", "answer": "Ziggy"})[1]["ok"]
    assert apply(page(radios(WORKED), area(NAMES)), cls=cls, ats=ats) == ("submitted", 1)


def test_a_follow_up_left_blank_also_keeps_its_question(dash, apply):
    dash.engine.learned.save(WORKED, "Yes")
    wipe = "<script>setInterval(()=>document.querySelectorAll('.follow').forEach(e=>e.value=''),1)</script>"
    dash.engine.learned.save(f"{WORKED} (answered: Yes) → {NAMES}", "Ziggy")
    assert apply(page(radios(WORKED), area(NAMES, "required")) + wipe)[0] == "dry_run"
    c, = dash.call("/api/needs-you")[1]["questions"]
    assert c["above"] == WORKED and c["blank"]


def test_two_blank_follow_ups_with_the_same_words_are_not_mixed_up(dash, apply):
    q2 = "Do you own any lions?"
    for q in (WORKED, q2):
        dash.engine.learned.save(q, "Yes")
        dash.engine.learned.save(f"{q} (answered: Yes) → If yes, please explain.", "Ziggy")
    wipe = "<script>setInterval(()=>document.querySelectorAll('.follow').forEach(e=>e.value=''),1)</script>"
    html = page(radios(WORKED), area("If yes, please explain.", "required"), radios(q2), area("If yes, please explain. ", "required"))
    assert apply(html + wipe)[0] == "dry_run"
    assert all(c["lost"] for c in dash.call("/api/needs-you")[1]["questions"])


@pytest.fixture
def ui(dash):
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.set_default_timeout(5000)
        pg.on("dialog", lambda d: d.accept())
        pg.goto(f"http://127.0.0.1:{dash.port}/")
        yield pg
        b.close()


def hold(dash, company, q, note="", options=("Yes", "No")):
    dash.engine.review_q.add(company=company, role="Engineer", url=f"https://boards.greenhouse.io/x/jobs/{abs(hash((company, q)))}",
                             ats="greenhouse", shot="", guesses=[
        {"question": q, "note": note or q, "learnable": True, "options": list(options), "multi": False}])


def test_the_page_shows_above_lost_and_serious_cards(dash, ui):
    from src.serious import NEEDS_OK
    evil = "<img src=x onerror=window.hacked=1>"
    hold(dash, "Riot Games", f"Worked for Tencent? {evil} (answered: Yes{evil}) → If yes, which year?", options=())
    hold(dash, "Old Co", "If yes, which month?", options=())
    hold(dash, "Acme", CRIME, f"{CRIME} (would answer 'Yes' {NEEDS_OK})")
    ui.evaluate("showView('needs')")
    ui.wait_for_selector("#needsList .need >> nth=2")
    text = {c: ui.locator("#needsList .need", has_text=c).inner_text() for c in ("Riot Games", "Old Co", "Acme")}
    assert "Worked for Tencent?" in text["Riot Games"] and "Yes" in text["Riot Games"] and "→" not in text["Riot Games"]
    assert "Original question not saved" in text["Old Co"]
    assert "Acme only" in text["Acme"] and "Always guess" not in text["Acme"]
    assert ui.evaluate("window.hacked") is None
    ui.locator("#needsList .need", has_text="Acme").locator(".chip", has_text="Yes").click()
    ui.wait_for_selector(".toast >> text=Acme only")
    item, = [i for i in dash.call("/api/learned")[1]["items"] if i["source"] == "confirmed"]
    assert item["answer"] == "Yes" and item["company"] == "Acme"
    ui.evaluate("showView('answers')")
    ui.wait_for_selector("#learnedb >> text=Acme only")
    assert dash.call("/api/learned", {"match": item["match"], "action": "delete"})[1]["ok"]
    assert dash.engine.brain.confirmed.all() == []
