"""Findings 3 and 14: when a saved answer may be reused for a similar question,
and how the employer's name is swapped out of saved text."""
import json

import pytest

from src.answer_cache import AnswerCache
from src.learned import LearnedAnswers
from src.uncertain import SkippedQuestions

DIFFERENT = [
    ("Are you legally authorized to work in the United Kingdom?", "Are you legally authorized to work in the United States?"),
    ("Are you authorized to work in the UK for any employer?", "Are you authorized to work in the US for any employer?"),
    ("Do you have professional experience working with Java?", "Do you have professional experience working with JavaScript?"),
    ("Are you currently located in the Austin, Texas area?", "Are you currently located in the Boston, Texas area?"),
    ("Do you require visa sponsorship to work here?", "Do you not require visa sponsorship to work here?"),
    ("Do you have at least 3 years of backend experience?", "Do you have at least 8 years of backend experience?"),
    ("Do you have three years of backend experience?", "Do you have eight years of backend experience?"),
    ("Can you work with visa sponsorship in this role?", "Can you work without visa sponsorship in this role?"),
    ("Have you used Looker in a production environment?", "Have you used Docker in a production environment?"),
    ("Are you able to work from our Utrecht office each week?", "Are you able to work from our Dordrecht office each week?"),
    ("Do you have professional experience with C++ development?", "Do you have professional experience with C# development?"),
]
SAME = [
    ("Are you legally authorized to work in the United States?", "Are you legally authorised to work in the United States?"),
    ("Are you at least 18 years of age or older?", "Are you at least 18 years of age and older?"),
    ("How did you hear about this job?", "How did you hear about this job"),
    ("Are You Comfortable Working In A Hybrid Setting?", "Are you comfortable working in the hybrid setting?"),
]


@pytest.mark.parametrize("saved,asked", DIFFERENT + [(b, a) for a, b in DIFFERENT])
def test_a_different_question_never_reuses_the_answer(tmp_path, saved, asked):
    learned = LearnedAnswers(tmp_path / "l.json", threshold=0.8)
    learned.save(saved, "saved answer")
    assert learned.get(asked) is None
    cache = AnswerCache(tmp_path / "c.sqlite3", threshold=0.8)
    cache.save(saved, "saved answer", "text")
    assert cache.lookup(asked, "text") is None
    skip = SkippedQuestions(tmp_path / "s.json", threshold=0.8)
    skip.add(saved)
    assert not skip.is_skipped(asked)


@pytest.mark.parametrize("saved,asked", SAME)
def test_a_rewording_still_reuses_it(tmp_path, saved, asked):
    learned = LearnedAnswers(tmp_path / "l.json")
    learned.save(saved, "saved answer")
    assert learned.get(asked) == "saved answer"
    cache = AnswerCache(tmp_path / "c.sqlite3")
    cache.save(saved, "saved answer", "text")
    assert cache.lookup(asked, "text") == "saved answer"


def test_the_next_best_safe_match_is_used_when_the_closest_is_refused(tmp_path):
    learned = LearnedAnswers(tmp_path / "l.json", threshold=0.8)
    learned.save("Are you authorized to work in the UK now?", "No")
    learned.save("Are you authorised to work in the US right now?", "Yes")
    assert learned.get("Are you authorized to work in the US now?") == "Yes"


def test_a_refused_match_is_offered_to_the_semantic_check(tmp_path):
    learned = LearnedAnswers(tmp_path / "l.json")
    learned.save(*[DIFFERENT[0][0], "No"])
    assert learned.get(DIFFERENT[0][1]) is None
    assert [c["answer"] for c in learned.candidates(DIFFERENT[0][1])] == ["No"]


@pytest.mark.parametrize("company,text,expected", [
    ("Ramp", "I ramped up a team at Ramp. Ramp's scale", "I ramped up a team at {company}. {company}'s scale"),
    ("Ramp", "I helped ramp up hiring", "I helped ramp up hiring"),
    ("Box", "The inbox at Box", "The inbox at {company}"),
    ("ramp", "I helped ramp up hiring at Ramp", "I helped ramp up hiring at {company}"),
    ("C.H. Robinson", "Join C.H. Robinson!", "Join {company}!"),
    ("Yahoo!", "Join Yahoo! now", "Join {company} now"),
    ("", "Nothing to do", "Nothing to do"),
])
def test_company_name_templating(tmp_path, company, text, expected):
    learned = LearnedAnswers(tmp_path / "l.json")
    learned.save("Tell us about you", text, company)
    assert learned.all()[0]["answer"] == expected
    cache = AnswerCache(tmp_path / "c.sqlite3")
    cache.save("Tell us about you", text, "text", company)
    assert cache.conn.execute("SELECT answer FROM answers").fetchone()[0] == expected


def test_company_inside_a_word_does_not_break_the_question_key(tmp_path):
    learned = LearnedAnswers(tmp_path / "l.json")
    learned.save("Where did you hear about us?", "LinkedIn", "Acme")
    assert learned.get("Where did you hear about us?", "Here") == "LinkedIn"


@pytest.mark.parametrize("question,old_key,company", [
    ("How many years of C++ experience do you have?", "how many years of c experience do you have", ""),
    ("Have you used C# at Acme Labs before?", "have you used c at before", "Acme Labs"),
])
def test_answers_saved_before_cpp_had_its_own_key_still_work(tmp_path, question, old_key, company):
    p = tmp_path / "l.json"
    p.write_text(json.dumps([{"match": old_key, "question": question, "answer": "2"}]))
    s = LearnedAnswers(p)
    assert s.get(question, company) == "2"
    assert s.get(question.replace("C++", "C").replace("C#", "C"), company) is None
    assert s.save(question, "3", company) and len(s.all()) == 1


def test_a_random_form_id_in_the_text_is_ignored(tmp_path):
    s = LearnedAnswers(tmp_path / "l.json")
    s.save("Have you ever served in the military? Select one of the following: e23eaab5", "No")
    assert s.get("Have you ever served in the military? Select one of the following: 9de9d204") == "No"


def test_the_length_shortcut_never_changes_a_similarity():
    import random
    from difflib import SequenceMatcher
    from src.question_match import similarity
    rnd = random.Random(7)
    words = "do you now or will in the future require sponsorship to work us visa".split()
    texts = ["", "a"] + [" ".join(rnd.choices(words, k=rnd.randint(1, 14))) for _ in range(120)]
    for a in texts[:40]:
        for b in texts:
            for floor in (.4, .9):
                r = SequenceMatcher(None, a, b).ratio()
                assert similarity(a, b, floor) == (r if r >= floor else 0.0)
