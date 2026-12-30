"""The dashboard keeps working with a damaged queue file and with giant answers."""
import json
import time
import urllib.error
import urllib.request

import pytest

from src.choices import split_choices
from src.dashboard import MAX_ANSWER

BAD = {"review_queue.json": [{"id": "x", "company": "C", "url": "u", "ts": 1, "guesses": "oops"},
                             {"id": "y", "company": [1], "ts": {}, "guesses": [{"question": 4, "options": 5}]}],
       "pending_questions.json": [{"match": ["a"], "question": {"b": 1}, "options": 7, "seen": "lots"}]}


@pytest.mark.parametrize("name", BAD)
def test_the_page_and_the_status_survive_a_damaged_file(dash, name):
    e = dash.engine
    e.pending_q.add("What is your favourite colour?", company="Acme")
    p = e.cfg.root / "config" / name
    data = json.loads(p.read_text()) if p.exists() else []
    p.write_text(json.dumps(data + BAD[name]))
    code, page = dash.call("/api/needs-you")
    assert code == 200 and [q["question"] for q in page["questions"]] == ["What is your favourite colour?"]
    code, status = dash.call("/api/status")
    assert code == 200 and status["questions"] == 1
    assert dash.call("/api/needs-you", {"action": "answer", "id": page["questions"][0]["id"], "answer": "Blue"})[1]["ok"]
    assert all(b in json.loads(p.read_text()) for b in BAD[name])


@pytest.mark.parametrize("path,body", [
    ("/api/needs-you", {"action": "answer", "id": "x"}), ("/api/answer", {"question": "q"}),
    ("/api/learned", {"action": "edit", "match": "q"}), ("/api/profile-answer", {"match": "profile:x"})])
def test_a_giant_answer_is_refused_with_a_reason(dash, path, body):
    req = urllib.request.Request(f"http://127.0.0.1:{dash.port}{path}", headers={"Content-Type": "application/json"},
                                 data=json.dumps({**body, "answer": "a" * (MAX_ANSWER + 1)}).encode())
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=10)
    assert e.value.code == 400 and "too long" in json.loads(e.value.read())["error"]


def test_a_long_essay_is_still_saved(dash):
    dash.engine.pending_q.add("Describe your career so far", company="Acme")
    q, = dash.call("/api/needs-you")[1]["questions"]
    essay = ("I build data systems. " * 2000)[:MAX_ANSWER - 10].strip()
    assert dash.call("/api/needs-you", {"action": "answer", "id": q["id"], "answer": essay})[1]["ok"]
    assert dash.engine.learned.get("Describe your career so far") == essay


def test_a_long_answer_to_a_long_list_of_choices_is_quick(dash):
    options = [f"Choice number {i} of the list" for i in range(400)]
    dash.engine.pending_q.add("Which one fits?", options=options, company="Acme")
    q, = dash.call("/api/needs-you")[1]["questions"]
    t = time.time()
    out = dash.call("/api/needs-you", {"action": "answer", "id": q["id"], "answer": ("word " * MAX_ANSWER)[:MAX_ANSWER]})[1]
    assert not out["ok"] and "choices" in out["error"] and time.time() - t < 1


def test_picking_every_choice_still_works():
    options = [f"Choice {i}, with a comma" for i in range(400)]
    assert split_choices(", ".join(options), options) == options
    assert split_choices(" and ".join(options), options) == options
    assert split_choices("x" * 200_000, options) == []
