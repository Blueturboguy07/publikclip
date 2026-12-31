"""PR3 through PR8, PR12 and AD29 through stored scores and live clip counts."""

from dataclasses import replace
from datetime import timedelta

import pytest

from autoclip import appdata, profit
from autoclip.config import iso

from test_profit_data_posts import YT, flat_campaign, refresh, score
from test_profit_hooks import _insert_score
from test_profit_store import NOW, _add_clip, _camp, _save_camp


def test_stored_profile_value_controls_order_and_ad29_rounds_fields(make_env):
    e = make_env(YT)
    flat_campaign(e.conn, "hyped", status="open")
    flat_campaign(e.conn, "stable", status="open")
    _insert_score(e.conn, "hyped", usd=9.99, value=1.9, updated_at=NOW)
    _insert_score(e.conn, "stable", usd=2.34567, value=2.0, updated_at=NOW)
    e.conn.execute(
        "UPDATE profit_scores SET platform='instagram',account_id='ig-special',"
        "profile='steady',p_paid=0.873456,typical_views=794.9,need=12.01,paid_usd=2.6854 WHERE campaign_id='stable'"
    )
    e.conn.commit()
    assert profit.order(e.conn, e.cfg, ["hyped", "stable"], NOW) == ["stable", "hyped"]
    assert score(e, "stable") == {
        "campaign_id": "stable", "rank": 1, "state": "test", "platform": "instagram",
        "account_id": "ig-special", "usd": 2.3457, "p_paid": 0.8735, "typical_views": 794,
        "need": 13, "measured": 0, "made": 0, "reason": "Next to test: about $2.35 per clip expected.",
        "profile": "steady", "updated_at": iso(NOW),
    }
    preview = appdata.preview(e.cfg.db_path, e.home, now=NOW)
    assert {c["id"]: c["profit"] for c in preview["campaigns"]}["stable"] == {
        "rank": 1, "state": "test", "platform": "instagram", "usd_per_clip": 2.35,
        "p_paid": 0.8735, "typical_views": 794, "need": 13, "measured": 0, "made": 0,
        "reason": "Next to test: about $2.35 per clip expected.",
    }


def test_order_only_uses_candidate_rows_for_the_keep_bar(make_env):
    e = make_env(YT)
    for cid, val, measured in (("keeper", 6, 6), ("test", 4, 0), ("outside", 9, 0)):
        flat_campaign(e.conn, cid)
        _insert_score(e.conn, cid, usd=val, measured=measured, updated_at=NOW)
    # Within this selection $6 > $4. The $9 campaign changes the state only
    # in the larger selection.
    assert profit.order(e.conn, e.cfg, ["test", "gap-z", "keeper", "gap-a"], NOW) == [
        "keeper", "test", "gap-z", "gap-a",
    ]
    assert profit.order(e.conn, e.cfg, ["test", "outside", "keeper"], NOW) == ["outside", "test", "keeper"]
    assert score(e, "keeper")["state"] == "drop"


def test_ranking_reads_fresh_clip_creation_times_and_day_boundary(make_env):
    e = make_env(YT)
    for cid, val, measured in (("keeper", 9, 6), ("test", 3, 0)):
        flat_campaign(e.conn, cid)
        _insert_score(e.conn, cid, usd=val, measured=measured, updated_at=NOW)
    boundary = NOW - timedelta(days=1)
    kid = _add_clip(e.conn, "keeper", status="posting", created_at=boundary)
    _add_clip(e.conn, "test", status="posted", created_at=boundary - timedelta(seconds=1))
    _add_clip(e.conn, "test", status="excluded", created_at=NOW)
    # 1 of 1 in the last day went to keepers, so tests go first.
    assert profit.order(e.conn, e.cfg, ["keeper", "test"], NOW) == ["test", "keeper"]
    e.conn.execute("UPDATE clips SET created_at=? WHERE id=?", (iso(boundary - timedelta(seconds=1)), kid))
    # Both now have 0 in the last day. Keepers win the tie without a new fit.
    assert profit.order(e.conn, e.cfg, ["test", "keeper"], NOW) == ["keeper", "test"]


def test_week_cap_at_thirty_and_day_demotion_change_with_the_clock(make_env):
    e = make_env(YT)
    for cid, val, measured in (("top", 9, 6), ("second", 8, 6), ("test-high", 3, 0), ("test-low", 2, 0)):
        flat_campaign(e.conn, cid)
        _insert_score(e.conn, cid, usd=val, measured=measured, updated_at=NOW)
    for _ in range(30):
        _add_clip(e.conn, "top", created_at=NOW - timedelta(days=7))
    _add_clip(e.conn, "test-high", created_at=NOW - timedelta(days=1))
    # top has 30 in seven days. test-high has 1 today, below half the
    # normal day inferred from 31 clips in seven days (31 / 14).
    candidates = ["test-low", "second", "test-high", "top"]
    assert profit.order(e.conn, e.cfg, candidates, NOW) == ["second", "test-high", "top", "test-low"]
    # One second later all of those boundaries have passed.
    assert profit.order(e.conn, e.cfg, candidates, NOW + timedelta(seconds=1)) == [
        "top", "test-high", "second", "test-low",
    ]
    _add_clip(e.conn, "test-high", created_at=NOW)
    # One of one today goes to the high-valued test, so it goes behind its peer.
    assert profit.order(e.conn, e.cfg, candidates, NOW + timedelta(seconds=1)) == [
        "top", "test-low", "second", "test-high",
    ]


def test_configured_testing_limit_and_eligible_clip_statuses(make_env):
    e = make_env(YT)
    e.cfg = replace(e.cfg, settings={"profit": {"test_clips": 7}})
    flat_campaign(e.conn, "test")
    _insert_score(e.conn, "test", usd=4, measured=6, updated_at=NOW)
    at = NOW - timedelta(days=10)
    for _ in range(18):
        _add_clip(e.conn, "test", status="ready", created_at=at)
    for cid, status in (("test", "posted"), ("test", "posting"), ("test", "excluded"), ("test", "failed"),
                        ("elsewhere", "ready"), ("", "ready"), (None, "ready")):
        _add_clip(e.conn, cid, status=status, created_at=at)
    # 20 made < max(18, 3*7) = 21, so the campaign can still be tested.
    assert (score(e, "test")["state"], score(e, "test")["made"]) == ("test", 20)
    assert "6 of 7 clips measured" in score(e, "test")["reason"]
    _add_clip(e.conn, "test", status="ready", created_at=at)
    assert (score(e, "test")["state"], score(e, "test")["made"]) == ("wait", 21)


def test_readback_uses_measured_as_minimum_made_for_reassigned_clips(make_env):
    e = make_env(YT)
    flat_campaign(e.conn)
    _insert_score(e.conn, "a", usd=4, measured=2, updated_at=NOW)
    # A measurement may be credited to a submission's campaign rather than
    # the clip's original campaign. The credited campaign made at least two.
    assert (score(e)["made"], score(e)["measured"], score(e)["state"]) == (2, 2, "test")
    assert score(e)["reason"] == "Testing: 2 of 6 clips measured, about $4.00 per clip expected."


def test_full_slots_boundary_replaces_old_score_after_next_fit(make_env):
    e = make_env(YT)
    flat_campaign(
        e.conn, score_factors={"inputs": {"payout_type": "perPost", "flat_per_post_usd": 2, "max_submissions_per_user": "2"}},
    )
    flat_campaign(e.conn, "other")
    _add_clip(e.conn, "a", status="ready")
    _add_clip(e.conn, "a", status="excluded")
    refresh(e)
    assert score(e)["made"] == 1
    _add_clip(e.conn, "a", status="posting")
    refresh(e)
    assert profit.order(e.conn, e.cfg, ["a", "other"], NOW) == ["other", "a"]
    assert [r["campaign_id"] for r in profit.scores(e.conn, e.cfg, NOW)] == ["other"]


def test_failed_score_refresh_keeps_entire_previous_batch(make_env):
    e = make_env(YT)
    flat_campaign(e.conn, "a")
    flat_campaign(e.conn, "b")
    refresh(e)
    e.conn.execute(
        "CREATE TRIGGER reject_b BEFORE INSERT ON profit_scores WHEN NEW.campaign_id='b' "
        "BEGIN SELECT RAISE(ABORT, 'test write fault'); END"
    )
    _save_camp(e.conn, _camp("a", platforms=["youtube"], ends_at=iso(NOW)))
    later = NOW + timedelta(minutes=1)
    assert profit.update(e.conn, e.cfg, later)["active"] is False
    assert [(row["campaign_id"], row["usd"], row["updated_at"]) for row in profit.scores(e.conn, e.cfg, later)] == [
        ("a", 1.44, iso(NOW)), ("b", 1.44, iso(NOW)),
    ]


@pytest.mark.parametrize("stale", ["a", "b"])
def test_mixed_age_scores_never_expose_a_stale_campaign_in_ad29(make_env, stale):
    e = make_env(YT)
    for cid in ("a", "b"):
        flat_campaign(e.conn, cid, status="open")
        _insert_score(e.conn, cid, usd=4, updated_at=NOW - timedelta(hours=49) if cid == stale else NOW)
    preview = appdata.preview(e.cfg.db_path, e.home, now=NOW)
    by_id = {c["id"]: c["profit"] for c in preview["campaigns"]}
    assert by_id[stale] is None
    fresh = "a" if stale == "b" else "b"
    assert by_id[fresh] is not None and by_id[fresh]["usd_per_clip"] == 4


def test_score_freshness_parses_explicit_offset_at_48_hours(make_env):
    e = make_env(YT)
    flat_campaign(e.conn)
    _insert_score(e.conn, "a", usd=4, updated_at=NOW)
    # 04:00 at UTC-08:00 is exactly noon UTC, 48h before NOW.
    e.conn.execute("UPDATE profit_scores SET updated_at='2026-12-25T04:00:00-08:00'")
    assert profit.order(e.conn, e.cfg, ["missing", "a"], NOW) == ["a", "missing"]
    assert score(e)["usd"] == 4
    assert profit.order(e.conn, e.cfg, ["missing", "a"], NOW + timedelta(seconds=1)) is None


def test_campaign_status_column_controls_joined_scope_and_removes_done_scores(make_env):
    e = make_env(YT)
    flat_campaign(e.conn, "tested", status="open")
    flat_campaign(e.conn, "high", status="open")
    _insert_score(e.conn, "tested", usd=4, measured=6, updated_at=NOW)
    _insert_score(e.conn, "high", usd=9, updated_at=NOW)
    assert score(e, "tested")["state"] == "drop"  # $4 fails the unjoined $9 bar.
    e.conn.execute("UPDATE campaigns SET status='joined' WHERE id='tested'")
    assert score(e, "tested")["state"] == "keep"  # The joined group has no test bar.
    assert score(e, "tested")["rank"] == 1
    e.conn.execute("UPDATE campaigns SET status='done' WHERE id='high'")
    refresh(e)
    assert [r["campaign_id"] for r in profit.scores(e.conn, e.cfg, NOW)] == ["tested"]


def test_future_clip_does_not_change_the_recent_keeper_share(make_env):
    e = make_env(YT)
    for cid, usd, measured in (("keeper", 9, 6), ("test", 3, 0)):
        flat_campaign(e.conn, cid)
        _insert_score(e.conn, cid, usd=usd, measured=measured, updated_at=NOW)
    _add_clip(e.conn, "keeper", created_at=NOW + timedelta(seconds=1))
    # Zero clips were created in the preceding 24h, so keepers win the tie.
    assert profit.order(e.conn, e.cfg, ["test", "keeper"], NOW) == ["keeper", "test"]


def test_permutation_preserves_multiplicity_of_scored_campaign_ids(make_env):
    e = make_env(YT)
    flat_campaign(e.conn)
    refresh(e)
    assert profit.order(e.conn, e.cfg, ["missing", "a", "a"], NOW) == ["a", "a", "missing"]
