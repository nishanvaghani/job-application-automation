"""Which job titles the bot applies to, with the real settings."""
from pathlib import Path

import pytest
import yaml

from src.discover import Job, _passes_basic, _title_hit, title_excluded
from src.llm import SOFTWARE_TITLES

DISC = yaml.safe_load((Path(__file__).parents[2] / "config/settings.yaml").read_text())["discovery"]


def wanted(title):
    j = Job(company="acme", job_id="1", title=title, location="Remote, US", url="u")
    return _passes_basic(j, DISC) and _title_hit(j, DISC)


@pytest.mark.parametrize("title", [
    "Internal Tools Software Engineer", "Senior Software Engineer, International Payroll", "Software Engineer (Python & OS Internals)",
    "Senior DevOps Engineer", "Mid/Sr Cloud/DevOps Engineer", "SRE", "Site Reliability Engineer II", "Staff Platform Engineer",
    "Senior AI Platform Developer", "Cloud Engineer", "Cloud Developer", "Cloud Infrastructure Engineer", "Data Engineer II, JVM",
    "Software Engineer", "Backend Engineer"])
def test_applied_to(title):
    assert wanted(title)


@pytest.mark.parametrize("title", [
    "Software Engineer Intern", "AI Engineer, Intern", "Internship - Software Engineer", "Software Engineering Internships", "Backend Interns 2027",
    "Data Engineering Intern - Summer 2027", "SOFTWARE ENGINEER INTERN", "Software Engineer/Intern", "DevOps Director", "SVP, Platform Engineering",
    "Product Lead, Growth Platform", "Senior Product Manager, Core Platform", "Enterprise Platform Advisor", "Data Entry Clerk", "Cloud Sales Lead",
    "Mechanical Engineer", ""])
def test_not_applied_to(title):
    assert not wanted(title)


def test_whole_words_only_where_the_settings_say_so():
    assert title_excluded("SVP Eng", {"title_excludes": ["VP"]}) and not title_excluded("SVP Eng", {"title_excludes_words": ["VP"]})
    assert title_excluded("C++ dev", {"title_excludes_words": ["C++", None, ""]}) and not title_excluded("x", {"title_excludes": None})


@pytest.mark.parametrize("title", ["data engineer", "devops", "site reliability", "cloud developer", "platform developer"])
def test_the_relevance_check_agrees(title):
    assert any(k in title for k in SOFTWARE_TITLES)
