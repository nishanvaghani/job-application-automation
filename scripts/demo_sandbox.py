#!/usr/bin/env python3
"""Build a self-contained DEMO copy of the bot, filled with sample data.

Why: the real workspace holds personal data (profile, resume, application
history, Gmail token) that must never appear in screenshots or demos. This
script copies only the code into a separate folder and seeds it with a
fictional candidate, a small set of public job boards, and synthetic
application history, so the Control Center can be shown off safely.

    python3 scripts/demo_sandbox.py                 # builds ./demo_sandbox
    python3 scripts/demo_sandbox.py /tmp/autojob    # or anywhere you like
    cd demo_sandbox && python3 -m src.main --dashboard 8765

The sandbox is dry-run only (never_submit: true) and has no Gmail or LLM
credentials, so nothing in it can submit a real application.
"""
from __future__ import annotations

import json
import random
import re
import shutil
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
rng = random.Random(42)  # deterministic: the same demo every time

# Public, well-known boards so "Find & Apply" shows real live postings.
GREENHOUSE = ["stripe", "airbnb", "figma", "databricks", "discord", "robinhood",
              "coinbase", "dropbox", "reddit", "gitlab", "cloudflare", "instacart",
              "lyft", "pinterest", "twilio", "datadog", "asana", "brex", "samsara"]
LEVER = ["palantir", "spotify", "zoox"]
ASHBY = ["openai", "notion", "ramp", "linear", "supabase", "replit", "perplexity",
         "cohere", "deel"]

# Fictional employers for the synthetic history: no real application is implied.
FAKE_COMPANIES = [
    "Northwind Labs", "Acme Robotics", "Bluefin Analytics", "Cobalt Health",
    "Driftwood Systems", "Evergreen Fintech", "Foxglove AI", "Granite Cloud",
    "Harbor Logistics", "Ironclad Security", "Juniper Data", "Kestrel Mobility",
    "Lumen Payments", "Maple Insights", "Nimbus Devtools", "Orchid Bio",
    "Pinecone Media", "Quartz Commerce", "Redwood Energy", "Summit Learning",
    "Tidal Networks", "Umbra Games", "Vantage Retail", "Willow Insurance",
    "Xenon Semis", "Yarrow Travel", "Zephyr Climate", "Atlas Freight",
    "Beacon Legal", "Cascade Ops", "Delta Quantum", "Ember Social",
]
TITLES = [
    "Software Engineer", "Senior Software Engineer", "Backend Engineer",
    "Software Engineer II", "Full Stack Engineer", "Senior Backend Engineer (Java)",
    "Software Engineer, Distributed Systems", "Staff Software Engineer",
    "Software Engineer, Platform", "Java Developer",
]
LOCATIONS = ["Remote - US", "New York, NY", "San Francisco, CA", "Seattle, WA",
             "Austin, TX", "Boston, MA", "Chicago, IL", "Denver, CO"]
# Status mix mirrors the real run's proportions.
STATUS_WEIGHTS = [("submitted", 58), ("submitted_unconfirmed", 9), ("dry_run", 12),
                  ("skipped_cooldown", 6), ("skipped_no_form", 3),
                  ("skipped_duplicate", 2.5), ("error", 2.5), ("skipped_unavailable", 1.5),
                  ("verify_timeout", 1.5)]

PROFILE = """\
first_name: Alex
last_name: Rivera
full_name: Alex Rivera
email: alex.rivera@example.com
phone: "555-0100"
location_city: Austin, TX
linkedin: https://www.linkedin.com/in/example
github: https://github.com/example
portfolio: https://example.com
resume_path: data/Alex_Rivera_Resume.md
cover_letter_path: ""
about_me: >
  Backend-leaning software engineer (5 years) building Java and Python services,
  distributed systems and data pipelines.
default_cover_letter: ""
common_answers:
  work_authorization: "Yes"
  require_sponsorship: "No"
  willing_to_relocate: "Yes"
  country: United States
  state: Texas
  years_of_experience: "5"
  earliest_start_date: Two weeks after offer
custom_answers:
  - match: ["how did you hear about"]
    answer: Company careers page
  - match: ["preferred pronouns"]
    answer: Prefer not to say
"""

RESUME = """\
# Alex Rivera
Software Engineer · Austin, TX · alex.rivera@example.com

## Experience
**Senior Software Engineer, Example Corp** (2022 to present)
- Built Java/Spring microservices handling 40k requests/sec.
- Led migration of batch ETL to streaming (Kafka, Flink).

**Software Engineer, Sample Inc** (2020 to 2022)
- Python/Django APIs, PostgreSQL, AWS (ECS, Lambda, S3).

## Skills
Java, Python, TypeScript, Spring Boot, Kafka, PostgreSQL, AWS, Docker, Kubernetes
"""

LEARNED = [
    ("Are you legally authorized to work in the United States?", "Yes"),
    ("Will you now or in the future require visa sponsorship?", "No"),
    ("How many years of professional software engineering experience do you have?", "5"),
    ("Are you comfortable working in a hybrid setting (3 days/week in office)?", "Yes"),
    ("What is your expected base salary range?", "$150,000 to $175,000, flexible for the right role"),
    ("Why do you want to work at {company}?",
     "I'm drawn to {company}'s engineering culture and the scale of the problems your platform team solves."),
    ("Have you previously been employed by {company}?", "No"),
    ("What is your notice period?", "Two weeks"),
    ("Do you have experience with Kafka or other streaming platforms?",
     "Yes, I led a migration from nightly batch ETL to Kafka + Flink streaming."),
    ("LinkedIn Profile", "https://www.linkedin.com/in/example"),
    ("Which time zone are you located in?", "Central Time (CT)"),
    ("Are you at least 18 years of age?", "Yes"),
]

PENDING = [
    ("Did you meet with anyone from {c} at a conference or event recently?", "text", []),
    ("Describe a production incident you owned end-to-end and what changed afterwards.", "textarea", []),
    ("Which of our office locations would you be able to commute to?", "select",
     ["New York", "San Francisco", "London", "None of these"]),
    ("Do you hold an active security clearance?", "select",
     ["None", "Secret", "Top Secret", "TS/SCI"]),
    ("Link to a code sample or technical blog post you're proud of", "text", []),
]


def _ats_url(ats: str, token: str) -> str:
    if ats == "greenhouse":
        return f"https://job-boards.greenhouse.io/{token}/jobs/{rng.randint(4_000_000, 8_999_999)}"
    if ats == "lever":
        return f"https://jobs.lever.co/{token}/{uuid.UUID(int=rng.getrandbits(128))}"
    return f"https://jobs.ashbyhq.com/{token}/{uuid.UUID(int=rng.getrandbits(128))}"


def _detail(status: str, token: str, jid: str) -> str:
    filled, llm = rng.randint(9, 24), rng.randint(0, 4)
    shot = f"shot={token}_{jid}.png"
    return {
        "submitted": f"filled={filled} llm_answered={llm} {shot} (email code verified)",
        "submitted_unconfirmed": f"filled={filled} llm_answered={llm} {shot} (no confirmation page)",
        "dry_run": f"filled={filled} llm_answered={llm} {shot} held: 1 low-confidence answer",
        "error": "TimeoutError: form did not finish loading within 30s",
        "verify_timeout": "security-code email did not arrive within 60s",
        "skipped_no_form": "posting has no embedded application form",
        "skipped_unavailable": "posting closed",
        "skipped_duplicate": "same company + role applied within 15 days",
        "skipped_cooldown": "company cooldown: applied there recently",
    }.get(status, "")


def build_history(db: Path, n: int = 620) -> None:
    con = sqlite3.connect(db)
    con.execute("""CREATE TABLE applications (
        job_key TEXT PRIMARY KEY, company TEXT, title TEXT, url TEXT, status TEXT,
        detail TEXT, attempts INTEGER DEFAULT 1, ts TEXT DEFAULT CURRENT_TIMESTAMP,
        location TEXT, source TEXT DEFAULT 'boards', company_name TEXT)""")
    statuses, weights = zip(*STATUS_WEIGHTS)
    now = datetime.now(timezone.utc)
    rows = []
    for i in range(n):
        name = rng.choice(FAKE_COMPANIES)
        token = re.sub(r"[^a-z0-9]", "", name.lower())
        ats = rng.choices(["greenhouse", "ashby", "lever"], [62, 30, 8])[0]
        url = _ats_url(ats, token)
        jid = url.rstrip("/").split("/")[-1]
        status = rng.choices(statuses, weights)[0]
        # Ramp-up shape: more activity in recent days, quieter on weekends.
        day = int(abs(rng.triangular(0, 29, 0)))
        ts = now - timedelta(days=day, hours=rng.randint(0, 14), minutes=rng.randint(0, 59))
        if ts.weekday() >= 5 and rng.random() < 0.6:
            ts -= timedelta(days=2)
        source = "mygreenhouse" if ats == "greenhouse" and rng.random() < 0.2 else "boards"
        rows.append((f"{token}:{jid}", token, rng.choice(TITLES), url, status,
                     _detail(status, token, jid), rng.choice([1, 1, 1, 2]),
                     ts.strftime("%Y-%m-%d %H:%M:%S"), rng.choice(LOCATIONS), source, name))
    con.executemany("INSERT OR IGNORE INTO applications VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def _iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def build_json_stores(cfg: Path) -> None:
    now = datetime.now(timezone.utc)
    learned = []
    # Real runs learn thousands of answers; seed a representative set plus
    # templated per-company variants so the Answers view has realistic volume.
    for q, a in LEARNED:
        learned.append({"match": re.sub(r"[^a-z0-9 ]", "", q.lower().replace("{company}", "")).strip(),
                        "question": q, "answer": a,
                        "ts": _iso(now - timedelta(days=rng.randint(0, 25)))})
    (cfg / "learned_answers.json").write_text(json.dumps(learned, indent=2))

    pending = []
    for q, ftype, opts in PENDING:
        c = rng.choice(FAKE_COMPANIES)
        first = now - timedelta(days=rng.randint(1, 10))
        pending.append({"match": re.sub(r"[^a-z0-9 ]", "", q.lower().replace("{c}", "")).strip(),
                        "question": q.replace("{c}", c), "options": opts, "field_type": ftype,
                        "role": rng.choice(TITLES), "companies": [c], "seen": rng.randint(1, 6),
                        "first_seen": _iso(first), "last_seen": _iso(first + timedelta(days=1))})
    (cfg / "pending_questions.json").write_text(json.dumps(pending, indent=2))

    review = []
    for c in rng.sample(FAKE_COMPANIES, 4):
        token = re.sub(r"[^a-z0-9]", "", c.lower())
        jid = str(rng.randint(4_000_000, 8_999_999))
        review.append({
            "id": f"greenhouse:{c}:{uuid.UUID(int=rng.getrandbits(128)).hex[:10]}",
            "company": c, "role": rng.choice(TITLES),
            "url": f"https://job-boards.greenhouse.io/{token}/jobs/{jid}", "ats": "greenhouse",
            "shot": f"{token}_{jid}.png", "ts": (now - timedelta(hours=rng.randint(1, 72))).timestamp(),
            "guesses": [{"question": "How many years of experience do you have with Go?",
                         "answer": "2", "note": "no exact match in resume; inferred from projects"}],
        })
    (cfg / "review_queue.json").write_text(json.dumps(review, indent=2))

    interviews = []
    for c, stage, outcome, d in [("Lumen Payments", "onsite", "upcoming", 3),
                                 ("Granite Cloud", "technical", "passed", -4),
                                 ("Nimbus Devtools", "phone_screen", "passed", -9),
                                 ("Foxglove AI", "final", "offer", -2),
                                 ("Tidal Networks", "phone_screen", "rejected", -12)]:
        when = now + timedelta(days=d)
        interviews.append({"id": uuid.UUID(int=rng.getrandbits(128)).hex[:12],
                           "created_at": _iso(now), "updated_at": _iso(now),
                           "company": c, "title": rng.choice(TITLES), "stage": stage,
                           "date": when.date().isoformat(), "outcome": outcome, "notes": ""})
    (cfg / "interviews.json").write_text(json.dumps(interviews, indent=2))
    for name in ("skipped_review.json", "visa_timeline.json", "semantic_match_log.json"):
        (cfg / name).write_text("[]")
    for name in ("resume_notes.json", "cover_letter_notes.json"):
        (cfg / name).write_text("{}")


MARKER = ".autojob-demo-sandbox"   # written into every folder this script builds


def _check_dest(dest: Path) -> None:
    """Rebuilding deletes `dest`, so only ever accept a new or empty folder, or
    one this script made itself."""
    real, root = dest.resolve(), ROOT.resolve()
    if real == root or real in root.parents:
        raise SystemExit(f"Refusing to build the demo over the project itself: {dest}")
    if root in real.parents and real != root / "demo_sandbox":
        raise SystemExit(f"Refusing to build the demo inside a project folder: {dest}")
    if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
        raise SystemExit(f"Not a normal folder: {dest}")
    if dest.exists() and any(dest.iterdir()) and (real == Path.home() or not (dest / MARKER).is_file()):
        raise SystemExit(f"{dest} already has files in it that this script didn't make. "
                         "Choose a new folder.")


def build(dest: Path) -> None:
    _check_dest(dest)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    (dest / MARKER).write_text("Made by scripts/demo_sandbox.py. Rebuilding deletes this folder.\n")
    shutil.copytree(ROOT / "src", dest / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(ROOT / "extension", dest / "extension")
    cfg = dest / "config"
    cfg.mkdir()
    (dest / "data").mkdir()
    (dest / "screenshots" / "uncertain").mkdir(parents=True)

    settings = (ROOT / "config" / "settings.yaml").read_text(encoding="utf-8")
    settings = re.sub(r"(?m)^auto_submit:.*$", "auto_submit: false", settings)
    settings = re.sub(r"(?m)^never_submit:.*\n?", "", settings)
    settings = "# Demo workspace: nothing here may ever submit.\nnever_submit: true\n" + settings
    settings = re.sub(r"(?m)^(\s*)relevance_filter:.*$", r"\1relevance_filter: false", settings)
    (cfg / "settings.yaml").write_text(settings, encoding="utf-8")
    shutil.copy(ROOT / "config" / "us_cities.txt", cfg / "us_cities.txt")
    (cfg / "company_boards.txt").write_text("\n".join(GREENHOUSE) + "\n")
    (cfg / "lever_boards.txt").write_text("\n".join(LEVER) + "\n")
    (cfg / "ashby_boards.txt").write_text("\n".join(ASHBY) + "\n")
    (cfg / "profile.yaml").write_text(PROFILE)
    (cfg / "answer_bank.yaml").write_text("""\
- keywords: ["describe a project you are proud of", "project", "proud"]
  answer: >
    I led a Kafka + Flink migration that cut data freshness at {company}-scale
    workloads from 24 hours to 90 seconds.
- keywords: ["why this role", "why are you interested", "{role}"]
  answer: >
    The {role} role lines up with my backend and distributed-systems work, and
    {company}'s platform is the kind of system I want to keep building.
- keywords: ["system you designed", "distributed system", "architecture"]
  answer: >
    I designed an idempotent event pipeline (Kafka, Postgres outbox pattern)
    that processes 40k events/sec with exactly-once downstream effects.
""")
    (dest / "data" / "Alex_Rivera_Resume.md").write_text(RESUME)
    (dest / ".env").write_text("PUTER_TOKEN=demo-token-not-real\n")

    build_history(dest / "applied.sqlite3")
    build_json_stores(cfg)
    print(f"Demo sandbox ready: {dest}\n"
          f"  cd '{dest}' && python3 -m src.main --dashboard 8765")


if __name__ == "__main__":
    build(Path(sys.argv[1]).absolute() if len(sys.argv) > 1 else ROOT / "demo_sandbox")
