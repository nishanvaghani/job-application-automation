"""Questions that only make sense together with the one above them.

"If YES to the above question, please list the entity" says nothing by itself: the
bot has to know what was asked above and what it answered. It also must never reuse
an answer given under a different question. This module decides which questions are
like that, which question they refer to, and whether they apply at all.

Not for self-contained conditions ("If not in Chicago, are you willing to relocate?"):
those can be answered, and reused, on their own.
"""
from __future__ import annotations

import re
from typing import NamedTuple

from .question_match import visible

_QUOTE = "\"'“”‘’`"
_Q = rf"[{_QUOTE}]"
_ABOVE = r"(?:above|previous|prior|preceding|last)"
_ASKED = r"(?:question|answer|response|selection)"
_CHOSE = r"(?:answer(?:ed)?|select(?:ed)?|choose|chose|chosen|respond(?:ed)?|check(?:ed)?|mark(?:ed)?|said|say|indicated)"
# "COI 5. If …", "**If …", "3) If …"
_START = r"^[^\w]*(?:[a-z]{0,4}\s?\d{1,2}\s?[a-z]?[.):]\s*)?"

_FOLLOWUP_RES = [re.compile(_START + p, re.I) for p in (
    rf"if\s+{_Q}?(?:yes|no|so|other)\b",
    r"if\s+not\s*(?:,|please\b|which\b|why\b|what\b)",
    rf"if\s+(?:you\s+)?(?:have\s+)?{_CHOSE}\s+(?:with\s+)?(?:{_Q}|yes\b|no\b|other\b)",
    rf"if\s+(?:you\s+)?{_CHOSE}\b.*\babove\b",
    rf"if\b.*\b{_ABOVE}\s+{_ASKED}\b", rf"if\b.*\b{_ASKED}s?\s+(?:is\s+)?above\b",
    rf"if\b.*\bto\s+(?:the\s+)?above\b", rf"if\b.*\bquestion\s+#?\d",
    rf".*\byour\s+{_ASKED}\s+(?:above|to\s+(?:the\s+)?(?:question\s+above|{_ABOVE}\s+question))\b",
)]

_NO = re.compile(r"^\W*(?:no|none|never|not|n/?a|i (?:have|do|am|was|did|will|would)(?:n[’']t| not| never))\b", re.I)
_YES = re.compile(r"^\W*yes\b", re.I)
_SAYS_NA = re.compile(r"\bn/a\b|\bnot applicable\b|leave (?:this |it )?blank", re.I)
_NA_OPTION = re.compile(r"^\W*(?:n/?a|not applicable|none(?: of (?:the|these).*)?|does not apply)\b(?!\w)", re.I)


class Above(NamedTuple):
    """The question a follow-up refers to. applies: False = the follow-up is not meant
    for this answer; None = can't tell."""
    question: str
    answer: str
    applies: bool | None


def _tidy(text: str) -> str:
    """Single spaces, no runs of symbols, and at most a long paragraph: a page can put
    anything in a label, and the patterns below must stay quick on it."""
    return re.sub(r"([^\w\s])\1{3,}", r"\1", " ".join(visible((text or "")[:20000]).split()))[:3000]


def is_followup(label: str) -> bool:
    label = _tidy(label)
    return any(r.match(label) for r in _FOLLOWUP_RES)


def _polarity(answer: str) -> bool | None:
    if _YES.match(answer or ""):
        return True
    return False if _NO.match(answer or "") else None


def _plain(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s.lower()).split())


def _conditions(label: str) -> list[bool | str]:
    """What the answer above must be: True (yes), False (no) or a quoted option."""
    out: list[bool | str] = []
    for m in re.finditer(
            rf"\bif\s+(?:the\s+)?(?:(?:{_ABOVE}\s+)?{_ASKED}\s+(?:above\s+)?(?:is|was)\s+)?"
            rf"(?:you\s+)?(?:have\s+)?(?:{_CHOSE}\s+)?(?:with\s+)?"
            rf"(?:{_Q}(?P<quoted>[^{_QUOTE}]+){_Q}?|(?P<word>yes|so|no|not|other)\b)", label, re.I):
        said = (m.group("quoted") or m.group("word")).strip(" .,:;")
        low = said.lower()
        # "if not in Chicago" is a condition of its own, not an answer to look up
        if low == "not" and not re.match(r"\s*(?:,|please\b|which\b|why\b|what\b)", label[m.end():], re.I):
            continue
        out.append(True if low in ("yes", "so") else False if low in ("no", "not") else said)
    return out


def _holds(cond: bool | str, answer: str) -> bool | None:
    if not (answer or "").strip():
        return None
    if isinstance(cond, bool):
        got = _polarity(answer)
        return None if got is None else got == cond
    return f" {_plain(cond)} " in f" {_plain(answer)} "


def applies(label: str, answer: str) -> bool | None:
    """Is this follow-up meant for someone who gave `answer` above?"""
    label, answer = _tidy(label), _tidy(answer)
    conds = _conditions(label)
    if not conds:
        return None
    got = _holds(conds[0], answer)
    # "If yes, do X. If no, do Y." is meant for everyone, unless Y is just "write N/A".
    if got is False and len(conds) > 1 and not _SAYS_NA.search(label):
        return None
    return got


def _numbered(previous: list[dict], n: str) -> dict | None:
    for q in reversed(previous):
        if re.match(rf"^\W*(?:[a-z]{{1,9}}\s?)?#?{n}\s?[.):]", q["question"], re.I):
            return q
    return None


def pick_above(label: str, previous: list[dict]) -> Above:
    """`previous`: the form's earlier questions in order, each {question, answer, choice}."""
    label = _tidy(label)
    previous = [{**q, "question": _tidy(q["question"]), "answer": _tidy(q["answer"])} for q in previous]
    refs = re.findall(rf"{_Q}?\b(yes|no)\b{_Q}?\s+(?:to|for|in|on)\s+(?:the\s+)?question\s+#?(\d{{1,2}})", label, re.I)
    numbers = [n for _, n in refs] or re.findall(r"\bquestion\s+#?(\d{1,2})\b", label, re.I)
    if numbers:
        found = [_numbered(previous, n) for n in numbers]
        if not all(found):
            return Above("", "", None)
        got = ([_holds(yn.lower() == "yes", q["answer"]) for (yn, _), q in zip(refs, found)]
               or [applies(label, found[0]["answer"])])
        return Above(" / ".join(q["question"] for q in found), " / ".join(q["answer"] for q in found),
                     False if False in got else None if None in got else True)
    yes_no = any(isinstance(c, bool) for c in _conditions(label)[:1])
    for q in reversed(previous):
        # Several follow-ups can hang off one question; skip back over them, unless
        # one is itself a yes/no question that this could be about.
        if is_followup(q["question"]) and not (
                yes_no and q["choice"] and (_YES.match(q["answer"]) or re.match(r"\W*no\b", q["answer"], re.I))):
            continue
        return Above(q["question"], q["answer"], applies(label, q["answer"]))
    return Above("", "", None)


def question_with_above(label: str, above: Above) -> str:
    """Both questions in one line: what you are asked, and what the answer is saved under."""
    if not above.question:
        return label
    return f"{above.question} (answered: {above.answer or 'nothing yet'}) → {label}"


def split_above(question: str) -> tuple[str, str, str] | None:
    """(question above, its answer, the follow-up) out of question_with_above(), else None."""
    above, _, rest = (question or "").partition(" (answered: ")
    answer, arrow, label = rest.partition(") → ")
    return (above, answer, label) if arrow else None


def wants_na(label: str) -> bool:
    """The form itself says to write N/A when this doesn't apply."""
    return bool(_SAYS_NA.search(_tidy(label)))


def na_option(options) -> str | None:
    return next((o for o in options or [] if _NA_OPTION.match(_tidy(o))), None)


# The form's questions that come before `el`, in page order, with what is filled in.
QUESTIONS_ABOVE_JS = """el => {
  const text = n => ((n && n.innerText) || '').trim();
  const shown = e => e.getClientRects().length || (e.parentElement && e.parentElement.getClientRects().length);
  const byFor = e => e.id ? document.querySelector(`label[for="${CSS.escape(e.id)}"]`) : null;
  const byAria = e => (e.getAttribute('aria-labelledby') || '').split(/\\s+/).filter(Boolean)
      .map(i => text(document.getElementById(i))).filter(Boolean).join(' ');
  const own = e => text(byFor(e)) || text(e.closest('label'));
  const near = (e, sel) => {      // the nearest label/legend around or before it
    for (let h = e.parentElement, d = 0; h && d < 7; h = h.parentElement, d++) {
      const l = [...h.querySelectorAll(sel)].filter(x => text(x)
          && (x.compareDocumentPosition(e) & Node.DOCUMENT_POSITION_FOLLOWING)).pop();
      if (l) return text(l);
    }
    return '';
  };
  const unitOf = e => {
    const yn = e.closest("div[class*='_yesno_']"); if (yn) return yn;
    const rs = e.closest('.select__control'); if (rs) return rs;
    if (e.type === 'radio' && e.name)
      return document.querySelector(`input[type=radio][name="${CSS.escape(e.name)}"]`);
    if (e.type === 'checkbox') {
      const fs = e.closest('fieldset');
      if (fs && fs.querySelectorAll('input[type=checkbox]').length > 1) return fs.querySelector('input[type=checkbox]');
    }
    return e;
  };
  const groupLabel = (e, members) => {
    const fs = e.closest('fieldset'), lg = fs && fs.querySelector('legend');
    if (text(lg)) return text(lg);
    for (let h = e.parentElement, d = 0; h && d < 7; h = h.parentElement, d++) {
      if (!members.every(m => h.contains(m))) continue;
      const a = byAria(h); if (a) return a;
      let t = text(h);
      members.forEach(m => { const l = own(m); if (l) t = t.replace(l, ' '); });
      t = t.replace(/\\s+/g, ' ').trim();
      if (t) return t;
    }
    return near(e, 'label, legend');
  };
  const me = unitOf(el), seen = new Set(), out = [];
  const all = document.querySelectorAll("input, textarea, select, div[class*='_yesno_'], .select__control");
  for (const c of all) {
    if (['hidden', 'file', 'submit', 'button', 'image', 'reset', 'password', 'search'].includes(c.type)
        && c.tagName === 'INPUT') continue;
    const u = unitOf(c);
    if (seen.has(u)) continue;
    seen.add(u);
    if (u === me || !(u.compareDocumentPosition(me) & Node.DOCUMENT_POSITION_FOLLOWING) || !shown(u)) continue;
    let question = '', answer = '', choice = true;
    if (u.matches("div[class*='_yesno_']")) {
      question = near(u, 'label, legend');
      const on = [...u.querySelectorAll('button')].find(b => /_active_|_selected_/.test(b.className)
          || b.getAttribute('aria-pressed') === 'true' || b.getAttribute('aria-checked') === 'true');
      answer = text(on);
    } else if (u.matches('.select__control')) {
      const i = u.querySelector('input');
      question = (i && (text(byFor(i)) || byAria(i))) || near(u, 'label, legend');
      answer = [...u.querySelectorAll('.select__single-value, .select__multi-value__label')].map(text).join(', ');
    } else if (u.type === 'radio' || u.type === 'checkbox') {
      const fs = u.closest('fieldset');
      const m = u.type === 'radio' && u.name
        ? [...document.querySelectorAll(`input[type=radio][name="${CSS.escape(u.name)}"]`)]
        : (fs ? [...fs.querySelectorAll('input[type=checkbox]')] : [u]);
      if (m.length > 1) {
        question = groupLabel(u, m);
        answer = m.filter(x => x.checked).map(x => own(x) || x.value).join(', ');
      } else { question = own(u); answer = u.checked ? 'Yes' : ''; }
    } else {
      question = own(u) || byAria(u) || u.getAttribute('aria-label') || near(u, 'label, legend');
      if (u.tagName === 'SELECT') {
        const o = u.selectedOptions[0];
        answer = o && u.value && !/^select\\b/i.test(text(o)) ? text(o) : '';
      } else { choice = false; answer = u.value || ''; }
    }
    if (question) out.push({question, answer, choice});
  }
  const mine = me.matches('.select__control, div') ? [me, ...me.querySelectorAll('input')]
      : me.type === 'radio' ? [...document.querySelectorAll(`input[type=radio][name="${CSS.escape(me.name)}"]`)] : [me];
  const holder = me.closest('fieldset, [role=radiogroup], [role=group]');
  const required = mine.some(x => x.required || x.getAttribute('aria-required') === 'true')
      || (me.type === 'radio' && !!holder && holder.getAttribute('aria-required') === 'true');
  return {previous: out, required};
}"""
