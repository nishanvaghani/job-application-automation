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

# Target software-engineering roles, highest-fit first. Best single match sets the base score.
_ROLE_WEIGHTS: list[tuple[tuple[str, ...], int]] = [
    (("full-stack engineer", "full stack engineer", "full-stack developer",
      "full stack developer"), 60),
    (("software engineer", "software developer"), 58),
    (("backend engineer", "backend developer", "back-end engineer", "back-end developer"), 56),
    (("distributed systems engineer", "platform engineer", "systems engineer"), 54),
    (("java developer", "java engineer"), 52),
    (("cloud engineer", "devops engineer", "site reliability engineer", "sre"), 46),
    (("software analyst",), 44),
    (("application developer", "web developer"), 40),
    (("software", "engineer", "developer"), 22),   # generic software fallback
]

# Skills/tools from the candidate's resume. Each hit (title or description) adds.
_SKILLS = ("java", "spring boot", "spring", "hibernate", "microservices", "rest api",
    "rest", "api", "kafka", "node.js", "nodejs", "react", "angular", "redux",
    "mysql", "postgresql", "postgres", "mongodb", "redis", "nosql", "sql",
    "aws", "ec2", "s3", "rds", "lambda", "eks", "kubernetes", "docker",
    "jenkins", "github actions", "ci/cd", "cicd", "git", "junit", "mockito",
    "selenium", "tdd", "agile", "scrum", "solid", "clean code", "system design",
    "distributed systems", "python", "typescript", "javascript", "scalability",
    "performance", "observability", "caching")

# Seniority fit for 5+ yrs experience (mid/senior sweet spot).
_SENIORITY = {"senior": 6, "sr.": 6, "ii": 5, "iii": 4, "ii/iii": 5, "mid": 4,
    "lead": 2, "staff": 1, "principal": -2, "junior": -6, "intern": -20,
    "entry": -12, "manager": -6, "director": -12, "vp": -12}

# Role types that share a software word but aren't software-engineer jobs.
_NEGATIVE = ("financial analyst", "fp&a", "accountant", "sales engineer", "sales",
    "account executive", "account manager", "designer", "data scientist",
    "data analyst", "business analyst", "recruit", "counsel", "attorney",
    "customer success", "support", "solutions consultant", "marketing",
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
    if base == 0 and any(t in desc for t in ("software engineer", "backend developer",
                                             "full-stack developer", "microservices")):
        base = 30  # software-engineering role evident only from the description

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
