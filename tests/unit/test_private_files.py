"""This repository is public: files holding personal data must never be tracked."""
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PRIVATE = [".env", "applied.sqlite3", "answers.sqlite3", "applications.xlsx", "data/Resume.pdf", "data/Cover.docx",
           "data/gmail_token.json", "screenshots/form.png", "backups/x/profile.yaml"] + [f"config/{n}" for n in (
               "profile.yaml", "answer_bank.yaml", "learned_answers.json", "choice_answers.json", "pending_questions.json", "review_queue.json",
               "skipped_review.json", "semantic_match_log.json", "visa_timeline.json", "interviews.json",
               "resume_notes.json", "cover_letter_notes.json", "job_filter.json", "job_filter.json.last-good",
               "confirmed_answers.json", "auto_send.json")]


@pytest.mark.parametrize("name", PRIVATE)
def test_private_file_is_ignored_and_untracked(name):
    assert subprocess.run(["git", "check-ignore", "-q", "--no-index", name], cwd=ROOT).returncode == 0
    assert not subprocess.run(["git", "ls-files", name], cwd=ROOT, capture_output=True, text=True).stdout
