"""When are two form questions "the same", so a saved answer can be reused?

Shared by every store that looks questions up by similarity (learned answers,
the LLM answer cache, the skip list, the Needs You page). Similarity of spelling alone
is not enough: "authorized to work in the UK?" and "...in the US?" are 95% alike
and have opposite answers. So a fuzzy match also has to pass same_question().
"""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

# Skills whose name is mostly punctuation would otherwise all become "c".
_SYMBOL_SKILLS = ((re.compile(r"\bc ?\+\+"), " cpp "), (re.compile(r"\bc ?#"), " csharp "),
                  (re.compile(r"\bf ?#"), " fsharp "))


def visible(text: str) -> str:
    """`text` without the characters nobody can see (zero-width spaces, soft hyphens):
    inside a word they would hide it from every check."""
    text = text or ""
    return text if text.isascii() else "".join(c for c in text if unicodedata.category(c) != "Cf")


def _company_re(company: str) -> re.Pattern:
    return re.compile(rf"(?<!\w){re.escape(company)}(?!\w)", re.IGNORECASE)


def without_company(text: str, company: str = "") -> str:
    """`text` with the employer's name (as a whole word) removed."""
    name = (company or "").strip()
    return _company_re(name).sub(" ", text or "") if name else text or ""


def normkey(question: str, company: str = "") -> str:
    """Lowercase letters/digits only, with the employer's name (as a whole word)
    removed, so the same question from two companies gets the same key."""
    q = without_company(question, company).lower()
    for pat, word in _SYMBOL_SKILLS:
        q = pat.sub(word, q)
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", q)).strip()


def upgrade_key(match: str, question: str) -> str:
    """The current key for an answer saved when "C++"/"C#" were both keyed "c".
    The employer's name was dropped from `match` but is still in `question`, so
    work out which words those were and drop them again."""
    new = normkey(question)
    if not any(w in new.split() for w in ("cpp", "csharp", "fsharp")):
        return match
    old = re.sub(r"[^a-z0-9 ]", " ", question.lower()).split()
    if old == match.split():
        return new
    for i in range(len(old)):
        for j in range(i + 1, len(old) + 1):
            if old[:i] + old[j:] == match.split():
                return " ".join(f" {new} ".replace(f" {' '.join(old[i:j])} ", " ").split())
    return match


def template_company(text: str, company: str) -> str:
    """Swap the employer's name for {company}. Whole words with the same
    capitalisation only: at Ramp, "I ramped up" must stay as it is. A name we
    only have as a lowercase board token ("ramp") is matched capitalised."""
    name = (company or "").strip()
    if not name:
        return text
    if name.isalpha() and name.islower():
        name = name.capitalize()
    return re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", "{company}", text)


def _words(s: str) -> frozenset:
    return frozenset(s.split())


_NEGATIONS = _words("not no never without non neither nor cannot except unless outside excluding "
                    "t don doesn didn isn aren wasn weren won haven hasn")
_NUMBERS = _words("zero one two three four five six seven eight nine ten eleven twelve fifteen "
                  "twenty first second third half")
# Words that turn a question into a different one while barely changing its spelling.
_CONTRASTS = _words("future permanent permanently former formerly previous previously past before "
                    "after start end last minimum maximum city state country county zip "
                    "male female onsite remote hybrid spouse")
_PLACES = _words(
    "us uk eu america england scotland wales ireland canada mexico india china japan korea "
    "singapore australia zealand germany france spain italy portugal poland netherlands belgium "
    "sweden norway denmark finland switzerland austria israel brazil argentina chile colombia "
    "philippines vietnam indonesia malaysia thailand taiwan pakistan bangladesh nigeria kenya egypt "
    "turkey ukraine russia emirates europe asia africa "
    "alabama alaska arizona arkansas california colorado connecticut delaware florida georgia hawaii "
    "idaho illinois indiana iowa kansas kentucky louisiana maine maryland massachusetts michigan "
    "minnesota mississippi missouri montana nebraska nevada hampshire jersey york carolina dakota "
    "ohio oklahoma oregon pennsylvania tennessee texas utah vermont virginia washington wisconsin "
    "wyoming north south east west "
    "austin dallas houston antonio plano frisco irving boston cambridge chicago seattle denver "
    "atlanta miami tampa orlando phoenix philadelphia pittsburgh detroit nashville charlotte raleigh "
    "durham francisco oakland angeles diego jose sacramento portland vegas minneapolis columbus "
    "cincinnati cleveland louis baltimore manhattan brooklyn nyc sf dfw toronto vancouver montreal "
    "london dublin paris berlin munich amsterdam madrid barcelona bangalore bengaluru hyderabad pune "
    "mumbai delhi tokyo sydney melbourne")
_SKILLS = _words(
    "java javascript typescript python golang rust ruby rails php perl scala kotlin swift elixir "
    "cpp csharp fsharp net sql nosql mysql postgres postgresql mongodb redis cassandra dynamodb "
    "oracle snowflake databricks spark hadoop airflow kafka rabbitmq react redux angular vue svelte "
    "node nodejs nextjs nestjs express django flask fastapi spring hibernate aws azure gcp docker "
    "kubernetes terraform ansible jenkins graphql rest grpc linux ios android salesforce apex sap "
    "tableau looker pytorch tensorflow frontend backend fullstack")
_HARD_WORDS = _NEGATIONS | _NUMBERS | _CONTRASTS | _PLACES | _SKILLS

# Random ids some forms put in the question text ("... following: e23eaab5").
_FORM_ID_RE = re.compile(r"(?=.*\d)(?=.*[a-f])[0-9a-f]{8,}")

_SYNONYMS = ((re.compile(r"\bunited states(?: of america)?\b|\bu s(?: a)?\b|\busa\b"), "us"),
             (re.compile(r"\bunited kingdom\b|\bu k\b"), "uk"))


def _proper_nouns(raw: str) -> set[str]:
    """Words capitalised mid-sentence — a place, company or product nobody listed.
    Empty for Title Case text, where capitals say nothing."""
    names, plain, start = set(), 0, True
    for m in re.finditer(r"[A-Za-z][A-Za-z0-9]*|[.?!:]", raw or ""):
        w = m.group()
        if not w[0].isalpha():
            start = True
            continue
        if not start and len(w) > 1:
            if w[0].isupper():
                names.add(w.lower())
            else:
                plain += len(w) > 3
        start = False
    return names if plain >= len(names) else set()


def same_question(key_a: str, key_b: str, raw_a: str = "", raw_b: str = "") -> bool:
    """Two similar normkey()s ask the same thing unless the words they differ in
    include a negation, number, place, skill or proper noun. `raw_*` is the
    original wording, used only to spot proper nouns."""
    for pat, short in _SYNONYMS:
        key_a, key_b = pat.sub(short, key_a), pat.sub(short, key_b)
    differ = set(key_a.split()) ^ set(key_b.split())
    differ = {w for w in differ if not _FORM_ID_RE.fullmatch(w)}
    if any(w in _HARD_WORDS or any(c.isdigit() for c in w) for w in differ):
        return False
    return not differ & (_proper_nouns(raw_a) | _proper_nouns(raw_b))


def similarity(a: str, b: str, floor: float) -> float:
    """SequenceMatcher ratio, or 0.0 as soon as it's known to be under `floor`
    (the cheap upper bounds make scanning thousands of saved answers fast)."""
    size = len(a) + len(b)
    if size and 2 * min(len(a), len(b)) / size < floor:     # before the costly setup below
        return 0.0
    m = SequenceMatcher(None, a, b)
    if m.quick_ratio() < floor:
        return 0.0
    r = m.ratio()
    return r if r >= floor else 0.0
