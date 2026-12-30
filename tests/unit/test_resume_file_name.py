"""Telling "the form shows my file" from "the form shows its own label"."""
import pytest

from src.apply import GreenhouseApplier

shows = GreenhouseApplier._shows


@pytest.mark.parametrize("text,name,want", [
    ("Resume/CV* Attach Dropbox", "resume.pdf", False),
    ("Resume/CV resume.pdf", "resume.pdf", True),
    ("Resume/CV* Attach", "Alex_Rivera_Resume.pdf", False),
    ("Resume/CV ALEX_RIVERA_Resume.pdf ×", "Alex_Rivera_Resume.pdf", True),
    ("alex_rivera_resume (59 KB)", "Alex_Rivera_Resume.pdf", True),
    ("Cover Letter Attach", "Cover_Letter.pdf", False),
    ("Cover Letter Attach", "Cover Letter.pdf", False),
    ("Cover Letter Cover_Letter.pdf", "Cover_Letter.pdf", True),
    ("", "resume.pdf", False),
])
def test_shows(text, name, want):
    assert shows(text, name) is want
