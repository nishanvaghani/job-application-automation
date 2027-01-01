"""No text in a dashboard table may run into the next column, however long it is."""
import pytest
from playwright.sync_api import sync_playwright

from src.dashboard import STATUS_META
from src.discover import Job
from src.tracker import Tracker

TITLES = ["Software Engineer, Distributed Systems and Developer Experience", "Backend/Infrastructure/Platform/Observability/Reliability/X",
          "W" * 60, "Engineer"]
# Every cell whose text or button is drawn past the cell's own right edge.
SPILLS = """id => [...document.querySelectorAll('#'+id+' td')].filter(td => {
  const r = document.createRange(); r.selectNodeContents(td);
  return [...r.getClientRects()].some(c => c.width && c.right > td.getBoundingClientRect().right + 1);
}).map(td => td.cellIndex + ': ' + td.innerText)"""


@pytest.fixture
def ui(dash):
    t = Tracker(dash.engine.cfg.root / "applied.sqlite3")
    for source in ("boards", "mygreenhouse"):
        for i, status in enumerate(STATUS_META):
            job = Job(company="acme", job_id=f"{source}{i}", title=TITLES[i % len(TITLES)],
                      location="San Francisco, California; New York, NY; Remote",
                      company_name=["Northwind Distributed Logistics Inc.", "Skhynixmemorysolutionsamericainc"][i % 2],
                      url=f"https://boards.greenhouse.io/acme/jobs/{i}")
            job.source = source
            t.record(job, status, "posting https://example.com/" + "a" * 90 if i % 2 else "17 fields filled")
    add = lambda kind, **f: dash.call("/api/records", {"kind": kind, "action": "add", "fields": f})
    for title in TITLES:
        add("interview", company="Northwind Distributed Logistics Inc.", title=title, stage="phone_screen",
            date="2026-12-31", outcome="upcoming", notes="n" * 80)
        add("visa", label=title, date="2026-12-31", status="done", notes=title)
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page()
        page.goto(f"http://127.0.0.1:{dash.port}/")
        yield page
        b.close()


@pytest.mark.parametrize("width", [1920, 1440, 1280, 1024, 600])
def test_nothing_runs_into_the_next_column(ui, width):
    ui.set_viewport_size({"width": width, "height": 900})
    bad = {}
    for view, body in (("apps", "histb"), ("mygh", "myghhistb"), ("interviews", "interviewsb"), ("visa", "visab")):
        ui.evaluate(f"showView('{view}')")
        ui.wait_for_selector(f"#{body} td:nth-child(4)")
        assert ui.locator(f"#{body} tr").count() >= len(TITLES)
        bad[view] = ui.evaluate(SPILLS, body)
    assert not any(bad.values()), {k: v[:6] for k, v in bad.items()}
