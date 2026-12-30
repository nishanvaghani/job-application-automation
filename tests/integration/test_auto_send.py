"""Answering an application's LAST open question sends it, after a few seconds to undo."""
import threading
import time

import pytest

from tests.integration.test_needs_you_page import get, hold, job, post, queued, ui  # noqa: F401 — fixtures

A, B, C = "Favourite tool?", "Favourite colour?", "Favourite food?"


@pytest.fixture(autouse=True)
def quick(dash):
    dash.engine.auto.delay = .4


def app(dash, n, *questions, company="Acme"):
    dash.engine.review_q.add(company=company, role=f"Role {n}", url=job(n).url, ats="greenhouse", shot="", guesses=[
        {"question": q, "note": q, "learnable": True, "options": [], "multi": False} for q in questions])


def answer(dash, q, text="x"):
    card = next(c for c in get(dash)["questions"] if c["question"] == q)
    return post(dash, id=card["id"], action="answer", answer=text)


def sent(queued, want, wait=3):  # noqa: F811
    end = time.time() + wait
    while time.time() < end and len(queued()) < want:
        time.sleep(.03)
    return sorted(u.rsplit("/", 1)[-1] for u, _ in queued())


def test_nothing_is_sent_until_the_last_question_is_answered(dash, queued):  # noqa: F811
    app(dash, "1", A, B, C)
    for q, n in ((A, 2), (B, 1)):
        out = answer(dash, q)
        assert out["left"] == [{"company": "Acme", "n": n}] and out["sending"] == []
    time.sleep(.7)
    assert queued() == [] and get(dash)["sending"] == {}
    out = answer(dash, C)
    assert out["left"] == [] and [s["company"] for s in out["sending"]] == ["Acme"]
    assert queued() == [] and len(get(dash)["sending"]) == 1            # time to undo
    assert sent(queued, 1) == ["1"] and queued()[0][1] == "submit"
    assert dash.engine.review_q.list() == []


def test_one_answer_sends_only_the_applications_it_completes(dash, queued):  # noqa: F811
    app(dash, "1", A)
    app(dash, "2", A, B)
    app(dash, "3", A)
    out = answer(dash, A)
    assert len(out["sending"]) == 2 and out["left"] == [{"company": "Acme", "n": 1}]
    assert sent(queued, 2) == ["1", "3"]
    time.sleep(.3)
    assert len(queued()) == 2
    answer(dash, B)
    assert sent(queued, 3) == ["1", "2", "3"]


def test_undo_keeps_it_and_a_later_answer_does_not_send_it(dash, queued):  # noqa: F811
    app(dash, "1", A)
    app(dash, "2", B)
    ident = answer(dash, A)["sending"][0]["id"]
    assert post(dash, action="undo", keys=[ident])["ok"]
    assert post(dash, action="undo", keys=[ident])["ok"] is False
    answer(dash, B)
    assert sent(queued, 1) == ["2"]
    time.sleep(.5)
    assert len(queued()) == 1 and [r["id"] for r in get(dash)["ready"]] == [ident]


def test_an_answer_taken_back_during_the_wait_stops_it(dash, queued):  # noqa: F811
    app(dash, "1", A)
    answer(dash, A)
    dash.engine.learned.delete(dash.engine.learned.all()[0]["match"])
    time.sleep(.8)
    assert queued() == [] and len(get(dash)["questions"]) == 1


def test_switch_off_stops_waiting_ones_and_is_remembered(dash, cfg, queued):  # noqa: F811
    from src.auto_send import AutoSend
    app(dash, "1", A)
    app(dash, "2", B)
    assert get(dash)["auto_send"] is True
    answer(dash, A)
    assert post(dash, action="auto", on=False)["ok"] and get(dash)["auto_send"] is False
    assert answer(dash, B)["sending"] == []
    time.sleep(.7)
    assert queued() == [] and len(get(dash)["ready"]) == 2
    assert AutoSend(cfg.root / "config" / "auto_send.json", None, None).on is False


@pytest.mark.parametrize("bad", ["{", "[]", '{"on": "yes"}', '{"on": 0}'])
def test_a_damaged_switch_means_off(dash, queued, bad):  # noqa: F811
    dash.engine.auto.path.write_text(bad)
    app(dash, "1", A)
    assert answer(dash, A)["sending"] == [] and get(dash)["auto_send"] is False


def test_always_guess_waits_for_your_click_and_send_all_sends_what_you_saw(dash, queued):  # noqa: F811
    for n, q in (("1", A), ("2", B), ("3", C)):
        app(dash, n, q)
    for c in get(dash)["questions"][:2]:
        post(dash, id=c["id"], action="guess")
    time.sleep(.6)
    ready = [r["id"] for r in get(dash)["ready"]]
    assert queued() == [] and len(ready) == 2
    still_open = get(dash)["questions"][0]["apps"][0]["id"]
    assert post(dash, action="send_all", keys=ready + [still_open, "nope"])["n"] == 2
    sent(queued, 2)
    time.sleep(.2)
    assert len(queued()) == 2 and len(get(dash)["questions"]) == 1


def test_a_job_that_can_not_be_opened_stays_with_a_reason(dash, monkeypatch):
    from src import main
    monkeypatch.setattr(main, "single_job_from_url", lambda *a: None)
    app(dash, "1", A)
    answer(dash, A)
    end = time.time() + 3
    while time.time() < end and not get(dash)["send_notes"]:
        time.sleep(.05)
    d = get(dash)
    assert "couldn't be opened" in d["send_notes"][d["ready"][0]["id"]] and d["sending"] == {}


def test_many_clicks_at_once_send_it_once(dash, queued, monkeypatch):  # noqa: F811
    puts = []
    real = dash.engine.q.put
    monkeypatch.setattr(dash.engine.q, "put", lambda j: (puts.append(j.key), real(j)))
    app(dash, "1", A)
    ident = answer(dash, A)["sending"][0]["id"]
    ts = [threading.Thread(target=lambda a=a: post(dash, id=ident, keys=[ident], action=a)) for a in ["send", "send_all"] * 5]
    [t.start() for t in ts]
    [t.join() for t in ts]
    time.sleep(.8)
    assert len(puts) == 1 and get(dash)["ready"] == []


def test_bad_values(dash):
    assert dash.call("/api/needs-you", {"action": "auto", "on": "yes"})[0] == 400
    assert post(dash, action="auto")["ok"] is False and get(dash)["auto_send"] is True
    assert post(dash, action="send_all")["ok"] is False


# --- the page ----------------------------------------------------------------
def test_questions_of_one_application_are_together(dash):
    app(dash, "1", A, B, C, company="Big")
    app(dash, "2", A, "Only small?", company="Small")
    dash.engine.pending_q.add("Loose?")
    qs = get(dash)["questions"]
    assert [(c["question"], (c["group"] or {}).get("company")) for c in qs] == [
        (A, "Small"), ("Only small?", "Small"), (B, "Big"), (C, "Big"), ("Loose?", None)]
    assert qs[0]["group"]["left"] == 2 and qs[2]["group"]["left"] == 3


def test_the_page_from_first_answer_to_sent(dash, ui, queued):  # noqa: F811
    dash.engine.auto.delay = 1.5
    app(dash, "1", A, B, company="GeneDx")
    app(dash, "2", C, company="<img src=x onerror=window.hacked=1>")
    app(dash, "3", C + " now?", "Z?", "Y?", company="Third")
    ui.evaluate("showView('needs')")
    ui.wait_for_selector("#needsList .need-group >> nth=2")
    g = ui.locator("#needsList .need-group", has_text="GeneDx")
    assert "2 questions left" in g.inner_text()
    other = ui.locator("#needsList .need", has_text="Z?").locator("input")
    other.fill("half an ans")
    g.locator(".need", has_text=A).locator("input").fill("make")
    g.locator(".need", has_text=A).locator(".btn-primary").click()
    ui.wait_for_selector(".toast >> text=1 more question for GeneDx")
    assert other.input_value() == "half an ans" and queued() == []
    g.locator("input").fill("blue")
    g.locator(".btn-primary").click()
    ui.wait_for_selector("#sending >> text=GeneDx")
    other.click()
    ui.keyboard.type("wer")
    ui.wait_for_function("!document.querySelector('#sending').innerText")
    assert sent(queued, 1) == ["1"]
    ui.keyboard.type("!")
    assert other.input_value() == "half an answer!"
    n = ui.locator("#needsList .need", has_text=C).first
    n.locator("input").fill("rice")
    n.locator(".btn-primary").click()
    ui.click("#sending button")
    ui.wait_for_function("document.querySelector('#needstabs').innerText.includes('Ready to send (1)')")
    ui.click("#needstabs [data-t=ready]")
    ui.click("text=Send all")
    assert sent(queued, 2) == ["1", "2"] and ui.evaluate("window.hacked") is None


def test_the_switch_on_the_page(dash, ui):  # noqa: F811
    ui.evaluate("showView('needs')")
    ui.wait_for_selector("#autosend:checked")
    ui.uncheck("#autosend")
    ui.wait_for_function("!document.querySelector('#autosend').checked")
    for _ in range(40):
        if get(dash)["auto_send"] is False:
            break
        time.sleep(.05)
    assert get(dash)["auto_send"] is False
