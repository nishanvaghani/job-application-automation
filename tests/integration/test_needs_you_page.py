"""One "Needs You" page in place of Blockers and Needs Review: answer once, then the
application waits under "Ready to send" until you click."""
import threading
import time

import pytest
from playwright.sync_api import sync_playwright

from src.apply import GreenhouseApplier
from src.discover import Job
from src.question_answerer import MultiOptions

Q, OPTS = "What is your highest level of education?", ["BS/BA", "MS/MA", "PhD"]


def job(n="1", **k):
    return Job(company="acme", job_id=n, title=k.pop("title", "Engineer"), location="", company_name="Acme",
               url=f"https://boards.greenhouse.io/acme/jobs/{n}", **k)


def hold(dash, n="1", q=Q, options=OPTS, company="Acme"):
    dash.engine.review_q.add(company=company, role="Engineer", url=job(n).url, ats="greenhouse", shot="", guesses=[
        {"question": q, "note": f"{q} (guessed 'PhD')", "learnable": True, "options": options, "multi": False}])


def get(dash):
    return dash.call("/api/needs-you")[1]


def counts(dash, want):
    """The count may lag one refresh behind; it must get there."""
    for _ in range(60):
        s = dash.call("/api/status")[1]
        if (s["questions"], s["ready"]) == want:
            return True
        time.sleep(.05)
    return False


def post(dash, **body):
    return dash.call("/api/needs-you", body)[1]


@pytest.fixture
def queued(dash, monkeypatch):
    """What was sent, without looking the job up on the internet."""
    from src import main
    monkeypatch.setattr(main, "single_job_from_url", lambda url, *a: job(url.rsplit("/", 1)[-1]))
    return lambda: [(v["url"], v["submit_mode"]) for v in dash.engine.waiting()]


@pytest.fixture
def ui(dash):
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page()
        page.set_default_timeout(5000)
        page.on("dialog", lambda d: d.accept())
        page.goto(f"http://127.0.0.1:{dash.port}/")
        yield page
        b.close()


def test_answer_then_send(dash, queued):
    hold(dash)
    dash.engine.learned.save(Q, "Diploma in design")
    dash.engine.learned._data[0]["ts"] = "2020-01-01T00:00:00+00:00"
    dash.engine.learned._write()
    card, = get(dash)["questions"]
    assert card["saved"] == "Diploma in design" and card["fits"] is False
    assert post(dash, id=card["id"], action="answer", answer="MS/MA")["answer"] == "MS/MA"
    d = get(dash)
    assert d["questions"] == [] and d["ready"][0]["answers"][0]["answer"] == "MS/MA" and queued() == []
    assert dash.engine.learned.get(Q) == "Diploma in design"
    assert post(dash, id=d["ready"][0]["id"], action="send")["ok"]
    assert queued() == [(job().url, "submit")] and get(dash)["ready"] == []


def test_a_refused_answer_says_why_and_changes_nothing(dash):
    hold(dash)
    out = post(dash, id=get(dash)["questions"][0]["id"], action="answer", answer="Diploma")
    assert out["ok"] is False and "choices" in out["error"] and len(get(dash)["questions"]) == 1


def test_always_guess_and_undo(dash):
    hold(dash)
    assert post(dash, id=get(dash)["questions"][0]["id"], action="guess")["ok"]
    d = get(dash)
    assert d["questions"] == [] and len(d["ready"]) == 1 and len(d["always"]) == 1
    assert post(dash, key=d["always"][0], action="unguess")["ok"]
    assert len(get(dash)["questions"]) == 1


def test_skip_and_dismiss(dash):
    dash.engine.pending_q.add("Favourite tool?")
    hold(dash)
    a, b = sorted(get(dash)["questions"], key=lambda c: c["question"])
    assert post(dash, id=a["id"], action="skip")["ok"] and dash.engine.pending_q.list() == []
    assert post(dash, id=b["apps"][0]["id"], action="dismiss")["ok"]
    d = get(dash)
    assert (d["questions"], d["ready"], d["always"]) == ([], [], [])


@pytest.mark.parametrize("action", ["answer", "guess", "skip", "send", "dismiss", "unguess", "nonsense", ""])
def test_unknown_ids_change_nothing(dash, action):
    hold(dash)
    assert post(dash, id="nope", key="nope", action=action, answer="x")["ok"] is False
    assert len(get(dash)["questions"]) == 1 and dash.engine.learned.all() == []


def test_counts_in_status_match_the_page(dash):
    hold(dash, "1")
    hold(dash, "2")
    dash.engine.pending_q.add(Q, OPTS, "Acme")
    assert counts(dash, (1, 0))
    post(dash, id=get(dash)["questions"][0]["id"], action="answer", answer="PhD")
    assert counts(dash, (0, 2))


def test_the_status_refresh_never_waits_for_the_page_to_be_worked_out(dash, monkeypatch):
    from src import dashboard
    hold(dash)
    assert counts(dash, (1, 0))
    real, go = dashboard.build_needs, threading.Event()
    monkeypatch.setattr(dashboard, "build_needs", lambda *a: go.wait(20) and real(*a))
    hold(dash, "2", "Favourite tool?", [])
    t = time.time()
    s = [dash.call("/api/status")[1] for _ in range(3)]
    assert time.time() - t < 5 and [x["questions"] for x in s] == [1, 1, 1]
    go.set()
    assert counts(dash, (2, 0))


@pytest.mark.parametrize("status,shown", [("submitted", 0), ("submitted_unconfirmed", 0), ("dry_run", 1)])
def test_a_job_that_was_sent_leaves_the_page(dash, status, shown):
    hold(dash)
    dash.engine._tracker.record(job(), status)
    assert len(get(dash)["questions"]) == shown


def test_two_people_clicking_send_queue_it_once(dash, queued):
    hold(dash)
    post(dash, id=get(dash)["questions"][0]["id"], action="answer", answer="PhD")
    ident, out = get(dash)["ready"][0]["id"], []
    ts = [threading.Thread(target=lambda: out.append(post(dash, id=ident, action="send"))) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(queued()) == 1 and any(o["ok"] for o in out)


def test_it_stays_when_the_job_can_no_longer_be_opened(dash, monkeypatch):
    from src import main
    monkeypatch.setattr(main, "single_job_from_url", lambda *a: None)
    hold(dash)
    out = post(dash, id=dash.engine.review_q.list()[0]["id"], action="send")
    assert out["ok"] is False and out["error"] and len(dash.engine.review_q.list()) == 1


def test_form_picks_can_be_seen_changed_and_deleted_under_saved_answers(dash):
    hold(dash)
    post(dash, id=get(dash)["questions"][0]["id"], action="answer", answer="MS/MA")
    pick = lambda: [i for i in dash.call("/api/learned")[1]["items"] if i["source"] == "choice"]  # noqa: E731
    edit = lambda **b: dash.call("/api/learned", {"match": pick()[0]["match"], **b})[1]  # noqa: E731
    assert pick()[0]["answer"] == "MS/MA"
    assert edit(action="edit", answer="Diploma")["ok"] is False and edit(action="edit", answer="PhD")["ok"]
    assert dash.engine.brain.choices.get(Q, OPTS) == "PhD" and edit(action="delete")["ok"] and pick() == []


def test_the_page_from_question_to_sent_by_hand(dash, ui, queued):
    post(dash, action="auto", on=False)
    hold(dash)
    dash.engine.learned.save(Q, "Diploma in design")
    dash.engine.learned._data[0]["ts"] = "2020-01-01T00:00:00+00:00"
    dash.engine.learned._write()
    ui.evaluate("showView('needs')")
    ui.wait_for_selector("#needsList .chip")
    assert "Diploma in design" in ui.inner_text("#needsList")
    ui.click("#needsList .chip >> nth=1")
    ui.wait_for_function("document.querySelector('#needstabs').innerText.includes('Ready to send (1)')")
    ui.click("#needstabs [data-t=ready]")
    ui.wait_for_selector("#readyList .btn-primary")
    assert "MS/MA" in ui.inner_text("#readyList") and queued() == []
    ui.click("#readyList .btn-primary")
    ui.wait_for_function("!document.querySelector('#readyList .btn-primary')")
    assert queued() == [(job().url, "submit")]


@pytest.mark.parametrize("old", ["blockers", "review"])
def test_a_browser_that_remembers_an_old_page_opens_the_new_one(ui, old):
    ui.evaluate("v=>localStorage.setItem('view',v)", old)
    ui.reload()
    assert ui.locator("#view-needs.active").count() == 1


def test_typing_is_not_lost_when_the_page_refreshes_itself(dash, ui):
    dash.engine.pending_q.add("Favourite tool?")
    ui.evaluate("showView('needs')")
    ui.fill("#need-0", "half an ans")
    ui.evaluate("poll()")
    ui.wait_for_timeout(500)
    assert ui.input_value("#need-0") == "half an ans"


def test_filter(dash, ui):
    dash.engine.pending_q.add("Favourite tool?")
    dash.engine.pending_q.add("Favourite language?")
    ui.evaluate("showView('needs')")
    ui.wait_for_selector("#need-1")
    ui.fill("#needsq", "language")
    assert ui.locator(".need:visible").count() == 1


FORM = """<fieldset><legend>{q} *</legend>""" + "".join(
    f"<div><input type=checkbox name=c id=c{i}><label for=c{i}>{o}</label></div>" for i, o in enumerate(OPTS)) + "</fieldset>"


def test_the_bot_ticks_the_pick_you_made_on_the_page(dash, ui, cfg, llm):
    dash.engine.learned.save(Q, "Master's Degree")
    dash.engine.brain.choices.save(Q, MultiOptions(OPTS), "MS/MA")
    ui.set_content(FORM.format(q=Q))
    ap = GreenhouseApplier(cfg, llm)
    ap._fill_checkbox_groups(ui, job())
    assert ui.locator("input:checked").evaluate_all("e=>e.map(x=>x.nextSibling.innerText)") == ["MS/MA"]
    assert ap._uncertain == []
