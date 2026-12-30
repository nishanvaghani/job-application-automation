"""Tick-box questions take several answers: the dashboard must let you pick them all
(whatever the wording), and the bot must tick them all. Seen on Cognitiv's form."""
import threading
import time

import pytest
from playwright.sync_api import sync_playwright

from src.apply import GreenhouseApplier
from src.discover import Job
from src.pending import PendingQuestions
from src.question_answerer import MultiOptions, split_choices

Q = "Which of these have you used hands-on (internship, research or project, not just a class)?"
OPTS = ["Spark", "Flink", "Kafka", "Airflow", "SQL at scale", "None"]
JOB = Job(company="acme", job_id="1", title="Engineer", location="", url="", company_name="Acme")


@pytest.mark.parametrize("raw,options,want", [
    ("Kafka, SQL at scale", OPTS, ["Kafka", "SQL at scale"]),
    ("kafka; airflow and spark", OPTS, ["Spark", "Kafka", "Airflow"]),
    ("Kafka", OPTS, ["Kafka"]),
    ("JavaScript, Java", ["Java", "JavaScript", "C"], ["Java", "JavaScript"]),
    ("Search, RAG, Agents", ["Search, RAG", "Agents", "RAG"], ["Search, RAG", "Agents"]),
    ("I used Kafka once", OPTS, []),
    ("Kafka, Cobol", OPTS, []),
    ("", OPTS, []),
])
def test_split_choices(raw, options, want):
    assert split_choices(raw, options) == want


@pytest.fixture
def page():
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b.new_page(viewport={"width": 1300, "height": 900})
        b.close()


def boxes(q=Q):
    return f"<fieldset><legend>{q} *</legend>" + "".join(
        f"<div><input type=checkbox name=c id=c{i}><label for=c{i}>{o}</label></div>"
        for i, o in enumerate(OPTS)) + "</fieldset>"


def ticked(page):
    return page.locator("input:checked").evaluate_all("e => e.map(x => x.nextSibling.innerText)")


def test_every_picked_box_is_ticked_and_remembered(page, cfg, llm):
    page.set_content(boxes())
    ap, seen = GreenhouseApplier(cfg, llm), []
    ap.ask_fn = lambda q, options, *a: seen.append(options) or "Kafka, SQL at scale"
    ap._fill_checkbox_groups(page, JOB)
    assert isinstance(seen[0], MultiOptions)
    assert ticked(page) == ["Kafka", "SQL at scale"]
    page.set_content(boxes())
    GreenhouseApplier(cfg, llm)._fill_checkbox_groups(page, JOB)     # from the saved answer
    assert ticked(page) == ["Kafka", "SQL at scale"]


def test_nobody_answered_is_flagged_as_a_several_answers_question(page, cfg, llm):
    page.set_content(boxes())
    ap = GreenhouseApplier(cfg, llm)
    ap._fill_checkbox_groups(page, JOB)
    assert ap._uncertain[0]["multi"] is True
    assert PendingQuestions(cfg.root / "config" / "pending_questions.json").list()[0]["multi"] is True


MULTI_DROPDOWN = """<div><label id=l>Which tools? *</label><div class=select__control id=ctl>
<div class="select__value-container select__value-container--is-multi"><span class=select__placeholder>Select...</span></div>
<input role=combobox aria-labelledby=l id=x></div></div><div id=m></div><script>
const all=['Spark','Kafka','Airflow'],got=[];ctl.onclick=()=>{m.innerHTML='<div class=select__menu></div>';
all.filter(o=>!got.includes(o)).forEach(o=>{const d=document.createElement('div');d.className='select__option';d.innerText=o;
d.onclick=()=>{got.push(o);document.querySelector('.select__value-container').innerText=got.join('|');m.innerHTML='';};
m.firstChild.append(d);});};</script>"""


@pytest.mark.usefixtures("fast")
def test_a_dropdown_that_takes_several_gets_them_all(page, cfg, llm):
    page.set_content(MULTI_DROPDOWN)
    ap = GreenhouseApplier(cfg, llm)
    ap._react_label = lambda ctrl: "Which tools?"
    ap.ask_fn = lambda *a: "Kafka, Airflow"
    ap._fill_react_selects(page, JOB)
    assert page.inner_text(".select__value-container") == "Kafka|Airflow"


def ask(dash, options, q=Q):
    out = []
    t = threading.Thread(target=lambda: out.append(dash.engine.web_ask(q, options, "Acme", "Engineer")), daemon=True)
    t.start()
    while not dash.engine.pending:
        time.sleep(.01)
    return t, out


def test_dashboard_lets_you_pick_several_then_save(page, dash):
    t, out = ask(dash, MultiOptions(OPTS))
    page.goto(f"http://127.0.0.1:{dash.port}/")
    chips = page.locator("#askopts .chip")
    chips.nth(2).wait_for()
    chips.nth(2).click()
    page.evaluate("poll()")                  # the page refreshes itself every few seconds
    page.wait_for_timeout(600)
    chips.nth(4).click()
    assert out == [] and page.locator("#askopts .chip.on").count() == 2
    page.evaluate("sendAnswer()")
    t.join(5)
    assert out == ["Kafka, SQL at scale"]


def test_dashboard_single_choice_still_saves_on_one_click(page, dash):
    t, out = ask(dash, ["Yes", "No"], "Ready?")
    page.goto(f"http://127.0.0.1:{dash.port}/")
    page.locator("#askopts .chip").first.click()
    t.join(5)
    assert out == ["Yes"]


def test_needs_you_lets_you_pick_several(page, dash, cfg):
    dash.engine.pending_q.add(Q, MultiOptions(OPTS), "Acme", "Engineer", "select")
    page.goto(f"http://127.0.0.1:{dash.port}/")
    page.evaluate("showView('needs')")
    chips = page.locator("#needsList .chip")
    chips.nth(2).click()
    chips.nth(4).click()
    assert page.input_value("#need-0") == "Kafka, SQL at scale"
    page.click("#needsList .btn-primary")
    page.wait_for_function("!document.querySelector('#need-0')")
    assert dash.engine.learned.get(Q) == "Kafka, SQL at scale"
