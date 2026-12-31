"""Announcer narration never becomes a title, and sports clips carry sports tags, not live-shopping ones."""

import pytest

from autoclip import niche
from autoclip.post.lines import is_third_person_summary, rewrite_third_person_summary


@pytest.mark.parametrize("text", [
    "A announcer sets up the final inning of a close game",
    "The announcer continues describing the home run, noting the wait",
    "A sportscaster recaps the ninth inning double play",
])
def test_announcer_narration_gives_way_to_the_clips_own_hook(text):
    assert is_third_person_summary(text)
    assert "nnouncer" not in rewrite_third_person_summary(text)
    assert rewrite_third_person_summary(text, overlay="Catcher hits first home run since July") == \
        "Catcher hits first home run since July"


def test_a_line_about_an_announcement_is_left_alone():
    assert not is_third_person_summary("The announcement nobody expected from the Bananas")


def test_sports_default_tags_are_about_sports():
    assert not any("live" in t or "commerce" in t for t in niche.DEFAULT_TAGS["sports"])
