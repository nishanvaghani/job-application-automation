"""The README's screenshots come from pages the dashboard really has."""
import re
from pathlib import Path

from scripts import capture_screenshots as cap

ROOT = Path(__file__).resolve().parent.parent.parent


def test_every_captured_page_is_in_the_sidebar():
    html = (ROOT / "src" / "dashboard.py").read_text()
    pages = set(re.findall(r"data-view=['\"]?([\w-]+)", html))
    assert set(cap.VIEWS) <= pages


def test_the_script_makes_exactly_the_images_the_readme_shows():
    shown = set(re.findall(r"docs/screenshots/([\w-]+)\.png", (ROOT / "README.md").read_text()))
    assert {cap.VIEWS[v] for v in cap.VIEWS} == shown
    assert {p.stem for p in (ROOT / "docs" / "screenshots").glob("*.png")} == shown


def test_the_sample_inbox_numbers_add_up_to_what_the_demo_submitted():
    r = cap.sample_reality(444)
    assert r["claimed"] == 444 == r["confirmed"] + r["unconfirmed"]
    assert r["rate"] == round(100 * r["confirmed"] / 444)
    assert cap.sample_reality(0)["rate"] == 0
