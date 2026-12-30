"""Questions where a wrong "Yes" can sink an application: worked here before, family
here, criminal record. The bot sends such a "Yes" only to a company you confirmed it
for; from anywhere else (a saved answer, the AI) it holds the application for you.

Confirmed answers are kept per company in config/confirmed_answers.json, apart from
learned_answers.json, whose answers are reused at every company."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

from .followups import is_followup, split_above
from .json_store import JsonStore
from .question_match import normkey, same_question, similarity, visible

NEEDS_OK = "— needs your OK for this company)"        # marks the hold in a guess's note

_NEAR = r"[^.?!]{0,80}?"
_EMPLOY = r"(?:employ\w*|work(?:s|ed|ing)?)\b"

# --- family -------------------------------------------------------------------
_PERSON = (r"\b(?:family members?|members? of your (?:\w+ ){0,2}(?:family|household)|in your (?:\w+ ){0,2}(?:family|household)"
           r"|relatives?(?:\(s\))?(?! to\b)|family or|friends?|spouse|(?:familial|family|personal) relationships?)(?!\w)")
_FAMILY = re.compile(
    rf"{_PERSON}{_NEAR}\b(?:{_EMPLOY}|currently at\b)|\bemploy\w*{_NEAR}\byour (?:relatives?|family|friends?)\b"
    rf"|\bare you\b{_NEAR}\brelated\b{_NEAR}\bto\b{_NEAR}\b(?:{_EMPLOY}|person|anyone|someone|current|former)"
    rf"|\bknow (?:anyone|anybody|someone)\b{_NEAR}\b(?:{_EMPLOY}|at\b)", re.I)
_NOT_FAMILY = re.compile(
    r"\bno (?:family|relatives?|friends?)\b|\bnot (?:have any|related)\b|\brefer|\bhow did you\b|military|veteran|government"
    r"|\bofficial|\bwilling|\bagree|\bunderstand|acknowledge|\bcertify|\bconfirm|\battest|\bleave\b|sponsor"
    r"|^\W*(?:how|who|which|what|list|name|please (?:list|name|provide))\b", re.I)

# --- worked here before -------------------------------------------------------
_YOU = r"\b(?:have|has|had|are|were|did|do) you\b|\byou (?:have|were|are|had|ever|previously)\b"
_US = (r"(?:us\b|our (?:company|organi[sz]ation|firm|team)\b|this (?:company|organi[sz]ation|firm|employer)\b|the company\b"
       r"|any (?:of (?:its|our)|subsidiar|affiliat|related entit)")
_NOT_WORKED = re.compile(
    r"\bwilling|\bable to|\binterested|\bcomfortable|\byou (?:would )?like to|\bwould you\b|\bwant to|authori[sz]|sponsor|non-? ?compete|covenant"
    r"|\bhow (?:many|long|did)|\byears of|background check|reference|\bwhy\b|\bdescribe|remote|hybrid|on-? ?site|relocat|eligib"
    r"|\brefer|experience|\brequired to|\bconflict|\bvisa\b|government|federal|military|\bagree|\bunderstand|\bcertify|\bconfirm|\battest"
    r"|\b(?:not|never) (?:\w+ ){0,3}(?:worked|employed)", re.I)
_A_NAME = re.compile(         # "worked for Tencent": a name we weren't given, in its own capitals
    r"\b(?:[Ww]orked (?:for|at)|[Ee]mployed (?:by|with|at)) (?:the )?(?!Fortune|FAANG|SaaS|Series|Big |US\b|U\.S)[A-Z]")
_AFTER_NAME = re.compile(r"\b(?:here|subsidiar\w*|affiliat\w*)\b", re.I)

# --- criminal record ----------------------------------------------------------
_CRIMINAL = re.compile(
    r"\bconvict|\bfelon|\bmisdemeanor|\bcriminal (?:record|histor|offen[cs]e|conviction|charge)|\bple(?:a?d|aded)\b.{0,20}\b(?:guilty|no contest|nolo)"
    r"|\bindict|\bon (?:probation|parole)\b(?! period)|\bprobation or parole\b|\bsex offender|\bfugitive|\bunlawful user|\baddicted to"
    r"|\bcontrolled substance|\bdishonorabl|\brestraining order|\bdomestic violence|\bever been arrested", re.I)
_NOT_CRIMINAL = re.compile(
    r"\b(?:not|never) (?:\w+ ){0,3}(?:convicted|pled|pleaded|arrested|indicted)|\bno criminal|misrepresent|falsif|\bentitled"
    r"|\bexperience|\bbackground check"
    r"|\bwilling|\bconsent|authori[sz]|\bagree|\backnowledge|\bunderstand|\bundergo|\bcomfortable", re.I)

# --- statements that deny it --------------------------------------------------
_STATES = re.compile(r"\bI(?:['’]m| am| have| do| certify| confirm| declare| attest| affirm| state| hereby)\b"
                     r"|\b(?:confirm|certify|declare|attest|affirm)\b.{0,20}\byou\b", re.I)
_NO_STATEMENT = re.compile(r"\bwhether\b|\b(?:confirm|certify|declare|attest|affirm) if\b|\binitials?\b|\bsignature\b|\btype your\b", re.I)
_NONE = r"\b(?:no|not|never|don't|haven't|aren't)\b"
_DENIES_CRIME = re.compile(rf"{_NONE}[^.?!]{{0,40}}?\b(?:convict|felon|misdemeanor|criminal (?:record|histor|offen[cs]e|conviction|charge)"
                           r"|ple(?:a?d|aded) (?:guilty|no contest)|arrested|indicted)", re.I)
_DENIES_FAMILY = re.compile(rf"{_NONE}[^.?!]{{0,40}}?(?:{_PERSON}|\brelated\b)", re.I)
_FAMILY_HERE = re.compile(rf"(?:{_PERSON}|\brelated\b){_NEAR}\b(?:{_EMPLOY}|person|anyone|current|former)", re.I)
_DENIES_JOB = re.compile(r"\b(?:not|never|haven't) (?:\w+ ){0,3}(?:worked|employed|been an? (?:\w+ ){0,2}(?:employee|intern|contractor))\b", re.I)
_AGREE = re.compile(r"\W*(?:yes|true|agreed?|i (?:agree|confirm|certify|acknowledge|declare|attest)|confirm(?:ed)?|acknowledged?|correct)\b(?! not)", re.I)

_NO = re.compile(r"^\W*(?:no|nope|none|neither|never|not|n/?a|false|decline|prefer not|(?:i |we )?(?:have|do|am|was|did|will|would|has)(?:n['’]?t| not| never| no)"
                 r"|i (?:decline|prefer not|never|choose not))\b|does not apply|there (?:are|is) (?:no|none)\b", re.I)


def _tidy(text: str) -> str:
    return " ".join(visible((text or "")[:20000]).split())[:3000].replace("’", "'")


def says_no(answer: str) -> bool:
    """A plain no, "N/A" or "prefer not to say" (or nothing). All else counts as a yes."""
    answer = _tidy(answer)
    return not answer or bool(_NO.search(answer))


def _worked_here(q: str, company: str) -> bool:
    return bool(re.search(_YOU, q, re.I)) and not _NOT_WORKED.search(q) and _job_here(q, company)


def _job_here(q: str, company: str) -> bool:
    name = re.escape(" ".join(company.split()))
    who = rf"(?:(?:the )?{name}(?!\w)|{_US}))" if name else rf"{_US})"
    job = r"\b(?:employ(?:ed|ee|ment)|intern(?:ed|ship)?|contract(?:ed|or)|consult(?:ed|ant)|worked (?:for|at|here)|work (?:for|at))\b"
    if re.search(rf"{job}{_NEAR}(?<!\w){who}", q, re.I) or re.search(r"\bworked (?:for|at|with) us\b|\bwork(?:ed)? here\b", q, re.I):
        return True
    if name and re.search(rf"\b(?:current|former|previous|past|prior)(?:ly)?\b{_NEAR}(?<!\w){name}{_NEAR}\b(?:employee|intern|contractor)\b", q, re.I):
        return True
    return bool(_A_NAME.search(q) or re.search(job + _NEAR + _AFTER_NAME.pattern, q, re.I))


def serious_kind(question: str, company: str = "") -> str | None:
    """"family", "worked", "criminal", or None for any other question. A follow-up
    ("If yes, who?") is None: the question above it is the serious one."""
    if split_above(question) or is_followup(question):
        return None
    q = _tidy(question)
    if _FAMILY.search(q) and not _NOT_FAMILY.search(q):
        return "family"
    if _CRIMINAL.search(q) and not _NOT_CRIMINAL.search(q):
        return "criminal"
    return "worked" if _worked_here(q, company) else None


def denial_kind(question: str, company: str = "") -> str | None:
    """The kind of a statement that DENIES it ("I certify that I have never been
    convicted"): there "Yes" is the harmless answer and "No" the serious one."""
    if split_above(question) or is_followup(question):
        return None
    q = _tidy(question)
    if not _STATES.search(q) or _NO_STATEMENT.search(q):
        return None
    if _DENIES_CRIME.search(q):
        return "criminal"
    if _DENIES_FAMILY.search(q) and _FAMILY_HERE.search(q):
        return "family"
    return "worked" if _DENIES_JOB.search(q) and _job_here(q, company) else None


def bad_answer(question: str, company: str = "") -> str | None:
    """The answer ("Yes" or "No") that must not go out unconfirmed, or None."""
    return "Yes" if serious_kind(question, company) else "No" if denial_kind(question, company) else None


def is_bad(question: str, answer: str, company: str = "") -> bool:
    bad = bad_answer(question, company)
    return bool(bad and (answer or "").strip()) and says_no(answer) == (bad == "No")


def affirm(options) -> str:
    """"Yes" in the form's own words."""
    return next((o for o in options or [] if _AGREE.match(_tidy(o))), "Yes")


def _who(company: str) -> str:
    return " ".join((company or "").lower().split())


class ConfirmedAnswers(JsonStore):
    """Your answers to serious questions, each for one company."""
    shape = dict.fromkeys(("match", "key", "company", "question", "answer", "ts"), str)

    def find(self, question: str, company: str = "") -> dict | None:
        """{answer, ts} you gave for this question at this very company, else None."""
        key, best, score = normkey(question, company), None, 0.0
        if not key:
            return None
        with self._lock:
            self._load()
            mine = [it for it in self._data if _who(it.get("company", "")) == _who(company)]
        for it in mine:
            k = it.get("key", "")
            r = 1.1 if k == key else similarity(key, k, 0.9)
            if r > score and (k == key or same_question(key, k, question, it.get("question", ""))):
                best, score = it, r
        return {"answer": best["answer"], "ts": best.get("ts", "")} if best and best.get("answer") else None

    def get(self, question: str, company: str = "") -> str | None:
        found = self.find(question, company)
        return found["answer"] if found else None

    def all(self) -> list[dict]:
        with self._lock:
            self._load()
            return [dict(it) for it in reversed(self._data)]

    def save(self, question: str, answer: str, company: str = "") -> bool:
        key, answer = normkey(question, company), (answer or "").strip()
        if not key or not answer:
            return False
        ident = hashlib.sha256(f"{_who(company)}\n{key}".encode()).hexdigest()[:20]
        entry = {"match": f"confirm:{ident}", "key": key, "company": company, "question": question, "answer": answer,
                 "ts": _now()}
        with self._writing():
            if not self._ready():
                return False
            self._data = [it for it in self._data if it.get("match") != entry["match"]] + [entry]
            return self._write()

    def update(self, match: str, answer: str) -> bool:
        with self._writing():
            it = next((i for i in self._data if i.get("match") == match), None) if self._ready() else None
            if it is None or not (answer or "").strip():
                return False
            it.update(answer=answer.strip(), ts=_now())
            return self._write()

    def delete(self, match: str) -> bool:
        return self._drop(lambda it: it.get("match") == match)

    def forget(self, question: str, company: str = "") -> bool:
        """Take back what find() would return for this question at this company."""
        key = normkey(question, company)
        return self._drop(lambda it: _who(it.get("company", "")) == _who(company) and (
            it.get("key") == key or bool(similarity(key, it.get("key", ""), 0.9))))

    def _drop(self, gone) -> bool:
        with self._writing():
            if not self._ready():
                return False
            left = [it for it in self._data if not gone(it)]
            if len(left) == len(self._data):
                return False
            self._data = left
            return self._write()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
