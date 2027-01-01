"""What the Interview, Visa, resume and cover letter forms may save."""
import pytest

from src.records import FIELDS, cannot_save


@pytest.mark.parametrize("kind,field,limit", [
    ("interview", "company", 200), ("interview", "title", 200), ("interview", "notes", 1000),
    ("visa", "label", 200), ("visa", "notes", 1000),
    ("resume", "tag", 200), ("resume", "notes", 1000), ("cover_letter", "tag", 200), ("cover_letter", "notes", 1000)])
def test_the_limit_itself_fits_and_one_more_does_not(kind, field, limit):
    assert cannot_save(kind, {field: "é" * limit}) == ""
    msg = cannot_save(kind, {field: "é" * (limit + 1)})
    assert f"{limit:,}" in msg and f"{limit + 1:,}" in msg


def test_the_message_uses_the_names_on_the_form():
    assert cannot_save("interview", {"title": "x" * 201}).startswith("Position is too long")
    assert cannot_save("visa", {"label": "x" * 201}).startswith("Milestone is too long")


@pytest.mark.parametrize("kind", FIELDS)
def test_only_the_forms_own_fields(kind):
    assert cannot_save(kind, dict.fromkeys(FIELDS[kind], "x")) == ""
    for name in ("surprise", "id", "created_at", "Notes", "", "x" * 5000):
        msg = cannot_save(kind, {name: "x"})
        assert "no field" in msg and len(msg) < 120


def test_other_types_are_held_to_the_limit_too():
    assert cannot_save("interview", {"stage": ["x" * 201]})
    assert cannot_save("resume", {"active": True}) == "" and cannot_save("visa", {"notes": None}) == ""
    assert cannot_save("visa", {}) == "" and cannot_save("no such form", {"a": 1}) == ""
