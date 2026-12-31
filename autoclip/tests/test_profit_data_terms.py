"""PR1 and PR3 campaign JSON, settings, and account selection through the fit."""

from dataclasses import replace
from datetime import timedelta

import pytest

from autoclip import profit

from test_profit_data_posts import TWO_YT, YT, flat_campaign, refresh, score
from test_profit_store import ACCOUNTS, NOW, _add_published_post, _camp, _save_camp


def cpm_campaign(conn, cid="a", **fields):
    defaults = {
        "platforms": ["youtube"], "min_views": 0, "ends_at": None,
        "budget_total": 0, "budget_spent": 0, "max_payout_per_clip": None,
        "score_factors": {"inputs": {"fee": 0}},
    }
    _save_camp(conn, _camp(cid, **{**defaults, **fields}))


def test_listing_rates_country_rates_and_scout_need_use_own_platform(make_env):
    def world(name, account, **fields):
        e = make_env([account], name)
        cpm_campaign(e.conn, **fields)
        refresh(e)
        return score(e)

    yt = world("platform", YT[0], cpm_by_platform={}, platform_rates_usd={" YouTube ": 5})
    higher = world("higher", YT[0], cpm_by_platform={"youtube": 10})
    # With no cap, no minimum and the same model, doubling CPM doubles the
    # same lognormal expectation. Four-decimal output can introduce .00015.
    assert higher["usd"] == pytest.approx(2 * yt["usd"], abs=0.00015)
    country = world(
        "country", ACCOUNTS[1], platforms=["instagram"], cpm_by_platform={"instagram": 10},
        score_factors={"inputs": {"fee": 0, "instagram_rates": {"rest": 0.5, "tiers": [{"rate_usd": 1.5}]},
                                 "min_payout_usd_by_platform": {"instagram": 2}},
                       "platforms": {"instagram": {"min_views_needed": 8000}}},
    )
    matching = world(
        "matching", ACCOUNTS[1], platforms=["instagram"], cpm_by_platform={"instagram": 0.5}, min_views=4000,
    )
    # The $0.50 country rate, not the $10 headline or the 8000-view scout
    # estimate, controls a $2 minimum. The equivalent explicit terms match.
    assert country == matching
    assert country["need"] == 4000

    forecast = world(
        "forecast", YT[0], cpm_by_platform={"youtube": 5},
        score_factors={"inputs": {"fee": 0}, "platforms": {" YouTube ": {"min_views_needed": 2500}}},
    )
    assert forecast == world("stated", YT[0], cpm_by_platform={"youtube": 5}, min_views=2500)


@pytest.mark.parametrize("bad", [-1, "nan", float("inf"), True, "invalid", None, 15.0001])
def test_unusable_cpm_has_no_ranked_score_but_does_not_block_its_neighbor(make_env, bad):
    e = make_env(YT)
    cpm_campaign(e.conn, "bad", cpm_by_platform={"youtube": bad})
    cpm_campaign(e.conn, "neighbor", cpm_by_platform={"youtube": 15})
    refresh(e)
    assert [r["campaign_id"] for r in profit.scores(e.conn, e.cfg, NOW)] == ["neighbor"]
    assert score(e, "neighbor")["usd"] > 0


@pytest.mark.parametrize("cap", [-0.01, "nan", True])
def test_invalid_platform_cap_does_not_make_a_payable_flat_fee_zero(make_env, cap):
    e = make_env(YT)
    flat_campaign(
        e.conn, score_factors={"inputs": {"payout_type": "perPost", "flat_per_post_usd": 4,
                                         "max_payout_usd_by_platform": {"youtube": cap}, "fee": 0.25}},
    )
    refresh(e)
    # min($4, $2.50 allowed) * 0.75 after fees * 0.9 shown * 0.8 accepted.
    assert score(e)["usd"] == 1.35


def test_lane_pins_and_active_flags_limit_the_best_account(make_env):
    accounts = [
        {**TWO_YT[0], "only_campaigns": ["a"]},
        {**TWO_YT[1], "active": False},
        {**TWO_YT[1], "id": "yt3", "handle": "@yt3"},
    ]
    e = make_env(accounts)
    flat_campaign(e.conn, "a")
    flat_campaign(e.conn, "b")
    # yt1 has the better show rate, but can only take a. Inactive yt2 also has
    # a better show rate than yt3 and cannot take either campaign.
    for acct in ("yt1", "yt2"):
        _add_published_post(e.conn, "a", account_id=acct, posted_at=NOW - timedelta(days=45), views=2000)
    refresh(e)
    assert (score(e, "a")["account_id"], score(e, "b")["account_id"]) == ("yt1", "yt3")


def test_wins_uses_thresholded_payment_chance_and_defaults_at_eight(make_env):
    e = make_env(YT)
    e.cfg = replace(e.cfg, settings={"profit": {"profile": "steady"}})
    cpm_campaign(e.conn, cpm_by_platform={"youtube": 10})
    e.conn.execute("INSERT INTO kv(key, value) VALUES ('profit:profile','wins')")
    for _ in range(6):
        _add_published_post(e.conn, "a", posted_at=NOW - timedelta(days=8), views=10000, paid_usd=1)
    _add_published_post(e.conn, "a", posted_at=NOW - timedelta(days=8), views=10000, cr_status="approved", accrued_net_usd=3)
    _add_published_post(e.conn, "a", posted_at=NOW - timedelta(days=8), views=10000, cr_status="rejected", accrued_net_usd=8)
    _, pending = _add_published_post(e.conn, "a", posted_at=NOW - timedelta(days=8), views=10000, cr_status="pending")
    result = refresh(e)
    assert (result["profile"], result["wins"]) == ("wins", 7)
    row = e.conn.execute("SELECT value, usd, p_paid, paid_usd FROM profit_scores WHERE campaign_id='a'").fetchone()
    # With no minimum or caps, the conditional payment is well above $3.
    assert row["paid_usd"] > 3
    # Nine shown posts each carry 2 ** (-8/45) visibility weight. One
    # approval and one rejection update the acceptance prior from 4/5 to 5/7.
    assert row["p_paid"] == pytest.approx(0.6835782175)
    assert row["value"] == pytest.approx(2.0507346525)  # $3 * 0.6835782175.
    assert score(e)["usd"] > row["value"]
    e.conn.execute("UPDATE submissions SET paid_usd=1 WHERE post_id=?", (pending,))
    assert refresh(e)["wins"] == 8
    row = e.conn.execute("SELECT value, usd FROM profit_scores WHERE campaign_id='a'").fetchone()
    assert row["value"] == row["usd"]


def test_corrupt_campaign_json_preserves_independent_valid_score(make_env):
    e = make_env(YT)
    flat_campaign(e.conn)
    cpm_campaign(e.conn, "bad")
    e.conn.execute("UPDATE campaigns SET json='{' WHERE id='bad'")
    refresh(e)
    assert [(r["campaign_id"], r["usd"]) for r in profit.scores(e.conn, e.cfg, NOW)] == [("a", 1.44)]


def test_platform_without_a_publish_route_has_no_next_clip_score(make_env):
    e = make_env([*YT, {**YT[0], "id": "x-account", "platform": "x", "handle": "@x"}])
    cpm_campaign(e.conn, "x-only", platforms=["x"], cpm_by_platform={"x": 10})
    cpm_campaign(e.conn, "youtube", cpm_by_platform={"youtube": 5})
    refresh(e)
    assert [r["campaign_id"] for r in profit.scores(e.conn, e.cfg, NOW)] == ["youtube"]
