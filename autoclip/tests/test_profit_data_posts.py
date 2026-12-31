"""PR1, PR2, PR4 and PR7 through the published-post and submission tables."""

from datetime import timedelta

import pytest

from autoclip import profit
from autoclip.config import iso

from test_profit_store import ACCOUNTS, NOW, _add_published_post, _camp, _save_camp

YT = ACCOUNTS[:1]
TWO_YT = [*YT, {**YT[0], "id": "yt2", "handle": "@yt2"}]


def flat_campaign(conn, cid="a", *, status="joined", source="contentrewards", **fields):
    inputs = {"payout_type": "perPost", "flat_per_post_usd": 2, "fee": 0}
    defaults = {
        "source": source,
        "platforms": ["youtube"],
        "min_views": 0,
        "ends_at": None,
        "budget_total": 0,
        "budget_spent": 0,
        "score_factors": {"inputs": inputs},
    }
    _save_camp(conn, _camp(cid, **{**defaults, **fields}), status=status)


def score(env, cid="a", now=NOW):
    return {r["campaign_id"]: r for r in profit.scores(env.conn, env.cfg, now)}[cid]


def refresh(env, now=NOW):
    result = profit.update(env.conn, env.cfg, now)
    assert result["active"], result
    return result


def test_read_age_platform_and_null_metric_are_visible_in_measured_state(make_env):
    e = make_env(ACCOUNTS)
    flat_campaign(e.conn, platforms=["youtube", "instagram"])
    posted = NOW - timedelta(days=2)
    for _ in range(5):
        _add_published_post(e.conn, "a", posted_at=posted, views=1500)
    # Instagram reaches 60% at 24h. YouTube reaches it earlier. A later
    # reading with no views gives no evidence about the age of this count.
    _, pid = _add_published_post(
        e.conn, "a", platform="INSTAGRAM", account_id="ig1", posted_at=posted,
        measured_at=posted + timedelta(hours=24, seconds=-1), views=2000,
    )
    e.conn.execute("INSERT INTO metrics(post_id, ts, views) VALUES (?,?,NULL)", (pid, iso(NOW)))
    refresh(e)
    assert (score(e)["measured"], score(e)["state"]) == (5, "test")

    e.conn.execute(
        "INSERT INTO metrics(post_id, ts, views) VALUES (?,?,?)",
        (pid, iso(posted + timedelta(hours=24)), 2200),
    )
    refresh(e)
    assert (score(e)["measured"], score(e)["state"]) == (6, "keep")


@pytest.mark.parametrize("larger_source", ["public", "submission"])
def test_public_and_submission_views_equivalent_to_same_uncontested_count(make_env, larger_source):
    def world(name, public, submission, older=None):
        e = make_env(YT, name)
        _save_camp(e.conn, _camp("a", platforms=["youtube"], ends_at=None))
        _, pid = _add_published_post(
            e.conn, "a", posted_at=NOW - timedelta(days=8), views=public, cr_views=submission,
        )
        if older is not None:
            e.conn.execute(
                "INSERT INTO metrics(post_id, ts, views) VALUES (?,?,?)",
                (pid, iso(NOW - timedelta(hours=6)), older),
            )
        refresh(e)
        return score(e)

    # Both counters cover the same public post. The smaller count can lag.
    # The old row is inserted out of chronological order.
    reference = world("uncontested", 8000, None)
    observed = world("contested", 8000, 100, 400) if larger_source == "public" else world("contested", 100, 8000, 40)
    assert observed == reference
    assert reference["typical_views"] > world("low", 100, None)["typical_views"]


def test_submission_campaign_takes_credit_but_clip_campaign_keeps_made_count(make_env):
    def world(name, original):
        e = make_env(YT, name)
        flat_campaign(e.conn, "a")
        flat_campaign(e.conn, "b")
        at = NOW - timedelta(days=8)
        _, pid = _add_published_post(e.conn, original, posted_at=at, views=None, cr_views=1000, cr_status="approved")
        e.conn.execute("UPDATE submissions SET campaign_id='b' WHERE post_id=?", (pid,))
        refresh(e)
        return e

    moved = world("moved", "a")
    direct = world("direct", "b")
    # One measured and approved post belongs to b. a still made the source clip.
    assert (score(moved, "a")["measured"], score(moved, "a")["made"]) == (0, 1)
    assert score(moved, "b")["measured"] == 1
    for cid in ("a", "b"):
        assert score(moved, cid)["usd"] == score(direct, cid)["usd"]


def test_multiple_public_posts_are_observations_but_one_measured_clip(make_env):
    e = make_env(TWO_YT)
    flat_campaign(e.conn)
    at = NOW - timedelta(days=8)
    for _ in range(4):
        _add_published_post(e.conn, "a", posted_at=at, views=1500)
    original, _ = _add_published_post(e.conn, "a", posted_at=at, views=1500)
    duplicate, post = _add_published_post(e.conn, "a", account_id="yt2", posted_at=at, views=2000)
    e.conn.execute("UPDATE posts SET clip_id=? WHERE id=?", (original, post))
    e.conn.execute("DELETE FROM clips WHERE id=?", (duplicate,))
    assert refresh(e)["clips"] == 6
    assert (score(e)["measured"], score(e)["made"], score(e)["state"]) == (5, 5, "test")


def test_missing_counts_bad_post_dates_warmups_and_nonpublic_rows_do_not_train(make_env):
    e = make_env(YT)
    flat_campaign(e.conn)
    assert refresh(e)["clips"] == 0
    baseline = score(e)
    # $2 on 9/10 shown * 8/10 accepted, no budget or end constraint.
    assert (baseline["usd"], baseline["p_paid"]) == (1.44, 0.72)
    at = NOW - timedelta(days=8)
    _add_published_post(e.conn, "a", posted_at=at, views=None)
    _add_published_post(e.conn, "a", posted_at=at, views=99999, warmup=True, cr_status="approved", paid_usd=50)
    _add_published_post(e.conn, "a", posted_at=at, views=99999, post_status="failed", cr_status="approved", paid_usd=50)
    _, malformed = _add_published_post(e.conn, "a", posted_at=at, views=99999)
    e.conn.execute("UPDATE posts SET posted_at='unknown' WHERE id=?", (malformed,))
    result = refresh(e)
    assert (result["clips"], result["wins"]) == (0, 0)
    assert (score(e)["usd"], score(e)["p_paid"], score(e)["measured"]) == (1.44, 0.72, 0)


@pytest.mark.parametrize("reply,accept", [("approved", 5 / 6), ("rejected", 4 / 6), ("pending", 4 / 5)])
def test_submission_status_not_local_status_controls_acceptance(make_env, reply, accept):
    e = make_env(YT)
    flat_campaign(e.conn)
    _, pid = _add_published_post(
        e.conn, "a", posted_at=NOW - timedelta(days=45), views=None, cr_views=10000, cr_status=reply,
    )
    e.conn.execute("UPDATE submissions SET status='rejected' WHERE post_id=?", (pid,))
    refresh(e)
    # A 45-day-old shown observation has half weight. Account visibility:
    # (6 * 0.9 + 0.5) / 6.5. Acceptance prior: 4 approved in 5.
    probability = (5.9 / 6.5) * accept
    assert score(e)["p_paid"] == round(probability, 4)
    assert score(e)["usd"] == round(2 * probability, 4)


def test_post_clock_controls_account_choice_at_the_24_hour_boundary(make_env):
    e = make_env(TWO_YT)
    flat_campaign(e.conn)
    posted = NOW - timedelta(days=45)
    _, pid = _add_published_post(
        e.conn, "a", account_id="yt1", posted_at=posted, views=24, measured_at=posted + timedelta(hours=24, seconds=-1),
    )
    refresh(e)
    assert (score(e)["account_id"], score(e)["p_paid"]) == ("yt1", 0.72)
    e.conn.execute("UPDATE metrics SET ts=? WHERE post_id=?", (iso(posted + timedelta(hours=24)), pid))
    refresh(e)
    # yt2 borrows the platform rate 9 / (10 + 0.5), whereas yt1's own
    # dead post lowers its account rate to 5.4 / 6.5. p also includes 0.8 acceptance.
    assert (score(e)["account_id"], score(e)["p_paid"]) == ("yt2", 0.6857)
    # The same 24h measurement stays dead. Current time only changes its weight
    # from 0.5 to 0.25, giving (9 / 10.25) * 0.8 = 0.702439...
    later = NOW + timedelta(days=45)
    refresh(e, later)
    assert (score(e, now=later)["account_id"], score(e, now=later)["p_paid"]) == ("yt2", 0.7024)


def test_historical_campaign_source_supplies_only_same_source_acceptance_evidence(make_env):
    def world(source):
        e = make_env(YT, source)
        flat_campaign(e.conn)
        flat_campaign(e.conn, "closed", status="done", source=source)
        _add_published_post(
            e.conn, "closed", posted_at=NOW - timedelta(days=45), views=1000, cr_status="rejected",
        )
        refresh(e)
        assert [r["campaign_id"] for r in profit.scores(e.conn, e.cfg, NOW)] == ["a"]
        return score(e)["usd"]

    # The same shown post has weight 0.5 in each world. Only the same
    # marketplace sees the rejected submission, reducing acceptance to 8/11.
    assert world("contentrewards") == 1.3203  # 2 * (5.9 / 6.5) * (8 / 11)
    assert world("clipster") == 1.4523  # 2 * (5.9 / 6.5) * (8 / 10)


def test_paid_cross_posts_do_not_move_wins_past_eight_distinct_clips(make_env):
    e = make_env(TWO_YT)
    flat_campaign(e.conn, score_factors={"inputs": {"payout_type": "cpm", "fee": 0}}, cpm_by_platform={"youtube": 10})
    e.conn.execute("INSERT INTO kv(key, value) VALUES ('profit:profile','wins')")
    at = NOW - timedelta(days=8)
    for _ in range(7):
        original, _ = _add_published_post(e.conn, "a", posted_at=at, views=10000, paid_usd=1)
    duplicate, post = _add_published_post(e.conn, "a", account_id="yt2", posted_at=at, views=10000, paid_usd=1)
    e.conn.execute("UPDATE posts SET clip_id=? WHERE id=?", (original, post))
    e.conn.execute("DELETE FROM clips WHERE id=?", (duplicate,))
    assert refresh(e)["wins"] == 7


@pytest.mark.parametrize("views", [-1, float("inf")], ids=["negative", "infinite"])
def test_invalid_views_do_not_finish_a_campaign_test(make_env, views):
    e = make_env(YT)
    flat_campaign(e.conn)
    at = NOW - timedelta(days=8)
    for _ in range(5):
        _add_published_post(e.conn, "a", posted_at=at, views=1500)
    _add_published_post(e.conn, "a", posted_at=at, views=views)
    refresh(e)
    assert (score(e)["measured"], score(e)["state"]) == (5, "test")


def test_case_in_post_platform_and_bad_metric_time_preserve_same_observation(make_env):
    def world(name, platform, stamp):
        e = make_env(YT, name)
        _save_camp(e.conn, _camp("a", platforms=["youtube"], ends_at=None))
        _, pid = _add_published_post(
            e.conn, "a", platform=platform, posted_at=NOW - timedelta(hours=16), views=2000,
        )
        e.conn.execute("UPDATE metrics SET ts=? WHERE post_id=?", (stamp, pid))
        refresh(e)
        return score(e)

    # At 16h YouTube is over 60% mature but Instagram is not. A malformed
    # or missing read timestamp falls back to the current clock.
    reference = world("canonical", "youtube", iso(NOW))
    assert reference["measured"] == 1
    assert world("missing", "YOUTUBE", None) == reference
    assert world("invalid", "YouTube", "bad-date") == reference


def test_orphan_clip_can_only_train_when_there_is_a_submission_campaign(make_env):
    e = make_env(YT)
    flat_campaign(e.conn)
    at = NOW - timedelta(days=8)
    orphan, _ = _add_published_post(e.conn, "a", posted_at=at, views=1000000)
    e.conn.execute("DELETE FROM clips WHERE id=?", (orphan,))
    assert refresh(e)["clips"] == 0
    assert score(e)["usd"] == 1.44  # Cold $2 * .9 shown * .8 accepted.
    orphan, _ = _add_published_post(
        e.conn, "a", posted_at=at, views=None, cr_views=1000, cr_status="approved",
    )
    e.conn.execute("DELETE FROM clips WHERE id=?", (orphan,))
    assert refresh(e)["clips"] == 1
    assert (score(e)["measured"], score(e)["made"]) == (1, 1)


def test_decreasing_metrics_do_not_create_a_reading_that_never_happened(make_env):
    def world(name, reads):
        e = make_env(YT, name)
        posted = NOW - timedelta(days=2)
        _save_camp(e.conn, _camp("a", platforms=["youtube"], ends_at=None))
        _, pid = _add_published_post(e.conn, "a", posted_at=posted, views=None)
        for hours, views in reads:
            e.conn.execute(
                "INSERT INTO metrics(post_id, ts, views) VALUES (?,?,?)", (pid, iso(posted + timedelta(hours=hours)), views),
            )
        refresh(e)
        row = score(e)
        return row["usd"], row["typical_views"], row["measured"]

    # The rules do not pick a policy for a downward platform correction.
    # Either actual read is usable, but the high count was only read at 6h.
    early, late = (6, 8000), (48, 100)
    assert world("both", [early, late]) in (world("early", [early]), world("late", [late]))


@pytest.mark.parametrize(
    "status,paid,accrued,payout_status",
    [("pending", 0, 2, "pending"), ("rejected", 2, 0, "cancelled")],
    ids=["pending-accrual", "rejected-with-stale-paid-dollars"],
)
def test_unpaid_submission_status_does_not_trigger_eighth_win(make_env, status, paid, accrued, payout_status):
    e = make_env(YT)
    flat_campaign(e.conn)
    e.conn.execute("INSERT INTO kv(key, value) VALUES ('profit:profile','wins')")
    at = NOW - timedelta(days=8)
    for _ in range(7):
        _add_published_post(e.conn, "a", posted_at=at, views=10000, paid_usd=1)
    _, next_post = _add_published_post(
        e.conn, "a", posted_at=at, views=10000, cr_status=status, paid_usd=paid, accrued_net_usd=accrued,
    )
    e.conn.execute("UPDATE submissions SET payout_status=? WHERE post_id=?", (payout_status, next_post))
    assert refresh(e)["wins"] == 7


def test_nonnumeric_public_views_do_not_remove_an_independent_campaign_score(make_env):
    e = make_env(YT)
    flat_campaign(e.conn)
    _, pid = _add_published_post(e.conn, "a", posted_at=NOW - timedelta(days=8), views=1000)
    e.conn.execute("UPDATE metrics SET views='unknown' WHERE post_id=?", (pid,))
    assert refresh(e)["clips"] == 0
    assert score(e)["usd"] == 1.44
