"""The "Needs You" page: each open question once, applications that only wait for a
click, and picks that are remembered for one set of choices."""
import time

import pytest

from src.choices import ChoiceAnswers
from src.learned import LearnedAnswers
from src.needs_you import answer_card, build
from src.pending import PendingQuestions
from src.question_answerer import MultiOptions, QuestionAnswerer
from src.uncertain import ReviewQueue, SkippedQuestions

DEGREE = "What is your highest level of education?"
MS = ["BS/BA", "MS/MA", "PhD"]
LONG = ["Bachelor's Degree", "Master's Degree", "Doctorate"]


@pytest.fixture
def s(cfg, qa):
    c = cfg.root / "config"

    class S:
        learned, pending, skipped, choices = qa.learned, qa.pending, qa.skip_review, qa.choices
        review, brain = ReviewQueue(c / "review_queue.json"), qa

        def hold(self, company, *questions, url=None, **more):
            self.review.add(company=company, role="Engineer", url=url or f"https://x/{company}", ats="greenhouse", shot="",
                            guesses=[{"question": q, "note": q, "learnable": True, "options": o, "multi": False, **more}
                                     for q, o in questions])

        def view(self, reached=()):
            return build(self.pending, self.review, self.skipped, self.brain, reached)

        def answer(self, text, question=None):
            cards = [c for c in self.view()["questions"] if question in (None, c["question"])]
            assert len(cards) == 1
            return answer_card(cards[0], text, self.pending, self.brain)
    return S()


# --- picks remembered for one set of choices ---------------------------------
def test_a_pick_is_reused_only_for_the_same_choices(tmp_path):
    c = ChoiceAnswers(tmp_path / "c.json")
    assert c.save(DEGREE, MS, "MS/MA")
    assert c.get(DEGREE, list(reversed(MS))) == "MS/MA"
    assert c.get(DEGREE, LONG) is None and c.get("What is your gender?", MS) is None
    assert ChoiceAnswers(tmp_path / "c.json").get(DEGREE, MS) == "MS/MA"


def test_choices_that_differ_only_in_symbols_are_different(tmp_path):
    c = ChoiceAnswers(tmp_path / "c.json")
    c.save("Years?", ["<5", ">5"], ">5")
    assert c.get("Years?", ["<5", ">5"]) == ">5" and c.get("Years?", ["5", "5+"]) is None


def test_the_company_name_in_a_choice_follows_the_company(tmp_path):
    c = ChoiceAnswers(tmp_path / "c.json")
    c.save("Have you worked at Acme?", ["I never worked at Acme", "Yes"], "I never worked at Acme", "Acme")
    assert c.get("Have you worked at Bolt?", ["I never worked at Bolt", "Yes"], "Bolt") == "I never worked at Bolt"


def test_a_pick_that_is_not_a_choice_is_not_saved(tmp_path):
    c = ChoiceAnswers(tmp_path / "c.json")
    assert not c.save(DEGREE, MS, "Diploma") and c.all() == []


def test_several_picks_come_back_together(tmp_path):
    c, o = ChoiceAnswers(tmp_path / "c.json"), MultiOptions(["Spark", "Kafka", "SQL at scale", "None"])
    c.save("Used?", o, "Kafka, SQL at scale")
    assert c.get("Used?", o) == "Kafka, SQL at scale"


def test_a_pick_can_be_edited_to_another_choice_or_deleted(tmp_path):
    c = ChoiceAnswers(tmp_path / "c.json")
    c.save(DEGREE, MS, "MS/MA")
    m = c.all()[0]["match"]
    assert not c.update(m, "Diploma") and c.update(m, "PhD") and c.get(DEGREE, MS) == "PhD"
    assert c.delete(m) and c.get(DEGREE, MS) is None


def test_the_bot_uses_the_pick_before_the_general_answer(qa):
    qa.learned.save(DEGREE, "Master's Degree")
    qa.choices.save(DEGREE, MS, "MS/MA")
    assert qa.resolve(DEGREE, "select", MS, "Acme", "Engineer") == "MS/MA"
    assert qa.resolve(DEGREE, "select", LONG, "Acme", "Engineer") == "Master's Degree"
    assert qa.flagged == []


# --- the page ----------------------------------------------------------------
def test_one_question_from_both_lists_is_shown_once(s):
    s.pending.add(DEGREE, MS, "Acme")
    s.hold("Acme", (DEGREE, MS))
    s.hold("Bolt", (DEGREE, MS))
    q, = s.view()["questions"]
    assert q["companies"] == ["Acme", "Bolt"] and len(q["apps"]) == 2 and q["options"] == MS


def test_different_choices_are_different_questions(s):
    s.hold("Acme", ("Pay range?", ["100-120", "120-140"]))
    s.hold("Bolt", ("Pay range?", ["90-110", "110-130"]))
    assert len(s.view()["questions"]) == 2


def test_it_says_when_your_saved_answer_does_not_fit(s):
    s.learned.save("Desired pay?", "Open / negotiable")
    s.hold("Acme", ("Desired pay?", ["100-120", "120-140"]))
    q, = s.view()["questions"]
    assert q["saved"] == "Open / negotiable" and q["fits"] is False


def test_an_application_becomes_ready_once_everything_is_answered(s):
    s.hold("Acme", (DEGREE, MS), ("Favourite tool?", []))
    assert s.answer("MS/MA", DEGREE)["ok"]
    assert s.view()["ready"] == [] and len(s.view()["questions"]) == 1
    assert s.answer("make")["ok"]
    v = s.view()
    assert v["questions"] == []
    assert [(a["question"], a["answer"]) for a in v["ready"][0]["answers"]] == [(DEGREE, "MS/MA"), ("Favourite tool?", "make")]
    assert len(s.review.list()) == 1            # kept until you send or dismiss it


def test_picking_for_one_form_keeps_the_general_answer(s):
    s.learned.save("Desired pay?", "Open / negotiable")
    s.hold("Acme", ("Desired pay?", ["100-120", "120-140"]))
    assert s.answer("120-140")["ok"]
    assert s.learned.get("Desired pay?") == "Open / negotiable" and len(s.view()["ready"]) == 1


def test_changing_a_saved_choice_corrects_it_everywhere(s):
    s.learned.save("Need sponsorship?", "No")
    time.sleep(1.1)
    s.hold("Acme", ("Need sponsorship?", ["Yes", "No"]))
    assert s.answer("Yes")["ok"] and s.learned.get("Need sponsorship?") == "Yes"


def test_an_answer_the_form_does_not_offer_is_refused(s):
    s.hold("Acme", ("Desired pay?", ["100-120", "120-140"]))
    out = s.answer("as much as possible")
    assert not out["ok"] and out["error"] and s.learned.all() == [] and s.choices.all() == []


def test_an_answer_given_elsewhere_later_counts(s):
    s.hold("Acme", ("Favourite tool?", []))
    s.learned.save("Favourite tool?", "make")           # e.g. in the live popup
    assert len(s.view()["ready"]) == 1


def test_an_answer_the_bot_already_had_when_it_got_stuck_still_needs_you(s):
    s.learned.save("Ready?", "Yes")
    time.sleep(1.1)
    s.hold("Acme", ("Ready?", ["Yes", "No"]))
    q, = s.view()["questions"]                          # else: ready, held, ready, held…
    assert q["saved"] == "Yes" and q["fits"] is True


def test_deleting_the_answer_brings_the_question_back(s):
    s.hold("Acme", ("Favourite tool?", []))
    s.answer("make")
    s.learned.delete(s.learned.all()[0]["match"])
    assert s.view()["ready"] == [] and len(s.view()["questions"]) == 1


def test_always_guess_releases_a_guess_but_not_a_blank_field(s):
    s.hold("Acme", ("Favourite tool?", []))
    s.hold("Bolt", ("Favourite tool?", []), note="Favourite tool? (required, left blank)")
    s.skipped.add("Favourite tool?")
    v = s.view()
    assert [a["company"] for a in v["ready"]] == ["Acme"] and v["ready"][0]["answers"][0]["guess"] is True
    assert v["questions"][0]["companies"] == ["Bolt"]


def test_something_that_cannot_be_saved_never_counts_as_answered(s):
    s.hold("Acme", ("Start date year", []), learnable=False)
    s.learned.save("Start date year", "2020")
    q, = s.view()["questions"]
    assert q["learnable"] is False and not s.answer("2021")["ok"]


def test_the_same_job_held_twice_is_shown_once(s):
    s.hold("Acme", ("A?", []), url="https://x/1")
    s.hold("Acme", ("B?", []), url="https://x/1")
    assert [q["question"] for q in s.view()["questions"]] == ["B?"] and len(s.review.list()) == 1


def test_an_application_already_sent_is_not_offered_again(s):
    s.hold("Acme", ("A?", []))
    s.answer("x")
    assert s.view(reached={"https://x/Acme"})["ready"] == []


def test_a_waiting_question_without_an_application_can_be_answered(s):
    s.pending.add("Favourite tool?", None, "Acme")
    assert s.view()["questions"][0]["apps"] == []
    assert s.answer("make")["ok"] and s.pending.list() == [] and s.learned.get("Favourite tool?") == "make"


def test_old_entries_with_missing_fields_do_not_break_the_page(s):
    s.review.add(company="c", role="r", url="", ats="x", shot="", guesses=[{"question": "q one", "note": "n"}, {}])
    assert [q["question"] for q in s.view()["questions"]] == ["q one"]


def test_a_form_that_repeats_a_question_shows_it_once(s):
    s.hold("Acme", ("Other openings?", ["Yes", "No"]), ("Other openings?", ["Yes", "No"]))
    q, = s.view()["questions"]
    assert len(q["apps"]) == 1 and q["seen"] == 1
    s.answer("Yes")
    assert len(s.view()["ready"][0]["answers"]) == 1
