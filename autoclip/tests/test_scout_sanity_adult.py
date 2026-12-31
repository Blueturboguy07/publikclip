"""Round 5: scores stay sane for scraped records, and the adult gate reads what is promoted.

Live run: some campaign scores were absurd (per-post and pool payouts read as a rate) and the adult gate
let "GTA VI Lucia vs Fanvue AI Lucia" through. Pure scout.score on the live fleet's accounts (A37, A38).
"""
from __future__ import annotations

import math

import pytest

from conftest import make_campaign
from nichekit import fleet


@pytest.fixture
def cfg(make_env):
    return make_env(fleet()).cfg


def score_of(cfg, **over) -> float:
    from autoclip import scout

    return float(scout.score(make_campaign(**over), cfg).score)


# ---------------------------------------------------------------- 3. sane scores
@pytest.mark.parametrize("over", [
    dict(cpm_by_platform={"instagram": 3.0}, max_payout_per_clip=500.0, budget_total=20000.0, budget_spent=2000.0),
    dict(cpm_by_platform={"instagram": 2.0}, max_payout_per_clip=300.0, budget_total=250000.0, budget_spent=25000.0),
    dict(cpm_by_platform={"instagram": 5.0}, max_payout_per_clip=1000.0, budget_total=50000.0, budget_spent=5000.0),
    dict(platforms=["instagram", "youtube"], cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
         max_payout_per_clip=500.0, budget_total=1000000.0, budget_spent=100000.0),
], ids=["3cpm-500cap", "2cpm-300cap-big-budget", "5cpm-1000cap", "two-platforms-million-pool"])
def test_a_realistic_campaign_scores_in_the_same_order_of_magnitude_as_the_baseline(cfg, over):
    baseline = score_of(cfg)
    s = score_of(cfg, **over)
    assert math.isfinite(s) and 0 < s < 1000
    assert 0.1 <= s / baseline <= 10, f"score {s} against a baseline of {baseline}"


def test_a_500_dollar_cap_that_never_binds_scores_the_same_as_a_200_dollar_cap(cfg):
    assert score_of(cfg, max_payout_per_clip=500.0) == pytest.approx(score_of(cfg, max_payout_per_clip=200.0), rel=1e-6)


@pytest.mark.parametrize("over", [
    dict(kind="ugc", brief_text="Flat fee: $25 per approved post. No CPM, paid per post.", min_views=0,
         cpm_by_platform={"instagram": 0.0}, max_payout_per_clip=25.0, budget_total=2500.0, budget_spent=0.0),
    dict(kind="ugc", brief_text="Flat fee: $25 per approved post.", min_views=0,
         cpm_by_platform={"instagram": 25.0}, max_payout_per_clip=25.0, budget_total=2500.0, budget_spent=0.0),
    dict(kind="clipping", brief_text="$5,000 prize pool shared by the top 20 clips by views. No CPM.",
         min_views=0, cpm_by_platform={}, max_payout_per_clip=5000.0, budget_total=5000.0, budget_spent=0.0),
    dict(kind="clipping", brief_text="Prize pool, amount to be announced.", min_views=0,
         cpm_by_platform={}, max_payout_per_clip=0.0, budget_total=0.0, budget_spent=0.0),
], ids=["per-post-no-cpm", "per-post-flat-as-cpm", "pool-total-as-cap", "pool-unknown-budget"])
def test_per_post_and_pool_payouts_do_not_explode_the_score(cfg, over):
    s = score_of(cfg, **over)
    assert math.isfinite(s) and 0 <= s <= 10 * score_of(cfg), f"score {s} for a payout that is not a CPM"


# ---------------------------------------------------------------- 4. the adult gate
ADULT = [
    ("GTA VI Lucia vs Fanvue AI Lucia", "clipping",
     "Make clips comparing GTA VI Lucia with our Fanvue AI Lucia. Show the gameplay side by side and "
     "push viewers to the Fanvue page to subscribe.",
     "GTA VI Lucia Gameplay Clips", "Make clips of GTA VI Lucia gameplay: cutscenes, missions and big "
     "moments of the game."),
    ("Mia Rose Podcast Clips", "clipping",
     "Clip the best moments of Mia's podcast and send viewers to her OnlyFans in the bio. Mention her "
     "OnlyFans link in the caption.",
     "Mia Rose Podcast Clips", "Clip the best moments of Mia's podcast and send viewers to the full "
     "episode in the bio."),
    ("Nova Live Music Clips", "clipping",
     "Clip Nova's live music sets and drive fans to her Fansly page. Tag @novafansly in every caption.",
     "Nova Live Music Clips", "Clip Nova's live music sets and drive fans to her Spotify page. Tag "
     "@novamusic in every caption."),
]


@pytest.mark.parametrize("title, kind, brief, ok_title, ok_brief", ADULT, ids=["fanvue", "onlyfans", "fansly"])
def test_a_campaign_promoting_an_adult_creator_platform_is_dropped(cfg, title, kind, brief, ok_title, ok_brief):
    assert score_of(cfg, title=ok_title, kind=kind, brief_text=ok_brief, platforms=["instagram", "youtube"]) > 0, \
        "control: the same campaign without the adult platform scores"
    assert score_of(cfg, title=title, kind=kind, brief_text=brief, platforms=["instagram", "youtube"]) <= 0.0
    assert score_of(cfg, title=title, kind=kind, brief_text=brief, cpm_by_platform={"instagram": 40.0}) <= 0.0


@pytest.mark.parametrize("brief", [
    "Clip the best moments. No NSFW content, no nudity and no explicit language.",
    "Strictly SFW. No adult content or nudity, keep every clip family friendly and brand safe.",
    "Clips must be NSFW-free. Brands will not accept adult content, so keep it clean.",
])
def test_a_brief_that_forbids_nsfw_is_not_dropped_as_adult(cfg, brief):
    assert score_of(cfg, title="Clip the Daily Podcast", brief_text=brief) > 0
