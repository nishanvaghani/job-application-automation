"""Puter-backed LLM layer.

Puter exposes an OpenAI-COMPATIBLE endpoint, so we drive it with the standard
`openai` SDK and just point base_url at Puter and use the Puter token as the
api_key. That gives us GPT, Claude, Gemini, etc. behind one interface.

Docs: https://developer.puter.com/tutorials/use-openai-sdk-with-puter/
If Puter changes the path or model-id format, override PUTER_BASE_URL in .env
and the model ids in config/settings.yaml — no code change needed.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass

from openai import OpenAI
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from .answer_cache import AnswerCache
from .config import Config


def _is_transient(exc: Exception) -> bool:
    """Retry only transient failures. Permanent ones (out of funds, bad auth/request)
    should fail fast so we fall through to the next model immediately."""
    code = getattr(exc, "status_code", None)
    return code not in (400, 401, 402, 403, 404)


def _is_insufficient_funds(exc: Exception) -> bool:
    return getattr(exc, "status_code", None) == 402 or "insufficient_funds" in str(exc).lower()


@dataclass
class QuestionContext:
    """Everything the model needs to answer one application question."""

    question: str
    field_type: str            # "text" | "textarea" | "select" | "multiselect" | "boolean"
    options: list[str] | None  # for select/multiselect/boolean; else None
    company: str
    job_title: str
    # False for company-specific essays ("why us?"): never read from or saved to
    # the answer cache, or one employer's essay is sent to the next.
    cacheable: bool = True


SYSTEM_PROMPT = """You are filling out a job application on behalf of the candidate \
described below. Answer the single question as the candidate, in the first person.

HARD RULES:
- NEVER invent facts (employers, dates, degrees, numbers) not supported by the \
candidate context. If the context doesn't cover it, give an honest, neutral answer.
- Be concise and professional. No preamble, no "As an AI", no markdown.
- If the question expects a choice from a provided option list, reply with EXACTLY \
one of the options, verbatim, and nothing else.
- For yes/no questions, reply with just "Yes" or "No" unless options say otherwise.
"""

# How written answers should read: the humanizer skill (.claude/skills/humanizer) cut
# down to what a small model can follow. Never sent for choices from a list.
WRITING_STYLE = """
WRITING STYLE (the hard rules above always win; never add, drop or soften a fact to fit it):
- If a yes/no, a number, a date or a few words answer the question, give just that.
- Otherwise write like a real engineer answering a person: plain words, "I", \
contractions, sentences of different lengths. Usually 2 to 5 sentences.
- Start with the answer. No warm-up such as "I'm thrilled", "I'm excited to", \
"Great question", "As a passionate...".
- Back a claim with one real detail from the candidate context (a project, tool or \
result) instead of praise. If there is no such detail, keep it short.
- No sales talk or stock words: leverage, robust, seamless, cutting-edge, passionate, \
proven track record, delve, showcase, pivotal, dynamic, fast-paced, synergy, align with.
- No "not just X, but Y". No lists of three made to sound complete. No dashes joining \
clauses: use a full stop or a comma.
- Don't flatter the company or claim to know things about it that you weren't told.
- Stop when the question is answered. No closing summary, lesson or "I look forward to".
"""


# Unambiguous software-engineering title phrases -> relevant WITHOUT an LLM call.
SOFTWARE_TITLES = (
    "software engineer", "software developer", "software analyst", "full-stack",
    "full stack", "backend engineer", "backend developer", "back-end", "back end",
    "web developer", "application developer", "java developer", "java engineer",
    "python developer", "python engineer",
    "systems engineer", "platform engineer", "distributed systems", "cloud engineer",
    "devops", "site reliability", "sre", "data engineer", "cloud developer",
    "cloud infrastructure engineer", "platform developer",
)
# Role words meaning it's NOT a software-engineering job (even if it mentions tech/systems).
NONSOFTWARE_TITLES = (
    "financial analyst", "fp&a", "accountant", "accounting", "sales engineer",
    "sales", "account executive", "customer success", "recruiter", "recruiting",
    "counsel", "attorney", "legal", "marketing", "product manager", "program manager",
    "campaigns", "relationship manager", "support specialist", "designer",
    "data scientist", "data analyst", "business analyst",
)


class LLM:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        env = os.environ.get("USE_PUTER")
        self.puter_enabled = (
            env.strip().lower() in ("1", "true", "yes")
            if env is not None else bool(cfg.llm("use_puter", True))
        )
        if self.puter_enabled and not cfg.puter_token:
            raise RuntimeError(
                "PUTER_TOKEN is empty. Add it to .env, or set use_puter: false in settings."
            )
        self.client = OpenAI(api_key=cfg.puter_token or "disabled", base_url=cfg.puter_base_url)
        self.primary = cfg.llm("primary_model", "anthropic/claude-sonnet-4-6")
        self.fallbacks = cfg.llm("fallback_models", []) or []
        self.ensemble = bool(cfg.llm("ensemble", False))
        self.judge_model = cfg.llm("judge_model", self.primary)
        self.max_chars = int(cfg.llm("max_answer_chars", 900))
        self.temperature = float(cfg.llm("temperature", 0.4))
        self.relevance_filter = bool(cfg.llm("relevance_filter", True))
        self.relevance_model = str(cfg.llm("relevance_model", "google/gemini-3.1-flash-lite"))
        self._min_interval = float(cfg.llm("min_interval_seconds", 1.5))  # throttle: avoid Puter bursts
        self._last_call = 0.0
        self._out_of_funds = False  # once Puter returns 402, stop calling it this run
        # Learned answer cache: reuse prior answers so Puter is only hit for NEW questions.
        self.cache = (
            AnswerCache(cfg.root / "answers.sqlite3", float(cfg.llm("answer_cache_threshold", 0.86)))
            if cfg.llm("answer_cache", True) else None
        )
        self._candidate_context = ""  # set via set_context()

    def set_context(self, candidate_context: str) -> None:
        """candidate_context = profile about_me + parsed resume text."""
        self._candidate_context = candidate_context

    # --- low level ------------------------------------------------------------
    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=2, max=12),
           retry=retry_if_exception(_is_transient))
    def _chat(self, model: str, system: str, user: str) -> str:
        gap = self._min_interval - (time.monotonic() - self._last_call)
        if gap > 0:
            time.sleep(gap)  # pace calls so Puter's burst limit isn't tripped
        self._last_call = time.monotonic()
        resp = self.client.chat.completions.create(
            model=model,
            temperature=self.temperature,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )
        return (resp.choices[0].message.content or "").strip()

    def _try_models(self, system: str, user: str) -> str | None:
        if not self.puter_enabled or self._out_of_funds:
            return None  # Puter disabled (or out of credit) — never call it
        for model in [self.primary, *self.fallbacks]:
            try:
                out = self._chat(model, system, user)
                if out:
                    return out
            except Exception as exc:  # noqa: BLE001
                if _is_insufficient_funds(exc):
                    if not self._out_of_funds:
                        print("  ⚠ Puter is out of usage credit — AI free-text answers are paused "
                              "for this run (required fields still fill). Top up at puter.com to re-enable.")
                    self._out_of_funds = True
                    return None  # account-level: every model will 402, so stop trying
                print(f"  ! model {model} failed: {exc}")
        return None

    # --- public ---------------------------------------------------------------
    def is_relevant(self, title: str, description: str) -> bool:
        """Is this a software-engineering role for the candidate? Deterministic for
        clear titles (no LLM); the LLM is consulted only for genuinely ambiguous ones.
        On LLM failure it returns True, so a rate-limit can never silently drop a
        real match (the keyword discovery already pre-filtered to software roles)."""
        t = (title or "").lower()
        if any(k in t for k in SOFTWARE_TITLES):
            return True
        if any(k in t for k in NONSOFTWARE_TITLES):
            return False
        if not self.puter_enabled or self._out_of_funds:
            return True  # can't classify an ambiguous title without Puter -> default to apply
        snippet = (description or "")[:1500]
        user = (
            "Candidate targets: Software Engineer, Full-Stack Engineer, Backend "
            "Engineer/Developer, and similar software-engineering roles (Java, "
            "Spring Boot, distributed systems, microservices, cloud/AWS).\n\n"
            f"Job title: {title}\nJob description (excerpt):\n{snippet}\n\n"
            "Is THIS role a software-engineering/backend/full-stack developer role "
            "that fits the candidate — NOT a finance, sales, marketing, recruiting, "
            "legal, design, or support role that merely mentions software/systems? "
            "Answer strictly YES or NO."
        )
        system = "You are a strict job-relevance classifier. Reply with only YES or NO."
        try:
            out = self._chat(self.relevance_model, system, user)
        except Exception:  # noqa: BLE001 — fall back to the normal model chain
            out = self._try_models(system, user) or ""
        if not out:                  # classifier unavailable -> don't lose the job
            return True
        return out.strip().lower().startswith("y")

    def match_similar_question(self, new_question: str, candidates: list[str]) -> int | None:
        """Is `new_question` asking for the SAME underlying fact/choice as any of
        `candidates` (a handful of textually-similar-but-not-quite-matching
        already-answered questions — see LearnedAnswers.candidates())? Different
        companies phrase identical screening questions differently ("Are you a
        U.S. Citizen?" vs "Do you hold United States citizenship?"), which score
        low on plain character-level fuzzy matching despite meaning the same
        thing — this lets a genuinely-seen-before question reuse its answer
        instead of being guessed/held again purely because the wording differs.
        Returns the 1-based index of the matching candidate, or None if none
        match — including on any LLM failure, so this never fabricates a match
        when uncertain (a missed reuse just falls through to the normal
        guess/ask path, same as today; a WRONG reuse could confidently answer a
        real application incorrectly, which is the worse failure mode)."""
        if not candidates or not self.puter_enabled or self._out_of_funds:
            return None
        listing = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(candidates))
        user = (
            f'New question: "{new_question}"\n\n'
            f"Previously-answered questions:\n{listing}\n\n"
            "Is the new question asking for the SAME underlying fact or choice as "
            "ANY of the previously-answered ones, just worded differently by a "
            'different company\'s form? Only match if they\'re genuinely '
            'equivalent (e.g. "Are you a U.S. Citizen?" and "Do you hold United '
            'States citizenship?" match; "Are you a U.S. Citizen?" and "Are you '
            'authorized to work in the U.S.?" do NOT — different questions, even '
            "though both are about immigration). When unsure, do not match. "
            'Reply with ONLY the number of the matching question, or "0" if none match.'
        )
        system = ("You are a strict question-equivalence classifier for job-application "
                 "screening questions. Reply with only a number.")
        try:
            out = self._chat(self.relevance_model, system, user)
        except Exception:  # noqa: BLE001
            return None
        m = re.match(r"\s*(\d+)", out or "")
        if not m:
            return None
        n = int(m.group(1))
        return n if 1 <= n <= len(candidates) else None

    def answer(self, q: QuestionContext) -> str:
        is_text = q.field_type in ("text", "textarea")

        # 1) Reuse a saved answer for the same/similar question (no Puter call).
        #    ALL field types: a dropdown answered once is answered everywhere —
        #    the cached text re-snaps to each form's own option wording.
        self.last_source = "fallback"  # callers use this to flag guessed answers
        if self.cache and q.cacheable:
            hit = self.cache.lookup(q.question, q.field_type, q.company)
            if hit:
                self.last_source = "cache"
                return self._postprocess(hit, q)

        # 2) Genuinely new question -> ask Puter.
        user = self._build_user_prompt(q)
        if self.ensemble and is_text and self.puter_enabled and not self._out_of_funds:
            raw = self._answer_ensemble(q, user)
            out = raw
        else:
            raw = self._try_models(self._system_for(q), user)
            out = self._postprocess(raw or "", q)

        # 3) Save for future reuse (company templated out) — but ONLY when the
        #    model actually answered. The option-list fallback for an empty
        #    answer is a guess and must never be cached as if it were real.
        if raw:
            self.last_source = "model"
            if out and self.cache and q.cacheable:
                self.cache.save(q.question, out, q.field_type, q.company)
            return out

        # 4) AI unavailable (off / out of credit). For motivation-style essays,
        #    fall back to the editable cover-letter template instead of leaving
        #    a required field blank.
        if is_text and not q.options:
            tmpl = self._template_answer(q)
            if tmpl:
                self.last_source = "template"
                return self._postprocess(tmpl, q)
        return out

    # Questions the cover-letter template can answer when the AI is unavailable.
    _MOTIVATION_RE = re.compile(
        r"why\b[^?]{0,45}\b(interest|excited|join|apply|hire|"
        r"work (here|with|for|at)|this (role|position|company|team)|motivat)|"
        r"\binterest(ed)?\s+in\s+(this|the|our|join|work)|"
        r"what (interest|excite|draw|attract|motivate)s? you|"
        r"what makes you (a |an )?(good|great|strong|ideal|the right)?\s*(fit|candidate)|"
        r"tell us (about yourself|why)|cover letter|reason for applying|describe why",
        re.IGNORECASE)

    def _template_answer(self, q: QuestionContext) -> str:
        if not self._MOTIVATION_RE.search(q.question or ""):
            return ""
        tmpl = str(self.cfg.profile.get("default_cover_letter", "") or "").strip()
        if not tmpl:
            return ""
        text = tmpl.replace("{company}", q.company or "your company")
        text = text.replace("{role}", q.job_title or "this")
        return " ".join(text.split())  # collapse the YAML block's line breaks

    def _answer_ensemble(self, q: QuestionContext, user: str) -> str:
        """Ask every model, then have the judge pick the strongest answer."""
        candidates: list[tuple[str, str]] = []
        for model in [self.primary, *self.fallbacks]:
            try:
                out = self._chat(model, self._system_for(q), user)
                if out:
                    candidates.append((model, out))
            except Exception as exc:  # noqa: BLE001
                print(f"  ! ensemble model {model} failed: {exc}")
        if not candidates:
            return ""
        if len(candidates) == 1:
            return self._postprocess(candidates[0][1], q)

        numbered = "\n\n".join(
            f"[Answer {i+1}]\n{ans}" for i, (_, ans) in enumerate(candidates)
        )
        judge_user = (
            f"Question being answered:\n{q.question}\n\n"
            f"Candidate answers:\n{numbered}\n\n"
            "Reply with ONLY the single best answer's full text (the strongest, most "
            "honest, best-written one). Do not add commentary or a number."
        )
        best = self._try_models(
            "You are a strict editor choosing the best job-application answer.",
            judge_user,
        )
        return self._postprocess(best or candidates[0][1], q)

    # --- prompt building ------------------------------------------------------
    def _system_for(self, q: QuestionContext) -> str:
        written = q.field_type in ("text", "textarea") and not q.options
        return SYSTEM_PROMPT + (WRITING_STYLE if written else "") + self._context_block()

    def _context_block(self) -> str:
        return f"\n\n=== CANDIDATE CONTEXT ===\n{self._candidate_context}\n"

    def _build_user_prompt(self, q: QuestionContext) -> str:
        lines = [
            f"Company: {q.company}",
            f"Role: {q.job_title}",
            f"Question: {q.question}",
        ]
        if q.options:
            lines.append("Choose exactly one of these options (reply verbatim):")
            lines.extend(f"  - {o}" for o in q.options)
        if q.field_type in ("text", "textarea"):
            lines.append(f"(Keep it under ~{self.max_chars} characters.)")
        return "\n".join(lines)

    def _postprocess(self, text: str, q: QuestionContext) -> str:
        text = text.strip().strip('"').strip()
        if q.options:
            if not text:
                return ""   # model gave nothing — let the caller pick a SAFE default
            for opt in q.options:               # exact
                if text.lower() == opt.lower():
                    return opt
            for opt in q.options:               # substring
                if opt.lower() in text.lower():
                    return opt
            return text  # a real (if imperfect) answer — _snap_to_option matches it smartly
        if len(text) > self.max_chars:
            text = text[: self.max_chars].rsplit(" ", 1)[0] + "…"
        return text
