"""The application's answer-resolution "brain" — extracted from GreenhouseApplier
so it can be shared by every caller that needs "given this question, what's the
answer", independent of how the field was found on the page.

Historically this logic lived inline in GreenhouseApplier (src/apply.py), and
LeverApplier/AshbyApplier subclassed it purely to reuse it (see the docstrings
at the top of lever.py/ashby.py). It's genuinely ATS-agnostic already — every
method here takes a (label, field_type, options, company, job_title)-shaped
input and returns a string; none of them touch a Playwright `page`. Moving it
into its own class means the Chrome extension bridge (src/dashboard.py's
/api/ext/* routes) can call the exact same resolution chain — profile.yaml ->
answer_bank.yaml -> learned_answers.json -> the LLM -> ask the user — that the
CLI bot already uses, so answer_bank edits, learned answers, and the guess/
review queue stay unified across every application surface instead of forking
into two brains that can drift apart.

GreenhouseApplier keeps thin delegating wrapper methods (same names, same
signatures apart from swapping a Job object for plain company/job_title
strings) so this is a behavior-preserving refactor, not a rewrite.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from .choices import ChoiceAnswers, MultiOptions, split_choices  # noqa: F401 — used by the appliers
from .followups import Above, is_followup, na_option, question_with_above
from .llm import LLM, QuestionContext
from .semantic_match_log import SemanticMatchLog
from .serious import NEEDS_OK, ConfirmedAnswers, affirm, denial_kind, is_bad, says_no, serious_kind

# Map a label to a profile.common_answers key by keyword patterns.
COMMON_PATTERNS: list[tuple[str, list[str]]] = [
    # The BROAD sponsorship wording counts any work-permit/EAD renewal as
    # sponsorship — different honest answer than the plain question, so it
    # must match FIRST (its label also contains "sponsorship"/"immigration").
    ("require_sponsorship_broad", ["work permit", "permit/ead", "ead application",
                                   "university or otherwise", "immigration or work permit",
                                   "file a petition", "petition or application",
                                   "employment-based immigration", "employment - based immigration",
                                   "immigration status on your behalf", "nonimmigrant status",
                                   "begin or continue employment", "f-1 or h-1",
                                   # comprehensive "sponsorship OR SUPPORT" wording that
                                   # lists F-1 OPT/CPT/STEM/job-portability etc.
                                   "sponsorship or support", "any type of immigration",
                                   "immigration/visa", "stem opt", "f-1 cpt", "f-1 opt",
                                   "f-1 stem", "job portability", "i-485",
                                   "employment authorization application", "immigration support"]),
    ("work_authorization", ["authorized to work", "work authorization", "legally authorized",
                            "eligible to work", "work legally", "legally work", "work authorized",
                            "authorized to work in the country", "eligible to be employed",
                            "legally eligible", "authorized to be employed", "right to work"]),
    ("require_sponsorship", ["sponsorship", "require sponsor", "visa sponsor", "immigration",
                             "require a visa", "need a visa"]),
    ("willing_to_relocate", ["relocat"]),  # stem: relocate / relocating / relocation
    ("remote_ok", ["work remotely", "remote work", "comfortable working remote"]),
    ("willing_onsite", ["willing to work from", "work from the office", "work from office",
                        "able to work from", "hybrid role", "report to the office",
                        "required to be in office",
                        "work onsite", "in-office", "based in", "onsite", "on-site",
                        "in person", "in the office", "days a week", "days per week",
                        "days/week", "based out of",
                        "able to accommodate", "commute", "hybrid", "into the office",
                        "come to the office", "office during", "days in office",
                        "days in the office", "come into the", "anchor day",
                        "work from our office", "from our offices", "from one of our offices",
                        "commit to working", "one of our offices", "able to commit",
                        "open to working in", "open to working from", "our office",
                        "working in our", "working in the office", "working from our"]),
    ("earliest_start_date", ["start date", "available to start", "earliest", "notice period"]),
    ("desired_salary", ["salary", "compensation expectation", "desired comp", "pay expectation"]),
    ("years_of_experience", ["years of experience", "years experience"]),
    ("current_company", ["current company", "current employer", "present employer"]),
    ("current_title", ["current position", "current title", "current role", "current job title",
                       "present position", "present title", "position/title", "job title"]),
    ("how_did_you_hear", ["how did you hear", "how did you first learn", "how did you learn",
                          "where did you hear", "learn about"]),
    ("sms_consent", ["text message", "text messaging", "sms", "receive texts", "receive text",
                     "text updates", "message updates", "open to text"]),
    # referral BEFORE previously_employed: "referred by a current employee" must
    # route to referral, not previously_employed (both mention 'current employee').
    ("referral", ["referred by", "were you referred", "employee referral", "referral from",
                  "anyone refer you", "who referred"]),
    ("previously_employed", ["previously been employed", "previously employed", "been employed at",
                             "been employed by", "worked here before", "ever worked for", "ever been employed",
                             "previously worked", "history with", "current or former",
                             "former employee", "current employee", "employee, intern",
                             "vendor, contractor", "ever worked at", "ever been employed by",
                             "applied before", "previously applied", "applied to this",
                             "prior application", "applied in the past"]),
    # --- additional boilerplate screening (added per request) ---------------
    ("legal_age", ["18 years", "at least 18", "18 years of age", "legal working age",
                   "old enough to work", "of legal age", "over 18", "age of 18"]),
    ("background_check", ["background check", "background screen", "background investigation",
                          "consent to a background", "criminal background"]),
    ("drug_test", ["drug test", "drug screen", "drug screening", "pre-employment drug",
                   "drug and alcohol"]),
    ("security_clearance", ["security clearance", "active clearance", "hold a clearance",
                            "secret clearance", "ts/sci", "top secret", "active security"]),
    ("us_citizen", ["u.s. citizen", "us citizen", "united states citizen",
                    "citizen of the united states", "are you a citizen", "citizenship status"]),
    ("willing_travel", ["willing to travel", "able to travel", "comfortable traveling",
                        "comfortable with travel", "travel requirement", "% travel",
                        "percent travel", "travel up to", "open to travel"]),
    ("accommodation", ["require an accommodation", "need an accommodation", "reasonable accommodation",
                       "request an accommodation", "accommodation to participate",
                       "accommodation during"]),
    ("driver_license", ["driver's license", "drivers license", "valid driver", "driver license",
                        "valid license to drive"]),
    ("currently_employed", ["currently employed", "presently employed"]),
    ("export_controls", ["export control", "u.s. person", "us person status"]),
    ("agreement_noncompete", ["agreement with a former", "former employer/third party", "non-compete",
                              "noncompete", "restrictive covenant", "subject to any agreement"]),
    ("conflict_relationship", ["personal/familial", "familial relationship", "personal or familial",
                               "relationships (current", "any personal/familial",
                               "conflict of interest"]),
    # Background / eligibility screening — answered from common_answers
    # in the profile. Distinctive phrases so they don't collide with other questions.
    ("criminal_history", ["unlawful user", "addicted to", "controlled substance", "narcotic",
                          "depressant, stimulant", "fugitive from justice", "fugitive",
                          "convicted of a felony", "ever been convicted", "criminal conviction",
                          "convicted of a crime", "pleaded guilty", "under indictment",
                          "indicted for", "dishonorably discharged", "renounced your citizenship",
                          "adjudicated mentally", "committed to a mental institution",
                          "subject to a restraining order", "domestic violence"]),
    ("state", ["state or canadian province", "u.s. state", "us state", "which state",
               "state of residence", "state/province", "state you reside"]),
    ("pronouns", ["pronoun"]),
    ("country", ["country"]),
    ("sexual_orientation", ["sexual orientation"]),
    # "transgender" contains the substring "gender" — must match before it.
    ("transgender", ["transgender", "lgbt"]),
    ("gender", ["gender"]),
    ("hispanic_latino", ["hispanic", "latino"]),  # must precede race_ethnicity
    ("race_ethnicity", ["race", "racial", "ethnic"]),  # "ethnic" also covers "ethnicity"
    ("veteran_status", ["veteran", "military"]),
    ("disability_status", ["disability"]),
    # Education — kept LAST: "university"/"degree" are common words; every more
    # specific pattern above (e.g. "…sponsored by an employer, university or
    # otherwise") must get first claim on its label.
    ("school", ["school", "university"]),
    ("degree", ["degree", "highest level of education", "level of education", "education level",
                "highest education"]),
    ("discipline", ["discipline", "field of study", "major", "area of study"]),
]

# The profile answer for each kind of serious question (family_rule() has the third).
_RULES = {"worked": "previously_employed", "criminal": "criminal_history"}

_NTH_DEGREE_RE = re.compile(r"\b(?:first|second|third|fourth|1st|2nd|3rd|4th)[- ]degree\b")
# "major" is also in "majority" and "a major cloud platform": only these ask for yours.
_MAJOR_RE = re.compile(r"^\W*(?:\w+\W+)?majors?\b\W*(?:$|\(|in\b|or\b|and\b|field|area)|\byour (?:\w+ )?majors?\b"
                       r"|\b(?:degree|college|university|academic|undergraduate|graduate|school) majors?\b")

# Map a label to a standard profile field.
STANDARD_PATTERNS: list[tuple[str, list[str]]] = [
    ("full_name", ["full name", "legal name", "full legal name", "your name"]),
    ("first_name", ["first name", "preferred name", "preferred first name", "legal first name"]),
    ("last_name", ["last name"]),
    ("email", ["email"]),
    ("phone", ["phone"]),
    ("linkedin", ["linkedin"]),
    ("github", ["github"]),
    ("portfolio", ["website", "portfolio", "personal site"]),
    ("location_city", ["current location", "current city", "city, state", "city/state",
                       "city and state", "location (city", "what city", "which city",
                       "where are you located", "city you reside",
                       "city of residence"]),  # NOT bare "city" (matches "ethniCITY")
]


# Skills recognised inside "N years of experience with X" questions. The years
# for each come from profile.yaml `skill_years`; a skill found here but not
# listed there counts as 0. "Go" is matched case-sensitively on the raw label.
_SKILL_PATTERNS = {
    "java": r"\bjava\b", "spring boot": r"\bspring(?: ?boot)?\b", "python": r"\bpython\b",
    "flask": r"\bflask\b", "javascript": r"\bjavascript\b|\bjs\b(?<!\.js)", "typescript": r"\btypescript\b",
    "sql": r"\bsql\b", "node.js": r"\bnode(?:\.?js)?\b", "react": r"\breact(?:\.?js)?\b(?! ?-?native)",
    "redux": r"\bredux\b", "hibernate": r"\bhibernate\b|\bjpa\b", "kafka": r"\bkafka\b",
    "postgresql": r"\bpostgres(?:ql)?\b", "mysql": r"\bmysql\b", "mongodb": r"\bmongo(?:db)?\b",
    "redis": r"\bredis\b", "aws": r"\baws\b|\bamazon web services\b", "docker": r"\bdocker\b",
    "kubernetes": r"\bkubernetes\b|\bk8s\b", "terraform": r"\bterraform\b", "jenkins": r"\bjenkins\b",
    "microservices": r"\bmicroservices?\b", "distributed systems": r"\bdistributed systems?\b",
    # Not on the resume -> 0 unless added to skill_years.
    "golang": r"\bgolang\b", "rust": r"\brust\b", "ruby": r"\bruby\b|\brails\b", "c#": r"\bc ?#",
    ".net": r"\.net\b", "c++": r"\bc\+\+", "scala": r"\bscala\b", "elixir": r"\belixir\b",
    "kotlin": r"\bkotlin\b", "swift": r"\bswift(?:ui)?\b", "ios": r"\bios\b", "android": r"\bandroid\b",
    "react native": r"\breact ?-?native\b", "angular": r"\bangular(?:js)?\b", "vue": r"\bvue(?:\.?js)?\b",
    "azure": r"\bazure\b", "gcp": r"\bgcp\b|\bgoogle cloud\b", "salesforce": r"\bsalesforce\b|\bapex\b",
    "django": r"\bdjango\b", "nestjs": r"\bnest\.?js\b", "next.js": r"\bnext\.?js\b",
    "snowflake": r"\bsnowflake\b", "databricks": r"\bdatabricks\b", "spark": r"\b(?:py)?spark\b",
}
# Lists where knowing ONE of the skills is enough.
# ("at least one YEAR with A and B" is a length of time, not a choice of skill.)
_ANY_OF_RE = re.compile(
    r"\be\.g\.|\bsuch as\b|\b(?:at least one|one or more)\b(?!\W+(?:1\W+)?(?:\w+\W+)?years?\b)")
_OR_RE = re.compile(r"\bor\b(?! more)")
# A skill used in one of these fields is a different question from the skill
# alone ("Python for hardware control") — leave it to saved answers / the LLM.
_NICHE_FIELD_RE = re.compile(
    r"\bhardware\b|\bembedded\b|\brobot|\bfirmware\b|\bmachine learning\b|\bdata (?:architecture|science)\b")
# "N years of <only these words> experience" is about total experience.
_GENERAL_EXPERIENCE_WORDS = frozenset(
    "a an the of in as and or with your our you have do how many years year more plus at least "
    "minimum over between than total overall professional relevant related prior previous full time fulltime "
    "part hands on work working industry job practical paid commercial solid recent direct directly "
    "experience experiences expertise software engineer engineers engineering developer development "
    "developing developers building backend back end fullstack stack full programming coding computer "
    "professionally production applications application systems excluding including internships "
    "internship academics education bootcamp not do include this response please currently possess "
    "master masters bachelor bachelors degree are is there similar role roles position required for to be by we i s does it if so".split())
_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                 "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15}

# Dallas-Fort Worth places, for "do you currently live near X?" gates.
_LOCAL_AREA_RE = re.compile(
    r"\b(?:dallas|dfw|fort worth|plano|frisco|irving|richardson|carrollton|addison|garland|"
    r"mckinney|allen, tx|grapevine|lewisville|las colinas)\b")
# The candidate must be the one living/commuting there: "Do you live near X?",
# not "Do you know anyone based in X?". Only adverbs may sit in between.
_LIVES_NEAR_RE = re.compile(
    r"\b(?:do|are|can|will|would) you\b"
    r"(?:\s+(?:currently|presently|now|already|physically|permanently|either|also|able to|willing to|"
    r"open to))*\s+(?:live|living|located|based|reside|residing|local|within|commute|commuting)\b"
    r"[^.?!]{0,80}?(?=" + _LOCAL_AREA_RE.pattern + ")")
_NOT_ABOUT_LIVING_RE = re.compile(
    r"\bsponsor|\bnon-? ?compet|\brestrict|\brelat(?:ed|ive|ion)|\bfamily\b|\boutside\b|\bmore than\b|"
    r"\baway from\b|\bfar from\b")
# "worked for <company> or its affiliates", as opposed to a consent sentence
# that merely mentions affiliates.
_AFFILIATE_EMPLOYMENT_RE = re.compile(
    r"\b(?:been|ever|previously|currently|presently|formerly) (?:been )?(?:employed|work(?:ed|ing)?|"
    r"interned|contracted)\b|\bemployee\b|\bdo you (?:currently |now )?work\b|\b(?:employment|contractor) "
    r"(?:with|by|for|at|of)\b")
_CONSENT_RE = re.compile(
    r"\bconsent|\bagree\b|\backnowledge|\bprivacy\b|\bprocess|\bcontact|\bshar(?:e|ing)\b|"
    r"\bauthoriz|\beligib|\bsponsor")
_NUM = r"\d+(?:\.\d+)?"
_YEAR_RANGE_RE = re.compile(
    rf"(?:({_NUM})\s*(?:-|–|—|to)\s*{_NUM}|between ({_NUM}) and {_NUM})"
    r"(?=\s*(?:\+|or more|plus)?\s*years?\b)")


def _norm(text: str) -> str:
    # Typographic apostrophes ("Master's degree") are a different character
    # than the straight one profile.yaml is typed with — without folding them
    # together, "Master's Degree" never even substring-matches "Master's
    # degree or international equivalent" (see the Scout Motors incident).
    t = (text or "").replace("’", "'").replace("‘", "'")
    return re.sub(r"\s+", " ", t).strip().lower()


def _is_yes_no_options(options) -> bool:
    """True if a field's options ARE the boolean choice itself (e.g. ["Yes",
    "No"]), as opposed to a dropdown of degree names, experience-year bands,
    etc. Gates degree_gate_answer/experience_threshold_answer below so they
    only fire on genuine Yes/No gate questions, never on a real "what's your
    highest degree"/"how many years" selector."""
    if not options:
        return False
    norm = {_norm(o) for o in options}
    return {"yes", "no"} <= norm and len(norm) <= 3


# Degree-level ranking used by degree_gate_answer to compare a "Do you have
# a Bachelor's degree or higher-level degree?" style Yes/No gate against the
# profile's actual highest degree — short forms use \b so "bs"/"ms" don't
# match inside unrelated words (e.g. "jobs").
_DEGREE_LEVELS: list[tuple[int, tuple[str, ...]]] = [
    (5, (r"\bphd\b", r"\bph\.d\b", r"\bdoctorate\b", r"\bdoctoral\b")),
    (4, (r"master'?s?\b", r"\bmba\b", r"\bms\b", r"\bm\.s\.?\b")),
    (3, (r"bachelor'?s?\b", r"\bbs\b", r"\bba\b", r"\bb\.s\.?\b", r"\bbeng\b")),
    (2, (r"associate'?s?\b",)),
    (1, (r"high school", r"\bged\b")),
]


def _mentioned_degree_ranks(text: str) -> list[int]:
    n = _norm(text)
    return [rank for rank, pats in _DEGREE_LEVELS if any(re.search(p, n) for p in pats)]


def _degree_rank_of(text: str) -> int:
    ranks = _mentioned_degree_ranks(text)
    return max(ranks) if ranks else 0


# US state full-name <-> 2-letter-code aliases — a full name ("Texas") never
# text-matches a bare-abbreviation-only dropdown ("TX"), or vice versa, so it
# fell through every generic match and defaulted to options[0]/"Other" (see
# the LightFeather/WestMonroe/SMX "State" field incidents).
_US_STATE_ABBR = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar",
    "california": "ca", "colorado": "co", "connecticut": "ct", "delaware": "de",
    "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id",
    "illinois": "il", "indiana": "in", "iowa": "ia", "kansas": "ks",
    "kentucky": "ky", "louisiana": "la", "maine": "me", "maryland": "md",
    "massachusetts": "ma", "michigan": "mi", "minnesota": "mn",
    "mississippi": "ms", "missouri": "mo", "montana": "mt", "nebraska": "ne",
    "nevada": "nv", "new hampshire": "nh", "new jersey": "nj",
    "new mexico": "nm", "new york": "ny", "north carolina": "nc",
    "north dakota": "nd", "ohio": "oh", "oklahoma": "ok", "oregon": "or",
    "pennsylvania": "pa", "rhode island": "ri", "south carolina": "sc",
    "south dakota": "sd", "tennessee": "tn", "texas": "tx", "utah": "ut",
    "vermont": "vt", "virginia": "va", "washington": "wa",
    "west virginia": "wv", "wisconsin": "wi", "wyoming": "wy",
    "district of columbia": "dc", "puerto rico": "pr",
}


def _option_band(o: str) -> tuple[float, float] | None:
    """Parse a range-style dropdown option ('3-5 years', '5+ years', 'Less
    than 1 year', 'No experience') into a (lo, hi) numeric band. None if the
    option isn't shaped like a numeric experience band at all."""
    on = _norm(o)
    if "no experience" in on or on in ("none", "0", "0 years"):
        return (0.0, 0.0)
    m = re.match(r"less than (\d+(?:\.\d+)?)", on)
    if m:
        return (0.0, float(m.group(1)) - 0.01)
    # "1–3 years"/"3–5 years" use an EN DASH, not a hyphen (real-world ATS
    # option text, not markdown) — missing it meant only the edge-case bands
    # ("No experience", "15+ years") parsed at all, and the qualifying-band
    # fallback below degenerated into a tie at lo=0 that "No experience" won
    # (see the Scout Motors incident).
    m = re.match(r"(\d+(?:\.\d+)?)\s*(?:-|–|—|to)\s*(\d+(?:\.\d+)?)", on)
    if m:
        return (float(m.group(1)), float(m.group(2)))
    m = re.match(r"(\d+(?:\.\d+)?)\s*\+", on)
    if m:
        return (float(m.group(1)), float("inf"))
    m = re.match(r"^(\d+(?:\.\d+)?)\s*years?$", on)
    if m:
        v = float(m.group(1))
        return (v, v)
    return None


def _range_snap(value: str, options: list[str]) -> str | None:
    """A bare number ('5') never text-matches range-style options like '3-5
    years' or '5+ years' (the option text is never just the digit) — every
    generic matching strategy in snap_to_option scores 0 and falls through to
    safe_default, which then picks options[0] (usually 'No experience', the
    single worst-possible answer for someone with real experience). Parses
    `value` as a plain number of years and, when the option list is clearly a
    set of experience bands, returns the band that actually contains it (or
    the highest band the candidate qualifies for, if none matches exactly).
    None if `value` isn't a bare number or the options don't look banded."""
    v = _norm(value).replace(",", "")
    m = re.match(r"^(\d+(?:\.\d+)?)\s*\+?\s*(?:years?)?$", v)
    if not m:
        return None
    num = float(m.group(1))
    bands = [(o, _option_band(o)) for o in options]
    bands = [(o, b) for o, b in bands if b is not None]
    if len(bands) < 2:          # not really a banded-experience dropdown
        return None
    for o, (lo, hi) in bands:
        if lo <= num <= hi:
            return o
    qualifying = [(o, lo) for o, (lo, hi) in bands if lo <= num]
    if qualifying:
        return max(qualifying, key=lambda t: t[1])[0]
    return min(bands, key=lambda t: t[1][0])[0]


# Date-picker widgets (react-datepicker etc.) usually expose no real question —
# just placeholder text like "Pick date...". These are asking for your earliest
# START DATE. Recognize the common phrasings so they're answered dynamically
# (see dynamic_start_date) instead of falling into the generic learned-answer
# cache, where a literal date would go stale and could get fuzzy-matched onto an
# unrelated date question on a different form.
_START_DATE_HINTS = ("start date", "earliest start", "available to start", "when can you start",
                     "when would you be available to start", "expected start", "pick date",
                     "select date", "choose date", "select a date", "pick a date")
_START_DATE_EXCLUDE = ("birth", "graduat", "employ", "interview")

_LITERAL_DATE_RE = re.compile(
    r"^\s*(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}"       # 07/22/2026, 7-22-26
    r"|\d{4}-\d{1,2}-\d{1,2}"                     # 2026-07-22
    r"|[A-Za-z]+\s+\d{1,2},?\s+\d{4})\s*$"       # July 22, 2026
)


def _is_literal_date(answer: str) -> bool:
    """True if `answer` is a hardcoded calendar date rather than a durable fact —
    those must never be cached in learned_answers.json (see _START_DATE_HINTS)."""
    return bool(_LITERAL_DATE_RE.match(answer or ""))


_HISTORY_DATE_SUBFIELDS = ("start date month", "start date year", "end date month", "end date year")


def _is_history_date_subfield(label: str) -> bool:
    """"Start date month"/"End date year" (Education/Employment-history date-
    range widgets) never have ONE durable answer — a different past job or
    degree has a different month every time — so this must never be learned/
    cached OR read from the cache, or a value correct for one entry (or wrong
    from before this shape was even guarded) keeps getting replayed onto every
    future one regardless of any resolution-logic fix (see the emslinqinc
    recurrence: the cache short-circuited dynamic_start_date/from_profile's
    fixes entirely)."""
    n = _norm(label)
    return any(p in n for p in _HISTORY_DATE_SUBFIELDS)


# Many EEO forms fold "Hispanic or Latino" in as ONE option of a single combined
# race radio group, alongside White/Black/Asian/etc. — every OTHER option is
# suffixed "(Not Hispanic or Latino)". snap_to_option's generic negation-polarity
# guard treats that suffix as negating the answer's intent, so a non-negated
# value like "South Asian" gets filtered away from every one of those options
# and ties out to whichever happens to be listed first (typically "White") —
# see _is_omb_race_options / snap_race_option. Ordered longest/most-specific
# phrase first so e.g. "american indian" is checked before the bare "indian"
# it contains.
_RACE_OPTION_ALIASES = (
    ("american indian", "american indian"), ("alaska native", "american indian"),
    ("native american", "american indian"),
    ("native hawaiian", "native hawaiian"), ("pacific islander", "native hawaiian"),
    ("two or more races", "two or more"), ("multiracial", "two or more"),
    ("mixed race", "two or more"),
    ("african american", "black"), ("black", "black"),
    ("south asian", "asian"), ("east asian", "asian"), ("southeast asian", "asian"),
    ("chinese", "asian"), ("indian", "asian"), ("asian", "asian"),
    ("hispanic", "hispanic or latino"), ("latino", "hispanic or latino"),
    ("latina", "hispanic or latino"),
    ("white", "white"), ("caucasian", "white"),
    ("decline", "decline"), ("prefer not", "decline"),
)


def _is_omb_race_options(options: list[str]) -> bool:
    """True if `options` is the combined OMB race radio group described above."""
    n_opts = [_norm(o) for o in options]
    has_plain_hispanic = any(o == "hispanic or latino" for o in n_opts)
    qualified = sum(1 for o in n_opts if "not hispanic or latino" in o)
    return has_plain_hispanic and qualified >= 3


# Anti-bot honeypot questions ("If you are a human, type ALAN below…", "enter the
# word BANANA to confirm…") — see bot_check_answer.
_BOT_CHECK_RE = re.compile(
    r"\b(?:type|enter)\s+(?:the\s+word\s+)?[\"'“]?([A-Za-z0-9]{2,20})[\"'”]?\s+"
    r"(?:below|above|here|in\s+the\s+box)\b",
    re.IGNORECASE,
)

# "Why do you want to work here?" style prompts — see is_why_company_question.
_WHY_COMPANY_HINTS = (
    "why do you want to work at", "why do you want to work for",
    "why do you want to join", "are you interested in working at",
    "are you interested in working for", "are you interested in joining",
    # "interests/excites/draws/attracts you" (not anchored to a leading "what" —
    # adverbs like "specifically" commonly sit in between and would break a
    # "what interests you" substring match) covers "What specifically interests
    # you about working at Sleeper?" and similar real-world phrasings.
    "interests you about working", "interests you about", "excites you about working",
    "excites you about", "draws you to", "attracts you to", "why this company",
    "why us?", "why us,", "why our company", "would you like to work at",
    "would you like to work for",
)

# Glue words that must never drive an option match ("company" matches "at the
# company", "the company's"… — never the distinguishing word of an option).
_STOPWORDS = {"or", "and", "the", "a", "an", "of", "to", "in", "for", "you",
              "your", "yourself", "i", "am", "my", "me", "do", "please",
              "with", "most", "identify", "consider", "be", "as", "company",
              "at", "someone",
              # Formal ISO country-name filler ("Bolivia (Plurinational State
              # of)", "Micronesia (Federated States of)"...) — generic enough
              # that matching on them alone against a raw "United States"
              # produces a confident-looking but nonsense match on a huge
              # enumerated list (see snap_to_option token overlap). Doesn't
              # include "united"/"kingdom"/"islands" etc — those ARE the
              # distinguishing word for real countries (United Kingdom, Cayman
              # Islands...) and must keep counting.
              "state", "states", "republic", "territory", "province",
              "plurinational", "federated"}


def _negated(s: str) -> bool:
    return bool(re.search(r"\b(not|non|never|don't|do not)\b", s))


class QuestionAnswerer:
    """Given a screening question (label + field type + options) plus the
    company/role being applied to, resolve the best answer: standard field ->
    common-pattern profile field -> custom Q&A -> consent auto-affirm ->
    learned answer -> answer_bank -> the LLM -> ask the user (if wired) ->
    a safe flagged guess. Entirely decoupled from any browser/DOM — the
    caller is responsible for finding the field and typing the return value
    in, whether that's Playwright (GreenhouseApplier and its Lever/Ashby
    subclasses) or a Chrome extension's content script (src/dashboard.py's
    /api/ext/* routes)."""

    def __init__(self, cfg, llm: LLM, learned, pending, answer_bank, skip_review,
                 ask_fn=None, flag_guess_cb=None):
        self.cfg = cfg
        self.llm = llm
        self.profile = cfg.profile
        self.common = cfg.profile.get("common_answers", {})
        self.learned = learned
        self.pending = pending
        self.answer_bank = answer_bank
        self.skip_review = skip_review
        # callable(question, options, company, role) -> str | None
        self.ask_fn = ask_fn
        # callable(question, note, learnable=True, options=None) -> None
        self.flag_guess_cb = flag_guess_cb
        # How often the paraphrase-matching LLM fallback actually fires, and
        # its hit rate — self-contained (built from cfg.root, no new
        # constructor argument) so every existing caller gets this for free.
        self.semantic_log = SemanticMatchLog(cfg.root / "config" / "semantic_match_log.json")
        # Your picks from one form's own choices: they win over every rule below.
        self.choices = ChoiceAnswers(cfg.root / "config" / "choice_answers.json")
        # Your answers to serious questions (see serious.py), each for one company.
        self.confirmed = ConfirmedAnswers(cfg.root / "config" / "confirmed_answers.json")

    def _flag_guess(self, question: str, note: str, learnable: bool = True,
                     options: list[str] | None = None, must: bool = False) -> None:
        """must: hold it even if you chose "Always guess this" for the question."""
        if self.flag_guess_cb:
            self.flag_guess_cb(question, note, learnable=learnable, options=options, must=must)

    # ------------------------------------------------------------------ serious questions
    def _hold_serious_yes(self, label: str, answer: str, options, company: str) -> str:
        """`answer`, held for you if it is a serious one ("Yes" to a criminal record) you didn't confirm for this company."""
        if is_bad(label, answer, company) and not self.confirmed.get(label, company):
            self._flag_guess(label, f"{label} (would answer '{answer[:40]}' {NEEDS_OK}", options=options, must=True)
        return answer

    def _spreads(self, label: str, answer: str, company: str) -> bool:
        """May this answer be reused at other companies? Not a serious one."""
        return not is_bad(label, answer, company)

    def family_rule(self) -> str:
        """What your profile says about relatives and friends at the company."""
        return (str(self.common.get("conflict_relationship", "") or "").strip()
                or self.from_custom("do you have any relatives currently employed by this company"))

    # ------------------------------------------------------------------ small gates
    def consent_answer(self, label: str, options) -> str | None:
        """Acknowledgement / consent / privacy questions — auto-affirm (never ask).
        Picks the affirmative option, or a 'Yes' for a free-text acknowledgement."""
        n = _norm(label)
        triggers = ("acknowledge", "consent", "read and understand", "privacy policy",
                    "terms and conditions", "i agree", "i certify", "i confirm",
                    "i have read", "agree to the", "accept the", "recruitment privacy",
                    "hereby authorize", "hereby release", "hereby certify")
        if not any(t in n for t in triggers):
            return None
        if options:
            for o in options:
                on = _norm(o)
                if any(k in on for k in ("acknowledge", "agree", "confirm", "yes",
                                         "accept", "i have read", "i understand", "i certify")):
                    return o
            return options[0]
        return "Yes, I acknowledge and agree."

    def employer_no(self, label: str, ftype: str) -> str | None:
        """'Are you / have you been employed with <this company> or its affiliates?',
        'Are you an employee of <X>?', 'worked at <X>?' → No. You don't apply
        to your current employer, so for any applying company the answer is No. Told apart
        from the general 'Are you currently employed?' (Yes) by the with/of/affiliate
        signal. Skips family questions (handled separately)."""
        n = _norm(label)
        if "family" in n or "relative" in n:
            return None
        if ("affiliate" in n and _AFFILIATE_EMPLOYMENT_RE.search(n) and not _CONSENT_RE.search(n)):
            return "No"
        strong = ("employed with", "employee of", "been employed with",
                  "former employee", "current or former employee", "work for us",
                  "worked for us", "employed by us")
        weak = ("worked at", "previously worked", "ever worked")
        if any(s in n for s in strong):
            return "No"
        if ftype != "textarea" and any(s in n for s in weak):
            return "No"
        return None

    def snap_race_option(self, value: str, options: list[str]) -> str | None:
        """Resolves a race/ethnicity answer (e.g. "South Asian") directly to its
        OMB race option (e.g. "Asian (Not Hispanic or Latino)") when `options` is
        the combined race radio group — bypassing snap_to_option's generic
        negation-polarity guard entirely for this shape (see _RACE_OPTION_ALIASES)."""
        if not _is_omb_race_options(options):
            return None
        v = _norm(value)
        for phrase, want in _RACE_OPTION_ALIASES:
            if phrase not in v:
                continue
            for o in options:
                no = _norm(o)
                if want == "hispanic or latino" and no == "hispanic or latino":
                    return o
                if want == "decline" and "decline" in no:
                    return o
                if want not in ("hispanic or latino", "decline") and want in no \
                        and "not hispanic or latino" in no:
                    return o
        return None

    def snap_to_option(self, value: str, options: list[str], question: str = "") -> str:
        """Map a free-form answer to the closest available option text, or the
        safest guess (flagged for review) if nothing matches confidently."""
        confident = self.snap_to_option_confident(value, options)
        if confident is not None:
            return confident
        return self.safe_default(options, value, question)

    def snap_to_option_confident(self, value: str, options: list[str]) -> str | None:
        """Same matching as snap_to_option, but None (never a guess) when
        nothing matches confidently — lets resolve() try the LLM against the
        REAL option list before falling back to a blind guess."""
        if len(options) == 1:
            # A single real choice (placeholder "Select..." is already
            # filtered out by the caller) isn't a guess at all — it's the
            # only possible answer (e.g. a lone "I agree" on a certification
            # statement). Flagging it as uncertain just holds back an
            # otherwise-correct application for no reason.
            return options[0]
        race = self.snap_race_option(value, options)
        if race:
            return race
        v = _norm(value)
        decline_hints = ("decline", "prefer not", "not to say", "do not wish",
                         "don't wish", "rather not", "wish not", "not to answer")
        if not v:
            return None
        for o in options:                       # exact
            if _norm(o) == v:
                return o
        # Exact match ignoring punctuation/spacing — e.g. a saved "H1-B" against
        # a form's "H-1B"/"H1B" option, or "Ph.D." against "PhD". Still a
        # full-string match (not fuzzy on content), just tolerant of how the
        # same code/term happens to be typeset by different companies. Without
        # this, a genuinely correct saved answer failed to snap here, fell to
        # the LLM re-pick below, and a wrong pick then overwrote the correct
        # saved answer on every future occurrence (see the visa-type
        # sponsorship-dropdown incident).
        v_alnum = re.sub(r"[^a-z0-9]", "", v)
        if v_alnum:
            for o in options:
                if re.sub(r"[^a-z0-9]", "", _norm(o)) == v_alnum:
                    return o
        ranged = _range_snap(value, options)    # bare years-number vs. "3-5 years" bands
        if ranged:
            return ranged
        # Country aliases — "United States" ↔ USA / US / U.S.A. / United States of America.
        _US = {"unitedstates", "usa", "us", "unitedstatesofamerica", "america"}
        if re.sub(r"[^a-z]", "", v) in _US:
            for o in options:
                if re.sub(r"[^a-z]", "", _norm(o)) in _US:
                    return o
        if v in _US_STATE_ABBR or v in _US_STATE_ABBR.values():
            abbr = _US_STATE_ABBR.get(v, v)
            full = next((f for f, a in _US_STATE_ABBR.items() if a == abbr), None)
            for o in options:
                on = _norm(o)
                if on == abbr or on == full:
                    return o
        if any(h in v for h in decline_hints):   # "decline / prefer not to say" intent
            for o in options:
                if any(h in _norm(o) for h in decline_hints):
                    return o
        head = re.sub(r"[^a-z]", "", v.split(" ")[0]) if v else ""
        if head in ("yes", "no"):               # yes/no questions
            for o in options:
                if _norm(o) == head or _norm(o).startswith(head + " "):
                    return o
            for o in options:                   # word boundary: "no" ≠ "NOW or in the future…"
                if re.match(rf"{head}\b", _norm(o)):
                    return o
        v_neg = (head == "no") if head in ("yes", "no") else _negated(v)
        # Substring containment BEFORE token-overlap scoring: a full-string
        # match ("master's degree" fully inside "master's degree or
        # international equivalent") is a far stronger signal than shared-word
        # scoring below, which ties every "...degree..." option (Bachelor's,
        # Master's, even "no degree") at the same score and silently keeps
        # whichever came first (see the Scout Motors education-level bug).
        for o in options:
            no = _norm(o)
            if len(no) > 2 and len(v) > 2 and (v in no or no in v) and _negated(no) == v_neg:
                return o
        # Token overlap (with prefix match). Stopwords don't count — "Not
        # Hispanic or Latino" must NOT match "American Indian OR Alaska Native"
        # on the word "or". Polarity must agree: a negated answer can't snap to
        # a non-negated option and vice versa. A leading Yes/No fixes the
        # answer's polarity outright: "Yes, I am authorized … and do NOT
        # require sponsorship" is affirmative despite the "not" in its tail.
        vt = [t for t in v.split() if t and t not in _STOPWORDS]
        if not v_neg:
            # Affirmative answer: don't let a negated tail ("…and do NOT
            # require sponsorship") lend its tokens to a "…require sponsorship"
            # option — only count tokens before the first negation.
            m = re.search(r"\b(not|no|never|don't|do not)\b", v)
            if m:
                vt = [t for t in v[:m.start()].split()
                      if t and t not in _STOPWORDS] or vt
        best, score = None, 0
        for o in options:
            no = _norm(o)
            if _negated(no) != v_neg:
                continue
            ot = [t for t in no.split() if t not in _STOPWORDS]
            s = sum(
                1 for a in vt
                if any(a == c or (len(a) >= 4 and len(c) >= 4
                                  and (a.startswith(c) or c.startswith(a))) for c in ot)
            )
            if s > score:
                best, score = o, s
        if best and score > 0:
            return best
        if v_neg:                               # negated answer, no overlap…
            for o in options:                   # …prefer plain "No"
                if _norm(o) == "no":
                    return o
            for o in options:                   # …then any negated / none option
                if _negated(_norm(o)) or "none" in _norm(o):
                    return o
        return None    # nothing matched confidently

    def safe_default(self, options: list[str], value: str = "", question: str = "") -> str:
        """Safest option when we can't confidently answer: decline/prefer-not →
        none/other → 'No' (screening-safe) → first option. Always flagged as a
        guess so the review pause surfaces it."""
        decline_hints = ("decline", "prefer not", "not to say", "do not wish",
                         "don't wish", "rather not", "wish not", "not to answer")
        pick = None
        for o in options:
            if any(h in _norm(o) for h in decline_hints):
                pick = o
                break
        if pick is None:
            for o in options:
                # Substring, not exact equality — real forms phrase this as
                # "None/Not applicable", "N/A - none apply", etc. (see the Torc
                # citizenship gate, where an exact-only check missed "None/Not
                # applicable" and fell all the way to a false "I am a U.S.
                # Citizen or Legal Permanent Resident" claim on an export-
                # control compliance question).
                on = _norm(o)
                if "none" in on or on in ("other", "other source", "n/a", "not applicable"):
                    pick = o
                    break
        if pick is None:
            for o in options:                   # affirmatives are the dangerous failure
                if _norm(o) == "no" or _norm(o).startswith("no,") or _norm(o).startswith("no "):
                    pick = o
                    break
        if pick is None:
            pick = options[0]
        note = f"{question} (guessed '{pick[:40]}')" if question \
            else f"(guessed '{pick[:40]}'){' for ' + value[:50] if value else ''}"
        self._flag_guess(question or note, note, learnable=bool(question), options=options)
        return pick

    # ------------------------------------------------------------------ answer resolution
    def record_qa(self, label: str, ftype: str, answer: str, company: str,
                  cache: bool = True) -> None:
        """Persist a resolved SCREENING answer (dropdown / yes-no / free-text) to
        learned_answers.json so it's reused on future forms and you keep a record
        of every question + answer. Skips basic identity text fields (name/email…),
        literal calendar dates (those go stale — see _is_literal_date), and
        company-specific "why do you want to work here" answers (cache=False —
        see is_why_company_question) to keep the store meaningful and correct.
        Idempotent — one entry per unique question."""
        if (cache and ftype in ("select", "textarea", "boolean") and answer and answer.strip()
                and self._spreads(label, answer, company)
                and not _is_literal_date(answer) and not _is_history_date_subfield(label)):
            try:
                self.learned.save(label, answer.strip(), company)
            except Exception:  # noqa: BLE001
                pass

    def dynamic_start_date(self, label: str) -> str | None:
        """Answers date-picker "earliest start date" style questions freshly every
        time (today + 14 days, matching the 'Two weeks from offer' convention in
        common_answers.earliest_start_date) instead of ever caching a literal date
        — a memorized date goes stale immediately and a generic label like "Pick
        date..." risks getting fuzzy-matched onto an unrelated date question on a
        different form. None if this doesn't look like a start-date question."""
        n = _norm(label)
        if not any(h in n for h in _START_DATE_HINTS):
            return None
        if any(h in n for h in _START_DATE_EXCLUDE):
            return None
        # Structured Education/Employment-history date-range sub-fields ("Start
        # date month", "End date month") share the "start date" substring with a
        # real "earliest start date" question, but ask for a PAST enrollment/
        # employment date. Substring, not exact-equality — a repeated "Add
        # another" block's label can carry extra hidden text around the same
        # phrase (see the emslinqinc blank 3rd-employment-entry recurrence),
        # and a real start-date question never contains this 3-word phrase.
        if any(p in n for p in ("start date month", "start date year", "end date month", "end date year")):
            return None
        return (datetime.now() + timedelta(days=14)).strftime("%m/%d/%Y")

    def bot_check_answer(self, label: str) -> str | None:
        """Anti-bot honeypot questions ("If you are a human, type ALAN below…")
        ask you to echo back a specific word FROM THE QUESTION ITSELF — the
        correct answer is determined entirely by that question's wording, not a
        fact about you. Extracted fresh every time instead of cached: two forms
        using the same template with a different trap word are ~97% similar by
        the fuzzy matcher (well over its 0.9 reuse threshold), so a cached answer
        would confidently return the WRONG word and fail the check outright."""
        m = _BOT_CHECK_RE.search(label or "")
        return m.group(1) if m else None

    def is_why_company_question(self, label: str, company: str) -> bool:
        """"Why do you want to work here?" style prompts must be answered fresh
        from THIS job's resume+JD context every application, never memorized —
        the LLM writes something genuinely tailored (real facts about THIS
        company), so a cached answer reused for a DIFFERENT company would be
        nonsensically wrong (e.g. citing a prior employer's product details).
        Callers use this to pass cache=False into record_qa/learned.save."""
        n = _norm(label)
        if any(h in n for h in _WHY_COMPANY_HINTS):
            return True
        # Short "Why <Company>?" prompts (e.g. "Why Hayden AI?") have no generic
        # keyword to match — recognize the shape directly: starts with "why "
        # and names the company being applied to, in a short prompt.
        if company and n.startswith("why ") and _norm(company) in n and len(n) <= 60:
            return True
        return False

    def degree_gate_answer(self, label: str, options) -> str | None:
        """"Do you have a bachelor's degree or higher-level degree?" style Yes/No
        gates: COMMON_PATTERNS' "degree" category (matched later, in
        from_profile) returns the raw degree name ("Master's Degree") for ANY
        label containing "degree", including these boolean gates — but a raw
        degree name can't snap_to_option against ["Yes","No"], so it falls
        through to the safe-default guess, which is hardcoded to prefer "No".
        That's backwards for a qualification gate (the safe/conservative
        default is right for "convicted of a felony?", wrong for "do you have
        a degree?"). Resolved here first, by comparing the LOWEST degree level
        actually mentioned (an "X or higher"/"X or Y" gate is satisfied by
        meeting the easiest of the alternatives) against your profile's real
        highest degree. None if this isn't a Yes/No field, doesn't mention
        "degree", or names no recognizable degree level (falls through to the
        normal degree-dropdown resolution for genuine "what's your degree?"
        selectors)."""
        if not _is_yes_no_options(options):
            return None
        n = _norm(label)
        # "Do you have a High School Diploma or GED?" is the same kind of
        # degree-level gate but never says "degree" — _mentioned_degree_ranks
        # already recognizes "high school"/"ged" (rank 1), so just widen the
        # trigger to match, instead of letting the generic "school"
        # COMMON_PATTERN steal it and return a raw school NAME here.
        if not any(w in n for w in ("degree", "diploma", "ged", "high school")):
            return None
        mentioned = _mentioned_degree_ranks(n)
        if not mentioned:
            return None
        have = _degree_rank_of(str(self.common.get("degree", "") or ""))
        if not have:
            return None
        return "Yes" if have >= min(mentioned) else "No"

    def experience_years_for(self, label: str) -> float | None:
        """Years of experience a question is really asking about: the years in
        the named skill(s) (profile `skill_years`), or the career total when it
        names no particular skill. None when it asks about something this can't
        place ("civil engineering", "sales") — never assume the career total,
        that is how "5+ years of Python?" used to get a false Yes."""
        n = _norm(label)
        known = {str(k).lower(): float(v) for k, v in (self.profile.get("skill_years") or {}).items()}
        n = re.sub(r"\band ?/ ?or\b", "or", n)
        if re.search(r"\bGo\b(?! to\b)", label or ""):
            n = re.sub(r"\bgo\b(?! to\b)", "golang", n)

        def years_in(text: str) -> list[float]:
            return [known.get(s, 0.0) for s, pat in _SKILL_PATTERNS.items() if re.search(pat, text)]

        found = years_in(n)
        if found:
            if _NICHE_FIELD_RE.search(n):
                return None
            if _ANY_OF_RE.search(n):
                return max(found)
            # "A and (B or C)": every "and" part must hold; "or" within a part
            # needs only its best skill.
            parts = [(p, years_in(p)) for p in re.split(r"\band\b", n)]
            return min(max(y) if _OR_RE.search(p) else min(y) for p, y in parts if y)
        words = re.findall(r"[a-z]+", n)
        if all(w in _GENERAL_EXPERIENCE_WORDS or w in _NUMBER_WORDS for w in words):
            try:
                return float(re.sub(r"[^0-9.]", "", str(self.common.get("years_of_experience", "") or "")))
            except ValueError:
                return None
        return None

    def skill_years_answer(self, label: str, options) -> str | None:
        """"How many years of experience do you have with Python?" -> years in
        THAT skill. Career-total questions keep going through the normal chain."""
        n = _norm(label)
        if not re.search(r"\bhow many years?\b|^(?:total )?years of\b", n) or _is_yes_no_options(options):
            return None
        if not any(re.search(p, n) for p in _SKILL_PATTERNS.values()) and not re.search(r"\bGo\b(?! to\b)", label):
            return None
        have = self.experience_years_for(label)
        if have is None:
            return None
        return f"{have:g}" if options else str(round(have))

    def local_area_answer(self, label: str, options) -> str | None:
        """"Do you live within commuting distance of Dallas?" -> Yes. Saved
        answers for other cities are No, and their wording is close enough to
        fuzzy-match a Dallas question."""
        n = _norm(label)
        if (_is_yes_no_options(options) and _LIVES_NEAR_RE.search(n)
                and not _NOT_ABOUT_LIVING_RE.search(n)):
            return "Yes"
        return None

    def experience_threshold_answer(self, label: str, options) -> str | None:
        """"Do you have at least 3 years of experience with X?" style Yes/No
        gates: the "years_of_experience" category (matched later, in
        from_profile) returns the raw total ("5") for ANY label containing
        "years of experience", including these boolean gates — same failure
        as the degree gate above: a bare number can't snap to ["Yes","No"] and
        falls back to the unsafe "No" guess. Resolved here by extracting the
        required threshold and comparing to the years in the skill it names
        (see experience_years_for), or the career total if it names none. Handles the "7 years (5 with a Master's)"/"7
        years... or if you have a Master's degree, 5 years" leveling phrasing
        some ATS templates use, by taking the Master's-adjusted (lower)
        number when the profile's degree is a Master's. None if this isn't a
        Yes/No field, doesn't look like an experience question, or no
        threshold number can be parsed (falls through to the normal
        "how many years..." free-text resolution)."""
        if not _is_yes_no_options(options):
            return None
        n = _norm(label)
        if "year" not in n or not any(w in n for w in ("experience", "expertise", "proficien")):
            return None
        n = re.sub(r"\b(" + "|".join(_NUMBER_WORDS) + r")\b(?=[^.?]{0,12}\byears?\b)",
                   lambda m: str(_NUMBER_WORDS[m.group(1)]), n)
        n = _YEAR_RANGE_RE.sub(lambda m: m.group(1) or m.group(2), n)   # "5-7 years" asks for 5
        has_masters = "master" in str(self.common.get("degree", "") or "").lower()
        required = None
        if has_masters:
            m = re.search(r"\((\d+)\s*with\s+an?\s+master", n)
            if m:
                required = int(m.group(1))
        if required is None:
            nums = [float(x) for x in re.findall(rf"({_NUM})\)?\s*(?:\+|or more|plus)?\s*years?", n)]
            if not nums:
                return None
            required = min(nums) if (has_masters and "master" in n and len(nums) > 1) else nums[0]
        have = self.experience_years_for(label)
        if have is None:
            return None
        return "Yes" if have >= required else "No"

    def perm_work_auth_answer(self, label: str, options) -> str | None:
        """"Are you legally authorized to work in the US NOW AND IN THE FUTURE
        for any employer WITHOUT visa sponsorship?" is a different, stricter
        claim than plain work_authorization ("authorized to work" today). COMMON_PATTERNS' work_authorization
        pattern matches "authorized to work" here too and returns the
        currently-authorized text, which snaps to "Yes" — quietly claiming
        you'll NEVER need sponsorship, which contradicts a profile that says it
        will be needed (see common_answers.require_sponsorship).
        Only fires on the specific combined shape (mentions "sponsor" AND
        "without" AND an explicit now-and-future/permanent scope), so a plain
        "authorized to work without sponsorship?" (today only) is untouched."""
        if not _is_yes_no_options(options):
            return None
        n = _norm(label)
        if "sponsor" not in n or "without" not in n:
            return None
        if not any(w in n for w in ("future", "now and", "now or", "permanently", "indefinitely")):
            return None
        return "No"

    # Specific dual-intent/employer-sponsored nonimmigrant classifications —
    # distinct from student work permission (F-1/CPT/OPT/STEM-OPT).
    _NAMED_VISA_CODES = ("o-1", "o1", "tn", "h1b1", "h-1b1", "h1b", "h-1b",
                         "e-3", "e3", "l-1", "l1", "h-2b", "h2b")

    def named_visa_status_answer(self, label: str, options) -> str | None:
        """"Are you currently in one of these sponsored statuses: O-1, TN,
        H1B1, H1B, E3?" gets swept up by the generic require_sponsorship
        pattern ("sponsor" in the label) into a bare "Yes" — correct for "will
        you EVER need sponsorship" but wrong here: this asks about a SPECIFIC
        CURRENT status list, not about needing sponsorship later.

        Deliberately narrow: "Will you require sponsorship? (i.e. F-1, H-1B,
        TN, etc.)" also names 2+ of these codes, but only as ILLUSTRATIVE
        EXAMPLES of what sponsorship means — that's the ordinary
        require_sponsorship question and must still answer "Yes". Requires
        BOTH 2+ named codes AND explicit "currently in/hold" status-identity
        phrasing, and excludes anything phrased as "require sponsor(ship)"."""
        if not _is_yes_no_options(options):
            return None
        n = _norm(label)
        if "require sponsor" in n:
            return None
        if not any(w in n for w in ("currently in", "current status", "do you currently hold",
                                     "which of the following", "these statuses", "these sponsored")):
            return None
        hits = sum(1 for code in self._NAMED_VISA_CODES if re.search(rf"\b{re.escape(code)}\b", n))
        if hits < 2:
            return None
        return "No"

    # No state income tax — a genuine, defensible preference when a form
    # offers a CHOICE of states (not asking for a factual claim about where
    # you live). Listed in order of preference.
    _TAX_FREE_STATES = ("Texas", "Florida", "Washington", "Nevada", "Wyoming",
                        "South Dakota", "Tennessee", "Alaska", "New Hampshire")
    # Same phrase list `state` (COMMON_PATTERNS) uses for the FACTUAL "what
    # state do you live in" question — must never be overridden by a
    # preference, or a truthful residence answer gets replaced by whichever
    # tax-free state happens to be offered.
    _FACTUAL_STATE_PATTERNS = ("what state do you", "state do you currently", "state do you live",
                               "state do you reside", "state are you", "current state",
                               "state you currently live", "which state do you live",
                               "what state are you", "state of residence")

    def tax_free_state_answer(self, label: str, options) -> str | None:
        """"Select the state(s) you're eligible/willing to work in" style
        PREFERENCE questions (as opposed to "What is your state of
        residence?", a factual claim) — when the real options include a
        no-income-tax state, prefer it. Requires the options to actually
        look like a list of US states (2+ recognized state names among the
        choices) so this can't misfire on an unrelated select field that
        happens to share wording."""
        if not options or len(options) < 2:
            return None
        n = _norm(label)
        if any(p in n for p in self._FACTUAL_STATE_PATTERNS):
            return None
        opt_norm = {_norm(o): o for o in options}
        state_hits = sum(1 for s in _US_STATE_ABBR if s in opt_norm)
        if state_hits < 2:
            return None
        for ts in self._TAX_FREE_STATES:
            if _norm(ts) in opt_norm:
                return opt_norm[_norm(ts)]
        return None

    def _followup_answer(self, label: str, ftype: str, options, company: str,
                         job_title: str, above: Above) -> str:
        """Answer a question that only makes sense with the one above it ("If yes,
        please explain"). Everything — the AI, you, the saved answer — gets both
        questions, and an answer is reused only for the very same pair."""
        if above.applies is False:
            na = na_option(options) if options else "N/A"
            if na:
                return na
        both = question_with_above(label, above)
        pick = self.choices.get(both, options, company) if above.question else None
        if pick:
            return pick
        if above.question:      # without it we'd be saving an answer to half a question
            saved = self.learned.get(both, company, exact=True)
            if saved:
                return saved
        out = self.llm.answer(QuestionContext(
            question=both, field_type=ftype, options=options, company=company,
            job_title=job_title, cacheable=False))
        if out and getattr(self.llm, "last_source", "") == "model":
            self.record_qa(both, ftype, out, company, cache=bool(above.question))
            return out
        if self.ask_fn is not None:
            try:
                ans = (self.ask_fn(both, options, company, job_title) or "").strip()
            except Exception:  # noqa: BLE001
                ans = ""
            if ans:
                if above.question and not _is_literal_date(ans):
                    self.learned.save(both, ans, company)
                self.pending.remove_for(both, company)
                return ans
        if not self.skip_review.is_skipped(both):
            self.pending.add(both, options, company, job_title, ftype)
        self._flag_guess(both, f"{both} (no known answer — safe-default guess)",
                         learnable=bool(above.question), options=options)
        return out if options else ""

    def raw_answer(self, label: str, ftype: str, options, company: str, job_title: str,
                   above: Above | None = None) -> str:
        """The answer BEFORE snapping (see _answer), with a serious "Yes" held for you."""
        return self._hold_serious_yes(label, self._answer(label, ftype, options, company, job_title, above),
                                      options, company)

    def _answer(self, label: str, ftype: str, options, company: str, job_title: str,
                above: Above | None = None) -> str:
        """The answer BEFORE snapping: standard -> common -> custom -> learned ->
        LLM -> ASK the user (and save). Returns "" only if all of those fail.
        Every resolved screening answer is recorded for reuse via record_qa."""
        # `above`: the question before this one on the form, for a follow-up to it.
        if above is not None and is_followup(label):
            return self._followup_answer(label, ftype, options, company, job_title, above)
        kind, denies = serious_kind(label, company), denial_kind(label, company)
        if kind or denies:
            yours = self.confirmed.get(label, company)
            if yours:
                return yours
            if denies:                      # "I have never been …": your "No" means "Yes" here
                rule = self.family_rule() if denies == "family" else str(self.common.get(_RULES[denies], "") or "")
                if rule:
                    return affirm(options) if says_no(rule) else "No"
            # Before the saved answers: a "Yes" given for one company was reused at others.
            if kind == "family" and self.family_rule():
                return self.family_rule()
        pick = self.choices.get(label, options, company)
        if pick:
            return pick
        # "Employed with / employee of / affiliate of <applying company>?" → No
        # (you don't apply to your current employer). Runs first so it beats the general
        # "currently employed?" → Yes rule.
        emp = self.employer_no(label, ftype)
        if emp:
            return emp
        degree_gate = self.degree_gate_answer(label, options)
        if degree_gate is not None:
            return degree_gate
        exp_gate = self.experience_threshold_answer(label, options)
        if exp_gate is not None:
            return exp_gate
        skill_years = self.skill_years_answer(label, options)
        if skill_years is not None:
            return skill_years
        local_area = self.local_area_answer(label, options)
        if local_area is not None:
            return local_area
        perm_auth = self.perm_work_auth_answer(label, options)
        if perm_auth is not None:
            return perm_auth
        named_visa = self.named_visa_status_answer(label, options)
        if named_visa is not None:
            return named_visa
        tax_free = self.tax_free_state_answer(label, options)
        if tax_free is not None:
            return tax_free
        dyn_date = self.dynamic_start_date(label)
        if dyn_date is not None:
            return dyn_date
        bot_check = self.bot_check_answer(label)
        if bot_check is not None:
            return bot_check
        # "Why do you want to work here?" style — must be regenerated fresh for
        # THIS company every time; never read from or written to the cache.
        why_company = self.is_why_company_question(label, company)
        skip_learned = why_company or _is_history_date_subfield(label)
        # standard_value's bare "based in"/"location" fallback (written for
        # plain "Where are you located?" fields) also matches Yes/No gate
        # questions that merely CONTAIN "based in" — "Are you currently based
        # in the D.C area?" — and returns the candidate's home city as the
        # raw value for a Yes/No question. snap_to_option_confident then
        # can't match a city name to Yes/No, so it forces a fresh LLM re-pick
        # EVERY occurrence (usually still landing on the right Yes/No by luck
        # of context, but never confidently — meaning it's flagged as a guess
        # and re-appears in Needs You every single time, even once already
        # answered — audited 2026-07-31). standard_value runs BEFORE the
        # learned-answer check below, so — unlike from_profile — moving it
        # AFTER that check here (dyn_date/bot_check stay before it: neither
        # has this broad-substring problem, and dynamic_start_date must never
        # be shadowed by a stale cached date) lets an already-confirmed
        # answer win before this gate gets a chance to misfire again.
        if not skip_learned:
            learned_early = self.learned.get(label, company)
            if learned_early:
                return learned_early
        rule = str(self.common.get(_RULES.get(kind), "") or "")
        if rule:
            self.record_qa(label, ftype, rule, company)
            return rule
        std = self.standard_value(label)
        if std is not None:
            return std
        # from_profile's COMMON_PATTERNS keys are broad keyword substrings
        # ("current employer", "current or former", "sponsorship"…) written
        # to catch a handful of expected phrasings — but plenty of totally
        # different questions happen to contain the same words in passing
        # ("current employer" inside "other than work for your current
        # employer", a question about SIDE PROJECTS, not "what's your
        # employer") and get hijacked into a nonsense answer every single
        # time. Already covered by the learned-answer check above (which now
        # runs before standard_value too), since that check applies to every
        # question reaching this point regardless of which built-in gate
        # would otherwise have matched it next.
        prof = self.from_profile(label, options)
        if prof:
            self.record_qa(label, ftype, prof, company, cache=not why_company)
            return prof
        custom = self.from_custom(label)  # user-defined Q&A in profile.custom_answers
        if custom:
            self.record_qa(label, ftype, custom, company, cache=not why_company)
            return custom
        # Acknowledgement / consent / privacy-policy questions — auto-affirm,
        # never ask (always acknowledge automatically).
        consent = self.consent_answer(label, options)
        if consent:
            return consent
        learned = None if skip_learned else self.learned.get(label, company)  # taught answers
        if learned:
            return learned
        # Semantic fallback: the exact/fuzzy match above just missed because a
        # DIFFERENT company worded an ALREADY-ANSWERED question differently
        # ("Are you a U.S. Citizen?" vs "Do you hold United States
        # citizenship?" score low on character-level similarity despite
        # meaning the same thing) — plain fuzzy matching can't see past that,
        # which is exactly why the same handful of question TYPES kept coming
        # back to Needs You even after being answered many times over.
        # Pull a few textually-related near-misses and ask the LLM once
        # whether any is genuinely the same question — cheap (a handful of
        # candidates, never a scan of the whole store) and self-reinforcing:
        # a confirmed match gets saved under this exact new phrasing too, so
        # the NEXT occurrence of this wording hits the free fast path above
        # without ever calling the LLM again.
        if not skip_learned:
            candidates = self.learned.candidates(label, company)
            if candidates:
                cand_questions = [c["question"] for c in candidates]
                idx = self.llm.match_similar_question(label, cand_questions)
                matched_answer = candidates[idx - 1]["answer"] if idx else ""
                try:
                    self.semantic_log.record(label, company, cand_questions,
                                             matched=bool(matched_answer),
                                             matched_question=cand_questions[idx - 1] if idx else "")
                except Exception:  # noqa: BLE001 — stats logging must never break an apply
                    pass
                if matched_answer:
                    if not self._spreads(label, matched_answer, company):
                        return matched_answer
                    self.learned.save(label, matched_answer, company)
                    return matched_answer
        # Keyword best-match answer bank — answers open-ended free-text questions
        # ("describe a system you built", "why software engineering", "a project
        # you're proud of") with no AI needed, personalized per company. Only for
        # free-text fields. Curated/reusable by design, so still fine to use (and
        # cache) even for why_company — unlike the AI/ask paths below, this isn't
        # citing another company's specific facts.
        if ftype in ("text", "textarea"):
            banked = self.answer_bank.best(label, company, job_title)
            if banked:
                self.record_qa(label, ftype, banked, company)
                return banked
        q = QuestionContext(
            question=label, field_type=ftype, options=options,
            company=company, job_title=job_title, cacheable=not why_company,
        )
        out = self.llm.answer(q)
        src = getattr(self.llm, "last_source", "")
        if out and src == "template":  # generic cover letter — worth a glance
            # Not learnable: cover letters are deliberately regenerated fresh per
            # company (never cached — see `why_company`/record_qa above), so
            # saving a "corrected" one to `learned` would wrongly reuse ONE
            # company's letter verbatim for every future company.
            self._flag_guess(label, f"{label} (cover-letter template — personalize?)",
                             learnable=False)
            return out
        if out and src == "model":
            self.record_qa(label, ftype, out, company, cache=not why_company)
            return out
        if out and src == "cache":   # the model answered this before: as good as asking it again
            return out
        # Nothing knew the answer. Ask the user (if a prompt is wired) and learn it.
        if self.ask_fn is not None:
            try:
                ans = self.ask_fn(label, options, company, job_title)
            except Exception:  # noqa: BLE001
                ans = None
            if ans and ans.strip():
                if not self._spreads(label, ans, company):
                    self.confirmed.save(label, ans, company)
                elif not why_company and not _is_literal_date(ans.strip()):
                    self.learned.save(label, ans.strip(), company)
                self.pending.remove_for(label, company)
                return ans.strip()
        # Nobody could answer this and (if asked) the user didn't either — queue it
        # so an unattended run doesn't silently forget it (unless you've told
        # Needs You to always just guess this one — then don't keep
        # re-nagging you about it either). Answer later via
        # `--answer-pending`; the saved answer is then reused everywhere.
        if not self.skip_review.is_skipped(label):
            self.pending.add(label, options, company, job_title, ftype)
        self._flag_guess(label, f"{label} (no known answer — safe-default guess)",
                         learnable=not why_company, options=options)
        return out

    def resolve(self, label: str, ftype: str, options, company: str, job_title: str,
                above: Above | None = None) -> str:
        return self._hold_serious_yes(label, self._resolve(label, ftype, options, company, job_title, above),
                                      options, company)

    def _resolve(self, label: str, ftype: str, options, company: str, job_title: str,
                 above: Above | None = None) -> str:
        val = self._answer(label, ftype, options, company, job_title, above)
        if above is not None and is_followup(label):
            if not options or not val:
                return val
            confident = self.snap_to_option_confident(val, options)
            return confident if confident is not None else self.safe_default(
                options, val, question_with_above(label, above))
        if not options:
            return val
        confident = self.snap_to_option_confident(val, options)
        if confident is not None:
            return confident
        # Nothing matched deterministically — before falling back to a blind
        # guess, ask the LLM to pick from the REAL option list using the
        # candidate's actual facts (it's already instructed to reply with one
        # of the options verbatim for exactly this shape of question). This
        # is what turns a held-for-review guess into a correct, confident
        # answer instead — e.g. "are you in LA or able to relocate?" answered
        # correctly from resume/profile context instead of defaulting to
        # whichever option happened to score highest on shared words.
        if ftype in ("select", "boolean") and len(options) > 1 and self.llm.puter_enabled:
            q = QuestionContext(question=label, field_type=ftype, options=options,
                                company=company, job_title=job_title,
                                cacheable=not self.is_why_company_question(label, company))
            try:
                llm_out = self.llm.answer(q)
            except Exception:  # noqa: BLE001
                llm_out = ""
            if llm_out:
                llm_confident = self.snap_to_option_confident(llm_out, options)
                if llm_confident is not None:
                    self.record_qa(label, ftype, llm_confident, company)
                    return llm_confident
        return self.safe_default(options, val, label)

    def standard_value(self, label: str) -> str | None:
        n = _norm(label)
        for key, pats in STANDARD_PATTERNS:
            # "By selecting YES, I consent to receive recruiting SMS messages
            # ... at the phone number provided" mentions "phone number" only in
            # passing — it's an sms_consent question, not a request for the
            # phone field itself. Without this guard the bare "phone" pattern
            # steals it and fills your literal digits into a Yes/No checkbox.
            if key == "phone" and any(w in n for w in
                    ("consent", "sms", "text message", "receive text", "text updates")):
                continue
            if any(p in n for p in pats):
                return str(self.profile.get(key, "") or "")
        # Zip/postal code — profile.yaml stores it as "Zip" (top-level, not under
        # common_answers). Checked BEFORE the generic "location" fallback below:
        # a label like "Location - Zip Code" contains "location", and without
        # this early check the fallback would stuff the full city/state string
        # into a number-only zip field. That fill silently fails (invalid value
        # for a number input), but the code already believes it "resolved" the
        # field, so it never falls through to actually ask about it.
        if "zip" in n or "postal code" in n or "postcode" in n:
            zc = str(self.profile.get("Zip", "") or self.profile.get("zip", "") or "")
            if zc:
                return zc
        # Bare location labels the table omits to avoid collisions — handled here
        # with guards: "location" but NOT "reLOCATion"; bare "city" but NOT
        # "ethniCITY" (exact match only); plus "where are you based". Length-gated
        # at 80 chars — a genuine location field is a short label ("Where are you
        # based?", "Current location"), but a long compound hybrid/onsite-policy
        # sentence ("...hybrid role based in San Francisco... will you comply?")
        # also contains "based in"/"location" and must NOT be hijacked here: that
        # silently answers a Yes/No compliance question with a city string, which
        # snaps to the safe default "No" — the opposite of willing_onsite: "Yes".
        loc = str(self.profile.get("location_city", "") or "")
        # Pay questions mention the place without asking for it ("salary
        # expectation based on your location?").
        if (loc and "relocat" not in n and len(n) <= 80
                and not re.search(r"\bsalar|\bcompensation\b|\bpay\b|\brate\b|\bwage", n)):
            if "location" in n or "where are you based" in n or "based in" in n:
                return loc
            # Rstrip trailing ":"/"?" — Greenhouse's structured-field labels are
            # often bare "City:" (colon included), which doesn't exact-match
            # "city" and used to fall through to the LLM, which then answered
            # a one-word field with a whole sentence about remote-work prefs.
            if n.rstrip(":? ") in ("city", "city/town", "town/city", "city name"):
                return loc.split(",")[0].strip()   # just the city, e.g. "Dallas"
        return None

    def from_custom(self, label: str) -> str:
        """User-defined answers (profile.custom_answers): a question matches when
        its label contains ANY of an item's `match` keywords. First match wins,
        so list more specific items first."""
        n = _norm(label)
        for item in self.profile.get("custom_answers", []) or []:
            pats = [str(p).lower() for p in (item.get("match") or []) if p]
            if any(p in n for p in pats):
                return str(item.get("answer", "") or "").strip()
        return ""

    def from_profile(self, label: str, options=None) -> str:
        n = _norm(label)
        # Structured Education/Employment-history date-range sub-fields ("Start
        # date month", "End date year") share "start date" with earliest_start_
        # date's pattern list, but the literal profile phrase ("Two weeks from
        # offer") is nonsense for a bare month/year selector on a PAST
        # enrollment date — same fix as dynamic_start_date, needed here too
        # since this is a separate resolution path with the same trigger word.
        if any(p in n for p in ("start date month", "start date year", "end date month", "end date year")):
            return ""
        for key, pats in COMMON_PATTERNS:
            # The years in the skill the question names. The career total must not
            # answer "years of experience with <skill>", and nothing answers it
            # for a field that can't be placed.
            if key == "years_of_experience" and any(p in n for p in pats):
                years = self.experience_years_for(label)
                if years is None:
                    continue
                return f"{years:g}" if options else str(round(years))
            # "If you do not consider yourself Hispanic or Latino, please select
            # the race/ethnicity…" mentions Hispanic but ASKS for race. (The OMB
            # definition "…regardless of race" inside a true Hispanic/Latino
            # question must NOT trigger this — EXCEPT when the label is actually
            # the combined single-question OMB race list ("Hispanic or Latino"
            # folded in as ONE of several race options alongside White/Black/
            # Asian/etc.). That combined form always also enumerates the OTHER
            # race categories in the same block — "two or more races" and
            # "native hawaiian"/"american indian or alaska native" are markers
            # unique to it — and must resolve as race_ethnicity, not
            # hispanic_latino, or it answers the wrong radio group entirely.
            if key == "hispanic_latino" and "race" in n:
                is_combined_race_list = any(
                    m in n for m in ("two or more races", "native hawaiian",
                                      "american indian or alaska native"))
                if is_combined_race_list or "regardless of race" not in n:
                    continue
            # "Will you require sponsorship to legally work in the US?" contains
            # "legally work" but ASKS about sponsorship (answer: No, not Yes).
            # "...authorized to work WITHOUT sponsorship?" stays work_authorization.
            if key == "work_authorization" and "sponsor" in n and "without" not in n:
                continue
            # "Have you signed a non-compete with your CURRENT EMPLOYER?" is a
            # Yes/No compliance gate that only mentions "current employer" in
            # passing — current_company's job is answering "what is your
            # current company" with the literal name, which is nonsense here
            # and stole the question before agreement_noncompete (below) ever
            # got a chance (see the Natera "signed a non-compete" incident).
            if key == "current_company" and any(w in n for w in
                    ("non-compete", "noncompete", "restrictive covenant")):
                continue
            # "Are you authorized to LAWFULLY work..." / "...authorized to RESIDE
            # AND work..." / "...legal AUTHORIZATION TO work..." — extra words
            # between "authoriz(ed/ation)" and "work" break the plain substrings
            # above, letting the question fall through to the bare "country"
            # pattern below and get wrongly answered with a country name instead
            # of Yes. Catch the shape with a gap-tolerant regex.
            if key == "work_authorization" and re.search(r"\bauthoriz\w*\b.{0,25}\bwork\b", n):
                return str(self.common.get(key, "") or "")
            # A country name is NEVER the right answer to a question that's
            # actually asking about work authorization/visa/sponsorship — those
            # keys already had their turn above and didn't match, so if the
            # label also smells like one of them, don't let the bare "country"
            # substring below hijack it; fall through to custom/LLM/ask instead.
            if key == "country" and any(
                    k in n for k in ("authoriz", "visa", "sponsor", "eligib", "right to work")):
                continue
            # "Are you a previous/current/former <Company Name> employee?" — the
            # company name sits BETWEEN "previous" and "employee", so the plain
            # substring patterns above ("former employee", "previously employed")
            # never match. Catch that shape with a gap-tolerant regex instead of
            # requiring the words to be adjacent.
            # Excludes "non-compete with your current employer" — that "current
            # employer" refers to the candidate's OWN employer as a reference
            # point (a non-compete/restrictive-covenant question), not "have
            # you worked at THIS company before" (see the Natera incident:
            # this regex used to fire and return "I have not previously been
            # employed" for a non-compete gate, via a plain `return` that
            # bypassed the current_company guard above entirely since it
            # never reaches the generic pattern-loop `continue`).
            # "Current / Most Recent Employer" or "What is your most recent
            # employer?" is a field asking you to NAME your employer — it
            # matches the same "current…employ" gap-tolerant shape as the
            # Yes/No gate above (both contain "current" and "employ" within
            # 50 chars), but answering it with "I have not previously been
            # employed" is nonsense for a name field, whether it's free text
            # or a dropdown — the field wants the literal company name
            # (current_company's job), not a Yes/No previously-employed-HERE
            # answer. Route to current_company instead.
            # This pattern's substrings ("current or former", "current employee",
            # "former employee") and its gap-tolerant regex below are loose
            # enough to fire on sentences that merely MENTION "current"/
            # "former"/"previous" + "employ(ee/er)" as part of a completely
            # different question — relatives/nepotism disclosure, non-compete/
            # restrictive-covenant compliance, sponsorship, background-check
            # consent, FINRA licensing, leadership experience, internal-
            # applicant acknowledgment — none of which are asking about the
            # CANDIDATE'S OWN direct employment history at the target company.
            # All got the same nonsensical "I have not previously been
            # employed" answer (audited 2026-07-26: ~78 saved answers, most
            # of this class wrong). Skip entirely so the real matching
            # pattern — or the LLM — answers it instead.
            if key == "previously_employed" and any(w in n for w in (
                    "related to", "relative", "family member", "friend", "personal connection",
                    "non-compete", "noncompete", "non compet", "restrictive covenant",
                    "non-solicit", "non solicit", "restrict",
                    "sponsor",
                    "background check", "verification check", "authorize", "consent", "release",
                    "finra", "license",
                    "leadership role", "volunteer work",
                    "internal applicant", "informed your manager")):
                continue
            if key == "previously_employed" and re.search(
                    r"\b(?:current|most recent|present)\b.{0,20}\b(?:employer|company)\b", n):
                return str(self.common.get("current_company", "") or "")
            if (key == "previously_employed"
                    and not any(w in n for w in ("non-compete", "noncompete", "restrictive covenant"))
                    and re.search(r"\b(?:previous(?:ly)?|current(?:ly)?|former)\b.{0,50}\bemploy", n)):
                return str(self.common.get(key, "") or "")
            # "Does the base salary posted on the job of $X seem fair and
            # reasonable to you?" contains "salary" but is a Yes/No judgment
            # about a SPECIFIC POSTED number, not a request for the candidate's
            # own desired salary — desired_salary's answer ("Open / negotiable")
            # can't snap to Yes/No and silently defaulted to the unsafe "No"
            # (see the Sirona Medical incident). Falls through to custom_answers,
            # which has a dedicated rule for this shape.
            if key == "desired_salary" and any(w in n for w in ("fair", "reasonable", "acceptable")):
                continue
            # "Will you require visa sponsorship...?" sometimes isn't a plain
            # Yes/No — some companies phrase it as a dropdown naming SPECIFIC
            # visa types ("H-1B", "TN", "Other", "No, I do not require
            # sponsorship"). The bare "Yes" text in common_answers can't snap to
            # any of those options, so this ran every single time, forced a
            # guess, and — because from_profile runs before learned.get() below —
            # kept overwriting the already-corrected learned answer ("H1-B")
            # back to "Yes" via record_qa's caching, repeating the same guess
            # forever instead of ever reusing the fix. Skip so a genuine
            # multi-option version of this question falls through to
            # learned/LLM, which can actually pick the real option.
            if key in ("require_sponsorship", "require_sponsorship_broad") and options and not _is_yes_no_options(options):
                continue
            # "Have you completed/do you have a degree IN <field>?" asks about a
            # specific FIELD OF STUDY as a Yes/No gate — degree_gate_answer above
            # only handles LEVEL gates ("bachelor's or higher"), so this reached
            # the generic "degree" pattern instead, which returns the degree NAME
            # ("Master's Degree") — can't snap to Yes/No, defaults to the unsafe
            # "No" (see the Sirona Medical "degree in Computer Science" incident).
            # Falls through to custom_answers for the field-specific judgment.
            if key == "degree" and re.search(
                    r"\b(?:have you completed|do you have|did you complete|"
                    r"have you obtained|do you hold)\b.{0,20}\bdegree\b.{0,15}\bin\b", n):
                continue
            if key == "discipline" and not (_MAJOR_RE.search(n) and not _is_yes_no_options(options)):
                pats = [p for p in pats if p != "major"]
            if key == "degree":                 # "first-degree misdemeanor", "first-degree relatives"
                n = _NTH_DEGREE_RE.sub(" ", n)
            if any(p in n for p in pats):
                return str(self.common.get(key, "") or "")
        return ""
