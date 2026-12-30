"""Questions that only make sense with the one above them. Wordings are from real forms."""
import pytest

from src.followups import Above, applies, is_followup, na_option, pick_above, question_with_above

YES_Q = "Have you worked for Acme or any related entities in the past?"


@pytest.mark.parametrize("q", [
    "If YES to the above question, please list the entity and dates of employment below. Do not include past compensation or benefits.",
    "**If YES to the above question, what is the current employee's name?",
    "If yes, please explain.", "If so, please specify the type of degree you plan to pursue.",
    "If not, which of the following job requirements you DO NOT meet?",
    "If no, please select your status in the US:", "If 'Other', please list.", "If other, please provide.",
    "If you answered “Yes” above to requiring visa sponsorship, what is your status?",
    "If the above answer is “yes”, could you provide details on the duration?",
    'If you selected "Two or more races", please check all racial categories',
    "If selected \"Yes' to the previous question, at what level of clearance do you currently have?",
    "If answered Yes, please provide the name of the employee who works at Heartflow.",
    "If you selected working remotely above, which state would you plan to work remotely from?",
    "If you checked any of the boxes above other than None, then please provide additional information",
    'COI 5. If you answered "yes" to Question 4, are you currently employed by the Federal Government?',
    'If you answered "No" to Question 1 and "Yes" to Question 2:',
    "If yes to having relatives employed at Acme, please list the name",
    "If 'Yes' to above, are you actively maintaining any security licenses?",
    "Please explain your answer to the previous question.",
])
def test_needs_the_question_above(q):
    assert is_followup(q)


@pytest.mark.parametrize("q", [
    "If not currently in the Chicago area, are you willing to relocate?",
    "If not local presently, are you willing to relocate to the DC/DMC area?",
    "If not 18 years old, can you furnish a state work permit?",
    "If you are not a US Citizen, are you a Permanent Resident?", "If hired, can you provide proof of citizenship?",
    "If selected for a follow-up interview, are you willing to do a trial project?",
    "If extended a job offer, will you submit to a background check?", "If Asian, please specify your background:",
    "Answer yes to attest that the answers to the above questions are factual and truthful.",
    "Voluntary Self-Identification of Veteran Status: If you believe you belong to any of the categories "
    "of protected veterans listed above, please indicate", "Are you related to an employee? If yes, please explain.",
    "Please double-check all the information provided above.", "Please only submit a PDF version of your resume above.",
    "This role requires an active Secret (or above) U.S. security clearance. Do you meet that requirement?",
    "First Name", "", "Will you now or in the future require sponsorship?", "If applicable, which US state do you reside in?",
])
def test_stands_on_its_own(q):
    assert not is_followup(q)


@pytest.mark.parametrize("label,answer,want", [
    ("If yes, please explain.", "Yes", True), ("If yes, please explain.", "No", False),
    ("If yes, please explain.", "No, I will not require sponsorship", False),
    ("If yes, please explain.", "Yes, I will require sponsorship now or in the future", True),
    ("If yes, please explain.", "I have not previously been employed", False),
    ("If yes, please explain.", "", None), ("If yes, please explain.", "Maybe", None),
    ("If yes, please explain.", "Norway", None), ("If yes, please explain.", "Notion", None),
    ("If so, when?", "No", False), ("If no, please select your status:", "Yes", False),
    ("If not, which requirements?", "No", True),
    ("If you answered 'No' to the previous question, will you require sponsorship?", "Yes", False),
    ("If the above answer is “yes”, could you provide details?", "No", False),
    ("If other, please provide.", "LinkedIn", False), ("If other, please provide.", "Other", True),
    ("If you selected \"Two or more races\", please check", "Asian", False),
    ("If you selected \"Two or more races\", please check", "Two or more races (Not Hispanic)", True),
    ("If you answered ‘Yes - Consultant or Vendor', please elaborate", "Yes - Employee", False),
    ("If Yes, at what level? (If No, please indicate N/A)", "No", False),
    ("If no, please enter your countries. If yes, please write N/A.", "Yes", False),
    ("If yes, list the dates. If no, tell us why you are interested.", "No", None),
    ("If you selected working remotely above, which state?", "Remote", None),
    ("Please explain your answer to the previous question.", "No", None),
])
def test_does_it_apply(label, answer, want):
    assert applies(label, answer) is want


def P(q, a, choice=True):
    return {"question": q, "answer": a, "choice": choice}


def test_the_question_above_is_the_nearest_real_one():
    prev = [P("Are you 18?", "Yes"), P(YES_Q, "No")]
    assert pick_above("If yes, please explain.", prev) == Above(YES_Q, "No", False)


def test_a_chain_of_follow_ups_goes_back_to_the_first_question():
    prev = [P(YES_Q, "Yes"), P("If yes, select your previous employment type?", "Other"),
            P("If yes, list the entity", "", False)]
    assert pick_above("If yes, list the dates", prev) == Above(YES_Q, "Yes", True)


def test_a_yes_no_follow_up_can_have_its_own_follow_up():
    prev = [P("Do you work in securities?", "Yes"), P("If yes, do you hold a license?", "No")]
    assert pick_above("If yes, which one?", prev).question == "If yes, do you hold a license?"


def test_question_numbers_are_looked_up():
    prev = [P("COI 4. Have you ever worked for the Government?", "No"), P("COI 5. Do you own stock?", "Yes")]
    label = 'COI 6. If you answered "yes" to Question 4, are you currently employed there?'
    assert pick_above(label, prev) == Above(prev[0]["question"], "No", False)


def test_two_numbered_conditions_must_both_hold():
    prev = [P("1. Citizen?", "No"), P("2. Resident?", "No")]
    assert pick_above('If you answered "No" to Question 1 and "Yes" to Question 2:', prev).applies is False
    prev[1]["answer"] = "Yes"
    assert pick_above('If you answered "No" to Question 1 and "Yes" to Question 2:', prev).applies is True


def test_a_number_that_is_not_on_the_form_is_never_guessed():
    assert pick_above('If you answered "yes" to Question 9, explain', [P("1. Citizen?", "No")]).applies is None


def test_nothing_above():
    assert pick_above("If yes, please explain.", []) == Above("", "", None)


def test_question_shown_and_saved_with_its_answer():
    q = question_with_above("If yes, please explain.", Above(YES_Q, "Yes", True))
    assert YES_Q in q and "Yes" in q and q.endswith("If yes, please explain.")
    assert question_with_above("If yes, please explain.", Above("", "", None)) == "If yes, please explain."


@pytest.mark.parametrize("opts,want", [
    (["Yes", "No", "N/A"], "N/A"), (["A", "Not applicable"], "Not applicable"), (["A", "None of the above"], "None of the above"),
    (["Yes", "No"], None), (["Nancy", "NAVY"], None), ([], None)])
def test_na_option(opts, want):
    assert na_option(opts) == want


# ---- answering -------------------------------------------------------------
LIST = "If yes, please list the entity."


def ask(qa, above, label=LIST, ftype="textarea", options=None, company="Acme"):
    return qa.resolve(label, ftype, options, company, "Engineer", above=above)


def test_not_applicable_is_answered_without_asking(qa, llm):
    qa.ask_fn = lambda *a: pytest.fail("must not ask")
    assert ask(qa, Above(YES_Q, "No", False)) == "N/A"
    assert ask(qa, Above(YES_Q, "No", False), ftype="select", options=["Full time", "N/A"]) == "N/A"
    assert llm.asked == [] and qa.flagged == []


def test_applicable_asks_with_both_questions_and_is_saved_for_that_pair_only(qa):
    asked = []
    qa.ask_fn = lambda q, *a: asked.append(q) or "Acme Labs, 2020"
    above = Above(YES_Q, "Yes", True)
    assert ask(qa, above) == "Acme Labs, 2020"
    assert YES_Q in asked[0] and LIST in asked[0]
    assert ask(qa, above) == "Acme Labs, 2020" and len(asked) == 1          # reused
    ask(qa, Above("Do you have relatives at Acme?", "Yes", True))
    assert len(asked) == 2                                                  # other pair: asked


def test_a_sibling_follow_up_never_gets_the_others_answer(qa):
    qa.ask_fn = lambda q, *a: "2020" if "date" in q else "Bob"
    above = Above(YES_Q * 3, "Yes", True)
    assert ask(qa, above, "If yes, please provide the name.") == "Bob"
    assert ask(qa, above, "If yes, please provide the date.") == "2020"


def test_an_old_answer_saved_without_its_question_is_not_used(qa):
    qa.learned.save(LIST, "F-1 STEM", "Other Co")
    qa.ask_fn = lambda *a: "Acme Labs"
    assert ask(qa, Above(YES_Q, "Yes", True)) == "Acme Labs"


def test_nobody_answers_it_is_held_as_a_guess(qa):
    ask(qa, Above(YES_Q, "Yes", True))
    assert len(qa.flagged) == 1 and YES_Q in qa.flagged[0]


def test_profile_keywords_do_not_hijack_a_follow_up(qa):
    qa.ask_fn = lambda *a: "Contractor"
    assert ask(qa, Above(YES_Q, "Yes", True), "If yes, please select your previous employment type?") == "Contractor"


def test_ordinary_questions_are_unchanged(qa):
    assert qa.resolve("Gender", "select", ["Male", "Female"], "Acme", "E", above=Above(YES_Q, "No", False)) == "Male"


@pytest.mark.parametrize("text", [" " * 40000 + "if", "-" * 40000 + "if", "if " * 20000, "if yes to question 1 " * 3000,
                                  "\n\t " * 15000 + "x", "“" * 40000, "if you answered " + "“" * 40000])
def test_huge_or_hostile_text_is_quick(text):
    import time
    start = time.time()
    is_followup(text)
    pick_above(text, [P(text, text)] * 3)
    na_option([text])
    assert time.time() - start < 1
