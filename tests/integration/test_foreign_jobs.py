"""A job outside the US must not be picked up by the MyGreenhouse search, nor
applied to if one gets into the queue anyway."""
import pytest
from playwright.sync_api import sync_playwright

from src.discover import Job
from src.mygreenhouse import MyGreenhouse
from src.tracker import Tracker


def job(i, location):
    return Job(company="acme", job_id=str(i), title=f"Software Engineer {i}", location=location, company_name="Acme",
               url=f"https://job-boards.greenhouse.io/acme/jobs/{i}")


@pytest.fixture
def run(cfg, llm, engine_cls, monkeypatch):
    import src.apply
    applied = []

    class A:
        def apply(self, j):
            applied.append(j.location)
            return "submitted", "ok"
    monkeypatch.setattr(src.apply, "applier_for", lambda *a, **k: A())
    cfg.settings["discovery"] = {"locations": ["United States", "Remote"]}
    e = engine_cls(cfg, llm)

    def go(jobs, manual=False):
        monkeypatch.setattr("src.main.single_job_from_url", lambda url, *a: next(j for j in jobs if j.url == url))
        e.enqueue_urls([j.url for j in jobs], "submit", source="mygreenhouse", manual=manual)
        e.q.join()
        return applied
    go.engine = e
    return go


def test_foreign_job_is_skipped_with_a_reason_and_remembered(run, cfg):
    bad, good, blank = job(1, "Bengaluru"), job(2, "Dallas, TX"), job(3, "")
    assert run([bad, good, blank]) == ["Dallas, TX", ""]
    st = run.engine.status[bad.key]
    assert st["state"] == "skipped_location" and "Bengaluru" in st["detail"]
    assert Tracker(cfg.root / "applied.sqlite3").already_handled(bad.key)       # not picked up again tomorrow


def test_your_own_retry_still_goes_through(run):
    assert run([job(1, "Bengaluru")], manual=True) == ["Bengaluru"]


def test_no_location_setting_means_anywhere(run, cfg):
    cfg.settings["discovery"]["locations"] = []
    assert run([job(1, "Bengaluru")]) == ["Bengaluru"]


def test_the_page_names_the_new_status(dash):
    page = dash.call("/")[1]
    assert "skipped_location:'Skipped: outside US'" in page


def test_search_drops_foreign_cards(cfg, fast):
    cfg.settings["discovery"] = {"title_keywords": ["Software"], "locations": ["United States", "Remote"]}
    cards = [("razorpay/1", ["Bengaluru"]), ("a/2", ["Dallas, TX"]), ("b/3", ["Remote", "Poland"]),
             ("c/4", ["Bengaluru", "Austin, TX"]), ("d/5", ["Remote"]), ("e/6", ["Chennai, India"])]
    html = "<input placeholder='Search for a job title'>" + "".join(
        f"<div data-provides='search-result'><a href='/jobs/{h}'></a><h4>Software Engineer</h4>"
        + "".join(f"<span class=tag-text>{t}</span>" for t in tags) + "</div>" for h, tags in cards)
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.route("**/*", lambda r: r.fulfill(content_type="text/html", body=html))      # never the real site
        urls = MyGreenhouse(cfg, None).harvest(pg)
        b.close()
    assert [u.split(".io/")[1] for u in urls] == ["a/jobs/2", "c/jobs/4", "d/jobs/5"]
