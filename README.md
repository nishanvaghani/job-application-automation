# AI Auto-Apply — Greenhouse · Lever · Ashby (Puter-powered)

Autonomous pipeline that **discovers jobs** across three ATSes (Greenhouse, Lever,
Ashby), uses AI to **write tailored answers** to every screening question, and
**auto-submits** the application. The AI layer runs on [Puter](https://puter.com)'s
OpenAI-compatible endpoint, so a single token gives you GPT, Claude, Gemini and
500+ models under the "user-pays" model — no per-provider API keys.

```
discover (Greenhouse / Lever / Ashby board APIs)  →  match keywords  →  fill form (Playwright)
        │                                                                      │
        └───────────────── AI answers via Puter (GPT/Claude/Gemini) ──────────┘  →  submit
```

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
dashboard-only (no CLI flag).

## Freshness priority, Excel log & scheduling
- **Newest first.** Each ATS exposes a listing time, so matched jobs are sorted
  newest → oldest before applying. With the per-run cap, jobs posted **within
  `tier_hours[0]` (default 3h)** get applied first; if there are none, it moves
  to **`tier_hours[1]` (24h)**, then older. Tune in `settings.yaml → freshness`.
  Set `max_age_hours` to ignore stale listings.
- **Excel log.** Every attempt is appended to **`applications.xlsx`** — Date
  Applied, Time Applied, Company, Position, Location, Job URL, Status, Listed time.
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
