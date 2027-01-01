"""How long to stand still when Greenhouse says there were too many requests."""
import pytest

from src.mygreenhouse import SLOW_DOWN, slow_down_seconds


@pytest.mark.parametrize("header,text,seconds", [
    ("30", "", 30), ("", "Too many requests, wait 1 minute", 60), ("", "Please wait 2 minutes", 120),
    ("", "Please wait 45 seconds", 45), ("", "", 60), ("Wed, 21 Oct 2026 07:28:00 GMT", "", 60),
    ("0", "", 10), ("-5", "", 60), ("999999", "", 300), ("9" * 5000, "", 60), ("", "wait 99999999 minutes", 300)])
def test_seconds(header, text, seconds):
    assert slow_down_seconds(header, text) == seconds


@pytest.mark.parametrize("text", ["Too many requests", "too many requests, wait for 1 min to scroll more",
                                  "Please wait a minute before scrolling", "Wait 30 seconds and try again"])
def test_words_that_mean_slow_down(text):
    assert SLOW_DOWN.search(text)


@pytest.mark.parametrize("text", ["Software Engineer, Rate Limiting", "Posted 5 minutes ago", "We can't wait to meet you", ""])
def test_words_that_do_not(text):
    assert not SLOW_DOWN.search(text)
