"""Editing config/answer_bank.yaml from several tabs, or while a save is cut short."""
import os
import threading

import pytest
import yaml

from src.answer_bank import AnswerBank

HEAD = "# REVIEW these answers\n# before using them\n"


@pytest.fixture
def bank(tmp_path):
    p = tmp_path / "answer_bank.yaml"
    p.write_text(HEAD + yaml.safe_dump(
        [{"keywords": [f"key{i}"], "answer": "old " * 200} for i in range(40)]))
    return p


def test_parallel_edits_all_kept_and_no_partial_reads(bank):
    keys = [e["match"] for e in AnswerBank(bank).all()]
    partial, done = [], threading.Event()

    def reader():
        while not done.is_set():
            if len(AnswerBank(bank).all()) != 40:
                partial.append(1)

    def editor(ks):
        b = AnswerBank(bank)
        for k in ks:
            assert b.update(k, "NEW")
    r = threading.Thread(target=reader)
    ts = [threading.Thread(target=editor, args=(keys[i::4],)) for i in range(4)]
    for t in [r, *ts]:
        t.start()
    for t in ts:
        t.join()
    done.set()
    r.join()
    assert [e["answer"] for e in AnswerBank(bank).all()] == ["NEW"] * 40
    assert not partial
    assert bank.read_text().startswith(HEAD)


def test_a_save_cut_short_keeps_every_answer(bank, monkeypatch):
    before = bank.read_text()
    b = AnswerBank(bank)
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError(28, "disk full")))
    with pytest.raises(OSError):
        b.delete(b.all()[0]["match"])
    monkeypatch.undo()
    assert bank.read_text() == before and [f.name for f in bank.parent.iterdir()] == [bank.name]


def test_file_permissions_are_kept(bank):
    bank.chmod(0o640)
    b = AnswerBank(bank)
    assert b.update(b.all()[0]["match"], "x")
    assert bank.stat().st_mode & 0o777 == 0o640
