"""Score how well a job matches the candidate's resume, so the bot can apply to
only the BEST-fitting, most-recent few instead of everything.

Deterministic (no LLM needed — works even when Puter is out of credit): scores
the job title (primary signal) + description (when available) + seniority fit
against the candidate's target roles and skills from profile.yaml. Ranking is
match-score first, recency second.
"""
from __future__ import annotations

import re

from .discover import Job, age_hours

# Target finance roles, highest-fit first. Best single match sets the base score.
_ROLE_WEIGHTS: list[tuple[tuple[str, ...], int]] = [
    (("financial planning and analysis", "fp&a", "fp & a", "fpa"), 60),
    (("financial analyst", "finance analyst"), 58),
    (("strategic finance", "finance & strategy", "finance and strategy"), 54),
    (("fp&a analyst", "fp&a manager", "planning analyst", "budget analyst",
      "revenue analyst"), 56),
    (("corporate finance",), 50),
    (("financial modeling", "financial modelling"), 48),
    (("financial planning",), 46),
    (("financial reporting", "finance business partner", "finance partner"), 42),
    (("finance manager", "finance associate", "finance lead"), 40),
    (("treasury",), 38),
    (("financial operations", "finance operations", "fp&a"), 40),
    (("financial", "finance"), 22),   # generic finance fallback
]

# Skills/tools from the candidate's resume. Each hit (title or description) adds.
_SKILLS = ("forecasting", "forecast", "budgeting", "budget", "variance", "scenario",
    "sensitivity", "modeling", "modelling", "valuation", "p&l", "pnl", "roi",
    "excel", "vba", "sql", "power bi", "powerbi", "tableau", "python", "snowflake",
    "netsuite", "sap", "erp", "gaap", "asc 606", "asc 740", "dashboard", "kpi",
    "pro forma", "m&a", "capital", "revenue", "cost", "margin", "ebitda", "audit",
    "reporting", "planning", "analytics", "decision support", "stakeholder")

# Seniority fit for ~4 yrs experience (Analyst/Senior/Manager sweet spot).
_SENIORITY = {"analyst": 8, "associate": 6, "senior": 5, "sr.": 5, "manager": 5,
    "specialist": 4, "ii": 3, "iii": 2, "lead": 2, "principal": -6, "staff": -2,
    "chief": -10, "svp": -12, "evp": -12}

# Role types that share a finance word but aren't finance-analyst jobs.
_NEGATIVE = ("engineer", "developer", "software", "data scientist", "scientist",
    "account executive", "account manager", "sales", "designer", "marketing",
    "recruit", "counsel", "attorney", "customer success", "support", "solutions",
    "product manager", "program manager", "partnerships")


def score_match(job: Job, profile: dict | None = None) -> int:
    """0-100 resume-fit score for a job (title-centric; description when present)."""
    title = (job.title or "").lower()
    desc = (job.description or "").lower()
    if not title:
        return 0

    base = 0
    for terms, w in _ROLE_WEIGHTS:
        if any(t in title for t in terms):
            base = w
            break
    if base == 0 and any(t in desc for t in ("fp&a", "financial analyst",
                                             "financial planning and analysis")):
        base = 30  # finance role evident only from the description

    skill_title = sum(3 for s in _SKILLS if s in title)
    skill_desc = min(sum(1 for s in _SKILLS if s in desc), 18)  # cap description bonus
    seniority = 0
    for word, pts in _SENIORITY.items():
        if re.search(rf"\b{re.escape(word)}\b", title):
            seniority += pts
    penalty = -40 if any(n in title for n in _NEGATIVE) else 0

    score = base + min(skill_title, 18) + skill_desc + seniority + penalty
    return max(0, min(100, score))


def rank_jobs(jobs: list[Job], profile: dict | None = None,
              now=None) -> list[tuple[int, Job]]:
    """Return [(score, job)] sorted by match score (desc), then recency (newest).
    Use the first N for 'apply to the top-N best, most-recent matches'."""
    scored = [(score_match(j, profile), j) for j in jobs]
    scored.sort(key=lambda t: (-t[0], age_hours(t[1])))
    return scored


def top_matches(jobs: list[Job], n: int, profile: dict | None = None) -> list[Job]:
    return [j for _, j in rank_jobs(jobs, profile)[:n]]
