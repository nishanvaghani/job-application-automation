"""A real apply run on a fake form leaves small pictures the dashboard can show."""
import pytest

from src.apply import GreenhouseApplier
from src.discover import Job

pytestmark = pytest.mark.usefixtures("fast")


def test_apply_saves_small_and_dashboard_shows_it(cfg, llm, dash):
    from playwright.sync_api import sync_playwright
    from PIL import Image
    ap = GreenhouseApplier(cfg, llm)
    shot = cfg.root / "screenshots" / "acme_1.png"
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.set_content("<h1>Form</h1>" + "<p>Some question text here</p>" * 200)
        plain = len(pg.screenshot(full_page=True))
        from src import shots
        shots.save(pg, shot)
        b.close()
    ap._uncertain = [{"question": "Q?", "note": "Q? (guess)", "learnable": True, "options": []}]
    ap._flag_if_uncertain(shot, Job(company="acme", job_id="1", title="E", location="", url="u"))
    copy = cfg.root / "screenshots" / "uncertain" / "acme_1.png"
    assert shot.stat().st_size < plain and copy.stat().st_ino == shot.stat().st_ino
    assert copy.with_suffix(".txt").read_text() == "Q? (guess)"
    assert Image.open(shot).size[0] == 1280
    from urllib.request import urlopen
    with urlopen(f"http://127.0.0.1:{dash.port}/api/shot?f=acme_1.png") as r:
        assert r.headers["Content-Type"] == "image/png" and r.read() == shot.read_bytes()
