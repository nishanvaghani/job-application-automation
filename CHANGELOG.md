# Changelog

Notable higher-level changes to this project — new capabilities, real bugs
fixed, and behavior changes worth remembering later. Not every small tweak;
line-level fixes live in the code/git history. Newest first.

## 2026-12-31
- **Long job titles no longer run into the next column.** Text in the Applications,
  MyGreenhouse, Interviews and Visa Tracker tables wraps inside its own column; in a narrow
  window the table scrolls sideways.
- **Interview, Visa Tracker, resume and cover letter notes have a length limit.** Up to 200
  characters for a name, title or tag and 1,000 for notes. A longer one is not saved; your
  text stays on the page and a message says which field is too long. Fields that are not on
  the form are refused.

## 2026-12-30
- **MyGreenhouse searches wait when told "too many requests".** Greenhouse stops loading
  the list for about a minute when it is scrolled too fast; the bot took that for the end
  and missed the rest. It now waits as long as Greenhouse asks, scrolls more gently and
  goes on. If the limit does not lift, the dashboard says how many listings were read.
- **Applications send themselves after your last answer.** Once every open question of a
  held application is answered it goes out after 10 seconds, with an Undo button. "Ready to
  send" now only lists the ones you stopped or that need a click, with "Send all". Switch it
  off on the page (stored in `config/auto_send.json`; a damaged file counts as off).
- **Needs You groups questions by application** and says how many are left for each. What
  you are typing is kept when the page refreshes.
- **A serious "Yes" is never sent on its own.** Worked here before, family or friends
  here, criminal record: a "Yes" from a saved answer or the AI holds the application,
  even for questions on the "Always guess" list. Your confirmation counts for that one
  company (`config/confirmed_answers.json`, listed under Answer Brain). See `src/serious.py`.
- **Reversed statements get the right answer**: "I certify that I have never been
  convicted" is answered "Yes" when your profile says "No" to a criminal record. Invisible
  characters in a question no longer hide it from the checks.
- **The family rule in your profile now wins over saved answers.** A "Yes" given for one
  company used to be reused at others.
- **Follow-up cards show the question above and the bot's answer to it.** Older cards
  say "Original question not saved".
- "majority" no longer counts as your college major, nor "first-degree" as your degree.
- **The defense filter now covers every job, MyGreenhouse included**, which it
  never checked before. Besides the company list and title words it reads the job
  post and skips the job when the post clearly requires a clearance, US
  citizenship or "U.S. person" status. Jobs you start yourself always go through.
- **New "Job Filters" page**: switch the filter or the post reading off, block and
  unblock companies, see what was skipped and why, and "Apply anyway". Choices are
  stored in `config/job_filter.json`. Varda, STR, GRVTY and Two Six are blocked.
  If that file is damaged, the last saved settings stay in force.
- **Title filter**: "Intern" matches only as a whole word, so "Internal Tools" and
  "International" jobs are no longer dropped (`title_excludes_words`). DevOps, SRE,
  Platform, Cloud and Data Engineer titles are applied to.
- **Security codes are read only from Greenhouse's own mail**, and only when
  Gmail confirms Greenhouse sent it. Before, any mail with "security code" in
  its subject could be used. Company names must match as whole words ("Air" is
  no longer found in "fairlife").
- **A damaged entry in a saved file no longer stops the dashboard.** It is left
  out, stays in the file for you to repair, and the rest keeps working.
- Answers over 20,000 characters are refused with a reason.

## 2026-12-29
- **One "Needs You" page replaces Blockers and Needs Review.** Both listed the
  same questions, and answered ones often stayed. Each question now shows once,
  with the applications waiting on it. When all of an application's questions
  are answered it moves to "Ready to send" and goes out only when you click.
- **Picks for a form's own choices are remembered separately**
  (`config/choice_answers.json`): "MS/MA" on one form no longer replaces your
  general "Master's Degree". They are listed under Answer Brain as "Form choice".
- Tick-box and multi-select questions take several answers, required questions
  left blank hold the application, and security codes starting with "20" are read.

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
