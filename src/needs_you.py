"""What the dashboard's "Needs You" page shows: every open question once, with the
applications waiting on it, and the held applications that only need your click.

It is worked out from the stores each time. Nothing is marked "answered", so the page
can't disagree with what the bot will really type: a held application is ready when
every guess on it has an answer the form accepts, saved AFTER the bot got stuck. An
answer it already had back then didn't work, so that question still needs you."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime

from .choices import choice_key, choices_key, split_choices
from .followups import is_followup, split_above
from .question_match import normkey
from .serious import NEEDS_OK, bad_answer, is_bad

LEFT_BLANK = "(required, left blank)"
CANNOT_SAVE = "This one can't be answered here. Check the screenshot, or fill the form yourself."
NOT_A_CHOICE = "This form doesn't offer that. Pick from its choices."


def fitting(brain, answer: str, options, multi) -> str | None:
    """`answer` in the form's own words, or None if the form has nothing like it."""
    if not options:
        return answer or None
    whole = next((o for o in options if choice_key(o) == choice_key(answer)), None)
    if whole:
        return whole
    several = split_choices(answer, options)
    if len(several) > 1:
        return ", ".join(several) if multi is not False else None
    if len(answer) > 1000 + 2 * max(map(len, options)):      # an essay is no choice, and matching it is slow
        return None
    return brain.snap_to_option_confident(answer, options) if answer else None


def _epoch(ts) -> float:
    try:
        return float(ts)
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(ts).timestamp()
    except (TypeError, ValueError, OverflowError):
        return 0.0


class _Answers:
    """Saved answers, looked up once per question and company."""

    def __init__(self, brain):
        self.brain, self._general = brain, {}

    def general(self, question: str, company: str) -> dict | None:
        k = (normkey(question, company), company)
        if k not in self._general:
            # A follow-up is answered for its exact pair only: see _followup_answer().
            exact = " (answered: " in question and " → " in question
            self._general[k] = self.brain.learned.find(question, company, exact=exact)
        return self._general[k]

    def state(self, question: str, options, multi, company: str, since) -> dict:
        """done: the answer to be used, or None. saved: what you answered before,
        and whether it fits this form."""
        since = int(_epoch(since))              # saved times have whole seconds
        saved = {}
        serious = bad_answer(question, company)
        if serious:
            yours = self.brain.confirmed.find(question, company)
            fit = fitting(self.brain, yours["answer"], options, multi) if yours else None
            if fit and _epoch(yours["ts"]) >= since:
                return {"done": fit}
        for found in (self.brain.choices.find(question, options, company), self.general(question, company)):
            if not found or is_bad(question, found["answer"], company):      # a serious one that isn't for this company
                continue
            fit = fitting(self.brain, found["answer"], options, multi)
            if fit and _epoch(found["ts"]) >= since:
                return {"done": fit}
            saved = saved or {"saved": found["answer"], "fits": bool(fit)}
        return {"done": None, **saved}


def build(pending, review, skipped, brain, reached=()) -> dict:
    """{questions, ready, always}. reached: links of jobs that were already sent."""
    answers, cards, ready, guess_ok = _Answers(brain), {}, [], {}

    def card(question, options, multi, company, learnable=True, note=""):
        key, offered = normkey(question, company), choices_key(options, company)
        bad, parts = bad_answer(question, company), split_above(question)
        lost = not parts and is_followup(question)      # saved without the question above: no answer can be reused
        learnable = learnable and not lost
        same = [key, offered, learnable] + ([company] if bad else [])       # a serious answer is for one company
        ident = hashlib.sha256(json.dumps(same).encode()).hexdigest()[:20]
        above, above_answer, ask = parts or ("", "", question)
        c = cards.setdefault(ident, {
            "id": ident, "question": question, "options": options, "multi": bool(multi), "note": note,
            "learnable": learnable, "company": company, "companies": [], "apps": [], "seen": 0,
            "saved": None, "fits": None, "keys": [], "blank": False, "bad": bad, "confirm": False,
            "above": above, "above_answer": above_answer, "ask": ask, "lost": lost})
        c["multi"] = c["multi"] or bool(multi)
        if company and company not in c["companies"]:
            c["companies"].append(company)
        return key, c

    latest = {}
    for it in review.list():
        latest[it.get("url") or it.get("id")] = it
    for it in latest.values():
        if it.get("url") and it["url"] in reached:
            continue
        company = it.get("company") or ""
        app = {k: it.get(k) or "" for k in ("id", "company", "role", "shot", "ats", "url", "ts")}
        done, is_open, seen = [], False, set()
        for g in it.get("guesses") or []:
            q, options, multi = g.get("question") or "", list(g.get("options") or []), g.get("multi")
            if not q or (q, *options) in seen:      # some forms ask the same thing three times
                continue
            seen.add((q, *options))
            learnable, note = g.get("learnable", True) is not False, g.get("note") or ""
            learnable = learnable and bool(split_above(q) or not is_followup(q))
            blank, confirm = LEFT_BLANK in note, NEEDS_OK in note
            st = answers.state(q, options, multi, company, it.get("ts")) if learnable else {"done": None}
            if st["done"]:
                done.append({"question": q, "answer": st["done"], "guess": False})
                continue
            if not blank and not confirm:
                if q not in guess_ok:
                    guess_ok[q] = skipped.is_skipped(q)
                if guess_ok[q]:
                    done.append({"question": q, "answer": "", "guess": True})
                    continue
            is_open = True
            key, c = card(q, options, multi, company, learnable, note)
            c["blank"], c["confirm"] = c["blank"] or blank, c["confirm"] or confirm
            c["seen"] += 1
            c["apps"].append(app)
            if c["saved"] is None and st.get("saved"):
                c.update(saved=st["saved"], fits=st["fits"])
        if not is_open:
            ready.append({**app, "answers": done})

    by_key = {}
    for c in cards.values():
        by_key.setdefault(normkey(c["question"], c["company"]), []).append(c)
    for p in pending.list():
        q, key, companies = p.get("question") or "", p.get("match") or "", p.get("companies") or []
        if not q:
            continue
        shown = by_key.get(key)
        if shown:                               # already there, with its applications
            for c in shown:
                c["keys"].append(key)
                c["seen"] = max(c["seen"], int(p.get("seen") or 1))
            continue
        options = list(p.get("options") or [])
        one_each = bad_answer(q, (companies or [""])[0])
        for company in (companies or [""])[:None if one_each else 1]:
            st = answers.state(q, options, p.get("multi"), company, p.get("last_seen"))
            if st["done"] or skipped.is_skipped(q):
                continue
            _, c = card(q, options, p.get("multi"), company)
            c.update(companies=[company] if one_each and company else list(companies), seen=int(p.get("seen") or 1),
                     saved=st.get("saved"), fits=st.get("fits"), shared=len(companies) > 1)
            c["keys"].append(key)
    questions = _by_application(cards.values())
    ready.sort(key=lambda a: -_epoch(a["ts"]))
    return {"questions": questions, "ready": ready, "always": skipped.list()}


def _by_application(cards) -> list[dict]:
    """The questions of one application together, in the form's order, and the applications
    that need the fewest answers first. A question several applications share comes once,
    with the first of them. `group` says which one, and how many answers it still needs."""
    cards = list(cards)
    apps, of = {}, {}
    for c in cards:
        c["group"] = None
        for a in c["apps"]:
            apps[a["id"]] = a
            if c not in of.setdefault(a["id"], []):
                of[a["id"]].append(c)
    out = []
    for ident in sorted(of, key=lambda i: (len(of[i]), -_epoch(apps[i]["ts"]))):
        group = {k: apps[ident][k] for k in ("id", "company", "role")} | {"left": len(of[ident])}
        for c in of[ident]:
            if c["group"] is None:
                c["group"] = group
                out.append(c)
    rest = [c for c in cards if c["group"] is None]
    return out + sorted(rest, key=lambda c: (-c["seen"], c["question"]))


def answer_card(card: dict, answer: str, pending, brain) -> dict:
    """Save your answer to one question: {ok, answer} or {ok: False, error?}. "only" names
    the one company a serious answer was saved for."""
    answer = (answer or "").strip()
    question, options, company = card["question"], card["options"], card["company"]
    if not card["learnable"]:
        return {"ok": False, "error": CANNOT_SAVE}
    if not answer:
        return {"ok": False, "error": "Type or pick an answer first."}
    if options:
        fit = fitting(brain, answer, options, card["multi"])
        if fit is None:
            return {"ok": False, "error": NOT_A_CHOICE}
        answer = fit
    if card["bad"]:
        if is_bad(question, answer, company):
            if not brain.confirmed.save(question, answer, company):
                return {"ok": False}
            for key in [] if card.get("shared") else card["keys"]:       # still open for the other companies
                pending.remove(key)
            return {"ok": True, "answer": answer, "only": company}
        brain.confirmed.forget(question, company)
    if options:
        if not brain.choices.save(question, options, fit, company):
            return {"ok": False}
        # The general answer stays ("Master's Degree" for "MS/MA"), unless there is
        # none yet, or it was one of these very choices: then you are correcting it.
        old = brain.learned.get(question, company)
        if old is None or (old != fit and split_choices(old, options)):
            if not brain.learned.save(question, fit, company):
                return {"ok": False}
        answer = fit
    elif not brain.learned.save(question, answer, company):
        return {"ok": False}
    for key in card["keys"]:
        pending.remove(key)
    return {"ok": True, "answer": answer}
