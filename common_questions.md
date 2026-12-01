# Most common Greenhouse questions (scanned from live forms) — and how they're answered

Scanned 9 real application forms across your boards (Affirm, Chime, Mercury, Robinhood,
SoFi, Gusto, Marqeta, …). Finding: **almost every question is a dropdown or a standard
field — not an essay box.** All of the below now answer **deterministically from your
config, with no Puter/AI call.** Puter is only ever used for a genuinely novel free-text
essay question (rare — none appeared in this sample).

| Question (and its many phrasings) | Answered with | Source |
|---|---|---|
| First / Last Name, Email, Phone, Preferred First Name | Nishan / Vaghani / nishanvaghani01@… / +1 (945) 237-0936 | profile |
| LinkedIn Profile | your LinkedIn URL | profile |
| Website / Portfolio | *(blank — you have none; add to profile to fill)* | profile |
| Current Company | Exponent Assembly | common_answers |
| Country | United States | common_answers |
| Location (City) | Dallas, TX | profile |
| State / "Which U.S. State or Canadian Province…" | Texas | common_answers |
| "Authorized to work…" / "eligible to work legally" / "work authorized" (×4 phrasings) | Yes, authorized via F-1 STEM OPT | common_answers |
| "Require sponsorship / visa / immigration support…" (×5 phrasings) | Yes (will need H-1B when OPT ends) | common_answers |
| "How did you hear / first learn about…" | Company website / career site / Google search / LinkedIn | common_answers |
| "Previously employed at…" / "ever worked for…" | I have not previously been employed | common_answers |
| "Willing to work onsite / hybrid role / from the office" | Yes | common_answers |
| "Subject to a non-compete / agreement with a former employer" | No | common_answers |
| "Personal/Familial relationships with current employees" | No | common_answers |
| Pronouns | He/Him | common_answers |
| Gender identity ("I identify my gender as", "What is your gender identity") | Male / Man | common_answers |
| Race/Ethnicity ("I identify my race/ethnicity as", "What is your race…") | South Asian | common_answers |
| Sexual orientation | Heterosexual / straight | common_answers |
| Veteran / Military status | No, I am not a veteran or active member | common_answers |
| Disability status | No | common_answers |
| Years of experience | 5 | common_answers |

**Coverage: 37/37 of the common questions answer with no Puter call.**

To change any answer, edit `config/profile.yaml` → `common_answers`. To add new
phrasings the matcher should recognize, edit `COMMON_PATTERNS` in `src/apply.py`.
Genuinely unique essay questions (not seen here) are answered by Puter once, then
cached in `answers.sqlite3` and reused (company name swapped) for free thereafter.
