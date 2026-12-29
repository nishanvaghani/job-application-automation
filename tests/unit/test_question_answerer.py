"""Findings 4, 7, 9, 10, 12, 15 and 17: which answer a question gets."""
import pytest

YN = ["Yes", "No"]


def ask(qa, label, ftype="boolean", options=YN, company="Acme", role="Engineer"):
    return qa.resolve(label, ftype, options, company, role)


# --- 4: years in a named skill, not the career total ------------------------
@pytest.mark.parametrize("label,years", [
    ("How many years of experience do you have with Python?", "2"),
    ("Please list your years of experience with Rust", "0"),
    ("Years of experience with Go", "0"),
    ("Please list your years of experience with Java", "5"),
    ("How many years of experience do you have?", "6"),
])
def test_profile_lookup_gives_skill_years(qa, label, years):
    # Greenhouse text boxes call from_profile directly, skipping raw_answer.
    assert qa.from_profile(label) == years
    assert ask(qa, label, "text", None) == years


def test_unknown_field_is_not_given_the_career_total(qa):
    assert qa.from_profile("Years of experience in civil surveying") == ""


# --- 7: "do you live near Dallas?" ------------------------------------------
@pytest.mark.parametrize("label", [
    "Do you currently live within commuting distance of Dallas?",
    "Are you located in the DFW area?",
    "Are you currently based in Dallas, TX?",
    "Do you live in Plano or Frisco?",
    "Are you within a commutable distance of our Dallas office?",
    "Are you able to commute to Irving daily?",
    "Do you reside in the Dallas area?",
])
def test_local_questions_are_yes(qa, label):
    assert qa.local_area_answer(label, YN) == "Yes"


@pytest.mark.parametrize("label", [
    "Do you need sponsorship for a role based in Dallas?",
    "Do you have a non-compete within Dallas?",
    "Are you related to anyone based in Dallas?",
    "Do you live outside of the Dallas area?",
    "Do you live more than 50 miles from Dallas?",
    "Do you have a colleague living in Dallas?",
    "Are you interviewing with any company located in Dallas?",
    "Are you based in Austin? This team is not in Dallas.",
    "Are you currently not living in Dallas?",
])
def test_other_questions_that_mention_dallas_are_left_alone(qa, label):
    assert qa.local_area_answer(label, YN) is None


# --- 9 and 10: thresholds ---------------------------------------------------
@pytest.mark.parametrize("label,want", [
    ("Do you have 5-7 years of software experience?", "Yes"),
    ("Do you have 5 – 7 years of software experience?", "Yes"),
    ("Do you have 5 to 7+ years of software experience?", "Yes"),
    ("Do you have between 5 and 7 years of software experience?", "Yes"),
    ("Do you have five to seven years of software experience?", "Yes"),
    ("Do you have 7-10 years of software experience?", "No"),
    ("Do you have 1.5 years of experience with Python?", "Yes"),
    ("Do you have 3-5 years of experience with Python?", "No"),
    ("Do you have 7 years (5 with a Master's) of software experience?", "Yes"),
    ("Do you have at least one year of experience with Python and Rust?", "No"),
    ("Do you have at least one (1) year of experience with Python and Rust?", "No"),
    ("Do you have one or more years of experience with Java and Rust?", "No"),
    ("Do you have at least one full year of experience with Java and Rust?", "No"),
    ("Do you have 2 years of experience with at least one of Rust, Java?", "Yes"),
    ("Do you have 2 years of experience with one or more of Rust, Java?", "Yes"),
    ("Do you have at least one year of experience with Python?", "Yes"),
])
def test_experience_thresholds(qa, label, want):
    assert ask(qa, label) == want


# --- 12: company-specific essays are never shared ---------------------------
def test_why_company_essay_is_written_fresh_for_each_company(qa, llm):
    q = "Why do you want to work at our company?"
    llm.default = ("An essay", "model")
    ask(qa, q, "textarea", None, company="Stripe")
    ask(qa, q, "textarea", None, company="Plaid")
    assert [c.cacheable for c in llm.asked] == [False, False]
    assert len(qa.learned) == 0


def test_ordinary_questions_stay_cacheable(qa, llm):
    llm.default = ("Blue", "model")
    ask(qa, "What is your favourite colour?", "text", None)
    assert llm.asked[0].cacheable is True


# --- 15: "affiliate" --------------------------------------------------------
@pytest.mark.parametrize("label", [
    "Have you ever been employed by Acme or any of its affiliates?",
    "Are you a current or former employee of Acme or an affiliate?",
    "Have you previously worked for Acme or its affiliates?",
    "Do you currently work for Acme or an affiliate?",
])
def test_worked_for_an_affiliate_is_no(qa, label):
    assert qa.employer_no(label, "boolean") == "No"


@pytest.mark.parametrize("label", [
    "Do you consent to Acme and its affiliates processing your data?",
    "May Acme and its affiliates contact you about other roles?",
    "I agree to the privacy policy of Acme and its affiliates",
    "Are you authorized to work for Acme or its affiliates?",
    "I consent to sharing my employment application with affiliates",
])
def test_other_affiliate_questions_are_not_answered_no(qa, label):
    assert qa.employer_no(label, "boolean") is None


def test_affiliate_consent_question_is_affirmed(qa):
    assert ask(qa, "Do you consent to Acme and its affiliates processing your data?") == "Yes"


# --- 17: a cached answer is an answer ---------------------------------------
def test_cached_answers_are_used_without_asking_or_flagging(qa, llm):
    llm.default = ("Blue", "cache")
    asked = []
    qa.ask_fn = lambda *a: asked.append(a)
    assert ask(qa, "What is your favourite colour?", "text", None) == "Blue"
    assert asked == [] and qa.flagged == [] and len(qa.pending) == 0


def test_a_fallback_answer_is_still_flagged(qa, llm):
    ask(qa, "What is your favourite colour?", "text", None)
    assert qa.flagged == ["What is your favourite colour?"] and len(qa.pending) == 1
