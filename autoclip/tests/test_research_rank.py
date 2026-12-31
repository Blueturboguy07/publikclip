"""Pure ranking functions of autoclip.research.rank (RESEARCH.md 6.4, 6.6, 6.7, AC-1 to AC-6).

Every expected number is copied from the spec tables, never computed by running the implementation. Floats the spec
prints with 4 decimals are compared with that tolerance; scores are rounded to 2 decimals and compared exactly.
"""
from __future__ import annotations

import hashlib
import math
from datetime import timedelta, timezone

import pytest

from researchkit import renv, renv_factory  # noqa: F401  (pytest fixtures defined in researchkit)
from researchkit import NOW, attr

UTC = timezone.utc


@pytest.fixture
def rank():
    from autoclip.research import rank as mod

    return mod


@pytest.fixture
def defaults():
    from autoclip.research.params import DEFAULTS

    return DEFAULTS


def assert_rejected(res, code) -> None:
    assert res is None or attr(res, "reject") == code, f"expected rejection {code!r}, got {res!r}"


def assert_accepted(res) -> None:
    assert res is not None and not attr(res, "reject"), f"expected an accepted candidate, got {res!r}"


# ---------------------------------------------------------------------------------------------------------------
# AC-1: worked examples A to J (kind source)
# ---------------------------------------------------------------------------------------------------------------
BASE7 = dict(baseline=10.0, baseline_n=7)          # seven videos at 4, 6, 8, 10, 10, 12, 14 vph: median 10, n 7
BASE5 = dict(baseline=100.0, baseline_n=5)         # five videos at exactly 100 vph


@pytest.mark.parametrize("name,kw,expect", [
    ("A fresh breakout", dict(views=3360, age_h=48, duration_s=1800, **BASE7),
     dict(score=30.0, vph=70.0, ratio=7.0, vel=3.0, recency_w=1.0, length_w=1.0, rising_w=1.0, conf_w=1.0)),
    ("B same pace, 17 days old", dict(views=28560, age_h=408, duration_s=1800, **BASE7),
     dict(score=15.0, vph=70.0, ratio=7.0, vel=3.0, recency_w=0.5, length_w=1.0, rising_w=1.0, conf_w=1.0)),
    ("C no history", dict(views=1200, age_h=12, duration_s=1000, baseline=2.0, baseline_n=0),
     dict(score=34.03, vph=100.0, ratio=50.0, vel=5.6724, recency_w=1.0, length_w=1.0, rising_w=1.0, conf_w=0.6)),
    ("D rising", dict(views=3360, age_h=48, duration_s=1800, recent_vph=180.0, **BASE7),
     dict(score=37.5, vph=70.0, ratio=7.0, vel=3.0, recency_w=1.0, length_w=1.0, rising_w=1.25, conf_w=1.0, momentum=2.571)),
    ("D2 weak momentum", dict(views=3360, age_h=48, duration_s=1800, recent_vph=80.0, **BASE7),
     dict(score=30.0, vph=70.0, ratio=7.0, vel=3.0, recency_w=1.0, length_w=1.0, rising_w=1.0, conf_w=1.0, momentum=1.143)),
    ("E mid length", dict(views=3360, age_h=48, duration_s=600, **BASE7),
     dict(score=24.0, vph=70.0, ratio=7.0, vel=3.0, recency_w=1.0, length_w=0.8, rising_w=1.0, conf_w=1.0)),
    ("F ratio exactly 1.5", dict(views=3600, age_h=24, duration_s=1800, **BASE5),
     dict(score=13.22, vph=150.0, ratio=1.5, vel=1.3219, recency_w=1.0, length_w=1.0, rising_w=1.0, conf_w=1.0)),
    ("J 300 s is long enough", dict(views=3360, age_h=48, duration_s=300, **BASE7),
     dict(score=24.0, vph=70.0, ratio=7.0, vel=3.0, recency_w=1.0, length_w=0.8, rising_w=1.0, conf_w=1.0)),
])
def test_ac1_worked_examples_source(rank, name, kw, expect):
    res = rank.source_score(**kw)
    assert_accepted(res)
    assert attr(res, "score") == expect["score"], name
    for k in ("vph", "ratio"):
        assert attr(res, k) == pytest.approx(expect[k], abs=1e-9), (name, k)
    assert attr(res, "vel") == pytest.approx(expect["vel"], abs=1e-4)
    for k in ("recency_w", "length_w", "rising_w", "conf_w"):
        assert attr(res, k) == pytest.approx(expect[k], abs=1e-9), (name, k)
    if "momentum" in expect:
        assert attr(res, "momentum") == pytest.approx(expect["momentum"], abs=1e-3)
    else:
        assert attr(res, "momentum") is None
    assert attr(res, "baseline") == kw["baseline"] and attr(res, "baseline_n") == kw["baseline_n"]


@pytest.mark.parametrize("name,kw", [
    ("G ratio 1.49", dict(views=3576, age_h=24, duration_s=1800, **BASE5)),
    ("H 999 views at 1.5 h, huge ratio", dict(views=999, age_h=1.5, duration_s=1800, **BASE5)),
    ("J 299 s is too short", dict(views=3360, age_h=48, duration_s=299, **BASE7)),
])
def test_ac1_worked_examples_source_rejected(rank, name, kw):
    assert rank.source_score(**kw) is None, name


def test_case_i_age_below_two_hours_is_floored_before_dividing(rank):
    """I: age 0.5 h is floored to 2.0 h; a video from the future (negative age) is treated the same."""
    outs = [rank.source_score(views=5000, age_h=a, duration_s=1800, **BASE5) for a in (0.5, 0.0, -3.0, 2.0)]
    for r in outs:
        assert_accepted(r)
        assert attr(r, "vph") == pytest.approx(2500.0)
        assert attr(r, "ratio") == pytest.approx(25.0)
    assert len({attr(r, "score") for r in outs}) == 1
    # 5000 / 2 h = 2500 vph, ratio 25: 10 * log2(26) = 47.00
    assert attr(outs[0], "score") == round(10 * math.log2(26), 2)


# ---------------------------------------------------------------------------------------------------------------
# AC-1: worked examples R1 to R8 (kind reference)
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name,kw,perf,recency,score", [
    ("R1", dict(followers=2000, views=60000, age_days=10, duration_s=40), 30.0, 1.0, 49.54),
    ("R2 follower floor", dict(followers=50, views=8000, age_days=5, duration_s=30), 80.0, 1.0, 63.40),
    ("R5 older", dict(followers=2000, views=60000, age_days=44, duration_s=40), 30.0, 0.5, 24.77),
    ("R7 at 90 s it passes", dict(followers=2000, views=60000, age_days=10, duration_s=90), 30.0, 1.0, 49.54),
    ("R8 oldest allowed", dict(followers=2000, views=60000, age_days=60, duration_s=40), 30.0, 0.3455, 17.12),
])
def test_ac1_worked_examples_reference(rank, name, kw, perf, recency, score):
    res = rank.reference_score(**kw)
    assert_accepted(res)
    assert attr(res, "score") == score, name
    assert attr(res, "recency_w") == pytest.approx(recency, abs=1e-4)


@pytest.mark.parametrize("name,kw,code", [
    ("R3 below the perf floor", dict(followers=9999, views=25000, age_days=3, duration_s=30), "low_perf"),
    ("R6 low views", dict(followers=100, views=4999, age_days=3, duration_s=30), "low_views"),
    ("R7 long", dict(followers=2000, views=60000, age_days=10, duration_s=91), "too_long"),
    ("R8 age 61 days", dict(followers=2000, views=60000, age_days=61, duration_s=40), "too_old"),
    ("followers unknown", dict(followers=None, views=90000, age_days=3, duration_s=30), "followers_unknown"),
])
def test_ac1_worked_examples_reference_rejected_with_reason_codes(rank, name, kw, code):
    assert_rejected(rank.reference_score(**kw), code)


# ---------------------------------------------------------------------------------------------------------------
# AC-3: inclusive and exclusive thresholds, both sides of every one
# ---------------------------------------------------------------------------------------------------------------
def test_ac3_source_ratio_boundary(rank):
    assert_accepted(rank.source_score(views=3600, age_h=24, duration_s=1800, **BASE5))     # 1.5 in
    assert rank.source_score(views=3576, age_h=24, duration_s=1800, **BASE5) is None       # 1.49 out


def test_ac3_source_views_boundary(rank):
    kw = dict(age_h=24, duration_s=1800, baseline=2.0, baseline_n=7)
    assert_accepted(rank.source_score(views=1000, **kw))
    assert rank.source_score(views=999, **kw) is None


def test_ac3_source_duration_boundary(rank):
    kw = dict(views=3360, age_h=48, **BASE7)
    assert_accepted(rank.source_score(duration_s=300, **kw))
    assert rank.source_score(duration_s=299, **kw) is None
    assert attr(rank.source_score(duration_s=899, **kw), "length_w") == 0.8
    assert attr(rank.source_score(duration_s=900, **kw), "length_w") == 1.0


def test_ac3_reference_followers_boundary(rank):
    # Default has no <10k ceiling so large fan-clipper channels (10K-500K+) are studied
    assert_accepted(rank.reference_score(followers=9999, views=40000, age_days=3, duration_s=30))
    assert_accepted(rank.reference_score(followers=10000, views=900000, age_days=3, duration_s=30))
    # Explicit ref_max_followers override still enforces the ceiling when requested
    assert_rejected(
        rank.reference_score(followers=10000, views=40000, age_days=3, duration_s=30, params={"ref_max_followers": 10000}),
        "too_big",
    )


def test_ac3_reference_perf_boundary(rank):
    assert_accepted(rank.reference_score(followers=2000, views=6000, age_days=10, duration_s=40))       # perf 3.0 in
    assert_rejected(rank.reference_score(followers=2000, views=5980, age_days=10, duration_s=40), "low_perf")  # 2.99 out


def test_ac3_reference_views_boundary(rank):
    assert_accepted(rank.reference_score(followers=1000, views=5000, age_days=3, duration_s=40))
    assert_rejected(rank.reference_score(followers=1000, views=4999, age_days=3, duration_s=40), "low_views")


def test_ac3_reference_duration_and_age_boundaries(rank):
    assert_accepted(rank.reference_score(followers=2000, views=60000, age_days=10, duration_s=90))
    assert_rejected(rank.reference_score(followers=2000, views=60000, age_days=10, duration_s=91), "too_long")
    assert_accepted(rank.reference_score(followers=2000, views=60000, age_days=60, duration_s=40))
    assert_rejected(rank.reference_score(followers=2000, views=60000, age_days=61, duration_s=40), "too_old")


def test_reference_followers_below_the_floor_are_counted_as_100(rank):
    a = rank.reference_score(followers=1, views=8000, age_days=5, duration_s=30)
    b = rank.reference_score(followers=100, views=8000, age_days=5, duration_s=30)
    assert_accepted(a)
    assert attr(a, "score") == attr(b, "score") == 63.40


def test_reference_recency_is_free_up_to_14_days_then_halves_every_30(rank):
    young = rank.reference_score(followers=2000, views=60000, age_days=14, duration_s=40)
    older = rank.reference_score(followers=2000, views=60000, age_days=15, duration_s=40)
    assert attr(young, "recency_w") == 1.0
    assert attr(older, "recency_w") == pytest.approx(0.5 ** (1 / 30), abs=1e-9)


# ---------------------------------------------------------------------------------------------------------------
# recency, length, confidence inside source_score
# ---------------------------------------------------------------------------------------------------------------
def test_recency_is_free_up_to_72_hours_then_halves_every_336(rank):
    at72 = rank.source_score(views=7200, age_h=72, duration_s=1800, **BASE7)
    at73 = rank.source_score(views=7300, age_h=73, duration_s=1800, **BASE7)
    at408 = rank.source_score(views=28560, age_h=408, duration_s=1800, **BASE7)
    at744 = rank.source_score(views=52080, age_h=744, duration_s=1800, **BASE7)
    assert attr(at72, "recency_w") == 1.0
    assert attr(at73, "recency_w") == pytest.approx(0.5 ** (1 / 336), abs=1e-9)
    assert attr(at408, "recency_w") == pytest.approx(0.5, abs=1e-9)
    assert attr(at744, "recency_w") == pytest.approx(0.25, abs=1e-9)


def test_confidence_weight_needs_five_baseline_videos(rank):
    four = rank.source_score(views=3360, age_h=48, duration_s=1800, baseline=10.0, baseline_n=4)
    five = rank.source_score(views=3360, age_h=48, duration_s=1800, baseline=10.0, baseline_n=5)
    assert attr(four, "conf_w") == 0.6 and attr(five, "conf_w") == 1.0
    assert attr(four, "score") == 18.0 and attr(five, "score") == 30.0


def test_momentum_exactly_1_5_gives_the_rising_bonus(rank):
    res = rank.source_score(views=3360, age_h=48, duration_s=1800, recent_vph=105.0, **BASE7)   # 105 / 70 = 1.5
    assert attr(res, "momentum") == pytest.approx(1.5)
    assert attr(res, "rising_w") == 1.25 and attr(res, "score") == 37.5
    just = rank.source_score(views=3360, age_h=48, duration_s=1800, recent_vph=104.9, **BASE7)
    assert attr(just, "rising_w") == 1.0 and attr(just, "score") == 30.0


def test_params_override_is_honoured_and_defaults_are_not_inlined(rank, defaults):
    p = dict(defaults)
    p["min_ratio"] = 1.6
    assert rank.source_score(views=3600, age_h=24, duration_s=1800, params=p, **BASE5) is None
    p = dict(defaults)
    p["min_ratio"] = 1.4
    assert_accepted(rank.source_score(views=3576, age_h=24, duration_s=1800, params=p, **BASE5))
    p = dict(defaults)
    p["recency_half_life_h"] = 168
    res = rank.source_score(views=28560, age_h=408, duration_s=1800, params=p, **BASE7)
    assert attr(res, "recency_w") == pytest.approx(0.5 ** ((408 - 72) / 168), abs=1e-9)
    assert attr(res, "score") == 7.5
    p = dict(defaults)
    p["ref_max_followers"] = 20000
    assert_accepted(rank.reference_score(followers=10000, views=40000, age_days=3, duration_s=30, params=p))


def test_defaults_match_the_table_in_section_4(defaults):
    expected = {
        "enabled": True, "channel_scan_n": 30, "detail_top_k": 12, "min_source_duration_s": 300, "min_source_views": 1000,
        "min_ratio": 1.5, "baseline_n": 20, "baseline_min_n": 5, "baseline_floor_vph": 2.0, "age_floor_h": 2.0,
        "recency_free_h": 72, "recency_half_life_h": 336, "length_full_s": 900, "rising_min_momentum": 1.5,
        "rising_weight": 1.25, "low_conf_weight": 0.6, "per_campaign_sources": 10, "per_campaign_refs": 10,
        "ref_max_followers": None, "ref_follower_floor": 100, "ref_min_views": 5000, "ref_min_perf": 3.0,
        "ref_max_duration_s": 90, "ref_max_age_d": 60, "ref_free_days": 14, "ref_half_life_d": 30, "ref_queries": 6,
        "ref_per_query": 15, "max_stale_h": 72, "min_interval_s": 3.0, "max_requests_per_run": 120,
        "per_campaign_requests": 25, "expire_after_h": 168, "api_daily_units": 2000,
    }
    for k, v in expected.items():
        assert defaults[k] == v, k
    assert list(defaults["baseline_age_h"]) == [72, 2160]
    assert list(defaults["rising_window_h"]) == [6, 72]
    assert list(defaults["cooldown_h"]) == [2, 4, 8, 16, 24]
    assert dict(defaults["cache_ttl_s"]) == {"flat": 10800, "detail": 43200, "search": 43200, "channel": 86400}
    assert dict(defaults["allowed_sources"]) == {}
    assert list(defaults["watch_accounts"]) == []


def test_params_merges_settings_research_over_defaults(renv_factory, defaults):
    from autoclip.research.params import params

    env = renv_factory(research={"min_ratio": 2.5, "detail_top_k": 3})
    p = params(env.cfg)
    assert p["min_ratio"] == 2.5 and p["detail_top_k"] == 3
    assert p["min_source_views"] == defaults["min_source_views"]
    assert p["every_h"] == env.cfg.scout_every_h                # every_h defaults to the scout interval


# ---------------------------------------------------------------------------------------------------------------
# AC-2: baseline_vph
# ---------------------------------------------------------------------------------------------------------------
def items(rates, age=100.0):
    return [(int(r * age), age) for r in rates]


def test_ac2_baseline_is_the_median_of_lifetime_rates(rank):
    assert rank.baseline_vph(items([4, 6, 8, 10, 10, 12, 14])) == (10.0, 7)


def test_ac2_baseline_of_three_items_is_their_median_with_n_3(rank):
    base, n = rank.baseline_vph(items([6, 9, 30]))
    assert (base, n) == (9.0, 3)
    res = rank.source_score(views=3360, age_h=48, duration_s=1800, baseline=base, baseline_n=n)
    assert attr(res, "conf_w") == 0.6


def test_ac2_empty_baseline_is_the_floor_with_n_0(rank):
    assert rank.baseline_vph([]) == (2.0, 0)


def test_ac2_baseline_never_goes_below_the_floor(rank):
    assert rank.baseline_vph(items([0.5, 1, 1.5])) == (2.0, 3)
    assert rank.baseline_vph(items([0.5, 1, 1.5]), floor=0.25)[0] == pytest.approx(1.0)


def test_ac2_even_count_median_is_the_mean_of_the_middle_two(rank):
    assert rank.baseline_vph(items([4, 6, 8, 10])) == (7.0, 4)


def test_ac2_items_outside_72_to_2160_hours_are_ignored(rank):
    base = items([4, 6, 8, 10, 10, 12, 14])
    noisy = base + [(100000, 50.0), (100000, 71.9), (100000, 2161.0), (100000, 3000.0)]
    assert rank.baseline_vph(noisy) == (10.0, 7)


def test_ac2_only_the_20_newest_qualifying_items_count(rank):
    newest = [(r * (100 + i), 100.0 + i) for i, r in enumerate(range(5, 25))]       # rates 5..24, ages 100..119 h
    older = [(1000 * (1000 + i), 1000.0 + i) for i in range(5)]                      # five much faster, much older
    base, n = rank.baseline_vph(older + newest)
    assert n == 20
    assert base == pytest.approx(14.5)           # median of 5..24, not of all 25 items (which would be 17.0)


def test_ac2_age_range_and_n_max_are_parameters(rank):
    base, n = rank.baseline_vph(items([4, 6, 8, 10, 10, 12, 14]), n_max=3)
    assert n == 3
    base, n = rank.baseline_vph([(500, 10.0), (900, 20.0)], age_range_h=(5.0, 30.0))
    assert n == 2


# ---------------------------------------------------------------------------------------------------------------
# AC-4: recent_vph and momentum
# ---------------------------------------------------------------------------------------------------------------
def snap(hours_ago, views):
    return (NOW - timedelta(hours=hours_ago), views)


def test_ac4_recent_vph_uses_the_snapshot_in_range(rank):
    assert rank.recent_vph(3360, NOW, [snap(12, 1200)]) == pytest.approx(180.0)
    assert rank.recent_vph(3360, NOW, [snap(12, 2400)]) == pytest.approx(80.0)


def test_ac4_most_recent_snapshot_in_range_wins(rank):
    snaps = [snap(5, 3000), snap(12, 2400), snap(30, 1000), snap(73, 10)]
    assert rank.recent_vph(3360, NOW, snaps) == pytest.approx((3360 - 2400) / 12)


def test_ac4_snapshots_5_h_and_73_h_old_are_ignored(rank):
    assert rank.recent_vph(3360, NOW, [snap(5, 3000)]) is None
    assert rank.recent_vph(3360, NOW, [snap(73, 100)]) is None
    assert rank.recent_vph(3360, NOW, []) is None


def test_ac4_window_edges_6_h_and_72_h_are_inside(rank):
    assert rank.recent_vph(3360, NOW, [snap(6, 3000)]) == pytest.approx(60.0)
    assert rank.recent_vph(3360, NOW, [snap(72, 1200)]) == pytest.approx(30.0)


def test_ac4_no_snapshot_means_no_momentum_and_no_bonus(rank):
    res = rank.source_score(views=3360, age_h=48, duration_s=1800, recent_vph=None, **BASE7)
    assert attr(res, "momentum") is None and attr(res, "rising_w") == 1.0


# ---------------------------------------------------------------------------------------------------------------
# AC-5: moments and fmt_ts
# ---------------------------------------------------------------------------------------------------------------
def seg(a, b, v):
    return {"start_time": float(a), "end_time": float(b), "value": v}


def tup(ms):
    return [(attr(m, "start_s"), attr(m, "end_s"), attr(m, "weight")) for m in ms]


def test_ac5_heatmap_example_from_the_spec(rank):
    hm = [seg(0, 36, 0.2), seg(720, 756, 0.9), seg(756, 792, 0.7), seg(1800, 1836, 0.65), seg(1836, 1872, 0.4)]
    ms = rank.heatmap_moments(hm, 3600)
    assert tup(ms) == [(715, 797, 0.9), (1795, 1841, 0.65)]
    assert all(attr(m, "origin") == "heatmap" for m in ms)


def test_ac5_lone_segment_is_widened_to_20_seconds(rank):
    assert tup(rank.heatmap_moments([seg(100, 102, 0.8)], 3600)) == [(95, 115, 0.8)]


def test_ac5_segment_value_exactly_0_6_counts_and_0_59_does_not(rank):
    assert tup(rank.heatmap_moments([seg(100, 102, 0.6)], 3600)) == [(95, 115, 0.6)]
    assert rank.heatmap_moments([seg(100, 102, 0.59)], 3600) == []


def test_ac5_region_at_the_start_and_end_is_clamped_to_the_video(rank):
    assert tup(rank.heatmap_moments([seg(0, 3, 0.9)], 3600)) == [(0, 20, 0.9)]
    assert tup(rank.heatmap_moments([seg(3590, 3600, 1.0)], 3600)) == [(3585, 3600, 1.0)]


def test_ac5_overlapping_widened_regions_merge_keeping_the_larger_weight(rank):
    hm = [seg(100, 102, 0.8), seg(102, 112, 0.1), seg(112, 114, 0.7)]
    assert tup(rank.heatmap_moments(hm, 3600)) == [(95, 127, 0.8)]


def test_ac5_at_most_five_moments_ordered_by_weight_then_start(rank):
    hm = []
    t = 0
    for w in (0.95, 0.9, 0.9, 0.85, 0.8, 0.75, 0.7):                 # seven separate regions, far apart
        hm.append(seg(t, t + 36, 0.1))
        hm.append(seg(t + 36, t + 72, w))
        t += 600
    ms = rank.heatmap_moments(hm, 5000)
    assert len(ms) == 5
    weights = [attr(m, "weight") for m in ms]
    assert weights == [0.95, 0.9, 0.9, 0.85, 0.8]
    starts = [attr(m, "start_s") for m in ms]
    assert starts[1] < starts[2]                                      # equal weights: earlier start first


def test_ac5_moments_never_overlap_and_stay_inside_the_video(rank):
    hm = [seg(n * 36, (n + 1) * 36, 0.7 if n % 3 == 0 else 0.2) for n in range(100)]
    ms = rank.heatmap_moments(hm, 3600)
    spans = sorted((attr(m, "start_s"), attr(m, "end_s")) for m in ms)
    assert all(0 <= a < b <= 3600 for a, b in spans)
    assert all(spans[i][1] <= spans[i + 1][0] for i in range(len(spans) - 1))
    assert all(isinstance(attr(m, "start_s"), int) and isinstance(attr(m, "end_s"), int) for m in ms)


def test_ac5_no_heatmap_means_no_moments(rank):
    assert rank.heatmap_moments([], 3600) == []
    assert rank.heatmap_moments(None, 3600) == []


def chap(a, b, title):
    return {"start_time": float(a), "end_time": float(b), "title": title}


def test_ac5_chapter_moments_short_chapters_only_capped_at_90_seconds(rank):
    chs = [chap(0, 90, "Cold open"), chap(90, 3000, "Main conversation"), chap(3000, 3120, "Listener questions"),
           chap(3120, 5280, "Second set"), chap(5280, 5400, "Goodbyes")]
    ms = rank.chapter_moments(chs, 5400)
    assert tup(ms) == [(0, 90, 0.4), (3000, 3090, 0.4), (5280, 5370, 0.4)]
    assert all(attr(m, "origin") == "chapter" for m in ms)
    assert [attr(m, "note") for m in ms] == ["Cold open", "Listener questions", "Goodbyes"]


def test_ac5_chapter_of_180_seconds_counts_and_181_does_not(rank):
    chs = [chap(0, 600, "Intro"), chap(600, 780, "Exactly 180"), chap(780, 961, "A hair over"), chap(961, 1500, "Rest")]
    assert tup(rank.chapter_moments(chs, 1500)) == [(600, 690, 0.4)]


def test_ac5_chapter_end_is_clamped_to_a_short_chapter(rank):
    chs = [chap(0, 60, "Intro"), chap(60, 1000, "Body"), chap(1000, 1030, "Outro")]
    assert tup(rank.chapter_moments(chs, 1030)) == [(0, 60, 0.4), (1000, 1030, 0.4)]


def test_ac5_fewer_than_three_chapters_give_nothing(rank):
    assert rank.chapter_moments([chap(0, 60, "a"), chap(60, 120, "b")], 120) == []
    assert rank.chapter_moments([], 120) == []
    assert rank.chapter_moments(None, 120) == []


def test_ac5_at_most_five_chapter_moments(rank):
    chs = [chap(n * 100, n * 100 + 60, f"c{n}") for n in range(8)]
    ms = rank.chapter_moments(chs, 800)
    assert len(ms) == 5
    assert [attr(m, "start_s") for m in ms] == [0, 100, 200, 300, 400]


def test_ac5_fmt_ts(rank):
    assert rank.fmt_ts(715) == "11:55"
    assert rank.fmt_ts(3725) == "1:02:05"
    assert rank.fmt_ts(3600) == "1:00:00"
    assert rank.fmt_ts(1795) == "29:55"
    assert rank.fmt_ts(1841) == "30:41"
    assert rank.fmt_ts(797) == "13:17"


# ---------------------------------------------------------------------------------------------------------------
# canonical_url and suggestion_id (6.10)
# ---------------------------------------------------------------------------------------------------------------
VID = "dQw4w9WgXcQ"
CANON = f"https://www.youtube.com/watch?v={VID}"


@pytest.mark.parametrize("url", [
    f"https://www.youtube.com/watch?v={VID}",
    f"https://youtube.com/watch?v={VID}",
    f"http://www.youtube.com/watch?v={VID}&t=95s",
    f"https://m.youtube.com/watch?v={VID}",
    f"https://www.youtube.com/watch?v={VID}&feature=shared&si=AbCdEf12345",
    f"https://www.youtube.com/watch?v={VID}&utm_source=newsletter&utm_medium=email&utm_campaign=dec",
    f"https://youtu.be/{VID}",
    f"https://youtu.be/{VID}?t=30",
    f"https://youtu.be/{VID}?si=AbCdEf12345&feature=share",
    f"https://www.youtube.com/shorts/{VID}",
    f"https://m.youtube.com/shorts/{VID}?feature=share",
    f"https://www.youtube.com/watch?v={VID}#t=10",
])
def test_canonical_url_youtube_forms(rank, url):
    assert rank.canonical_url(url) == CANON


def test_canonical_url_twitch_videos(rank):
    assert rank.canonical_url("https://twitch.tv/videos/2301457890?t=1h2m") == "https://www.twitch.tv/videos/2301457890"
    assert rank.canonical_url("https://www.twitch.tv/videos/2301457890") == "https://www.twitch.tv/videos/2301457890"


def test_canonical_url_other_urls_lowercase_scheme_and_host_and_drop_fragment_and_tracking(rank):
    out = rank.canonical_url("HTTPS://Www.TikTok.com/@Some.User/video/7312345678901234567?utm_source=ig&_t=ZM1&id=5#frag")
    assert out.startswith("https://www.tiktok.com/")
    assert "#" not in out and "utm_source" not in out
    assert "/@Some.User/video/7312345678901234567" in out        # the path keeps its case
    assert "id=5" in out


def test_canonical_url_is_idempotent(rank):
    once = rank.canonical_url(f"https://youtu.be/{VID}?t=9")
    assert rank.canonical_url(once) == once


def test_suggestion_id_is_the_first_12_hex_chars_of_sha1(rank):
    got = rank.suggestion_id("cr-1", "source", CANON)
    assert got == hashlib.sha1(f"cr-1|source|{CANON}".encode()).hexdigest()[:12]
    assert len(got) == 12 and all(c in "0123456789abcdef" for c in got)


def test_suggestion_id_differs_by_campaign_and_kind(rank):
    ids = {rank.suggestion_id(c, k, CANON) for c in ("cr-1", "cr-2") for k in ("source", "reference")}
    assert len(ids) == 4
