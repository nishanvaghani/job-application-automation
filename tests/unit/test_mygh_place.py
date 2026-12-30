import pytest
from src.mygreenhouse import best_place, place_to_type


@pytest.mark.parametrize("typed,want", [
    ("", "United States"), ("  ", "United States"), ("us", "United States"), ("U.S.A.", "United States"), ("United States of America", "United States"),
    ("Dallas, TX", "Dallas, Texas"), ("dallas,tx", "dallas, Texas"), ("TX", "Texas"), ("Dallas, TX, USA", "Dallas, Texas, United States"),
    ("Dallas  TX", "Dallas, Texas"), ("Toronto, ON", "Toronto, ON"), ("London", "London"), ("Washington, DC", "Washington, District of Columbia"),
    ("Remote", None), ("remote us", None), ("Anywhere", None), ("La Paz", "La Paz"), ("Come In", "Come In")])
def test_place_to_type(typed, want):
    assert place_to_type(typed) == want


@pytest.mark.parametrize("want,options,pick", [
    ("United States", ["United States Air Force Academy, Colorado, United States", "United States"], 1),
    ("Georgia", ["Georgia", "Georgia, United States"], 1), ("London", ["London, England, United Kingdom"], 0),
    ("London", ["London, England, United Kingdom", "London, Ohio, United States"], 0),
    ("Dallas, Texas", ["Lake Dallas, Texas, United States", "Dallas, Texas, United States"], 1),
    ("United States", ["Modesto, California, United States"], None), ("United States", ["United States+1"], None), ("X", [], None)])
def test_best_place(want, options, pick):
    assert best_place(want, options) == pick


def test_huge_text_is_quick():
    import time
    t = time.time()
    place_to_type(" ," * 50000 + "TX"); place_to_type("a " * 50000)
    assert time.time() - t < 1
