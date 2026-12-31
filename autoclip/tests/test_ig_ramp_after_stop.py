"""Instagram single-post ramp restarts when a stop ends by itself (ROUND-SPEC.md).

Written against ROUND-SPEC.md and the public contract (autoclip.post.pacing,
autoclip.config, autoclip.db, account_events, posts, kv pacing:plan:*).
No function bodies in autoclip/src were read. No em dashes are used anywhere.
"""
from __future__ import annotations

from contextlib import contextmanager
import dataclasses
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import random
import tempfile
import types
from zoneinfo import ZoneInfo

from hypothesis import given, settings, strategies as st
import pytest

from autoclip import config, db
from autoclip.post import pacing
from conftest import Env, Seeder
from loopclock import FakeClock

UTC = timezone.utc
JITTER = timedelta(minutes=45)

BLOCKING_KINDS = ("challenge", "captcha", "login_required", "action_block")
ALL_EVENT_KINDS = BLOCKING_KINDS + ("resumed",)
COUNTED_STATUSES = ("published", "unknown", "lost")
NON_COUNTED_STATUSES = ("failed_safe", "failed", "blocked", "posting", "pending", "pending_verify")
ALL_STATUSES = COUNTED_STATUSES + NON_COUNTED_STATUSES

HYP_SETTINGS = settings(derandomize=True, max_examples=40, deadline=None, database=None)


def dt_utc(year: int, month: int, day: int, hour: int = 10, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def build_env(
    tmp_path: Path,
    monkeypatch,
    accounts: list[dict],
    *,
    tz: str | None = None,
    block_hours: float | int | None = None,
    subdir: str = "home",
) -> Env:
    home = tmp_path / subdir
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    monkeypatch.setenv("PUBLIKCLIP_REPO", str(tmp_path / "publikclip"))
    rendered = []
    for a in accounts:
        entry = dict(a)
        entry.setdefault("niche", "podcasts")
        entry.setdefault("active_hours", "00:00-23:00")
        entry.setdefault("profile_dir", str(home / "profiles" / entry["id"]))
        (home / "profiles" / entry["id"]).mkdir(parents=True, exist_ok=True)
        rendered.append(entry)
    payload: dict = {"accounts": rendered}
    cfg_settings: dict = {}
    if tz is not None:
        cfg_settings["timezone"] = tz
    if block_hours is not None:
        cfg_settings["block_hours"] = block_hours
    if cfg_settings:
        payload["settings"] = cfg_settings
    (home / "accounts.yaml").write_text(json.dumps(payload, indent=2))
    cfg = config.load()
    conn = db.connect(cfg)
    return Env(home=home, cfg=cfg, conn=conn, seed=Seeder(conn))


def acct_of(cfg, account_id: str):
    return next(a for a in cfg.accounts if a.id == account_id)


def local_day_of(cfg, when: datetime) -> date:
    tz = pacing.zone(cfg)
    return (when.astimezone(tz) if tz is not None else when).date()


def cap_on(env: Env, account_id: str, d: date, *, half: bool = False) -> int:
    return pacing.daily_cap(acct_of(env.cfg, account_id), d, env.conn, env.cfg, half=half)


def read_plan(env: Env, account_id: str, d: date) -> dict | None:
    rows = env.rows("SELECT value FROM kv WHERE key=?", (f"pacing:plan:{account_id}:{d.isoformat()}",))
    if not rows:
        return None
    return json.loads(rows[0][0])


def plan_count_at(env: Env, account_id: str, clock: FakeClock, when: datetime) -> int:
    """Drive the day's plan at `when` through the public pacing contract and return the planned count (0 if forbidden)."""
    clock.set(when)
    slot = pacing.next_slot(env.conn, env.cfg, account_id, when)
    if slot is None:
        return 0
    pacing.plan_allows(env.conn, env.cfg, account_id, when)
    plan = read_plan(env, account_id, local_day_of(env.cfg, when))
    if plan is None:
        return 0
    assert len(plan["slots"]) == plan["n"], f"plan slot count mismatch: {plan}"
    return int(plan["n"])


def assert_allowed_now(s: datetime | None, now: datetime) -> None:
    assert s is not None, f"expected account to be allowed near {now}, got None"
    assert s <= now + JITTER, f"expected slot within {JITTER} of {now}, got {s}"


def assert_blocked_until(s: datetime | None, bound: datetime) -> None:
    assert s is None or s >= bound, f"expected blocked until at least {bound}, got {s}"


def default_ig(
    *,
    account_id: str = "ig1",
    created_at: str = "2026-11-01",
    daily_cap: int | None = None,
    warmup_until: str | None = None,
    active: bool = True,
    active_hours: str = "00:00-23:00",
) -> dict:
    d: dict = {
        "id": account_id,
        "platform": "instagram",
        "created_at": created_at,
        "active": active,
        "active_hours": active_hours,
    }
    if daily_cap is not None:
        d["daily_cap"] = daily_cap
    if warmup_until is not None:
        d["warmup_until"] = warmup_until
    return d


def default_non_ig(
    *,
    account_id: str = "yt1",
    platform: str = "youtube",
    created_at: str = "2026-11-01",
    daily_cap: int | None = None,
    warmup_until: str | None = None,
    active: bool = True,
    active_hours: str = "00:00-23:00",
) -> dict:
    d: dict = {
        "id": account_id,
        "platform": platform,
        "created_at": created_at,
        "active": active,
        "active_hours": active_hours,
    }
    if daily_cap is not None:
        d["daily_cap"] = daily_cap
    if warmup_until is not None:
        d["warmup_until"] = warmup_until
    return d


def seed_five_posting_days(env: Env, account_id: str = "ig1", *, platform: str = "instagram") -> None:
    for day in (15, 16, 17, 18, 19):
        env.seed.post(account_id, dt_utc(2026, 12, day, 12), platform=platform)


# ===========================================================================
# Expected 1: 5 posting days, challenge at 12-20 20:00Z, no resumed, block_hours 48:
# stop ends 12-22 20:00Z; first 4 posting days at or after that are 1/day, then 2.
# ===========================================================================
def test_expected1_unresumed_challenge_restarts_ramp_from_stop_end_evening(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 20, 10)).install(monkeypatch)
    seed_five_posting_days(env)

    # Before the challenge on 12-20, account has 5 posting days -> steady cap 2.
    assert cap_on(env, "ig1", date(2026, 12, 20)) == 2

    # Challenge at 12-20 20:00Z with no resumed event; default block_hours is 48 -> stop ends 12-22 20:00Z.
    assert env.cfg.block_hours == 48
    env.seed.event("ig1", dt_utc(2026, 12, 20, 20), "challenge", "checkpoint")

    stop_end, _ = pacing.block_state(env.conn, env.cfg, "ig1")
    assert _as_utc(stop_end) == dt_utc(2026, 12, 22, 20)
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 22, 19, 59)),
        dt_utc(2026, 12, 22, 20),
    )

    # 12-22 evening (after 20:00Z): posting day 1 of 4 -> cap 1, day_plan len 1, plan count 1.
    assert cap_on(env, "ig1", date(2026, 12, 22)) == 1
    direct_slots = pacing.day_plan(
        env.conn, env.cfg, acct_of(env.cfg, "ig1"), date(2026, 12, 22), datetime(2026, 12, 22, 20, 30), []
    )
    assert direct_slots is not None and len(direct_slots) == 1
    env.conn.execute("DELETE FROM kv")
    env.conn.commit()
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 22, 20, 30)) == 1
    assert_allowed_now(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 22, 20, 30)),
        dt_utc(2026, 12, 22, 20, 30),
    )
    env.seed.post("ig1", dt_utc(2026, 12, 22, 20, 35))

    # 12-23, 12-24, 12-25: posting days 2, 3, 4 at or after 12-22 20:00Z -> each is cap 1, plan count 1.
    for day in (23, 24, 25):
        assert cap_on(env, "ig1", date(2026, 12, day)) == 1, f"expected cap 1 on 12-{day}"
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, day, 10)) == 1, f"expected plan 1 on 12-{day}"
        env.seed.post("ig1", dt_utc(2026, 12, day, 10, 5))
        clock.set(dt_utc(2026, 12, day, 15))
        assert_blocked_until(
            pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, day, 15)),
            dt_utc(2026, 12, day + 1, 0),
        )

    # 12-26: 4 posting days completed (12-22, 12-23, 12-24, 12-25) -> cap 2 and plan count 2.
    assert cap_on(env, "ig1", date(2026, 12, 26)) == 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 26, 10)) == 2
    env.seed.post("ig1", dt_utc(2026, 12, 26, 10, 5))
    clock.set(dt_utc(2026, 12, 26, 14))
    assert_allowed_now(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 26, 14)),
        dt_utc(2026, 12, 26, 14),
    )
    env.seed.post("ig1", dt_utc(2026, 12, 26, 14, 5))
    clock.set(dt_utc(2026, 12, 26, 18))
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 26, 18)),
        dt_utc(2026, 12, 27, 0),
    )


def test_expected1_unresumed_challenge_counts_posting_days_not_calendar_days(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 23, 10)).install(monkeypatch)
    seed_five_posting_days(env)
    env.seed.event("ig1", dt_utc(2026, 12, 20, 20), "challenge")

    # Silent evening on 12-22, then posts on 12-23, 12-25, 12-27, 12-29 (silent days between).
    for day in range(23, 30):
        assert cap_on(env, "ig1", date(2026, 12, day)) == 1, f"expected cap 1 on 12-{day}"
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, day, 10)) == 1, f"expected plan 1 on 12-{day}"
        if day in (23, 25, 27, 29):
            env.seed.post("ig1", dt_utc(2026, 12, day, 12))

    # 12-30: 4 posting days (12-23, 12-25, 12-27, 12-29) since 12-22 20:00Z -> cap 2.
    assert cap_on(env, "ig1", date(2026, 12, 30)) == 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 30, 10)) == 2


@pytest.mark.parametrize("kind", BLOCKING_KINDS)
def test_expected1_every_blocking_kind_restarts_ramp_on_stop_end_morning(tmp_path, monkeypatch, kind):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 22, 9)).install(monkeypatch)
    seed_five_posting_days(env)
    # Morning block at 12-20 08:00Z -> stop ends 12-22 08:00Z with the whole day open.
    env.seed.event("ig1", dt_utc(2026, 12, 20, 8), kind)

    for day in (22, 23, 24, 25):
        assert cap_on(env, "ig1", date(2026, 12, day)) == 1
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, day, 9)) == 1
        env.seed.post("ig1", dt_utc(2026, 12, day, 9, 5))
        clock.set(dt_utc(2026, 12, day, 14))
        assert_blocked_until(
            pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, day, 14)),
            dt_utc(2026, 12, day + 1, 0),
        )

    assert cap_on(env, "ig1", date(2026, 12, 26)) == 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 26, 9)) == 2


@pytest.mark.parametrize("hours,end_day", [(24, 21), (72, 23)])
def test_expected1_custom_cfg_block_hours_sets_unresumed_ramp_start(tmp_path, monkeypatch, hours, end_day):
    env = build_env(tmp_path, monkeypatch, [default_ig()], block_hours=hours)
    assert env.cfg.block_hours == hours
    clock = FakeClock(dt_utc(2026, 12, end_day, 20, 30)).install(monkeypatch)
    seed_five_posting_days(env)
    env.seed.event("ig1", dt_utc(2026, 12, 20, 20), "challenge")

    stop_end_dt = dt_utc(2026, 12, end_day, 20)
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", stop_end_dt - timedelta(minutes=1)),
        stop_end_dt,
    )

    for offset in range(4):
        d_num = end_day + offset
        when = dt_utc(2026, 12, d_num, 20, 30) if offset == 0 else dt_utc(2026, 12, d_num, 10)
        assert cap_on(env, "ig1", date(2026, 12, d_num)) == 1
        assert plan_count_at(env, "ig1", clock, when) == 1
        env.seed.post("ig1", when + timedelta(minutes=5))

    steady_day = end_day + 4
    assert cap_on(env, "ig1", date(2026, 12, steady_day)) == 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, steady_day, 10)) == 2


def test_expected1_pacing_zone_determines_end_of_day_for_unresumed_stop_end(tmp_path, monkeypatch):
    la = ZoneInfo("America/Los_Angeles")  # UTC-8 in December
    env = build_env(tmp_path, monkeypatch, [default_ig()], tz="America/Los_Angeles")
    clock = FakeClock(datetime(2026, 12, 22, 20, 30, tzinfo=la).astimezone(UTC)).install(monkeypatch)
    for day in (15, 16, 17, 18, 19):
        env.seed.post("ig1", datetime(2026, 12, day, 12, 0, tzinfo=la).astimezone(UTC))

    # Challenge at 12-20 20:00 PST (12-21 04:00Z); 48h stop ends 12-22 20:00 PST (12-23 04:00Z).
    # In America/Los_Angeles, 12-22 20:00 PST lies before end of local day 12-22 (12-23 00:00 PST).
    env.seed.event("ig1", datetime(2026, 12, 20, 20, 0, tzinfo=la).astimezone(UTC), "challenge")

    assert cap_on(env, "ig1", date(2026, 12, 22)) == 1
    assert plan_count_at(
        env, "ig1", clock, datetime(2026, 12, 22, 20, 30, tzinfo=la).astimezone(UTC)
    ) == 1


def test_expected1_non_counted_statuses_and_same_day_posts_after_unresumed_stop(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 28, 10)).install(monkeypatch)
    seed_five_posting_days(env)
    env.seed.event("ig1", dt_utc(2026, 12, 20, 20), "challenge")

    # Non-counted statuses on 6 days after 12-22 20:00Z do not count as posting days.
    for idx, status in enumerate(NON_COUNTED_STATUSES):
        env.seed.post("ig1", dt_utc(2026, 12, 23 + (idx % 4), 9 + idx), status=status)
    assert cap_on(env, "ig1", date(2026, 12, 28)) == 1
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 28, 10)) == 1

    # Two counted posts on 12-28 plus one on 12-29 and one on 12-30 = only 3 distinct posting days.
    env.seed.post("ig1", dt_utc(2026, 12, 28, 11), status="published")
    env.seed.post("ig1", dt_utc(2026, 12, 28, 16), status="unknown")
    env.seed.post("ig1", dt_utc(2026, 12, 29, 12), status="lost")
    env.seed.post("ig1", dt_utc(2026, 12, 30, 12), status="published")
    assert cap_on(env, "ig1", date(2026, 12, 31)) == 1

    # Fourth distinct posting day on 12-31 unlocks cap 2 on 2027-01-01.
    env.seed.post("ig1", dt_utc(2026, 12, 31, 12), status="published")
    assert cap_on(env, "ig1", date(2027, 1, 1)) == 2


def test_expected1_other_accounts_unresumed_stop_does_not_affect_this_account(tmp_path, monkeypatch):
    env = build_env(
        tmp_path,
        monkeypatch,
        [default_ig(account_id="ig1"), default_ig(account_id="ig2")],
    )
    clock = FakeClock(dt_utc(2026, 12, 23, 10)).install(monkeypatch)
    seed_five_posting_days(env, "ig1")
    seed_five_posting_days(env, "ig2")
    env.seed.event("ig2", dt_utc(2026, 12, 20, 20), "challenge")

    assert cap_on(env, "ig1", date(2026, 12, 23)) == 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 23, 10)) == 2
    assert cap_on(env, "ig2", date(2026, 12, 23)) == 1
    assert plan_count_at(env, "ig2", clock, dt_utc(2026, 12, 23, 10)) == 1


# ===========================================================================
# Expected 2: Same account with resumed at 12-21 20:00Z (inside the stop):
# stop end 12-22 20:00Z is ignored once cut short by the resume; posts from
# 12-21 20:00Z on count; 4 posting days at 1, then 2.
# ===========================================================================
def test_expected2_resumed_inside_stop_cuts_short_stop_end_and_counts_posts_from_resume(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 21, 20, 30)).install(monkeypatch)
    seed_five_posting_days(env)
    # Also a post earlier on 12-20 BEFORE the challenge (must not count after resume).
    env.seed.post("ig1", dt_utc(2026, 12, 20, 10))

    env.seed.event("ig1", dt_utc(2026, 12, 20, 20), "challenge")
    env.seed.event("ig1", dt_utc(2026, 12, 21, 20), "resumed", "owner cleared")

    # Immediately postable at 12-21 20:30Z (23.5 h before 12-22 20:00Z would have ended).
    assert cap_on(env, "ig1", date(2026, 12, 21)) == 1
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 21, 20, 30)) == 1
    assert_allowed_now(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 21, 20, 30)),
        dt_utc(2026, 12, 21, 20, 30),
    )
    # Post 1 on 12-21 20:35Z (inside [12-21 20:00Z, 12-22 20:00Z)).
    env.seed.post("ig1", dt_utc(2026, 12, 21, 20, 35))

    # Post 2 on 12-22 10:00Z (also BEFORE the cut-short 12-22 20:00Z stop end!).
    assert cap_on(env, "ig1", date(2026, 12, 22)) == 1
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 22, 10)) == 1
    env.seed.post("ig1", dt_utc(2026, 12, 22, 10, 5))
    clock.set(dt_utc(2026, 12, 22, 21))
    assert_blocked_until(
        pacing.next_slot(env.conn, env.cfg, "ig1", dt_utc(2026, 12, 22, 21)),
        dt_utc(2026, 12, 23, 0),
    )

    # Post 3 on 12-23 and Post 4 on 12-24: still cap 1 on both days.
    for day in (23, 24):
        assert cap_on(env, "ig1", date(2026, 12, day)) == 1
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, day, 10)) == 1
        env.seed.post("ig1", dt_utc(2026, 12, day, 10, 5))

    # 12-25: all 4 posting days (12-21, 12-22, 12-23, 12-24) counted because 12-22 20:00Z was ignored -> 2!
    assert cap_on(env, "ig1", date(2026, 12, 25)) == 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 25, 10)) == 2


def test_expected2_resumed_inside_stop_ignores_stop_end_regardless_of_insert_order(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 25, 10)).install(monkeypatch)
    seed_five_posting_days(env)
    # Insert resumed BEFORE challenge in SQLite row order.
    env.seed.event("ig1", dt_utc(2026, 12, 21, 20), "resumed")
    env.seed.event("ig1", dt_utc(2026, 12, 20, 20), "challenge")

    env.seed.post("ig1", dt_utc(2026, 12, 21, 21))
    env.seed.post("ig1", dt_utc(2026, 12, 22, 10))
    env.seed.post("ig1", dt_utc(2026, 12, 23, 10))
    assert cap_on(env, "ig1", date(2026, 12, 24)) == 1

    env.seed.post("ig1", dt_utc(2026, 12, 24, 10))
    assert cap_on(env, "ig1", date(2026, 12, 25)) == 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 25, 10)) == 2


def test_expected2_overlapping_blocks_cleared_by_single_resume_ignore_both_stop_ends(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 25, 10)).install(monkeypatch)
    seed_five_posting_days(env)
    # Two blocking events in the same stop (12-20 14:00Z and 12-20 20:00Z) cleared once at 12-21 20:00Z.
    env.seed.event("ig1", dt_utc(2026, 12, 20, 14), "challenge")
    env.seed.event("ig1", dt_utc(2026, 12, 20, 20), "action_block")
    env.seed.event("ig1", dt_utc(2026, 12, 21, 20), "resumed")

    # Posts on 12-21 21:00Z and 12-22 10:00Z precede both 12-22 14:00Z and 12-22 20:00Z; both must count.
    env.seed.post("ig1", dt_utc(2026, 12, 21, 21))
    env.seed.post("ig1", dt_utc(2026, 12, 22, 10))
    env.seed.post("ig1", dt_utc(2026, 12, 23, 10))
    env.seed.post("ig1", dt_utc(2026, 12, 24, 10))

    assert cap_on(env, "ig1", date(2026, 12, 25)) == 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 25, 10)) == 2


# ===========================================================================
# Expected 3: A second blocking event during the ramp moves the start point
# to its own stop end (or its resume).
# ===========================================================================
def test_expected3_second_unresumed_block_during_ramp_moves_start_to_second_stop_end(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 28, 10)).install(monkeypatch)
    seed_five_posting_days(env)

    # First stop: 12-20 20:00Z -> ends 12-22 20:00Z.
    env.seed.event("ig1", dt_utc(2026, 12, 20, 20), "challenge")
    # 3 ramp posting days on 12-23, 12-24, 12-25 morning.
    for day in (23, 24, 25):
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))

    # Second blocking event during the ramp at 12-25 20:00Z, no resume -> ends 12-27 20:00Z.
    env.seed.event("ig1", dt_utc(2026, 12, 25, 20), "action_block")

    # All 4 new posting days 12-28..12-31 must be cap 1 (earlier 3 ramp days no longer count).
    for day in (28, 29, 30, 31):
        assert cap_on(env, "ig1", date(2026, 12, day)) == 1, f"expected cap 1 on 12-{day}"
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, day, 10)) == 1, f"expected plan 1 on 12-{day}"
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))

    # 2027-01-01: 4 posting days since 12-27 20:00Z -> cap 2.
    assert cap_on(env, "ig1", date(2027, 1, 1)) == 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2027, 1, 1, 10)) == 2


def test_expected3_second_block_during_ramp_with_resume_moves_start_to_second_resume(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 25, 20, 30)).install(monkeypatch)
    seed_five_posting_days(env)

    # First unresumed stop ends 12-22 20:00Z; 2 ramp posting days on 12-23 and 12-24.
    env.seed.event("ig1", dt_utc(2026, 12, 20, 20), "challenge")
    env.seed.post("ig1", dt_utc(2026, 12, 23, 12))
    env.seed.post("ig1", dt_utc(2026, 12, 24, 12))

    # Second block at 12-25 08:00Z, resumed at 12-25 20:00Z (cuts short 12-27 08:00Z).
    env.seed.event("ig1", dt_utc(2026, 12, 25, 8), "challenge")
    env.seed.event("ig1", dt_utc(2026, 12, 25, 20), "resumed")

    # 4 posting days from 12-25 20:00Z onward (including 12-27 07:00Z before 12-27 08:00Z): all cap 1.
    post_moments = [
        dt_utc(2026, 12, 25, 20, 30),
        dt_utc(2026, 12, 26, 10),
        dt_utc(2026, 12, 27, 7),
        dt_utc(2026, 12, 28, 10),
    ]
    for when in post_moments:
        assert cap_on(env, "ig1", when.date()) == 1, f"expected cap 1 on {when.date()}"
        assert plan_count_at(env, "ig1", clock, when) == 1, f"expected plan 1 at {when}"
        env.seed.post("ig1", when + timedelta(minutes=5))

    assert cap_on(env, "ig1", date(2026, 12, 29)) == 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 29, 10)) == 2


# ===========================================================================
# Expected 4: No blocking events and no resumed events: unchanged (start is creation date).
# ===========================================================================
def test_expected4_no_events_keeps_creation_date_as_start_point(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig(created_at="2026-12-08")])
    clock = FakeClock(dt_utc(2026, 12, 8, 10)).install(monkeypatch)

    for day in (8, 9, 10):
        assert cap_on(env, "ig1", date(2026, 12, day)) == 0
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, day, 10)) == 0

    for day in (11, 12, 13, 14):
        assert cap_on(env, "ig1", date(2026, 12, day)) == 1
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, day, 10)) == 1
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))

    assert cap_on(env, "ig1", date(2026, 12, 15)) == 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 15, 10)) == 2


# ===========================================================================
# Expected 5: Only live-bot events (challenge, then resumed later): identical counts to before.
# ===========================================================================
def test_expected5_challenge_then_resumed_inside_stop_matches_prior_counts(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 12, 10)).install(monkeypatch)
    for day in (5, 6, 7, 8, 9):
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))
    env.seed.event("ig1", dt_utc(2026, 12, 11, 20), "challenge")
    env.seed.event("ig1", dt_utc(2026, 12, 12, 8), "resumed")

    for day in (12, 13, 14, 15):
        assert cap_on(env, "ig1", date(2026, 12, day)) == 1
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, day, 10)) == 1
        env.seed.post("ig1", dt_utc(2026, 12, day, 14))

    assert cap_on(env, "ig1", date(2026, 12, 16)) == 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 16, 10)) == 2


def test_expected5_challenge_then_resumed_after_48h_matches_prior_counts(tmp_path, monkeypatch):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 14, 10)).install(monkeypatch)
    for day in (5, 6, 7, 8, 9):
        env.seed.post("ig1", dt_utc(2026, 12, day, 12))
    # Challenge at 12-10 08:00Z (stop ended 12-12 08:00Z), owner recorded resumed later at 12-14 08:00Z.
    env.seed.event("ig1", dt_utc(2026, 12, 10, 8), "challenge")
    env.seed.post("ig1", dt_utc(2026, 12, 12, 12))
    env.seed.post("ig1", dt_utc(2026, 12, 13, 12))
    env.seed.event("ig1", dt_utc(2026, 12, 14, 8), "resumed")

    for day in (14, 15, 16, 17):
        assert cap_on(env, "ig1", date(2026, 12, day)) == 1
        assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, day, 10)) == 1
        env.seed.post("ig1", dt_utc(2026, 12, day, 14))

    assert cap_on(env, "ig1", date(2026, 12, 18)) == 2
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 18, 10)) == 2


# ===========================================================================
# Expected 6: YouTube and every other platform: unchanged in every case.
# ===========================================================================
def test_expected6_youtube_and_other_platforms_unchanged_with_unresumed_stop(tmp_path, monkeypatch):
    env = build_env(
        tmp_path,
        monkeypatch,
        [
            default_non_ig(account_id="yt1", platform="youtube"),
            default_non_ig(account_id="tt1", platform="tiktok"),
        ],
    )
    clock = FakeClock(dt_utc(2026, 12, 16, 10)).install(monkeypatch)

    for acct_id, plat in (("yt1", "youtube"), ("tt1", "tiktok")):
        for day in (5, 6, 7, 8, 9):
            env.seed.post(acct_id, dt_utc(2026, 12, day, 12), platform=plat)
        # Unresumed challenge at 12-10 20:00Z -> stop ends 12-12 20:00Z, 7-day half-volume ends 12-19 20:00Z.
        env.seed.event(acct_id, dt_utc(2026, 12, 10, 20), "challenge")

    # Even with 4 posting days 12-12..12-15 on yt1, 12-16 is inside YouTube's 7-day half-volume window -> plan count 1.
    for day in (12, 13, 14, 15):
        env.seed.post("yt1", dt_utc(2026, 12, day, 12), platform="youtube")
    assert plan_count_at(env, "yt1", clock, dt_utc(2026, 12, 16, 10)) == 1

    # Outside stop and 7-day half-volume window (12-21 10:00Z), even with ZERO posts since 12-10 on yt1 and tt1:
    env_after = build_env(
        tmp_path,
        monkeypatch,
        [
            default_non_ig(account_id="yt1", platform="youtube"),
            default_non_ig(account_id="tt1", platform="tiktok"),
        ],
        subdir="non-ig-after",
    )
    for acct_id in ("yt1", "tt1"):
        env_after.seed.event(acct_id, dt_utc(2026, 12, 10, 20), "challenge")
        assert cap_on(env_after, acct_id, date(2026, 12, 21)) == 3
        assert plan_count_at(env_after, acct_id, clock, dt_utc(2026, 12, 21, 10)) in (2, 3)


# ===========================================================================
# Expected 7: Blocks themselves (no posting during the stop) are unchanged.
# ===========================================================================
@pytest.mark.parametrize("kind", BLOCKING_KINDS)
def test_expected7_no_posting_during_stop_for_any_blocking_event_kind(tmp_path, monkeypatch, kind):
    env = build_env(tmp_path, monkeypatch, [default_ig()])
    clock = FakeClock(dt_utc(2026, 12, 21, 12)).install(monkeypatch)
    seed_five_posting_days(env)
    env.seed.event("ig1", dt_utc(2026, 12, 20, 20), kind)

    stop_end, _ = pacing.block_state(env.conn, env.cfg, "ig1")
    assert _as_utc(stop_end) == dt_utc(2026, 12, 22, 20)

    # Blocked immediately at 20:01Z, all through 12-21, and 1 min before 12-22 20:00Z.
    for moment in (
        dt_utc(2026, 12, 20, 20, 1),
        dt_utc(2026, 12, 21, 12, 0),
        dt_utc(2026, 12, 22, 19, 59),
    ):
        assert_blocked_until(pacing.next_slot(env.conn, env.cfg, "ig1", moment), dt_utc(2026, 12, 22, 20))
    assert plan_count_at(env, "ig1", clock, dt_utc(2026, 12, 21, 12)) == 0

    # Once the stop elapses at 12-22 20:00Z, the stop no longer blocks posting.
    after = dt_utc(2026, 12, 22, 20, 5)
    clock.set(after)
    assert_allowed_now(pacing.next_slot(env.conn, env.cfg, "ig1", after), after)


# ===========================================================================
# Hypothesis property tests (derandomize=True, max_examples=40, deadline=None)
# ===========================================================================
BASE_DAY = date(2026, 12, 30)


@dataclasses.dataclass(frozen=True)
class RampHistory:
    platform: str
    age_days: int
    block_hours: int
    events: tuple[tuple[int, str], ...]        # (hours_before_base_midnight >= 1, kind)
    posts: tuple[tuple[int, str], ...]         # (hours_before_base_midnight >= 1, status)
    daily_cap: int | None
    warmup_offset: int | None                  # days relative to eval_day
    active: bool

    def created_at(self, eval_day: date = BASE_DAY) -> date:
        return eval_day - timedelta(days=self.age_days)

    def warmup_until(self, eval_day: date = BASE_DAY) -> date | None:
        if self.warmup_offset is None:
            return None
        return eval_day + timedelta(days=self.warmup_offset)

    def event_datetimes(self, base_day: date = BASE_DAY) -> list[tuple[datetime, str]]:
        base_midnight = datetime(base_day.year, base_day.month, base_day.day, 0, 0, tzinfo=UTC)
        return [(base_midnight - timedelta(hours=h), kind) for h, kind in self.events]

    def post_datetimes(self, base_day: date = BASE_DAY) -> list[tuple[datetime, str]]:
        base_midnight = datetime(base_day.year, base_day.month, base_day.day, 0, 0, tzinfo=UTC)
        return [(base_midnight - timedelta(hours=h), status) for h, status in self.posts]

    def spec_start_point(self, eval_day: date = BASE_DAY) -> datetime:
        created_d = self.created_at(eval_day)
        created_dt = datetime(created_d.year, created_d.month, created_d.day, 0, 0, tzinfo=UTC)
        day_end = datetime(eval_day.year, eval_day.month, eval_day.day, 0, 0, tzinfo=UTC) + timedelta(days=1)
        evts = self.event_datetimes(BASE_DAY)
        resumes = [ts for ts, kind in evts if kind == "resumed"]
        candidates = [created_dt]
        candidates.extend(r for r in resumes if r < day_end)
        dur = timedelta(hours=self.block_hours)
        for ts, kind in evts:
            if kind in BLOCKING_KINDS:
                stop_end = ts + dur
                # Ignored if cut short by a later resume of the same stop: ts <= r < stop_end.
                if not any(ts <= r < stop_end for r in resumes) and stop_end < day_end:
                    candidates.append(stop_end)
        return max(candidates)

    def spec_posting_days(self, eval_day: date = BASE_DAY) -> set[date]:
        start_dt = self.spec_start_point(eval_day)
        out: set[date] = set()
        for ts, status in self.post_datetimes(BASE_DAY):
            if status in COUNTED_STATUSES and ts >= start_dt and ts.date() < eval_day:
                out.add(ts.date())
        return out


@contextmanager
def _seeded_pacing_rng(seed: int | None):
    if seed is None:
        yield
        return
    orig = pacing.random
    rng = random.Random(seed)

    class _SeededSystemRandom:
        def __getattr__(self, name: str):
            return getattr(rng, name)

    pacing.random = types.SimpleNamespace(Random=random.Random, SystemRandom=_SeededSystemRandom)
    try:
        yield
    finally:
        pacing.random = orig


class _PropHarness:
    """Reusable temp AUTOCLIP_HOME and SQLite DB reset between Hypothesis examples."""

    def __init__(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="autoclip-igs-")
        self.root = Path(self._td.name)
        self.home = self.root / "home"
        self.home.mkdir()
        (self.home / "profiles" / "acc1").mkdir(parents=True)
        self._prev_home = os.environ.get("AUTOCLIP_HOME")
        self._prev_repo = os.environ.get("PUBLIKCLIP_REPO")
        os.environ["AUTOCLIP_HOME"] = str(self.home)
        os.environ["PUBLIKCLIP_REPO"] = str(self.root / "publikclip")
        self._write_cfg(
            RampHistory(
                platform="instagram",
                age_days=20,
                block_hours=48,
                events=(),
                posts=(),
                daily_cap=None,
                warmup_offset=None,
                active=True,
            ),
            BASE_DAY,
        )
        cfg = config.load()
        self.conn = db.connect(cfg)

    def _write_cfg(self, h: RampHistory, eval_day: date) -> config.Config:
        os.environ["AUTOCLIP_HOME"] = str(self.home)
        os.environ["PUBLIKCLIP_REPO"] = str(self.root / "publikclip")
        acct: dict = {
            "id": "acc1",
            "platform": h.platform,
            "niche": "podcasts",
            "created_at": h.created_at(eval_day).isoformat(),
            "active_hours": "00:00-23:00",
            "profile_dir": str(self.home / "profiles" / "acc1"),
            "active": h.active,
        }
        if h.daily_cap is not None:
            acct["daily_cap"] = h.daily_cap
        wu = h.warmup_until(eval_day)
        if wu is not None:
            acct["warmup_until"] = wu.isoformat()
        payload = {
            "accounts": [acct],
            "settings": {"block_hours": h.block_hours},
        }
        (self.home / "accounts.yaml").write_text(json.dumps(payload))
        return config.load()

    def load_history(self, h: RampHistory, eval_day: date = BASE_DAY) -> config.Config:
        cfg = self._write_cfg(h, eval_day)
        self.conn.execute("DELETE FROM posts")
        self.conn.execute("DELETE FROM account_events")
        self.conn.execute("DELETE FROM kv")
        for ts, kind in h.event_datetimes(BASE_DAY):
            self.conn.execute(
                "INSERT INTO account_events(account_id, ts, kind, detail) VALUES (?,?,?,?)",
                ("acc1", ts.isoformat(), kind, "prop"),
            )
        for idx, (ts, status) in enumerate(h.post_datetimes(BASE_DAY), start=1):
            self.conn.execute(
                "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) "
                "VALUES (?,?,?,?,?,?)",
                (idx, "acc1", h.platform, f"pk-{idx}", status, ts.isoformat()),
            )
        self.conn.commit()
        return cfg

    def eval_cap_and_plan(
        self,
        h: RampHistory,
        eval_day: date = BASE_DAY,
        *,
        rng_seed: int = 1,
    ) -> tuple[int, int, bool]:
        cfg = self.load_history(h, eval_day)
        acct = acct_of(cfg, "acc1")
        now = datetime(eval_day.year, eval_day.month, eval_day.day, 12, 0, tzinfo=UTC)
        stop_end, half_until = pacing.block_state(self.conn, cfg, "acc1")
        stop_utc = _as_utc(stop_end)
        half_utc = _as_utc(half_until)
        is_blocked = stop_utc is not None and stop_utc > now
        in_half = half_utc is not None and half_utc > now and h.platform != "instagram"
        d_cap = pacing.daily_cap(acct, eval_day, self.conn, cfg, half=in_half)
        with _seeded_pacing_rng(rng_seed):
            slot = pacing.next_slot(self.conn, cfg, "acc1", now)
            self.stop_utc = stop_utc
            if slot is not None and stop_utc is not None:
                assert _as_utc(slot) >= stop_utc, f"slot {slot} inside the stop, which ends at {stop_utc}"
            if slot is None:
                p_count = 0
            else:
                pacing.plan_allows(self.conn, cfg, "acc1", now)
                row = self.conn.execute(
                    "SELECT value FROM kv WHERE key=?",
                    (f"pacing:plan:acc1:{eval_day.isoformat()}",),
                ).fetchone()
                if row is None:
                    p_count = 0
                else:
                    plan = json.loads(row[0])
                    assert len(plan["slots"]) == plan["n"]
                    p_count = int(plan["n"])
        return d_cap, p_count, is_blocked

    def close(self) -> None:
        self.conn.close()
        self._td.cleanup()
        if self._prev_home is None:
            os.environ.pop("AUTOCLIP_HOME", None)
        else:
            os.environ["AUTOCLIP_HOME"] = self._prev_home
        if self._prev_repo is None:
            os.environ.pop("PUBLIKCLIP_REPO", None)
        else:
            os.environ["PUBLIKCLIP_REPO"] = self._prev_repo


@contextmanager
def _harness():
    h = _PropHarness()
    try:
        yield h
    finally:
        h.close()


@st.composite
def ramp_histories(
    draw,
    *,
    platform: str = "instagram",
    min_age: int = 0,
    max_age: int = 45,
    require_few_posts_after_start: bool = False,
    outside_stop_and_half_window: bool = False,
    allow_overrides: bool = True,
) -> RampHistory:
    age_days = draw(st.integers(min_value=min_age, max_value=max_age))
    block_hours = draw(st.sampled_from([24, 48, 72]))

    if outside_stop_and_half_window:
        # Events at least (block_hours/24 + 8) days before BASE_DAY so stop and 7-day half-volume have ended.
        min_evt_hours = block_hours + 8 * 24
        max_evt_hours = max(min_evt_hours, age_days * 24)
        events = draw(
            st.lists(
                st.tuples(
                    st.integers(min_value=min_evt_hours, max_value=max_evt_hours),
                    st.sampled_from(ALL_EVENT_KINDS),
                ),
                min_size=1,
                max_size=4,
            )
        )
    else:
        max_evt_hours = max(1, max(age_days, 1) * 24)
        events = draw(
            st.lists(
                st.tuples(
                    st.integers(min_value=1, max_value=max_evt_hours),
                    st.sampled_from(ALL_EVENT_KINDS),
                ),
                min_size=0,
                max_size=5,
            )
        )

    posts = draw(
        st.lists(
            st.tuples(
                st.integers(min_value=1, max_value=45 * 24),
                st.sampled_from(ALL_STATUSES),
            ),
            min_size=0,
            max_size=24,
        )
    )

    if allow_overrides:
        daily_cap = draw(st.one_of(st.none(), st.integers(min_value=1, max_value=3)))
        warmup_offset = draw(st.one_of(st.none(), st.integers(min_value=-5, max_value=5)))
        active = draw(st.sampled_from([True, True, True, True, False]))
    else:
        daily_cap = None
        warmup_offset = None
        active = True

    h = RampHistory(
        platform=platform,
        age_days=age_days,
        block_hours=block_hours,
        events=tuple(events),
        posts=tuple(posts),
        daily_cap=daily_cap,
        warmup_offset=warmup_offset,
        active=active,
    )

    if require_few_posts_after_start:
        # Ensure we generate a start point from a resume or unresumed stop end with < 4 posting days after it,
        # while having >= 4 older posting days before that start point to exercise the fault directly.
        unresumed = draw(st.booleans())
        if unresumed:
            end_hours_ago = draw(st.integers(min_value=4, max_value=5 * 24))
            block_hours_ago = end_hours_ago + block_hours
            anchor_kind = draw(st.sampled_from(BLOCKING_KINDS))
            kept_events = [
                (eh, ek) for eh, ek in events if not (ek == "resumed" and eh <= block_hours_ago)
            ]
            kept_events.append((block_hours_ago, anchor_kind))
            anchor_hours_ago = end_hours_ago
        else:
            res_hours_ago = draw(st.integers(min_value=4, max_value=5 * 24))
            kept_events = [(eh, ek) for eh, ek in events if eh > res_hours_ago + block_hours]
            if draw(st.booleans()):
                kept_events.append((res_hours_ago + 12, draw(st.sampled_from(BLOCKING_KINDS))))
            kept_events.append((res_hours_ago, "resumed"))
            anchor_hours_ago = res_hours_ago

        older_days = draw(
            st.lists(
                st.integers(min_value=(anchor_hours_ago // 24) + 3, max_value=35),
                min_size=4,
                max_size=7,
                unique=True,
            )
        )
        max_after_days = anchor_hours_ago // 24
        if max_after_days >= 1:
            after_days = draw(
                st.lists(
                    st.integers(min_value=1, max_value=max_after_days),
                    min_size=0,
                    max_size=min(3, max_after_days),
                    unique=True,
                )
            )
        else:
            after_days = []
        built_posts = [(d * 24 - 12, draw(st.sampled_from(COUNTED_STATUSES))) for d in older_days + after_days]
        h = dataclasses.replace(
            h,
            age_days=max(h.age_days, 40),
            events=tuple(kept_events),
            posts=tuple(built_posts),
        )
        assert len(h.spec_posting_days(BASE_DAY)) < 4

    return h


# ---------------------------------------------------------------------------
# Property (1): for all event histories, cap(d) is 1 or 2 (or 0 when blocked
# or too young) and never above 2.
# ---------------------------------------------------------------------------
def test_prop1_for_all_event_histories_instagram_cap_is_0_1_or_2_and_never_above_2():
    with _harness() as harness:

        @HYP_SETTINGS
        @given(h=ramp_histories(platform="instagram"), rng_seed=st.integers(min_value=0, max_value=10_000))
        def _prop(h: RampHistory, rng_seed: int) -> None:
            d_cap, p_count, is_blocked = harness.eval_cap_and_plan(h, BASE_DAY, rng_seed=rng_seed)
            wu = h.warmup_until(BASE_DAY)
            too_young = (h.age_days <= 2) or (wu is not None and wu > BASE_DAY)

            assert d_cap in (0, 1, 2) and d_cap <= 2, f"daily_cap={d_cap} out of range for {h}"
            assert p_count in (0, 1, 2) and p_count <= 2, f"plan_count={p_count} out of range for {h}"
            if too_young:
                assert d_cap == 0 and p_count == 0
            elif not h.active or (is_blocked and harness.stop_utc.date() > BASE_DAY):
                assert p_count == 0
                assert d_cap in (0, 1, 2)
            elif is_blocked:
                # the stop ends later today: a post after its end is allowed, never one inside it
                assert p_count in (0, d_cap)
            else:
                assert d_cap in (1, 2) and p_count == d_cap

        _prop()


@pytest.mark.parametrize("age_h,block_h", [(50, 72), (51, 72), (51, 73), (60, 73), (49, 72), (50, 73), (60, 96)])
def test_no_slot_inside_a_stop_that_ends_today_or_later(age_h, block_h):
    h = RampHistory(platform="instagram", age_days=3, block_hours=block_h, events=((age_h, "challenge"),), posts=(),
                    daily_cap=None, warmup_offset=None, active=True)
    with _harness() as harness:
        d_cap, p_count, is_blocked = harness.eval_cap_and_plan(h, BASE_DAY, rng_seed=0)
        assert is_blocked and p_count in (0, d_cap)
        if harness.stop_utc.date() > BASE_DAY:
            assert p_count == 0


# ---------------------------------------------------------------------------
# Property (2): for all histories whose latest start point (resume or unresumed
# stop end) has fewer than 4 posting days after it, the cap is at most 1.
# ---------------------------------------------------------------------------
def test_prop2_fewer_than_4_posting_days_after_latest_start_point_caps_at_most_1():
    with _harness() as harness:

        @HYP_SETTINGS
        @given(
            h=ramp_histories(platform="instagram", min_age=10, require_few_posts_after_start=True),
            rng_seed=st.integers(min_value=0, max_value=10_000),
        )
        def _prop(h: RampHistory, rng_seed: int) -> None:
            assert len(h.spec_posting_days(BASE_DAY)) < 4
            d_cap, p_count, _is_blocked = harness.eval_cap_and_plan(h, BASE_DAY, rng_seed=rng_seed)
            assert d_cap <= 1, (
                f"expected daily_cap <= 1 with {len(h.spec_posting_days(BASE_DAY))} posting days "
                f"since {h.spec_start_point(BASE_DAY)}, got {d_cap} for {h}"
            )
            assert p_count <= 1, (
                f"expected plan_count <= 1 with {len(h.spec_posting_days(BASE_DAY))} posting days "
                f"since {h.spec_start_point(BASE_DAY)}, got {p_count} for {h}"
            )

        _prop()


# ---------------------------------------------------------------------------
# Property (3): adding a blocking event never raises the cap on any later day
# compared with the same history without it.
# ---------------------------------------------------------------------------
def test_prop3_adding_blocking_event_never_raises_cap_on_any_later_day():
    with _harness() as harness:

        @HYP_SETTINGS
        @given(
            h=ramp_histories(platform="instagram", min_age=5, max_age=45),
            extra_frac=st.floats(min_value=0.0, max_value=1.0),
            extra_kind=st.sampled_from(BLOCKING_KINDS),
            later_day_offset=st.integers(min_value=0, max_value=5),
            rng_seed=st.integers(min_value=0, max_value=10_000),
        )
        def _prop(
            h: RampHistory,
            extra_frac: float,
            extra_kind: str,
            later_day_offset: int,
            rng_seed: int,
        ) -> None:
            # extra_hours_before_base >= 1 puts the added block on or before 2026-12-29 23:00Z;
            # eval_day >= 2026-12-30 is strictly a later calendar day (covering both active-stop and post-stop days).
            max_h = max(1, h.age_days * 24)
            extra_hours_before_base = 1 + int(extra_frac * (max_h - 1))
            eval_day = BASE_DAY + timedelta(days=later_day_offset)
            h_adjusted = dataclasses.replace(h, age_days=h.age_days + later_day_offset)
            h_with_block = dataclasses.replace(
                h_adjusted,
                events=h_adjusted.events + ((extra_hours_before_base, extra_kind),),
            )

            cap_without, plan_without, _ = harness.eval_cap_and_plan(h_adjusted, eval_day, rng_seed=rng_seed)
            cap_with, plan_with, _ = harness.eval_cap_and_plan(h_with_block, eval_day, rng_seed=rng_seed)

            assert cap_with <= cap_without, (
                f"adding {extra_kind} raised daily_cap on {eval_day} from {cap_without} to {cap_with} for {h_adjusted}"
            )
            assert plan_with <= plan_without, (
                f"adding {extra_kind} raised plan_count on {eval_day} from {plan_without} to {plan_with} for {h_adjusted}"
            )

        _prop()


# ---------------------------------------------------------------------------
# Property (4): a non-Instagram account gives the same cap with and without
# this history as on the current code paths the older tests pin (assert cap 3
# for an old YouTube account outside any stop or half volume window).
# ---------------------------------------------------------------------------
def test_prop4_non_instagram_same_cap_with_and_without_history_and_cap_3_for_old_youtube():
    with _harness() as harness:

        @HYP_SETTINGS
        @given(
            h=ramp_histories(
                platform="youtube",
                min_age=20,
                max_age=45,
                outside_stop_and_half_window=True,
                allow_overrides=False,
            ),
            rng_seed=st.integers(min_value=0, max_value=10_000),
        )
        def _prop(h: RampHistory, rng_seed: int) -> None:
            h_clean = dataclasses.replace(h, events=(), posts=())
            cap_with, plan_with, blocked_with = harness.eval_cap_and_plan(h, BASE_DAY, rng_seed=rng_seed)
            cap_without, plan_without, blocked_without = harness.eval_cap_and_plan(
                h_clean, BASE_DAY, rng_seed=rng_seed
            )

            assert not blocked_with and not blocked_without
            assert cap_with == 3, f"expected cap 3 for old YouTube outside stop/half window, got {cap_with} for {h}"
            assert cap_without == 3
            assert cap_with == cap_without
            assert plan_with == plan_without and plan_with in (2, 3)

        _prop()
