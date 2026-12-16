import pytest

from covershift.parser import parse


@pytest.mark.parametrize("text,intent", [
    ("yes", "accept"), ("Si puedo", "accept"), ("no sorry", "decline"), ("Can't tomorrow", "decline"),
    ("yes but I need a ride", "conditional"), ("Where is it?", "question"), ("maybe", "unclear"),
    ("Can't make it, maybe next time", "decline"), ("no problem, I'll take it", "accept"),
])
def test_intents(text, intent):
    assert parse(text).intent == intent


def test_afternoon_times_without_am_pm_mean_pm():
    assert parse("I can do 3 to 6", shift=(14, 18)).window == (15, 18)


def test_window_is_clipped_to_the_shift():
    assert parse("can do 1 to 4", shift=(14, 18)).window == (14, 16)


def test_window_outside_the_shift_is_a_decline():
    assert parse("only after 7pm", shift=(14, 18)).intent == "decline"


def test_offer_covering_the_whole_shift_is_not_partial():
    assert parse("I can do 2 to 6", shift=(14, 18)).intent != "partial"
