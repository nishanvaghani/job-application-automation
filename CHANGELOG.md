# Changelog

Notable higher-level changes to this project — new capabilities, real bugs
fixed, and behavior changes worth remembering later. Not every small tweak;
line-level fixes live in the code/git history. Newest first.

## 2026-07-25
- **Restart no longer loses in-flight work.** `scripts/restart_dashboard.sh`
  captures every queued/applying job's URL + submit mode from `/api/status`
  right before restarting the dashboard, then automatically resubmits them
  once the fresh process is up — a restart mid-queue no longer drops anything.

## 2026-07-23
- **Fixed a systemic "already answered this, why is it asking again" bug.**
  A generic profile keyword rule (e.g. "sponsorship" → "Yes") was running
  *before* your saved/learned answer for any question whose real field was a
  specific dropdown rather than plain Yes/No — so the generic rule kept
  winning, forcing a fresh guess, and silently overwriting the correct saved
  answer every time. Audited the whole answer store: ~76 saved answers were
  exposed to this. Fixed generally in `src/question_answerer.py` — a saved
  answer is now checked first whenever the field has specific named options.
- Fixed a related punctuation-matching gap (a saved "H1-B" wasn't recognized
  as the same as a form's "H-1B" option, forcing yet another guess).
- Fixed "How did you hear about us?" specifically: it was stored as a
  compound multi-source string that could never confidently match a single-
  choice dropdown, fragmenting into 20+ near-duplicate cache entries. Now a
  single clean value that reliably self-resolves on the first try.
- Added a "Saved this session" panel to the Blockers and Needs Review tabs so
  it's visible, live, what got answered during the current dashboard run.

## 2026-07-21 – 2026-07-22
- Added a semantic paraphrase-matching fallback: when a question isn't an
  exact/fuzzy match to anything already learned, a handful of textually-
  related near-misses are pulled and an LLM checks whether any is genuinely
  the same question (e.g. "Are you a U.S. Citizen?" vs "Do you hold United
  States citizenship?"), reusing that answer instead of re-asking. Logged to
  `config/semantic_match_log.json` for real hit-rate/cost data.

## Earlier (mid-July 2026)
- Built a Chrome extension (`extension/`) so the bot's profile/resume/answer
  knowledge can fill applications on any site, not just Greenhouse/Lever/Ashby
  — extracted the answer-resolution "brain" into `src/question_answerer.py`
  so the CLI bot and the extension share one brain instead of two that drift.
- Fixed MyGreenhouse showing "0 jobs" — the URL-parsing regex expected the
  old `/{company}/jobs/{id}` path shape; Greenhouse had moved to
  `/jobs/{company}/{id}`.
- Fixed email verification codes taking 5+ minutes on concurrent applications
  — the code-ranking logic let freshness outrank the correct company match.
- Fixed a long-dropdown bug (e.g. "United States of America" unreachable in a
  250-option country list) — raised the option-read cap and added a
  render-settle poll before reading options.
- Dashboard: added a direct "view job" link on application rows, and bulk-
  select checkboxes on dry-run rows so a batch can be submitted at once
  instead of one at a time.
