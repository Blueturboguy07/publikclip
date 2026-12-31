"""Tests for campaign profit model rules PR1, PR2 (and PR12 math purity).

Written from docs/INVARIANTS.md (PR1, PR2, PR12) and docs/PROFIT.md.
"""

from __future__ import annotations

import datetime as dt_mod
import math
import random
import time as time_mod

import numpy as np
import pytest

from autoclip.profit import model as M
from autoclip.profit.model import Campaign, Model, Obs, Terms, market_breakouts, market_signal, maturity


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _simulate_pay_and_prob(
    mean_log10: float,
    var_mean: float,
    s2: float,
    p_breakout: float,
    terms: Terms,
    budget_left: float,
    keep: float,
    *,
    draws: int = 250_000,
    seed: int = 20261227,
) -> tuple[float, float, float]:
    """Monte Carlo estimate of (usd, p_paid, se_usd) under PR1's exact mixture distribution."""
    rng = np.random.default_rng(seed)
    sd_base = math.sqrt(var_mean + s2)
    sd_break = math.sqrt(var_mean + M.BREAK_SD ** 2)
    is_break = rng.random(draws) < p_breakout
    y = np.where(
        is_break,
        rng.normal(mean_log10 + M.BREAK_DEX, sd_break, size=draws),
        rng.normal(mean_log10, sd_base, size=draws),
    )
    # Clip extreme exponent only to prevent float64 overflow in 10**y while keeping exact capped pay.
    v = np.power(10.0, np.minimum(y, 100.0))
    gross = terms.flat + v * (terms.rate / 1000.0)
    capped = np.minimum(gross, min(terms.cap, budget_left))
    pay = np.where(v < terms.need, 0.0, capped * (1.0 - terms.fee))
    usd_samples = pay * keep
    paid_samples = (pay > 0.0).astype(float) * keep
    mean_usd = float(np.mean(usd_samples))
    se_usd = float(np.std(usd_samples, ddof=1) / math.sqrt(draws))
    mean_p = float(np.mean(paid_samples))
    return mean_usd, mean_p, se_usd


# ---------------------------------------------------------------------------
# PR1: Monte Carlo comparison against exact closed-form formula (10 term sets)
# ---------------------------------------------------------------------------

PR1_TERM_SETS = [
    pytest.param(
        Terms(rate=2.50, need=1_000.0, cap=50.0, fee=0.10, flat=0.0),
        500.0,
        math.inf,
        0.85,
        id="standard-cpm-capped",
    ),
    pytest.param(
        Terms(rate=1.80, need=0.0, cap=math.inf, fee=0.0, flat=0.0),
        math.inf,
        math.inf,
        1.0,
        id="zero-need-uncapped-nofee",
    ),
    pytest.param(
        Terms(rate=0.0, need=1_500.0, cap=10.0, fee=0.10, flat=2.50),
        200.0,
        math.inf,
        0.80,
        id="flat-perpost-only",
    ),
    pytest.param(
        Terms(rate=4.00, need=500.0, cap=8.0, fee=0.15, flat=1.50),
        100.0,
        math.inf,
        0.75,
        id="hybrid-flat-plus-rate",
    ),
    pytest.param(
        Terms(rate=3.00, need=2_000.0, cap=100.0, fee=0.10, flat=0.0),
        12.0,
        14.0,
        0.90,
        id="tight-budget-below-cap",
    ),
    pytest.param(
        Terms(rate=5.00, need=25_000.0, cap=200.0, fee=0.10, flat=0.0),
        2_000.0,
        30.0,
        0.80,
        id="high-need-breakout-tail",
    ),
    pytest.param(
        Terms(rate=0.75, need=300.0, cap=25.0, fee=0.50, flat=0.50),
        50.0,
        5.0,
        0.60,
        id="high-fee-short-days",
    ),
    pytest.param(
        Terms(rate=6.00, need=5_000.0, cap=15.0, fee=0.10, flat=2.00),
        500.0,
        math.inf,
        0.80,
        id="knee-below-need-always-capped",
    ),
    pytest.param(
        Terms(rate=2.00, need=1_000.0, cap=30.0, fee=0.20, flat=0.0),
        0.0,
        10.0,
        0.80,
        id="zero-budget-left",
    ),
    pytest.param(
        Terms(rate=3.50, need=1_200.0, cap=40.0, fee=0.05, flat=1.00),
        400.0,
        21.0,
        0.50,
        id="custom-low-accept-mid-days",
    ),
]


@pytest.mark.parametrize("terms,budget_left,days_left,p_acc", PR1_TERM_SETS)
def test_pr1_exact_formula_matches_250k_simulation(
    terms: Terms,
    budget_left: float,
    days_left: float,
    p_acc: float,
) -> None:
    """PR1: closed-form outlook matches >= 200,000 fixed-seed Monte Carlo draws."""
    camp = Campaign(
        id="c-sim",
        terms={"youtube": terms},
        budget_left=budget_left,
        days_left=days_left,
        market_clips=12,
        market_views=48_000.0,
        market_tops=(25_000.0, 40_000.0),
    )
    obs = [
        Obs("c-sim", "youtube", "yt1", 1_400.0, age_h=168.0, age_days=2.0, accepted=True),
        Obs("c-sim", "youtube", "yt1", 2_800.0, age_h=168.0, age_days=5.0, accepted=True),
        Obs("c-sim", "youtube", "yt1", 12.0, age_h=48.0, age_days=3.0),  # dead clip on yt1
        Obs("c-other", "youtube", "yt1", 900.0, age_h=168.0, age_days=10.0),
    ]
    other = Campaign(id="c-other", terms={"youtube": Terms(rate=2.0, need=500.0)})
    mdl = Model([camp, other], obs)
    out = mdl.outlook("c-sim", "youtube", "yt1", p_accept=p_acc)

    sim_usd, sim_p, se_usd = _simulate_pay_and_prob(
        out.mean,
        out.var,
        mdl.s2,
        out.p_breakout,
        terms,
        budget_left,
        out.keep,
        draws=250_000,
        seed=20261227,
    )
    # 5 standard errors + small numerical slack covers 250k draws deterministically with zero flake
    tol_usd = max(5.0 * se_usd, 1e-4, 0.015 * abs(out.usd))
    assert abs(out.usd - sim_usd) <= tol_usd, f"usd exact={out.usd} sim={sim_usd} se={se_usd}"
    assert abs(out.p_paid - sim_p) <= 0.005, f"p_paid exact={out.p_paid} sim={sim_p}"


def test_pr1_factorization_and_bounds() -> None:
    """PR1: usd = E[pay(V)] * P(shown|a) * P(accepted|c) * P(money_left|c), bounded and finite."""
    terms = Terms(rate=3.0, need=1_000.0, cap=20.0, fee=0.10, flat=1.0)
    camp = Campaign("c1", {"youtube": terms}, budget_left=15.0, days_left=10.0)
    obs = [
        Obs("c1", "youtube", "yt1", 2_000.0, age_h=168.0, accepted=True),
        Obs("c1", "youtube", "yt1", 1_500.0, age_h=168.0, accepted=False),
        Obs("c1", "youtube", "yt1", 10.0, age_h=30.0),  # dead -> lowers p_shown
    ]
    mdl = Model([camp], obs)
    out = mdl.outlook("c1", "youtube", "yt1")

    expected_keep = mdl.p_accept("c1") * mdl.p_money_left(camp) * mdl.p_shown("youtube", "yt1")
    assert out.keep == pytest.approx(expected_keep, rel=1e-12)
    assert out.usd >= 0.0
    assert math.isfinite(out.usd)
    upper = min(terms.cap, camp.budget_left) * (1.0 - terms.fee)
    assert out.usd <= upper + 1e-12

    # Doubling keep (via p_accept) scales usd and p_paid linearly.
    o_half = mdl.outlook("c1", "youtube", "yt1", p_accept=0.4)
    o_full = mdl.outlook("c1", "youtube", "yt1", p_accept=0.8)
    assert o_full.usd == pytest.approx(2.0 * o_half.usd, rel=1e-12)
    assert o_full.p_paid == pytest.approx(2.0 * o_half.p_paid, rel=1e-12)


def test_pr1_exact_limits_and_neighbors() -> None:
    """PR1: exact boundary values and one step on both sides for cap, budget, fee, days_left, rate, flat."""
    # budget_left at 0 vs positive
    for b, expect_zero in [(-1.0, True), (0.0, True), (0.01, False)]:
        c = Campaign("c", {"youtube": Terms(rate=3.0, need=100.0, cap=50.0)}, budget_left=b)
        o = Model([c], []).outlook("c", "youtube", "yt1")
        assert math.isfinite(o.usd) and o.usd >= 0.0
        if expect_zero:
            assert o.usd == 0.0 and o.p_paid == 0.0
        else:
            assert 0.0 < o.usd <= b * 0.9 + 1e-12

    # cap at 0 vs positive
    for cap, expect_zero in [(0.0, True), (0.01, False)]:
        c = Campaign("c", {"youtube": Terms(rate=3.0, need=100.0, cap=cap)})
        o = Model([c], []).outlook("c", "youtube", "yt1")
        if expect_zero:
            assert o.usd == 0.0 and o.p_paid == 0.0
        else:
            assert 0.0 < o.usd <= cap * 0.9 + 1e-12

    # fee at 0 and 1
    c_f0 = Campaign("c", {"youtube": Terms(rate=3.0, need=100.0, cap=20.0, fee=0.0)})
    c_f1 = Campaign("c", {"youtube": Terms(rate=3.0, need=100.0, cap=20.0, fee=1.0)})
    assert Model([c_f0], []).outlook("c", "youtube", "yt1").usd > 0.0
    assert Model([c_f1], []).outlook("c", "youtube", "yt1").usd == 0.0

    # days_left at 0, 0.01, 20.99, 21.0, 21.01
    p_days = [
        Model([Campaign("c", {"youtube": Terms(rate=3.0)}, budget_left=1_000.0, days_left=d)], [])
        .p_money_left(Campaign("c", {"youtube": Terms(rate=3.0)}, budget_left=1_000.0, days_left=d))
        for d in (-1.0, 0.0, 0.01, 20.99, 21.0, 21.01)
    ]
    assert p_days[0] == 0.0
    assert p_days[1] == 0.0
    assert 0.0 < p_days[2] < p_days[3] < p_days[4] <= p_days[5] <= 1.0

    # rate=0 and flat=0 -> exact 0
    c_zero = Campaign("c", {"youtube": Terms(rate=0.0, need=0.0, cap=10.0, flat=0.0)})
    o_zero = Model([c_zero], []).outlook("c", "youtube", "yt1")
    assert o_zero.usd == 0.0 and o_zero.p_paid == 0.0

    # Missing platform in campaign terms -> exact 0 outlook
    o_miss = Model([c_f0], []).outlook("c", "instagram", "ig1")
    assert o_miss.usd == 0.0 and o_miss.p_paid == 0.0


def test_pr1_monotonicity_rate_cap_fee_need_no_market() -> None:
    """PR1: usd is non-decreasing in rate and cap, non-increasing in need and fee."""
    obs = [Obs("c", "youtube", "yt1", 2_000.0, age_h=168.0)]

    # Rate goes up -> usd never lower
    rates = [0.0, 0.5, 1.0, 2.0, 5.0, 15.0]
    u_rates = [Model([Campaign("c", {"youtube": Terms(rate=r, need=1_000.0, cap=50.0)})], obs).outlook("c", "youtube", "yt1").usd for r in rates]
    assert all(a <= b + 1e-12 for a, b in zip(u_rates, u_rates[1:]))
    assert u_rates[-1] > u_rates[0]

    # Cap goes up -> usd never lower
    caps = [0.0, 0.5, 2.0, 10.0, 50.0, math.inf]
    u_caps = [Model([Campaign("c", {"youtube": Terms(rate=3.0, need=500.0, cap=cap)})], obs).outlook("c", "youtube", "yt1").usd for cap in caps]
    assert all(a <= b + 1e-12 for a, b in zip(u_caps, u_caps[1:]))
    assert u_caps[-1] > u_caps[0]

    # Fee goes up -> usd never higher
    fees = [0.0, 0.05, 0.10, 0.25, 0.50, 0.99, 1.0]
    u_fees = [Model([Campaign("c", {"youtube": Terms(rate=3.0, need=500.0, cap=50.0, fee=f)})], obs).outlook("c", "youtube", "yt1").usd for f in fees]
    assert all(a >= b - 1e-12 for a, b in zip(u_fees, u_fees[1:]))
    assert u_fees[0] > u_fees[-1] == 0.0

    # Need goes up (no market signal) -> usd never higher
    needs = [0.0, 100.0, 1_000.0, 5_000.0, 20_000.0, 100_000.0]
    u_needs = [Model([Campaign("c", {"youtube": Terms(rate=3.0, need=nd, cap=50.0)})], obs).outlook("c", "youtube", "yt1").usd for nd in needs]
    assert all(a >= b - 1e-12 for a, b in zip(u_needs, u_needs[1:]))
    assert u_needs[0] > u_needs[-1]


def test_pr1_monotonicity_need_with_market_signal() -> None:
    """PR1: usd must NOT go higher when need goes up, even when the campaign has market views."""
    needs = [500.0, 5_000.0, 9_999.0, 10_000.0, 10_001.0, 20_000.0]
    usds = []
    for nd in needs:
        c = Campaign(
            "c",
            {"youtube": Terms(rate=3.0, need=nd, cap=200.0)},
            market_clips=20,
            market_views=200_000.0,
        )
        usds.append(Model([c], []).outlook("c", "youtube", "yt1").usd)
    for (n0, u0), (n1, u1) in zip(zip(needs, usds), zip(needs[1:], usds[1:])):
        assert u0 >= u1 - 1e-12, f"PR1 violated: need {n0} -> {n1} raised usd {u0:.4f} -> {u1:.4f}"


def test_pr1_broken_values_stay_finite_and_non_negative() -> None:
    """PR1: broken observations or broken terms (NaN, inf, negative) must never produce negative or non-finite usd."""
    good_camp = Campaign("good", {"youtube": Terms(rate=2.0, need=500.0, cap=50.0)})
    good_obs = Obs("good", "youtube", "yt1", 2_000.0, age_h=168.0)

    # Negative and NaN views in Obs are ignored next to good rows
    m_neg_nan = Model(
        [good_camp],
        [
            good_obs,
            Obs("good", "youtube", "yt1", -100.0, age_h=168.0),
            Obs("good", "youtube", "yt1", math.nan, age_h=168.0),
            Obs("good", "youtube", "yt1", None, age_h=168.0),  # type: ignore[arg-type]
        ],
    )
    o_clean = Model([good_camp], [good_obs]).outlook("good", "youtube", "yt1")
    o_dirty = m_neg_nan.outlook("good", "youtube", "yt1")
    assert o_dirty.usd == pytest.approx(o_clean.usd, rel=1e-12)

    # Infinite views or NaN age_days in one broken Obs next to a good Obs must not poison usd with NaN
    for bad_obs in [
        Obs("good", "youtube", "yt1", math.inf, age_h=168.0),
        Obs("good", "youtube", "yt1", 1_000.0, age_h=168.0, age_days=math.nan),
    ]:
        o = Model([good_camp], [good_obs, bad_obs]).outlook("good", "youtube", "yt1")
        assert math.isfinite(o.usd) and o.usd >= 0.0, f"PR1 violated for {bad_obs}: usd={o.usd}"

    # Broken Terms must still satisfy usd >= 0 and finite
    for bad_terms in [
        Terms(rate=2.0, fee=1.5),
        Terms(rate=0.0, flat=-5.0),
        Terms(rate=math.nan),
        Terms(rate=math.inf),
        Terms(rate=2.0, cap=math.nan),
        Terms(rate=2.0, need=math.nan),
    ]:
        c = Campaign("bad", {"youtube": bad_terms})
        o = Model([c], []).outlook("bad", "youtube", "yt1")
        assert math.isfinite(o.usd) and o.usd >= 0.0, f"PR1 violated for {bad_terms}: usd={o.usd}"


# ---------------------------------------------------------------------------
# PR2: Learning from every clip, directionality, dead posts, young maturity, order invariance
# ---------------------------------------------------------------------------

def test_pr2_higher_views_on_same_clip_never_lowers_campaign_worth() -> None:
    """PR2: replacing one clip's view count with a strictly higher view count never lowers usd beyond 5% slack,
    and a huge viral clip on a wide-spread campaign still counts as a breakout rather than noise."""
    c = Campaign("c", {"youtube": Terms(rate=4.0, need=500.0, cap=5.0, fee=0.10)})
    other_views = [12_000.0, 15_000.0, 18_000.0, 20_000.0, 25_000.0, 30_000.0]
    base = [Obs("c", "youtube", "yt1", v, age_h=168.0) for v in other_views]
    o_lo = Model([c], [Obs("c", "youtube", "yt1", 42_000.0, age_h=168.0)] + base).outlook("c", "youtube", "yt1")
    o_hi = Model([c], [Obs("c", "youtube", "yt1", 404_000.0, age_h=168.0)] + base).outlook("c", "youtube", "yt1")
    assert o_hi.usd >= 0.95 * o_lo.usd - 1e-12, (
        f"PR2 violated: raising one clip from 42k to 404k views lowered usd from {o_lo.usd:.6f} to {o_hi.usd:.6f} (>5% slack)"
    )

    # Wide spread (s2 > BREAK_SD**2): a huge 1e9-view clip must still raise p_breakout (not be taken for noise)
    wide = [
        Obs("c", "youtube", "yt1", v, age_h=168.0)
        for v in (150.0, 150.0, 250.0, 250.0, 1_000.0, 1_000.0, 3_500.0, 3_500.0) * 2
    ]
    o_plain = Model([c], wide + [Obs("c", "youtube", "yt1", 1_000.0, age_h=168.0)]).outlook("c", "youtube", "yt1")
    o_huge = Model([c], wide + [Obs("c", "youtube", "yt1", 1e9, age_h=168.0)]).outlook("c", "youtube", "yt1")
    assert o_huge.p_breakout > o_plain.p_breakout
    assert o_huge.usd >= 0.95 * o_plain.usd - 1e-12


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 20261227])
def test_pr2_300_random_cases_both_directions_within_5pct_slack(seed: int) -> None:
    """PR2: across 300 fixed-seed random cases per seed (cap=inf included), a better-than-expected clip
    never lowers worth >5%, and a worse-than-expected clip never raises worth >5%, all else equal."""
    rng = random.Random(seed)
    for case in range(300):
        plat = rng.choice(["youtube", "tiktok", "instagram"])
        rate = rng.uniform(0.5, 10.0)
        need = rng.choice([0.0, 200.0, 1_000.0, 5_000.0])
        cap = rng.choice([5.0, 20.0, 100.0, 500.0, math.inf])
        fee = rng.choice([0.0, 0.10, 0.20])
        flat = rng.choice([0.0, 0.5, 2.0])
        c = Campaign("c", {plat: Terms(rate=rate, need=need, cap=cap, fee=fee, flat=flat)})
        n_obs = rng.randint(1, 15)
        obs = [
            Obs("c", plat, "a1", 10.0 ** rng.uniform(2.0, 5.0), age_h=rng.choice([24.0, 72.0, 168.0]))
            for _ in range(n_obs)
        ]
        o0 = Model([c], obs).outlook("c", plat, "a1")
        v_exp = max(25.0, o0.typical_views)
        o_exp = Model([c], obs + [Obs("c", plat, "a1", v_exp, age_h=168.0)]).outlook("c", plat, "a1")

        # Direction 1: better than expected -> never lowers worth by more than 5%
        v_hi = v_exp * (10.0 ** rng.uniform(0.1, 2.7))
        o_hi = Model([c], obs + [Obs("c", plat, "a1", v_hi, age_h=168.0)]).outlook("c", plat, "a1")
        assert o_hi.usd >= 0.95 * o_exp.usd - 1e-12, (
            f"PR2 violated (better lowered >5%) seed={seed} case={case}: v_exp={v_exp:.1f}, v_hi={v_hi:.1f}, "
            f"cap={cap}, usd {o_exp.usd:.4f} -> {o_hi.usd:.4f} ({o_hi.usd / o_exp.usd:.4f}x)"
        )

        # Direction 2: worse than expected (shown, >= 25 views) -> never raises worth by more than 5%
        if v_exp > 35.0:
            v_lo = rng.choice([25.0, 10.0 ** rng.uniform(math.log10(25.0), math.log10(0.7 * v_exp))])
            o_lo = Model([c], obs + [Obs("c", plat, "a1", v_lo, age_h=168.0)]).outlook("c", plat, "a1")
            assert o_lo.usd <= 1.05 * o_exp.usd + 1e-12, (
                f"PR2 violated (worse raised >5% vs expected) seed={seed} case={case}: v_exp={v_exp:.1f}, v_lo={v_lo:.1f}, "
                f"cap={cap}, usd {o_exp.usd:.4f} -> {o_lo.usd:.4f} ({o_lo.usd / o_exp.usd:.4f}x)"
            )
            assert o_lo.usd <= 1.05 * o0.usd + 1e-12, (
                f"PR2 violated (worse raised >5% vs base) seed={seed} case={case}: v_exp={v_exp:.1f}, v_lo={v_lo:.1f}, "
                f"cap={cap}, usd {o0.usd:.4f} -> {o_lo.usd:.4f} ({o_lo.usd / o0.usd:.4f}x)"
            )


def test_pr2_acceptance_and_breakout_learning() -> None:
    """PR2: rejections lower p_accept and usd; approvals raise them; high outlier raises p_breakout."""
    c = Campaign("c", {"youtube": Terms(rate=3.0, need=1_000.0, cap=100.0, fee=0.10)})
    obs_neutral = [Obs("c", "youtube", "yt1", 2_000.0, age_h=168.0, accepted=None) for _ in range(4)]
    obs_approved = [Obs("c", "youtube", "yt1", 2_000.0, age_h=168.0, accepted=True) for _ in range(4)]
    obs_rejected = [Obs("c", "youtube", "yt1", 2_000.0, age_h=168.0, accepted=False) for _ in range(4)]
    m_neu = Model([c], obs_neutral)
    m_app = Model([c], obs_approved)
    m_rej = Model([c], obs_rejected)
    assert m_app.p_accept("c") > m_neu.p_accept("c") > m_rej.p_accept("c")
    assert m_app.outlook("c", "youtube", "yt1").usd > m_neu.outlook("c", "youtube", "yt1").usd > m_rej.outlook("c", "youtube", "yt1").usd

    # Breakout learning: one 200k-view outlier among 1k-view clips increases p_breakout
    base = [Obs("c", "youtube", "yt1", 1_000.0, age_h=168.0) for _ in range(5)]
    o_plain = Model([c], base + [Obs("c", "youtube", "yt1", 1_000.0, age_h=168.0)]).outlook("c", "youtube", "yt1")
    o_brk = Model([c], base + [Obs("c", "youtube", "yt1", 200_000.0, age_h=168.0)]).outlook("c", "youtube", "yt1")
    assert o_brk.p_breakout > o_plain.p_breakout


def test_pr2_direction_good_clip_never_lowers_bad_never_raises() -> None:
    """PR2: adding a clearly good clip never lowers worth; adding a clearly bad clip never raises it."""
    rng = random.Random(20261227)
    for trial in range(60):
        need = rng.choice([0.0, 500.0, 2_000.0, 10_000.0])
        cap = rng.choice([2.0, 15.0, 100.0, math.inf])
        rate = rng.choice([0.75, 2.0, 5.0])
        plat = rng.choice(["youtube", "tiktok", "instagram"])
        c = Campaign("c", {plat: Terms(rate=rate, need=need, cap=cap)})
        d = Campaign("d", {plat: Terms(rate=rate, need=need, cap=cap)})
        base = [
            Obs(rng.choice(["c", "d"]), plat, "acc1", 10.0 ** rng.uniform(2.0, 3.8), age_h=200.0)
            for _ in range(rng.randint(1, 6))
        ]
        m0 = Model([c, d], base)
        o0 = m0.outlook("c", plat, "acc1")

        # Good clip: well above both typical views and need
        v_good = max(o0.typical_views * 10.0, need * 2.0, 20_000.0)
        og = Model([c, d], base + [Obs("c", plat, "acc1", v_good, age_h=200.0)]).outlook("c", plat, "acc1")
        assert og.mean >= o0.mean - 1e-12, f"trial {trial}: good clip lowered mean"
        assert og.usd >= o0.usd - 1e-12, f"trial {trial}: good clip lowered usd ({o0.usd} -> {og.usd})"

        # Bad clip: shown (>= 25 views), well below typical views
        v_bad = max(25.0, min(o0.typical_views * 0.1, 40.0))
        if v_bad < o0.typical_views * 0.5:
            ob = Model([c, d], base + [Obs("c", plat, "acc1", v_bad, age_h=200.0)]).outlook("c", plat, "acc1")
            assert ob.mean <= o0.mean + 1e-12, f"trial {trial}: bad clip raised mean"
            assert ob.usd <= o0.usd + 1e-12, f"trial {trial}: bad clip raised usd ({o0.usd} -> {ob.usd})"


def test_pr2_higher_views_clip_beats_lower_views_clip() -> None:
    """PR2: replacing a new clip with a higher-view clip never lowers mean or usd."""
    c = Campaign("c", {"youtube": Terms(rate=3.0, need=1_000.0, cap=50.0)})
    d = Campaign("d", {"youtube": Terms(rate=3.0, need=1_000.0, cap=50.0)})
    base = [
        Obs("c", "youtube", "yt1", 1_000.0, age_h=168.0),
        Obs("d", "youtube", "yt1", 1_000.0, age_h=168.0),
    ]
    views_grid = [25.0, 100.0, 500.0, 1_000.0, 3_000.0, 10_000.0, 50_000.0, 200_000.0]
    outs = [Model([c, d], base + [Obs("c", "youtube", "yt1", v, age_h=168.0)]).outlook("c", "youtube", "yt1") for v in views_grid]
    for a, b in zip(outs, outs[1:]):
        assert b.mean >= a.mean - 1e-12
        assert b.usd >= a.usd - 1e-12
    assert outs[-1].usd > outs[0].usd


def test_pr2_acceptance_direction() -> None:
    """PR2: accepted clip raises p_accept and usd; rejected clip lowers p_accept and usd."""
    c = Campaign("c", {"youtube": Terms(rate=3.0, need=500.0, cap=50.0)})
    base = [Obs("c", "youtube", "yt1", 2_000.0, age_h=168.0)]
    o_base = Model([c], base).outlook("c", "youtube", "yt1")
    o_acc = Model([c], base + [Obs("c", "youtube", "yt1", 2_000.0, age_h=168.0, accepted=True)]).outlook("c", "youtube", "yt1")
    o_rej = Model([c], base + [Obs("c", "youtube", "yt1", 2_000.0, age_h=168.0, accepted=False)]).outlook("c", "youtube", "yt1")
    assert o_acc.usd > o_base.usd > o_rej.usd


def test_pr2_dead_post_exact_boundaries_account_not_campaign() -> None:
    """PR2: < 25 views after >= 24 hours counts against the account (not shown), NOT against the campaign."""
    c1 = Campaign("c1", {"youtube": Terms(rate=3.0, need=500.0, cap=50.0)})
    c2 = Campaign("c2", {"youtube": Terms(rate=3.0, need=500.0, cap=50.0)})
    base = [
        Obs("c1", "youtube", "yt1", 3_000.0, age_h=168.0),
        Obs("c1", "youtube", "yt2", 3_000.0, age_h=168.0),
    ]
    m_base = Model([c1, c2], base)

    # Exact dead boundary: views=24, age_h=24.0 -> counts against yt1, NOT against c1
    m_dead = Model([c1, c2], base + [Obs("c1", "youtube", "yt1", 24.0, age_h=24.0)])
    assert m_dead.p_shown("youtube", "yt1") < m_base.p_shown("youtube", "yt1")
    assert m_dead.p_shown("youtube", "yt1") < m_dead.p_shown("youtube", "yt2")
    assert m_dead.p_shown("instagram", "ig1") == pytest.approx(m_base.p_shown("instagram", "ig1"))
    # Campaign c1's random effect and mean on another account yt2 are completely unaffected by yt1's dead clip
    assert m_dead.u.get("c1") == pytest.approx(m_base.u.get("c1"))
    assert m_dead.outlook("c1", "youtube", "yt2").mean == pytest.approx(m_base.outlook("c1", "youtube", "yt2").mean)
    # Meanwhile yt1's own outlook on OTHER campaign c2 drops because yt1's p_shown dropped
    assert m_dead.outlook("c2", "youtube", "yt1").usd < m_base.outlook("c2", "youtube", "yt1").usd

    # One step above views limit: views=25, age_h=24.0 -> SHOWN (counts for campaign, does NOT lower p_shown)
    m_shown = Model([c1, c2], base + [Obs("c1", "youtube", "yt1", 25.0, age_h=24.0)])
    assert m_shown.p_shown("youtube", "yt1") >= m_base.p_shown("youtube", "yt1")
    assert m_shown.outlook("c1", "youtube", "yt2").mean < m_base.outlook("c1", "youtube", "yt2").mean

    # One step below age limit: views=24, age_h=23.99 -> too young to be called dead
    m_young = Model([c1, c2], base + [Obs("c1", "youtube", "yt1", 24.0, age_h=23.99)])
    assert m_young.p_shown("youtube", "yt1") == pytest.approx(m_base.p_shown("youtube", "yt1"))
    assert m_young.outlook("c1", "youtube", "yt2").mean == pytest.approx(m_base.outlook("c1", "youtube", "yt2").mean)


def test_pr2_maturity_scaling_and_time_decay_sequence() -> None:
    """PR2: young posts scale by maturity share; below 0.3 ignored; older clips fade with 45-day half-life."""
    # Exact maturity knots & interpolation
    assert maturity("youtube", 0.0) == pytest.approx(0.02)
    assert maturity("youtube", 0.5) == pytest.approx(0.05)
    assert maturity("youtube", 1.0) == pytest.approx(0.10)
    assert maturity("youtube", 6.0) == pytest.approx(0.40)
    assert maturity("youtube", 24.0) == pytest.approx(0.78)
    assert maturity("youtube", 168.0) == pytest.approx(1.0)
    assert maturity("youtube", 500.0) == pytest.approx(1.0)
    assert maturity("tiktok", 24.0) == pytest.approx(0.68)
    assert maturity("instagram", 24.0) == pytest.approx(0.60)
    # Unknown platform falls back to instagram curve
    assert maturity("unknown_plat", 24.0) == pytest.approx(maturity("instagram", 24.0))

    # Boundary around maturity = 0.30 on youtube: log-linear between (1h, 0.10) and (6h, 0.40) -> 6**(2/3) ~= 3.3019h
    h_below = 3.2
    h_above = 3.4
    assert maturity("youtube", h_below) < 0.3
    assert maturity("youtube", h_above) >= 0.3

    c = Campaign("c", {"youtube": Terms(rate=3.0, need=500.0, cap=50.0)})
    m_empty = Model([c], [])
    # Below 0.3 maturity: completely ignored
    m_too_young = Model([c], [Obs("c", "youtube", "yt1", 50_000.0, age_h=h_below)])
    assert m_too_young.outlook("c", "youtube", "yt1").mean == pytest.approx(m_empty.outlook("c", "youtube", "yt1").mean)

    # At 6h (maturity 0.40), 400 views projects to 400 / 0.40 = 1,000 final views (higher than 400 at 168h)
    o_young = Model([c], [Obs("c", "youtube", "yt1", 400.0, age_h=6.0)]).outlook("c", "youtube", "yt1")
    o_mature_same_raw = Model([c], [Obs("c", "youtube", "yt1", 400.0, age_h=168.0)]).outlook("c", "youtube", "yt1")
    assert o_young.mean > o_mature_same_raw.mean

    # Time sequence: 45-day half-life -> 20d clip still pulls strongly (> 50% of 0d pull),
    # 45d clip pulls roughly half as hard as 0d, and 180d fades well below 45d.
    m_base = m_empty.outlook("c", "youtube", "yt1").mean
    o_0d = Model([c], [Obs("c", "youtube", "yt1", 50.0, age_h=168.0, age_days=0.0)]).outlook("c", "youtube", "yt1")
    o_20d = Model([c], [Obs("c", "youtube", "yt1", 50.0, age_h=168.0, age_days=20.0)]).outlook("c", "youtube", "yt1")
    o_45d = Model([c], [Obs("c", "youtube", "yt1", 50.0, age_h=168.0, age_days=45.0)]).outlook("c", "youtube", "yt1")
    o_180d = Model([c], [Obs("c", "youtube", "yt1", 50.0, age_h=168.0, age_days=180.0)]).outlook("c", "youtube", "yt1")
    assert o_0d.mean < o_20d.mean < o_45d.mean < o_180d.mean < m_base
    pull_0d = m_base - o_0d.mean
    pull_20d = m_base - o_20d.mean
    pull_45d = m_base - o_45d.mean
    assert pull_20d > 0.55 * pull_0d
    assert 0.35 * pull_0d < pull_45d < 0.85 * pull_0d


def test_pr2_market_signal_and_breakouts_multiple_campaigns_order_invariance() -> None:
    """PR1/PR2/PR12: multiple campaigns and observations give identical results in any input order."""
    camps = [
        Campaign("a", {"youtube": Terms(rate=2.0, need=500.0)}, market_clips=25, market_views=250_000.0, market_tops=(120_000.0, 90_000.0)),
        Campaign("b", {"youtube": Terms(rate=3.0, need=1_000.0)}, market_clips=10, market_views=15_000.0, market_tops=(2_000.0,)),
        Campaign("c", {"instagram": Terms(rate=1.5, need=200.0)}, outside_clips=8, outside_median=5_000.0),
    ]
    obs = [
        Obs("a", "youtube", "yt1", 4_000.0, age_h=168.0, age_days=3.0, accepted=True),
        Obs("b", "youtube", "yt1", 600.0, age_h=168.0, age_days=6.0, accepted=True),
        Obs("b", "youtube", "yt2", 800.0, age_h=48.0, age_days=2.0, accepted=False),
        Obs("c", "instagram", "ig1", 1_500.0, age_h=72.0, age_days=1.0, accepted=True),
    ]
    assert market_signal(camps[0])[0] > market_signal(camps[1])[0]
    assert market_breakouts(camps[0])[0] > market_breakouts(camps[1])[0]

    m1 = Model(camps, obs)
    m2 = Model(list(reversed(camps)), list(reversed(obs)))
    for cid, plat, acc in [("a", "youtube", "yt1"), ("b", "youtube", "yt1"), ("b", "youtube", "yt2"), ("c", "instagram", "ig1")]:
        o1 = m1.outlook(cid, plat, acc)
        o2 = m2.outlook(cid, plat, acc)
        assert o1.usd == pytest.approx(o2.usd, rel=1e-12)
        assert o1.p_paid == pytest.approx(o2.p_paid, rel=1e-12)
        assert o1.mean == pytest.approx(o2.mean, rel=1e-12)
        assert o1.var == pytest.approx(o2.var, rel=1e-12)


def test_pr12_model_is_pure_no_clock_no_random(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR12: model.py never reads the clock or random numbers and is deterministic."""
    def forbid(*args, **kwargs):
        raise AssertionError("clock or random called inside pure model math")

    monkeypatch.setattr(random, "random", forbid)
    monkeypatch.setattr(random, "gauss", forbid)
    monkeypatch.setattr(random, "uniform", forbid)
    monkeypatch.setattr(time_mod, "time", forbid)
    monkeypatch.setattr(time_mod, "monotonic", forbid)

    camps = [Campaign("c1", {"youtube": Terms(rate=2.5, need=1_000.0, cap=50.0)}, market_clips=10, market_views=30_000.0)]
    obs = [Obs("c1", "youtube", "yt1", 2_500.0, age_h=96.0, age_days=4.0, accepted=True)]
    o1 = Model(camps, obs).outlook("c1", "youtube", "yt1")
    o2 = Model(camps, obs).outlook("c1", "youtube", "yt1")
    assert o1 == o2
    assert dt_mod is not None
