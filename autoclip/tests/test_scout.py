"""scout.score: formula, hard gates, ranking.

Formula under test (SPEC section 1):
  E_clip = Pmin*Pa*Pb*Pc*Pr * min(V*r*(1-f)/1000, C*(1-f))
  Score  = E_clip * 60 / minutes_per_clip
The priors for Pmin..Pr, f and minutes_per_clip are not in the contract, so the
formula tests only use ratios between campaigns that differ in exactly one
input (the unknown multipliers cancel), anchored on V = 1,500 expected views.
"""
from __future__ import annotations

import pytest

from conftest import make_campaign


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch):
    """Pin the clock to 2026-11-25 12:00 UTC (A6) with the suite's own fixed-clock seam (loopclock.FakeClock).

    The fixtures end on 2026-12-06 and the payout-deadline cases count from there, so the answers must not
    depend on the day the suite runs. (freezegun is not a dependency, so it cannot be the seam.)"""
    from datetime import datetime, timezone

    from loopclock import FakeClock

    FakeClock(datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)).install(monkeypatch)
    yield


@pytest.fixture
def cfg(make_env):
    return make_env().cfg


def score_of(cfg, **over) -> float:
    from autoclip import scout

    scored = scout.score(make_campaign(**over), cfg)
    return float(scored.score)


def dropped(cfg, **over) -> bool:
    return score_of(cfg, **over) <= 0.0


# ---------------------------------------------------------------- baseline
def test_good_campaign_scores_positive_with_factors_shown(cfg):
    from autoclip import scout

    c = scout.score(make_campaign(), cfg)
    assert c.score > 0
    assert isinstance(c.score_factors, dict)
    numeric = [v for v in c.score_factors.values() if isinstance(v, (int, float))]
    assert len(numeric) >= 5, "scout report must be able to show each factor"
    norm = {str(k).lower().replace("_", ""): v for k, v in c.score_factors.items()}
    for key in ("pmin", "pa", "pb", "pc", "pr"):
        if key in norm:
            assert 0.0 <= float(norm[key]) <= 1.0


def test_score_is_pure_and_deterministic(cfg, guards):
    from autoclip import scout

    c = make_campaign()
    a = scout.score(c, cfg)
    b = scout.score(c, cfg)
    assert a.score == pytest.approx(b.score)
    assert guards.net == [], "scoring must not touch the network"
    assert c.title == "Clip the Daily Podcast" and c.cpm_by_platform == {"instagram": 3.0}


# ---------------------------------------------------------------- formula
def test_doubling_cpm_doubles_score_when_cap_not_binding(cfg):
    # $3 CPM, 1,500 views -> $4.50 per clip, far under the $200 cap.
    s3 = score_of(cfg, cpm_by_platform={"instagram": 3.0})
    s6 = score_of(cfg, cpm_by_platform={"instagram": 6.0})
    assert s3 > 0
    assert s6 / s3 == pytest.approx(2.0, rel=1e-6)


@pytest.mark.parametrize(
    "cap, expected_ratio",
    [
        (200.0, 1.0),    # the realistic case: $200 cap, never binds at 1,500 views
        (4.60, 1.0),     # cap just above 1500*3/1000 = 4.50
        (4.50, 1.0),     # exactly equal: min() picks either, same value
        (4.40, 4.40 / 4.50),
        (3.00, 3.00 / 4.50),
        (2.25, 0.5),
        (0.45, 0.1),
    ],
)
def test_per_clip_cap_binds_exactly_at_1500_views_times_cpm(cfg, cap, expected_ratio):
    # Pins V = 1,500 and r = 3 without needing the unknown probability priors.
    uncapped = score_of(cfg, max_payout_per_clip=200.0)
    capped = score_of(cfg, max_payout_per_clip=cap)
    assert capped / uncapped == pytest.approx(expected_ratio, rel=1e-6)


def test_when_cap_binds_raising_cpm_changes_nothing(cfg):
    low = score_of(cfg, max_payout_per_clip=2.0, cpm_by_platform={"instagram": 3.0})
    high = score_of(cfg, max_payout_per_clip=2.0, cpm_by_platform={"instagram": 6.0})
    assert low > 0
    assert high == pytest.approx(low, rel=1e-6)


def test_multi_platform_campaign_uses_best_platform_we_run(cfg):
    both = score_of(
        cfg,
        platforms=["instagram", "youtube"],
        cpm_by_platform={"instagram": 3.0, "youtube": 6.0},
    )
    yt_only = score_of(cfg, platforms=["youtube"], cpm_by_platform={"youtube": 6.0})
    ig_only = score_of(cfg, platforms=["instagram"], cpm_by_platform={"instagram": 3.0})
    assert both == pytest.approx(yt_only, rel=1e-6)
    assert both > ig_only


def test_platform_we_do_not_run_never_inflates_the_score(cfg):
    plain = score_of(cfg, platforms=["instagram"], cpm_by_platform={"instagram": 3.0})
    with_tiktok = score_of(
        cfg,
        platforms=["instagram", "tiktok"],
        cpm_by_platform={"instagram": 3.0, "tiktok": 25.0},
    )
    assert with_tiktok == pytest.approx(plain, rel=1e-6)


def test_hard_to_reach_min_views_lowers_the_score(cfg):
    easy = score_of(cfg, min_views=1000)
    hard = score_of(cfg, min_views=50000)  # Pmin: far above 1,500 expected views
    assert hard < easy


def test_more_budget_already_spent_lowers_the_score(cfg):
    fresh = score_of(cfg, budget_spent=1000.0)    # 10 percent
    late = score_of(cfg, budget_spent=7000.0)     # 70 percent, still allowed
    assert 0 < late < fresh  # Pb: budget less likely to last until our payout


# ---------------------------------------------------------------- hard gates
def test_gate_controls_baseline_is_not_dropped(cfg):
    assert not dropped(cfg)


@pytest.mark.parametrize(
    "spent, is_dropped",
    [
        (0.0, False),
        (5000.0, False),
        (8400.0, False),
        (8500.0, False),   # exactly 85 percent is not "over 85 percent"
        (8501.0, True),
        (8600.0, True),
        (9900.0, True),
        (10000.0, True),
    ],
)
def test_gate_budget_over_85_percent_spent(cfg, spent, is_dropped):
    assert dropped(cfg, budget_total=10000.0, budget_spent=spent) is is_dropped


@pytest.mark.parametrize(
    "title, brief",
    [
        ("Stake Clippers", "Promote our online casino and sports betting app. Show big wins."),
        ("Bet365 UGC", "Make short videos about placing bets on the sportsbook. Gambling promo."),
        ("Slots Squad", "Clip poker and slots streams to push players to gamble for real money."),
    ],
)
def test_gate_gambling_is_dropped(cfg, title, brief):
    assert dropped(cfg, title=title, brief_text=brief)
    # Even an absurdly high CPM does not rescue it.
    assert dropped(cfg, title=title, brief_text=brief, cpm_by_platform={"instagram": 90.0})


def test_gate_adult_is_dropped(cfg):
    assert dropped(
        cfg,
        title="Creator Promo",
        brief_text="Promote adult content creators. 18+ explicit NSFW material only.",
    )


def test_gate_application_required_is_dropped(cfg):
    assert dropped(cfg, requires_application=True)
    assert not dropped(cfg, requires_application=False)


@pytest.mark.parametrize(
    "platforms, cpms, is_dropped",
    [
        (["tiktok"], {"tiktok": 12.0}, True),
        (["x"], {"x": 12.0}, True),
        (["tiktok", "x"], {"tiktok": 12.0, "x": 9.0}, True),
        ([], {}, True),
        (["instagram"], {"instagram": 3.0}, False),
        (["youtube"], {"youtube": 3.0}, False),
        (["tiktok", "youtube"], {"tiktok": 12.0, "youtube": 3.0}, False),
    ],
)
def test_gate_platforms_must_include_an_account_we_run(cfg, platforms, cpms, is_dropped):
    assert dropped(cfg, platforms=platforms, cpm_by_platform=cpms) is is_dropped


@pytest.mark.parametrize(
    "ends_at, delay, is_dropped",
    [
        ("2026-12-06T00:00:00+00:00", 3, False),   # paid about Dec 9, before Dec 16
        ("2026-12-06T00:00:00+00:00", 5, False),   # about Dec 11
        ("2026-12-06T00:00:00+00:00", 25, True),   # about Dec 31, after the deadline
        ("2026-12-06T00:00:00+00:00", 30, True),
        ("2026-12-14T00:00:00+00:00", 30, True),
    ],
)
def test_gate_cannot_be_paid_out_by_deadline_2026_12_16(cfg, ends_at, delay, is_dropped):
    from datetime import date

    assert not dropped(cfg, ends_at=ends_at, payout_delay_days=delay)
    cfg.deadline = date(2026, 12, 16)
    assert dropped(cfg, ends_at=ends_at, payout_delay_days=delay) is is_dropped


@pytest.mark.parametrize(
    "brief",
    [
        "Upload the raw footage exactly as provided. No editing, cropping, captions or overlays allowed.",
        "Strictly no edits: clips must be posted unchanged and unmodified from the source.",
    ],
)
def test_gate_brief_forbids_edits_we_must_make_for_originality(cfg, brief):
    assert dropped(cfg, brief_text=brief)


def test_gate_does_not_fire_on_an_unrelated_restriction(cfg):
    assert not dropped(cfg, brief_text="No copyrighted music. Keep it family friendly. Add captions.")


# ---------------------------------------------------------------- ranking
def test_ranking_of_a_realistic_mix_of_eight_campaigns(cfg):
    from autoclip import scout

    mix = {
        "A-best": make_campaign(id="A", cpm_by_platform={"instagram": 6.0}),
        "B-mid": make_campaign(id="B", cpm_by_platform={"instagram": 3.0}),
        "C-capped": make_campaign(id="C", cpm_by_platform={"instagram": 3.0}, max_payout_per_clip=2.0),
        "D-late": make_campaign(id="D", cpm_by_platform={"instagram": 6.0}, budget_spent=7000.0),
        "E-spent": make_campaign(id="E", cpm_by_platform={"instagram": 20.0}, budget_spent=9000.0),
        "F-casino": make_campaign(
            id="F", cpm_by_platform={"instagram": 30.0},
            title="Casino Clippers", brief_text="Promote our online casino and betting app.",
        ),
        "G-apply": make_campaign(id="G", cpm_by_platform={"instagram": 15.0}, requires_application=True),
        "H-tiktok": make_campaign(
            id="H", platforms=["tiktok"], cpm_by_platform={"tiktok": 25.0}
        ),
    }
    scored = {k: scout.score(c, cfg) for k, c in mix.items()}
    ranking = [c.id for c in sorted(scored.values(), key=lambda c: c.score, reverse=True)]

    assert ranking[0] == "A"
    by_id = {c.id: c.score for c in scored.values()}
    assert by_id["A"] > by_id["B"] > by_id["C"] > 0
    assert by_id["A"] > by_id["D"] > 0
    # The four gated campaigns, however fat their CPM, sit below every live one.
    assert set(ranking[:4]) == {"A", "B", "C", "D"}
    for gated in ("E", "F", "G", "H"):
        assert by_id[gated] <= 0.0
