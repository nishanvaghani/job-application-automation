# Autojob: AI job-application autopilot for Greenhouse · Lever · Ashby

![Python](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)
![Playwright](https://img.shields.io/badge/Playwright-browser%20automation-2EAD33?logo=playwright&logoColor=white)
![LLM](https://img.shields.io/badge/LLM-GPT%20·%20Claude%20·%20Gemini-8A2BE2)
![SQLite](https://img.shields.io/badge/SQLite-dedupe%20%2B%20audit-003B57?logo=sqlite&logoColor=white)
![Chrome Extension](https://img.shields.io/badge/Chrome-extension-4285F4?logo=googlechrome&logoColor=white)

An end-to-end pipeline that **finds** new software-engineering jobs across thousands of
company career boards, **fills out** each application form in a real browser, **writes
answers** to the screening questions with an LLM grounded in my resume, **gets past**
the emailed security-code step, and **logs** every attempt. A web Control Center
lets a human watch, steer, and step in at any point.

I built this for my own job search. Over ten weeks it handled the full volume of applications for me:

| Metric (Jul 5 – Sep 14, 2026) | Result |
|---|---|
| Applications submitted | **2,500+** (2,167 confirmed by the ATS + 337 sent without a confirmation page) |
| Distinct companies applied to | **870+** |
| Company career boards discovered automatically | **3,788** (2,056 Greenhouse · 1,460 Ashby · 272 Lever) |
| Screening answers learned and reused | **3,822** |
| Error rate across 3,682 attempts | **2.3%** |
| Codebase | ~14.8k lines of Python (37 modules) + a Manifest V3 Chrome extension |

![Control Center dashboard](docs/screenshots/dashboard.png)
<sub>Screenshots use a demo workspace with a fictional candidate and sample history
(`scripts/demo_sandbox.py`); the job postings under Find & Apply are real public listings.</sub>

## How it works

```mermaid
flowchart LR
    A[Board discovery<br/>Common Crawl + live API validation] --> B[Greenhouse / Lever / Ashby<br/>public job APIs]
    B --> C[Match & rank<br/>title, location, resume fit, freshness]
    C --> D[Dedupe<br/>SQLite: same role, any job ID]
    D --> E[Playwright form filler<br/>parallel worker pool]
    E --> F{Answer resolver}
    F -->|1| F1[Profile + boilerplate]
    F -->|2| F2[Curated answer bank]
    F -->|3| F3[Learned answers<br/>fuzzy + semantic match]
    F -->|4| F4[LLM grounded in resume]
    F -->|5| F5[Ask the human<br/>Control Center]
    F5 -. saved for next time .-> F3
    E --> G[Submit + Gmail<br/>security-code retrieval]
    G --> H[(SQLite audit log<br/>+ Excel export)]
    H --> I[Reality check<br/>inbox-confirmed vs. claimed]
```

## Engineering highlights

- **One apply engine, three ATSes.** `src/apply.py` holds the shared form-filling
  logic. Lever and Ashby are subclasses (`src/lever.py`, `src/ashby.py`) that override
  only what differs, so a fix in one place reaches every portal.
- **Answers that get smarter over time.** Each question goes through a fixed order:
  profile → curated bank → learned cache → LLM → ask the human. Every answer is saved,
  with the company name templated out, so the next company's version of the same
  question is answered instantly. When text matching fails, an LLM paraphrase check
  catches the rest ("Are you a U.S. citizen?" ≈ "Do you hold United States citizenship?").
- **No fabrication by design.** The LLM only sees my resume and profile and is told
  never to invent facts. Low-confidence guesses are **held as dry runs** in a
  "Needs You" page instead of being submitted, and go out once you answered the
  application's last open question (10 seconds to undo, or switch it to manual).
  A "Yes" to "worked here before?", "relatives here?" or "criminal record?" is always
  held until you confirm it, and a confirmation counts for that one company only.
- **Concurrency done carefully.** A pool of 1–5 browser workers applies in parallel.
  SQLite (WAL) writes, the Excel log, and human prompts are serialized behind locks.
  In-flight roles are reserved so two workers never apply to two postings of the
  same job.
- **Finds its own job supply.** `--expand-boards` harvests candidate board tokens
  from the Common Crawl index, then checks each one against the ATS's public API
  before adding it. Dead tokens are cached so they're never probed twice.
- **Handles the security-code step.** After Submit, Greenhouse emails an 8-character
  code. The bot reads it through the Gmail API (OAuth) or IMAP, matching on company
  and time window so parallel applications don't grab each other's codes.
- **Checks itself.** A "reality check" scans the inbox for confirmation emails and
  compares them with what the bot *claims* it submitted, so silent failures show up.
- **Debugged against real data.** For example, a generic keyword rule was silently
  overriding 76 saved dropdown answers. I audited the whole answer store and fixed
  the resolution order rather than patching one case (see [CHANGELOG.md](CHANGELOG.md)).
- **Restarts lose nothing.** `scripts/restart_dashboard.sh` saves the live queue
  before a restart and resubmits it afterwards.

## Screenshots

| Find & Apply: live postings ranked by resume fit | Analytics: 30-day activity, portal and outcome split |
|---|---|
| ![Find & Apply](docs/screenshots/find.png) | ![Analytics](docs/screenshots/analytics.png) |
| **Applications: full audit log with per-row retry** | **Needs You: answer an open question once, then send what it was holding back** |
| ![Applications](docs/screenshots/apps.png) | ![Needs You](docs/screenshots/needs-you.png) |

**Answer Brain:** every saved answer (curated bank, learned, profile) in one editable view.

![Answer Brain](docs/screenshots/answers.png)

## Tech stack

**Python 3.10+** · **Playwright** (Chromium/Chrome automation) · **SQLite** (WAL, dedupe +
audit) · **OpenAI-compatible LLM API** via [Puter](https://puter.com) (GPT, Claude, Gemini
with fallback and an optional multi-model ensemble with a judge) · **Gmail API / IMAP** ·
**openpyxl** · vanilla HTML/CSS/JS dashboard served from Python's standard library
`http.server` · **Chrome extension** (Manifest V3) for filling forms by hand with the same answer engine.

## Try the demo (no credentials needed)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt && playwright install chromium
python3 scripts/demo_sandbox.py                  # builds ./demo_sandbox with sample data
cd demo_sandbox && python3 -m src.main --dashboard 8765
# open http://localhost:8765  (dry-run only: nothing can be submitted)
```

`python3 scripts/capture_screenshots.py` regenerates the images in `docs/screenshots/`
from the running demo.

## Responsible use

The default is `auto_submit: false`: the bot fills the form and takes a screenshot,
and a person decides. Guessed answers are always held for review, interactive CAPTCHAs
are skipped rather than bypassed, and requests are throttled. Read
[Known limitations](#known-limitations-read-this) before turning on auto-submit.

---

# Full documentation

The rest of this README is the operator's manual: setup, configuration, and how each
subsystem behaves.

## Features at a glance
- **Three ATSes, one pipeline.** Greenhouse, Lever, and Ashby are scanned and
  applied to with the same logic (`src/apply.py`, subclassed by `src/lever.py`
  and `src/ashby.py`).
- **Web Control Center** (`--dashboard`) — filter, select, apply, watch a live
  queue, answer unknown questions, and edit saved answers, all from the browser.
- **Board auto-discovery** (`--expand-boards`) — grows your company list across
  all 3 ATSes automatically (no manual searching required).
- **MyGreenhouse portal search** (dashboard-only) — pulls jobs from a
  cross-employer Greenhouse candidate-portal search, not just your board list.
- **Self-teaching answer cache** — questions you (or the AI) answer once are
  remembered and reused (company name templated out) for every future
  application, at every company.
- **Curated answer bank** for open-ended essay questions, editable ahead of time.
- **Automatic Gmail-based email verification** for Greenhouse's post-submit
  security-code gate.
- **Dedupe + audit log** (SQLite) and an **Excel log** of every attempt.
- **Freshness-first prioritization** so newly-posted jobs get applied to before
  older ones.

## What you provide
1. **Puter token** → `.env` (`PUTER_TOKEN`). Get it at puter.com → Dashboard → Copy.
2. **Resume** → drop a PDF/DOCX anywhere under `data/` and point `resume_path` at
   it in `config/profile.yaml` (e.g. `data/YOUR_NAME.pdf`).
3. **Your facts** → `config/profile.yaml` (name, email, phone, boilerplate
   answers, full structured resume, your story for the AI).
4. **Companies to scan** → `config/company_boards.txt` (Greenhouse),
   `config/lever_boards.txt` (Lever), `config/ashby_boards.txt` (Ashby) — one
   board token per line. Grow these automatically with `--expand-boards`.
5. **Search filters** → `config/settings.yaml` (`title_keywords`, `locations`, models…).
6. *(Optional)* **Curated essay answers** → `config/answer_bank.yaml` for
   open-ended "describe a project" style questions.

## Setup (new machine, from scratch)
```bash
cd "Autojob Apply - Greenhouse"
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium          # one-time browser download

cp .env.example .env                 # then paste your PUTER_TOKEN (required)
#   edit config/profile.yaml         # your details, resume text, boilerplate answers
#   drop your resume PDF/DOCX in data/, point profile.yaml -> resume_path at it
#   (optional) drop a cover letter in data/, point profile.yaml -> cover_letter_path
#   edit config/settings.yaml        # title_keywords, locations, safety knobs
#   review config/company_boards.txt, lever_boards.txt, ashby_boards.txt
#   (optional) edit config/answer_bank.yaml for open-ended essay questions
```
Requires **Python 3.10+** (the code uses modern `X | None` type hints).

**One-time email verification setup** (needed before unattended/headless runs —
see [Email verification](#email-verification-the-security-code-gate) below):
```bash
python3 -m src.main --gmail-auth      # OAuth consent, or use IMAP env vars instead
```

**First run — always dry-run first.** `auto_submit` ships `false` in
`config/settings.yaml`. Run once, inspect the filled forms in `screenshots/`,
confirm the field mapping looks right, *then* flip `auto_submit: true`.

## Run

### Control Center (recommended) — drive everything from the browser
```bash
python3 -m src.main --dashboard          # http://localhost:8000  (or --dashboard 8080)
```
One page with all the filters and controls:
- **Posted in**: last 1m/2h/3h/4h/6h/12h/24h/3d/7d/14d/30d / All
- **Source**: All / Greenhouse / Lever / Ashby
- **Keyword** (title or company) and **Location** filters, plus **Sort**
  (best match / newest / oldest / company / title)
- **Job sources panel**: the default board scan, plus a **MyGreenhouse** search
  (query, location, max jobs, date-posted 1/5/10/30 days) that pulls from a
  cross-employer Greenhouse candidate-portal search rather than your board list
- **Find new companies** button — runs `--expand-boards` in the background to
  grow your `*_boards.txt` files across all 3 ATSes without touching a terminal
- Tick the positions you want → **Submit mode** per batch (**Dry-run** / **Auto-submit**
  / **Use default** from settings.yaml) → **Apply to selected**. A pool of
  background workers (`apply_concurrency`, 1–5, default 3) each opens its own
  Chrome window and applies in parallel.
- Live **queue/status**, **stats cards**, and a filterable **history** table
  (All / Submitted / Errors / Skipped / Needs code / Dry run, plus text search)
  with a per-row **Retry** button
- **Job Filters page** — skips jobs that clearly require a security clearance, US
  citizenship or "U.S. person" status, wherever they were found. Block or unblock
  companies, see what was skipped and why, and use "Apply anyway" to override.
- **"Needs your answer" box** — when a form hits a question nothing knows the
  answer to, it appears here; answering it unblocks the worker and saves the
  answer for every future occurrence
- **Saved answers viewer/editor** — browse and edit the answer **Bank**
  (`answer_bank.yaml`), **Saved/learned answers** (`learned_answers.json`), and
  read-only **Profile** answers, all in one place

### Command line
```bash
# See what it would match — no applying, no AI calls:
python3 -m src.main --discover-only

# Apply to the newest unapplied matches (respects auto_submit in settings.yaml):
python3 -m src.main                       # add --hours N to set the time window
python3 -m src.main --watch               # keep polling for new posts and apply
python3 -m src.main --watch 15            # poll every 15 minutes instead of settings.yaml's default
python3 -m src.main --all                 # apply to ALL current matches, ignoring the
                                           # freshness window AND dedupe (demo/full-run mode)

# One specific job end-to-end (any ATS — Greenhouse, Lever, or Ashby URL):
python3 -m src.main --once "https://job-boards.greenhouse.io/stripe/jobs/12345"

# Grow coverage: discover + validate more company boards across all 3 ATSes:
python3 -m src.main --expand-boards
python3 -m src.main --expand-boards --no-cc      # skip the Common Crawl bulk harvest
python3 -m src.main --expand-boards --search     # also try a real-browser site: search (best-effort)
python3 -m src.main --expand-boards --max-new 200  # cap new boards validated per ATS this run

# Answer questions the bot couldn't during an unattended/headless run:
python3 -m src.main --answer-pending

# One-time Gmail consent for auto-reading Greenhouse security codes:
python3 -m src.main --gmail-auth
```
Set `auto_submit: true` in `config/settings.yaml` to submit for real on CLI runs (the Control
Center lets you pick per batch without editing settings).

### Environment variable overrides
`.env` holds secrets; a few `settings.yaml` values can also be overridden per-run
via env var (handy for cron or one-off controlled runs) without editing the file:

| Variable | Purpose | Default source |
|---|---|---|
| `PUTER_TOKEN` | **Required.** Auth token for Puter's AI endpoint | — |
| `PUTER_BASE_URL` | Puter's OpenAI-compatible endpoint, override if it changes | `.env.example` |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Gmail API OAuth client (email verification, Option A) | — |
| `GMAIL_USER` / `GMAIL_APP_PASSWORD` | IMAP fallback for email verification (Option B) | — |
| `AUTO_SUBMIT` | `true`/`false` — overrides `settings.yaml: auto_submit` | `auto_submit` |
| `APPLY_CONCURRENCY` | Parallel apply workers (clamped 1–5) — overrides `settings.yaml: apply_concurrency` | `apply_concurrency` |
| `HEADLESS` | `true`/`false` — overrides `settings.yaml: headless` (useful for cron/no-display) | `headless` |
| `BROWSER_CHANNEL` | `chrome` or empty for bundled Chromium — overrides `settings.yaml: browser_channel` | `browser_channel` |
| `USER_EMAIL` | Fallback profile email if `profile.yaml` doesn't set one | `profile.yaml: email` |

## Safety & how it decides answers
- **`auto_submit` ships `false`.** First run fills + screenshots only. Verify the
  mapping in `screenshots/`, then flip to `true` for hands-free submission.
- **Relevance gate.** Before applying, a cheap model (`relevance_model`) confirms
  each keyword match is genuinely a software-domain role for you — so "Mobile
  Engineer, Treasury" gets skipped. Skips are remembered, so reruns don't re-check.
- For each field the bot resolves the answer in this order:
  1. **Standard field** (name/email/phone/links) → straight from `profile.yaml`.
  2. **Known boilerplate** (work auth, sponsorship, relocation, EEO, background
     screening…) → your `common_answers` in `profile.yaml`.
  3. **Custom Q&A** you've written in `profile.yaml` (`custom_answers`).
  4. **Curated answer bank** (`config/answer_bank.yaml`) — pre-written answers
     for open-ended essay questions ("describe a system you owned…"), matched
     by keyword/phrase overlap. Written by you ahead of time, no AI call.
  5. **Learned answers** — anything you (or the AI) answered before, fuzzy-matched
     from `config/learned_answers.json` and reused with the company name
     templated out.
  6. **The LLM**, given your resume + story, told *never to fabricate*.
  7. **Ask you.** If none of the above know it, the bot asks: in the terminal on
     CLI runs, or in the Control Center (a "needs your answer" box) on dashboard
     runs. Your answer is **saved to `config/learned_answers.json`** and reused
     automatically every future time the same/similar question appears.
  8. If you skip the prompt (or it times out), it picks the **safest** option
     (decline / "No" / "None of the above") — never a blind "Yes" — and flags it
     in the pre-submit review so you can catch it. During headless/unattended
     runs, unanswered questions are captured to `config/pending_questions.json`
     for you to resolve later with `--answer-pending` or the dashboard's ask box.
- **Guessed-answer review (`screenshots/uncertain/`).** Every application whose
  screenshot lands here had at least one guessed answer (step 8) — a small,
  high-signal set instead of every screenshot regardless of outcome. Each `.png`
  has a matching `.txt` listing exactly which question(s) were guessed, so a
  review starts with context instead of a blank screenshot. Periodically ask
  your assistant to **"review screenshots/uncertain/"**: it cross-references
  each guess against the matching logic in `src/apply.py` and `config/
  profile.yaml` to tell real bugs (a pattern silently intercepting a question
  before the right one gets a chance — this has caught live bugs before, e.g.
  a "willing to work onsite" question wrongly answered "No" because a location
  pattern grabbed it first) from genuinely ambiguous cases with no clean fix.
  After reviewing and fixing what it finds, it clears the folder so the same
  cases aren't re-checked next time.
- `max_applications_per_run` and `delay_between_applications_seconds` throttle
  output so it doesn't look like a bot.
- Jobs with an interactive CAPTCHA are **skipped and logged** (`skip_captcha_jobs: true`) —
  there's no clean automated bypass.
- Every job is recorded in `applied.sqlite3`, so reruns never double-apply — this
  also catches the **same role reposted under a new job ID** (matched by
  company + normalized title, not just URL), respecting `dedup_window_days`.

## Multi-ATS board discovery
`config/company_boards.txt`, `config/lever_boards.txt`, and `config/ashby_boards.txt`
each hold one board token per line (comments with `#` are ignored) and are scanned
together every run, with the same title/location/defense filters applied to all three.

Run `python3 -m src.main --expand-boards` (or the dashboard's **Find new
companies** button) to grow all three lists automatically:
- **Greenhouse & Ashby** — bulk-harvested from the Common Crawl index (fast, keyless).
- **Lever** — blocks crawlers, so it only grows from a hardcoded seed list, plus
  an optional best-effort real-browser `site:` search (`--search`).
- Every candidate token is **validated live** against the ATS's public API before
  being added; dead tokens are remembered in `config/.dead_<ats>.txt` so re-runs
  don't re-probe them. Use `--max-new N` to bound how many new boards get
  validated per ATS in a single run (default 600 — re-run to keep going).

## MyGreenhouse portal search
The dashboard's **Job sources → MyGreenhouse** panel searches
[my.greenhouse.io](https://my.greenhouse.io)'s cross-employer candidate portal
(query + location + date-posted + max jobs) — a much wider net than your curated
board list, since it isn't limited to companies you've added. It logs in
passwordless via a one-time email code (reusing the same Gmail integration as
submit verification), then extracts public `job-boards.greenhouse.io/<company>/jobs/<id>`
links. Applying to the results still goes through the normal Greenhouse applier —
MyGreenhouse is a *discovery* source only, not a separate apply path. It's
dashboard-only (no CLI flag). When Greenhouse says "too many requests" the search
waits as long as it is asked to, then goes on; if it had to stop early, the
panel says how many listings were read.

## Freshness priority, Excel log & scheduling
- **Newest first.** Each ATS exposes a listing time, so matched jobs are sorted
  newest → oldest before applying. With the per-run cap, jobs posted **within
  `tier_hours[0]` (default 3h)** get applied first; if there are none, it moves
  to **`tier_hours[1]` (24h)**, then older. Tune in `settings.yaml → freshness`.
  Set `max_age_hours` to ignore stale listings.
- **Excel log.** Every attempt is appended to **`applications.xlsx`** — Date
  Applied, Time Applied, Company, Position, Location, Job URL, Status, Listed time.
  It is a copy for reading; `applied.sqlite3` is the real record. A damaged log is
  kept aside and rebuilt by itself, or run `.venv/bin/python -m src.excel_log`
  to rebuild it (one row per job, without the listed time).
- **To actually catch jobs within 3h of posting, run on a schedule.** One run
  applies to whatever's freshest *right now*; the dedupe DB means reruns never
  double-apply. Run it every 30–60 min, e.g. cron:
  ```cron
  */30 * * * * cd /path/to/"Autojob Apply - Greenhouse" && .venv/bin/python3 -m src.main >> logs/run.log 2>&1
  ```
  For unattended cron runs, also set `HEADLESS=true` in `.env` (or `headless: true`
  in `settings.yaml`) and make sure email verification is configured (below) —
  otherwise a headless run just logs `verify_needed` and retries next cycle.

## Multi-model "best answer"
Set `ensemble: true` in `settings.yaml` to query **all** configured models for
each free-text question and have a judge model pick the strongest answer
(~3× tokens). Otherwise it uses `primary_model` with `fallback_models` on error.

## Email verification (the security-code gate)
Greenhouse emails an **8-character security code** to your address the
moment Submit is clicked, and disables the button until the code is typed in.
The bot handles this automatically once it can read your Gmail — a **one-time
setup**, either:

1. **Gmail API (recommended):** create an OAuth client (Desktop app) in Google
   Cloud Console → APIs & Services → Credentials, enable the Gmail API, paste
   `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` into `.env`, then run once:
   `python3 -m src.main --gmail-auth` — sign in as the resume email and click
   Allow. The token is cached in `data/gmail_token.json`.
2. **IMAP:** set `GMAIL_USER` + `GMAIL_APP_PASSWORD` in `.env`
   (myaccount.google.com → Security → 2-Step Verification → App passwords).

With neither configured, a **visible** run (`headless: false`) pauses and waits
for you to type the code yourself (`email_verification.manual_wait_seconds`);
headless runs log the job as `verify_needed` and retry it on a later cycle (not
auto-retried blindly — a manual Retry from the dashboard, or a later scheduled
run, re-attempts it so it never double-submits).

## CAPTCHA reality (important for "fully automated")
Nearly every Greenhouse form carries **score-based reCAPTCHA Enterprise** — an
invisible badge that silently scores how "human" the session looks. The bot
**does not** skip these (it fills + submits normally); it only skips forms that
pop an **interactive** challenge (hCaptcha / image grids), logging them as
`skipped_captcha`. The honest caveat: automated sessions can score low, and
Greenhouse *may* silently filter or flag such submissions — there is no
ToS-compliant guarantee an auto-submit lands in the recruiter's pipeline.
**Before trusting full automation, set `auto_submit: true`, apply to ONE job,
and confirm you get the application-received email.** If submits come back
`captcha_blocked` or you get no confirmations, fall back to dry-run + manual
submit (the bot still does all the form-filling for you).

## Known limitations (read this)
- **CAPTCHA** — see the section above; this is the main risk to "hands-free".
- **Form variance is real.** Forms differ per company and per ATS; custom
  dropdowns and unusual layouts may need selector tuning in `src/apply.py`
  (the detection helpers are isolated at the top for that reason). The dry-run +
  screenshot loop is how you catch and fix these before submitting.
- **Discovery needs board tokens.** None of the three ATSes offer a true global
  search — you scan the companies listed in `config/*_boards.txt`. Use
  `--expand-boards` (or MyGreenhouse, for Greenhouse) to widen the net.
- **Verify Puter's endpoint/model ids.** They're set from current Puter docs but
  Puter evolves — override `PUTER_BASE_URL` (`.env`) and model ids (`settings.yaml`)
  if needed. See https://developer.puter.com/tutorials/use-openai-sdk-with-puter/
- Submitting AI-written answers to real employers is on you — keep `about_me`
  accurate and spot-check early runs.

## Layout
```
config/   settings.yaml · profile.yaml (gitignored, personal)
          company_boards.txt · lever_boards.txt · ashby_boards.txt
          answer_bank.yaml · learned_answers.json (gitignored) · us_cities.txt
          pending_questions.json (gitignored) · .dead_<ats>.txt
data/     your resume + cover letter (you add; gitignored)
src/      config · llm (Puter) · resume · discover · match · apply
          lever · ashby · mygreenhouse · find_boards · learned · answer_bank
          tracker · excel_log · email_verify · dashboard · main
screenshots/      per-job verification images
applied.sqlite3   dedupe + audit log
answers.sqlite3   cached AI-generated answers (reused across companies)
applications.xlsx your application log (url, position, company, date/time)
common_questions.md  human reference: common questions seen live and how they're answered
```

See [CHANGELOG.md](CHANGELOG.md) for a history of notable changes.

## Tests

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

The tests use temporary folders, a fake job board and a fake model. They never read
your profile or saved answers, and never contact an outside host.
