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


# Unambiguous finance-role title phrases -> relevant WITHOUT an LLM call.
FINANCE_TITLES = (
    "financial analyst", "fp&a", "fp & a", "fp and a", "finance analyst",
    "strategic finance", "corporate finance", "treasury analyst", "treasury manager",
    "financial planning", "financial model", "finance & strategy", "finance and strategy",
    "finance associate", "finance manager", "financial reporting", "revenue analyst",
    "financial planning and analysis", "financial risk", "fp&a manager",
)
# Role words meaning it's NOT a finance-analyst job (even if it mentions finance/treasury).
NONFINANCE_TITLES = (
    "engineer", "developer", "designer", "architect", "data scientist", "scientist",
    "sales", "account executive", "customer success", "recruiter", "recruiting",
    "counsel", "attorney", "legal", "marketing", "product manager", "program manager",
    "campaigns", "relationship manager", "support specialist",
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
        """Is this a finance-domain role for the candidate? Deterministic for clear
        titles (no LLM); the LLM is consulted only for genuinely ambiguous ones.
        On LLM failure it returns True, so a rate-limit can never silently drop a
        real match (the keyword discovery already pre-filtered to finance)."""
        t = (title or "").lower()
        if any(k in t for k in FINANCE_TITLES):
            return True
        if any(k in t for k in NONFINANCE_TITLES):
            return False
        if not self.puter_enabled or self._out_of_funds:
            return True  # can't classify an ambiguous title without Puter -> default to apply
        snippet = (description or "")[:1500]
        user = (
            "Candidate targets: Financial Analyst, FP&A, Finance Analyst, Treasury "
            "Analyst, Strategic/Corporate Finance, Financial Planning & Analysis, and "
            "similar finance-domain analyst roles.\n\n"
            f"Job title: {title}\nJob description (excerpt):\n{snippet}\n\n"
            "Is THIS role a finance-domain analyst/FP&A/treasury/strategic-finance "
            "role that fits the candidate — NOT an engineering, design, sales, "
            "marketing, recruiting, legal, or support role that merely mentions "
            "finance? Answer strictly YES or NO."
        )
        system = "You are a strict job-relevance classifier. Reply with only YES or NO."
        try:
            out = self._chat(self.relevance_model, system, user)
        except Exception:  # noqa: BLE001 — fall back to the normal model chain
            out = self._try_models(system, user) or ""
        if not out:                  # classifier unavailable -> don't lose the job
            return True
        return out.strip().lower().startswith("y")

    def answer(self, q: QuestionContext) -> str:
        is_text = q.field_type in ("text", "textarea")

        # 1) Reuse a saved answer for the same/similar question (no Puter call).
        #    ALL field types: a dropdown answered once is answered everywhere —
        #    the cached text re-snaps to each form's own option wording.
        self.last_source = "fallback"  # callers use this to flag guessed answers
        if self.cache:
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
            raw = self._try_models(SYSTEM_PROMPT + self._context_block(), user)
            out = self._postprocess(raw or "", q)

        # 3) Save for future reuse (company templated out) — but ONLY when the
        #    model actually answered. The option-list fallback for an empty
        #    answer is a guess and must never be cached as if it were real.
        if raw:
            self.last_source = "model"
            if out and self.cache:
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
                out = self._chat(model, SYSTEM_PROMPT + self._context_block(), user)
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
