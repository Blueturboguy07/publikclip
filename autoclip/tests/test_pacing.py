"""pacing.next_slot: account age bands, daily caps, spacing, challenge handling.

Reading of the contract (see ASSUMPTIONS.md A3 to A8):
  next_slot(conn, cfg, account_id, now) -> datetime | None
  * a datetime is the earliest moment the account may post, never earlier than the
    rule that blocks it; None means "not at all for now". Both count as blocked.
  * "allowed now" means a datetime no later than now + 45 min (human jitter allowed).
  * day index = calendar days since created_at (created at 00:00 UTC, so day N starts
    at the N * 24 h mark). Days 0 to 2 none, 3 to 7 cap 2/day, 8 to 21 cap 3/day,
    hard max 5 whatever accounts.yaml says (5 only with min_daily_cap 5).
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from autoclip.post import pacing
from conftest import CREATED, DEFAULT_ACCOUNTS, at, iso

JITTER = timedelta(minutes=45)


@pytest.fixture
def env(make_env):
    return make_env()


def slot(env, account_id, now):
    from autoclip.post import pacing

    return pacing.next_slot(env.conn, env.cfg, account_id, now)


def assert_blocked_until(s, bound):
    assert s is None or s >= bound, f"expected nothing before {bound}, got {s}"


def assert_blocked_until_with_ceiling(s, bound):
    """Blocked until `bound`, and not pushed absurdly far past it (it is a spacing rule)."""
    assert s is not None, "spacing rules delay the post, they do not cancel it"
    assert bound <= s <= bound + JITTER, f"expected about {bound}, got {s}"


def assert_allowed_now(s, now):
    assert s is not None, "account should be allowed to post"
    assert s <= now + JITTER, f"expected a slot within {JITTER} of {now}, got {s}"


# ------------------------------------------------------------ account age bands
@pytest.mark.parametrize(
    "day, hour, minute",
    [(0, 0, 0), (0, 12, 0), (1, 12, 0), (2, 12, 0), (2, 23, 59)],
)
def test_brand_new_account_cannot_post_on_days_0_to_2(env, day, hour, minute):
    now = at(day, hour, minute)
    assert_blocked_until(slot(env, "ig1", now), at(3, 0))


def test_account_can_start_posting_on_day_3(env):
    now = at(3, 12)
    assert_allowed_now(slot(env, "ig1", now), now)


@pytest.mark.parametrize("day", range(0, 22))
def test_sweep_zero_posts_every_day_of_the_first_three_weeks(env, day):
    now = at(day, 12)
    s = slot(env, "ig1", now)
    if day < 3:
        assert_blocked_until(s, at(3, 0))
    else:
        assert_allowed_now(s, now)


def test_account_age_is_per_account(make_env):
    env = make_env(
        [
            dict(DEFAULT_ACCOUNTS[0]),  # ig1 created 2026-11-01
            {"id": "newbie", "platform": "instagram", "niche": "x", "created_at": iso(at(9))},
        ]
    )
    now = at(10, 12)  # day 10 for ig1, day 1 for newbie
    assert_allowed_now(slot(env, "ig1", now), now)
    assert_blocked_until(slot(env, "newbie", now), at(12, 0))


# ------------------------------------------------------------ YouTube warmup ramp (0..2: 1/day, 3..6: 2/day, 7+: 2..3/day)
@pytest.mark.parametrize("day", [0, 1, 2])
def test_youtube_days_0_to_2_allow_one_post_and_block_second(env, day):
    acct = env.cfg.account("yt1")
    d = at(day, 12).date()
    assert pacing.daily_cap(acct, d, env.conn, env.cfg) == 1
    now = at(day, 12)
    assert_allowed_now(slot(env, "yt1", now), now)
    plan = pacing.day_plan(env.conn, env.cfg, acct, d, at(day, 12).replace(tzinfo=None), [])
    assert plan is not None and len(plan) == 1
    env.seed.post("yt1", at(day, 8), platform="youtube")
    later = at(day, 15)
    assert_blocked_until(slot(env, "yt1", later), at(day + 1, 0))
    assert pacing.plan_allows(env.conn, env.cfg, "yt1", later) is False


def test_youtube_negative_age_before_created_at_is_blocked(env):
    acct = env.cfg.account("yt1")
    before = at(0, 12) - timedelta(days=1)
    assert pacing.daily_cap(acct, before.date(), env.conn, env.cfg) == 0
    assert slot(env, "yt1", before) is None
    assert pacing.day_plan(env.conn, env.cfg, acct, before.date(), before.replace(tzinfo=None), []) is None


def test_youtube_days_0_to_2_still_respect_warmup_until_and_daily_cap_override(make_env):
    yt_warm = dict(next(a for a in DEFAULT_ACCOUNTS if a["id"] == "yt1"))
    yt_warm["warmup_until"] = at(2, 0).date().isoformat()
    env = make_env([yt_warm])
    assert_blocked_until(slot(env, "yt1", at(0, 12)), at(2, 0))
    assert_blocked_until(slot(env, "yt1", at(1, 12)), at(2, 0))
    assert_allowed_now(slot(env, "yt1", at(2, 12)), at(2, 12))

    yt_capped = dict(next(a for a in DEFAULT_ACCOUNTS if a["id"] == "yt1"))
    yt_capped["caps"] = {"daily_cap": 0}
    env0 = make_env([yt_capped])
    assert pacing.daily_cap(env0.cfg.account("yt1"), at(0, 12).date(), env0.conn, env0.cfg) == 0
    assert slot(env0, "yt1", at(0, 12)) is None

    yt_high = dict(next(a for a in DEFAULT_ACCOUNTS if a["id"] == "yt1"))
    yt_high["caps"] = {"daily_cap": 10}
    env_hi = make_env([yt_high])
    acct_hi = env_hi.cfg.account("yt1")
    assert pacing.daily_cap(acct_hi, at(0, 12).date(), env_hi.conn, env_hi.cfg) == 1
    assert pacing.daily_cap(acct_hi, at(3, 12).date(), env_hi.conn, env_hi.cfg) == 2
    assert pacing.daily_cap(acct_hi, at(7, 12).date(), env_hi.conn, env_hi.cfg) == 3


def test_day5_one_post_four_hours_ago_still_allows_another(env):
    now = at(5, 14)
    env.seed.post("yt1", at(5, 10), platform="youtube")
    assert_allowed_now(slot(env, "yt1", now), now)


@pytest.mark.parametrize("day", [3, 5, 6])
def test_youtube_days_3_to_6_stop_after_two_posts(env, day):
    env.seed.post("yt1", at(day, 6), platform="youtube")
    env.seed.post("yt1", at(day, 10), platform="youtube")
    now = at(day, 15)
    assert_blocked_until(slot(env, "yt1", now), at(day + 1, 0))


def test_youtube_days_3_to_6_plan_draws_1_or_2_and_day_7_draws_2_or_3(env):
    seen_warmup: set[int] = set()
    seen_day7: set[int] = set()
    acct = env.cfg.account("yt1")
    for _ in range(40):
        env.conn.execute("DELETE FROM kv")
        env.conn.commit()
        p6 = pacing.day_plan(env.conn, env.cfg, acct, at(6, 10).date(), at(6, 10).replace(tzinfo=None), [])
        assert p6 is not None and len(p6) in (1, 2)
        seen_warmup.add(len(p6))
        p7 = pacing.day_plan(env.conn, env.cfg, acct, at(7, 10).date(), at(7, 10).replace(tzinfo=None), [])
        assert p7 is not None and len(p7) in (2, 3)
        seen_day7.add(len(p7))
    assert seen_warmup == {1, 2}
    assert seen_day7 == {2, 3}


@pytest.mark.parametrize("day, expected_cap", [(0, 1), (1, 1), (2, 1), (3, 2), (6, 2), (7, 3), (8, 3), (15, 3)])
def test_youtube_next_slot_and_plan_allows_agree_at_cap_across_ramp(env, day, expected_cap):
    acct = env.cfg.account("yt1")
    d = at(day, 12).date()
    assert pacing.daily_cap(acct, d, env.conn, env.cfg) == expected_cap
    plan = pacing.day_plan(env.conn, env.cfg, acct, d, at(day, 10).replace(tzinfo=None), [])
    assert plan is not None and 1 <= len(plan) <= expected_cap
    for i in range(expected_cap):
        env.seed.post("yt1", at(day, 4 + i * 4), platform="youtube")
    after_cap = at(day, 20)
    assert slot(env, "yt1", after_cap) is None
    assert pacing.plan_allows(env.conn, env.cfg, "yt1", after_cap) is False


@pytest.mark.parametrize("day", [3, 5, 7])
def test_default_non_ig_non_yt_days_3_to_7_stop_after_two_posts(make_env, day):
    tt = {"id": "tt1", "platform": "tiktok", "niche": "podcasts", "created_at": iso(at(0)), "active_hours": "00:00-23:59"}
    env = make_env([tt])
    assert slot(env, "tt1", at(0, 12)) is None  # default non-YT still has 3 no-post days
    env.seed.post("tt1", at(day, 6), platform="tiktok")
    env.seed.post("tt1", at(day, 10), platform="tiktok")
    now = at(day, 15)
    assert_blocked_until(slot(env, "tt1", now), at(day + 1, 0))


# ------------------------------------------------------------ days 7+ (YouTube): 2 to 3 a day, hard max 5
@pytest.mark.parametrize("day", [7, 8])
def test_day7_and_day8_two_posts_today_still_allows_a_third(env, day):
    env.seed.post("yt1", at(day, 6), platform="youtube")
    env.seed.post("yt1", at(day, 10), platform="youtube")
    now = at(day, 15)
    assert_allowed_now(slot(env, "yt1", now), now)


@pytest.mark.parametrize("day", [7, 8, 10, 21])
def test_days_7_to_21_stop_after_three_posts(env, day):
    for hour in (4, 8, 12):
        env.seed.post("yt1", at(day, hour), platform="youtube")
    now = at(day, 16)
    assert_blocked_until(slot(env, "yt1", now), at(day + 1, 0))


def test_asking_for_more_in_accounts_yaml_does_not_lift_the_age_limit(make_env):
    account = dict(next(a for a in DEFAULT_ACCOUNTS if a["id"] == "yt1"))
    account["caps"] = {"per_day": 10, "max_per_day": 10}
    env = make_env([account])
    for hour, minute in ((2, 0), (5, 30), (9, 0), (12, 30)):
        env.seed.post("yt1", at(10, hour, minute), platform="youtube")
    now = at(10, 17)
    assert_blocked_until(slot(env, "yt1", now), at(11, 0))


# ------------------------------------------------------------ how posts are counted
def test_posts_from_yesterday_do_not_count_against_today(env):
    env.seed.post("ig1", at(4, 8))
    env.seed.post("ig1", at(4, 12))
    now = at(5, 16)
    assert_allowed_now(slot(env, "ig1", now), now)


def test_failed_safe_attempts_do_not_use_up_the_daily_cap(env):
    env.seed.post("ig1", at(5, 4), status="failed_safe")
    env.seed.post("ig1", at(5, 5), status="failed_safe")
    now = at(5, 15)
    assert_allowed_now(slot(env, "ig1", now), now)


def test_other_accounts_posts_do_not_use_up_this_accounts_cap(env):
    env.seed.post("ig2", at(5, 6))
    env.seed.post("ig2", at(5, 10))
    now = at(5, 15)
    assert_allowed_now(slot(env, "ig1", now), now)


# ------------------------------------------------------------ 3 h per account
def _seed_ig_ramp(env, account="ig1"):
    for day in (3, 4, 5, 6):
        env.seed.post(account, at(day, 12))


def test_three_hour_spacing_two_hours_after_last_post(env):
    _seed_ig_ramp(env)
    now = at(10, 14)
    last = now - timedelta(hours=2)
    env.seed.post("ig1", last)
    assert_blocked_until_with_ceiling(slot(env, "ig1", now), last + timedelta(hours=3))


def test_three_hour_spacing_one_minute_short_is_still_blocked(env):
    _seed_ig_ramp(env)
    now = at(10, 14)
    last = now - timedelta(hours=3) + timedelta(minutes=1)
    env.seed.post("ig1", last)
    assert_blocked_until(slot(env, "ig1", now), last + timedelta(hours=3))


@pytest.mark.parametrize("extra_minutes", [0, 1, 90])
def test_three_hour_spacing_is_released_at_exactly_three_hours(env, extra_minutes):
    _seed_ig_ramp(env)
    now = at(10, 14)
    env.seed.post("ig1", now - timedelta(hours=3, minutes=extra_minutes))
    assert_allowed_now(slot(env, "ig1", now), now)


def test_spacing_is_per_account_not_per_platform(env):
    # ig2 posted 2 h ago (more than 15 min, so only the per-account rule could matter).
    now = at(10, 14)
    env.seed.post("ig2", now - timedelta(hours=2))
    assert_allowed_now(slot(env, "ig1", now), now)


# ------------------------------------------------------------ 15 min machine-wide
@pytest.mark.parametrize("minutes_ago", [1, 5, 14])
def test_fifteen_minute_machine_wide_gap_blocks_other_accounts(env, minutes_ago):
    now = at(10, 14)
    other = now - timedelta(minutes=minutes_ago)
    env.seed.post("yt1", other, platform="youtube")
    assert_blocked_until_with_ceiling(slot(env, "ig1", now), other + timedelta(minutes=15))


@pytest.mark.parametrize("minutes_ago", [15, 16, 120])
def test_fifteen_minute_machine_wide_gap_is_released(env, minutes_ago):
    now = at(10, 14)
    env.seed.post("yt1", now - timedelta(minutes=minutes_ago), platform="youtube")
    assert_allowed_now(slot(env, "ig1", now), now)


def test_longest_wait_wins_when_account_and_machine_rules_overlap(env):
    _seed_ig_ramp(env)
    now = at(10, 14)
    own = now - timedelta(hours=1)            # frees at now + 2 h
    other = now - timedelta(minutes=5)         # frees at now + 10 min
    env.seed.post("ig1", own)
    env.seed.post("yt1", other, platform="youtube")
    assert_blocked_until_with_ceiling(slot(env, "ig1", now), own + timedelta(hours=3))


# ------------------------------------------------------------ challenge, block, checkpoint
CHALLENGE_AT = at(5, 6)


@pytest.mark.parametrize("kind", ["challenge", "action_block"])
def test_forty_seven_hours_after_a_challenge_the_account_is_still_stopped(env, kind):
    env.seed.event("ig1", CHALLENGE_AT, kind)
    now = CHALLENGE_AT + timedelta(hours=47)
    assert_blocked_until(slot(env, "ig1", now), CHALLENGE_AT + timedelta(hours=48))


@pytest.mark.parametrize("kind", ["challenge", "action_block"])
def test_forty_nine_hours_after_a_challenge_the_account_may_post_again(env, kind):
    env.seed.event("ig1", CHALLENGE_AT, kind)
    now = CHALLENGE_AT + timedelta(hours=49)
    assert_allowed_now(slot(env, "ig1", now), now)


def test_challenge_stop_is_immediate(env):
    env.seed.event("ig1", CHALLENGE_AT, "challenge")
    now = CHALLENGE_AT + timedelta(minutes=1)
    assert_blocked_until(slot(env, "ig1", now), CHALLENGE_AT + timedelta(hours=48))


def test_challenge_on_one_account_does_not_stop_another(env):
    now = at(10, 14)
    env.seed.event("ig2", now - timedelta(hours=1), "challenge")
    assert_allowed_now(slot(env, "ig1", now), now)


@pytest.mark.parametrize("kind", ["captcha", "login_required"])
def test_captcha_or_login_page_stops_the_account(env, kind):
    ts = at(10, 10)
    env.seed.event("ig1", ts, kind)
    now = ts + timedelta(hours=1)
    assert_blocked_until(slot(env, "ig1", now), now + timedelta(hours=6))


def test_half_volume_after_a_challenge_in_the_first_week_band(env):
    # Resume point is CHALLENGE_AT + 48 h = day 7, 06:00. One post after resuming (non-Instagram half volume).
    env.seed.event("yt1", CHALLENGE_AT, "challenge")
    env.seed.post("yt1", at(7, 7), platform="youtube")
    now = at(7, 13)
    assert_blocked_until(slot(env, "yt1", now), at(8, 0))


def test_same_posts_without_a_challenge_are_allowed_control(env):
    env.seed.post("yt1", at(7, 7), platform="youtube")
    now = at(7, 13)
    assert_allowed_now(slot(env, "yt1", now), now)


def test_half_volume_after_a_challenge_in_the_second_band(env):
    ts = at(8, 6)
    env.seed.event("yt1", ts, "challenge")
    env.seed.post("yt1", at(10, 7), platform="youtube")
    env.seed.post("yt1", at(10, 10), platform="youtube")
    now = at(10, 14)  # 56 h after the challenge: stop is over, half volume applies
    assert_blocked_until(slot(env, "yt1", now), at(11, 0))


def test_two_posts_in_the_second_band_are_fine_without_a_challenge_control(env):
    env.seed.post("yt1", at(10, 7), platform="youtube")
    env.seed.post("yt1", at(10, 10), platform="youtube")
    now = at(10, 14)
    assert_allowed_now(slot(env, "yt1", now), now)


def test_first_post_after_the_stop_is_allowed_at_half_volume(env):
    ts = at(8, 6)
    env.seed.event("yt1", ts, "challenge")
    now = at(10, 14)
    assert_allowed_now(slot(env, "yt1", now), now)
