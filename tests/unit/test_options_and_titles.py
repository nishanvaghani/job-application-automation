"""Findings 5 and 13: radio option choice, and real titles for retried jobs."""
import pytest

from src.apply import pick_option
from src.discover import Job
from src.main import single_job_from_url
from src.tracker import Tracker, has_title, role_key


@pytest.mark.parametrize("want,options,expected", [
    ("Male", ["Female", "Male"], 1),
    ("male", ["Female", "Male", "Decline"], 1),
    ("No", ["Not sure", "No"], 1),
    ("No", ["Not sure", "No, I do not"], 1),
    ("No", ["Not sure", "Unknown"], None),
    ("Male", ["Female", "Non-binary"], None),
    ("Yes", ["Yes, I am", "No"], 0),
    ("Asian", ["Black", "Asian (Not Hispanic or Latino)"], 1),
    ("Yes", ["Yes, now", "Yes, later"], 0),
    ("States", ["United States", "The States"], None),
    ("", ["Yes", "No"], None),
    ("C", ["C++", "C#"], None),
    ("C", ["C++", "C"], 1),
])
def test_pick_option(want, options, expected):
    assert pick_option(want, options) == expected


LEVER, ASHBY = "https://jobs.lever.co/acme/abc-1", "https://jobs.ashbyhq.com/acme/abc-1"


@pytest.mark.parametrize("url,ats", [(LEVER, "lever"), (ASHBY, "ashby")])
def test_retry_fetches_the_real_title(monkeypatch, url, ats):
    monkeypatch.setattr("src.main.fetch_posting", lambda a, t, i: Job(
        company=t, job_id=i, title="Backend Engineer", location="Remote", url=url, ats=a,
        company_name="Acme Inc", description="d"))
    job = single_job_from_url(url)
    assert (job.title, job.company_name, job.ats, job.key) == ("Backend Engineer", "Acme Inc", ats, f"{ats}:acme:abc-1")
    assert job.form_url.endswith("/apply" if ats == "lever" else "/application")


@pytest.mark.parametrize("url", [LEVER, ASHBY])
def test_offline_retry_falls_back_to_the_known_title(monkeypatch, url):
    monkeypatch.setattr("src.main.fetch_posting", lambda *a: None)
    assert single_job_from_url(url, known_title="Java Developer").title == "Java Developer"
    assert not has_title(single_job_from_url(url).title)


def test_unknown_titles_never_count_as_the_same_role(tmp_path):
    t = Tracker(tmp_path / "a.sqlite3")
    a = Job(company="acme", job_id="1", title="(single URL)", location="", url="u", ats="lever")
    t.record(a, "submitted")
    assert t.applied_roles() == set()
    assert not t.role_done("acme", "(single URL)")


def test_a_later_real_title_replaces_the_placeholder_but_not_the_reverse(tmp_path):
    t = Tracker(tmp_path / "a.sqlite3")
    j = Job(company="acme", job_id="1", title="(single URL)", location="", url="u", ats="lever")
    t.record(j, "error")
    j.title = "Engineer"
    t.record(j, "submitted")
    assert t.applied_roles() == {role_key("acme", "Engineer")}
    j.title = "(single URL)"
    t.record(j, "submitted")
    assert t.applied_roles() == {role_key("acme", "Engineer")}


def test_the_placeholder_title_never_reaches_answer_text(cfg, llm):
    from src.apply import GreenhouseApplier
    ap = GreenhouseApplier(cfg, llm)
    j = Job(company="acme", job_id="1", title="(single URL)", location="", url="u", company_name="Acme")
    ap._resolve("Tell us something unusual", "textarea", None, j)
    assert llm.asked[0].job_title == ""
