"""YouTube caption rules, same contract as test_caption.py but on platform="youtube".

test_caption.py runs mostly on the default platform, so a platform-specific branch of the
caption builder (topical cap, banned filter, required tags) was not pinned. These tests pin it.
"""
from __future__ import annotations

import re

import pytest

from conftest import make_campaign
from test_caption import BANNED, GOOD_TAGS, HOOK, build, topical_count

YT = dict(platforms=["youtube"], cpm_by_platform={"youtube": 3.0})


@pytest.mark.parametrize("n_candidates", [3, 4, 5, 6, 7])
def test_youtube_topical_hashtag_count_is_three_to_five(n_candidates):
    c = make_campaign(required_tags=["#acme"], **YT)
    out = build(c, HOOK, GOOD_TAGS[:n_candidates], platform="youtube")
    assert 3 <= topical_count(out, c) <= 5, sorted(out.tags)


@pytest.mark.parametrize("n_candidates", [5, 7])
def test_youtube_five_or_more_candidates_keep_exactly_five_topical(n_candidates):
    c = make_campaign(required_tags=["#acme"], **YT)
    out = build(c, HOOK, GOOD_TAGS[:n_candidates], platform="youtube")
    assert topical_count(out, c) == 5


@pytest.mark.parametrize("banned", ["#fyp", "#reels", "#explore", "#FYP", "#Reels", "#Explore"])
def test_youtube_banned_hashtags_are_removed_in_any_case(banned):
    c = make_campaign(**YT)
    out = build(c, HOOK, [banned] + GOOD_TAGS[:5], platform="youtube")
    assert not (out.tags & BANNED)
    assert not re.search(r"#(fyp|reels|explore)\b", out.caption_text + " " + out.title, re.I)
    assert 3 <= topical_count(out, c) <= 5


def test_youtube_banned_tags_do_not_count_toward_the_topical_minimum():
    # 3 good + 3 banned candidates: after removal the 3 good ones remain and are all kept.
    c = make_campaign(required_tags=[], **YT)
    out = build(c, HOOK, ["#fyp", "#reels", "#explore"] + GOOD_TAGS[:3], platform="youtube")
    assert not (out.tags & BANNED)
    assert {"podcast", "startup", "founder"} <= out.tags
    assert 3 <= topical_count(out, c) <= 5


def test_youtube_required_tags_and_mentions_are_kept_and_do_not_eat_the_topical_budget():
    c = make_campaign(required_tags=["#acme", "#ad", "#sponsored"],
                      required_mentions=["@acmepod", "@acme_official"], **YT)
    out = build(c, HOOK, GOOD_TAGS[:7], platform="youtube")
    assert "acme" in out.tags
    assert [t for t in ("ad", "advertisement", "sponsored") if t in out.tags] == ["ad"]  # EC4: one disclosure
    low = out.caption_text.lower()
    assert "@acmepod" in low and "@acme_official" in low
    assert 3 <= topical_count(out, c) <= 5


def test_youtube_required_tag_survives_even_when_candidates_are_banned_or_duplicated():
    c = make_campaign(required_tags=["#acme"], required_mentions=[], **YT)
    out = build(c, HOOK, ["#FYP", "#ACME", "#podcast", "#Podcast", "#startup", "#founder", "#mindset"],
                platform="youtube")
    lowered = [t.lstrip("#").lower() for t in out.hashtags]
    assert "acme" in out.tags and "fyp" not in out.tags
    assert lowered.count("acme") <= 1 and len(lowered) == len(set(lowered))
    assert 3 <= topical_count(out, c) <= 5


def test_youtube_title_stays_under_70_with_a_long_hook_and_a_required_tag():
    c = make_campaign(required_tags=["#acme", "#ad"], **YT)
    out = build(c, ("a very long hook line " * 12).strip(), GOOD_TAGS[:5], platform="youtube")
    assert 0 < len(out.title) < 70
