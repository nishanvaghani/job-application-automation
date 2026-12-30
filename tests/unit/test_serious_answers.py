"""A "Yes" to "worked here before?", "family here?" or "criminal record?" can sink an
application, so it is sent only to a company you confirmed it for."""
import pytest

from src.followups import split_above
from src.needs_you import answer_card, build
from src.pending import PendingQuestions
from src.serious import ConfirmedAnswers, bad_answer, denial_kind, says_no, serious_kind
from src.uncertain import ReviewQueue

TENCENT = ("As we are majority owned by Tencent, we would like to know if you have worked for Tencent or a company owned "
           "or otherwise affiliated with Tencent within the last 12 months.")
YN = ["Yes", "No"]
FAMILY = [
    "Do you have any family members who are currently employed/have been employed by Acme?",
    "Do you have any family members or relatives currently employed by Acme, Inc.?",
    "Have you or any of your family members ever been or are currently employed by Acme or any of its subsidiaries?",
    "Are you related to any person currently employed at Acme?",
    "Are you, or anyone in your immediate family, currently employed by Acme?",
    "Do you have any relatives (natural, marriage, or other familial relationship) that currently work at Acme?",
    "Do you have any friends or relatives currently employed at Acme?",
    "Does Acme employ any of your relatives?", "Do you have a spouse or relative working at Acme?",
    "Are you related by blood or marriage to a current employee of Acme?",
    "Do you know anyone who works at Acme?",
]
WORKED = [
    TENCENT, "Have you ever worked for Acme?", "Have you previously been employed by Acme or any of its affiliates?",
    "Are you a current or former Acme employee?", "Have you worked here before?", "Have you ever been an intern at Acme?",
    "Have you ever been employed by, or worked as a contractor for, our company?", "Did you previously work at Acme?",
    "Have you previously worked for ACME as an employee, contractor or intern?",
]
CRIMINAL = [
    "Are you currently awaiting trial for any criminal offense?",
    "Have ever plead nolo contendere or guilty to a crime which is a felony or a first-degree misdemeanor?",
    "Have you ever been convicted of a felony?", "Have you been convicted of a crime that has not been expunged?",
    "Do you have a criminal record?", "Have you ever pled guilty or no contest to a misdemeanor?",
    "Are you currently on probation or parole?", "Do you have any pending criminal charges?", "Are you a fugitive from justice?",
    "Are you an unlawful user of, or addicted to, any controlled substance?",
]
ORDINARY = [
    "Have you worked in healthcare?", "Have you worked with Python professionally?", "Have you worked with Acme in production?",
    "Have you ever worked for a startup?", "Have you worked at a Fortune 500 company?",
    "Are you legally authorized to work for any employer in the US?", "Are you currently employed?",
    "Will you require sponsorship to work for Acme?", "Are you willing to work at our office in Austin?",
    "Do you consent to a criminal background check?", "Are you willing to undergo a criminal history check?",
    "I certify that I have never been convicted of a felony.", "Do you have experience in the criminal justice domain?",
    "Do you have experience with controlled substance reporting?", "How many years have you worked at Acme-scale companies?",
    "Do you confirm that you have no relatives employed by Acme?", "Were you referred by a friend who works at Acme?",
    "How did you hear about us? A friend who works at Acme, LinkedIn, other", "Is this position relative to your current work?",
    "Have you worked on a family of products employed by hospitals?", "Are you the spouse of a military member employed by the DoD?",
    "I declare that any misrepresentation is a ground for refusal of employment or criminal charges.",
    "Should a search of public records (including records documenting an arrest, indictment, conviction) be conducted, I am entitled to a copy.",
    "I declare that I have no criminal convictions other than any treated as spent.",
    "Travel: if you are to be employed at Acme, you are required to travel to our NYC office to verify your identity.",
    "Do you have any commitments to another entity that might conflict with your employment with our company?",
    "Have you signed a non-compete with a former employer?", "Why do you want to work for Acme?",
    "Will you need family medical leave before you start work?", "If yes, please list the relatives employed at Acme.",
    "Do you have relatives employed at Acme? (answered: Yes) → If yes, who?", "", "First name",
]


@pytest.mark.parametrize("qs,kind", [(FAMILY, "family"), (WORKED, "worked"), (CRIMINAL, "criminal"), (ORDINARY, None)])
def test_which_questions_are_serious(qs, kind):
    assert {q: serious_kind(q, "Acme") for q in qs} == {q: kind for q in qs}


def test_a_giant_label_stays_quick():
    import time
    t = time.time()
    for s in ("have you ", "related to ", "family member ", "worked at ", "convicted ", "you have worked ", "(" * 50):
        serious_kind(s * 40000, "Acme")
    assert time.time() - t < 2


@pytest.mark.parametrize("a,no", [
    ("No", True), ("No, I have not", True), ("I have not previously been employed", True), ("N/A", True), ("None", True), ("Neither", True),
    ("Never", True), ("I haven’t worked at Acme", True), ("Prefer not to say", True), ("I don't wish to answer", True), ("", True),
    ("I do not have any relatives at Acme", True), ("Decline to self-identify", True),
    ("Yes", False), ("Yes, no longer there", False), ("I have been convicted", False), ("My uncle works there", False),
    ("Former employee", False), ("Notable: 2019", False), ("I was an intern", False)])
def test_says_no(a, no):
    assert says_no(a) is no


# --- family: the profile's rule wins -----------------------------------------
@pytest.fixture
def rule(cfg):
    cfg.profile["common_answers"]["conflict_relationship"] = "No"


@pytest.mark.parametrize("q", FAMILY)
def test_family_is_no_even_with_a_saved_yes(rule, qa, q):
    qa.learned.save(q, "Yes", "Acme")
    qa.choices.save(q, YN, "Yes", "Acme")
    assert qa.resolve(q, "select", YN, "Acme", "Engineer") == "No" and qa.flagged == []


def test_the_family_rule_in_custom_answers_works_too(cfg, qa):
    cfg.profile["custom_answers"] = [{"match": ["do you have any relatives"], "answer": "No"}]
    qa.learned.save(FAMILY[3], "Yes", "Acme")
    assert qa.resolve(FAMILY[3], "select", YN, "Acme", "Engineer") == "No"


def test_without_a_family_rule_a_saved_yes_is_held(qa):
    qa.learned.save(FAMILY[3], "Yes", "Acme")
    q = FAMILY[3].replace("Acme", "Newco")
    assert qa.resolve(q, "select", YN, "Newco", "Engineer") == "Yes" and qa.flagged == [q]


def test_a_confirmed_yes_counts_for_that_company_only(rule, qa):
    qa.confirmed.save(FAMILY[3], "Yes", "Acme")
    assert qa.resolve(FAMILY[3], "select", YN, "acme", "Engineer") == "Yes"
    assert qa.resolve(FAMILY[3].replace("Acme", "Newco"), "select", YN, "Newco", "Engineer") == "No" and qa.flagged == []


# --- "major" is not "majority" -----------------------------------------------
def test_majority_is_not_a_college_major(cfg, qa):
    cfg.profile["common_answers"]["discipline"] = "Information Technology"
    assert qa.resolve(TENCENT, "select", YN, "Riot Games", "Engineer") == "No" and qa.flagged == []
    for q in ("Are you comfortable spending the majority of your time coding?", "Have you used a major cloud platform?",
              "Are you pursuing a major in Computer Science?"):
        assert qa.from_profile(q, YN) == ""
    for q in ("Major", "Major*", "What was your major?", "College major", "Major / Field of Study", "Majors",
              "Undergraduate Major (required)", "Discipline"):
        assert qa.from_profile(q) == "Information Technology", q


def test_a_first_degree_misdemeanor_is_not_a_college_degree(cfg, qa):
    q = "Have ever plead nolo contendere or guilty to a crime which is a felony or a first-degree misdemeanor?"
    assert qa.from_profile(q, YN) == "" and qa.from_profile("Do you have any first-degree relatives here?", YN) == ""
    assert qa.from_profile("Highest degree") == "Master's Degree"
    cfg.profile["common_answers"]["criminal_history"] = "No"
    assert qa.resolve(q, "select", YN, "Acme", "Engineer") == "No" and qa.flagged == []


# --- a serious yes is held, wherever it came from ----------------------------
@pytest.mark.parametrize("q", ["Do you have a criminal record?", "Did you previously do an internship at Acme?"])
def test_a_yes_from_a_saved_answer_a_pick_or_the_ai_is_held(qa, llm, q):
    qa.learned.save(q, "Yes", "Acme")
    assert qa.resolve(q, "select", YN, "Acme", "Engineer") == "Yes" and qa.flagged == [q]
    qa.flagged.clear()
    qa.learned.save(q, "No", "Acme")
    qa.choices.save(q, YN, "Yes", "Acme")
    assert qa.raw_answer(q, "select", YN, "Acme", "Engineer") == "Yes" and qa.flagged == [q]


def test_a_yes_from_the_ai_is_held_and_not_remembered(qa, llm):
    q = "Do you have a criminal record?"
    llm.default = ("Yes", "model")
    assert qa.resolve(q, "select", YN, "Acme", "Engineer") == "Yes"
    assert qa.flagged == [q] and qa.learned.all() == []


def test_a_no_is_never_held(qa):
    for q in WORKED + CRIMINAL:
        qa.learned.save(q, "No", "Acme")
        assert qa.resolve(q, "select", YN, "Acme", "Engineer") == "No"
    assert qa.flagged == []


def test_your_live_yes_is_kept_for_that_company_only(qa):
    q = "Do you have a criminal record?"
    qa.ask_fn = lambda *a: "Yes"
    assert qa.resolve(q, "select", YN, "Acme", "Engineer") == "Yes" and qa.flagged == []
    assert qa.learned.all() == [] and qa.confirmed.get(q, "Acme") == "Yes"
    qa.ask_fn = None
    assert qa.resolve(q, "select", YN, "Acme", "Engineer") == "Yes" and qa.flagged == []


# --- statements that say the opposite: there "Yes" is the good answer ---------
DENIALS = {
    "criminal": ["I certify that I have never been convicted of a felony.", "I have not been convicted of a crime.",
                 "I declare that I have no criminal convictions other than any treated as spent under the relevant legislation.",
                 "Can you confirm that you have not been convicted of a misdemeanor or felony?"],
    "family": ["I confirm that I have no relatives employed by Acme.", "I am not related to any current employee of Acme.",
               "Do you confirm that you do not have any family members working at Acme?"],
    "worked": ["I confirm that I have not previously worked for Acme.", "I certify that I have never been employed by Acme or its affiliates."],
}
NOT_DENIALS = CRIMINAL + FAMILY + WORKED + [
    "Do you consent to a criminal background check?", "I certify that my answers are true and complete.", "Favourite colour?",
    "I certify that I have never been convicted of a felony. Type your initials.", "I have not signed a non-compete.",
    "Please confirm whether you have not been convicted of a felony.", "If no, please confirm you have not been convicted."]


def test_which_statements_are_denials():
    assert {q: denial_kind(q, "Acme") for qs in DENIALS.values() for q in qs} == {q: k for k, qs in DENIALS.items() for q in qs}
    assert {q: denial_kind(q, "Acme") for q in NOT_DENIALS} == dict.fromkeys(NOT_DENIALS)


@pytest.fixture
def clean(cfg):
    cfg.profile["common_answers"].update(conflict_relationship="No", criminal_history="No")


@pytest.mark.parametrize("q", [q for qs in DENIALS.values() for q in qs])
def test_a_denial_is_affirmed(clean, qa, q):
    qa.learned.save(q, "No", "Acme")
    assert qa.resolve(q, "select", YN, "Acme", "Engineer") == "Yes"
    assert qa.resolve(q, "select", ["I disagree", "I agree"], "Acme", "Engineer") == "I agree"
    assert qa.resolve(q, "text", None, "Acme", "Engineer") == "Yes" and qa.flagged == []


def test_without_a_rule_a_denial_answered_no_is_held(qa):
    q = DENIALS["criminal"][0]
    qa.learned.save(q, "No")
    assert bad_answer(q) == "No" and bad_answer("Do you have a criminal record?") == "Yes" and bad_answer("Colour?") is None
    assert qa.resolve(q, "select", YN, "Acme", "Engineer") == "No" and qa.flagged == [q]
    qa.flagged.clear()
    qa.learned.save(q, "Yes")
    assert qa.resolve(q, "select", YN, "Acme", "Engineer") == "Yes" and qa.flagged == []


def test_a_rule_that_is_not_no_never_affirms_a_denial(cfg, qa):
    cfg.profile["common_answers"]["criminal_history"] = "Yes"
    qa.resolve(DENIALS["criminal"][0], "select", YN, "Acme", "Engineer")
    assert qa.flagged


# --- characters nobody can see ------------------------------------------------
@pytest.mark.parametrize("hidden", ["\u200b", "\u200d", "\u00ad", "\ufeff", "\u2060"])
def test_hidden_characters_do_not_hide_a_question(clean, qa, hidden):
    from src.apply import _clean_label
    q = f"Do you have a crim{hidden}inal rec{hidden}ord?"
    assert serious_kind(q) == "criminal" and _clean_label(q) == "Do you have a criminal record?"
    assert denial_kind(f"I have ne{hidden}ver been con{hidden}victed.") == "criminal"
    qa.learned.save(q, "Yes")
    assert qa.resolve(q, "select", YN, "Acme", "Engineer") == "Yes" and qa.flagged == [q]


# --- the confirmed store -----------------------------------------------------
def test_confirmed_store(tmp_path):
    s = ConfirmedAnswers(tmp_path / "c.json")
    assert s.save("Have you worked at Acme?", "Yes", "Acme") and s.save("Have you worked at Newco?", "Yes", "Newco")
    assert s.get("have you worked at acme", " ACME ") == "Yes" and s.get("Have you worked at Bolt?", "Bolt") is None
    assert not s.save("Q?", " ", "Acme") and not s.save("", "Yes", "Acme")
    m = next(i["match"] for i in s.all() if i["company"] == "Acme")
    assert m.startswith("confirm:") and not s.update(m, " ") and s.update(m, "No") and s.get("Have you worked at Acme?", "Acme") == "No"
    assert s.delete(m) and not s.delete(m) and len(s.all()) == 1


# --- the Needs You page ------------------------------------------------------
@pytest.fixture
def page(cfg, qa):
    c = cfg.root / "config"
    review, pending = ReviewQueue(c / "review_queue.json"), PendingQuestions(c / "pending_questions.json")

    class P:
        def hold(self, company, q, note="", options=YN):
            review.add(company=company, role="Engineer", url=f"https://x/{company}/{q[:9]}", ats="greenhouse", shot="",
                       guesses=[{"question": q, "note": note or q, "learnable": True, "options": options, "multi": False}])

        def view(self):
            return build(pending, review, qa.skip_review, qa)

        def answer(self, card, text):
            return answer_card(card, text, pending, qa)
    p = P()
    p.pending, p.qa = pending, qa
    return p


Q = "Do you have a criminal record?"


def test_one_card_per_company_and_yes_opens_only_that_one(page):
    page.qa.learned.save(Q, "Yes")
    page.hold("Acme", Q)
    page.hold("Newco", Q)
    cards = page.view()["questions"]
    assert sorted(c["company"] for c in cards) == ["Acme", "Newco"] and all(c["bad"] == "Yes" for c in cards)
    assert not any(c["saved"] for c in cards)
    assert page.answer(next(c for c in cards if c["company"] == "Acme"), "Yes")["only"] == "Acme"
    v = page.view()
    assert [c["company"] for c in v["questions"]] == ["Newco"] and [a["company"] for a in v["ready"]] == ["Acme"]


def test_no_is_saved_for_everyone_and_takes_back_a_yes(page):
    page.qa.confirmed.save(Q, "Yes", "Acme")
    page.qa.learned.save(Q, "Yes")
    page.hold("Acme", Q)
    page.hold("Newco", Q)
    page.qa.confirmed._data[0]["ts"] = "2020-01-01T00:00:00+00:00"
    page.qa.confirmed._write()
    card = next(c for c in page.view()["questions"] if c["company"] == "Acme")
    assert "only" not in page.answer(card, "No")
    v = page.view()
    assert v["questions"] == [] and len(v["ready"]) == 2
    assert page.qa.learned.get(Q) == "No" and page.qa.confirmed.all() == []


def test_a_denial_card_asks_about_no(page):
    q = DENIALS["criminal"][0]
    page.hold("Acme", q)
    c, = page.view()["questions"]
    assert c["bad"] == "No"
    assert page.answer(c, "No")["only"] == "Acme" and page.qa.learned.all() == []
    page.hold("Newco", q)
    c, = page.view()["questions"]
    assert "only" not in page.answer(c, "Yes") and page.qa.learned.get(q) == "Yes"


def test_always_guess_does_not_release_a_serious_yes(page):
    from src.serious import NEEDS_OK
    page.qa.skip_review.add(Q)
    page.hold("Acme", Q, f"{Q} (would answer 'Yes' {NEEDS_OK})")
    card, = page.view()["questions"]
    assert card["confirm"] is True


def test_a_question_only_waiting_in_the_list_is_kept_for_the_other_company(page):
    page.pending.add(Q, YN, "Acme")
    page.pending.add(Q, YN, "Newco")
    cards = page.view()["questions"]
    assert sorted(c["company"] for c in cards) == ["Acme", "Newco"]
    page.answer(next(c for c in cards if c["company"] == "Acme"), "Yes")
    assert [c["company"] for c in page.view()["questions"]] == ["Newco"]


# --- follow-ups show what they follow ----------------------------------------
def test_split_above():
    assert split_above("Worked here? (answered: No) → If yes, when?") == ("Worked here?", "No", "If yes, when?")
    assert split_above("If yes, when?") is None and split_above("A → B") is None and split_above("") is None


def test_splitting_a_giant_label_stays_quick():
    import time
    t = time.time()
    for s in (" (answered: ", "a (answered: b", ") → "):
        split_above(s * 6000)
    assert time.time() - t < .3


def test_a_follow_up_card_shows_the_question_above(page):
    page.hold("Acme", "Worked here? (answered: Yes) → If yes, when?", options=[])
    c, = page.view()["questions"]
    assert (c["above"], c["above_answer"], c["ask"], c["lost"]) == ("Worked here?", "Yes", "If yes, when?", False)


def test_an_old_follow_up_card_says_the_question_was_lost(page):
    page.hold("Acme", "If yes, when?", options=[])
    page.qa.learned.save("If yes, when?", "2019")           # the bot never uses this one
    c, = page.view()["questions"]
    assert c["lost"] is True and c["above"] == "" and c["learnable"] is False
    assert page.answer(c, "2019")["ok"] is False


def test_an_ordinary_card(page):
    page.hold("Acme", "Favourite colour?", options=[])
    c, = page.view()["questions"]
    assert (c["above"], c["lost"], c["ask"], c["bad"], c["confirm"]) == ("", False, "Favourite colour?", None, False)
