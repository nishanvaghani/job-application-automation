"""Which locations are clearly outside the US. A job is only dropped when sure."""
import pytest

from src.discover import clearly_foreign
from src.mygreenhouse import outside_us


@pytest.mark.parametrize("loc", [
    "Bengaluru", "Bengaluru, India", "Bengaluru, Karnataka, India", "Bengaluru, IN", "BANGALORE", "Chennai, India",
    "India - Remote", "Remote - India", "Remote, EMEA", "Poland", "Amsterdam", "Netherlands - Amsterdam",
    "Helsinki, Finland", "Auckland, NZ", "Mississauga, Ontario", "Mississauga, ON", "Canada, Waterloo, ON",
    "Waterloo, ON", "Toronto, CA", "Toronto, ON, CA", "Vancouver, BC", "Berlin, DE", "Tel Aviv, IL", "Bogota, CO",
    "Mexico City, Mexico", "Seoul, South Korea", "Malaysia", "Gurugram", "LATAM", "London (Hybrid)", "Tbilisi, Georgia",
    "Kyiv, Ukraine", "Bengaluru; Mumbai", "Tijuana, Baja California, Mexico", "San Jose, Costa Rica"])
def test_foreign(loc):
    assert clearly_foreign(loc)


@pytest.mark.parametrize("loc", [
    "", "Remote", "Hybrid", "US", "USA", "United States", "Remote (US/Canada)", "Remote (U.S. & Canada)",
    "Remote within Canada or the US", "Remote, Canada and US", "Remote, Canada; Remote, United States",
    "EMEA, North America", "Woburn MA", "IL-Bloomington", "San Ramon - Office", "HQ", "Any NISC Location",
    "200 Jefferson Park, Whippany NJ 07981", "Indianapolis", "Indianapolis, IN", "Albuquerque, New Mexico",
    "Dublin, OH", "Dublin, CA", "Paris, TX", "Vancouver, WA", "Manchester, NH", "Melbourne, FL", "Ontario, CA",
    "Peru, IN", "Athens, GA", "Rome, Georgia", "Dallas", "Dallas; Bengaluru", "Bengaluru / San Francisco",
    "London, New York, or San Francisco", "Atlanta, Georgia", "US - North Carolina - HQ", "Indian Wells, CA",
    "Perth Amboy", "Portola Valley", "Berlin, NJ", "Cairo, IL", "Lima, OH", "San Jose, CA"])
def test_us_or_unclear_is_kept(loc):
    assert not clearly_foreign(loc)


@pytest.mark.parametrize("tags,drop", [
    (["Bengaluru"], True), (["Full-time", "Bengaluru", "Hybrid"], True), (["Remote", "Poland"], True),
    (["Bengaluru, IN"], True), (["Remote - India"], True), (["Bengaluru", "Mumbai"], True),
    (["Cluj, Romania"], True), (["Someplace, Nowhereland"], True),
    (["Bengaluru", "Austin, TX"], False), (["Toronto", "United States"], False), (["Toronto, ON", "Dallas"], False),
    (["Remote"], False), (["Full-time", "Hybrid"], False), ([], False), (["Dallas, TX"], False),
    (["Woburn MA"], False), (["US"], False)])
def test_search_result_tags(tags, drop):
    assert outside_us(tags, ["remote", "united states", "texas", "ontario", "vancouver"]) is drop
