"""Finding 21: a damaged JSON store must never be overwritten with an empty one."""
import json
import os

import pytest

from src.documents import _Annotations
from src.learned import LearnedAnswers
from src.pending import PendingQuestions
from src.records import RecordStore
from src.semantic_match_log import SemanticMatchLog
from src.uncertain import ReviewQueue, SkippedQuestions

G = [{"question": "q", "note": "n", "learnable": True}]
STORES = {
    "learned": (LearnedAnswers, lambda s, n: s.save(f"question {n * 7}", "a"), lambda s: len(s.all())),
    "pending": (PendingQuestions, lambda s, n: s.add(f"question {n * 7}"), lambda s: len(s.list())),
    "review": (ReviewQueue, lambda s, n: s.add(company="c", role="r", url=f"u{n}", ats="x", shot="", guesses=list(G)),
               lambda s: len(s.list())),
    "skipped": (SkippedQuestions, lambda s, n: s.add(f"question {n * 7}"), lambda s: len(s.list())),
    "records": (RecordStore, lambda s, n: s.add({"n": n}), lambda s: len(s.list())),
    "notes": (_Annotations, lambda s, n: s.set(f"f{n}", {"tag": "t"}),
              lambda s: sum(bool(s.get(f"f{i}")) for i in range(9))),
    "semantic": (SemanticMatchLog, lambda s, n: s.record("q", "c", [], False), lambda s: s.summary()["calls"]),
}
each = pytest.mark.parametrize("name", STORES)
BAD = {"half written": '[{"match": "a", "ans', "conflict markers": "<<<<<<< HEAD\n[]", "wrong type": '"text"'}


@each
def test_round_trip_in_a_second_instance(tmp_path, name):
    cls, add, count = STORES[name]
    p = tmp_path / "s.json"
    assert add(cls(p), 1)
    assert count(cls(p)) == 1
    assert os.listdir(tmp_path) == ["s.json"]          # no temp files left


@each
@pytest.mark.parametrize("bad", BAD.values(), ids=BAD)
def test_damaged_file_is_kept_and_not_written_over(tmp_path, name, bad):
    cls, add, count = STORES[name]
    p = tmp_path / "s.json"
    p.write_text(bad)
    assert not add(cls(p), 1)
    assert p.read_text() == bad
    copies = [f for f in os.listdir(tmp_path) if f != "s.json"]
    assert len(copies) == 1 and ".json.bak" in copies[0]
    assert (tmp_path / copies[0]).read_text() == bad


@each
def test_file_damaged_while_running_keeps_what_was_loaded_then_recovers(tmp_path, name):
    cls, add, count = STORES[name]
    p = tmp_path / "s.json"
    s = cls(p)
    add(s, 1)
    good = p.read_text()
    p.write_text(good[:-3])
    assert count(s) == 1 and not add(s, 2)
    p.write_text(good + "\n")                          # you repair it by hand
    assert add(s, 3) and count(cls(p)) == 2


@each
@pytest.mark.parametrize("text", [None, "", "  \n"])
def test_missing_or_empty_file_starts_fresh(tmp_path, name, text):
    cls, add, count = STORES[name]
    p = tmp_path / "s.json"
    if text is not None:
        p.write_text(text)
    assert add(cls(p), 1) and count(cls(p)) == 1


def test_wrong_items_inside_a_list_do_not_crash(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps(["oops", 3]))
    assert not LearnedAnswers(p).save("question one", "a")
    assert json.loads(p.read_text()) == ["oops", 3]
