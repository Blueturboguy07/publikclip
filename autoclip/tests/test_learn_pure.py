"""learn.py pure functions (SELF_IMPROVE.md 3.2 to 3.4, 3.10; acceptance criterion 3).

Written from the spec only. Every expected number below is computed by hand from the spec formulas.
"""
from __future__ import annotations

import importlib
import math
import random
from datetime import datetime, timezone

import pytest

from conftest import make_campaign


@pytest.fixture
def learn():
    return importlib.import_module("autoclip.learn")


# ---------------------------------------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------------------------------------
def test_dimension_constants_match_the_contract(learn):
    assert tuple(learn.DIMENSIONS) == ("campaign_group", "length_bucket", "hook_archetype", "caption_preset", "hour_block")
    assert tuple(learn.APPLIED_DIMENSIONS) == ("campaign_group", "length_bucket", "hook_archetype", "caption_preset")
    assert frozenset(learn.ALLOWED_OPTION_KEYS) == frozenset({"bucket_weights", "caption_presets", "hook_archetypes"})


# ---------------------------------------------------------------------------------------------------------
# hour_block
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("h, m, block", [
    (0, 0, "night"), (3, 30, "night"), (5, 59, "night"), (22, 0, "night"), (23, 59, "night"),
    (6, 0, "morning"), (9, 15, "morning"), (11, 59, "morning"),
    (12, 0, "afternoon"), (14, 30, "afternoon"), (16, 59, "afternoon"),
    (17, 0, "evening"), (19, 45, "evening"), (21, 59, "evening"),
])
def test_hour_block_includes_the_start_minute_and_excludes_the_end(learn, h, m, block):
    assert learn.hour_block(datetime(2026, 11, 28, h, m)) == block


def test_hour_block_accepts_naive_and_aware_datetimes_the_same_way(learn):
    assert learn.hour_block(datetime(2026, 11, 28, 19, 0, tzinfo=timezone.utc)) == "evening"
    assert learn.hour_block(datetime(2026, 11, 28, 19, 0)) == "evening"


def test_hour_block_reads_the_wall_clock_it_is_given_without_converting_zones(learn):
    from datetime import timedelta

    tz = timezone(timedelta(hours=5))  # 23:30 +05:00 is 18:30 UTC, but the caller already passed pacing-zone time
    assert learn.hour_block(datetime(2026, 11, 28, 23, 30, tzinfo=tz)) == "night"


# ---------------------------------------------------------------------------------------------------------
# length_bucket_of / campaign_group
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("seconds, bucket", [
    (0.0, "15-25"), (14.0, "15-25"), (24.99, "15-25"),
    (25.0, "25-45"), (31.5, "25-45"), (44.99, "25-45"),
    (45.0, "45-75"), (58.0, "45-75"), (120.0, "45-75"),
])
def test_length_bucket_cut_points_are_25_and_45_seconds(learn, seconds, bucket):
    assert learn.length_bucket_of(seconds) == bucket


@pytest.mark.parametrize("over, expected", [
    (dict(source="contentrewards"), "contentrewards:cpm"),
    (dict(source="ContentRewards"), "contentrewards:cpm"),
    (dict(source="Vyro", score_factors={"inputs": {"payout_type": "Flat"}}), "vyro:flat"),
    (dict(source="clipster", score_factors={"inputs": {"payout_type": "cpm"}}), "clipster:cpm"),
    (dict(source="contentrewards", score_factors={"inputs": {"payout_type": "per_clip"}}), "contentrewards:per_clip"),
])
def test_campaign_group_is_source_colon_payout_type_in_lowercase(learn, over, expected):
    assert learn.campaign_group(make_campaign(**over)) == expected


# ---------------------------------------------------------------------------------------------------------
# post_reward
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("value, ref, expected", [
    (0.0, 5.0, 0.0), (2.5, 5.0, 0.5), (1.21, 5.0, 0.242), (5.0, 5.0, 1.0), (40.0, 5.0, 1.0),
    (2.5, 10.0, 0.25), (-3.0, 5.0, 0.0), (float("nan"), 5.0, 0.0), (float("inf"), 5.0, 0.0), (float("-inf"), 5.0, 0.0),
])
def test_post_reward_scales_dollars_to_zero_one(learn, value, ref, expected):
    assert learn.post_reward(value, False, ref) == pytest.approx(expected)


def test_post_reward_default_reference_is_five_dollars(learn):
    assert learn.post_reward(2.0, False) == pytest.approx(0.4)


@pytest.mark.parametrize("value", [0.0, 0.5, 3.0, 99.0])
def test_a_post_followed_by_a_block_always_has_reward_zero(learn, value):
    assert learn.post_reward(value, True) == 0.0


@pytest.mark.parametrize("ref", [0.0, -1.0])
def test_post_reward_rejects_a_non_positive_reference(learn, ref):
    with pytest.raises(ValueError):
        learn.post_reward(1.0, False, ref)


# ---------------------------------------------------------------------------------------------------------
# obs_weight
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("age, blocked, half, expected", [
    (0, False, 14.0, 1.0), (14, False, 14.0, 0.5), (28, False, 14.0, 0.25), (7, False, 14.0, 0.5 ** 0.5),
    (0, True, 14.0, 2.0), (14, True, 14.0, 1.0), (28, True, 14.0, 0.5),
    (10, False, 10.0, 0.5), (-5, False, 14.0, 1.0), (-5, True, 14.0, 2.0),
])
def test_obs_weight_halves_every_half_life_and_doubles_after_a_block(learn, age, blocked, half, expected):
    assert learn.obs_weight(age, blocked, half) == pytest.approx(expected)


def test_obs_weight_defaults_to_a_14_day_half_life(learn):
    assert learn.obs_weight(14.0, False) == pytest.approx(0.5)


# ---------------------------------------------------------------------------------------------------------
# posterior
# ---------------------------------------------------------------------------------------------------------
def test_posterior_of_no_observations_is_the_prior(learn):
    a, b = learn.posterior([], 0.3)
    assert (a, b) == (pytest.approx(5 * 0.3), pytest.approx(5 * 0.7))
    a, b = learn.posterior([], 0.4, k0=10.0)
    assert (a, b) == (pytest.approx(4.0), pytest.approx(6.0))


def test_posterior_adds_weighted_rewards_to_the_prior(learn):
    # Three settled posts of one arm: a good one, a middling one, and one that was followed by a block (weight 2 * 0.5).
    obs = [(0.8, 0.9), (0.5, 0.7), (0.0, 1.0)]
    a, b = learn.posterior(obs, 0.4)
    assert a == pytest.approx(5 * 0.4 + 0.8 * 0.9 + 0.5 * 0.7 + 0.0)
    assert b == pytest.approx(5 * 0.6 + 0.2 * 0.9 + 0.5 * 0.7 + 1.0)


def test_posterior_mass_equals_prior_strength_plus_total_weight(learn):
    obs = [(0.1, 0.5), (0.9, 0.25), (0.33, 1.7)]
    a, b = learn.posterior(obs, 0.5)
    assert a + b == pytest.approx(5.0 + 0.5 + 0.25 + 1.7)


def test_more_reward_means_a_higher_alpha_and_a_lower_beta(learn):
    low = learn.posterior([(0.1, 1.0)] * 4, 0.4)
    high = learn.posterior([(0.9, 1.0)] * 4, 0.4)
    assert high[0] > low[0] and high[1] < low[1]


# ---------------------------------------------------------------------------------------------------------
# p_best
# ---------------------------------------------------------------------------------------------------------
def test_p_best_of_nothing_and_of_one_arm(learn):
    assert learn.p_best({}, "any") == {}
    assert learn.p_best({"only": (3.0, 2.0)}, "any") == {"only": 1.0}


def test_p_best_values_sum_to_one(learn):
    post = {"a": (12.0, 9.0), "b": (8.0, 7.0), "c": (5.5, 5.0), "d": (20.0, 30.0)}
    out = learn.p_best(post, "length_bucket|40|2026-12-01")
    assert set(out) == set(post)
    assert sum(out.values()) == pytest.approx(1.0, abs=1e-9)
    assert all(0.0 <= v <= 1.0 for v in out.values())


def test_p_best_is_deterministic_for_one_seed(learn):
    post = {"a": (12.0, 9.0), "b": (8.0, 7.0), "c": (5.5, 5.0)}
    assert learn.p_best(post, "s1") == learn.p_best(post, "s1")
    assert learn.p_best(dict(reversed(list(post.items()))), "s1") == learn.p_best(post, "s1")  # arms are sorted by name


def test_p_best_matches_the_specified_sampling_scheme_exactly(learn):
    # Spec 3.4: `draws` joint samples from random.Random(seed).betavariate per arm, arms visited in sorted order,
    # each arm's share of wins, ties to the arm that sorts first.
    post = {"b": (9.0, 6.0), "a": (7.0, 8.0), "c": (10.0, 5.0)}
    seed, draws = "hook_archetype|60|2026-12-01", 400
    rng = random.Random(seed)
    wins = {k: 0 for k in sorted(post)}
    for _ in range(draws):
        best, best_v = None, -1.0
        for arm in sorted(post):
            v = rng.betavariate(*post[arm])
            if v > best_v:
                best, best_v = arm, v
        wins[best] += 1
    expected = {k: v / draws for k, v in wins.items()}
    got = learn.p_best(post, seed, draws=draws)
    for arm in post:
        assert got[arm] == pytest.approx(expected[arm], abs=1e-9)


def test_p_best_clear_winner_gets_nearly_all_the_probability(learn):
    post = {"strong": (45.0, 12.0), "weak": (12.0, 45.0), "mid": (25.0, 25.0)}
    out = learn.p_best(post, "seed")
    assert out["strong"] > 0.97 and out["weak"] < 0.01


def test_p_best_identical_arms_split_evenly(learn):
    out = learn.p_best({"a": (10.0, 10.0), "b": (10.0, 10.0)}, "seed")
    assert out["a"] == pytest.approx(0.5, abs=0.05)


def test_p_best_single_draw_has_exactly_one_winner(learn):
    out = learn.p_best({"a": (6.0, 4.0), "b": (4.0, 6.0), "c": (5.0, 5.0)}, "x", draws=1)
    assert sorted(out.values()) == [0.0, 0.0, 1.0]


def test_p_best_values_are_win_counts_over_draws(learn):
    out = learn.p_best({"a": (6.0, 4.0), "b": (4.0, 6.0)}, "x", draws=50)
    for v in out.values():
        assert (v * 50) == pytest.approx(round(v * 50), abs=1e-9)


@pytest.mark.parametrize("bad", [(0.0, 3.0), (3.0, 0.0), (-1.0, 3.0), (3.0, -0.5)])
def test_p_best_rejects_non_positive_parameters(learn, bad):
    with pytest.raises(ValueError):
        learn.p_best({"ok": (3.0, 3.0), "bad": bad}, "seed")


# ---------------------------------------------------------------------------------------------------------
# shares
# ---------------------------------------------------------------------------------------------------------
LENGTH_PRIOR = {"15-25": 2 / 6, "25-45": 3 / 6, "45-75": 1 / 6}


def test_shares_mixes_p_best_with_the_prior_by_the_explore_rate(learn):
    p = {"15-25": 0.1, "25-45": 0.8, "45-75": 0.1}
    out = learn.shares(p, LENGTH_PRIOR, explore=0.5)
    for arm in p:
        assert out[arm] == pytest.approx(0.5 * p[arm] + 0.5 * LENGTH_PRIOR[arm])
    assert sum(out.values()) == pytest.approx(1.0)


def test_shares_default_explore_is_one_half(learn):
    p = {"a": 1.0, "b": 0.0}
    assert learn.shares(p, {"a": 0.5, "b": 0.5}) == pytest.approx({"a": 0.75, "b": 0.25})


@pytest.mark.parametrize("explore", [0.0, 0.25, 1.0])
def test_shares_extreme_explore_rates(learn, explore):
    p = {"a": 0.9, "b": 0.1}
    prior = {"a": 0.5, "b": 0.5}
    out = learn.shares(p, prior, explore=explore)
    assert out["a"] == pytest.approx((1 - explore) * 0.9 + explore * 0.5)
    assert sum(out.values()) == pytest.approx(1.0)


def test_shares_stay_inside_the_bounded_band_for_any_win_probabilities(learn):
    # Spec 3.4 / I2: at explore 0.5 no arm falls below half its prior share or exceeds 0.5 + 0.5 * prior.
    rng = random.Random(11)
    priors = [LENGTH_PRIOR, {a: 0.2 for a in "abcde"}, {a: 1 / 3 for a in "xyz"}]
    for prior in priors:
        for _ in range(200):
            raw = [rng.random() ** 3 for _ in prior]
            total = sum(raw)
            p = {a: r / total for a, r in zip(prior, raw)}
            out = learn.shares(p, prior, explore=0.5)
            assert sum(out.values()) == pytest.approx(1.0)
            for a in prior:
                assert 0.5 * prior[a] - 1e-12 <= out[a] <= 0.5 + 0.5 * prior[a] + 1e-12


def test_the_specified_floors_and_ceilings(learn):
    winner_takes_all = {"15-25": 0.0, "25-45": 1.0, "45-75": 0.0}
    out = learn.shares(winner_takes_all, LENGTH_PRIOR)
    assert out["45-75"] == pytest.approx(1 / 12)  # 0.083 floor for the 45-75 bucket
    assert out["25-45"] == pytest.approx(0.75)
    hooks = {k: 0.2 for k in ("curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt", "visual_shock")}
    out = learn.shares({**{k: 0.0 for k in hooks}, "bold_claim": 1.0}, hooks)
    assert min(out.values()) == pytest.approx(0.10)
    assert max(out.values()) == pytest.approx(0.60)


# ---------------------------------------------------------------------------------------------------------
# expand_pool
# ---------------------------------------------------------------------------------------------------------
def _cyclic_ok(pool):
    return all(pool[i] != pool[(i + 1) % len(pool)] for i in range(len(pool)))


def test_uniform_shares_make_a_balanced_12_slot_pool(learn):
    arms = ["curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt", "visual_shock"]
    pool = learn.expand_pool({a: 0.2 for a in arms})
    assert pool is not None and len(pool) == 12
    counts = {a: pool.count(a) for a in arms}
    assert sum(counts.values()) == 12
    assert min(counts.values()) >= 2 and max(counts.values()) - min(counts.values()) <= 1
    assert _cyclic_ok(pool)


def test_a_dominant_arm_gets_the_most_slots_and_every_arm_keeps_one(learn):
    shares = {"a": 0.40, "b": 0.20, "c": 0.20, "d": 0.10, "e": 0.10}
    pool = learn.expand_pool(shares)
    assert pool is not None and len(pool) == 12
    counts = {a: pool.count(a) for a in shares}
    assert sum(counts.values()) == 12
    assert counts["a"] >= 4 and counts["a"] == max(counts.values())  # 40% of 12 slots, whichever rounding is used
    assert all(c >= 1 for c in counts.values())
    assert _cyclic_ok(pool), "repeats of one arm must be spread out"


def test_the_pool_respects_the_order_of_the_shares(learn):
    shares = {"a": 0.5, "b": 0.3, "c": 0.15, "d": 0.04, "e": 0.01}
    pool = learn.expand_pool(shares)
    assert pool is not None
    counts = [pool.count(a) for a in "abcde"]
    assert counts == sorted(counts, reverse=True) and min(counts) >= 1 and sum(counts) == 12


def test_a_pool_with_fewer_than_three_arms_is_refused(learn):
    assert learn.expand_pool({"a": 0.6, "b": 0.4}) is None
    assert learn.expand_pool({"a": 1.0}) is None


def test_a_pool_that_cannot_avoid_adjacent_repeats_is_refused(learn):
    # 3 arms with one at 90%: it needs 10 of 12 slots, so two of them must sit side by side.
    assert learn.expand_pool({"a": 0.90, "b": 0.05, "c": 0.05}) is None


def test_expand_pool_size_is_respected(learn):
    pool = learn.expand_pool({a: 0.2 for a in "vwxyz"}, size=10)
    assert pool is not None and len(pool) == 10 and _cyclic_ok(pool)


def test_expand_pool_never_returns_an_invalid_pool(learn):
    rng = random.Random(5)
    arms = list("abcdef")
    for _ in range(300):
        raw = [rng.random() ** 2 + 0.001 for _ in arms]
        total = sum(raw)
        pool = learn.expand_pool({a: r / total for a, r in zip(arms, raw)})
        if pool is None:
            continue
        assert len(pool) == 12 and len(set(pool)) >= 3 and _cyclic_ok(pool)
        assert set(pool) <= set(arms)
