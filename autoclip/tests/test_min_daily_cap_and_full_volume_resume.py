"""The owner can lift a young YouTube channel to N posts a day, and can end the half volume that a sign-in problem left."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from autoclip import cli, db
from autoclip.config import Account, load
from autoclip.post import pacing

NOW = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
DAY = date(2026, 12, 22)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOCLIP_HOME", str(tmp_path))
    (tmp_path / "accounts.yaml").write_text(
        "settings: {timezone: UTC}\naccounts:\n"
        "  - {id: yt, platform: youtube, handle: h, niche: gaming, created_at: 2026-12-20, profile_dir: profiles/yt,\n"
        "     active_hours: '04:00-22:00', daily_cap: 2, min_gap_minutes: 180, active: true, caps: {min_daily_cap: 2}}\n",
        encoding="utf-8")
    cfg = load()
    return cfg, db.connect(cfg)


def acct(platform="youtube", **caps):
    return Account(id="yt", platform=platform, handle="h", profile_dir="p", niche="gaming", created_at=date(2026, 12, 20), caps=caps)


def event(conn, kind, at, detail=""):
    db.record_event(conn, "yt", kind, detail, ts=at)


@pytest.mark.parametrize("caps, cap", [({}, 1), ({"min_daily_cap": 2}, 2), ({"min_daily_cap": 2, "daily_cap": 1}, 1),
                                       ({"min_daily_cap": 99}, pacing.HARD_MAX_PER_DAY), ({"min_daily_cap": "x"}, 1), ({"min_daily_cap": -3}, 1)])
def test_the_young_channel_cap_is_lifted_only_by_the_owner_setting(caps, cap):
    assert pacing.daily_cap(acct(**caps), DAY) == cap


def test_half_volume_still_halves_a_lifted_cap():
    assert pacing.daily_cap(acct(min_daily_cap=2), DAY, half=True) == 1


@pytest.mark.parametrize("kind, cap", [(None, 3), ("login_required", 3), ("challenge", 1), ("captcha", 1), ("action_block", 1)])
def test_instagram_is_lifted_except_in_the_week_after_a_platform_action(env, kind, cap):
    cfg, conn = env
    ig = acct("instagram", min_daily_cap=3, daily_cap=3)
    ig.created_at = date(2026, 11, 1)
    if kind:
        event(conn, kind, NOW - timedelta(days=3))
        event(conn, "resumed", NOW - timedelta(days=2))
    assert pacing.daily_cap(ig, DAY, conn, cfg) == cap
    assert pacing.daily_cap(ig, DAY + timedelta(days=9), conn, cfg) == 3


def test_a_one_post_plan_already_stored_today_grows_and_keeps_the_gap(env):
    cfg, conn = env
    a = cfg.account("yt")
    first = datetime(2026, 12, 22, 9, 32)
    key = f"pacing:plan:yt:{DAY.isoformat()}"
    db.kv_set(conn, key, json.dumps({"n": 1, "slots": [first.isoformat()]}))
    plan = pacing.day_plan(conn, cfg, a, DAY, datetime(2026, 12, 22, 12, 40), [first])
    assert len(plan) == 2 and plan[0] == first
    assert plan[1] - first >= timedelta(minutes=180)
    assert pacing.day_plan(conn, cfg, a, DAY, datetime(2026, 12, 22, 13, 0), [first]) == plan


def test_a_stored_plan_is_kept_at_the_end_of_the_window(env):
    cfg, conn = env
    first = datetime(2026, 12, 22, 9, 32)
    db.kv_set(conn, f"pacing:plan:yt:{DAY.isoformat()}", json.dumps({"n": 1, "slots": [first.isoformat()]}))
    assert pacing.day_plan(conn, cfg, cfg.account("yt"), DAY, datetime(2026, 12, 22, 21, 30), [first]) == [first]


def test_every_new_plan_has_two_posts(env):
    cfg, conn = env
    for i in range(30):
        d = DAY + timedelta(days=i % 4)
        conn.execute("DELETE FROM kv")
        assert len(pacing.day_plan(conn, cfg, cfg.account("yt"), d, datetime(d.year, d.month, d.day, 4, 0), [])) == 2


def test_full_volume_resume_ends_the_stop_and_the_half_volume_of_a_login_problem(env):
    cfg, conn = env
    event(conn, "login_required", NOW - timedelta(hours=3))
    event(conn, "resumed", NOW - timedelta(hours=2))
    assert db.block_windows(conn, "yt")[1] == NOW - timedelta(hours=2) + timedelta(days=7)
    assert cli.main(["resume-account", "yt", "--full-volume"]) == 0
    stop, half = db.block_windows(conn, "yt")
    assert half is None and stop <= NOW - timedelta(hours=2)


@pytest.mark.parametrize("kind", ["challenge", "captcha", "action_block"])
def test_full_volume_resume_never_ends_a_platform_action(env, kind):
    _cfg, conn = env
    t = NOW - timedelta(hours=5)
    event(conn, kind, t)
    event(conn, "login_required", NOW - timedelta(hours=1))
    event(conn, "resumed", NOW, db.FULL_VOLUME_RESUME + " x")
    stop, half = db.block_windows(conn, "yt")
    assert stop == t + timedelta(hours=48) and half == stop + timedelta(days=7)


def test_a_challenge_the_owner_cleared_keeps_its_half_volume(env):
    _cfg, conn = env
    event(conn, "challenge", NOW - timedelta(hours=9))
    event(conn, "resumed", NOW - timedelta(hours=8))
    event(conn, "login_required", NOW - timedelta(hours=2))
    event(conn, "resumed", NOW, db.FULL_VOLUME_RESUME + " x")
    stop, half = db.block_windows(conn, "yt")
    assert stop <= NOW and half == NOW - timedelta(hours=8) + timedelta(days=7)


def test_a_plain_resume_and_a_later_login_problem_work_as_before(env):
    _cfg, conn = env
    event(conn, "login_required", NOW - timedelta(hours=3))
    event(conn, "resumed", NOW - timedelta(hours=2), db.FULL_VOLUME_RESUME + " x")
    event(conn, "login_required", NOW - timedelta(hours=1))
    stop, half = db.block_windows(conn, "yt")
    assert stop == NOW + timedelta(hours=47) and half == stop + timedelta(days=7)
    event(conn, "resumed", NOW)
    assert db.block_windows(conn, "yt") == (NOW, NOW + timedelta(days=7))


def test_a_later_sign_in_problem_does_not_restart_the_week_after_an_old_challenge(env):
    cfg, conn = env
    ig = acct("instagram", min_daily_cap=3, daily_cap=3)
    ig.created_at = date(2026, 11, 1)
    event(conn, "challenge", NOW - timedelta(days=14))
    event(conn, "resumed", NOW - timedelta(days=10))  # its careful week ended three days ago
    event(conn, "login_required", NOW - timedelta(days=3))
    event(conn, "resumed", NOW - timedelta(days=2))
    assert db.hard_half_until(conn, ig.id) == NOW - timedelta(days=3)
    assert pacing.daily_cap(ig, DAY, conn, cfg) == 3
