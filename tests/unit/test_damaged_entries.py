"""One entry edited by hand into the wrong shape must not take the others down with it,
and must not be thrown away either."""
import json

import pytest

from src.choices import ChoiceAnswers
from src.learned import LearnedAnswers
from src.pending import PendingQuestions
from src.uncertain import ReviewQueue

G = {"question": "q?", "note": "n", "learnable": True, "options": ["A"], "multi": False}
GOOD = {
    PendingQuestions: {"match": "q", "question": "q?", "options": ["A"], "multi": False, "field_type": "", "role": "",
                       "companies": ["Acme"], "seen": 1, "first_seen": "2026-01-01", "last_seen": "2026-01-01"},
    ReviewQueue: {"id": "a", "company": "Acme", "role": "r", "url": "u", "ats": "x", "shot": "", "ts": 1.5, "guesses": [G]},
    LearnedAnswers: {"match": "q", "question": "q?", "answer": "a", "ts": "2026-01-01"},
    ChoiceAnswers: {"match": "choice:1", "key": "q", "question": "q?", "options": ["A"], "choices": ["a"], "picks": ["a"],
                    "answer": "A", "company": "", "ts": "2026-01-01"},
}
WRONG = [(c, f, v) for c, fields in {
    PendingQuestions: {"match": 5, "question": ["q"], "options": "A", "companies": [1], "seen": "many", "last_seen": {}},
    ReviewQueue: {"id": [], "company": 3, "url": {}, "ts": [1], "guesses": "none", "role": []},
    LearnedAnswers: {"match": 5, "question": 7, "answer": ["a"], "ts": []},
    ChoiceAnswers: {"key": 1, "options": {"a": 1}, "choices": [[1]], "picks": 4, "answer": 2},
}.items() for f, v in fields.items()]
WRONG += [(ReviewQueue, "guesses", ["text"]), (ReviewQueue, "guesses", [{**G, "options": [1]}]),
          (ReviewQueue, "guesses", [{**G, "question": 1}]), (ReviewQueue, "ts", float("nan")),
          (ReviewQueue, "ts", float("inf")), (PendingQuestions, "question", "half an emoji \ud83d")]


def everything(store):
    return store.all() if hasattr(store, "all") else store.list()


def change(store, n=1):
    if isinstance(store, PendingQuestions):
        return store.add(f"brand new question {n}")
    if isinstance(store, ReviewQueue):
        return store.add(company="c", role="r", url=f"new{n}", ats="x", shot="", guesses=[G])
    if isinstance(store, LearnedAnswers):
        return store.save(f"brand new question {n}", "a")
    return store.save(f"brand new question {n}", ["A", "B"], "A")


@pytest.mark.parametrize("cls,field,value", WRONG, ids=lambda v: getattr(v, "__name__", None) or ascii(v)[:30])
def test_the_rest_still_works_and_the_damaged_one_stays_in_the_file(tmp_path, capsys, cls, field, value):
    p, good = tmp_path / "s.json", GOOD[cls]
    bad = {**good, field: value}
    p.write_text(json.dumps([bad, good]))
    store = cls(p)
    assert everything(store) == [good] and len(store) == 1
    assert "s.json" in capsys.readouterr().out
    assert change(store) and change(cls(p), 2)
    kept = json.loads(p.read_text())
    assert len(kept) == 4 and json.dumps(bad) in [json.dumps(k) for k in kept]
    kept = [good if json.dumps(k) == json.dumps(bad) else k for k in kept]
    p.write_text(json.dumps(kept))                      # you repair it by hand
    assert len(everything(store)) == 4


@pytest.mark.parametrize("cls", GOOD, ids=lambda c: c.__name__)
def test_missing_fields_are_fine(tmp_path, cls):
    """Entries saved by older versions have fewer fields."""
    p = tmp_path / "s.json"
    p.write_text(json.dumps([{"question": "q?"}]))
    assert len(everything(cls(p))) == 1
