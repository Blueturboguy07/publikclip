"""PR1, PR3, PR9 and PR10 through persisted campaign and page data."""

import math
from datetime import timedelta, timezone

import pytest

from autoclip import profit
from autoclip.config import iso
from autoclip.profit import market
from autoclip.scout.contentrewards import campaign_url

from test_profit_data_posts import YT, flat_campaign, refresh, score
from test_profit_market import FakeClient, _flight_html, _insert_cr_campaign, _uuid
from test_profit_store import ACCOUNTS, NOW, _camp, _save_camp


def page_facts(**fields):
    return {"budget": 10, "spent": 8, "views": 16000, "week_views": 7000, **fields}


def test_burn_uses_latest_own_page_units_and_end_clock(make_env):
    e = make_env(YT)
    cid = _uuid(510)
    flat_campaign(e.conn, cid, budget_total=900, budget_spent=30, ends_at=iso(NOW + timedelta(days=3)))
    card = {
        "budgetCents": 1000,
        "metrics": {
            "budgetSpentCents": 800,
            "totalViews": 16000,
            "chartPoints": [{"totalViews": 90000}, *[{"totalViews": 1000}] * 6, None, {"totalViews": 1000}],
        },
    }
    # A stale day and a different campaign read later are both distractions.
    market.save(e.conn, cid, page_facts(budget=1000), NOW - timedelta(days=2))
    market.save(e.conn, _uuid(511), page_facts(budget=8), NOW + timedelta(minutes=1))
    assert market.note_page(e.conn, cid, _flight_html(card, cid), NOW)
    refresh(e)
    # $10 - $8 = $2 left, $8 * 7000 / 16000 / 7 = $0.50/day.
    # Four budget days and three calendar days each give 0.5 survival.
    # $2 * 0.9 shown * 0.8 approved * 0.5 * 0.5 = $0.36.
    assert (score(e, cid)["usd"], score(e, cid)["p_paid"]) == (0.36, 0.18)
    refresh(e, NOW + timedelta(days=3))
    assert score(e, cid, NOW + timedelta(days=3))["usd"] == 0


@pytest.mark.parametrize(
    "launched,page,expected",
    [
        ("2026-12-11T12:00:00Z", None, 0.72),      # $8/16d = $0.50/day, $2 lasts 4d, P=0.5.
        ("2026-12-11T07:00:00-05:00", {}, 0.72),  # Same instant with an offset, missing page dollars.
        ("2026-12-11T12:00:00", {"spent": 0}, 1.44),  # An explicit $0 is fresh evidence.
        ("2026-12-11T12:00:00", {"views": 16000, "week_views": 0}, 1.44),  # A quiet week.
        ("2026-12-11T12:00:00", {"views": 16000}, 0.72),  # Unreported week uses launch.
        ("unknown", None, 1.44),                 # Unknown burn leaves no cash-life penalty.
        ("2026-12-27T18:00:00Z", None, 0.0004),  # At least one day: $8/day, P=Phi(log(1/16)/.8).
    ],
)
def test_burn_fallback_prefers_observed_zero_and_uses_launch_in_days(make_env, launched, page, expected):
    e = make_env(YT)
    flat_campaign(
        e.conn, budget_total=10, budget_spent=8,
        score_factors={"inputs": {"payout_type": "perPost", "flat_per_post_usd": 2, "fee": 0, "launched_at": launched}},
    )
    if page is not None:
        market.save(e.conn, "a", {"type": "perPost", **page}, NOW)
    refresh(e)
    assert score(e)["usd"] == expected


def test_explicit_page_budget_caps_gross_pay_before_fee(make_env):
    e = make_env(YT)
    flat_campaign(
        e.conn, budget_total=900, budget_spent=1, max_payout_per_clip=3,
        score_factors={"inputs": {"payout_type": "perPost", "flat_per_post_usd": 50, "fee": 0.25}},
    )
    market.save(e.conn, "a", {"budget": 101.25, "spent": 100}, NOW)
    refresh(e)
    # min($2.50 allowed flat, $3 cap, $1.25 left) * .75 net * .72 = $0.675.
    assert (score(e)["usd"], score(e)["p_paid"]) == (0.675, 0.72)
    market.save(e.conn, "a", {"budget": 99, "spent": 100}, NOW)
    refresh(e)
    assert (score(e)["usd"], score(e)["p_paid"]) == (0, 0)


def test_public_market_count_views_and_top_clips_reach_the_fit(make_env):
    def world(name, count, views, tops):
        e = make_env(YT, name)
        _save_camp(e.conn, _camp("a", platforms=["youtube"], min_views=0, max_payout_per_clip=1000, ends_at=None))
        market.save(e.conn, "a", {"clips": count, "views": views, "tops": tops}, NOW)
        refresh(e)
        return score(e)

    # Same terms and no private observations. At fixed count, more views
    # raise the market median. At fixed views, more clips lower it here.
    base = world("base", 20, 100000, [])
    assert world("more_views", 20, 400000, [])["typical_views"] > base["typical_views"]
    assert world("more_clips", 40, 100000, [])["typical_views"] < base["typical_views"]
    # With identical market mean, breakouts change expected pay, not median.
    high = world("tops", 20, 100000, [100000, 90000, 80000])
    assert high["typical_views"] == base["typical_views"]
    assert high["usd"] > base["usd"]


def test_market_utc_day_replaces_only_own_campaign_and_prune_runs_during_update(make_env):
    e = make_env(YT)
    flat_campaign(e.conn)
    past = NOW - timedelta(days=120)
    market.save(e.conn, "a", {"budget": 10, "spent": 10}, past - timedelta(days=1))
    market.save(e.conn, "a", {"budget": 10, "spent": 10}, past)
    market.save(e.conn, "a", {"budget": 10, "spent": 10}, NOW - timedelta(hours=1))
    # 02:00 local tomorrow is still this UTC day.
    market.save(e.conn, "a", {"budget": 10, "spent": 0}, NOW.astimezone(timezone(timedelta(hours=14))))
    market.save(e.conn, "b", {"budget": 10, "spent": 10}, NOW)
    refresh(e)
    assert score(e)["usd"] == 1.44  # $2 * 0.9 * 0.8 from the replacement reading.
    assert [tuple(r) for r in e.conn.execute(
        "SELECT campaign_id, day FROM market_snapshots ORDER BY campaign_id, day"
    )] == [("a", "2026-08-29"), ("a", "2026-12-27"), ("b", "2026-12-27")]


def test_page_terms_read_each_platform_and_convert_cents_before_scoring(make_env):
    def world(account, name, when, detail):
        e = make_env([account], name)
        cid = _uuid(520)
        c = _insert_cr_campaign(e.conn, cid, cpm={"youtube": 1, "instagram": 1}, detail=detail)
        c.ends_at = None
        card = {
            "payoutType": "cpm",
            "payouts": [
                {"platform": " YouTube ", "rateCents": 400, "minPayoutCents": 8, "maxPayoutCents": 1},
                {"platform": "Instagram", "rateCents": 200, "minPayoutCents": 8, "maxPayoutCents": 2},
                {"platform": "TikTok", "rateCents": 1500},
            ],
        }
        assert market.note_page(e.conn, cid, _flight_html(card, cid), NOW)
        _save_camp(e.conn, market.fill_terms(e.conn, c, when))
        refresh(e, when)
        return score(e, cid, when)

    when = NOW + timedelta(days=14)
    yt, ig = world(ACCOUNTS[0], "yt", when, False), world(ACCOUNTS[1], "ig", when, False)
    # $0.08 / $4 * 1000 = 20; $0.08 / $2 * 1000 = 40.
    assert (yt["need"], ig["need"]) == (20, 40)
    # The cold prior mixes log10 normals N(2.85, .98) and N(3.85, .88)
    # with weights .96 and .04. Their tails above log10(20) and log10(40),
    # multiplied by .72, round to .6792 and .6481. Pay at either threshold
    # already exceeds the cap, so net worth is tail * cap * .9.
    assert (yt["p_paid"], yt["usd"]) == (0.6792, 0.0061)
    assert (ig["p_paid"], ig["usd"]) == (0.6481, 0.0117)
    assert world(ACCOUNTS[0], "old", when + timedelta(seconds=1), False)["need"] == 0
    assert world(ACCOUNTS[0], "detail", NOW, True)["need"] == 0


def test_cooldown_uses_latest_read_and_candidates_are_prioritized_before_limit(make_env):
    e = make_env(YT)
    ids = [_uuid(i) for i in range(530, 537)]
    joined_new, joined_old, joined_recent, open_new, open_old, ignored, picked_new = ids
    for cid, status, rank in zip(
        ids, ["joined", "joined", "joined", "open", "open", "open", "picked"],
        [0, 100, 100, 2, 99, 0, 3],
    ):
        _insert_cr_campaign(e.conn, cid, status=status, score=rank)
    for cid in (joined_old, joined_recent, open_old):
        market.save(e.conn, cid, {"views": 8}, NOW - timedelta(days=2))
    market.save(e.conn, joined_recent, {"views": 8}, NOW - timedelta(hours=20, seconds=-1))
    responses = {cid: _flight_html({"metrics": {"totalViews": 31}}, cid) for cid in ids}
    client = FakeClient({campaign_url(cid): html for cid, html in responses.items()})
    assert market.collect(e.conn, NOW, client, limit=3) == {"read": 3, "failed": 0}
    # Only the two eligible joined pages and highest-scored unread listing
    # got a new persisted view count.
    assert {cid for cid, (_, fields) in market.latest(e.conn).items() if fields["views"] == 31} == {
        joined_new, joined_old, picked_new,
    }
    assert market.candidates(e.conn, NOW) == [open_new, open_old]


@pytest.mark.parametrize("bad", [True, -100, math.inf, "200"])
def test_invalid_page_dollars_fall_back_to_campaign_budget(make_env, bad):
    e = make_env(YT)
    flat_campaign(e.conn, budget_total=9, budget_spent=8)
    card = {"budgetCents": bad, "metrics": {"budgetSpentCents": bad}}
    assert market.note_page(e.conn, "a", _flight_html(card, "a"), NOW)
    refresh(e)
    assert score(e)["usd"] == 0.72  # ($9 - $8) * .9 shown * .8 accepted.


def test_terms_use_the_own_latest_read_at_its_stored_time(make_env):
    e = make_env(YT)
    c = _insert_cr_campaign(e.conn, _uuid(560), platforms=["youtube"], cpm={"youtube": 1})
    latest = NOW - timedelta(days=14)
    market.save(e.conn, c.id, {"terms": {"youtube": {"rate": 1, "min": 3}}}, latest - timedelta(days=1))
    market.save(e.conn, _uuid(561), {"terms": {"youtube": {"rate": 10, "min": 5}}}, NOW)
    # Legacy SQLite rows can have ISO dates without an explicit timezone.
    e.conn.execute(
        "INSERT INTO market_snapshots VALUES(?,?,?,?)",
        (c.id, latest.date().isoformat(), latest.replace(tzinfo=None).isoformat(),
         '{"terms":{"youtube":{"rate":4,"min":1}}}'),
    )
    _save_camp(e.conn, market.fill_terms(e.conn, c, NOW))
    refresh(e)
    assert score(e, c.id)["need"] == 250  # $1 minimum / $4 per 1,000 views.


def test_non_object_market_json_does_not_remove_a_payable_campaign(make_env):
    e = make_env(YT)
    flat_campaign(e.conn)
    e.conn.execute(
        "INSERT INTO market_snapshots VALUES(?,?,?,?)", ("a", NOW.date().isoformat(), iso(NOW), "[1,2]"),
    )
    refresh(e)
    assert score(e)["usd"] == 1.44  # $2 * .9 shown * .8 accepted.


def test_other_campaign_latest_day_cannot_resurrect_our_older_budget(make_env):
    e = make_env(YT)
    flat_campaign(e.conn, "a")
    flat_campaign(e.conn, "b")
    yesterday = NOW - timedelta(days=1)
    market.save(e.conn, "a", {"budget": 10, "spent": 0}, NOW)
    market.save(e.conn, "b", {"budget": 10, "spent": 0}, yesterday)
    market.save(e.conn, "a", {"budget": 10, "spent": 10}, yesterday)
    refresh(e)
    assert {r["campaign_id"]: r["usd"] for r in profit.scores(e.conn, e.cfg, NOW)} == {"a": 1.44, "b": 1.44}


def test_extra_public_breakouts_after_the_ten_largest_do_not_raise_worth(make_env):
    def world(name, extra):
        e = make_env(YT, name)
        _save_camp(e.conn, _camp("a", platforms=["youtube"], min_views=0, ends_at=None))
        peaks = [100000 + i * 1000 for i in range(10)]
        # Put smaller but still breakout-size clips before the ten largest.
        card = {"metrics": {"approvedSubmissionCount": 100, "totalViews": 1500000,
                            "topClips": [{"totalViews": n} for n in [*extra, *peaks]]}}
        assert market.note_page(e.conn, "a", _flight_html(card, "a"), NOW)
        refresh(e)
        return score(e)

    # Both pages report the same accepted count and total views. The ten
    # strongest examples are identical regardless of how many came along.
    assert world("long", [90000, 91000]) == world("short", [])


def test_flat_page_amount_is_kept_as_dollars_without_a_cpm_field(make_env):
    e = make_env(YT)
    card = {"payoutType": "perPost", "payouts": [{"platform": "YouTube", "amountCents": 249}]}
    assert market.note_page(e.conn, "a", _flight_html(card, "a"), NOW)
    # The numeric flat amount survives persistence as $2.49, with no CPM.
    assert market.one(e.conn, "a")[1]["terms"] == {"youtube": {"flat": 2.49}}


def test_same_utc_day_replacement_restarts_the_twenty_hour_cooldown(make_env):
    e = make_env(YT)
    cid = _uuid(570)
    _insert_cr_campaign(e.conn, cid, status="joined")
    market.save(e.conn, cid, {"views": 100}, NOW - timedelta(hours=1))
    market.save(e.conn, cid, {"views": 200}, NOW)
    assert market.candidates(e.conn, NOW + timedelta(hours=19, minutes=30)) == []
    assert market.candidates(e.conn, NOW + timedelta(hours=20, seconds=1)) == [cid]


def test_page_terms_keep_the_campaign_lane_when_scoring(make_env):
    e = make_env(YT)
    cid = _uuid(580)
    c = _insert_cr_campaign(e.conn, cid, cpm={"youtube": 1})
    c.score_factors["niche"] = "gaming"
    market.save(e.conn, cid, {"terms": {"youtube": {"rate": 2, "min": 5}}}, NOW)
    _save_camp(e.conn, market.fill_terms(e.conn, c, NOW))
    refresh(e)
    # The only configured account is in the podcast lane.
    assert profit.scores(e.conn, e.cfg, NOW) == []


def test_page_save_reports_missing_db_and_preserves_explicit_zero_amounts(make_env):
    e = make_env(YT)
    card = {"budgetCents": 0, "metrics": {"budgetSpentCents": 0}}
    html = _flight_html(card, "a")
    assert market.note_page(None, "a", html, NOW) is False
    assert market.note_page(e.conn, "a", html, NOW) is True
    _, facts = market.one(e.conn, "a")
    assert (facts["budget"], facts["spent"]) == (0, 0)
