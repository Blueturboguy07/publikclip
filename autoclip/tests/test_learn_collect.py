"""learn.collect: which posts become observations and what each one records (SELF_IMPROVE.md 3.3, 3.12; AC 5).

Posts are built like the real thing: published rows with a marketplace submission, public view counts or a
recorded payout, and account block events. `now` is the fixed NOW from selfimprovekit, never the wall clock.
"""
from __future__ import annotations

import importlib
from datetime import timedelta

import pytest

from selfimprovekit import NOW, History, foreign_snapshot


@pytest.fixture
def learn():
    return importlib.import_module("autoclip.learn")


@pytest.fixture
def env(make_env):
    return make_env()


@pytest.fixture
def h(env):
    hist = History(env)
    hist.campaign("cr-1", cpm=3.0, min_views=1000)
    return hist


def obs(env, post_id):
    r = env.conn.execute("SELECT * FROM learn_obs WHERE post_id=?", (post_id,)).fetchone()
    return dict(r) if r else None


def n_obs(env):
    return env.conn.execute("SELECT COUNT(*) n FROM learn_obs").fetchone()["n"]


# ---------------------------------------------------------------------------------------------------------
# eligibility
# ---------------------------------------------------------------------------------------------------------
def test_a_settled_post_with_views_becomes_one_observation(env, h, learn):
    pid = h.post("cr-1", age_h=96, views=4200, duration=31.0, caption="beast", hook="bold_claim")
    assert learn.collect(env.conn, env.cfg, NOW) == 1
    o = obs(env, pid)
    assert o["post_id"] == pid and o["platform"] == "youtube" and o["account_id"] == "yt1"
    assert o["campaign_id"] == "cr-1" and o["campaign_group"] == "contentrewards:cpm"
    assert o["length_bucket"] == "25-45" and o["caption_preset"] == "beast" and o["hook_archetype"] == "bold_claim"
    assert o["blocked_after"] == 0 and o["final"] == 0
    # 4200 views at $3 CPM less the 10% fee: 4.2 * 3.0 * 0.9 = 11.34 dollars, capped reward 1.0 at the $5 reference
    assert o["value_usd"] == pytest.approx(11.34)
    assert o["reward"] == pytest.approx(1.0)
    assert o["posted_at"] == env.conn.execute("SELECT posted_at FROM posts WHERE id=?", (pid,)).fetchone()["posted_at"]


def test_a_small_view_count_gives_a_proportional_reward(env, h, learn):
    pid = h.post("cr-1", views=1500)  # 1.5 * 3.0 * 0.9 = 4.05 dollars
    learn.collect(env.conn, env.cfg, NOW)
    o = obs(env, pid)
    assert o["value_usd"] == pytest.approx(4.05)
    assert o["reward"] == pytest.approx(4.05 / 5.0)


def test_below_the_campaign_minimum_views_the_value_is_zero(env, h, learn):
    pid = h.post("cr-1", views=800)  # campaign pays from 1000 views
    learn.collect(env.conn, env.cfg, NOW)
    o = obs(env, pid)
    assert o["value_usd"] == 0.0 and o["reward"] == 0.0


def test_the_latest_view_count_is_used_not_the_largest(env, h, learn):
    pid = h.post("cr-1", views=[(24, 5000), (72, 2000)])  # the later snapshot is lower
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid)["value_usd"] == pytest.approx(2.0 * 3.0 * 0.9)


def test_a_post_exactly_72_hours_old_is_settled_but_71_hours_59_is_not(env, h, learn):
    old = h.post("cr-1", age_h=72, views=3000)
    young = h.post("cr-1", age_h=71.98, views=3000)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, old) is not None
    assert obs(env, young) is None


def test_a_settled_post_without_any_view_count_or_payout_is_skipped(env, h, learn):
    pid = h.post("cr-1", age_h=120, views=None)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid) is None


def test_a_view_row_with_a_null_count_is_not_a_view_count(env, h, learn):
    pid = h.post("cr-1", age_h=120, views=None)
    env.conn.execute("INSERT INTO metrics(post_id,ts,views,likes,comments,source) VALUES (?,?,?,?,?,?)",
                     (pid, (NOW - timedelta(hours=10)).isoformat(), None, 3, 1, "public"))
    env.conn.commit()
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid) is None


@pytest.mark.parametrize("sub_status", ["submitted", "approved", "paid", "rejected"])
def test_submissions_that_count_as_evidence(env, h, learn, sub_status):
    pid = h.post("cr-1", views=3000, sub_status=sub_status, paid=2.0 if sub_status == "paid" else None)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid) is not None


@pytest.mark.parametrize("sub_status", ["expired", "unknown", "duplicate"])
def test_system_and_timing_faults_are_not_evidence_even_with_views(env, h, learn, sub_status):
    pid = h.post("cr-1", views=9000, sub_status=sub_status)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid) is None


def test_a_post_without_any_submission_is_excluded(env, h, learn):
    pid = h.post("cr-1", views=9000, sub_status=None)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid) is None


@pytest.mark.parametrize("status", ["failed_safe", "unknown", "lost", "pending"])
def test_only_published_posts_count(env, h, learn, status):
    pid = h.post("cr-1", views=9000, status=status)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid) is None


def test_a_post_with_no_posted_at_is_excluded(env, h, learn):
    pid = h.post("cr-1", views=9000)
    env.conn.execute("UPDATE posts SET posted_at=NULL WHERE id=?", (pid,))
    env.conn.commit()
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid) is None


def test_a_post_whose_clip_row_is_missing_is_excluded(env, h, learn):
    pid = h.post("cr-1", views=9000, clip=False)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid) is None


def test_a_post_whose_campaign_row_is_missing_is_excluded(env, h, learn):
    pid = h.post("cr-1", views=9000)
    env.conn.execute("DELETE FROM campaigns WHERE id='cr-1'")
    env.conn.commit()
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid) is None


# ---------------------------------------------------------------------------------------------------------
# value: money paid beats an estimate; rejected is zero
# ---------------------------------------------------------------------------------------------------------
def test_money_paid_wins_over_a_higher_views_estimate(env, h, learn):
    pid = h.post("cr-1", views=50_000, sub_status="paid", paid=1.75)  # the views alone would estimate far more
    learn.collect(env.conn, env.cfg, NOW)
    o = obs(env, pid)
    assert o["value_usd"] == pytest.approx(1.75)
    assert o["reward"] == pytest.approx(0.35)


def test_a_recorded_payout_settles_a_post_that_has_no_views_at_all(env, h, learn):
    pid = h.post("cr-1", age_h=100, views=None, sub_status="paid", paid=2.5)
    learn.collect(env.conn, env.cfg, NOW)
    o = obs(env, pid)
    assert o is not None and o["value_usd"] == pytest.approx(2.5)


def test_a_rejected_submission_with_nothing_paid_is_zero_value_evidence_against_the_choice(env, h, learn):
    pid = h.post("cr-1", views=80_000, sub_status="rejected")  # lots of views, but the marketplace refused it
    learn.collect(env.conn, env.cfg, NOW)
    o = obs(env, pid)
    assert o is not None and o["value_usd"] == 0.0 and o["reward"] == 0.0


# ---------------------------------------------------------------------------------------------------------
# AC 5: block inside 24 h after the post
# ---------------------------------------------------------------------------------------------------------
def test_a_block_12_hours_after_the_post_zeroes_the_reward(env, h, learn):
    pid = h.post("cr-1", age_h=100, views=6000)
    h.event("yt1", NOW - timedelta(hours=100) + timedelta(hours=12), "action_block")
    learn.collect(env.conn, env.cfg, NOW)
    o = obs(env, pid)
    assert o["blocked_after"] == 1 and o["reward"] == 0.0
    assert o["value_usd"] == pytest.approx(6.0 * 3.0 * 0.9)  # the dollars stay, only the reward is zeroed


def test_a_block_30_hours_after_the_post_is_not_attributed_to_it(env, h, learn):
    pid = h.post("cr-1", age_h=100, views=6000)
    h.event("yt1", NOW - timedelta(hours=100) + timedelta(hours=30), "action_block")
    learn.collect(env.conn, env.cfg, NOW)
    o = obs(env, pid)
    assert o["blocked_after"] == 0 and o["reward"] == pytest.approx(1.0)


def test_the_block_window_is_open_at_the_start_and_closed_at_24_hours(env, h, learn):
    at_post = h.post("cr-1", age_h=100, views=6000, account="ig1", platform="instagram")
    at_24h = h.post("cr-1", age_h=100, views=6000, account="ig2", platform="instagram")
    h.event("ig1", NOW - timedelta(hours=100), "challenge")                               # exactly at posted_at
    h.event("ig2", NOW - timedelta(hours=100) + timedelta(hours=24), "challenge")         # exactly posted_at + 24 h
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, at_post)["blocked_after"] == 0, "(posted_at, posted_at + 24 h] excludes the start"
    assert obs(env, at_24h)["blocked_after"] == 1, "(posted_at, posted_at + 24 h] includes the end"


@pytest.mark.parametrize("kind", ["challenge", "captcha", "login_required", "action_block"])
def test_every_blocking_event_kind_counts(env, h, learn, kind):
    pid = h.post("cr-1", age_h=100, views=6000)
    h.event("yt1", NOW - timedelta(hours=95), kind)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid)["blocked_after"] == 1


@pytest.mark.parametrize("kind", ["resumed", "niche_change", "note"])
def test_other_account_events_are_not_blocks(env, h, learn, kind):
    pid = h.post("cr-1", age_h=100, views=6000)
    h.event("yt1", NOW - timedelta(hours=95), kind)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid)["blocked_after"] == 0


def test_a_block_on_another_account_does_not_taint_the_post(env, h, learn):
    pid = h.post("cr-1", age_h=100, views=6000, account="yt1")
    h.event("ig1", NOW - timedelta(hours=95), "action_block")
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid)["blocked_after"] == 0


def test_two_blocks_inside_the_window_are_still_one_blocked_post(env, h, learn):
    pid = h.post("cr-1", age_h=100, views=6000)
    h.event("yt1", NOW - timedelta(hours=95), "captcha")
    h.event("yt1", NOW - timedelta(hours=90), "action_block")
    learn.collect(env.conn, env.cfg, NOW)
    o = obs(env, pid)
    assert o["blocked_after"] == 1 and o["reward"] == 0.0


# ---------------------------------------------------------------------------------------------------------
# attributes
# ---------------------------------------------------------------------------------------------------------
def test_the_hook_comes_from_the_clip_record_first(env, h, learn):
    pid = h.post("cr-1", views=3000, hook="visual_shock")
    h.write_evidence(pid, {"hook": {"archetype": "bold_claim"}, "variety": {"hook_archetype": "curiosity_gap"}})
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid)["hook_archetype"] == "visual_shock"


def test_the_hook_falls_back_to_the_evidence_file_then_to_its_variety_key(env, h, learn):
    a = h.post("cr-1", views=3000)
    b = h.post("cr-1", views=3000)
    h.write_evidence(a, {"hook": {"archetype": "bold_claim"}, "variety": {"hook_archetype": "curiosity_gap"}})
    h.write_evidence(b, {"variety": {"hook_archetype": "relatable_pain"}})
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, a)["hook_archetype"] == "bold_claim"
    assert obs(env, b)["hook_archetype"] == "relatable_pain"


def test_an_unknown_hook_is_null_and_the_post_still_counts_for_the_other_dimensions(env, h, learn):
    pid = h.post("cr-1", views=3000, hook=None, caption="minimal")
    learn.collect(env.conn, env.cfg, NOW)
    o = obs(env, pid)
    assert o["hook_archetype"] is None
    assert o["caption_preset"] == "minimal" and o["length_bucket"] == "25-45"


@pytest.mark.parametrize("duration, bucket", [(18.0, "15-25"), (24.9, "15-25"), (25.0, "25-45"), (46.0, "45-75")])
def test_the_length_bucket_comes_from_the_clip_duration(env, h, learn, duration, bucket):
    pid = h.post("cr-1", views=3000, duration=duration)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid)["length_bucket"] == bucket


def test_the_campaign_group_uses_the_source_and_the_payout_type(env, h, learn):
    h.campaign("vy-1", source="vyro", payout_type="flat", cpm=2.0, min_views=0)
    pid = h.post("vy-1", views=3000)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid)["campaign_group"] == "vyro:flat"


@pytest.mark.parametrize("hour, block", [(3, "night"), (9, "morning"), (14, "afternoon"), (19, "evening"), (22, "night")])
def test_the_hour_block_is_the_posting_hour_in_the_pacing_zone(env, h, learn, hour, block):
    when = (NOW - timedelta(days=5)).replace(hour=hour, minute=20)
    pid = h.post("cr-1", posted_at=when, views=3000)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid)["hour_block"] == block


def test_the_hour_block_follows_the_configured_pacing_time_zone(env, h, learn):
    env.cfg.settings = {**(env.cfg.settings or {}), "timezone": "America/Los_Angeles"}
    when = (NOW - timedelta(days=5)).replace(hour=3, minute=0)  # 03:00 UTC is 19:00 the evening before in Los Angeles
    pid = h.post("cr-1", posted_at=when, views=3000)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid)["hour_block"] == "evening"


# ---------------------------------------------------------------------------------------------------------
# final rows, refresh, removal, clock
# ---------------------------------------------------------------------------------------------------------
def test_a_post_older_than_14_days_is_final_and_a_paid_one_is_final_at_any_age(env, h, learn):
    old = h.post("cr-1", age_h=15 * 24, views=3000)
    paid = h.post("cr-1", age_h=100, views=3000, sub_status="paid", paid=1.0)
    young = h.post("cr-1", age_h=100, views=3000)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, old)["final"] == 1
    assert obs(env, paid)["final"] == 1
    assert obs(env, young)["final"] == 0


def test_a_non_final_row_is_recomputed_when_views_grow(env, h, learn):
    pid = h.post("cr-1", age_h=100, views=1500)
    learn.collect(env.conn, env.cfg, NOW)
    first = obs(env, pid)["value_usd"]
    env.conn.execute("INSERT INTO metrics(post_id,ts,views,likes,comments,source) VALUES (?,?,?,?,?,?)",
                     (pid, (NOW - timedelta(hours=1)).isoformat(), 3000, 0, 0, "public"))
    env.conn.commit()
    assert learn.collect(env.conn, env.cfg, NOW) >= 1
    assert obs(env, pid)["value_usd"] == pytest.approx(3.0 * 3.0 * 0.9)
    assert obs(env, pid)["value_usd"] > first


def test_a_final_row_is_never_recomputed(env, h, learn):
    pid = h.post("cr-1", age_h=15 * 24, views=1500)
    learn.collect(env.conn, env.cfg, NOW)
    before = obs(env, pid)
    env.conn.execute("INSERT INTO metrics(post_id,ts,views,likes,comments,source) VALUES (?,?,?,?,?,?)",
                     (pid, (NOW - timedelta(hours=1)).isoformat(), 90000, 0, 0, "public"))
    env.conn.commit()
    learn.collect(env.conn, env.cfg, NOW + timedelta(hours=6))
    after = obs(env, pid)
    assert after["value_usd"] == before["value_usd"] and after["reward"] == before["reward"]


def test_a_post_that_stops_being_eligible_loses_its_row(env, h, learn):
    pid = h.post("cr-1", age_h=100, views=3000)
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid) is not None
    env.conn.execute("UPDATE submissions SET status='expired' WHERE post_id=?", (pid,))
    env.conn.commit()
    learn.collect(env.conn, env.cfg, NOW)
    assert obs(env, pid) is None


def test_a_clock_that_runs_backwards_leaves_the_post_unsettled_and_does_not_crash(env, h, learn):
    pid = h.post("cr-1", age_h=100, views=3000)
    early = NOW - timedelta(days=30)  # earlier than the post's posted_at
    learn.collect(env.conn, env.cfg, early)
    assert obs(env, pid) is None


def test_collect_returns_the_number_of_rows_it_inserted(env, h, learn):
    for i in range(4):
        h.post("cr-1", age_h=100 + i, views=3000)
    h.post("cr-1", age_h=10, views=3000)  # too young
    assert learn.collect(env.conn, env.cfg, NOW) == 4
    assert n_obs(env) == 4


def test_collect_writes_only_learn_tables(env, h, learn):
    for i in range(6):
        h.post("cr-1", age_h=100 + i, views=3000 + 100 * i, hook="bold_claim")
    h.event("yt1", NOW - timedelta(hours=96), "action_block")
    before = foreign_snapshot(env.conn)
    learn.collect(env.conn, env.cfg, NOW)
    assert foreign_snapshot(env.conn) == before
