# AI Auto-Apply — Greenhouse (Puter-powered)

Autonomous pipeline that **discovers Greenhouse jobs by keyword**, uses AI to
**write tailored answers** to every screening question, and **auto-submits** the
application. The AI layer runs on [Puter](https://puter.com)'s OpenAI-compatible
endpoint, so a single token gives you GPT, Claude, Gemini and 500+ models under
the "user-pays" model — no per-provider API keys.

```
discover (Greenhouse board API)  →  match keywords  →  fill form (Playwright)
        │                                                      │
        └──────────── AI answers via Puter (GPT/Claude/Gemini) ┘  →  submit
```

## What you provide
1. **Puter token** → `.env` (`PUTER_TOKEN`). Get it at puter.com → Dashboard → Copy.
2. **Resume** → `data/resume.pdf` (or `.docx`).
3. **Your facts** → `config/profile.yaml` (name, email, phone, boilerplate answers, your story).
4. **Companies to scan** → `config/company_boards.txt` (Greenhouse board tokens).
5. **Search filters** → `config/settings.yaml` (`title_keywords`, `locations`, models).

## Setup
```bash
cd "Autojob Apply - Greenhouse"
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium          # one-time browser download

cp .env.example .env                 # then paste your PUTER_TOKEN
#   edit config/profile.yaml         # your details + answers
#   drop your resume in data/resume.pdf
```

## Run

### Control Center (recommended) — drive everything from the browser
```bash
python -m src.main --dashboard          # http://localhost:8000  (or --dashboard 8080)
```
One page with all the filters and controls:
- **Posted in**: last 1h / 2h / 3h / 4h / 6h / 12h / 24h / 3d / 7d / 14d / 30d / All
- **Source**: All / Greenhouse / Lever / Ashby
- **Keyword** (title or company) and **Location** filters, plus **Sort** (newest / oldest / company / title)
- **Submit mode** per batch: **Dry-run** (fill only), **Auto-submit** (real), or **Use default** (settings.yaml)
- Tick the positions you want → **Apply to selected** (a background worker opens Chrome and applies
  one at a time). Live **queue/status**, **stats cards**, and a filterable **history** table.

### Command line
```bash
# See what it would match — no applying, no AI calls:
python -m src.main --discover-only

# Apply to the newest unapplied matches (respects auto_submit in settings.yaml):
python -m src.main                       # add --hours N to set the time window
python -m src.main --watch               # keep polling for new posts and apply

# One specific job end-to-end (any ATS — Greenhouse, Lever, or Ashby URL):
python -m src.main --once "https://job-boards.greenhouse.io/stripe/jobs/12345"

# Grow coverage: validate & add more company boards across all 3 ATSes:
python -m src.main --expand-boards
```
Set `auto_submit: true` in `config/settings.yaml` to submit for real on CLI runs (the Control
Center lets you pick per batch without editing settings).

## Safety & how it decides answers
- **`auto_submit` ships `false`.** First run fills + screenshots only. Verify the
  mapping in `screenshots/`, then flip to `true` for hands-free submission.
- **Relevance gate.** Before applying, a cheap model (`relevance_model`) confirms
  each keyword match is genuinely a finance-domain role for you — so "Mobile
  Engineer, Treasury" gets skipped. Skips are remembered, so reruns don't re-check.
- For each field the bot resolves the answer in this order:
  1. **Standard field** (name/email/phone/links) → straight from `profile.yaml`.
  2. **Known boilerplate** (work auth, sponsorship, relocation, EEO, background
     screening…) → your `common_answers` in `profile.yaml`.
  3. **Custom Q&A** you've written in `profile.yaml` (`custom_answers`).
  4. **Learned answers** you've taught it (`config/learned_answers.json`).
  5. **The LLM**, given your resume + story, told *never to fabricate*.
  6. **Ask you.** If none of the above know it, the bot asks: in the terminal on
     CLI runs, or in the Control Center (a "needs your answer" box) on dashboard
     runs. Your answer is **saved to `config/learned_answers.json`** and reused
     automatically every future time the same/similar question appears — the
     company name is templated out so one answer serves every employer.
  7. If you skip the prompt (or it times out), it picks the **safest** option
     (decline / "No" / "None of the above") — never a blind "Yes" — and flags it
     in the pre-submit review so you can catch it.
- `max_applications_per_run` and `delay_between_applications_seconds` throttle
  output so it doesn't look like a bot.
- Jobs with a CAPTCHA are **skipped and logged** (`skip_captcha_jobs: true`) —
  there's no clean automated bypass.
- Every job is recorded in `applied.sqlite3`, so reruns never double-apply.

## Freshness priority, Excel log & scheduling
- **Newest first.** Greenhouse exposes each job's listing time (`first_published`),
  so matched jobs are sorted newest → oldest before applying. With the per-run
  cap, jobs posted **within `tier_hours[0]` (default 3h)** get applied first; if
  there are none, it moves to **`tier_hours[1]` (24h)**, then older. Tune in
  `settings.yaml → freshness`. Set `max_age_hours` to ignore stale listings.
- **Excel log.** Every attempt is appended to **`applications.xlsx`** — Date
  Applied, Time Applied, Company, Position, Location, Job URL, Status, Listed time.
- **To actually catch jobs within 3h of posting, run on a schedule.** One run
  applies to whatever's freshest *right now*; the dedupe DB means reruns never
  double-apply. Run it every 30–60 min, e.g. cron:
  ```cron
  */30 * * * * cd /path/to/"Autojob Apply - Greenhouse" && .venv/bin/python -m src.main >> logs/run.log 2>&1
  ```

## Multi-model "best answer"
Set `ensemble: true` in `settings.yaml` to query **all** configured models for
each free-text question and have a judge model pick the strongest answer
(~3× tokens). Otherwise it uses `primary_model` with `fallback_models` on error.

## Email verification (the security-code gate)
Greenhouse now emails an **8-character security code** to your address the
moment Submit is clicked, and disables the button until the code is typed in.
The bot handles this automatically once it can read your Gmail — a **one-time
setup**, either:

1. **Gmail API (recommended):** `python -m src.main --gmail-auth` — sign in as
   the resume email and click Allow. Uses the `GOOGLE_CLIENT_ID/SECRET` OAuth
   client in `.env`; the token is cached in `data/gmail_token.json`.
2. **IMAP:** set `GMAIL_USER` + `GMAIL_APP_PASSWORD` in `.env`
   (myaccount.google.com → Security → 2-Step Verification → App passwords).

With neither configured, a **visible** run (`headless: false`) pauses and waits
for you to type the code yourself (`email_verification.manual_wait_seconds`);
headless runs log the job as `verify_needed` and retry it on a later cycle.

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
- **Form variance is real.** Greenhouse forms differ per company; custom
  dropdowns and unusual layouts may need selector tuning in `src/apply.py`
  (the detection helpers are isolated at the top for that reason). The dry-run +
  screenshot loop is how you catch and fix these before submitting.
- **Discovery needs board tokens.** Greenhouse has no global search; you scan the
  companies listed in `company_boards.txt`. Add more tokens to widen the net.
- **Verify Puter's endpoint/model ids.** They're set from current Puter docs but
  Puter evolves — override `PUTER_BASE_URL` (`.env`) and model ids (`settings.yaml`)
  if needed. See https://developer.puter.com/tutorials/use-openai-sdk-with-puter/
- Submitting AI-written answers to real employers is on you — keep `about_me`
  accurate and spot-check early runs.

## Layout
```
config/   settings.yaml · profile.yaml · company_boards.txt
data/     resume.pdf (you add)
src/      config · llm (Puter) · resume · discover · apply · tracker · excel_log · main
screenshots/      per-job verification images
applied.sqlite3   dedupe + audit log
applications.xlsx your application log (url, position, company, date/time)
```
